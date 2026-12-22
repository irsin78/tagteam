import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
TAGTEAM = os.path.dirname(HERE)
HARNESS = os.path.dirname(TAGTEAM)
sys.path.insert(0, TAGTEAM)
import route  # noqa: E402

FUTURE = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
PAST = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
CLIS = {"TAGTEAM_CLI_CLAUDE": "[]", "TAGTEAM_CLI_OPENAI": "[]", "TAGTEAM_CLI_GOOGLE": "[]"}


def family_of(mid):
    """The model family: the id without its numeric tokens (version); an @agy suffix stays part of it."""
    base, at, suffix = mid.partition("@")
    return "-".join(t for t in re.split(r"[-.]", base) if not t.isdigit()) + at + suffix


class RouteBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = os.path.join(self.tmp, "cfg")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.cfg)
        os.makedirs(self.state)
        shutil.copy(os.path.join(TAGTEAM, "models.json"), self.cfg)
        self.exh_path = os.path.join(self.state, "exhausted.json")
        # an install root with the shipped agent definitions (the router reads their pinned model and effort)
        self.root = os.path.join(self.tmp, "root")
        shutil.copytree(os.path.join(HARNESS, "claude", "agents"), os.path.join(self.root, ".claude", "agents"))
        shutil.copytree(os.path.join(HARNESS, "codex", "agents"), os.path.join(self.root, ".codex", "agents"))
        self.local({})

    def local(self, data, stamp=True, plan_default=True):
        """Write models.local.json. An `available` entry without a `checked` key gets today's date (a list is only evidence while
        fresh); stamp=False writes the data as given. plan_default: a file that says nothing about google (no plan, no list)
        names the pro plan for it, because an unnamed google plan with no fresh list is free and sorts google last; pass
        plan_default=False to test that."""
        if plan_default and "google" not in (data.get("plans") or {}) and "google" not in (data.get("available") or {}):
            data = dict(data, plans=dict(data.get("plans") or {}, google="pro"))
        if stamp and isinstance(data.get("available"), dict):
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            data = dict(data, available={v: (dict(e, checked=today) if isinstance(e, dict) and e and "checked" not in e else e)
                                         for v, e in data["available"].items()})
        with open(os.path.join(self.cfg, "models.local.json"), "w", encoding="utf-8") as f:
            json.dump(data, f)

    def override(self, **fields):
        models = route.load_json(os.path.join(self.cfg, "models.json"), True)
        path = os.path.join(self.cfg, "models.override.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(dict(schema=1, base_fingerprint=route.grading.base_fingerprint(models), **fields), f)

    def bench(self, models):
        with open(os.path.join(self.cfg, "bench.local.json"), "w", encoding="utf-8") as f:
            json.dump({"schema": 1, "models": models}, f)

    @staticmethod
    def b(metric, value, effort):
        return {"source": "artificial_analysis", "metric": metric, "value": value, "effort": effort}

    def exhausted(self, **vendors):
        with open(self.exh_path, "w", encoding="utf-8") as f:
            json.dump({"schema": 1, "vendors": vendors}, f)

    def go(self, *argv, env=None, host="claude-desktop"):
        full_env = {"TAGTEAM_CONFIG_DIR": self.cfg, "TAGTEAM_STATE_DIR": self.state, "PATH": self.tmp,
                    "TAGTEAM_ROOT": self.root}
        full_env.update(CLIS if env is None else env)
        args = list(argv)
        if ("--role" in args or "--task" in args) and "--host" not in args:
            args += ["--host", host]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, full_env, clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = route.main(args)
            except SystemExit as exc:
                code = exc.code
        text, self.err = out.getvalue(), err.getvalue()
        try:
            return code, json.loads(text)
        except ValueError:
            return code, text

    def route(self, role, *extra, **kw):
        if role == "review" and "--grade" not in extra and "--author-model" not in extra:
            extra += ("--grade", "A")  # a review needs the author's grade (tested separately)
        return self.go("--role", role, "--json", *extra, **kw)

    def edit_file(self, rel, old, new):
        path = os.path.join(self.root, rel)
        with open(path, encoding="utf-8", newline="") as f:
            text = f.read()
        self.assertIn(old, text)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text.replace(old, new, 1))

    def assertPick(self, res, model, effort, kind=None):
        code, r = res
        self.assertEqual(code, 0, r)
        self.assertEqual((r["model"], r["effort"]), (model, effort))
        if kind:
            self.assertEqual(r["launch"]["kind"], kind)
        return r

    def models_edit(self, fn):
        path = os.path.join(self.cfg, "models.json")
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        fn(data)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)


