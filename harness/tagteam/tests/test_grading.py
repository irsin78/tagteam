"""grading.py: which cells qualify for a grade, what a grade picks, a cell's own grade (grade-ladder spec, unit G1)."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import grading  # noqa: E402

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


def bench(values=AA):
    """bench.local.json `models` from {model: {effort: (index, cost)}}."""
    out = {}
    for mid, cells in values.items():
        for effort, (idx, cost) in cells.items():
            for metric, value in (("index", idx), ("cost_per_task", cost)):
                if value is not None:
                    out.setdefault(mid, []).append({"source": "artificial_analysis", "metric": metric, "value": value,
                                                    "effort": effort})
    return out


def shipped():
    with open(SHIPPED, encoding="utf-8") as f:
        return json.load(f)


class GradingTest(unittest.TestCase):
    def setUp(self):
        self.m = shipped()
        self.b = bench()

    def idx(self, mid, effort):
        return AA.get(mid, {}).get(effort, (None, None))[0]

    def eligible(self, mid, effort, grade, **kw):
        return grading.eligible(self.m, mid, effort, grade, self.idx(mid, effort), **kw)

    def test_every_spec_table_cell(self):
        self.assertEqual(grading.bench_picks(self.m, self.b), SPEC)

    def test_each_cell_is_the_cheapest_qualifying_one(self):
        for vendor, by_grade in SPEC.items():
            cells = [c for c in grading.vendor_cells(self.m, vendor) if not self.m["models"][c[0]].get("fallback_only")]
            for grade, want in by_grade.items():
                with self.subTest(vendor=vendor, grade=grade):
                    mid, _, effort = want.rpartition(":")
                    cost = AA[mid][effort][1]
                    others = [c for c in cells if c != (mid, effort) and self.eligible(*c, grade)
                              and AA.get(c[0], {}).get(c[1], (None, None))[1] is not None]
                    self.assertTrue(all(AA[c[0]][c[1]][1] > cost for c in others), others)

    def test_floors(self):
        self.assertEqual(self.m["grading"]["floors"], {"S": 55, "A": 52, "B": 40, "C": 26})
        self.assertTrue(self.eligible("gpt-6.2-sol", "medium", "A"))  # 52.4
        self.assertFalse(self.eligible("claude-opus-5-5", "high", "A"))  # 51.8
        self.assertFalse(self.eligible("gemini-4-hydrogen", "low", "B"))  # 26.9
        self.assertTrue(self.eligible("gemini-4-hydrogen", "low", "C"))
        self.assertFalse(grading.eligible(self.m, "gemini-4-hydrogen", "low", "C", 25.9))

    def test_b_starts_at_opus_and_sol(self):
        self.assertFalse(self.eligible("claude-sonnet-5-5", "high", "B"))  # 41.5, above the floor
        self.assertTrue(self.eligible("claude-opus-5-5", "medium", "B"))
        self.assertTrue(self.eligible("claude-fable-5-2", "low", "B"))  # listed before Opus
        self.assertFalse(self.eligible("gpt-6.1-terra", "high", "B"))  # 42.5
        self.assertTrue(self.eligible("gpt-6.2-sol", "low", "B"))
        self.assertTrue(self.eligible("gpt-6.2-astra", "low", "B"))
        self.assertTrue(self.eligible("gemini-4-hydrogen", "medium", "B"))  # google has no min_model
        # a partner follows its maker's rule through its cli_id
        self.assertTrue(self.eligible("claude-opus-5-5@agy", "medium", "B"))
        self.assertFalse(self.eligible("claude-sonnet-5-5@agy", "high", "B"))

    def test_c_excludes_the_bottom_models_and_claude_and_openai_low(self):
        for mid, effort in (("claude-haiku-5-5", "high"), ("gemini-3.8-flash", "high"), ("claude-sonnet-5-5", "low"),
                            ("gpt-6.1-terra", "low"), ("claude-opus-5-5", "low"), ("claude-sonnet-5-5@agy", "low")):
            self.assertFalse(self.eligible(mid, effort, "C"), (mid, effort))
        for mid, effort in (("gemini-4-hydrogen", "low"), ("claude-sonnet-5-5", "medium"), ("gpt-6.1-terra", "medium"),
                            ("claude-sonnet-5-5@agy", "medium")):
            self.assertTrue(self.eligible(mid, effort, "C"), (mid, effort))

    def test_d_is_the_bottom_model_without_low_and_has_no_google(self):
        self.assertEqual(self.m["grading"]["bottom"],
                         {"claude": "claude-haiku-5-5", "openai": "gpt-6-luna", "google": "gemini-3.8-flash"})
        self.assertTrue(self.eligible("claude-haiku-5-5", "medium", "D"))
        self.assertTrue(self.eligible("gpt-6-luna", "medium", "D"))
        self.assertFalse(self.eligible("claude-haiku-5-5", "low", "D"))
        self.assertFalse(self.eligible("gpt-6-luna", "low", "D"))
        self.assertFalse(self.eligible("claude-sonnet-5-5", "medium", "D"))  # not the bottom model
        self.assertFalse(self.eligible("gemini-3.8-flash", "medium", "D"))  # google has no D
        self.assertNotIn("D", grading.bench_picks(self.m, self.b)["google"])

    def test_s_and_a_have_only_the_floor(self):
        self.assertTrue(grading.eligible(self.m, "claude-haiku-5-5", "high", "S", 60))
        self.assertTrue(grading.eligible(self.m, "claude-sonnet-5-5", "low", "A", 53))

    def test_xhigh_and_max_are_outside_the_efforts(self):
        self.assertFalse(self.eligible("gpt-6.2-sol", "xhigh", "S"))
        self.assertTrue(self.eligible("gpt-6.2-sol", "xhigh", "S", any_effort=True))
        self.assertEqual(grading.cell_grade(self.m, "gpt-6.2-sol", "xhigh", 55.6), "S")  # graded for a raise

    def test_cell_grade_is_the_highest_qualifying_grade(self):
        for (mid, effort), want in ((("claude-fable-5-2", "medium"), "S"), (("claude-fable-5-2", "low"), "A"),
                                    (("claude-opus-5-5", "high"), "B"), (("claude-sonnet-5-5", "high"), "C"),
                                    (("claude-haiku-5-5", "high"), "D"), (("claude-haiku-5-5", "low"), None),
                                    (("claude-opus-5-5", "low"), None), (("gemini-3.8-flash", "medium"), None),
                                    (("claude-sonnet-5-5", "xhigh"), "C"), (("claude-sonnet-5-5", "max"), "A")):
            self.assertEqual(grading.cell_grade(self.m, mid, effort, self.idx(mid, effort)), want, (mid, effort))
        # no index: the committed grade
        self.assertEqual(grading.cell_grade(self.m, "gemini-4-argon", "low"), self.m["models"]["gemini-4-argon"]["grades"]["low"])

    def test_shipped_grades_and_ladders_are_the_benchmarks(self):
        """models.json grades and defaults are the committed result of these rules on the 2026-11-29 benchmark."""
        self.assertEqual(grading.bench_grades(self.m, self.b), {mid: m["grades"] for mid, m in self.m["models"].items()})
        for vendor, by_grade in self.m["defaults"].items():
            for grade, entries in by_grade.items():
                self.assertEqual(["%s:%s" % c for c in grading.bench_ladder(self.m, self.b, vendor, grade)], entries,
                                 (vendor, grade))
                if vendor in SPEC and grade in SPEC[vendor]:
                    self.assertEqual(entries[0], SPEC[vendor][grade])
        self.assertEqual(set(self.m["defaults"]["google"]), {"S", "A", "B", "C"})

    def test_pick_order(self):
        m = self.m
        cells = [("claude-opus-5-5", "medium"), ("claude-fable-5-2", "low")]
        # cheapest; equal cost: higher index; equal both: models.json order
        self.assertEqual(grading.pick(m, cells, "B", {cells[0]: (48, 2.0), cells[1]: (54, 3.0)}), cells[0])
        self.assertEqual(grading.pick(m, cells, "B", {cells[0]: (48, 2.0), cells[1]: (54, 2.0)}), cells[1])
        self.assertEqual(grading.pick(m, cells, "B", {cells[0]: (54, 2.0), cells[1]: (54, 2.0)}), cells[1])
        # a cell without cost only when no qualifying cell has one
        self.assertEqual(grading.pick(m, cells, "B", {cells[0]: (48, 9.0), cells[1]: (54, None)}), cells[0])
        self.assertEqual(grading.pick(m, cells, "B", {cells[0]: (48, None), cells[1]: (54, None)}), cells[1])
        # no index at all: the ladder hint, then the committed grade closest to the requested one
        self.assertEqual(grading.pick(m, cells, "B", {}, [cells[1]]), cells[1])
        self.assertEqual(grading.pick(m, cells, "B", {}), cells[0])  # Opus medium is B, Fable low is A
        # nothing qualifies
        self.assertIsNone(grading.pick(m, [("claude-sonnet-5-5", "high")], "B", {}))
        self.assertIsNone(grading.pick(m, [], "S", {}))

    def test_rank(self):
        self.assertEqual([grading.rank(g) for g in ("S", "A", "B", "C", "D", None, "Z")], [4, 3, 2, 1, 0, -1, -1])


if __name__ == "__main__":
    unittest.main()
