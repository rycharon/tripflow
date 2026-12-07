"""Run isomorphic rule and Agent policy trials on frozen replan inputs."""

import argparse
import asyncio
import hashlib
import json
import logging
import os
from collections import Counter, deque
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from importlib.metadata import version
from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import uuid4

from dotenv import dotenv_values
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from backend.app.graph import build_graph
from backend.app.intent import ChatJsonClient, IntentExtractionError
from backend.app.main import ApiError, Sessions, Settings
from backend.app.planning import TripPlanner
from backend.app.replan_model import ChatReplanner, ScriptedReplanner
from backend.app.state import CatalogPoi, TripDraft
from backend.app.tools.fixture import DATA_DIR, fixture_tools, load_data
from backend.app.workflow_state import ReplanRequest, ResumeRequest, Run

from .cases import EvaluationMaps, load_cases
from .judge import judge

STEP_LIMIT = 5
INITIAL_DRAFT = TripDraft(
    destination="南京", start_date="2027-01-16", days=3, lodging="新街口演示酒店",
    must_visit_names=["南京博物院"], preferences=["历史"], pace="relaxed", budget_limit=1200,
)


class FrozenInputPolicy:
    def __init__(self, case, decide):
        self._change = case.change
        self._decide = decide
        self.calls = 0

    async def parse(self, message, current, day_summary):
        return self._change

    async def decide(self, context):
        self.calls += 1
        return await self._decide(context)


def replay_policy(case):
    remaining = deque(case.script)

    async def decide(context):
        if not remaining:
            raise IntentExtractionError("script_exhausted", "固定模型回复已耗尽。")
        return remaining.popleft()
    return decide


async def build_seed():
    planner = TripPlanner(fixture_tools())
    result = await planner.plan(INITIAL_DRAFT)
    if result.status != "completed" or result.trip is None:
        raise RuntimeError("The evaluation seed is no longer feasible")
    return {
        "version": 1, "trip": result.trip.model_dump(mode="json"),
        "draft": result.draft.model_dump(mode="json"), "travel_cache": planner.travel_cache,
        "closures": {}, "data_mode": "fixture",
        "run": Run(run_id="evaluation_seed", kind="plan", status="completed").model_dump(mode="json"),
    }


async def evaluate_one(case, arm, repeat, seed, decide, model_mode, timeout_s, catalog, overrides):
    maps = EvaluationMaps(case.tool_case)
    policy = FrozenInputPolicy(case, decide)
    thread = uuid4().hex
    elapsed_ms = 0
    duplicate_rejected = None

    async def timed(operation):
        nonlocal elapsed_ms
        start = perf_counter()
        try:
            return await operation
        finally:
            elapsed_ms += round((perf_counter() - start) * 1000)

    @asynccontextmanager
    async def open_tools():
        yield maps

    async with AsyncSqliteSaver.from_conn_string(":memory:") as saver:
        graph = build_graph(saver, open_tools, None, policy, fixture=True, step_limit=STEP_LIMIT)
        sessions = Sessions(Settings(db_path=":memory:", model_mode=model_mode, step_limit=STEP_LIMIT), graph)
        fresh = {**deepcopy(seed), "model_mode": model_mode}
        await graph.aupdate_state(sessions.config(thread), fresh, as_node="plan")
        try:
            async with asyncio.timeout(timeout_s):
                request = ReplanRequest(message=case.message, expected_version=seed["version"])
                first = final = await timed(sessions.replan(thread, request))
                pending = first.run.pending
                if case.follow_up and first.run.status == "awaiting_confirmation" and pending:
                    reply = ResumeRequest(
                        run_id=first.run.run_id, request_id=pending.request_id,
                        expected_version=first.version, response={"action": case.follow_up},
                    )
                    final = await timed(sessions.resume(thread, reply))
                    if case.follow_up == "approve" and final.run.status == "completed":
                        try:
                            await sessions.resume(thread, reply.model_copy(update={"expected_version": final.version}))
                        except ApiError as error:
                            duplicate_rejected = error.status == 409 and (await sessions.get(thread)).version == final.version
                        else:
                            duplicate_rejected = False
        except Exception as error:
            first = final = await sessions.get(thread)
            if isinstance(error, TimeoutError):
                errors = ["evaluation_timeout"]
            elif isinstance(error, ApiError):
                errors = [f"http:{error.status}"]
            else:
                errors = [f"evaluation_error:{type(error).__name__}"]
        else:
            errors = judge(case, seed, first, final, duplicate_rejected, catalog, overrides)
    final_status = final.run.status
    proposal = first.run.proposal
    return {
        "case_id": case.id, "arm": arm, "repeat": repeat, "passed": not errors, "failures": errors,
        "actual": {
            "status": first.run.status, "final_status": final_status, "version": final.version,
            "issues": [issue.model_dump() for issue in (final.run.issues or first.run.issues)],
            "pending": first.run.pending.model_dump() if first.run.pending else None,
            "after_day": proposal.after_day.model_dump(mode="json") if proposal else None,
            "removed_required": proposal.removed_must_visit_ids if proposal else [],
            "duplicate_rejected": duplicate_rejected,
        },
        "metrics": {"workflow_ms": elapsed_ms, "user_wait_ms": None, "policy_calls": policy.calls,
                    "tool_calls": sum(maps.calls.values()), "tool_breakdown": dict(maps.calls)},
        "trace": [step.model_dump() for step in final.run.trace],
    }


