"""grading.py: which cells qualify for a grade, what a grade picks, a cell's own grade (grade-ladder spec, unit G1)."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import grading  # noqa: E402
import update_models_from_aa as aa  # noqa: E402

SHIPPED = os.path.join(os.path.dirname(HERE), "models.json")

# Artificial Analysis Index v5.1 (index, cost per task) of 2026-12-22, the benchmark the spec table and the shipped grades come from
AA = {
    "claude-fable-5-2": {"low": (51, 3.74), "medium": (54, 4.61), "high": (58, 11), "xhigh": (59, 18.26),
                         "max": (62, 32.63)},
    "claude-opus-5-6": {"low": (59, 1.44), "medium": (59, 1.62), "high": (61, 2.2), "xhigh": (62, 3.48),
                        "max": (65, 11.56)},
    "claude-sonnet-5-6": {"low": (46, 0.56), "medium": (49, 0.74), "high": (54, 1.42), "xhigh": (57, 2.83),
                          "max": (59, 7.89)},
    "claude-haiku-5-5": {"low": (17, 0.18), "medium": (22, 0.46), "high": (26, 0.84), "xhigh": (31, 1.33),
                         "max": (34, 2.28)},
    "gpt-6.3-astra": {"low": (39, 0.41), "medium": (54, 1.2), "high": (58, 2.39), "xhigh": (59, 3.37),
                      "max": (61, 8.06)},
    "gpt-6.2-sol": {"low": (36, 0.22), "medium": (48, 0.47), "high": (51, 0.65), "xhigh": (52, 0.73), "max": (54, 1.14)},
    "gpt-6.1-terra": {"low": (25, 0.0783), "medium": (34, 0.2), "high": (38, 0.31), "xhigh": (41, 0.46)},
    "gpt-6-luna": {"low": (9, 0.0048), "medium": (16, 0.0524), "high": (19, 0.11), "xhigh": (21, 0.16)},
    "gemini-4-neon": {"low": (39, 1.02), "medium": (51, 2.18), "high": (57, 4.39), "xhigh": (59, 7.52)},
    "gemini-4-carbon": {"low": (50, 8.01), "medium": (53, 7.53), "high": (55, 8.8)},
    "gemini-helium": {"low": (25, 0.21), "medium": (40, 0.91), "high": (50, 2.28), "xhigh": (55, 3.8)},
    "claude-opus-5-5@agy": {"low": (32, 1.16), "medium": (45, 2.91), "high": (48, 4.17)},
    "claude-sonnet-5-5@agy": {"low": (23, 0.63), "medium": (28, 0.94), "high": (38, 1.98)},
}

# the spec table (spec.md, grade rules 4)
SPEC = {
    "claude": {"S": "claude-opus-5-6:high", "A": "claude-opus-5-6:medium", "B": "claude-sonnet-5-6:medium",
               "C": "claude-sonnet-5-6:low", "D": "claude-haiku-5-5:medium"},
    "openai": {"S": "gpt-6.3-astra:high", "A": "gpt-6.3-astra:medium", "B": "gpt-6.2-sol:medium", "C": "gpt-6.1-terra:medium",
               "D": "gpt-6-luna:medium"},
    "google": {"S": None, "A": "gemini-4-neon:high", "B": "gemini-helium:medium",
               "C": None, "D": None},  # no Google cell reaches S; Google's own models have no C or D
}


def shipped():
    with open(SHIPPED, encoding="utf-8") as f:
        return json.load(f)


class GradingTest(unittest.TestCase):
    def setUp(self):
        self.models = shipped()
        self.cells = {(mid, effort): measurement
                      for mid, values in AA.items() for effort, measurement in values.items()}

    def effective(self, cells):
        return grading.apply_override(self.models, aa.calculate(self.models, cells))

    def test_historical_fixture_recreates_installed_policy(self):
        effective = self.effective(self.cells)
        self.assertEqual(effective, self.models)
        for vendor, by_grade in SPEC.items():
            for grade, expected in by_grade.items():
                order = grading.ladder(effective, vendor, grade)
                native = [c for c in order if not effective["models"][c[0]].get("fallback_only")]
                hit = grading.pick(effective, native, grade, order)
                self.assertEqual(hit and "%s:%s" % hit, expected)

    def test_cost_score_model_order_and_unknown_values(self):
        opus, sonnet = ("claude-opus-5-6", "medium"), ("claude-sonnet-5-6", "medium")
        for left, right, expected in (
                ((54, 3), (48, 2), sonnet),
                ((54, 2), (48, 2), opus),
                ((48, 2), (48, 2), opus),
                ((54, None), (48, 9), sonnet),
                ((54, None), (48, None), opus),
                ((48, None), None, opus),
                (None, None, sonnet)):
            with self.subTest(left=left, right=right):
                values = {c: v for c, v in ((opus, left), (sonnet, right)) if v is not None}
                data = self.effective(values)
                self.assertEqual(grading.ladder(data, "claude", "B")[0], expected)

    def test_grade_specific_exclusions_and_efforts(self):
        sonnet = "claude-sonnet-5-6"
        haiku = "claude-haiku-5-5"
        astra = "gpt-6.3-astra"
        # the shipped policy keeps Sonnet medium at B and Sonnet low at C (its one low cell): the test's own policy excludes both
        excluded = self.models["grading"]["excluded"]
        excluded["B"].append(sonnet + ":medium")
        excluded["C"].append(sonnet + ":low")
        data = self.effective({
            (sonnet, "medium"): (45, 0.01), (sonnet, "low"): (30, 0.01),
            (haiku, "high"): (60, 0.01), (astra, "xhigh"): (59, 0.01),
        })
        self.assertEqual(grading.cell_grade(data, sonnet, "medium"), "C")
        self.assertIsNone(grading.cell_grade(data, sonnet, "low"))
        self.assertFalse(grading.eligible(data, sonnet, "medium", "B"))
        # S is only for each maker's top model, so a score above the S floor lands on A
        self.assertEqual(grading.cell_grade(data, haiku, "high"), "A")
        self.assertTrue(grading.eligible(data, haiku, "high", "A"))
        self.assertFalse(grading.eligible(data, haiku, "high", "S"))
        self.assertFalse(grading.eligible(data, haiku, "high", "C"))
        self.assertEqual(grading.cell_grade(data, astra, "xhigh"), "S")
        self.assertFalse(grading.eligible(data, astra, "xhigh", "S"))
        self.assertTrue(grading.eligible(data, astra, "xhigh", "S", any_effort=True))

    def test_rank(self):
        self.assertEqual([grading.rank(g) for g in ("S", "A", "B", "C", "D", None, "Z")],
                         [4, 3, 2, 1, 0, -1, -1])


if __name__ == "__main__":
    unittest.main()
