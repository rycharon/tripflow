import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
from backend.app.core.config import Settings
from backend.tests.pg_test import clean_test_db

from backend.app.schemas.trips import CatalogPoi, DayPlan
from backend.tests.support.fixtures import load_city_catalog
from backend.app.schemas.workflow import Run, Snapshot
from backend.tests.support.eval_cases import load_cases
from backend.tests.support.eval_judge import check_day, judge
from backend.tests.support.paired_eval import build_seed, run


class PairedEvalTests(unittest.IsolatedAsyncioTestCase):
    async def test_offline_run_uses_every_case_for_both_arms(self):
        args = SimpleNamespace(case=None, agent="scripted", repeat=1, jobs=1, case_timeout=30)
        settings = clean_test_db()
        with redirect_stdout(StringIO()), patch.object(Settings, "from_env", return_value=settings):
            report = await run(args, None)
        cases = load_cases()
        self.assertEqual(report["summary"]["pairs"], {"both_pass": len(cases)},
            [(r["case_id"], r["arm"], r["failures"]) for r in report["trials"] if not r["passed"]])
        self.assertEqual(len(report["trials"]), len(cases) * 2)
        for row in report["trials"]:
            self.assertIsNone(row["metrics"]["user_wait_ms"])
            self.assertIn("tool_precision", row["metrics"])
            self.assertIn("avg_tokens", row["metrics"])
            self.assertGreaterEqual(row["judge_scores"]["overall"], 4.0)
        rows = {(row["case_id"], row["arm"]): row for row in report["trials"]}
        self.assertEqual(rows["reuse_rain", "agent"]["metrics"]["tool_calls"], 0)
        self.assertEqual(rows["closure_approve", "agent"]["metrics"]["tool_breakdown"], {"search_nearby": 1})
        self.assertTrue(rows["closure_approve", "agent"]["actual"]["duplicate_rejected"])
        self.assertGreaterEqual(report["summary"]["arms"]["agent"]["avg_judge_overall"], 4.5)

    async def test_oracle_rejects_plan_over_return_deadline(self):
        seed = await build_seed()
        case = next(item for item in load_cases() if item.id == "combined_constraints")
        original = DayPlan.model_validate(seed["trip"]["days"][1])
        changed = original.model_copy(update={
            "constraints": original.constraints.model_copy(update={"return_by": "13:30", "indoor_only": True}),
        })
        catalog = {item["poi_id"]: CatalogPoi.model_validate(item) for item in load_city_catalog("南京")["pois"]}
        issues = check_day(changed, original, case, seed, catalog, {})
        self.assertIn("return_time", issues)
        self.assertIn("non_indoor_candidate", issues)

    async def test_oracle_rejects_loss_of_locked_days(self):
        seed = await build_seed()
        case = next(item for item in load_cases() if item.id == "reuse_rain")
        trip = {**seed["trip"], "days": [seed["trip"]["days"][1]]}
        result = Snapshot.model_validate({
            "thread_id": "broken", "data_mode": "fixture", "model_mode": "scripted",
            "version": 2, "trip": trip, "run": Run(run_id="broken", kind="replan", status="completed"),
        })
        issues = judge(case, seed, result, result, None, {}, {})
        self.assertIn("changed_locked_days", issues)
