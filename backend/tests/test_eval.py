import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace

from backend.app.state import CatalogPoi, DayPlan
from backend.app.tools.fixture import load_data
from backend.app.workflow_state import Run, Snapshot
from backend.eval.cases import load_cases
from backend.eval.judge import check_day, judge
from backend.eval.runner import build_seed, run


class PairedEvalTests(unittest.IsolatedAsyncioTestCase):
    async def test_offline_run_uses_every_case_for_both_arms(self):
        args = SimpleNamespace(case=None, agent="scripted", repeat=1, jobs=1, case_timeout=30)
        with redirect_stdout(StringIO()):
            report = await run(args, None)
        cases = load_cases()
        self.assertEqual(report["summary"]["pairs"], {"both_pass": len(cases)})
        self.assertEqual(len(report["trials"]), len(cases) * 2)
        for row in report["trials"]:
            self.assertIsNone(row["metrics"]["user_wait_ms"])
        rows = {(row["case_id"], row["arm"]): row for row in report["trials"]}
        self.assertEqual(rows["reuse_rain", "agent"]["metrics"]["tool_calls"], 0)
        self.assertEqual(rows["closure_approve", "agent"]["metrics"]["tool_breakdown"], {"search_nearby": 1})
        self.assertTrue(rows["closure_approve", "agent"]["actual"]["duplicate_rejected"])

    async def test_oracle_rejects_plan_over_return_deadline(self):
        seed = await build_seed()
        case = next(item for item in load_cases() if item.id == "combined_constraints")
        original = DayPlan.model_validate(seed["trip"]["days"][1])
        changed = original.model_copy(update={
            "constraints": original.constraints.model_copy(update={"return_by": "13:30", "indoor_only": True}),
        })
        catalog = {item["poi_id"]: CatalogPoi.model_validate(item) for item in load_data("nanjing_pois.json")["pois"]}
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
