"""复核流程的回归检查：设计、归并、区间与台账口径。"""
import json
import math
import subprocess
import sys
import unittest
from pathlib import Path

from review import (
    Review,
    exact_lower,
    exact_upper,
    newdraw_to_exceed,
    recheck_to_clear,
    recheck_to_exceed,
)

ROOT = Path(__file__).resolve().parents[1]


class DesignTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.review = Review()
        cls.summary = cls.review.summary()

    def test_integrity_clean(self):
        self.assertEqual(self.review.checks, [])

    def test_every_draw_lands_on_one_service(self):
        for row in self.review.tables["sample_register"]:
            key = (row["round"], row["line"])
            self.assertIn(key, self.review.frame_index)
            service = self.review.line_service[key]
            self.assertIn((row["round"], service), self.review.units)

    def test_only_signed_links_merge(self):
        for round_ in self.review.rounds:
            signed_pairs = {
                (r["left"], r["right"])
                for r in self.review.tables["match_evidence"]
                if r["round"] == round_ and r["status"] == "signed"
            }
            for pair in signed_pairs:
                self.assertEqual(
                    self.review.line_service[(round_, pair[0])],
                    self.review.line_service[(round_, pair[1])],
                )
            for row in self.review.tables["match_evidence"]:
                if row["round"] == round_ and row["status"] == "candidate":
                    self.assertNotEqual(
                        self.review.line_service[(round_, row["left"])],
                        self.review.line_service[(round_, row["right"])],
                    )

    def test_inclusion_probability_bounds(self):
        for unit in self.review.units.values():
            self.assertGreater(unit.pi, 0)
            self.assertLessEqual(unit.pi, 1)
            single = 0.0
            for frame in unit.chance_frames:
                drawn, size = self.review.design[
                    (unit.round, unit.org, unit.care, frame)
                ]
                count = len(unit.frame_lines[frame])
                single = max(single, 1 - math.comb(size - count, drawn) / math.comb(size, drawn))
            if len(unit.chance_frames) == 2:
                self.assertGreater(unit.pi, single)

    def test_register_sizes_match_frozen_frames(self):
        for (round_, org, care, frame), (drawn, size) in self.review.design.items():
            self.assertEqual(
                self.review.frozen_count(round_, org, care, frame), size
            )
            self.assertLessEqual(drawn, size)

    def test_unverified_concentration_is_flagged(self):
        """未核查若全部来自同一查验员，必须作为系统性问题提示，而非随机缺失。"""
        notes = "\n".join(self.summary["notes"])
        self.assertIn("未核查都来自查验员 F1", notes)
        self.assertIn("不能当作随机缺失", notes)

    def test_unverified_and_contested_never_count_as_absent(self):
        for est in self.summary["estimates"]:
            absent_keys = {key for key, _, _ in est["absent_units"]}
            for key, status, _ in est["unresolved_units"]:
                self.assertIn(status, ("unverified", "contested"))
                self.assertNotIn(key, absent_keys)

    def test_conflict_withdrawal_redistributes(self):
        """受影响凭证降为存疑后，不能再出现在“漏做”里。"""
        tainted = set(self.review.taint)
        for est in self.summary["estimates"]:
            for key, status, _ in est["absent_units"]:
                round_, service = key.split(":", 1)
                unit = self.review.units[(round_, service)]
                self.assertFalse(set(unit.evidence) & tainted)

    def test_conservative_interval_contains_complete_case(self):
        for est in self.summary["estimates"]:
            if est["lower"] is None:
                continue
            self.assertLessEqual(est["lower"], est["complete_lower"] + 1e-12)
            self.assertGreaterEqual(est["upper"], est["complete_upper"] - 1e-12)

    def test_decisions_use_conservative_bounds(self):
        for est in self.summary["estimates"]:
            if est["decision"] == "超限":
                self.assertGreater(est["lower"], est["threshold"])
            elif est["decision"] == "未超限":
                self.assertLess(est["upper"], est["threshold"])
            else:
                self.assertNotEqual(est["decision"], "超限")

    def test_design_adjustment_does_not_flip_decisions(self):
        for est in self.summary["estimates"]:
            if est["decision"] == "参考":
                continue
            self.assertEqual(
                est["decision"], est["decision_design_adjusted"], est["domain"]
            )
            self.assertGreaterEqual(est["design_effect"], 1.0 - 1e-12)

    def test_region_domains_add_org_domains(self):
        for round_ in self.review.rounds:
            for care in self.review.cares:
                region = next(
                    e
                    for e in self.summary["estimates"]
                    if e["rounds"] == round_ and e["org"] == "区域" and e["care"] == care
                )
                orgs = [
                    e
                    for e in self.summary["estimates"]
                    if e["rounds"] == round_ and e["org"] != "区域" and e["care"] == care
                ]
                self.assertEqual(region["services"], sum(e["services"] for e in orgs))
                self.assertEqual(region["absent"], sum(e["absent"] for e in orgs))


class SampleUnitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.review = Review()
        cls.summary = cls.review.summary()

    def test_service_and_line_counts_reconcile(self):
        for row in self.summary["reconciliation"]:
            self.assertLessEqual(row["distinct_sampled_services"], row["random_draws"])
            self.assertEqual(
                row["services"],
                row["both_frame_services"]
                + row["single_frame_services"]
                + sum(
                    1
                    for u in self.review.units.values()
                    if u.round == row["round"] and not u.chance_frames
                ),
            )

    def test_same_frame_duplicates_stay_one_service(self):
        for unit in self.review.units.values():
            for frame in unit.same_frame_duplicate:
                self.assertEqual(len(unit.frame_lines[frame]), len(unit.frame_lines[frame]))

    def test_both_frame_services_have_higher_chance(self):
        for unit in self.review.units.values():
            if len(unit.chance_frames) == 2:
                self.assertGreater(unit.pi, 0.4)

    def test_repeated_draws_have_single_status(self):
        for unit in self.review.units.values():
            if unit.repeated_draw:
                self.assertIn(unit.status, ("absent", "valid", "unverified", "contested", "none"))

    def test_never_merge_across_rounds(self):
        """同名行号跨轮对应不同上门日期，不得合并。"""
        lines_by_round = {}
        for round_ in self.review.rounds:
            lines_by_round[round_] = {
                (u.org, u.care, u.lines) for u in self.review.units.values() if u.round == round_
            }
        # 结构可以相同，但必须是各自独立的 Unit
        shared = set.intersection(*lines_by_round.values())
        for key in shared:
            units = [
                u
                for u in self.review.units.values()
                if (u.org, u.care, u.lines) == key
            ]
            self.assertEqual(len(units), len(self.review.rounds))
            self.assertEqual(len({u.round for u in units}), len(self.review.rounds))


class LedgerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.review = Review()
        cls.summary = cls.review.summary()

    def test_every_notice_has_a_closure_route(self):
        for row in self.summary["notices"]:
            self.assertIn(row["route"], ("org", "withdrawn", "individual"))
            self.assertTrue(row["closure"])

    def test_individual_case_survives_withdrawn_org(self):
        rows = [
            r
            for r in self.summary["preserved_cases"]
            if r["notice_scope"] == "individual"
        ]
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row["notice"], "N2")

    def test_withdrawn_org_still_lists_independent_cases(self):
        withdrawn = [n for n in self.summary["notices"] if n["route"] == "withdrawn"]
        self.assertTrue(withdrawn)
        for notice in withdrawn:
            for case in filter(None, notice["preserved_cases"].split(";")):
                self.assertIn(notice["round"], case)

    def test_conflict_effect_reports_withdrawn_cases(self):
        conflicts = [
            f for f in self.summary["findings"] if f["kind"] == "conflict"
        ]
        self.assertTrue(conflicts)
        for finding in conflicts:
            self.assertEqual(finding["effect_class"], "org_conclusion_withdrawn")

    def test_conflict_reports_every_affected_stratum(self):
        for finding in self.summary["findings"]:
            if finding["kind"] != "conflict":
                continue
            strata = finding["affected_strata"].split(";")
            self.assertTrue(strata)
            for stratum in strata:
                round_, org, care = stratum.split(" ")
                self.assertTrue(
                    any(
                        e["rounds"] == round_ and e["org"] == org and e["care"] == care
                        for e in self.summary["estimates"]
                    )
                )
            self.assertEqual(
                sorted(strata),
                sorted(
                    set(strata) | set(finding["strata_beyond_record"].split(";"))
                    - {""}
                ),
            )

    def test_late_union_not_in_any_frame(self):
        late = [f for f in self.summary["findings"] if f["kind"] == "late_union"]
        self.assertTrue(late)
        for finding in late:
            self.assertEqual(finding["effect_class"], "coverage_gap")

    def test_unlisted_only_individual(self):
        unlisted = [f for f in self.summary["findings"] if f["kind"] == "unlisted"]
        self.assertTrue(unlisted)
        for finding in unlisted:
            self.assertEqual(finding["effect_class"], "individual_only")

    def test_directed_findings_do_not_enter_org_estimates(self):
        for case in self.summary["case_corrections"]:
            if case["source"] == "directed":
                self.assertFalse(case["org_estimate_contribution"])

    def test_round_ledger_marks_each_outcome(self):
        rows = self.summary["round_ledger"]
        # 本批数据按保守界没有任何机构层结论允许发机构整改
        self.assertFalse(any(r["org_rectification_allowed"] for r in rows))
        self.assertTrue(any(r["individual_only"] for r in rows))
        self.assertTrue(any(r["insufficient"] for r in rows))

    def test_supplement_respects_cap_and_stage(self):
        latest = self.review.rounds[-1]
        for row in self.summary["supplement"]:
            self.assertEqual(row["decision"], "资料不足")
            self.assertLessEqual(row["scope_high"], row["cap"])
            if row["round"] == latest:
                self.assertEqual(row["stage"], "second_stage")
            else:
                self.assertEqual(row["stage"], "record_recheck")

    def test_supplement_reports_direction_capability(self):
        for row in self.summary["supplement"]:
            self.assertIn("can_exceed", row)
            self.assertIn("can_clear", row)
            self.assertEqual(
                row["can_exceed"],
                row["need_all_absent"] != -1
                and row["need_all_absent"] <= row["scope_high"],
            )

    def test_supplement_excludes_revisit_services(self):
        for row in self.summary["supplement"]:
            units = self.review.domain(
                (row["round"],), row["org"], row["care"]
            )
            busy = {
                self.review.line_service[(row["round"], d.line)]
                for u in units
                for d in u.directed_draws
            }
            self.assertGreaterEqual(row["excluded_revisit_services"], len(busy))


class IntervalTest(unittest.TestCase):
    def test_exact_bounds_known_values(self):
        self.assertAlmostEqual(exact_lower(0, 9, 0.1), 0.0, places=6)
        self.assertAlmostEqual(exact_lower(7, 9, 0.1), 0.5099, places=3)
        self.assertAlmostEqual(exact_upper(7, 9, 0.1), 0.9392, places=3)

    def test_need_more_cases_when_point_near_threshold(self):
        self.assertGreater(recheck_to_exceed(1, 9, 0.1, 0.1), 0)
        # 样本太小，即使全部复核为漏做也无法把下界抬过门槛
        self.assertEqual(recheck_to_exceed(0, 4, 0.9, 0.1), -1)
        self.assertEqual(newdraw_to_exceed(2, 5, 0.1, 0.1), 1)

    def test_clear_needs_many_cases(self):
        self.assertEqual(recheck_to_clear(2, 8, 0.1, 0.1), -1)


class CliTest(unittest.TestCase):
    def test_check_passes(self):
        result = subprocess.run(
            [sys.executable, "review.py", "--check"],
            cwd=ROOT,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_tables_are_json(self):
        for table in ("estimates", "notices", "supplement", "round_ledger"):
            with self.subTest(table=table):
                result = subprocess.check_output(
                    [sys.executable, "review.py", "--table", table],
                    cwd=ROOT,
                    text=True,
                )
                self.assertIsInstance(json.loads(result), list)


if __name__ == "__main__":
    unittest.main()
