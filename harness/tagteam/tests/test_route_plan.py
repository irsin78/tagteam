"""Plan gating: a model's min_plan against the vendor's plan (named in models.local.json, or inferred for google)."""
import json
import os
import sys
import unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import route  # noqa: E402
from test_route import RouteBase  # noqa: E402

CARBON = "gemini-4-carbon"
HELIUM = "gemini-helium"
CARBON_IDS = ["gemini-4-carbon-low", "gemini-4-carbon-medium", "gemini-4-carbon-high"]
PRO_IDS = ["gemini-helium-low", "gemini-helium-medium", "gemini-helium-high", "gemini-helium-xhigh",
           "gemini-3.8-flash-low", "gemini-3.8-flash-medium", "gemini-3.8-flash-high"]
# ids of the retired Flash: no registered model, so a list of only these holds no Pro-class id
FLASH_IDS = ["gemini-3.8-flash-low", "gemini-3.8-flash-medium", "gemini-3.8-flash-high"]
EXH = {"since": "2020-01-01T00:00:00Z", "evidence": "x", "source": "manual"}

# Frozen from the router before plan gating (tagteam template 038353d: route.py and models.json), fresh Pro-class google list,
# every host, role, author, grade (default, S, B) and orchestrator cap (none, Sonnet low): `host/role/author/grade/cap model:effort:launch`.
# Regenerated for the grading floors S 57.85 / A 49.05 / B 32.5 and B cap 2.5 (b-class-opus): the only changed cells are the claude
# B picks, which moved from claude-sonnet-5-5 high to claude-opus-5-5 medium (Opus medium, cost 2.45, is now grade B and fits the cap);
# before that (floors-ceiling, S 57.85 / A 46.5 / B 32.5) the S picks of openai moved from gpt-6.2-sol high to gpt-6.2-astra high;
# plan gating is unchanged.
# Regenerated for gpt-6.3-astra replacing gpt-6.2-astra (same grades): only the id in the astra cells changed.
# Regenerated for the grade ladder (grade-ladder G1: a grade picks its cheapest qualifying cell among low/medium/high, floors
# S 55 / A 52 / B 40 / C 26, no caps): S picks moved from high to medium (astra, fable); google A cells that took hydrogen xhigh
# now go to openai sol medium or claude fable low (xhigh is never a grade's pick and hydrogen high is B); read picks moved from
# haiku high / sonnet low / terra low / flash low to sonnet medium / terra medium / hydrogen low (C excludes the bottom models
# and claude's and openai's low); no cell uses xhigh or max. Then (G2) the agent definitions were set to the new picks
# (designer fable low, claude reader sonnet medium, codex reader terra medium): those cells launch the definition as a subagent.
# Then the agy review floor A was removed: the agy review cells at grade B are routed at B like on the other hosts.
# Regenerated for AA Index v5.1 (floors S 58 / A 54 / B 40 / C 28, S only for each maker's top model, no C for google's own
# models, so google has no S or C cell) and Gemini Helium replacing Hydrogen (Argon and 3.8 Flash retired): the Pro-class
# list is now Helium and Flash ids, and Carbon (min_plan pro) shows up as the google A pick (Carbon high) when it is offered.
# Regenerated for Claude 5.6 (Fable 5.2 a `candidate`, no restriction on B, low never automatic): only the claude cells changed.
# S fable high -> opus medium, A fable medium -> sonnet high, B opus medium -> sonnet medium, C sonnet medium (5.5 -> 5.6); a read
# at B on the claude host now equals the reader definition's pin and launches it as a subagent.
# Regenerated for the 5.6 model rules (S only at high or above, A excludes the model that serves B, every low cell excluded except
# Sonnet 5.6 low at C): again only the claude cells changed, substituted by the rules and not copied from the router:
# S opus high, A opus medium, B sonnet medium, C sonnet low. The designer definition pins opus medium and the reader sonnet low, so
# those picks (and no others) launch as a subagent on the claude host; a Sonnet low pick is not over the cap of Sonnet low.
FROZEN_PRO_LIST = """
claude-desktop/design/-/-/- claude-opus-5-6:medium:session
claude-desktop/design/-/-/cap claude-opus-5-6:medium:run
claude-desktop/design/-/S/- claude-opus-5-6:high:session
claude-desktop/design/-/S/cap claude-opus-5-6:high:run
claude-desktop/design/-/B/- claude-sonnet-5-6:medium:session
claude-desktop/design/-/B/cap claude-sonnet-5-6:medium:run
claude-desktop/implement/-/-/- claude-sonnet-5-6:medium:session
claude-desktop/implement/-/-/cap claude-sonnet-5-6:medium:run
claude-desktop/implement/-/S/- claude-opus-5-6:high:session
claude-desktop/implement/-/S/cap claude-opus-5-6:high:run
claude-desktop/implement/-/B/- claude-sonnet-5-6:medium:session
claude-desktop/implement/-/B/cap claude-sonnet-5-6:medium:run
claude-desktop/review/claude/-/- gpt-6.3-astra:medium:run
claude-desktop/review/claude/-/cap gpt-6.3-astra:medium:run
claude-desktop/review/claude/S/- gpt-6.3-astra:high:run
claude-desktop/review/claude/S/cap gpt-6.3-astra:high:run
claude-desktop/review/claude/B/- gpt-6.2-sol:medium:run
claude-desktop/review/claude/B/cap gpt-6.2-sol:medium:run
claude-desktop/review/openai/-/- claude-opus-5-6:medium:session
claude-desktop/review/openai/-/cap claude-opus-5-6:medium:run
claude-desktop/review/openai/S/- claude-opus-5-6:high:session
claude-desktop/review/openai/S/cap claude-opus-5-6:high:run
claude-desktop/review/openai/B/- claude-sonnet-5-6:medium:session
claude-desktop/review/openai/B/cap claude-sonnet-5-6:medium:run
claude-desktop/review/google/-/- claude-opus-5-6:medium:session
claude-desktop/review/google/-/cap claude-opus-5-6:medium:run
claude-desktop/review/google/S/- claude-opus-5-6:high:session
claude-desktop/review/google/S/cap claude-opus-5-6:high:run
claude-desktop/review/google/B/- claude-sonnet-5-6:medium:session
claude-desktop/review/google/B/cap claude-sonnet-5-6:medium:run
claude-desktop/read/-/-/- claude-sonnet-5-6:low:session
claude-desktop/read/-/-/cap claude-sonnet-5-6:low:session
claude-desktop/read/-/S/- claude-opus-5-6:high:session
claude-desktop/read/-/S/cap claude-opus-5-6:high:run
claude-desktop/read/-/B/- claude-sonnet-5-6:medium:session
claude-desktop/read/-/B/cap claude-sonnet-5-6:medium:run
claude-desktop/translate/-/-/- gemini-helium:medium:run
claude-desktop/translate/-/-/cap gemini-helium:medium:run
claude-desktop/translate/-/S/- gpt-6.3-astra:high:run
claude-desktop/translate/-/S/cap gpt-6.3-astra:high:run
claude-desktop/translate/-/B/- gemini-helium:medium:run
claude-desktop/translate/-/B/cap gemini-helium:medium:run
claude/design/-/-/- claude-opus-5-6:medium:subagent
claude/design/-/-/cap claude-opus-5-6:medium:subagent
claude/design/-/S/- claude-opus-5-6:high:run
claude/design/-/S/cap claude-opus-5-6:high:run
claude/design/-/B/- claude-sonnet-5-6:medium:run
claude/design/-/B/cap claude-sonnet-5-6:medium:run
claude/implement/-/-/- claude-sonnet-5-6:medium:subagent
claude/implement/-/-/cap claude-sonnet-5-6:medium:subagent
claude/implement/-/S/- claude-opus-5-6:high:run
claude/implement/-/S/cap claude-opus-5-6:high:run
claude/implement/-/B/- claude-sonnet-5-6:medium:subagent
claude/implement/-/B/cap claude-sonnet-5-6:medium:subagent
claude/review/claude/-/- gpt-6.3-astra:medium:run
claude/review/claude/-/cap gpt-6.3-astra:medium:run
claude/review/claude/S/- gpt-6.3-astra:high:run
claude/review/claude/S/cap gpt-6.3-astra:high:run
claude/review/claude/B/- gpt-6.2-sol:medium:run
claude/review/claude/B/cap gpt-6.2-sol:medium:run
claude/review/openai/-/- claude-opus-5-6:medium:run
claude/review/openai/-/cap claude-opus-5-6:medium:run
claude/review/openai/S/- claude-opus-5-6:high:run
claude/review/openai/S/cap claude-opus-5-6:high:run
claude/review/openai/B/- claude-sonnet-5-6:medium:run
claude/review/openai/B/cap claude-sonnet-5-6:medium:run
claude/review/google/-/- claude-opus-5-6:medium:run
claude/review/google/-/cap claude-opus-5-6:medium:run
claude/review/google/S/- claude-opus-5-6:high:run
claude/review/google/S/cap claude-opus-5-6:high:run
claude/review/google/B/- claude-sonnet-5-6:medium:run
claude/review/google/B/cap claude-sonnet-5-6:medium:run
claude/read/-/-/- claude-sonnet-5-6:low:subagent
claude/read/-/-/cap claude-sonnet-5-6:low:subagent
claude/read/-/S/- claude-opus-5-6:high:run
claude/read/-/S/cap claude-opus-5-6:high:run
claude/read/-/B/- claude-sonnet-5-6:medium:run
claude/read/-/B/cap claude-sonnet-5-6:medium:run
claude/translate/-/-/- gemini-helium:medium:run
claude/translate/-/-/cap gemini-helium:medium:run
claude/translate/-/S/- gpt-6.3-astra:high:run
claude/translate/-/S/cap gpt-6.3-astra:high:run
claude/translate/-/B/- gemini-helium:medium:run
claude/translate/-/B/cap gemini-helium:medium:run
codex/design/-/-/- gpt-6.3-astra:medium:subagent
codex/design/-/-/cap gpt-6.3-astra:medium:subagent
codex/design/-/S/- gpt-6.3-astra:high:subagent
codex/design/-/S/cap gpt-6.3-astra:high:subagent
codex/design/-/B/- gpt-6.2-sol:medium:subagent
codex/design/-/B/cap gpt-6.2-sol:medium:subagent
codex/implement/-/-/- gpt-6.2-sol:medium:subagent
codex/implement/-/-/cap gpt-6.2-sol:medium:subagent
codex/implement/-/S/- gpt-6.3-astra:high:subagent
codex/implement/-/S/cap gpt-6.3-astra:high:subagent
codex/implement/-/B/- gpt-6.2-sol:medium:subagent
codex/implement/-/B/cap gpt-6.2-sol:medium:subagent
codex/review/claude/-/- gpt-6.3-astra:medium:run
codex/review/claude/-/cap gpt-6.3-astra:medium:run
codex/review/claude/S/- gpt-6.3-astra:high:run
codex/review/claude/S/cap gpt-6.3-astra:high:run
codex/review/claude/B/- gpt-6.2-sol:medium:run
codex/review/claude/B/cap gpt-6.2-sol:medium:run
codex/review/openai/-/- claude-opus-5-6:medium:run
codex/review/openai/-/cap claude-opus-5-6:medium:run
codex/review/openai/S/- claude-opus-5-6:high:run
codex/review/openai/S/cap claude-opus-5-6:high:run
codex/review/openai/B/- claude-sonnet-5-6:medium:run
codex/review/openai/B/cap claude-sonnet-5-6:medium:run
codex/review/google/-/- gpt-6.3-astra:medium:run
codex/review/google/-/cap gpt-6.3-astra:medium:run
codex/review/google/S/- gpt-6.3-astra:high:run
codex/review/google/S/cap gpt-6.3-astra:high:run
codex/review/google/B/- gpt-6.2-sol:medium:run
codex/review/google/B/cap gpt-6.2-sol:medium:run
codex/read/-/-/- gpt-6.1-terra:medium:subagent
codex/read/-/-/cap gpt-6.1-terra:medium:subagent
codex/read/-/S/- gpt-6.3-astra:high:subagent
codex/read/-/S/cap gpt-6.3-astra:high:subagent
codex/read/-/B/- gpt-6.2-sol:medium:subagent
codex/read/-/B/cap gpt-6.2-sol:medium:subagent
codex/translate/-/-/- gemini-helium:medium:run
codex/translate/-/-/cap gemini-helium:medium:run
codex/translate/-/S/- gpt-6.3-astra:high:subagent
codex/translate/-/S/cap gpt-6.3-astra:high:subagent
codex/translate/-/B/- gemini-helium:medium:run
codex/translate/-/B/cap gemini-helium:medium:run
agy/design/-/-/- gpt-6.3-astra:medium:run
agy/design/-/-/cap gpt-6.3-astra:medium:run
agy/design/-/S/- gpt-6.3-astra:high:run
agy/design/-/S/cap gpt-6.3-astra:high:run
agy/design/-/B/- gemini-helium:medium:run
agy/design/-/B/cap gemini-helium:medium:run
agy/implement/-/-/- gemini-helium:medium:run
agy/implement/-/-/cap gemini-helium:medium:run
agy/implement/-/S/- gpt-6.3-astra:high:run
agy/implement/-/S/cap gpt-6.3-astra:high:run
agy/implement/-/B/- gemini-helium:medium:run
agy/implement/-/B/cap gemini-helium:medium:run
agy/review/claude/-/- gpt-6.3-astra:medium:run
agy/review/claude/-/cap gpt-6.3-astra:medium:run
agy/review/claude/S/- gpt-6.3-astra:high:run
agy/review/claude/S/cap gpt-6.3-astra:high:run
agy/review/claude/B/- gemini-helium:medium:run
agy/review/claude/B/cap gemini-helium:medium:run
agy/review/openai/-/- claude-opus-5-6:medium:run
agy/review/openai/-/cap claude-opus-5-6:medium:run
agy/review/openai/S/- claude-opus-5-6:high:run
agy/review/openai/S/cap claude-opus-5-6:high:run
agy/review/openai/B/- gemini-helium:medium:run
agy/review/openai/B/cap gemini-helium:medium:run
agy/review/google/-/- gpt-6.3-astra:medium:run
agy/review/google/-/cap gpt-6.3-astra:medium:run
agy/review/google/S/- gpt-6.3-astra:high:run
agy/review/google/S/cap gpt-6.3-astra:high:run
agy/review/google/B/- gpt-6.2-sol:medium:run
agy/review/google/B/cap gpt-6.2-sol:medium:run
agy/read/-/-/- gpt-6.1-terra:medium:run
agy/read/-/-/cap gpt-6.1-terra:medium:run
agy/read/-/S/- gpt-6.3-astra:high:run
agy/read/-/S/cap gpt-6.3-astra:high:run
agy/read/-/B/- gemini-helium:medium:run
agy/read/-/B/cap gemini-helium:medium:run
agy/translate/-/-/- gemini-helium:medium:run
agy/translate/-/-/cap gemini-helium:medium:run
agy/translate/-/S/- gpt-6.3-astra:high:run
agy/translate/-/S/cap gpt-6.3-astra:high:run
agy/translate/-/B/- gemini-helium:medium:run
agy/translate/-/B/cap gemini-helium:medium:run
"""

