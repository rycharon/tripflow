"""Run Phase 1 planning with scripted or live intent extraction."""

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path

from dotenv import dotenv_values

from backend.app.intent import ChatIntentExtractor, ScriptedExtractor
from backend.app.planning import TripPlanner
from backend.app.state import TripDraft
from backend.app.tools.amap import amap_tools, connect_amap
from backend.app.tools.fixture import CASES, fixture_tools, load_data
from backend.scripts.probe_amap import LIVE_ANCHOR, leaf_errors


def demo_request(anchor: str) -> str:
    return f"2027年1月16日到18日去南京玩三天，住{anchor}，喜欢历史，南京博物院必去，行程轻松，预算1200元。"


def load_settings(path: Path):
    file_config = dotenv_values(path) if path.is_file() else {}
    return {
        name: os.getenv(name) or file_config.get(name)
        for name in ("AMAP_API_KEY", "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL_ID")
    }


async def run(args):
    settings = load_settings(args.env_file)
    sample = load_data("nanjing_fixture.json")
    anchor = sample["lodging"]["name"] if args.data == "fixture" else LIVE_ANCHOR
    message = args.message or demo_request(anchor)
    if args.model == "scripted":
        extractor = ScriptedExtractor([TripDraft(
            destination="南京", start_date=sample["start_date"], days=sample["days"],
            lodging=anchor, must_visit_names=["南京博物院"], preferences=["历史"],
            pace="relaxed", budget_limit=1200,
        )])
    else:
        required = ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL_ID")
        if not all(settings[name] for name in required):
            raise ValueError("未配置 LLM_BASE_URL、LLM_API_KEY 或 LLM_MODEL_ID。")
        extractor = ChatIntentExtractor(
            settings["LLM_BASE_URL"], settings["LLM_API_KEY"], settings["LLM_MODEL_ID"],
            direct=args.direct,
        )

    async def run_turns(planner):
        result = await planner.from_message(message, extractor)
        for answer in args.follow_up:
            if result.status != "needs_clarification":
                break
            result = await planner.from_message(answer, extractor, result.draft)
        return result

    if args.data == "fixture":
        return await run_turns(TripPlanner(fixture_tools(args.case)))
    if not settings["AMAP_API_KEY"]:
        raise ValueError("未配置 AMAP_API_KEY。")
    async with asyncio.timeout(120):
        async with connect_amap(settings["AMAP_API_KEY"], direct=args.direct) as session:
            return await run_turns(TripPlanner(amap_tools(session)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", choices=("fixture", "live"), default="fixture")
    parser.add_argument("--model", choices=("scripted", "live"), default="scripted")
    parser.add_argument("--case", choices=CASES, default="normal")
    parser.add_argument("--message")
    parser.add_argument("--follow-up", action="append", default=[])
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--direct", action="store_true")
    args = parser.parse_args()
    if args.model == "scripted" and (args.message or args.follow_up):
        parser.error("Custom messages and follow-ups require --model live")
    if args.data == "live" and args.case != "normal":
        parser.error("--case applies to fixture data")

    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(run(args))
    except ValueError as error:
        print(json.dumps({"error": "configuration", "message": str(error)}, ensure_ascii=False))
        return 1
    except Exception as error:
        print(json.dumps({"error": "planning_failed",
                          "exception_types": [type(item).__name__ for item in leaf_errors(error)]}))
        return 1
    payload = {"data_mode": args.data, "model_mode": args.model, **result.model_dump(mode="json")}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 1 if result.status == "upstream_unavailable" else 0


if __name__ == "__main__":
    raise SystemExit(main())
