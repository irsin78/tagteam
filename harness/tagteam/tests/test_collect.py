import contextlib
import copy
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
TAGTEAM = os.path.dirname(HERE)
FIX = os.path.join(HERE, "fixtures")
sys.path.insert(0, TAGTEAM)
import models_collect as mc  # noqa: E402

STUB = """import sys, time
fixture, code, delay, err = sys.argv[1], int(sys.argv[2]), float(sys.argv[3]), sys.argv[4]
if delay:
    time.sleep(delay)
if err:
    sys.stderr.write(err + "\\n")
if fixture != "-":
    sys.stdout.write(open(fixture, encoding="utf-8").read())
sys.exit(code)
"""


def digest_of(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg, self.state = os.path.join(self.tmp, "cfg"), os.path.join(self.tmp, "state")
        self.home = os.path.join(self.tmp, "home")  # the machine folder; never the real ~/.tagteam
        home = mock.patch.dict(os.environ, {"TAGTEAM_HOME": self.home})
        home.start()
        self.addCleanup(home.stop)
        os.makedirs(self.cfg)
        os.makedirs(self.state)
        shutil.copy(os.path.join(TAGTEAM, "models.json"), self.cfg)
        self.stub = os.path.join(self.tmp, "stub.py")
        with open(self.stub, "w", encoding="utf-8") as f:
            f.write(STUB)
        self.models = json.loads(read(os.path.join(self.cfg, "models.json")))
        self.proposal = os.path.join(self.state, "model-update.json")

    def cli(self, fixture="-", code=0, delay=0, err=""):
        return json.dumps([sys.executable, self.stub, fixture, str(code), str(delay), err])

    def local(self, data):
        with open(os.path.join(self.cfg, "models.local.json"), "w", encoding="utf-8") as f:
            json.dump(data, f)

    def fresh_cache(self):
        """Each run below asks the fake CLIs and AA itself; the cache is tested in test_models_collect_cache.py."""
        shutil.rmtree(os.path.join(self.home, "cache"), True)

    def collect(self, openai=None, google=None, extra=(), key="", fetch=None, claude=None):
        self.fresh_cache()
        env = {"TAGTEAM_CONFIG_DIR": self.cfg, "TAGTEAM_STATE_DIR": self.state, "TAGTEAM_AA_API_KEY": key,
               "TAGTEAM_CLI_CLAUDE": claude or self.cli(os.path.join(FIX, "claude_model.json")),
               "TAGTEAM_CLI_OPENAI": openai or self.cli(os.path.join(FIX, "codex_models.json")),
               "TAGTEAM_CLI_GOOGLE": google or self.cli(os.path.join(FIX, "agy_models.txt"))}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(mc, "aa_fetch_page", fetch or self.no_fetch), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mc.main(["--project", self.tmp, *extra])
        self.printed = out.getvalue() + err.getvalue()
        return code, (json.loads(read(self.proposal)) if os.path.exists(self.proposal) else None)

    def no_fetch(self, page, key, timeout):
        raise AssertionError("AA must not be requested here")

    def kinds(self, prop):
        return sorted({c["kind"] for c in prop["changes"]})

    def test_parsers(self):
        ids, info = mc.parse_codex(read(os.path.join(FIX, "codex_models.json")))
        self.assertNotIn("gpt-reserve", ids)
        self.assertNotIn("codex-auto-review", ids)
        self.assertIn("gpt-6.1-sol", ids)
        self.assertTrue(all("ultra" not in i["efforts"] for i in info.values()))
        self.assertIn("max", info["gpt-6.1-sol"]["efforts"])
        ids, info = mc.parse_agy(read(os.path.join(FIX, "agy_models.txt")))
        self.assertEqual(len(ids), 7)  # banner line ignored
        self.assertEqual(sorted(info["gemini-helium"]["efforts"]), ["high", "low", "medium", "xhigh"])
        self.assertEqual(info["gemini-helium"]["label"], "Gemini Helium")
        self.assertEqual(info["gpt-oss-120b"]["efforts"], ["medium"])
        self.assertEqual(info["claude-sonnet-4-6"]["efforts"], [])

    def test_real_registry_against_real_lists(self):
        code, prop = self.collect()
        self.assertEqual(code, 0)
        self.assertEqual(self.kinds(prop), [])  # every listed model is registered; availability is never proposed
        self.assertEqual(sorted(prop["available"]), ["claude", "google", "openai"])

    def test_each_change_kind(self):
        models = copy.deepcopy(self.models)
        ids, info = mc.parse_codex(read(os.path.join(FIX, "codex_models.json")))
        listing = {"ids": ids, "models": info}
        del models["models"]["gpt-6.1-terra"]
        models["models"]["gpt-9-gone"] = {"vendor": "openai", "grades": {"low": "B"}}
        models["models"]["gpt-9-cand"] = {"vendor": "openai", "grades": {"low": "B"}, "candidate": True}
        models["models"]["gpt-9-off"] = {"vendor": "openai", "grades": {"low": "B"}}
        models["models"]["gpt-6-luna"]["grades"] = {"low": "C", "ultra": "C"}
        local = {"models": {"gpt-9-off": {"enabled": False}},
                 "available": {"openai": {"ids": ["gpt-6.1-sol", "gpt-9-gone"]}}}
        by = {(c["kind"], c.get("model") or c.get("id")): c for c in mc.compare("openai", listing, models, local)}
        self.assertIn(("new_model", "gpt-6.1-terra"), by)
        self.assertEqual(by[("new_model", "gpt-6.1-terra")]["efforts"], ["low", "medium", "high", "xhigh", "max"])
        self.assertNotIn(("new_model", "gpt-6-sol"), by)  # unregistered on purpose
        self.assertIn(("now_available", "gpt-6-luna"), by)
        self.assertNotIn(("now_available", "gpt-6.1-sol"), by)
        self.assertIn(("no_longer_available", "gpt-9-gone"), by)
        self.assertEqual(by[("efforts_dropped", "gpt-6-luna")]["efforts"], ["ultra"])
        self.assertIn(("missing_registered", "gpt-9-gone"), by)
        self.assertNotIn(("missing_registered", "gpt-9-cand"), by)
        self.assertNotIn(("missing_registered", "gpt-9-off"), by)
        gids, ginfo = mc.parse_agy(read(os.path.join(FIX, "agy_models.txt")))
        gby = {(c["kind"], c.get("model") or c.get("id")) for c in mc.compare(
            "google", {"ids": gids, "models": ginfo}, self.models,
            {"available": {"google": {"ids": ["gemini-4-carbon-high"]}}})}
        self.assertIn(("no_longer_available", "gemini-4-carbon"), gby)
        self.assertNotIn(("missing_registered", "gemini-4-carbon"), gby)  # free-tier lists omit it

    ORCH = "gemini-pro-orchestrator"

    def agy_listing(self, *extra_lines):
        lines = read(os.path.join(FIX, "agy_models.txt")).rstrip("\n").split("\n") + list(extra_lines)
        return mc.parse_agy("\n".join(lines))

    def test_an_orchestrator_id_is_never_a_new_model(self):
        ids, info = self.agy_listing(self.ORCH + "\tOrchestrator (Carbon)")
        self.assertIn(self.ORCH, ids)
        listing = {"ids": ids, "models": info}
        kinds = [(c["kind"], c.get("id") or c.get("model")) for c in mc.compare("google", listing, self.models, {})]
        self.assertNotIn(("new_model", self.ORCH), kinds)
        del self.models["orchestrators"]  # control: without the block the same id is reported
        kinds = [(c["kind"], c.get("id") or c.get("model")) for c in mc.compare("google", listing, self.models, {})]
        self.assertIn(("new_model", self.ORCH), kinds)

    PARTNER = {"vendor": "google", "maker": "claude", "pool": "google-partner", "cli_id": "claude-opus-5-5",
               "aa_slug": "claude-opus-5-5", "fallback_only": True, "label": "Claude Opus 5.5 (agy)",
               "grades": {"low": "B", "medium": "A", "high": "A"}}

    def with_partner(self):
        self.models["models"]["claude-opus-5-5@agy"] = dict(self.PARTNER)
        for name in ("claude-opus-5-5", "claude-sonnet-5-5"):
            (self.models.get("unregistered") or {}).get("google", {}).pop(name, None)

    def google_changes(self, lines, had=()):
        ids, info = self.agy_listing(*lines)
        local = {"available": {"google": {"ids": list(had)}}}
        return [(c["kind"], c.get("id") or c.get("model")) for c in
                mc.compare("google", {"ids": ids, "models": info}, self.models, local)]

    def test_agy_partner_listing_ids_match_the_registered_model(self):
        self.with_partner()
        lines = ["claude-opus-5-5-%s\tClaude Opus 5.5 (%s)" % (e, e.title()) for e in ("low", "medium", "high")]
        had = ["claude-opus-5-5-low", "claude-opus-5-5-medium", "claude-opus-5-5-high"]
        kinds = self.google_changes(lines, had)
        self.assertNotIn(("new_model", "claude-opus-5-5"), kinds)
        self.assertEqual([k for k in kinds if "opus-5-5" in k[1]], [])  # all efforts offered, nothing new
        # first sight of the efforts: reported under the registered id, with the ids agy lists
        ids, info = self.agy_listing(*lines)
        got = [c for c in mc.compare("google", {"ids": ids, "models": info}, self.models, {}) if "opus-5-5" in str(c)]
        self.assertEqual([(c["kind"], c["model"], c["cli_ids"]) for c in got],
                         [("now_available", "claude-opus-5-5@agy", sorted(had))])
        # an effort the registration lists but agy does not offer
        kinds = self.google_changes(lines[1:], had)
        self.assertIn(("efforts_dropped", "claude-opus-5-5@agy"), kinds)
        self.assertIn(("no_longer_available", "claude-opus-5-5@agy"), kinds)

    def test_agy_partner_listing_without_registration_is_a_new_model(self):
        lines = ["claude-opus-5-5-high\tClaude Opus 5.5 (High)"]
        self.models["models"].pop("claude-opus-5-5@agy", None)
        self.models.get("unregistered", {}).get("google", {}).pop("claude-opus-5-5", None)
        self.assertIn(("new_model", "claude-opus-5-5"), self.google_changes(lines))

    def test_a_full_run_lists_the_orchestrator_as_available_but_proposes_nothing_for_it(self):
        path = os.path.join(self.tmp, "agy_orch.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(read(os.path.join(FIX, "agy_models.txt")).rstrip("\n") + "\n" + self.ORCH + "\tOrchestrator (Carbon)\n")
        code, prop = self.collect(google=self.cli(path))
        self.assertEqual(code, 0)
        self.assertIn(self.ORCH, prop["available"]["google"]["ids"])
        self.assertFalse([c for c in prop["changes"] if self.ORCH in (c.get("id"), c.get("model"))])

    def test_orchestrators_block_is_checked_for_shape_only(self):
        bad = {"not an object": [1], "entry not an object": {"o": 5}, "unknown vendor": {"o": {"vendor": "nope", "compare_as": "a:high"}},
               "no compare_as": {"o": {"vendor": "google"}}, "compare_as not a string": {"o": {"vendor": "google", "compare_as": 5}}}
        for name, block in bad.items():
            with self.subTest(name):
                self.models["orchestrators"] = block
                with open(os.path.join(self.cfg, "models.json"), "w", encoding="utf-8") as f:
                    json.dump(self.models, f)
                self.assertEqual(self.collect()[0], 2)
        # the reference itself is route.py's to check: an unknown compare_as target still loads here
        self.models["orchestrators"] = {"o": {"vendor": "google", "compare_as": "nothing:high"}}
        with open(os.path.join(self.cfg, "models.json"), "w", encoding="utf-8") as f:
            json.dump(self.models, f)
        self.assertEqual(self.collect()[0], 0)
        del self.models["orchestrators"]  # the block is optional
        with open(os.path.join(self.cfg, "models.json"), "w", encoding="utf-8") as f:
            json.dump(self.models, f)
        self.assertEqual(self.collect()[0], 0)

    def test_same_proposal_same_digest_and_applied_marker(self):
        _, first = self.collect()
        time.sleep(1.1)
        code, second = self.collect()
        self.assertEqual(first["digest"], second["digest"])
        self.assertNotEqual(first["created"], second["created"])
        self.assertEqual(self.collect(extra=["--mark-applied"])[0], 0)
        applied = json.loads(read(os.path.join(self.state, "model-update.applied")))
        self.assertEqual(applied["digest"], second["digest"])
        self.assertIn("applied_at", applied)
        self.assertEqual(self.collect()[1]["digest"], applied["digest"])

    def test_missing_error_skipped_and_all_failed(self):
        self.local({"available": {"openai": {"ids": ["gpt-6.1-sol"]}}})
        code, prop = self.collect(openai="[]")
        self.assertEqual((code, prop["cli"]["openai"]["status"], prop["cli"]["google"]["status"]), (1, "missing", "ok"))
        err = self.cli(os.path.join(FIX, "agy_error.txt"), code=1, err="not logged in")
        code, prop = self.collect(openai=self.cli(code=2, err="boom\nsecond line"))
        self.assertEqual((code, prop["cli"]["openai"]["status"], prop["cli"]["openai"]["detail"]), (1, "error", "boom"))
        self.assertNotIn("openai", prop["available"])
        self.assertFalse([c for c in prop["changes"] if c["vendor"] == "openai"])
        code, prop = self.collect(openai=self.cli(code=2, err="x"), google=err, claude=self.cli(code=1, err="y"))
        self.assertEqual(code, 3)
        self.assertEqual(prop["cli"]["claude"]["status"], "error")
        self.assertEqual(prop["available"], {})
        self.local({"plans": {"openai": "none"}})
        code, prop = self.collect(openai=self.cli(code=2, err="would fail if run"))
        self.assertEqual((code, prop["cli"]["openai"]["status"]), (0, "skipped"))

    def test_claude_model_families(self):
        code, prop = self.collect()
        self.assertEqual((code, prop["cli"]["claude"]["status"]), (0, "ok"))
        self.assertEqual(sorted(prop["available"]["claude"]["ids"]),
                         sorted(m for m, v in self.models["models"].items() if v["vendor"] == "claude"))
        self.assertFalse([c for c in prop["changes"] if c["vendor"] == "claude" and c["kind"] == "new_model"])
        # a plan without fable: fable models are not offered
        text = read(os.path.join(FIX, "claude_model.json")).replace(" fable,", "").replace(" fable[1m],", "")
        path = os.path.join(self.tmp, "claude_nofable.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        self.local({"available": {"claude": {"ids": ["claude-fable-5-2"]}}})
        _, prop = self.collect(claude=self.cli(path))
        self.assertNotIn("claude-fable-5-2", prop["available"]["claude"]["ids"])
        self.assertIn("claude-opus-5-5", prop["available"]["claude"]["ids"])
        self.assertFalse([c for c in prop["changes"] if c["kind"] in mc.AVAILABILITY_KINDS])  # written, not proposed

    def test_write_available_updates_local_only(self):
        self.local({"plans": {"claude": "max"}, "available": {"google": {"ids": ["old"]}}})
        before = os.listdir(self.state)
        self.collect(google=self.cli(code=1, err="down"), extra=["--write-available"])
        local = json.loads(read(os.path.join(self.cfg, "models.local.json")))
        self.assertEqual(local["plans"], {"claude": "max"})
        self.assertEqual(local["available"]["google"], {"ids": ["old"]})  # failed vendor keeps its old list
        self.assertIn("claude-opus-5-5", local["available"]["claude"]["ids"])
        self.assertIn("gpt-6.1-sol", local["available"]["openai"]["ids"])
        self.assertEqual(os.listdir(self.state), before)  # no proposal written

    def test_claude_aliases_case_and_variants(self):
        models = {"models": {"claude-opus-5-5": {"vendor": "claude"}, "claude-fable-5-2": {"vendor": "claude"},
                             "claude-x-1": {"vendor": "claude", "family": "fable"}}}
        ids, _ = mc.parse_claude(json.dumps({"result": "Available: Opus, fable[1m], default."}), models)
        self.assertEqual(sorted(ids), ["claude-fable-5-2", "claude-opus-5-5", "claude-x-1"])

    def test_claude_lister_runs_outside_the_project(self):
        calls = []

        def fake(cmd, timeout, cwd=None, env=None):
            calls.append({"cmd": cmd, "cwd": cwd, "env": env})
            return 0, read(os.path.join(FIX, "claude_model.json")), ""
        with mock.patch.object(mc, "run_cli", side_effect=fake),                 mock.patch.object(mc, "resolve_cli", return_value=["claude"]):
            with mock.patch.dict(os.environ, {"TAGTEAM_AA_API_KEY": "secret-key-123"}):
                status, entry = mc.fetch_vendor("claude", 5, self.home)
        self.assertEqual(status["status"], "ok")
        self.assertEqual(entry["listing"]["families"], ["fable", "haiku", "opus", "sonnet"])
        listing_call = calls[0]
        self.assertIn("/model", listing_call["cmd"])
        self.assertEqual(listing_call["cwd"], self.home)  # the machine folder, not the project
        self.assertEqual(listing_call["env"]["HARNESS_DELEGATE_RUN"], "1")
        for call in calls:  # the listing and the --version call alike
            self.assertNotIn("TAGTEAM_AA_API_KEY", call["env"])
            self.assertEqual(call["cwd"], self.home)

    def test_claude_model_unexpected_output_is_error(self):
        path = os.path.join(self.tmp, "claude_odd.json")
        for text in ('{"result": "no list here"}', "not json", '{"result": "Available: best, default"}',
                     '{"result": {"message": "unavailable"}}', '[1, 2]'):
            with self.subTest(text):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                code, prop = self.collect(claude=self.cli(path))
                self.assertEqual((code, prop["cli"]["claude"]["status"]), (1, "error"))
                self.assertNotIn("claude", prop["available"])

    def test_empty_output_is_error(self):
        code, prop = self.collect(google=self.cli("-"))
        self.assertEqual((code, prop["cli"]["google"]["status"]), (1, "error"))

    def test_timeout_is_error(self):
        started = time.time()
        code, prop = self.collect(openai=self.cli(delay=30), extra=["--timeout", "1"])
        self.assertLess(time.time() - started, 20)
        self.assertEqual((code, prop["cli"]["openai"]["status"]), (1, "error"))
        self.assertIn("timeout", prop["cli"]["openai"]["detail"])

    def test_schema_and_config_files_untouched(self):
        self.local({"plans": {"google": "free"}})
        before = {n: digest_of(os.path.join(self.cfg, n))
                  for n in ("models.json", "models.local.json")}
        _, prop = self.collect()
        for key in ("schema", "created", "project", "cli", "available", "changes", "digest"):
            self.assertIn(key, prop)
        self.assertRegex(prop["created"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(sorted(prop["available"]), ["claude", "google", "openai"])
        self.assertEqual(prop["available"]["google"]["checked"], prop["created"][:10])
        self.assertEqual(len(prop["digest"]), 16)
        after = {n: digest_of(os.path.join(self.cfg, n)) for n in before}
        self.assertEqual(before, after)
        self.assertIn("exit=0", read(os.path.join(self.state, "collect.log")))

    def test_unwritable_state_folder_is_a_usage_error_with_the_fix(self):
        blocker = os.path.join(self.tmp, "blocker")
        with open(blocker, "w", encoding="utf-8") as f:
            f.write("x")
        target = os.path.join(blocker, "state")
        env = {"TAGTEAM_CONFIG_DIR": self.cfg, "TAGTEAM_STATE_DIR": target}
        for extra in ([], ["--mark-applied"]):
            err = io.StringIO()
            with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
                code = mc.main(["--project", self.tmp, *extra])
            self.assertEqual(code, 2)
            self.assertIn(target, err.getvalue())
            self.assertIn("escalated permissions", err.getvalue())

    def test_state_folder_comes_from_the_project_work_tree(self):
        repo = os.path.join(self.tmp, "proj")
        os.makedirs(repo)
        subprocess.run(["git", "-C", repo, "init", "-q"], check=True, capture_output=True)
        err = io.StringIO()
        mc.statelib._cache.clear()
        with mock.patch.dict(os.environ, {"TAGTEAM_CONFIG_DIR": self.cfg, "TAGTEAM_STATE_DIR": ""}),                 contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = mc.main(["--project", repo, "--mark-applied"])  # no proposal: exit 2, but the folder is made
        mc.statelib._cache.clear()
        self.assertEqual(code, 2)
        self.assertTrue(os.path.isdir(os.path.join(repo, ".tagteam")))
        self.assertFalse(os.path.exists(os.path.join(repo, ".git", "tagteam")))

    def test_mark_applied_needs_proposal(self):
        self.assertEqual(self.collect(extra=["--mark-applied"])[0], 2)
        self.assertFalse(os.path.exists(os.path.join(self.state, "model-update.applied")))

    def test_malformed_codex_payload_is_error_and_others_continue(self):
        for body in ("[]", '{"models": 3}', '{"models": [1]}'):
            with self.subTest(body):
                path = os.path.join(self.tmp, "bad.json")
                with open(path, "w") as f:
                    f.write(body)
                code, prop = self.collect(openai=self.cli(path))
                self.assertEqual((code, prop["cli"]["openai"]["status"], prop["cli"]["google"]["status"]),
                                 (1, "error", "ok"))
                self.assertIn("codex payload", prop["cli"]["openai"]["detail"])

    def test_config_missing_required_keys_is_exit_2(self):
        for body in ("{}", '{"vendors": {}, "models": []}',
                     '{"vendors": {"openai": {"model_arg": "{model}"}}, "models": {"m": {"vendor": "x", "grades": {}}}}', '{"vendors": {"openai": {"model_arg": "{model}"}}, "models": {"m": {"vendor": "openai", "efforts": ["low"]}}}'):
            with self.subTest(body):
                with open(os.path.join(self.cfg, "models.json"), "w") as f:
                    f.write(body)
                self.assertEqual(self.collect()[0], 2)

    def test_broken_config_is_exit_2(self):
        with open(os.path.join(self.cfg, "models.json"), "w") as f:
            f.write("{nope")
        self.assertEqual(self.collect()[0], 2)


AA_KEY = "secret-key-123"


def aa_fixture(n):
    with open(os.path.join(FIX, "aa_page%d.json" % n), encoding="utf-8") as f:
        return json.load(f)


class FakeAA:
    """Stands in for mc.aa_fetch_page: serves pages, records calls."""
    def __init__(self, pages=None, headers=None, fail=None):
        self.pages = pages or [aa_fixture(1), aa_fixture(2)]
        self.headers = headers or {"x-ratelimit-remaining": "96"}
        self.fail, self.calls = fail, []

    def __call__(self, page, key, timeout):
        self.calls.append((page, key, timeout))
        if self.fail:
            raise self.fail
        return copy.deepcopy(self.pages[page - 1]), dict(self.headers)


class AAParserTest(unittest.TestCase):
    def test_explicit_fetch_follows_pages(self):
        fake = FakeAA()
        with mock.patch.object(mc, "aa_fetch_page", fake):
            status, body = mc.fetch_aa(AA_KEY, 5)
        self.assertEqual([page for page, _, _ in fake.calls], [1, 2])
        self.assertEqual(status["status"], "ok")
        self.assertEqual(body["index_version"], 5.1)
        self.assertTrue(mc.aa_entries(body["rows"]))

    def test_index_version_must_be_a_number(self):
        for incorrect in (None, "5.1", True, float("nan"), [5.1]):
            with self.subTest(version=incorrect):
                first, second = aa_fixture(1), aa_fixture(2)
                first["intelligence_index_version"] = second["intelligence_index_version"] = incorrect
                with mock.patch.object(mc, "aa_fetch_page", FakeAA([first, second])):
                    status, body = mc.fetch_aa(AA_KEY, 5)
                self.assertIn("Index version", status["detail"])
                self.assertIsNone(body)

    def test_effort_parser_uses_the_named_effort_and_preserves_missing_metrics(self):
        rows = [{"slug": "demo-xhigh", "name": "Demo (xhigh, mode)", "evaluations": {}},
                {"slug": "demo-low", "name": "Demo (Low)",
                 "evaluations": {"artificial_analysis_intelligence_index": 30}},
                {"slug": "demo-max", "name": "Demo"}]
        self.assertEqual([(e["base"], e["effort"], e["index"], e["cost"]) for e in mc.aa_entries(rows)],
                         [("demo", "xhigh", None, None), ("demo", "low", 30, None)])

    def test_malformed_nested_rows_fail_as_one_fetch(self):
        data = {"data": [{"slug": "demo-high", "name": "Demo (high)", "evaluations": ["broken"]}],
                "intelligence_index_version": 5.1,
                "pagination": {"page": 1, "total_pages": 1, "has_more": False}}
        with mock.patch.object(mc, "aa_fetch_page", return_value=(data, {})):
            status, body = mc.fetch_aa(AA_KEY, 5)
        self.assertEqual(status["status"], "error")
        self.assertIsNone(body)

    def test_page_cap_rejects_partial_results(self):
        def page(number, *_):
            return ({"data": [{"slug": "demo"}], "intelligence_index_version": 5.1,
                     "pagination": {"page": number, "total_pages": mc.AA_MAX_PAGES + 1, "has_more": True}}, {})
        with mock.patch.object(mc, "aa_fetch_page", side_effect=page) as fetch:
            status, body = mc.fetch_aa(AA_KEY, 5)
        self.assertEqual(fetch.call_count, mc.AA_MAX_PAGES)
        self.assertEqual(status["status"], "error")
        self.assertIsNone(body)

    def test_inconsistent_page_metadata_or_version_rejects_the_whole_fetch(self):
        for block, field, incorrect in (("pagination", "page", 1), ("pagination", "total_pages", 3),
                                        ("pagination", "has_more", True), (None, "intelligence_index_version", 6)):
            with self.subTest(field=field):
                first, second = aa_fixture(1), aa_fixture(2)
                (second[block] if block else second)[field] = incorrect
                with mock.patch.object(mc, "aa_fetch_page", FakeAA([first, second])):
                    status, body = mc.fetch_aa(AA_KEY, 5)
                self.assertIn("inconsistent", status["detail"])
                self.assertIsNone(body)

    def test_fetch_errors_redact_key_and_report_rate_limit(self):
        cases = ((TimeoutError("timed out " + AA_KEY), "***"),
                 (mc.urllib.error.HTTPError("u", 429, "x", {"Retry-After": "3600"}, None), "Retry-After 3600"))
        for exc, expected in cases:
            with self.subTest(exc=exc), mock.patch.object(mc, "aa_fetch_page", side_effect=exc):
                status, body = mc.fetch_aa(AA_KEY, 5)
                self.assertIsNone(body)
                self.assertEqual(status["status"], "error")
                self.assertIn(expected, status["detail"])
                self.assertNotIn(AA_KEY, status["detail"])


class PlanRemovedTest(unittest.TestCase):
    """plans.<vendor> "none" removes a vendor from collection, read like the router does (case and spaces ignored)."""

    def test_none_ignores_case_and_spaces(self):
        for word in ("none", "None", " NONE "):
            self.assertTrue(mc.plan_removed({"plans": {"google": word}}, "google"), word)
        for local in ({}, {"plans": {}}, {"plans": {"google": "free"}}, {"plans": {"google": None}}, {"plans": {"google": 3}}):
            self.assertFalse(mc.plan_removed(local, "google"), local)

    def test_refresh_skips_a_removed_vendor(self):
        models = {"vendors": {v: {} for v in mc.LISTERS}}
        self.assertNotIn("google", mc.refresh_vendors(models, {"plans": {"google": "None"}}))
        self.assertIn("google", mc.refresh_vendors(models, {"plans": {"google": "Free"}}))


if __name__ == "__main__":
    unittest.main()