# differences from FROZEN_PRO_LIST with openai's pool exhausted
OPENAI_EXHAUSTED_DIFF = """
claude-desktop/review/claude/-/- exit3
claude-desktop/review/claude/-/cap exit3
claude-desktop/review/claude/S/- exit3
claude-desktop/review/claude/S/cap exit3
claude-desktop/review/claude/B/- gemini-helium:medium:run
claude-desktop/review/claude/B/cap gemini-helium:medium:run
claude-desktop/translate/-/S/- claude-opus-5-6:high:session
claude-desktop/translate/-/S/cap claude-opus-5-6:high:run
claude/review/claude/-/- exit3
claude/review/claude/-/cap exit3
claude/review/claude/S/- exit3
claude/review/claude/S/cap exit3
claude/review/claude/B/- gemini-helium:medium:run
claude/review/claude/B/cap gemini-helium:medium:run
claude/translate/-/S/- claude-opus-5-6:high:run
claude/translate/-/S/cap claude-opus-5-6:high:run
codex/design/-/-/- claude-opus-5-6:medium:run
codex/design/-/-/cap claude-opus-5-6:medium:run
codex/design/-/S/- claude-opus-5-6:high:run
codex/design/-/S/cap claude-opus-5-6:high:run
codex/design/-/B/- claude-sonnet-5-6:medium:run
codex/design/-/B/cap claude-sonnet-5-6:medium:run
codex/implement/-/-/- claude-sonnet-5-6:medium:run
codex/implement/-/-/cap claude-sonnet-5-6:medium:run
codex/implement/-/S/- claude-opus-5-6:high:run
codex/implement/-/S/cap claude-opus-5-6:high:run
codex/implement/-/B/- claude-sonnet-5-6:medium:run
codex/implement/-/B/cap claude-sonnet-5-6:medium:run
codex/review/claude/-/- exit3
codex/review/claude/-/cap exit3
codex/review/claude/S/- exit3
codex/review/claude/S/cap exit3
codex/review/claude/B/- gemini-helium:medium:run
codex/review/claude/B/cap gemini-helium:medium:run
codex/review/google/-/- claude-opus-5-6:medium:run
codex/review/google/-/cap claude-opus-5-6:medium:run
codex/review/google/S/- claude-opus-5-6:high:run
codex/review/google/S/cap claude-opus-5-6:high:run
codex/review/google/B/- claude-sonnet-5-6:medium:run
codex/review/google/B/cap claude-sonnet-5-6:medium:run
codex/read/-/-/- claude-sonnet-5-6:low:run
codex/read/-/-/cap claude-sonnet-5-6:low:run
codex/read/-/S/- claude-opus-5-6:high:run
codex/read/-/S/cap claude-opus-5-6:high:run
codex/read/-/B/- claude-sonnet-5-6:medium:run
codex/read/-/B/cap claude-sonnet-5-6:medium:run
codex/translate/-/S/- claude-opus-5-6:high:run
codex/translate/-/S/cap claude-opus-5-6:high:run
agy/design/-/-/- claude-opus-5-6:medium:run
agy/design/-/-/cap claude-opus-5-6:medium:run
agy/design/-/S/- claude-opus-5-6:high:run
agy/design/-/S/cap claude-opus-5-6:high:run
agy/implement/-/S/- claude-opus-5-6:high:run
agy/implement/-/S/cap claude-opus-5-6:high:run
agy/review/claude/-/- exit3
agy/review/claude/-/cap exit3
agy/review/claude/S/- exit3
agy/review/claude/S/cap exit3
agy/review/google/-/- claude-opus-5-6:medium:run
agy/review/google/-/cap claude-opus-5-6:medium:run
agy/review/google/S/- claude-opus-5-6:high:run
agy/review/google/S/cap claude-opus-5-6:high:run
agy/review/google/B/- claude-sonnet-5-6:medium:run
agy/review/google/B/cap claude-sonnet-5-6:medium:run
agy/read/-/-/- claude-sonnet-5-6:low:run
agy/read/-/-/cap claude-sonnet-5-6:low:run
agy/read/-/S/- claude-opus-5-6:high:run
agy/read/-/S/cap claude-opus-5-6:high:run
agy/translate/-/S/- claude-opus-5-6:high:run
agy/translate/-/S/cap claude-opus-5-6:high:run
"""

