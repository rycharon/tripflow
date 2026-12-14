"""Compare a scripted planner control and the main Agent on frozen replan inputs."""

import argparse
import asyncio
import hashlib
import json
import logging
import os
from collections import Counter
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from importlib.metadata import version
from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import uuid4

from dotenv import dotenv_values
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from backend.app.context.builder import estimate_tokens
from backend.app.core.config import Settings
from backend.app.core.errors import ApiError
from backend.app.workflows.graph import build_graph
from backend.app.agents.planner.intent import ChatJsonClient, IntentExtractionError
from backend.tests.support.clients import FakeModelClient
from backend.app.services.sessions import Sessions
from backend.tests.support.baseline_planning import TripPlanner
from backend.app.agents.planner.agent import PlannerAgent
from backend.tests.support.planner import ScriptedPlanner
from backend.app.schemas.trips import CatalogPoi, TripDraft
from backend.tests.support.fixtures import fixture_tools, load_city_catalog, load_city_fixture
from backend.app.schemas.workflow import ReplanRequest, ResumeRequest, Run
from backend.app.storage.messages import MessageStore
from backend.app.storage.pg import connect_pg, create_pg_pool, ensure_schema, ensure_windows_selector_loop, jsonb

from .eval_cases import EvaluationMaps, load_cases
from .eval_judge import judge, score_trajectory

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

    async def parse(self, message, current, day_summary, **kwargs):
        return self._change

    async def decide(self, context):
        self.calls += 1
        return await self._decide(context)


async def build_seed():
    planner = TripPlanner(fixture_tools())
    result = await planner.plan(INITIAL_DRAFT)
    if result.status != "completed" or result.trip is None:
        raise RuntimeError("The evaluation seed is no longer feasible")
    return {
        "schema_version": 1, "workflow_version": "5", "agent_steps": 0, "version": 1,
        "trip": result.trip.model_dump(mode="json"),
        "draft": result.draft.model_dump(mode="json"), "travel_cache": planner.travel_cache,
        "closures": {},
        "run": Run(run_id="evaluation_seed", kind="plan", status="completed").model_dump(mode="json"),
    }


