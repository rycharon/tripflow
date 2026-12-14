"""Run the live main-Agent workflow from the command line."""

import argparse
import asyncio
from dataclasses import replace
import json
import logging
from pathlib import Path

from backend.app.core.config import Settings
from backend.app.main import create_app
from backend.app.schemas.workflow import ResumeRequest


async def run(args):
    settings = Settings.from_env(args.env_file)
    if args.direct:
        settings = replace(settings, direct=True)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        sessions = app.state.sessions
        result = await sessions.create(args.message or app.state.examples["example_message"])
        for answer in args.follow_up:
            if result.run.status != "needs_clarification":
                break
            result = await sessions.resume(result.thread_id, ResumeRequest(
                run_id=result.run.run_id, request_id=result.run.pending.request_id,
                expected_version=result.version, response={"action": "answer", "text": answer}))
        return result


def argument_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--message", help="旅行需求；省略时使用页面示例输入，所有结果均来自实时调用")
    parser.add_argument("--follow-up", action="append", default=[])
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--direct", action="store_true")
    return parser


def main():
    args = argument_parser().parse_args()
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(run(args))
    except ValueError as error:
        print(json.dumps({"error": "configuration", "message": str(error)}, ensure_ascii=False))
        return 1
    except Exception as error:
        print(json.dumps({"error": "planning_failed", "exception_type": type(error).__name__}, ensure_ascii=False))
        return 1
    print(json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2))
    return int(result.run.status == "upstream_unavailable")


if __name__ == "__main__":
    raise SystemExit(main())