# differences from FROZEN_PRO_LIST when Carbon is offered: a fresh list with Carbon ids (google inferred pro with the shipped
# min_plan pro, ultra with the test's min_plan ultra; the cells are the same)
ULTRA_DIFF_TEXT = """
agy/design/-/-/- gemini-4-carbon:high:run
agy/design/-/-/cap gemini-4-carbon:high:run
agy/review/claude/-/- gemini-4-carbon:high:run
agy/review/claude/-/cap gemini-4-carbon:high:run
agy/review/openai/-/- gemini-4-carbon:high:run
agy/review/openai/-/cap gemini-4-carbon:high:run
"""

# differences from FROZEN_PRO_LIST when google is named max (or, with the shipped min_plan pro, pro) with no list (Carbon and Neon
# offered; Neon heads defaults.google.A; google has no S cell)
ULTRA_NAMED_DIFF_TEXT = """
agy/design/-/-/- gemini-4-neon:high:run
agy/design/-/-/cap gemini-4-neon:high:run
agy/review/claude/-/- gemini-4-neon:high:run
agy/review/claude/-/cap gemini-4-neon:high:run
agy/review/openai/-/- gemini-4-neon:high:run
agy/review/openai/-/cap gemini-4-neon:high:run
"""


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class PlanBase(RouteBase):
    # True: the test's copy of models.json gives Carbon min_plan ultra, so the ultra gating keeps a model to act on (the shipped
    # models.json has none since agy 1.5.20 offers Carbon on the Pro plan).
    ULTRA_CARBON = False

    def setUp(self):
        super().setUp()
        if self.ULTRA_CARBON:
            self.models_edit(lambda d: d["models"][CARBON].update(min_plan="ultra"))

    def models(self):
        with open(os.path.join(self.cfg, "models.json"), encoding="utf-8") as f:
            return json.load(f)

    def table(self, hosts=route.HOSTS):
        """The routes of every host, role, author, grade and orchestrator cell: {cell: (exit code, result)}."""
        out = {}
        for host in hosts:
            for role in route.ROLES:
                for author in ((None,) if role != "review" else ("claude", "openai", "google")):
                    for grade in (None, "S", "A", "B", "C"):
                        extra = ["--grade", grade] if grade else []
                        if author:
                            extra += ["--author-vendor", author] + ([] if grade else ["--grade", "A"])
                        for orch in ((), ("--orchestrator-model", "claude-sonnet-5-6", "--orchestrator-effort", "low")):
                            out[(host, role, author, grade, orch)] = self.go("--role", role, "--json", "--host", host, *extra, *orch)
        return out

    def picked(self, table):
        return {r["model"] for code, r in table.values() if code == 0}


