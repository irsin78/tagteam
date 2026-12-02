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

# Artificial Analysis (index, cost per task) of 2026-11-29, the benchmark the spec table and the shipped grades come from
AA = {
    "claude-fable-5-2": {"low": (53.9, 3.0972), "medium": (56.3, 3.8026), "high": (61.9, 9.0784), "xhigh": (62.2, 14.8286),
                         "max": (64.8, 26.5386)},
    "claude-opus-5-5": {"low": (34.8, 0.9755), "medium": (48.3, 2.4511), "high": (51.8, 3.4647), "xhigh": (57.5, 6.0472),
                        "max": (59.1, 10.0364)},
    "claude-sonnet-5-5": {"low": (25.6, 0.5113), "medium": (30.9, 0.7807), "high": (41.5, 1.6361), "xhigh": (49.9, 4.092),
                          "max": (54.7, 10.0206)},
    "claude-haiku-5-5": {"low": (18.6, 0.0438), "medium": (24.6, 0.0918), "high": (30, 0.1586), "xhigh": (34.6, 0.2484),
                         "max": (36.5, 0.411)},
    "gpt-6.2-astra": {"low": (45.7, 0.6617), "medium": (57, 1.6177), "high": (60.3, 2.0739), "xhigh": (61.8, 2.5211),
                      "max": (62.2, 3.9979)},
    "gpt-6.2-sol": {"low": (40.6, 0.1836), "medium": (52.4, 0.4061), "high": (54.8, 0.5636), "xhigh": (55.6, 0.648),
                    "max": (57.3, 1.0144)},
    "gpt-6.1-terra": {"low": (29.4, 0.0713), "medium": (38.1, 0.1688), "high": (42.5, 0.2593), "xhigh": (45.3, 0.4007)},
    "gpt-6-luna": {"low": (9.7, 0.0051), "medium": (18.5, 0.0422), "high": (21.5, 0.0729), "xhigh": (23.5, 0.1041)},
    "gemini-4-carbon": {"low": (54.2, 7.1866), "medium": (58.4, 6.5858), "high": (60.1, 7.7555)},
    "gemini-4-hydrogen": {"low": (26.9, 0.3674), "medium": (41.1, 0.798), "high": (51, 1.8733), "xhigh": (54.1, 3.1602)},
    "gemini-4-argon": {"medium": (47.7, 8.6292), "high": (50.5, 7.0616)},
    "gemini-3.8-flash": {"low": (22.5, None), "medium": (30.1, 2.6064), "high": (30.7, 3.0217)},
    "gemini-4-neon": {"low": (44.1, 0.8819), "medium": (54.9, 1.9046), "high": (59.8, 3.7427), "xhigh": (61.5, 6.4448)},
    "claude-opus-5-5@agy": {"low": (34.8, 0.9755), "medium": (48.3, 2.4511), "high": (51.8, 3.4647)},
    "claude-sonnet-5-5@agy": {"low": (25.6, 0.5113), "medium": (30.9, 0.7807), "high": (41.5, 1.6361)},
}

# the spec table (spec.md, grade rules 4)
SPEC = {
    "claude": {"S": "claude-fable-5-2:medium", "A": "claude-fable-5-2:low", "B": "claude-opus-5-5:medium",
               "C": "claude-sonnet-5-5:medium", "D": "claude-haiku-5-5:medium"},
    "openai": {"S": "gpt-6.2-astra:medium", "A": "gpt-6.2-sol:medium", "B": "gpt-6.2-sol:low", "C": "gpt-6.1-terra:medium",
               "D": "gpt-6-luna:medium"},
    "google": {"S": "gemini-4-neon:high", "A": "gemini-4-neon:medium", "B": "gemini-4-hydrogen:medium",
               "C": "gemini-4-hydrogen:low"},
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
                self.assertEqual("%s:%s" % grading.pick(effective, native, grade, order), expected)

    def test_cost_score_model_order_and_unknown_values(self):
        fable, opus = ("claude-fable-5-2", "low"), ("claude-opus-5-5", "medium")
        for left, right, expected in (
                ((54, 3), (48, 2), opus),
                ((54, 2), (48, 2), fable),
                ((48, 2), (48, 2), fable),
                ((54, None), (48, 9), opus),
                ((54, None), (48, None), fable),
                ((48, None), None, fable),
                (None, None, opus)):
            with self.subTest(left=left, right=right):
                values = {c: v for c, v in ((fable, left), (opus, right)) if v is not None}
                data = self.effective(values)
                self.assertEqual(grading.ladder(data, "claude", "B")[0], expected)

    def test_grade_specific_exclusions_and_efforts(self):
        sonnet = "claude-sonnet-5-5"
        haiku = "claude-haiku-5-5"
        sol = "gpt-6.2-sol"
        data = self.effective({
            (sonnet, "medium"): (45, 0.01), (sonnet, "low"): (30, 0.01),
            (haiku, "high"): (60, 0.01), (sol, "xhigh"): (55, 0.01),
        })
        self.assertEqual(grading.cell_grade(data, sonnet, "medium"), "C")
        self.assertIsNone(grading.cell_grade(data, sonnet, "low"))
        self.assertFalse(grading.eligible(data, sonnet, "medium", "B"))
        self.assertTrue(grading.eligible(data, haiku, "high", "S"))
        self.assertFalse(grading.eligible(data, haiku, "high", "C"))
        self.assertEqual(grading.cell_grade(data, sol, "xhigh"), "S")
        self.assertFalse(grading.eligible(data, sol, "xhigh", "S"))
        self.assertTrue(grading.eligible(data, sol, "xhigh", "S", any_effort=True))

    def test_rank(self):
        self.assertEqual([grading.rank(g) for g in ("S", "A", "B", "C", "D", None, "Z")],
                         [4, 3, 2, 1, 0, -1, -1])


if __name__ == "__main__":
    unittest.main()