class RouteTest(RouteBase):
    def test_defaults_host_claude_desktop(self):
        r = self.assertPick(self.route("design"), "claude-opus-5-6", "medium", "session")
        self.assertIn("Check orchestrator cap", r["notice"])
        self.assertIn("host=claude-desktop", r["notice"])
        self.assertEqual(r["grade"], "A")
        self.assertEqual(r["launch"], {"kind": "session", "model": "claude-opus-5-6", "effort": "medium",
                                       "also": {"kind": "subagent", "host": "claude", "agent": "designer"}})
        self.assertPick(self.route("implement"), "claude-sonnet-5-6", "medium", "session")
        r = self.assertPick(self.route("review", "--author-vendor", "claude"), "gpt-6.3-astra", "medium", "run")
        self.assertIn("--read-only", r["launch"]["command"])
        self.assertNotIn("escalate", r["launch"])
        self.assertIn("author_vendor_excluded:claude", r["reason"])
        self.assertIn("differs from author vendor claude", r["notice"])
        r = self.assertPick(self.route("read"), "claude-sonnet-5-6", "low", "session")
        self.assertEqual(r["grade"], "C")
        r = self.assertPick(self.route("translate"), "gemini-helium", "medium", "run")
        self.assertNotIn("--read-only", r["launch"]["command"])

    def test_run_launch_names_the_interpreter_that_runs_the_router(self):
        # a bare "python" does not exist on a default macOS; sys.executable exists wherever route.py ran
        for host in ("claude-desktop", "codex"):
            r = self.assertPick(self.route("translate", host=host), "gemini-helium", "medium", "run")
            self.assertEqual(r["launch"]["command"][:2], [sys.executable, ".claude/tagteam/run.py"])

    def test_defaults_host_codex(self):
        r = self.assertPick(self.route("implement", host="codex"), "gpt-6.2-sol", "medium", "subagent")
        self.assertEqual(r["launch"], {"kind": "subagent", "host": "codex", "agent": "implementer", "fork_turns": "none"})
        r = self.assertPick(self.route("design", host="codex"), "gpt-6.3-astra", "medium", "subagent")
        self.assertEqual(r["launch"]["agent"], "designer")
        r = self.assertPick(self.route("review", "--author-vendor", "openai", host="codex"),
                            "claude-opus-5-6", "medium", "run")
        self.assertEqual((r["vendor"], r["launch"]["escalate"]), ("claude", True))
        r = self.assertPick(self.route("read", host="codex"), "gpt-6.1-terra", "medium", "subagent")
        self.assertEqual(r["launch"]["agent"], "reader")

    def test_user_override(self):
        self.local({"roles": {"implement": {"model": "claude-sonnet-5-6", "effort": "xhigh"}}})
        r = self.assertPick(self.route("implement"), "claude-sonnet-5-6", "xhigh")
        self.assertEqual(r["reason"], ["user_override"])
        self.assertEqual(r["grade"], "B")  # grade of the chosen pair, not of the role
        self.local({"roles": {"implement": {"model": "claude-sonnet-5-6"}}})
        self.assertPick(self.route("implement"), "claude-sonnet-5-6", "medium")  # lowest effort that qualifies for the grade
        self.local({"roles": {"implement": {"model": "claude-sonnet-5-6"}},
                    "models": {"claude-sonnet-5-6": {"enabled": False}}})
        r = self.assertPick(self.route("implement"), "claude-opus-5-6", "medium")  # the next ladder model
        self.assertEqual(sorted(r["reason"]), ["default", "override_unusable"])

    def test_override_same_vendor_as_author(self):
        self.local({"roles": {"review": {"model": "claude-opus-5-6"}}})
        r = self.assertPick(self.route("review", "--author-vendor", "claude"), "gpt-6.3-astra", "medium")
        self.assertIn("override_same_vendor_as_author", r["reason"])

    def test_review_override_grade_mismatch_is_flagged(self):
        self.local({"roles": {"review": {"model": "gpt-6.1-terra", "effort": "low"}}})
        r = self.assertPick(self.route("review", "--author-vendor", "claude", "--grade", "A"), "gpt-6.1-terra", "low")
        self.assertIn("override_grade_mismatch", r["reason"])
        self.assertIn("grade none", r["notice"])  # Terra low qualifies for no grade (C excludes low)

    def test_review_needs_the_author_grade(self):
        base = ("--role", "review", "--author-vendor", "claude", "--host", "claude")
        errors = {
            "no grade": base,
            "model without effort": base + ("--author-model", "claude-sonnet-5-6"),
            "effort without model": ("--role", "review", "--author-effort", "high", "--author-vendor", "claude"),
            "unknown effort": ("--role", "review", "--json", "--author-model", "claude-sonnet-5-6", "--author-effort", "ultra"),
            "unknown model": ("--role", "review", "--author-model", "nope", "--author-effort", "low"),
            "vendor differs from the model's": ("--role", "review", "--author-model", "claude-sonnet-5-6",
                                                "--author-effort", "high", "--author-vendor", "openai"),
        }
        for name, argv in errors.items():
            with self.subTest(name):
                self.assertEqual(self.go(*argv)[0], 2)
        code, r = self.go(*base, "--grade", "B", "--json")
        self.assertEqual((code, r["status"]), (0, "ok"))
        # the grade comes from the author's model and effort; the author vendor from the model
        code, r = self.go("--role", "review", "--host", "claude", "--json", "--author-model", "claude-sonnet-5-6",
                          "--author-effort", "medium")
        self.assertEqual((code, r["grade"]), (0, "B"))  # Sonnet medium is B, not the review role's A
        self.assertEqual(r["vendor"], "openai")
        self.assertEqual(self.go("--role", "review", "--author-model", "claude-sonnet-5-6", "--author-effort", "low",
                                 "--author-vendor", "claude", "--grade", "A", "--host", "claude")[0], 0)  # --grade wins

    def test_review_needs_author_vendor(self):
        for argv in (("--role", "review", "--host", "claude"),
                     ("--role", "review", "--author-vendor", "nope", "--host", "claude"),
                     ("--host", "claude")):
            with self.subTest(argv):
                self.assertEqual(self.go(*argv)[0], 2)

    def test_author_vendor_takes_the_company_name_anthropic(self):
        review = ("--role", "review", "--host", "claude", "--json")
        plain = self.go(*review, "--author-vendor", "claude", "--grade", "A")
        self.assertEqual(plain[0], 0)
        for name in ("anthropic", "Anthropic", "ANTHROPIC"):
            with self.subTest(name):
                self.assertEqual(self.go(*review, "--author-vendor", name, "--grade", "A"), plain)
        author = ("--author-model", "claude-sonnet-5-6", "--author-effort", "xhigh")
        self.assertEqual(self.go(*review, *author, "--author-vendor", "anthropic"), self.go(*review, *author))
        other = ("--author-model", "gpt-6.2-sol", "--author-effort", "medium")
        self.assertEqual(self.go(*review, *other, "--author-vendor", "anthropic")[0], 2)
        self.assertIn("does not match --author-model gpt-6.2-sol", self.err)

    def test_an_unknown_author_vendor_names_the_accepted_values(self):
        for extra in (("--grade", "A"), ("--author-model", "claude-sonnet-5-6", "--author-effort", "low")):
            with self.subTest(extra):
                self.assertEqual(self.go("--role", "review", "--host", "claude", "--author-vendor", "nope", *extra)[0], 2)
                self.assertIn("unknown vendor: nope (--author-vendor takes claude, openai, google; anthropic means claude)",
                              self.err)

    def test_plans(self):
        self.local({"plans": {"claude": "none"}})
        self.assertPick(self.route("implement"), "gpt-6.2-sol", "medium", "run")
        self.local({"plans": {"openai": "free"}})
        r = self.assertPick(self.route("review", "--author-vendor", "claude"), "gemini-4-neon", "high", "run")
        self.assertIn("plan_free_last:openai", r["reason"])
        self.local({"plans": {"google": "free"}})
        self.assertPick(self.route("translate"), "gemini-helium", "medium", "run")

    # a list with only ids no registered model has (Flash was retired): no Pro-class id, and nothing google can serve
    FLASH_ONLY = {"google": {"ids": ["gemini-3.8-flash-low", "gemini-3.8-flash-medium", "gemini-3.8-flash-high"]}}

    def agy_implement(self, local):
        self.local(local)
        return self.route("implement", host="agy")[1]

    def agy_read(self, local):
        """Google's own models have no C and Flash is not registered: read on agy goes to the next vendor; the reasons
        still show how google's plan was judged."""
        self.local(local)
        return self.route("read", host="agy")[1]

    def test_no_plans_means_availability_decides(self):
        r = self.agy_implement({})  # nothing in models.local.json: every vendor with a CLI is usable, google first on agy
        self.assertPick((0, r), "gemini-helium", "medium")
        self.assertNotIn("plan_inferred_free:google", r["reason"])
        r = self.agy_implement({"plans": {}, "available": {"openai": {"ids": ["gpt-6.1-terra"]}}})  # an empty plans object is the same
        self.assertPick((0, r), "gemini-helium", "medium")
        r = self.agy_implement({"available": {"google": {"ids": ["gemini-helium-medium"]}}})  # a Pro-class id is offered
        self.assertPick((0, r), "gemini-helium", "medium")
        self.assertNotIn("plan_free_last:google", r["reason"])

    def test_pro_and_max_are_the_same_plan(self):
        for plan in ("pro", "max"):
            r = self.agy_read({"plans": {"google": plan, "openai": plan}, "available": self.FLASH_ONLY})
            self.assertPick((0, r), "gpt-6.1-terra", "medium")  # named: not inferred free, google stays first but offers no C
            self.assertNotIn("plan_free_last:google", r["reason"])
            self.assertNotIn("plan_inferred_free:google", r["reason"])
            self.assertEqual(r["off_host_cause"], "no usable google model")

    def test_google_is_inferred_free_when_its_list_has_no_pro_model(self):
        r = self.agy_implement({"available": self.FLASH_ONLY})
        self.assertPick((0, r), "gpt-6.2-sol", "medium")  # google stays first on its own host, but offers no grade B
        self.assertNotIn("plan_free_last:google", r["reason"])
        self.assertIn("plan_inferred_free:google", r["reason"])
        self.assertEqual(r["off_host_cause"], "google plan free")

    def test_google_is_not_inferred_free_with_a_pro_model_or_orchestrator_id(self):
        # google's own models have no C, so read goes to openai in every case; the reasons show the plan judgement
        for ids, vendor in ((["gemini-3.8-flash-high", "gemini-4-carbon-high"], "openai"),
                            (["gemini-3.8-flash-high", "gemini-helium-low"], "openai"),  # an effort with no grade still counts
                            (["gemini-3.8-flash-high", "gemini-pro-orchestrator-neon"], "openai"),
                            (["gemini-3.8-flash-high", "gemini-pro-orchestrator"], "openai")):
            with self.subTest(ids):
                r = self.agy_read({"available": {"google": {"ids": ids}}})
                self.assertNotIn("plan_free_last:google", r["reason"])
                self.assertNotIn("plan_inferred_free:google", r["reason"])
                self.assertEqual(r["vendor"], vendor)

    def test_no_inference_without_a_known_list_and_none_for_claude_or_codex(self):
        for avail in ({"claude": {"ids": ["claude-sonnet-5-6"]}, "openai": {"ids": ["gpt-6.1-terra"]}},):
            with self.subTest(avail):
                r = self.agy_implement({"available": avail})
                self.assertFalse([x for x in r["reason"] if x.startswith(("plan_free_last", "plan_inferred_free"))], r["reason"])
        self.local({"available": {"openai": {"ids": ["gpt-6.1-terra-low"]}}})  # a small codex list is no plan signal
        r = self.route("implement", host="codex")[1]
        self.assertFalse([x for x in r["reason"] if x.startswith("plan_")], r["reason"])

    def test_no_fresh_list_and_no_named_plan_means_free_for_google_only(self):
        for avail in ({}, {"google": {}}, {"google": {"ids": "x"}}, {"google": {"checked": "2020-01-01", "ids": ["gemini-helium-high"]}}):
            with self.subTest(avail):
                self.local({"available": avail}, stamp=False, plan_default=False)
                r = self.route("implement", host="agy")[1]
                self.assertEqual(r["vendor"], "google")  # free, but the host vendor of agy keeps its place for implement
                self.assertNotIn("plan_free_last:google", r["reason"])
                self.assertIn("plan_inferred_free:google", r["reason"])
                r = self.route("review", "--author-vendor", "claude", host="agy")[1]
                self.assertEqual(r["vendor"], "openai")  # a review still puts the free vendor last
                self.assertIn("plan_free_last:google", r["reason"])
                self.assertEqual(route.Router(self.models(), {"available": avail}, {}).plan("claude"), "pro")
                self.assertEqual(route.Router(self.models(), {"available": avail}, {}).plan("openai"), "pro")

    def models(self):
        with open(os.path.join(TAGTEAM, "models.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_an_explicit_plan_wins_over_the_inference(self):
        r = self.agy_read({"plans": {"google": "pro"}, "available": self.FLASH_ONLY})
        self.assertEqual(r["off_host_cause"], "no usable google model")  # google first, but flash serves no grade
        self.assertNotIn("plan_inferred_free:google", r["reason"])
        r = self.agy_read({"plans": {"google": "free"}, "available": self.FLASH_ONLY})  # named free: not "inferred"
        self.assertEqual(r["off_host_cause"], "google plan free")  # the host vendor keeps its place for read even on a free plan
        self.assertNotIn("plan_free_last:google", r["reason"])
        self.assertNotIn("plan_inferred_free:google", r["reason"])

    def days_ago(self, days):
        return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")

    def test_a_stale_or_undated_list_is_unknown_not_evidence(self):
        flash = self.FLASH_ONLY["google"]["ids"]
        for days in (1, 3):  # the daily job writes it; three days is still fresh
            r = self.agy_implement({"available": {"google": {"checked": self.days_ago(days), "ids": flash}}})  # fresh: free is inferred
            self.assertIn("plan_inferred_free:google", r["reason"])
            self.assertNotIn("available_stale:google", r["reason"])
            self.assertPick((0, r), "gpt-6.2-sol", "medium")
        for checked in (self.days_ago(4), self.days_ago(15), "2020-01-01", None, "yesterday", 5, self.days_ago(-1), self.days_ago(-30)):
            with self.subTest(checked):
                # stale Flash-only, plan named pro: nothing inferred from the list, Helium counts as offered
                self.local({"plans": {"google": "pro"}, "available": {"google": {"checked": checked, "ids": flash}}}, stamp=False)
                code, r = self.route("implement", host="agy")
                self.assertPick((code, r), "gemini-helium", "medium")
                self.assertIn("available_stale:google", r["reason"])
                self.assertFalse([x for x in r["reason"] if x.startswith(("plan_free_last", "plan_inferred_free"))], r["reason"])
                # the same list with no plan named: unknown plan is free, but google stays first on agy for implement
                self.local({"available": {"google": {"checked": checked, "ids": flash}}}, stamp=False, plan_default=False)
                code, r = self.route("implement", host="agy")
                self.assertPick((code, r), "gemini-helium", "medium")
                self.assertIn("available_stale:google", r["reason"])
                self.assertIn("plan_inferred_free:google", r["reason"])
        self.local({"plans": {"google": "pro"}, "available": {"google": {"checked": "2020-01-01", "ids": []}}}, stamp=False)  # stale empty: all offered
        self.assertPick(self.route("implement", host="agy"), "gemini-helium", "medium")
        self.local({"plans": {"google": "pro"}, "available": {"google": {"ids": flash}}}, stamp=False)  # no date at all
        code, r = self.route("implement", host="agy")
        self.assertIn("available_stale:google", r["reason"])
        self.assertPick((code, r), "gemini-helium", "medium")

    def test_a_fresh_empty_list_still_offers_nothing_and_a_missing_list_everything(self):
        self.local({"available": {"google": {"checked": self.days_ago(0), "ids": []}}}, stamp=False)
        r = self.route("implement", host="agy")[1]
        self.assertNotEqual(r.get("vendor"), "google")
        self.assertNotIn("available_stale:google", r["reason"])
        r = self.agy_implement({})  # missing: as before, no stale reason
        self.assertEqual(r["vendor"], "google")
        self.assertNotIn("available_stale:google", r["reason"])

    def test_a_stale_list_does_not_hide_a_pinned_model_either(self):
        pin = {"roles": {"implement": {"model": "gemini-helium", "effort": "medium"}}}
        self.local(dict(pin, available={"google": {"checked": "2020-01-01", "ids": ["gemini-3.8-flash-low"]}}), stamp=False)
        r = self.route("implement", host="agy")[1]
        self.assertEqual(r["model"], "gemini-helium")
        self.assertNotIn("override_unusable", r["reason"])
        self.local(dict(pin, available={"google": {"checked": self.days_ago(0), "ids": ["gemini-3.8-flash-low"]}}))
        self.assertIn("override_unusable", self.route("implement", host="agy")[1]["reason"])  # a fresh list still rules

    def test_none_excludes_a_vendor_even_with_a_pro_list(self):
        r = self.agy_implement({"plans": {"google": "none"}, "available": {"google": {"ids": ["gemini-4-carbon-high"]}}})
        self.assertNotEqual(r["vendor"], "google")

    def test_over_cap_by_model_order_and_effort(self):
        # every A pair is over the cap of Haiku high: still picked, launched through run.py
        r = self.assertPick(self.route("design", "--orchestrator-model", "claude-haiku-5-5",
                                       "--orchestrator-effort", "high"), "claude-opus-5-6", "medium", "run")
        self.assertIn("native_model_cap", r["reason"])
        self.assertEqual(r["launch"]["command"][r["launch"]["command"].index("--vendor") + 1], "claude")
        # Sonnet high: Opus (earlier in models.json) is over the cap; the pick stays the grade's cell, launched through run.py
        r = self.assertPick(self.route("design", "--grade", "S", "--orchestrator-model", "claude-sonnet-5-6",
                                       "--orchestrator-effort", "high"), "claude-opus-5-6", "high", "run")
        self.assertIn("native_model_cap", r["reason"])
        # a later model is not over the cap; Opus keeps its place (the orchestrator's model may be a `candidate`)
        self.assertPick(self.route("design", "--orchestrator-model", "claude-fable-5-2",
                                   "--orchestrator-effort", "xhigh"), "claude-opus-5-6", "medium", "session")
        # a model earlier in models.json than the orchestrator's is over the cap (Sonnet medium is the B pick; Haiku is later)
        r = self.assertPick(self.route("implement", "--orchestrator-model", "claude-haiku-5-5",
                                       "--orchestrator-effort", "medium"), "claude-sonnet-5-6", "medium", "run")
        self.assertIn("native_model_cap", r["reason"])
        # effort above the orchestrator's is over the cap even for the same model
        r = self.assertPick(self.route("implement", "--orchestrator-model", "claude-sonnet-5-6",
                                       "--orchestrator-effort", "low"), "claude-sonnet-5-6", "medium", "run")
        self.assertIn("native_model_cap", r["reason"])
        # the cap never changes the pick (no cell within the cap is preferred): only the launch
        self.assertPick(self.route("implement", "--orchestrator-model", "claude-sonnet-5-6",
                                   "--orchestrator-effort", "medium"), "claude-sonnet-5-6", "medium", "session")

    def test_available_and_enabled(self):
        self.local({"available": {"openai": {"ids": ["gpt-6.1-terra"]}}})
        self.assertPick(self.route("review", "--author-vendor", "claude"), "gemini-4-neon", "high")
        self.local({"available": {"openai": {"ids": ["gpt-6.1-terra"]}},
                    "models": {"gpt-6.3-astra": {"enabled": True}}})
        self.assertPick(self.route("review", "--author-vendor", "claude"), "gpt-6.3-astra", "medium")
        self.local({"available": {"google": {"ids": ["gemini-3.8-flash-low"]}}})
        self.assertPick(self.route("translate"), "gpt-6.2-sol", "medium")  # no B pair offered by google
        self.local({"available": {"google": {"ids": ["gemini-helium-low"]}}})
        self.assertPick(self.route("translate"), "gpt-6.2-sol", "medium")  # Helium low has no grade: no B pair offered by google
        self.local({"available": {"google": {"ids": ["gemini-helium-high"]}}})
        self.assertPick(self.route("translate"), "gemini-helium", "high")  # defaults entries unusable: next one

    def test_exhausted_substitution(self):
        self.exhausted(openai={"since": PAST, "until": FUTURE, "evidence": "x", "source": "manual"})
        r = self.assertPick(self.route("review", "--author-vendor", "claude"), "gemini-4-neon", "high")
        self.assertIn("exhausted_skip:openai", r["reason"])
        self.assertTrue(any(c.startswith("substituted:openai") for c in r["reason"]))
        self.assertIn("openai exhausted until", r["notice"])
        self.exhausted(openai={"since": PAST, "until": PAST, "evidence": "x", "source": "manual"})
        r = self.assertPick(self.route("review", "--author-vendor", "claude"), "gpt-6.3-astra", "medium")
        self.assertEqual(r["reason"][0], "default")

    def test_incomplete_and_none(self):
        self.exhausted(openai={"since": PAST, "until": FUTURE, "evidence": "x", "source": "manual"})
        self.local({"plans": {"google": "none"}})
        code, r = self.route("review", "--author-vendor", "claude")
        self.assertEqual((code, r["status"]), (3, "incomplete"))
        self.assertIn("no independent reviewer", r["notice"])
        self.local({"plans": {"claude": "none", "openai": "none", "google": "none"}})
        code, r = self.route("implement")
        self.assertEqual((code, r["status"]), (4, "none"))

    def test_effort_override_limits_candidates(self):
        # a user effort lifts the grading.efforts limit for that effort only; unscored, the closest grade and weaker model win
        self.local({"roles": {"implement": {"effort": "max"}}})
        self.assertPick(self.route("implement"), "claude-sonnet-5-6", "max")  # Sonnet max is B, Opus max is S
        self.local({"roles": {"implement": {"effort": "xhigh"}}})
        self.assertPick(self.route("implement"), "claude-sonnet-5-6", "xhigh")
        self.local({"roles": {"implement": {"effort": "low"}}})
        code, r = self.route("implement")  # Sonnet low is C, below B; every other low has no grade
        self.assertEqual((code, r["status"]), (4, "none"))
        self.local({"roles": {"implement": {"effort": "low", "grade": "C"}}})
        self.assertPick(self.route("implement"), "claude-sonnet-5-6", "low")  # low only because the user fixed it
        self.local({"roles": {"design": {"effort": "max"}}})
        self.assertPick(self.route("design"), "claude-opus-5-6", "max")  # no ladder entry at max: Opus is S; Sonnet is B, too low for A
        self.local({"roles": {"read": {"effort": "low", "grade": "D"}}})
        code, r = self.route("read")  # D excludes every model's low
        self.assertEqual((code, r["status"]), (4, "none"))  # no D pair at low anywhere; never a higher grade by itself
        self.local({"roles": {"implement": {"effort": "bogus"}}})
        self.assertEqual(self.route("implement")[0], 2)

    def test_grade_letters(self):
        r = self.assertPick(self.route("design", "--grade", "S", host="codex"), "gpt-6.3-astra", "high", "subagent")
        self.assertEqual(r["grade"], "S")
        self.assertPick(self.route("design", "--grade", "S"), "claude-opus-5-6", "high")
        r = self.assertPick(self.route("review", "--author-vendor", "claude", "--grade", "C"), "gpt-6.1-terra", "medium")
        self.assertEqual(r["grade"], "C")
        self.assertPick(self.route("implement", "--grade", "A"), "claude-opus-5-6", "medium")
        r = self.assertPick(self.route("read", "--grade", "D"), "claude-haiku-5-5", "medium")
        self.assertEqual(r["grade"], "D")
        self.assertEqual(self.go("--role", "design", "--grade", "Z")[0], 2)
        self.local({"roles": {"read": {"grade": "A"}}})
        self.assertPick(self.route("read"), "claude-opus-5-6", "medium")  # not the C pick, Sonnet low
        self.local({"roles": {"read": {"grade": "Z"}}})
        self.assertEqual(self.route("read")[0], 2)

    def test_cli_missing(self):
        env = {"TAGTEAM_CLI_CLAUDE": "[]", "TAGTEAM_CLI_GOOGLE": "[]"}
        r = self.assertPick(self.route("review", "--author-vendor", "claude", env=env), "gemini-4-neon", "high")
        self.assertIn("cli_missing:openai", r["reason"])
        self.assertPick(self.route("implement", host="codex", env=env), "gpt-6.2-sol", "medium", "subagent")  # no CLI needed

    def test_mark_and_clear_exhausted(self):
        code, _ = self.go("--mark-exhausted", "openai", "--evidence", "usage limit", "--until", FUTURE)
        self.assertEqual(code, 0)
        with open(self.exh_path, encoding="utf-8") as f:
            data = json.load(f)
        e = data["vendors"]["openai"]
        self.assertEqual(data["schema"], 1)
        self.assertEqual((e["until"], e["evidence"], e["source"]), (FUTURE, "usage limit", "manual"))
        self.assertRegex(e["since"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(self.go("--mark-exhausted", "nope", "--evidence", "x")[0], 2)
        self.assertEqual(self.go("--mark-exhausted", "google")[0], 2)
        self.go("--mark-exhausted", "google", "--evidence", "x")
        self.go("--clear-exhausted", "openai")
        with open(self.exh_path, encoding="utf-8") as f:
            self.assertEqual(list(json.load(f)["vendors"]), ["google"])

    def test_broken_exhausted_file_is_empty(self):
        with open(self.exh_path, "w") as f:
            f.write("{nope")
        self.assertPick(self.route("implement"), "claude-sonnet-5-6", "medium")

    def test_malformed_exhausted_shapes_are_empty(self):
        for body in ('{"schema":1,"vendors":["bad"]}', '[1]', '{"vendors":{"openai":"bad"}}'):
            with self.subTest(body), open(self.exh_path, "w") as f:
                f.write(body)
            self.assertPick(self.route("implement"), "claude-sonnet-5-6", "medium")

    def test_cap_to_run_checks_cli(self):
        env = {"TAGTEAM_CLI_OPENAI": "[]", "TAGTEAM_CLI_GOOGLE": "[]"}
        cap = ("--orchestrator-model", "claude-haiku-5-5")
        r = self.assertPick(self.route("design", *cap, env=env), "gpt-6.3-astra", "medium", "run")
        self.assertIn("cli_missing:claude", r["reason"])
        self.local({"roles": {"design": {"model": "claude-opus-5-6"}}})
        r = self.assertPick(self.route("design", *cap, env=env), "gpt-6.3-astra", "medium", "run")
        self.assertIn("cli_missing:claude", r["reason"])
        self.assertNotIn("user_override", r["reason"])

    def test_pinned_remote_model_checks_cli(self):
        # another vendor's model: applied only on the hosts the pin names
        self.local({"roles": {"implement": {"model": "gpt-6.1-terra", "effort": "high", "hosts": ["claude-desktop"]}}})
        r = self.assertPick(self.route("implement"), "gpt-6.1-terra", "high", "run")
        self.assertIn("user_override", r["reason"])
        env = {"TAGTEAM_CLI_CLAUDE": "[]", "TAGTEAM_CLI_GOOGLE": "[]"}  # no codex
        # the pinned effort still limits candidates: without it claude's default B pick would be Sonnet medium
        r = self.assertPick(self.route("implement", env=env), "claude-sonnet-5-6", "high")
        self.assertIn("cli_missing:openai", r["reason"])
        self.assertNotIn("user_override", r["reason"])

    def test_candidate_skipped_by_default_but_selectable(self):
        self.models_edit(lambda d: d["models"]["claude-sonnet-5-6"].update(candidate=True))
        self.assertPick(self.route("implement"), "claude-opus-5-6", "medium")  # a candidate is skipped (B would pick Sonnet medium)
        self.assertPick(self.route("read"), "claude-opus-5-6", "medium")  # C without Sonnet: Opus medium (S)
        self.local({"models": {"claude-opus-5-6": {"enabled": False}}})
        self.assertPick(self.route("read"), "gpt-6.1-terra", "medium")  # only candidates are left: another vendor at C
        self.local({"models": {"claude-opus-5-6": {"enabled": False}},
                    "roles": {"implement": {"model": "claude-sonnet-5-6", "grade": "S"}}})
        r = self.assertPick(self.route("implement"), "claude-sonnet-5-6", "high")  # nothing qualifies for S: its top automatic effort
        self.assertEqual(r["reason"], ["user_override"])

    def test_project_order_then_next_usable_candidate(self):
        self.override(defaults={"claude": {"B": ["claude-sonnet-5-6:high", "claude-opus-5-6:high"]}})
        result = self.assertPick(self.route("implement"), "claude-sonnet-5-6", "high")
        self.assertIn("models:project_override", result["reason"])
        self.local({"models": {"claude-sonnet-5-6": {"enabled": False}}})
        self.assertPick(self.route("implement"), "claude-opus-5-6", "high")

    def test_tier3_uses_defaults_then_order(self):
        # scores exist only for other efforts: the cells are unscored, the committed ladder decides
        self.bench({"claude-sonnet-5-6": [self.b("index", 70, "max"), self.b("cost_per_task", 1.0, "low")]})
        r = self.assertPick(self.route("implement"), "claude-sonnet-5-6", "medium")
        self.assertNotIn("models:project_override", r["reason"])
        # defaults gone: the committed grade closest to the requested one, the weaker model, the lower effort
        self.models_edit(lambda d: d.pop("defaults"))
        self.assertPick(self.route("implement"), "claude-sonnet-5-6", "medium")
        self.assertPick(self.route("read"), "claude-sonnet-5-6", "low")  # the one low cell with a grade
        self.assertPick(self.route("design"), "claude-opus-5-6", "medium")
        self.assertPick(self.route("design", "--grade", "S"), "claude-opus-5-6", "high")  # Opus medium is A: only high is S
        self.assertPick(self.route("translate"), "gemini-helium", "medium")  # B: Helium, Neon and Carbon medium: the weaker model
        # defaults list unusable (model disabled): the next entry, then the order rule
        self.models_edit(lambda d: d.update(defaults={"claude": {"B": ["claude-sonnet-5-6:high", "claude-opus-5-6:high"]}}))
        self.local({"models": {"claude-sonnet-5-6": {"enabled": False}}})
        self.assertPick(self.route("implement"), "claude-opus-5-6", "high")
        self.local({"models": {m: {"enabled": False} for m in ("claude-fable-5-2", "claude-opus-5-6", "claude-sonnet-5-6",
                                                              "claude-haiku-5-5")}})
        self.assertPick(self.route("implement"), "gpt-6.2-sol", "medium")  # openai: B cells at B first, the weaker model

    def test_valid_legacy_bench_is_ignored(self):
        self.bench({"claude-opus-5-6": [self.b("index", 99, "medium"), self.b("cost_per_task", 0.01, "medium")]})
        r = self.assertPick(self.route("implement"), "claude-sonnet-5-6", "medium")
        self.assertNotIn("models:project_override", r["reason"])

    def test_broken_bench_file_is_empty(self):
        for text in ("{not json", "[1]", '{"models": 3}', '{"models": {"claude-haiku-5-5": 5}}'):
            with self.subTest(text):
                with open(os.path.join(self.cfg, "bench.local.json"), "w", encoding="utf-8") as f:
                    f.write(text)
                r = self.assertPick(self.route("implement"), "claude-sonnet-5-6", "medium")
                self.assertNotIn("models:project_override", r["reason"])

    def test_one_registered_version_per_model_family(self):
        """Only the newest version of a family is registered: an older one goes to `unregistered` (superseded)."""
        with open(os.path.join(TAGTEAM, "models.json"), encoding="utf-8") as f:
            data = json.load(f)
        seen = {}
        for mid, m in data["models"].items():
            family = family_of(mid)
            other = seen.setdefault((m["vendor"], family), mid)
            self.assertEqual(other, mid, "%s and %s are versions of one family: register only the newest" % (other, mid))
        self.assertEqual(family_of("gpt-6.2-sol"), "gpt-sol")
        self.assertEqual(family_of("claude-opus-5-5@agy"), "claude-opus@agy")

    def test_registry(self):
        with open(os.path.join(TAGTEAM, "models.json"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(set(data["grading"]), {"efforts", "excluded"})
        self.assertEqual(data["grading"]["efforts"], ["low", "medium", "high"])
        for mid, m in data["models"].items():
            self.assertIn(m["vendor"], data["vendors"], mid)
            self.assertNotIn("grade", m, mid)
            self.assertNotIn("efforts", m, mid)
            self.assertNotIn("effort_by_role", m, mid)
            self.assertTrue(m["grades"] and all(e in route.EFFORTS for e in m["grades"]), mid)
            self.assertTrue(all(g is None or g in route.GRADES for g in m["grades"].values()), mid)
            self.assertIs(m.get("candidate", True), True, mid)  # present only as true
            self.assertEqual(list(m["grades"]), route.model_efforts(m), mid)  # EFFORTS order
            if m["vendor"] == "google":
                self.assertTrue(m.get("label"), mid)
            self.assertNotIn("bench", m, mid)
            self.assertLessEqual(set(m), {"vendor", "grades", "label", "maker", "pool", "cli_id", "fallback_only", "min_plan",
                                          "candidate"}, mid)
            self.assertIn(m.get("min_plan", "free"), ("free", "pro", "ultra"), mid)
            self.assertIn(route.model_maker(m), data["vendors"], mid)
            self.assertTrue(isinstance(route.model_pool(m), str) and route.model_pool(m), mid)
            if "@" in mid:  # another maker's model through a vendor CLI: its CLI name and fallback-only status are explicit
                self.assertTrue(m.get("cli_id") and "@" not in m["cli_id"], mid)
                self.assertIs(m.get("fallback_only"), True, mid)
                self.assertNotEqual(route.model_maker(m), m["vendor"], mid)
                self.assertNotEqual(route.model_pool(m), m["vendor"], mid)
        self.assertEqual({mid for mid, m in data["models"].items() if "candidate" in m}, {"claude-fable-5-2"})
        self.assertEqual({mid for mid, m in data["models"].items() if "min_plan" in m}, {"gemini-4-carbon"})  # the gated model
        self.assertEqual(data["models"]["gemini-4-carbon"]["min_plan"], "pro")  # agy 1.5.20 offers Carbon on the Pro plan
        for v, cfg in data["vendors"].items():
            self.assertTrue({"cli", "host", "model_arg", "cooldown_minutes"} <= set(cfg), v)
        self.assertEqual(set(data["hosts"]), set(route.HOSTS))
        for host, order in data["hosts"].items():
            self.assertTrue(set(order) <= set(data["vendors"]), host)
        self.assertEqual({r: data["roles"][r].get("agent") for r in route.ROLES},
                         {"design": "designer", "implement": "implementer", "review": None, "read": "reader", "translate": None})
        for role in route.ROLES:
            self.assertIn(data["roles"][role]["grade"], route.GRADES)
            self.assertLessEqual(set(data["roles"][role]), {"grade", "read_only", "vendors", "agent"})
        # defaults point at registered pairs that qualify for that grade (by the committed grades)
        for vendor, by_grade in data["defaults"].items():
            for grade, entries in by_grade.items():
                for entry in entries:
                    mid, _, effort = entry.rpartition(":")
                    self.assertEqual(data["models"][mid]["vendor"], vendor, entry)
                    self.assertNotIn("candidate", data["models"][mid], entry)
                    # an effort outside grading.efforts is listed only to order picks when a user pins that effort
                    pinned = effort not in data["grading"]["efforts"]
                    self.assertTrue(route.grading.eligible(data, mid, effort, grade, any_effort=pinned), entry)
        for oid, o in data["orchestrators"].items():
            self.assertIn(o["vendor"], data["vendors"], oid)
            self.assertNotIn(oid, data["models"], oid)  # a separate block: no code that walks "models" sees it
            mid, _, effort = o["compare_as"].rpartition(":")
            self.assertIn(effort, data["models"][mid]["grades"], oid)
            self.assertEqual(data["models"][mid]["vendor"], o["vendor"], oid)
        self.assertEqual(data["orchestrators"]["gemini-pro-orchestrator-neon"]["compare_as"], "gemini-4-neon:high")
        self.assertEqual(data["orchestrators"]["gemini-pro-orchestrator"]["compare_as"], "gemini-4-carbon:high")
        self.assertIn("gemini-4-carbon", data["models"])
        self.assertIn("gemini-helium", data["models"])
        self.assertEqual(list(data["models"]).index("claude-fable-5-2"), 0)
        for mid in ("claude-fable-5-1", "claude-opus-5", "claude-opus-5-5", "claude-sonnet-5-5"):
            self.assertIn("superseded", data["unregistered"]["claude"][mid])

    def test_every_role_routes_on_both_hosts(self):
        for host in route.HOSTS:
            for role in route.ROLES:
                extra = ("--author-vendor", "claude") if role == "review" else ()
                code, r = self.route(role, *extra, host=host)
                self.assertEqual(code, 0, (host, role, r))


def kinds(r):
    return r["launch"]["kind"], r["launch"].get("agent"), r["launch"].get("escalate")


class LaunchTest(RouteBase):
    """Host x vendor x definition: how each pick is launched (design 2.3.3)."""

    def test_claude_desktop_session_adds_a_matching_subagent(self):
        r = self.assertPick(self.route("implement"), "claude-sonnet-5-6", "medium", "session")
        self.assertEqual(r["launch"]["also"], {"kind": "subagent", "host": "claude", "agent": "implementer"})
        r = self.assertPick(self.route("read"), "claude-sonnet-5-6", "low", "session")
        self.assertEqual(r["launch"]["also"]["agent"], "reader")
        r = self.assertPick(self.route("design"), "claude-opus-5-6", "medium", "session")
        self.assertEqual(r["launch"]["also"]["agent"], "designer")
        self.edit_file(".claude/agents/designer.md", "effort: medium", "effort: high")  # another pin: no match
        self.assertNotIn("also", self.route("design")[1]["launch"])
        self.edit_file(".claude/agents/implementer.md", "effort: medium", "effort: low")
        self.assertNotIn("also", self.route("implement")[1]["launch"])
        os.remove(os.path.join(self.root, ".claude/agents/reader.md"))
        self.assertNotIn("also", self.route("read")[1]["launch"])

    def test_claude_desktop_other_vendor_is_run(self):
        self.exhausted(claude={"since": PAST, "until": FUTURE, "evidence": "x", "source": "manual"},
                       **{"google-partner": {"since": PAST, "until": FUTURE, "evidence": "x", "source": "manual"}})
        r = self.assertPick(self.route("implement"), "gpt-6.2-sol", "medium", "run")
        self.assertNotIn("escalate", r["launch"])

    def test_claude_cli_host(self):
        r = self.assertPick(self.route("implement", host="claude"), "claude-sonnet-5-6", "medium", "subagent")
        self.assertEqual(r["launch"], {"kind": "subagent", "host": "claude", "agent": "implementer"})
        self.assertEqual(self.route("read", host="claude")[1]["launch"]["agent"], "reader")
        self.assertEqual(self.route("design", host="claude")[1]["launch"]["agent"], "designer")
        # the definition cannot set effort: a pick that differs from the pin goes through run.py
        self.edit_file(".claude/agents/designer.md", "effort: medium", "effort: high")
        self.assertPick(self.route("design", host="claude"), "claude-opus-5-6", "medium", "run")
        self.edit_file(".claude/agents/implementer.md", "effort: medium", "effort: low")
        self.assertPick(self.route("implement", host="claude"), "claude-sonnet-5-6", "medium", "run")
        self.edit_file(".claude/agents/implementer.md", "effort: low", "effort: medium")
        self.assertEqual(kinds(self.route("implement", host="claude")[1])[0], "subagent")
        # an alias cannot be compared with a model id: never a match
        self.edit_file(".claude/agents/implementer.md", "model: claude-sonnet-5-6", "model: sonnet")
        self.assertPick(self.route("implement", host="claude"), "claude-sonnet-5-6", "medium", "run")
        os.remove(os.path.join(self.root, ".claude/agents/implementer.md"))
        self.assertPick(self.route("implement", host="claude"), "claude-sonnet-5-6", "medium", "run")
        # other vendors, and roles without a definition: run, no escalate
        r = self.assertPick(self.route("review", "--author-vendor", "claude", host="claude"), "gpt-6.3-astra", "medium", "run")
        self.assertNotIn("escalate", r["launch"])
        self.assertEqual(kinds(self.route("translate", host="claude")[1]), ("run", None, None))

    def test_codex_host(self):
        # same vendor, pin equals the pick: the definition's name
        self.assertEqual(kinds(self.route("implement", host="codex")[1]), ("subagent", "implementer", None))
        # no matching definition (changed pin, missing file, role without one): agent default with arguments
        self.edit_file(".codex/agents/implementer.toml", 'model_reasoning_effort = "medium"', 'model_reasoning_effort = "high"')
        r = self.assertPick(self.route("implement", host="codex"), "gpt-6.2-sol", "medium", "subagent")
        self.assertEqual(r["launch"], {"kind": "subagent", "host": "codex", "agent": "default", "model": "gpt-6.2-sol",
                                       "reasoning_effort": "medium", "fork_turns": "none"})
        os.remove(os.path.join(self.root, ".codex/agents/designer.toml"))
        r = self.route("design", host="codex")[1]
        self.assertEqual((r["launch"]["agent"], r["launch"]["model"], r["launch"]["reasoning_effort"]),
                         ("default", "gpt-6.3-astra", "medium"))
        self.exhausted(google={"since": PAST, "until": FUTURE, "evidence": "x", "source": "manual"})
        self.local({"plans": {"google": "none"}})
        r = self.route("translate", host="codex")[1]  # no translate definition
        self.assertEqual((r["model"], r["launch"]["agent"]), ("gpt-6.2-sol", "default"))
        # a review is a read-only run, even with the host's own vendor (author claude -> openai reviewer)
        r = self.assertPick(self.route("review", "--author-vendor", "claude", host="codex"), "gpt-6.3-astra", "medium", "run")
        self.assertTrue(r["launch"]["escalate"])
        # every run on a Codex host asks for escalation, whatever the vendor
        self.local({"plans": {"openai": "none"}})
        r = self.assertPick(self.route("implement", host="codex"), "claude-sonnet-5-6", "medium", "run")
        self.assertTrue(r["launch"]["escalate"])

    def test_a_definition_whose_instructions_quote_other_settings_does_not_match(self):
        text = ('name = "implementer"\ndeveloper_instructions = """\nmodel = "gpt-6.2-sol"\nmodel_reasoning_effort = "medium"\n"""\n'
                'model = "gpt-6.1-terra"\nmodel_reasoning_effort = "medium"\n')
        with open(os.path.join(self.root, ".codex/agents/implementer.toml"), "w", encoding="utf-8") as f:
            f.write(text)
        r = self.assertPick(self.route("implement", host="codex"), "gpt-6.2-sol", "medium", "subagent")
        self.assertEqual(r["launch"]["agent"], "default")  # the definition really runs terra medium

    def test_agy_host_runs_everything(self):
        r = self.assertPick(self.route("implement", host="agy"), "gemini-helium", "medium", "run")
        self.assertTrue(r["launch"]["escalate"])
        self.assertIn("host=agy", r["notice"])
        for role in ("design", "read", "translate"):
            launch = self.route(role, host="agy")[1]["launch"]
            self.assertEqual(launch["kind"], "run", role)
            self.assertTrue(launch["escalate"], role)
        self.exhausted(google={"since": PAST, "until": FUTURE, "evidence": "x", "source": "manual"},
                       **{"google-partner": {"since": PAST, "until": FUTURE, "evidence": "x", "source": "manual"}})
        r = self.route("implement", host="agy")[1]
        self.assertEqual((r["vendor"], r["launch"]["kind"]), ("openai", "run"))

    def test_escalate_on_codex_and_agy(self):
        for host in ("claude-desktop", "claude"):
            for role in route.ROLES:
                r = self.route(role, "--author-vendor", "openai", host=host)[1] if role == "review" else self.route(role, host=host)[1]
                if r["launch"]["kind"] == "run":
                    self.assertNotIn("escalate", r["launch"], (host, role))
        for host in ("codex", "agy"):
            for role in route.ROLES:
                r = self.route(role, "--author-vendor", "claude", host=host)[1] if role == "review" else self.route(role, host=host)[1]
                if r["launch"]["kind"] == "run":
                    self.assertTrue(r["launch"]["escalate"], (host, role))

    def test_orchestrator_cap_applies_to_sessions_only(self):
        cap = ("--orchestrator-model", "claude-haiku-5-5", "--orchestrator-effort", "low")
        r = self.assertPick(self.route("implement", *cap), "claude-sonnet-5-6", "medium", "run")
        self.assertIn("native_model_cap", r["reason"])
        for host in ("claude", "codex", "agy"):
            r = self.route("implement", *cap, host=host)[1]
            self.assertNotIn("native_model_cap", r["reason"], host)
            self.assertNotIn("Orchestrator cap", r["notice"], host)
        self.assertEqual(kinds(self.route("implement", *cap, host="claude")[1])[0], "subagent")

    def test_a_missing_cli_is_checked_only_for_run(self):
        env = {"TAGTEAM_CLI_OPENAI": "[]", "TAGTEAM_CLI_GOOGLE": "[]"}  # no claude CLI
        self.assertPick(self.route("implement", env=env), "claude-sonnet-5-6", "medium", "session")
        self.assertPick(self.route("implement", host="claude", env=env), "claude-sonnet-5-6", "medium", "subagent")
        self.edit_file(".claude/agents/implementer.md", "effort: medium", "effort: low")
        r = self.assertPick(self.route("implement", host="claude", env=env), "gpt-6.2-sol", "medium", "run")
        self.assertIn("cli_missing:claude", r["reason"])

    def test_host_default_guess_and_notice(self):
        guesses = (({"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}, "claude-desktop"),
                   ({"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"}, "claude"),
                   ({"CLAUDECODE": "1"}, "claude"),
                   ({}, "codex"),
                   ({"ANTIGRAVITY_CONVERSATION_ID": "c-1"}, "agy"),
                   # an agy started from Claude inherits CLAUDECODE: the agy variable wins
                   ({"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "claude-desktop", "ANTIGRAVITY_CONVERSATION_ID": "c-1"}, "agy"),
                   ({"ANTIGRAVITY_CONVERSATION_ID": ""}, "codex"))
        for env, want in guesses:
            with self.subTest(env), mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(route.default_host(), want)
        for host in route.HOSTS:
            self.assertEqual(self.route("read", host=host)[1]["host"], host)
        self.assertEqual(self.go("--role", "read", "--host", "nope")[0], 2)


class AgyHostTest(RouteBase):
    """agy as the orchestrator host (design m5 5.1, 5.2; a review is routed at the author's grade as on every host)."""
    # agy 1.6.1 lists two built-in Orchestrator ids: Neon and Carbon (the Argon one of agy 1.5.20 is gone)
    ORCH = "gemini-pro-orchestrator"
    NEON = "gemini-pro-orchestrator-neon"

    def review(self, *extra, host="agy", env=None):
        return self.go("--role", "review", "--json", "--host", host, *extra, env=env)

    def test_review_never_goes_to_the_authors_vendor(self):
        r = self.assertPick(self.review("--author-vendor", "google", "--grade", "A"), "gpt-6.3-astra", "medium", "run")
        self.assertEqual(r["vendor"], "openai")
        self.assertIn("author_vendor_excluded:google", r["reason"])
        self.assertIn("--read-only", r["launch"]["command"])
        self.assertTrue(r["launch"]["escalate"])

    def assertNoFloor(self, r):
        """No agy-specific grade rule: the removed review floor left no reason and no notice behind."""
        self.assertFalse([x for x in r["reason"] if "floor" in x], r["reason"])
        self.assertNotIn("review grade raised", r["notice"])
        self.assertNotIn("floor", r["notice"])

    def test_a_review_on_agy_is_routed_at_the_authors_grade(self):
        for grade in ("D", "C", "B", "A", "S"):
            for host in ("agy", "claude-desktop", "claude", "codex"):
                with self.subTest(grade=grade, host=host):
                    code, r = self.review("--author-vendor", "google", "--grade", grade, host=host)
                    self.assertEqual((code, r["grade"]), (0, grade))
                    self.assertNoFloor(r)
                    self.assertNotIn("raised", r["notice"])

    def test_a_grade_taken_from_the_authors_model_is_kept_on_agy(self):
        code, r = self.review("--author-model", "gemini-helium", "--author-effort", "low")  # below every grade: D
        self.assertEqual((code, r["grade"], r["vendor"]), (0, "D", "openai"))
        self.assertNoFloor(r)

    def test_a_review_grade_pin_or_task_grade_below_a_yields_to_the_authors_grade_on_agy_as_elsewhere(self):
        # a review always carries the author's grade, and that grade replaces a roles.review.grade pin and a task grade
        # (Router.spec); on agy nothing lifts either of them to A any more
        self.local({"roles": {"review": {"grade": "C"}}})
        for host in ("agy", "claude"):
            for grade in ("C", "B"):
                with self.subTest(host=host, pin="C", author=grade):
                    code, r = self.review("--author-vendor", "claude", "--grade", grade, host=host)
                    self.assertEqual((code, r["grade"]), (0, grade))
                    self.assertNoFloor(r)
        self.local({"tasks": {"r": {"about": "x", "base": "review", "grade": "C"}}})
        for host in ("agy", "claude"):
            with self.subTest(host=host, task="C", author="C"):  # the task's grade C is honoured when it is the author's
                code, r = self.go("--task", "r", "--json", "--host", host, "--author-vendor", "claude", "--grade", "C")
                self.assertEqual((code, r["grade"], r["task_applied"]), (0, "C", True))
                self.assertNoFloor(r)
            with self.subTest(host=host, task="C", author="B"):  # another author's grade wins: the task falls back
                code, r = self.go("--task", "r", "--json", "--host", host, "--author-vendor", "claude", "--grade", "B")
                self.assertEqual((code, r["grade"], r["task_applied"]), (0, "B", False))
                self.assertIn("task_fallback:unavailable:task", r["reason"])
                self.assertNoFloor(r)

    def test_a_pinned_reviewer_below_the_authors_grade_is_kept_as_on_other_hosts(self):
        self.local({"roles": {"review": {"model": "gpt-6.1-terra", "effort": "low"}}})  # grade none
        for host in ("agy", "claude"):
            with self.subTest(host):
                r = self.assertPick(self.review("--author-vendor", "google", "--grade", "C", host=host), "gpt-6.1-terra", "low")
                self.assertEqual(r["grade"], "C")
                self.assertIn("user_override", r["reason"])
                self.assertIn("override_grade_mismatch", r["reason"])
                self.assertNoFloor(r)
        self.local({"roles": {"review": {"model": "gpt-6.1-terra", "effort": "medium"}}})  # grade C
        r = self.assertPick(self.review("--author-vendor", "google", "--grade", "C"), "gpt-6.1-terra", "medium")
        self.assertEqual(r["reason"], ["user_override"])

    def test_a_task_vendor_preference_keeps_its_grade_on_agy(self):
        self.local({"tasks": {"r": {"about": "x", "base": "review", "vendor": "claude", "grade": "B"}}})
        for host in ("agy", "claude"):
            with self.subTest(host):
                code, r = self.go("--task", "r", "--json", "--host", host, "--author-vendor", "google", "--grade", "B")
                self.assertEqual((code, r["vendor"], r["grade"], r["task_applied"]), (0, "claude", "B", True))
                self.assertNoFloor(r)
                self.assertFalse([x for x in r["reason"] if x.startswith("task_fallback")])

    def test_a_task_model_at_the_authors_grade_is_honoured_on_agy(self):
        self.local({"tasks": {"r": {"about": "x", "base": "review", "model": "gpt-6.1-terra", "effort": "medium"}}})
        code, r = self.go("--task", "r", "--json", "--host", "agy", "--author-vendor", "google", "--grade", "C")
        self.assertEqual((code, r["task_applied"], r["grade"], r["model"]), (0, True, "C", "gpt-6.1-terra"))
        self.assertNoFloor(r)

    def test_incomplete_is_still_exit_3_on_agy(self):
        self.local({"plans": {"openai": "none", "claude": "none"}})
        code, r = self.review("--author-vendor", "google", "--grade", "B")
        self.assertEqual((code, r["status"]), (3, "incomplete"))

    def test_other_roles_keep_their_grade_on_agy(self):
        # google's own models have no C: read goes to openai, still at C
        r = self.assertPick(self.go("--role", "read", "--json", "--host", "agy"), "gpt-6.1-terra", "medium", "run")
        self.assertEqual(r["grade"], "C")
        self.assertNoFloor(r)

    def test_orchestrator_is_compared_as_carbon_high(self):
        # the shipped Carbon high and Neon high are both A: the test's copy makes the compared cell B, so the worker is stronger
        def weaker_carbon_high(d):
            d["models"]["gemini-4-carbon"]["grades"]["high"] = "B"
            d["defaults"]["google"]["A"].remove("gemini-4-carbon:high")
        self.models_edit(weaker_carbon_high)
        code, r = self.go("--role", "design", "--json", "--host", "agy", "--orchestrator-model", self.ORCH)
        # a design stronger than the orchestrator asks nothing: only a raise to S or xhigh/max does
        self.assertEqual((code, r["model"], r["effort"], r["ask_user"]), (0, "gemini-4-neon", "high", False))
        self.assertEqual(route.grading.cell_grade(route.load_json(os.path.join(self.cfg, "models.json"), True),
                                                  "gemini-4-carbon", "high"), "B")
        self.assertIn("compared as gemini-4-carbon high", r["notice"])
        self.assertNotIn("Ask the user", r["notice"])
        self.assertNotIn("Pass --orchestrator-model", r["notice"])
        self.assertEqual(r["launch"]["kind"], "run")
        self.assertTrue(r["launch"]["escalate"])

    def test_the_assumption_comes_from_compare_as(self):
        self.models_edit(lambda d: d["orchestrators"][self.ORCH].update(compare_as="gemini-4-neon:medium"))
        code, r = self.go("--role", "design", "--json", "--host", "agy", "--orchestrator-model", self.ORCH)
        self.assertEqual((code, r["ask_user"]), (0, False))
        self.assertIn("compared as gemini-4-neon medium", r["notice"])

    def test_the_note_is_added_to_every_result_and_only_for_an_orchestrator(self):
        for role in ("implement", "read", "translate"):
            with self.subTest(role):
                r = self.go("--role", role, "--json", "--host", "agy", "--orchestrator-model", self.ORCH)[1]
                self.assertIn("compared as gemini-4-carbon high", r["notice"])
                self.assertIs(r["ask_user"], False)
        r = self.go("--role", "design", "--json", "--host", "agy", "--orchestrator-model", "gemini-4-carbon")[1]
        self.assertNotIn("compared as", r["notice"])  # a normal model needs no note
        self.local({"plans": {"google": "none", "claude": "none", "openai": "none"}})
        code, r = self.go("--role", "design", "--json", "--host", "agy", "--orchestrator-model", self.ORCH)
        self.assertEqual((code, r["status"]), (4, "none"))
        self.assertIn("compared as gemini-4-carbon high", r["notice"])

    def test_an_orchestrator_takes_no_effort(self):
        for effort in ("high", "low"):
            with self.subTest(effort):
                code, out = self.go("--role", "design", "--host", "agy", "--orchestrator-model", self.ORCH,
                                    "--orchestrator-effort", effort)
                self.assertEqual((code, out), (2, ""))

    def test_an_orchestrator_author_is_reviewed_at_the_units_difficulty(self):
        # its effort is fixed, so its compare_as pair says nothing about the unit: --grade is the base, never a raise
        code, r = self.review("--author-model", self.NEON, "--grade", "B")
        self.assertEqual((code, r["grade"], r["vendor"], r["ask_user"]), (0, "B", "openai", False))
        self.assertNoFloor(r)
        self.assertIn("author_vendor_excluded:google", r["reason"])
        self.assertFalse([x for x in r["reason"] if x.startswith("raised:")], r["reason"])
        self.assertNotIn("Grade raised", r["notice"])
        code, r = self.review("--author-model", self.ORCH, "--grade", "S")
        self.assertEqual((code, r["grade"], r["ask_user"]), (0, "S", False))
        self.assertFalse([x for x in r["reason"] if x.startswith("raised:")], r["reason"])
        self.assertNotIn("Grade raised", r["notice"])
        # a matching --author-vendor is accepted; nothing is inferred from the pair of a real worker
        self.assertEqual(self.review("--author-model", self.NEON, "--author-vendor", "google", "--grade", "B")[0], 0)
        code, r = self.review("--author-model", "gemini-4-neon", "--author-effort", "high")
        self.assertEqual((code, r["grade"]), (0, "A"))

    def test_an_orchestrator_author_needs_a_grade_and_takes_no_effort(self):
        self.assertEqual(self.review("--author-model", self.NEON)[0], 2)
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"TAGTEAM_CONFIG_DIR": self.cfg, "TAGTEAM_STATE_DIR": self.state}), \
                contextlib.redirect_stderr(err):
            code = route.main(["--role", "review", "--host", "agy", "--author-model", self.NEON])
        self.assertEqual(code, 2)
        self.assertIn("--grade", err.getvalue())
        for extra in (("--author-effort", "high", "--grade", "B"), ("--author-vendor", "openai", "--grade", "B")):
            with self.subTest(extra):
                self.assertEqual(self.review("--author-model", self.NEON, *extra)[0], 2)

    def test_a_bad_compare_as_is_a_config_error(self):
        for compare_as in ("nope:high", "gemini-4-carbon:xhigh", "gemini-4-carbon", None):
            with self.subTest(compare_as):
                self.models_edit(lambda d: d["orchestrators"][self.ORCH].update(compare_as=compare_as))
                self.assertEqual(self.go("--role", "design", "--host", "agy", "--orchestrator-model", self.ORCH)[0], 2)

    def test_orchestrator_on_a_claude_desktop_host_is_compared_too(self):
        # compared as Carbon high: Opus medium is another vendor and not above the effort, so it stays a native session
        r = self.assertPick(self.go("--role", "design", "--json", "--orchestrator-model", self.ORCH),
                            "claude-opus-5-6", "medium", "session")
        self.assertNotIn("native_model_cap", r["reason"])
        self.assertIn("compared as gemini-4-carbon high", r["notice"])

    def test_claude_effort_is_used_on_claude_hosts_only(self):
        env = dict(CLIS, CLAUDE_EFFORT="high")
        cap = ("--orchestrator-model", "claude-sonnet-5-6")
        # no --orchestrator-effort: the variable stands in on a Claude host (the native cap of a desktop session)
        low = ("--role", "implement", "--json", "--orchestrator-model", "claude-sonnet-5-6")  # claude-desktop
        r = self.go(*low, env=dict(CLIS, CLAUDE_EFFORT="low"))[1]
        self.assertEqual(r["launch"]["kind"], "run")  # Sonnet medium is above the cap low
        self.assertIn("native_model_cap", r["reason"])
        self.assertEqual(self.go(*low)[1]["launch"]["kind"], "session")  # without the variable: no cap known
        self.assertIn("Check orchestrator cap", self.go(*low)[1]["notice"])
        # ... and is ignored elsewhere: an agy or Codex started from Claude inherits it; ask_user never depends on it
        for host in ("agy", "codex"):
            with self.subTest(host):
                r = self.go("--role", "design", "--json", "--host", host, *cap, env=env)[1]
                self.assertIs(r["ask_user"], False)
                self.assertNotIn("Pass --orchestrator-model/--orchestrator-effort", r["notice"])

    def test_agy_host_without_any_orchestrator_does_not_ask(self):
        r = self.go("--role", "design", "--json", "--host", "agy")[1]
        self.assertIs(r["ask_user"], False)

    def test_neon_is_an_orchestrator_like_the_other_built_in_one(self):
        # agy lists more than one built-in Orchestrator model; an interactive session offers Neon. Same handling as Carbon.
        for effort in (None, "high"):
            extra = ("--orchestrator-effort", effort) if effort else ()
            code, out = self.go("--role", "design", "--json", "--host", "agy", "--orchestrator-model", self.NEON, *extra)
            if effort:
                self.assertEqual((code, out), (2, ""))  # takes no effort, like Carbon
            else:
                self.assertEqual(code, 0)
                self.assertIn("compared as gemini-4-neon high", out["notice"])  # compare_as is used
                self.assertEqual(out["ask_user"], self.go("--role", "design", "--json", "--host", "agy",
                                                         "--orchestrator-model", self.ORCH)[1]["ask_user"])
        self.models_edit(lambda d: d["orchestrators"][self.NEON].update(compare_as="gemini-helium:xhigh"))
        r = self.go("--role", "design", "--json", "--host", "agy", "--orchestrator-model", self.NEON)[1]
        self.assertIn("compared as gemini-helium xhigh", r["notice"])  # edited per id: the two entries are independent
        r = self.go("--role", "design", "--json", "--host", "agy", "--orchestrator-model", self.ORCH)[1]
        self.assertIn("compared as gemini-4-carbon high", r["notice"])

    def test_the_agy_1_6_1_orchestrator_ids_are_accepted_like_the_others(self):
        for model, compared in ((self.ORCH, "gemini-4-carbon high"), (self.NEON, "gemini-4-neon high")):
            with self.subTest(model):
                code, out = self.go("--role", "design", "--json", "--host", "agy", "--orchestrator-model", model)
                self.assertEqual(code, 0)
                self.assertIn("compared as " + compared, out["notice"])
                self.assertIs(out["ask_user"], False)
                code, out = self.go("--role", "design", "--json", "--host", "agy", "--orchestrator-model", model,
                                    "--orchestrator-effort", "high")
                self.assertEqual((code, out), (2, ""))  # takes no effort, like the other built-in ones

    def worker_launch(self, model):
        prompt = os.path.join(self.tmp, "prompt.txt")
        with open(prompt, "w", encoding="utf-8") as f:
            f.write("x")
        env = dict(os.environ, TAGTEAM_CONFIG_DIR=self.cfg, TAGTEAM_STATE_DIR=self.state)
        env.pop("HARNESS_DELEGATE_RUN", None)
        return subprocess.run([sys.executable, os.path.join(TAGTEAM, "run.py"), "--vendor", "google", "--model", model,
                               "--effort", "high", "--prompt-file", prompt], capture_output=True, text=True, env=env, timeout=60)

    def test_run_py_rejects_the_orchestrator_ids_as_a_worker_model(self):
        # the ids live in "orchestrators", not "models": a worker launch with one must fail before any CLI starts
        for model in (self.ORCH, self.NEON):
            with self.subTest(model):
                proc = self.worker_launch(model)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("not registered", proc.stdout + proc.stderr)


class AskUserTest(RouteBase):
    """ask_user is true only when a raise reaches S or xhigh/max; a design stronger than the orchestrator asks nothing."""

    def test_no_raise_never_asks(self):
        for extra in ((), ("--orchestrator-model", "claude-haiku-5-5", "--orchestrator-effort", "low"),
                      ("--orchestrator-model", "mystery", "--orchestrator-effort", "high")):
            for role in ("design", "implement", "read", "translate"):
                r = self.route(role, *extra)[1]
                self.assertIs(r["ask_user"], False, (role, extra))
                self.assertNotIn("Ask the user", r["notice"])
                self.assertNotIn("Pass --orchestrator-model", r["notice"])
                self.assertFalse([x for x in r["reason"] if x.startswith("raised:")], r["reason"])
        for host in route.HOSTS:
            self.assertIs(self.route("design", host=host)[1]["ask_user"], False, host)

    def test_a_review_at_the_authors_grade_s_asks_nothing(self):
        r = self.route("review", "--author-model", "claude-fable-5-2", "--author-effort", "high")[1]
        self.assertEqual((r["grade"], r["model"], r["effort"], r["ask_user"]), ("S", "gpt-6.3-astra", "high", False))
        self.assertFalse([x for x in r["reason"] if x.startswith("raised:")])

    def test_a_grade_raise_is_stated_and_asks_only_at_s(self):
        r = self.route("implement", "--grade", "A")[1]
        self.assertEqual((r["model"], r["effort"], r["grade"], r["ask_user"]), ("claude-opus-5-6", "medium", "A", False))
        self.assertIn("raised:grade:B->A", r["reason"])
        self.assertIn("Grade raised from B to A (requested).", r["notice"])
        r = self.route("design", "--grade", "S")[1]
        self.assertEqual((r["model"], r["effort"], r["ask_user"]), ("claude-opus-5-6", "high", True))
        self.assertIn("raised:grade:A->S", r["reason"])
        self.assertIn("Ask the user before launching", r["notice"])
        self.assertIn("grade raised from A to S", r["ask_reason"])
        # a lower grade or the role's own grade is no raise
        for argv in (("implement", "--grade", "B"), ("design", "--grade", "C")):
            r = self.route(*argv)[1]
            self.assertIs(r["ask_user"], False, argv)
            self.assertFalse([x for x in r["reason"] if x.startswith("raised:")], argv)

    def test_a_review_raise_is_counted_from_the_authors_cell_grade(self):
        author = ("--author-model", "claude-sonnet-5-6", "--author-effort", "medium")  # B
        r = self.route("review", *author)[1]
        self.assertEqual((r["grade"], r["model"], r["effort"], r["ask_user"]), ("B", "gpt-6.2-sol", "medium", False))
        r = self.route("review", *author, "--grade", "A")[1]
        self.assertEqual((r["grade"], r["model"], r["ask_user"]), ("A", "gpt-6.3-astra", False))
        self.assertIn("raised:grade:B->A", r["reason"])
        r = self.route("review", *author, "--grade", "S")[1]
        self.assertEqual((r["grade"], r["model"], r["effort"], r["ask_user"]), ("S", "gpt-6.3-astra", "high", True))
        # --grade alone is the author's grade as given: no raise
        r = self.route("review", "--author-vendor", "claude", "--grade", "S")[1]
        self.assertEqual((r["grade"], r["ask_user"]), ("S", False))
        # the author's grade comes from the effective project settings
        self.override(grades={"claude-sonnet-5-6": {"medium": "A"}})
        self.assertEqual(self.route("review", *author)[1]["grade"], "A")
        # an author cell below every grade is reviewed at D
        r = self.route("review", "--author-model", "claude-haiku-5-5", "--author-effort", "low")[1]
        self.assertEqual((r["grade"], r["model"], r["effort"]), ("D", "gpt-6-luna", "medium"))

    def test_raise_effort_takes_the_next_effort_of_the_picked_model(self):
        r = self.route("implement", "--raise-effort")[1]
        self.assertEqual((r["model"], r["effort"], r["ask_user"]), ("claude-sonnet-5-6", "high", False))
        self.assertIn("raised:effort:medium->high", r["reason"])
        self.assertIn("effort raised from medium to high (requested)", r["notice"])
        self.assertEqual(r["grade"], "B")  # the served grade; cell_grade is the raised pair's own
        self.assertEqual(r["cell_grade"], "B")
        r = self.route("design", "--raise-effort")[1]
        self.assertEqual((r["model"], r["effort"], r["ask_user"]), ("claude-opus-5-6", "high", False))  # only xhigh/max or a raise to grade S asks
        self.assertEqual((r["grade"], r["cell_grade"]), ("A", "S"))
        r = self.route("design", "--grade", "S", "--raise-effort")[1]
        self.assertEqual((r["model"], r["effort"], r["ask_user"]), ("claude-opus-5-6", "xhigh", True))  # S asks
        # to xhigh: asks first
        self.local({"roles": {"implement": {"effort": "high"}}})
        r = self.route("implement", "--raise-effort")[1]
        self.assertEqual((r["model"], r["effort"], r["ask_user"]), ("claude-sonnet-5-6", "xhigh", True))
        self.assertIn("effort raised to xhigh", r["ask_reason"])

    def test_raise_effort_stops_at_max_effort(self):
        # openai's max_effort is high: Sol medium (B) and Astra medium (A) can go to high, a pick at high no further
        r = self.route("implement", "--raise-effort", host="codex")[1]
        self.assertEqual((r["model"], r["effort"]), ("gpt-6.2-sol", "high"))
        r = self.route("design", "--raise-effort", host="codex")[1]
        self.assertEqual((r["model"], r["effort"]), ("gpt-6.3-astra", "high"))
        self.local({"roles": {"implement": {"effort": "high"}}})
        code, r = self.route("implement", "--raise-effort", host="codex")
        self.assertEqual((code, r["status"]), (4, "none"))
        self.assertIn("cannot raise the effort of gpt-6.2-sol above high", r["notice"])
        self.assertIn("raise_effort_impossible", r["reason"])

    def test_no_upward_fallback(self):
        # D has no google cell: on agy the read goes to another vendor at D, never to a google C cell
        r = self.route("read", "--grade", "D", host="agy")[1]
        self.assertEqual((r["vendor"], r["grade"]), ("openai", "D"))
        self.assertEqual((r["model"], r["effort"]), ("gpt-6-luna", "medium"))
        # no vendor has a D cell: a clear failure, not a C pick
        self.local({"models": {"claude-haiku-5-5": {"enabled": False}, "gpt-6-luna": {"enabled": False}}})
        code, r = self.route("read", "--grade", "D")
        self.assertEqual((code, r["status"]), (4, "none"))
        self.assertIn("no usable model found at grade D", r["notice"])
        code, r = self.route("review", "--author-vendor", "google", "--grade", "D")
        self.assertEqual((code, r["status"]), (3, "incomplete"))
        self.assertIn("at grade D", r["notice"])
        # a vendor without its grade's cell goes to another vendor at the same grade
        self.local({"models": {m: {"enabled": False} for m in ("claude-opus-5-6", "claude-sonnet-5-6")}})
        r = self.route("implement")[1]
        self.assertEqual((r["vendor"], r["grade"], r["model"], r["effort"]), ("openai", "B", "gpt-6.2-sol", "medium"))


class CandidateModelTest(RouteBase):
    """The shipped `candidate` (Claude Fable 5.2) keeps its grades but is never chosen automatically; low effort is picked only as Claude Sonnet 5.6 low at C."""
    FABLE = "claude-fable-5-2"

    def test_never_picked_automatically_at_any_grade(self):
        # also when it is the only Claude model left that has the grade
        others = {"models": {m: {"enabled": False} for m in ("claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5")}}
        for local in ({}, others, dict(others, plans={"openai": "none", "google": "none"})):
            self.local(local)
            for host in route.HOSTS:
                for role in route.ROLES:
                    for grade in route.GRADES:
                        extra = ("--author-vendor", "openai") if role == "review" else ()
                        with self.subTest(local=local, host=host, role=role, grade=grade):
                            code, r = self.route(role, "--grade", grade, *extra, host=host)
                            self.assertIn(code, (0, 3, 4))
                            if code == 0:
                                self.assertNotEqual(r["model"], self.FABLE)
                                if (r["model"], r["effort"]) == ("claude-sonnet-5-6", "low"):
                                    self.assertEqual(grade, "C")  # the one low cell with a grade
                                else:
                                    self.assertIn(r["effort"], ("medium", "high"))
                            if "plans" in local:  # Fable alone has S, A and B cells here: a clear failure, not Fable
                                self.assertNotEqual(code, 0, r)

    def test_a_pin_still_selects_it(self):
        self.local({"roles": {"design": {"model": self.FABLE}}})
        r = self.assertPick(self.route("design"), self.FABLE, "medium", "session")
        self.assertEqual((r["grade"], r["reason"]), ("A", ["user_override"]))
        self.local({"roles": {"design": {"model": self.FABLE, "effort": "low"}}})
        self.assertEqual(self.assertPick(self.route("design"), self.FABLE, "low")["grade"], "B")
        self.local({"tasks": {"deep": {"about": "x", "base": "design", "model": self.FABLE, "grade": "S"}}})
        r = self.assertPick(self.go("--task", "deep", "--json"), self.FABLE, "high")
        self.assertTrue(r["task_applied"])

    def test_as_the_author_it_gives_a_review_its_own_grade(self):
        r = self.route("review", "--author-model", self.FABLE, "--author-effort", "high")[1]
        self.assertEqual((r["grade"], r["vendor"], r["model"], r["effort"]), ("S", "openai", "gpt-6.3-astra", "high"))
        self.assertIn("author_vendor_excluded:claude", r["reason"])
        self.assertFalse([x for x in r["reason"] if x.startswith("raised:")])


class DefinitionTest(unittest.TestCase):
    def test_read_definition_formats(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, ".claude", "agents"))
            os.makedirs(os.path.join(root, ".codex", "agents"))
            md = os.path.join(root, ".claude", "agents", "a.md")
            with open(md, "w", encoding="utf-8", newline="") as f:
                f.write('---\r\nname: a\r\ndescription: "model: nope"\r\nmodel: "claude-opus-5-6"\r\neffort: high\r\n---\r\nmodel: body\r\n')
            self.assertEqual(route.read_definition(root, "claude", "a"), ("claude-opus-5-6", "high"))
            with open(md, "w", encoding="utf-8") as f:
                f.write("---\nmodel: sonnet\n---\n")  # no effort: unusable
            self.assertIsNone(route.read_definition(root, "claude", "a"))
            with open(md, "w", encoding="utf-8") as f:
                f.write("no front matter\nmodel: x\neffort: y\n")
            self.assertIsNone(route.read_definition(root, "claude", "a"))
            toml = os.path.join(root, ".codex", "agents", "a.toml")
            with open(toml, "w", encoding="utf-8") as f:
                f.write('name = "a"\nmodel = "gpt-6.1-sol"\nmodel_reasoning_effort = "xhigh"\ndeveloper_instructions = """\nmodel = "x"\n"""\n')
            self.assertEqual(route.read_definition(root, "codex", "a"), ("gpt-6.1-sol", "xhigh"))
            self.assertIsNone(route.read_definition(root, "codex", "missing"))
            self.assertIsNone(route.read_definition(root, "google", "a"))

    EXAMPLE_TOML = (
        'name = "a"\n'
        'developer_instructions = """\n'
        'Example settings, not real ones:\n'
        'model = "claude-haiku-5-5"\n'
        'model_reasoning_effort = "low"\n'
        '"""\n'
        "note = \'\'\'\nmodel = 'x'\n\'\'\'\n"
        'model = "gpt-6.1-sol"  # the real settings come after the strings\n'
        'model_reasoning_effort = "xhigh"\n'
        '[profile]\n'
        'model = "from-a-table"\n')

    def read_toml(self, text, no_tomllib):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, ".codex", "agents"))
            with open(os.path.join(root, ".codex", "agents", "a.toml"), "w", encoding="utf-8") as f:
                f.write(text)
            with mock.patch.object(route, "tomllib", None) if no_tomllib else contextlib.nullcontext():
                return route.read_definition(root, "codex", "a")

    def test_toml_definition_reads_only_top_level_settings(self):
        modes = (True, False) if route.tomllib is not None else (True,)  # the small parser always; tomllib where present
        for no_tomllib in modes:
            self.assertEqual(self.read_toml(self.EXAMPLE_TOML, no_tomllib), ("gpt-6.1-sol", "xhigh"), no_tomllib)
            # example lines inside a multi-line string are never the setting
            only_examples = self.EXAMPLE_TOML.split("model = \"gpt-6.1-sol\"")[0]
            self.assertIsNone(self.read_toml(only_examples, no_tomllib), no_tomllib)
            # settings after a table header belong to that table
            self.assertIsNone(self.read_toml('name = "a"\n[profile]\nmodel = "m"\nmodel_reasoning_effort = "low"\n', no_tomllib))
            self.assertEqual(self.read_toml("model = 'gpt-6.1-sol'\nmodel_reasoning_effort = 'low'\n", no_tomllib),
                             ("gpt-6.1-sol", "low"), no_tomllib)

    def test_shipped_definitions_pin_full_model_ids(self):
        with open(os.path.join(TAGTEAM, "models.json"), encoding="utf-8") as f:
            models = json.load(f)
        with tempfile.TemporaryDirectory() as root:
            shutil.copytree(os.path.join(HARNESS, "claude", "agents"), os.path.join(root, ".claude", "agents"))
            shutil.copytree(os.path.join(HARNESS, "codex", "agents"), os.path.join(root, ".codex", "agents"))
            for family in ("claude", "codex"):
                for name in ("designer", "implementer", "reader"):
                    model, effort = route.read_definition(root, family, name)
                    self.assertIn(model, models["models"], (family, name))  # a model id, not an alias
                    self.assertIn(effort, models["models"][model]["grades"], (family, name))
            self.assertEqual(route.read_definition(root, "codex", "designer"), ("gpt-6.3-astra", "medium"))
            # each definition pins its host vendor's ladder head for the role's grade, so the default pick launches it
            for family, vendor in (("claude", "claude"), ("codex", "openai")):
                for name, role in (("designer", "design"), ("implementer", "implement"), ("reader", "read")):
                    head = models["defaults"][vendor][models["roles"][role]["grade"]][0]
                    self.assertEqual("%s:%s" % route.read_definition(root, family, name), head, (family, name))


class TaskTest(RouteBase):
    def tasks(self, **tasks):
        local = {}
        try:
            with open(os.path.join(self.cfg, "models.local.json"), encoding="utf-8") as f:
                local = json.load(f)
        except OSError:
            pass
        local["tasks"] = {k: dict({"about": "about " + k, "base": "implement"}, **v) for k, v in tasks.items()}
        self.local(local)

    def task(self, name, *extra, **kw):
        return self.go("--task", name, "--json", *extra, **kw)

    def test_model_preference(self):
        self.tasks(vision={"model": "gpt-6.1-terra"})
        r = self.assertPick(self.task("vision"), "gpt-6.1-terra", "high", "run")  # Terra reaches B only at xhigh: its top automatic effort
        self.assertEqual((r["task"], r["task_applied"], r["role"]), ("vision", True, "implement"))
        self.assertIn("user_override", r["reason"])
        self.assertEqual(self.go("--task", "vision", "--role", "implement", "--json")[1]["model"], "gpt-6.1-terra")
        self.tasks(vision={"model": "claude-opus-5-6", "effort": "xhigh"})
        self.assertPick(self.task("vision"), "claude-opus-5-6", "xhigh")
        self.tasks(vision={"model": "gpt-6.1-terra", "effort": "max"})  # clamped to the model's highest effort
        r = self.assertPick(self.task("vision"), "gpt-6.1-terra", "xhigh")
        self.assertIn("effort_clamped", r["reason"])
        self.assertTrue(r["task_applied"])

    def test_effort_vendor_and_grade_preferences(self):
        self.tasks(deep={"effort": "max"})
        r = self.assertPick(self.task("deep"), "claude-sonnet-5-6", "max")
        self.assertTrue(r["task_applied"])
        self.tasks(html={"vendor": "google"})
        r = self.assertPick(self.task("html"), "gemini-helium", "medium", "run")  # base grade B inside the vendor
        self.assertEqual((r["vendor"], r["task_applied"]), ("google", True))
        self.tasks(sharp={"grade": "A"})
        r = self.assertPick(self.task("sharp"), "claude-opus-5-6", "medium")
        self.assertEqual((r["grade"], r["task_applied"]), ("A", True))
        self.tasks(sharp={"vendor": "openai", "grade": "S"})
        self.assertPick(self.task("sharp"), "gpt-6.3-astra", "high")

    def test_grade_only_task_ignores_the_role_effort_pin(self):
        self.local({"roles": {"implement": {"effort": "max"}},
                    "tasks": {"sharp": {"about": "x", "base": "implement", "grade": "A"}}})
        r = self.assertPick(self.task("sharp"), "claude-opus-5-6", "medium")  # the pin is dropped with the grade change; the table decides
        self.assertTrue(r["task_applied"])
        self.assertPick(self.route("implement"), "claude-sonnet-5-6", "max")  # without the task the pin stays
        # a pinned model and effort: the grade picks the effort of that model
        self.local({"roles": {"implement": {"model": "claude-sonnet-5-6", "effort": "xhigh"}},
                    "tasks": {"sharp": {"about": "x", "base": "implement", "grade": "S"}}})
        # no Sonnet effort within grading.efforts qualifies for S: the task is not honoured, the role pin routes
        r = self.assertPick(self.task("sharp"), "claude-sonnet-5-6", "xhigh")
        self.assertEqual((r["grade"], r["task_applied"]), ("B", False))
        # an explicit task effort still wins over the role pin
        self.local({"roles": {"implement": {"effort": "max"}},
                    "tasks": {"sharp": {"about": "x", "base": "implement", "grade": "A", "effort": "xhigh"}}})
        self.assertPick(self.task("sharp"), "claude-opus-5-6", "xhigh")  # Opus xhigh is S; Sonnet xhigh is B, too low for A

    def test_task_layer_goes_over_role_pins(self):
        self.local({"roles": {"implement": {"model": "claude-opus-5-6", "effort": "xhigh"}},
                    "tasks": {"html": {"about": "x", "base": "implement", "vendor": "google"}}})
        self.assertPick(self.task("html"), "gemini-helium", "medium")
        self.assertPick(self.route("implement"), "claude-opus-5-6", "xhigh")  # no task: unchanged

    def test_a_task_alone_equals_its_base_role(self):
        self.tasks(plain={})
        for host in route.HOSTS:
            base = self.route("implement", host=host)[1]
            task = self.task("plain", host=host)[1]
            self.assertTrue(task["task_applied"])
            for key in ("model", "effort", "vendor", "launch", "reason"):
                self.assertEqual(task[key], base[key], (host, key))

    def fallback(self, expect_cause, **task):
        self.tasks(t=task)
        base = self.route("implement")[1]
        code, r = self.task("t")
        self.assertEqual(code, 0, r)
        self.assertFalse(r["task_applied"])
        self.assertEqual(r["task"], "t")
        self.assertIn("task_fallback:" + expect_cause, r["reason"])
        self.assertIn("task t preference unusable (%s), routed as implement" % expect_cause, r["notice"])
        for key in ("model", "effort", "vendor", "launch"):
            self.assertEqual(r[key], base[key], key)
        return r

    def test_fallback_exhausted(self):
        self.exhausted(openai={"since": PAST, "until": FUTURE, "evidence": "x", "source": "manual"})
        self.fallback("exhausted:openai", model="gpt-6.1-terra")
        self.fallback("exhausted:openai", vendor="openai")

    def test_fallback_plan_none(self):
        self.local({"plans": {"google": "none"}})
        self.fallback("plan_none:google", vendor="google")
        self.fallback("plan_none:google", model="gemini-4-carbon")

    def test_fallback_model_not_available_or_disabled(self):
        self.local({"available": {"openai": {"ids": ["gpt-6.2-sol"]}}})
        self.fallback("unavailable:gpt-6.1-terra", model="gpt-6.1-terra")
        self.local({"models": {"gpt-6.1-terra": {"enabled": False}}})
        self.fallback("unavailable:gpt-6.1-terra", model="gpt-6.1-terra")

    def test_fallback_vendor_without_a_usable_base_grade_model(self):
        self.local({"models": {m: {"enabled": False} for m in ("gemini-4-neon", "gemini-4-carbon", "gemini-helium")}})
        self.fallback("unavailable:google", vendor="google")

    def test_fallback_cli_missing(self):
        env = {"TAGTEAM_CLI_CLAUDE": "[]", "TAGTEAM_CLI_GOOGLE": "[]"}
        self.tasks(t={"model": "gpt-6.1-terra"})
        base = self.route("implement", env=env)[1]
        code, r = self.task("t", env=env)
        self.assertFalse(r["task_applied"])
        self.assertIn("task_fallback:cli_missing:openai", r["reason"])
        self.assertEqual(r["model"], base["model"])
        self.tasks(t={"vendor": "openai"})
        self.assertIn("task_fallback:cli_missing:openai", self.task("t", env=env)[1]["reason"])
        # on a Codex host the same vendor needs no CLI (a subagent)
        r = self.task("t", env=env, host="codex")[1]
        self.assertTrue(r["task_applied"])

    def test_fallback_review_author_vendor(self):
        self.tasks(r={"base": "review", "vendor": "claude"})
        code, r = self.task("r", "--author-vendor", "claude", "--grade", "A")
        self.assertEqual(code, 0)
        self.assertFalse(r["task_applied"])
        self.assertIn("task_fallback:author_vendor", r["reason"])
        self.assertEqual(r["vendor"], "openai")
        code, r = self.task("r", "--author-vendor", "openai", "--grade", "A")
        self.assertEqual((r["vendor"], r["task_applied"]), ("claude", True))
        self.tasks(r={"base": "review", "model": "claude-sonnet-5-6"})
        r = self.task("r", "--author-vendor", "claude", "--grade", "A")[1]
        self.assertIn("task_fallback:author_vendor", r["reason"])

    def test_review_task_still_needs_the_author_grade(self):
        self.tasks(r={"base": "review", "vendor": "openai"})
        self.assertEqual(self.task("r", "--author-vendor", "claude")[0], 2)

    def test_a_task_grade_is_the_base_and_only_a_requested_raise_asks(self):
        self.tasks(d={"base": "design", "grade": "S"})  # the user's own configuration: not a raise
        r = self.task("d", "--orchestrator-model", "claude-sonnet-5-6", "--orchestrator-effort", "high")[1]
        self.assertEqual((r["model"], r["grade"], r["ask_user"]), ("claude-opus-5-6", "S", False))
        self.tasks(i={})
        r = self.task("i", "--grade", "S")[1]
        self.assertEqual((r["grade"], r["ask_user"]), ("S", True))
        self.assertIn("raised:grade:B->S", r["reason"])

    def test_usage_errors(self):
        self.tasks(a={}, b={"base": "design"})
        code, _ = self.task("nope")
        self.assertEqual(code, 2)
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"TAGTEAM_CONFIG_DIR": self.cfg, "TAGTEAM_STATE_DIR": self.state}), \
                contextlib.redirect_stderr(err):
            route.main(["--task", "nope"])
        self.assertIn("a, b", err.getvalue())
        self.assertEqual(self.go("--task", "a", "--role", "design", "--json")[0], 2)  # base is implement
        self.assertEqual(self.go("--task", "a", "--role", "implement", "--json")[0], 0)
        os.remove(os.path.join(self.cfg, "models.local.json"))
        self.assertEqual(self.task("a")[0], 2)  # no tasks at all
        bad = [{"about": "", "base": "implement"}, {"about": "x"}, {"about": "x", "base": "bogus"},
               {"about": "x", "base": "implement", "model": "nope"}, {"about": "x", "base": "implement", "vendor": "nope"},
               {"about": "x", "base": "implement", "model": "gpt-6.2-sol", "vendor": "claude"},
               {"about": "x", "base": "implement", "effort": "ultra"}, {"about": "x", "base": "implement", "grade": "Z"}, 5]
        for entry in bad:
            with self.subTest(entry):
                self.local({"tasks": {"bad": entry}})
                self.assertEqual(self.task("bad")[0], 2)
        self.local({"tasks": {"ok": {"about": "x", "base": "implement", "model": "gpt-6.2-sol", "vendor": "openai"}}})
        self.assertEqual(self.task("ok")[0], 0)

    def test_without_task_nothing_changes(self):
        self.tasks(html={"vendor": "google"})
        r = self.route("implement")[1]
        self.assertNotIn("task", r)
        self.assertNotIn("task_applied", r)
        self.assertEqual(r["model"], "claude-sonnet-5-6")


if __name__ == "__main__":
    unittest.main()