class RegistryTest(PlanBase):
    def test_only_carbon_is_gated_and_needs_pro(self):
        with open(os.path.join(os.path.dirname(HERE), "models.json"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual({mid: m["min_plan"] for mid, m in data["models"].items() if "min_plan" in m}, {CARBON: "pro"})
        self.assertEqual(route.min_plan(data["models"][CARBON]), "pro")
        self.assertEqual(route.min_plan(data["models"][HELIUM]), "free")
        self.assertFalse(route.Router(data, {}, {}).ultra_ids("google"))  # no shipped model needs ultra

    def test_plan_levels_are_ordered(self):
        lv = route.PLAN_LEVELS
        self.assertTrue(lv["none"] < lv["free"] < lv["pro"] < lv["ultra"])


class PlanNamedTest(PlanBase):
    ULTRA_CARBON = True

    def router(self, local):
        return route.Router(self.models(), local, {})

    def test_named_plans_and_max_reads_as_ultra(self):
        for named, want in (("none", "none"), ("free", "free"), ("pro", "pro"), ("ultra", "ultra"), ("max", "ultra")):
            self.assertEqual(self.router({"plans": {"google": named, "claude": named}}).plan("google"), want)
            self.assertEqual(self.router({"plans": {"claude": named}}).plan("claude"), want)

    def test_unnamed_plans(self):
        r = self.router({})
        self.assertEqual(r.plan("claude"), "pro")
        self.assertEqual(r.plan("openai"), "pro")
        self.assertEqual(r.plan("google"), "free")  # no fresh list: free, for google only

    def test_plan_below_follows_the_levels(self):
        for named, below in (("free", True), ("pro", True), ("ultra", False), ("max", False)):
            r = self.router({"plans": {"google": named}})
            self.assertIs(r.plan_below(CARBON), below, named)
            self.assertIs(r.usable(CARBON, "high"), not below, named)
            self.assertFalse(r.plan_below(HELIUM), named)
        self.assertFalse(self.router({"plans": {"google": "none"}}).usable(HELIUM, "high"))

    def test_acceptance_3_a_named_ultra_or_max_offers_carbon_without_a_list(self):
        for named in ("ultra", "max"):
            with self.subTest(named):
                self.local({"plans": {"google": named}})
                code, r = self.go("--role", "design", "--grade", "A", "--json", "--host", "agy")
                # defaults.google.A starts with Neon high
                self.assertEqual((code, r["model"], r["effort"]), (0, "gemini-4-neon", "high"))
                self.assertNotIn("plan_free_last:google", r["reason"])
                self.override(defaults={"google": {"A": [CARBON + ":high", "gemini-4-neon:high"]}})
                code, r = self.go("--role", "design", "--grade", "A", "--json", "--host", "agy")
                self.assertEqual((code, r["model"], r["effort"]), (0, CARBON, "high"))  # the first override entry
                os.remove(os.path.join(self.cfg, "models.override.json"))
        for named in ("pro", "free"):
            with self.subTest(named):
                self.local({"plans": {"google": named}})
                self.assertNotIn(CARBON, self.picked(self.table(("agy", "codex"))))


class InferenceTest(PlanBase):
    ULTRA_CARBON = True

    def router(self, ids, checked=None, plans=None):
        entry = {"ids": ids}
        if checked is not False:
            entry["checked"] = checked or today()
        local = {"available": {"google": entry}}
        if plans:
            local["plans"] = plans
        return route.Router(self.models(), local, {})

    def test_a_list_with_an_ultra_only_id_is_ultra(self):
        for ids in (CARBON_IDS, PRO_IDS + CARBON_IDS[:1], FLASH_IDS + ["gemini-4-carbon-high"]):
            self.assertEqual(self.router(ids).plan("google"), "ultra", ids)

    def test_a_list_with_a_pro_class_id_and_no_ultra_id_is_pro(self):
        self.assertEqual(self.router(PRO_IDS).plan("google"), "pro")
        self.assertEqual(self.router(FLASH_IDS + ["gemini-pro-orchestrator-neon"]).plan("google"), "pro")

    def test_a_list_with_neither_is_free(self):
        self.assertEqual(self.router(FLASH_IDS).plan("google"), "free")

    def test_no_fresh_list_is_free(self):
        for kw in ({"checked": "2020-01-01"}, {"checked": False}, {"checked": "nope"}):
            self.assertEqual(self.router(PRO_IDS + CARBON_IDS, **kw).plan("google"), "free", kw)
        self.assertEqual(route.Router(self.models(), {}, {}).plan("google"), "free")

    def test_a_fresh_empty_list_is_free(self):
        self.assertEqual(self.router([]).plan("google"), "free")
        self.assertEqual(self.router([], plans={"google": "pro"}).plan("google"), "pro")  # a named plan still wins

    def test_a_named_plan_wins_over_the_list(self):
        self.assertEqual(self.router(CARBON_IDS, plans={"google": "pro"}).plan("google"), "pro")
        self.assertEqual(self.router(FLASH_IDS, plans={"google": "max"}).plan("google"), "ultra")

    def test_a_list_with_only_a_registered_model_below_b_is_free(self):
        # every shipped google model reaches B, so the test's copy registers one that does not: its ids are no Pro-class evidence
        self.models_edit(lambda d: d["models"].update({"gemini-sample-lite": {
            "vendor": "google", "label": "Gemini Sample Lite", "grades": {"low": None, "medium": "C", "high": "C"}}}))
        lite = ["gemini-sample-lite-low", "gemini-sample-lite-medium", "gemini-sample-lite-high"]
        self.assertEqual(self.router(lite).plan("google"), "free")
        self.assertEqual(self.router(lite + ["gemini-helium-high"]).plan("google"), "pro")  # a model that reaches B is

    def test_a_partner_id_is_no_evidence(self):
        self.assertEqual(self.router(FLASH_IDS + ["claude-opus-5-5-high", "claude-sonnet-5-5-medium"]).plan("google"), "free")

    def test_other_vendors_are_not_inferred(self):
        r = route.Router(self.models(),
                         {"available": {"claude": {"ids": ["claude-haiku-5-5"], "checked": today()},
                                        "openai": {"ids": ["gpt-6-luna"], "checked": today()}}}, {})
        self.assertEqual((r.plan("claude"), r.plan("openai")), ("pro", "pro"))


class CarbonNeverPickedTest(PlanBase):
    """Acceptance 1: no list or a stale list, no named plan: Carbon is not picked on any host, role or exhaustion set. Carbon is
    ultra-only in the test's copy of models.json, so a named pro plan excludes it too."""
    ULTRA_CARBON = True

    def states(self):
        yield "no file content", {}
        yield "stale list with carbon ids", {"available": {"google": {"checked": "2020-01-01", "ids": PRO_IDS + CARBON_IDS}}}
        yield "undated list with carbon ids", {"available": {"google": {"ids": PRO_IDS + CARBON_IDS}}}
        yield "other vendors listed", {"available": {"claude": {"ids": ["claude-opus-5-6"], "checked": today()}}}
        yield "pro plan", {"plans": {"google": "pro"}}
        yield "pro plan and a carbon list", {"plans": {"google": "pro"}, "available": {"google": {"ids": PRO_IDS + CARBON_IDS}}}

    def exhaustion_sets(self):
        yield ()
        for pool in ("claude", "openai", "google", "google-partner"):
            yield (pool,)
        yield ("claude", "openai")
        yield ("openai", "google")

    def test_never_picked(self):
        for name, local in self.states():
            for pools in self.exhaustion_sets():
                with self.subTest(name, exhausted=pools):
                    self.local(local, stamp=False, plan_default=False)
                    self.exhausted(**{p: dict(EXH, until="2999-01-01T00:00:00Z") for p in pools})
                    self.assertNotIn(CARBON, self.picked(self.table()))

    def test_a_role_pin_of_carbon_falls_back(self):
        self.local({"roles": {"design": {"model": CARBON, "effort": "high"}}}, plan_default=False)
        code, r = self.go("--role", "design", "--json", "--host", "agy", "--grade", "S")
        self.assertEqual(code, 0)
        self.assertNotEqual(r["model"], CARBON)
        self.assertIn("override_unusable", r["reason"])
        self.assertIn("plan_below:" + CARBON, r["reason"])
        self.assertNotIn("user_override", r["reason"])
        self.local({"plans": {"google": "pro"}, "roles": {"design": {"model": CARBON, "effort": "high"}}})
        self.assertIn("override_unusable", self.go("--role", "design", "--json", "--host", "agy")[1]["reason"])
        self.local({"plans": {"google": "ultra"}, "roles": {"design": {"model": CARBON, "effort": "high"}}})
        code, r = self.go("--role", "design", "--json", "--host", "agy")
        self.assertEqual(r["model"], CARBON)
        self.assertIn("user_override", r["reason"])

    def test_a_task_pin_of_carbon_falls_back_as_unavailable(self):
        task = {"tasks": {"deep": {"about": "x", "base": "design", "model": CARBON, "effort": "high"}}}
        self.local(task, plan_default=False)
        code, r = self.go("--task", "deep", "--json", "--host", "agy")
        self.assertEqual(code, 0)
        self.assertFalse(r["task_applied"])
        self.assertIn("task_fallback:unavailable:" + CARBON, r["reason"])
        self.assertNotEqual(r["model"], CARBON)
        self.local(dict(task, plans={"google": "max"}))
        code, r = self.go("--task", "deep", "--json", "--host", "agy")
        self.assertEqual((r["model"], r["task_applied"]), (CARBON, True))


class AcceptanceTwoTest(PlanBase):
    ULTRA_CARBON = True

    def test_a_list_with_carbon_ids_infers_ultra_and_carbon_can_be_picked(self):
        self.local({"available": {"google": {"ids": PRO_IDS + CARBON_IDS}}})
        code, r = self.go("--role", "design", "--grade", "A", "--json", "--host", "agy")
        self.assertEqual((code, r["model"], r["effort"]), (0, CARBON, "high"))  # the A ladder: Neon is not offered
        self.assertNotIn("plan_free_last:google", r["reason"])
        self.assertIn(CARBON, self.picked(self.table()))

    def test_carbon_stays_unpicked_when_the_list_does_not_offer_it_at_that_effort(self):
        self.local({"available": {"google": {"ids": PRO_IDS + ["gemini-4-carbon-medium"]}}})
        self.override(defaults={"google": {"B": [CARBON + ":medium"]}})
        code, r = self.go("--role", "design", "--grade", "B", "--json", "--host", "agy")
        self.assertEqual((code, r["model"], r["effort"]), (0, CARBON, "medium"))  # Carbon medium is grade B
        code, r = self.go("--role", "design", "--grade", "A", "--json", "--host", "agy")
        self.assertNotEqual(r["model"], CARBON)  # the list offers no A effort of Carbon


class CarbonOnProTest(PlanBase):
    """The shipped models.json: Carbon needs the Pro plan (agy 1.5.20 offers it there). A named pro plan or a fresh list with
    Carbon ids (inferred pro) makes it usable; no fresh list and no named plan is free and keeps it out."""

    def router(self, local):
        return route.Router(self.models(), local, {})

    def test_named_pro_offers_carbon(self):
        for named in ("pro", "ultra", "max"):
            r = self.router({"plans": {"google": named}})
            self.assertFalse(r.plan_below(CARBON), named)
            self.assertTrue(r.usable(CARBON, "high"), named)
        for named in ("free", "none"):
            self.assertFalse(self.router({"plans": {"google": named}}).usable(CARBON, "high"), named)

    def test_a_fresh_list_with_carbon_ids_is_pro_and_offers_carbon(self):
        for ids in (CARBON_IDS, FLASH_IDS + ["gemini-4-carbon-high"], PRO_IDS + CARBON_IDS):
            r = self.router({"available": {"google": {"ids": ids, "checked": today()}}})
            self.assertEqual(r.plan("google"), "pro", ids)
            self.assertTrue(r.usable(CARBON, "high"), ids)
        self.local({"available": {"google": {"ids": PRO_IDS + CARBON_IDS}}})
        code, r = self.go("--role", "design", "--grade", "A", "--json", "--host", "agy")
        self.assertEqual((code, r["model"], r["effort"]), (0, CARBON, "high"))
        self.assertNotIn("plan_free_last:google", r["reason"])

    def test_no_fresh_list_is_free_and_excludes_carbon(self):
        for local in ({}, {"available": {"google": {"checked": "2020-01-01", "ids": PRO_IDS + CARBON_IDS}}},
                      {"available": {"google": {"ids": PRO_IDS + CARBON_IDS}}}):
            with self.subTest(local):
                r = self.router(local)
                self.assertEqual(r.plan("google"), "free")
                self.assertTrue(r.plan_below(CARBON))
                self.local(local, stamp=False, plan_default=False)
                self.assertNotIn(CARBON, self.picked(self.table(("agy", "codex"))))

    def test_a_plan_word_ignores_case_and_spaces(self):
        for word, want in (("Free", "free"), (" PRO ", "pro"), ("Max", "ultra"), ("NONE", "none")):
            self.assertEqual(self.router({"plans": {"google": word, "claude": word}}).plan("google"), want, word)
            self.assertEqual(self.router({"plans": {"claude": word}}).plan("claude"), want, word)

    def test_capitalized_free_with_a_carbon_pin_and_no_list_keeps_carbon_out(self):
        self.local({"plans": {"google": "Free"}, "roles": {"design": {"model": CARBON, "effort": "high"}}})
        code, r = self.go("--role", "design", "--json", "--host", "agy")
        self.assertEqual(code, 0)
        self.assertNotEqual(r["model"], CARBON)
        self.assertIn("plan_below:" + CARBON, r["reason"])

    def test_an_unknown_plan_word_counts_as_not_named(self):
        r = self.router({"plans": {"google": "gold"}})
        self.assertIsNone(r.named_plan("google"))
        self.assertEqual(r.plan("google"), "free")  # no list: inferred free, Carbon excluded
        self.assertFalse(r.usable(CARBON, "high"))
        self.local({"plans": {"google": "gold"}, "roles": {"design": {"model": CARBON, "effort": "high"}}})
        self.assertNotEqual(self.go("--role", "design", "--json", "--host", "agy")[1]["model"], CARBON)
        r = self.router({"plans": {"google": "gold"}, "available": {"google": {"ids": PRO_IDS + CARBON_IDS, "checked": today()}}})
        self.assertEqual(r.plan("google"), "pro")  # a fresh Carbon list: inferred pro
        self.assertTrue(r.usable(CARBON, "high"))
        for vendor in ("claude", "openai"):
            self.assertEqual(self.router({"plans": {vendor: "gold"}}).plan(vendor), "pro", vendor)

    def test_a_second_pro_model_is_gated_like_carbon(self):
        # Carbon is the only shipped min_plan model since Argon was retired: the test's copy gates Helium the same way
        self.models_edit(lambda d: d["models"][HELIUM].update(min_plan="pro"))
        for named in ("free", "none"):
            self.assertFalse(self.router({"plans": {"google": named}}).usable(HELIUM, "high"), named)
        self.assertFalse(self.router({}).usable(HELIUM, "high"))  # no fresh list and no named plan: free
        for named in ("pro", "ultra", "max"):
            self.assertTrue(self.router({"plans": {"google": named}}).usable(HELIUM, "high"), named)
        # a fresh list with a Helium id reads as pro and offers Helium
        r = self.router({"available": {"google": {"ids": FLASH_IDS + ["gemini-helium-high"], "checked": today()}}})
        self.assertEqual(r.plan("google"), "pro")
        self.assertTrue(r.usable(HELIUM, "high"))
        # a free plan never routes to Helium, a pro plan can (a pin of it is honoured)
        for named, picked in (("free", False), ("pro", True)):
            with self.subTest(named):
                self.local({"plans": {"google": named}, "roles": {"implement": {"model": HELIUM, "effort": "high"}}})
                code, r = self.go("--role", "implement", "--json", "--host", "agy")
                self.assertEqual(code, 0)
                self.assertEqual(r["model"] == HELIUM, picked, r)
                if not picked:
                    self.assertIn("plan_below:" + HELIUM, r["reason"])
        self.local({"plans": {"google": "free"}}, stamp=False)
        self.assertNotIn(HELIUM, self.picked(self.table(("agy", "codex"))))

    def test_a_role_pin_of_carbon_is_honoured_on_pro(self):
        self.local({"plans": {"google": "pro"}, "roles": {"design": {"model": CARBON, "effort": "high"}}})
        code, r = self.go("--role", "design", "--json", "--host", "agy")
        self.assertEqual((code, r["model"]), (0, CARBON))
        self.assertIn("user_override", r["reason"])


class TableUnchangedTest(PlanBase):
    """Acceptance 4: the route table is the pre-change router's, cell for cell (FROZEN_*), except the agy review cells at grade
    B, which since the removal of the agy review floor are routed at the author's grade (see the FROZEN_PRO_LIST comment),
    wherever the plan is known to be pro (fresh Pro-class list, with or without a named pro), or Carbon is offered (named max or pro, or a fresh list with Carbon
    ids: inferred pro with the shipped registry, ultra only under the ultra fixture, see TableUltraCarbonTest)."""

    @staticmethod
    def parse(text):
        return dict(line.rsplit(" ", 1) for line in text.strip().splitlines())

    def grid(self):
        out = {}
        for host in route.HOSTS:
            for role in route.ROLES:
                for author in ((None,) if role != "review" else ("claude", "openai", "google")):
                    for grade in (None, "S", "B"):
                        for cap in (False, True):
                            extra = ["--grade", grade] if grade else []
                            if author:
                                extra += ["--author-vendor", author] + ([] if grade else ["--grade", "A"])
                            if cap:
                                extra += ["--orchestrator-model", "claude-sonnet-5-6", "--orchestrator-effort", "low"]
                            code, r = self.go("--role", role, "--json", "--host", host, *extra)
                            out["%s/%s/%s/%s/%s" % (host, role, author or "-", grade or "-", "cap" if cap else "-")] = \
                                "exit%d" % code if code else "%s:%s:%s" % (r["model"], r["effort"], r["launch"]["kind"])
        return out

    def check(self, local, want, exhausted=()):
        self.local(local, stamp=False, plan_default=False)
        self.exhausted(**{p: dict(EXH, until="2999-01-01T00:00:00Z") for p in exhausted})
        got = self.grid()
        self.assertEqual(len(got), len(want))
        self.assertEqual([(k, got[k]) for k in want if got[k] != want[k]], [])

    def pro(self):
        return self.parse(FROZEN_PRO_LIST)

    def ultra(self):
        return dict(self.pro(), **self.parse(ULTRA_DIFF_TEXT))

    def ultra_named(self):
        """Named ultra with no list: neon is offered too and heads defaults.google.A, so the A cells differ from the Carbon list."""
        return dict(self.pro(), **self.parse(ULTRA_NAMED_DIFF_TEXT))

    def test_frozen_tables_are_sound(self):
        self.assertEqual(len(self.pro()), 168)
        self.assertNotIn(CARBON, "".join(self.pro().values()))
        self.assertTrue(all(v.startswith(CARBON) for v in self.parse(ULTRA_DIFF_TEXT).values()))
        # a grade never picks xhigh or max by itself
        for text in (FROZEN_PRO_LIST, OPENAI_EXHAUSTED_DIFF, ULTRA_DIFF_TEXT, ULTRA_NAMED_DIFF_TEXT):
            self.assertFalse([v for v in self.parse(text).values() if v.split(":")[1:2] in (["xhigh"], ["max"])])

    def test_fresh_pro_class_list_without_carbon(self):
        self.check({"available": {"google": {"checked": today(), "ids": PRO_IDS}}}, self.pro())

    def test_named_pro_with_the_same_list(self):
        self.check({"plans": {"google": "pro"}, "available": {"google": {"checked": today(), "ids": PRO_IDS}}}, self.pro())

    def test_fresh_pro_class_list_with_openai_exhausted(self):
        self.check({"available": {"google": {"checked": today(), "ids": PRO_IDS}}},
                   dict(self.pro(), **self.parse(OPENAI_EXHAUSTED_DIFF)), exhausted=("openai",))

    def test_named_max_without_a_list_offers_carbon(self):
        self.check({"plans": {"google": "max"}}, self.ultra_named())

    def test_fresh_list_with_carbon_offers_carbon(self):
        self.check({"available": {"google": {"checked": today(), "ids": PRO_IDS + CARBON_IDS}}}, self.ultra())

    def test_named_pro_without_a_list_offers_carbon(self):
        self.check({"plans": {"google": "pro"}}, self.ultra_named())

    def test_a_pro_class_list_shows_no_plan_reasons(self):
        """google keeps its place: no `plan_free_last` or `plan_inferred_free` for a Pro-class list."""
        self.local({"available": {"google": {"checked": today(), "ids": PRO_IDS}}}, stamp=False, plan_default=False)
        for host in route.HOSTS:
            r = self.go("--role", "implement", "--json", "--host", host)[1]
            self.assertFalse([x for x in r["reason"] if x.startswith(("plan_free_last", "plan_inferred_free"))], r)

    def test_no_list_and_no_plan_differs_only_in_google_cells_and_no_carbon(self):
        """Spec 4: unknown google plan is free. Against the pro table only cells that used google or Carbon may change (google
        goes last, except for design, implement and read on agy, where the host vendor keeps its place)."""
        self.local({}, stamp=False, plan_default=False)
        got, pro = self.grid(), self.pro()
        moved = [k for k in pro if got[k] != pro[k]]
        self.assertTrue(moved)
        for k in moved:
            self.assertTrue("gemini" in pro[k] or "gemini" in got[k], k)
        self.assertNotIn(CARBON, "".join(got.values()))



class TableUltraCarbonTest(TableUnchangedTest):
    """The same tables with Carbon ultra-only in the test's copy: a fresh list with Carbon ids infers ultra and gives the same
    cells; a named pro plan without a list gives the named-max cells (Neon heads the defaults), and Carbon is never picked."""
    ULTRA_CARBON = True

    def test_fresh_list_with_carbon_offers_carbon(self):
        r = route.Router(self.models(), {"available": {"google": {"ids": PRO_IDS + CARBON_IDS, "checked": today()}}}, {})
        self.assertEqual(r.plan("google"), "ultra")
        super().test_fresh_list_with_carbon_offers_carbon()

    def test_named_pro_without_a_list_offers_carbon(self):
        """Overrides the shipped-registry test: named pro is below Carbon's ultra, so Carbon stays out."""
        self.local({"plans": {"google": "pro"}}, stamp=False, plan_default=False)
        self.assertTrue(route.Router(self.models(), {"plans": {"google": "pro"}}, {}).plan_below(CARBON))
        self.override(defaults={"google": {"A": [CARBON + ":high", "gemini-4-neon:high"]}})
        self.assertNotIn(CARBON, "".join(self.grid().values()))


if __name__ == "__main__":
    unittest.main()