async def evaluate_one(case, arm, repeat, seed, decide, model_mode, timeout_s, catalog, overrides, pool, eval_settings, live_client=None):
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

    saver = AsyncPostgresSaver(pool)
    graph = build_graph(saver, open_tools, None, policy, specialist_client=FakeModelClient(), step_limit=STEP_LIMIT, settings=eval_settings, planner_model=policy)
    sessions = Sessions(eval_settings, graph, MessageStore(eval_settings))
    fresh = deepcopy(seed)
    await graph.aupdate_state(sessions.config(thread), fresh, as_node="commit")
    try:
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
    finally:
        await saver.adelete_thread(thread)
    final_status = final.run.status
    proposal = first.run.proposal
    trace_dicts = [step.model_dump(mode="json") for step in final.run.trace]
    tool_steps = [step for step in final.run.trace if step.tool_name or step.kind == "tool"]
    ok_tools = sum(1 for step in tool_steps if step.status in ("ok", "reused"))
    tool_precision = round(ok_tools / len(tool_steps), 3) if tool_steps else 1.0
    rejected_steps = [step for step in final.run.trace if step.status in ("rejected", "error")]
    self_correction_rate = (
        1.0 if (not rejected_steps or final.run.status in ("completed", "awaiting_confirmation", "needs_clarification")) else 0.0
    )
    parallel_steps = sum(1 for step in final.run.trace if step.parallel_group)
    parallel_tool_rate = round(parallel_steps / max(1, len(final.run.trace)), 3)
    avg_tokens = (final.run.context_metrics or {}).get("final_tokens") or estimate_tokens(trace_dicts)
    metrics = {
        "workflow_ms": elapsed_ms,
        "user_wait_ms": None,
        "policy_calls": policy.calls,
        "tool_calls": sum(maps.calls.values()),
        "tool_breakdown": dict(maps.calls),
        "tool_precision": tool_precision,
        "parallel_tool_rate": parallel_tool_rate,
        "self_correction_rate": self_correction_rate,
        "avg_tokens": avg_tokens,
    }
    judge_scores = await score_trajectory(case, final, errors, metrics, live_client=live_client if arm == "agent" else None)
    eval_id = uuid4().hex
    with connect_pg(eval_settings, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO eval_traces (eval_id, case_id, arm, passed, metrics, judge_scores, trace)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (eval_id, case.id, arm, not errors, jsonb(metrics), jsonb(judge_scores), jsonb(trace_dicts)),
            )
    return {
        "eval_id": eval_id, "case_id": case.id, "arm": arm, "repeat": repeat, "passed": not errors, "failures": errors,
        "actual": {
            "status": first.run.status, "final_status": final_status, "version": final.version,
            "issues": [issue.model_dump() for issue in (final.run.issues or first.run.issues)],
            "pending": first.run.pending.model_dump() if first.run.pending else None,
            "after_day": proposal.after_day.model_dump(mode="json") if proposal else None,
            "removed_required": proposal.removed_must_visit_ids if proposal else [],
            "duplicate_rejected": duplicate_rejected,
        },
        "metrics": metrics,
        "judge_scores": judge_scores,
        "trace": trace_dicts,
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
            "avg_tool_precision": round(sum(row["metrics"]["tool_precision"] for row in group) / len(group), 3),
            "avg_self_correction_rate": round(sum(row["metrics"]["self_correction_rate"] for row in group) / len(group), 3),
            "avg_tokens": round(sum(row["metrics"]["avg_tokens"] for row in group) / len(group), 1),
            "avg_judge_overall": round(sum(row["judge_scores"]["overall"] for row in group) / len(group), 2),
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
    base_settings = Settings.from_env()
    if base_settings.pg_database != "tripflow_test":
        raise ValueError("Test evaluation is restricted to tripflow_test")
    ensure_schema(base_settings)
    seed = await build_seed()
    nanjing_catalog = load_city_catalog("南京", base_settings)
    nanjing_fixture = load_city_fixture("南京", base_settings)
    catalog = {row["poi_id"]: CatalogPoi.model_validate(row) for row in nanjing_catalog["pois"]}
    overrides = nanjing_fixture["opening_overrides"]
    gate = asyncio.Semaphore(args.jobs)
    pool = await create_pg_pool(base_settings, max_size=max(4, args.jobs * 2))
    try:
        await AsyncPostgresSaver(pool).setup()

        async def trial(case, repeat):
            async with gate:
                baseline_decide = ScriptedPlanner().decide
                agent_decide = PlannerAgent(live_client).decide if live_client else ScriptedPlanner().decide
                baseline_settings = Settings(
                    pg_host=base_settings.pg_host, pg_port=base_settings.pg_port,
                    pg_user=base_settings.pg_user, pg_password=base_settings.pg_password,
                    pg_database=base_settings.pg_database, step_limit=STEP_LIMIT,
                )
                agent_settings = Settings(
                    pg_host=base_settings.pg_host, pg_port=base_settings.pg_port,
                    pg_user=base_settings.pg_user, pg_password=base_settings.pg_password,
                    pg_database=base_settings.pg_database, step_limit=STEP_LIMIT,
                )
                baseline = await evaluate_one(case, "baseline", repeat, seed, baseline_decide, "scripted",
                                              args.case_timeout, catalog, overrides, pool, baseline_settings)
                agent = await evaluate_one(case, "agent", repeat, seed, agent_decide, args.agent,
                                           args.case_timeout, catalog, overrides, pool, agent_settings,
                                           live_client=live_client)
                print(f"{case.id} [{repeat}] baseline={baseline['passed']} agent={agent['passed']} "
                      f"agent_status={agent['actual']['final_status']} agent_ms={agent['metrics']['workflow_ms']}", flush=True)
                return baseline, agent

        pairs = await asyncio.gather(*(trial(case, repeat) for repeat in range(1, args.repeat + 1) for case in cases))
    finally:
        await pool.close()
    rows = [row for pair in pairs for row in pair]
    cases_path = Path(__file__).with_name("eval_cases.json")
    return {
        "protocol": "tripflow-agent-draft-eval-v3",
        "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "configuration": {
            "data_mode": "fixture", "baseline_policy": "scripted_planner_control", "agent_mode": args.agent, "model_id": live_client.model if live_client else None,
            "response_format": "json_object" if live_client else "scripted_planner_policy",
            "sampling": "provider_default" if live_client else None,
            "step_limit": STEP_LIMIT, "repeat": args.repeat, "jobs": args.jobs, "case_timeout_s": args.case_timeout,
            "langgraph_version": version("langgraph"),
            "input_hashes": {
                cases_path.name: hashlib.sha256(cases_path.read_bytes()).hexdigest(),
                "pg:nanjing_pois": hashlib.sha256(json.dumps(nanjing_catalog, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
                "pg:nanjing_fixture": hashlib.sha256(json.dumps(nanjing_fixture, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
            },
        },
        "initial_trip": seed["trip"],
        "cases": [case.model_dump(mode="json", exclude={"script"}) for case in cases],
        "summary": summarize(rows),
        "trials": rows,
    }