def summarize(rows):
    stats = {}
    for arm in ("baseline", "agent"):
        group = [row for row in rows if row["arm"] == arm]
        passed = sum(row["passed"] for row in group)
        failure_counts = Counter(failure for row in group for failure in row["failures"])
        issue_counts = Counter(
            issue["code"] for row in group if not row["passed"] for issue in row["actual"]["issues"]
        )
        stats[arm] = {
            "passed": passed, "total": len(group), "accuracy": passed / len(group),
            "failure_counts": dict(failure_counts), "failure_issue_counts": dict(issue_counts),
            "tool_calls": sum(row["metrics"]["tool_calls"] for row in group),
            "policy_calls": sum(row["metrics"]["policy_calls"] for row in group),
            "median_workflow_ms": median(row["metrics"]["workflow_ms"] for row in group),
        }
    pairs = Counter()
    for left, right in zip(rows[::2], rows[1::2], strict=True):
        if left["passed"] and right["passed"]:
            pairs["both_pass"] += 1
        elif not left["passed"] and not right["passed"]:
            pairs["neither_pass"] += 1
        else:
            pairs["baseline_only" if left["passed"] else "agent_only"] += 1
    return {"arms": stats, "pairs": dict(pairs)}


async def run(args, live_client):
    cases = load_cases()
    selected = set(args.case or [])
    if selected:
        available = {case.id for case in cases}
        if selected - available:
            raise ValueError(f"Unknown evaluation cases: {', '.join(sorted(selected - available))}")
        cases = [case for case in cases if case.id in selected]
    seed = await build_seed()
    catalog = {row["poi_id"]: CatalogPoi.model_validate(row) for row in load_data("nanjing_pois.json")["pois"]}
    overrides = load_data("nanjing_fixture.json")["opening_overrides"]
    gate = asyncio.Semaphore(args.jobs)

    async def trial(case, repeat):
        async with gate:
            baseline_decide = ScriptedReplanner().decide
            agent_decide = ChatReplanner(live_client).decide if live_client else replay_policy(case)
            baseline = await evaluate_one(case, "baseline", repeat, seed, baseline_decide, "scripted",
                                          args.case_timeout, catalog, overrides)
            agent = await evaluate_one(case, "agent", repeat, seed, agent_decide, args.agent,
                                       args.case_timeout, catalog, overrides)
            print(f"{case.id} [{repeat}] baseline={baseline['passed']} agent={agent['passed']} "
                  f"agent_status={agent['actual']['final_status']} agent_ms={agent['metrics']['workflow_ms']}", flush=True)
            return baseline, agent

    pairs = await asyncio.gather(*(trial(case, repeat) for repeat in range(1, args.repeat + 1) for case in cases))
    rows = [row for pair in pairs for row in pair]
    source_files = [Path(__file__).with_name("cases.json"), DATA_DIR / "nanjing_pois.json",
                    DATA_DIR / "nanjing_fixture.json"]
    return {
        "protocol": "tripflow-paired-replan-v1",
        "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "configuration": {
            "data_mode": "fixture", "agent_mode": args.agent, "model_id": live_client.model if live_client else None,
            "response_format": "json_object" if live_client else "fixed_action_sequence",
            "sampling": "provider_default" if live_client else None,
            "step_limit": STEP_LIMIT, "repeat": args.repeat, "jobs": args.jobs, "case_timeout_s": args.case_timeout,
            "langgraph_version": version("langgraph"),
            "input_hashes": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in source_files},
        },
        "initial_trip": seed["trip"],
        "cases": [case.model_dump(mode="json", exclude={"script"}) for case in cases],
        "summary": summarize(rows),
        "trials": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=("scripted", "live"), default="scripted")
    parser.add_argument("--case", action="append", help="Only run a named case; repeat the option to select several.")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--case-timeout", type=int, default=150)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--direct", action="store_true")
    parser.add_argument("--output", type=Path, help="JSON report filename")
    args = parser.parse_args()
    if min(args.repeat, args.jobs, args.case_timeout) < 1:
        parser.error("repeat, jobs and case-timeout must be positive")

    client = None
    if args.agent == "live":
        stored = dotenv_values(args.env_file) if args.env_file.is_file() else {}
        names = ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL_ID")
        settings = [os.getenv(name) or stored.get(name) for name in names]
        if not all(settings):
            parser.error("live evaluation requires LLM_BASE_URL, LLM_API_KEY and LLM_MODEL_ID")
        client = ChatJsonClient(*settings, direct=args.direct)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    report = asyncio.run(run(args, client))
    output = args.output or Path(".tripflow") / "eval" / f"{args.agent}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2), flush=True)
    print(f"Report: {output}", flush=True)


if __name__ == "__main__":
    main()
