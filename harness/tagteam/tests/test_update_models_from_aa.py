"""Manual AA refresh and project override lifecycle."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import grading
import route
import update_models_from_aa as aa


def row(name="GPT 6.2 Sol", slug="gpt-6-2-sol", creator="OpenAI", effort="High", index=56):
    return {
        "name": "%s (%s)" % (name, effort),
        "slug": "%s-%s" % (slug, effort.lower()),
        "model_creator": {"name": creator},
        "evaluations": {"artificial_analysis_intelligence_index": index},
        "artificial_analysis_intelligence_index_cost": {"cost_per_task": {"total_cost": 0.13}},
    }


def page(rows, version=5.1, number=1, total=1, more=False):
    return ({"data": rows, "intelligence_index_version": version,
             "pagination": {"page": number, "page_size": 100, "total_pages": total, "has_more": more}}, {})


class ManualUpdateTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name).resolve()
        self.cdir = self.project / ".claude" / "tagteam"
        self.cdir.mkdir(parents=True)
        self.script = self.cdir / "update_models_from_aa.py"
        self.path = self.cdir / grading.OVERRIDE_FILE
        self.base = self.cdir / "models.json"
        self.base.write_bytes((HERE.parent / "models.json").read_bytes())
        self.models = json.loads(self.base.read_bytes())
        self.home = self.project / "machine"

    def command(self, payload=None, handler=None, cwd=None):
        original = Path.cwd()
        with patch.object(aa, "__file__", str(self.script)), \
                patch.dict(os.environ, {"TAGTEAM_HOME": str(self.home), "TAGTEAM_ROOT": "",
                                       "TAGTEAM_CONFIG_DIR": "", aa.KEY_VAR: "sample-secret"}), \
                patch.object(aa.models_collect, "aa_fetch_page", side_effect=handler,
                             return_value=payload or page([row()])) as fetch, \
                redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            try:
                os.chdir(cwd or self.project)
                code = aa.main([])
            finally:
                os.chdir(original)
        return code, stdout.getvalue(), stderr.getvalue(), fetch.call_count

    def test_only_derived_results_and_idempotent_write(self):
        code, out, err, count = self.command(page([row(index=35)]))  # Sol high below the B floor: only C remains
        self.assertEqual((code, err, count), (0, "", 1))
        self.assertIn("1 scored cells applied", out)
        first = self.path.read_bytes()
        stamp = self.path.stat().st_mtime_ns
        override = json.loads(first)
        self.assertEqual(override["grades"], {"gpt-6.2-sol": {"high": "C"}})
        self.assertEqual(set(override["defaults"]), {"openai"})
        self.assertEqual(override["defaults"]["openai"]["C"][0], "gpt-6.2-sol:high")  # the cheaper C cell comes first
        self.assertNotIn("gpt-6.2-sol:high", override["defaults"]["openai"]["B"])
        for forbidden in ("sample-secret", "0.13", '"index"', '"cost"'):
            self.assertNotIn(forbidden, out + first.decode())
        self.assertFalse((self.home / "cache" / "aa.json").exists())
        self.assertFalse((self.cdir / "bench.local.json").exists())
        code, out, err, count = self.command(page([row(index=35)]))
        self.assertEqual((code, err, count), (0, "", 1))
        self.assertIn("No file written", out)
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), (first, stamp))

    def test_stale_override_is_ignored_and_explicit_update_can_replace_it(self):
        self.path.write_text(json.dumps({"schema": 1, "base_fingerprint": "0" * 64,
                                         "grades": {"retired-model": {"low": "S"}}}))
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertIs(route.read_model_override(self.cdir, self.models), self.models)
        self.assertIn("base_fingerprint does not match", stderr.getvalue())
        initial = self.path.read_bytes()
        haiku = row("Claude Haiku 5.5", "claude-haiku-5-5", "Anthropic", "Medium", 24)
        code, out, err, count = self.command(page([haiku]))
        self.assertEqual((code, err, count), (0, "", 1))
        self.assertIn("Refreshed the base fingerprint", out)
        refreshed = self.path.read_bytes()
        self.assertNotEqual(refreshed, initial)
        self.assertEqual(json.loads(refreshed), {"schema": 1, "base_fingerprint": grading.base_fingerprint(self.models)})
        self.assertIn("No file written", self.command(page([haiku]))[1])
        self.assertEqual(self.command()[0], 0)
        self.assertEqual(json.loads(self.path.read_bytes())["base_fingerprint"], grading.base_fingerprint(self.models))

    def test_failures_preserve_previous_settings(self):
        prior = b'{"schema":1,"base_fingerprint":"' + grading.base_fingerprint(self.models).encode() + b'"}'
        self.path.write_bytes(prior)
        for payload, handler, detail in (
                (page([row()], version=6), None, "Index v5.1"),
                (page([row()], version=5), None, "Index v5.1"),
                (page([row()], version="5.1"), None, "Index version"),
                (page([row()], version=True), None, "Index version"),
                (page([row()], version=None), None, "Index version"),
                (page([row(creator="Other")]), None, "no scored cells"),
                (None, OSError("sample-secret network failure"), "network failure"),
                (None, [page([row()], number=1, total=2, more=True), ValueError("missing second page")],
                 "missing second page")):
            with self.subTest(detail=detail):
                code, _, err, _ = self.command(payload, handler=handler)
                self.assertEqual(code, 1)
                self.assertIn(detail, err)
                self.assertNotIn("sample-secret", err)
                self.assertEqual(self.path.read_bytes(), prior)

    def test_update_rejects_concurrent_changes(self):
        changed = b'{"schema":1,"base_fingerprint":"' + grading.base_fingerprint(self.models).encode() + b'"}'

        def concurrent_edit(*args):
            self.path.write_bytes(changed)
            return page([row()])

        code, _, err, fetched = self.command(handler=concurrent_edit)
        self.assertEqual((code, fetched), (1, 1))
        self.assertIn("changed during lookup", err)
        self.assertEqual(self.path.read_bytes(), changed)

    def test_wrong_checkout_and_malformed_prior_stop_before_network(self):
        self.home.mkdir()
        code, _, err, count = self.command(cwd=self.home)
        self.assertEqual((code, count), (1, 0))
        self.assertIn("its own project root", err)
        malformed = b'{"schema":1,"base_fingerprint":"invalid"}'
        self.path.write_bytes(malformed)
        code, _, err, count = self.command()
        self.assertEqual((code, count), (1, 0))
        self.assertIn("base_fingerprint must be", err)
        self.assertIn(str(self.path), err)
        self.assertIn("Fix the file or revert its changes", err)
        self.assertEqual(self.path.read_bytes(), malformed)

    def test_base_fingerprint_and_override_field_path(self):
        pretty = json.loads(json.dumps(self.models, indent=4))
        self.assertEqual(grading.base_fingerprint(pretty), grading.base_fingerprint(self.models))
        pretty["models"] = dict(reversed(list(pretty["models"].items())))
        self.assertNotEqual(grading.base_fingerprint(pretty), grading.base_fingerprint(self.models))
        bad = {"schema": 1, "base_fingerprint": grading.base_fingerprint(self.models),
               "grades": {"gpt-6.2-sol": {"unexpected": "C"}}}
        self.path.write_text(json.dumps(bad))
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertIs(route.read_model_override(self.cdir, self.models), self.models)
        self.assertIn("grades.gpt-6.2-sol.unexpected", stderr.getvalue())

    def test_plan_inference_uses_installed_grades(self):
        # every registered Google model reaches B somewhere, so the test registers its own model below B
        installed = deepcopy(self.models)
        installed["models"]["gemini-sample-flash"] = {"vendor": "google", "grades": {"low": None, "medium": None}}
        effective = deepcopy(installed)
        effective["models"]["gemini-sample-flash"]["grades"]["low"] = "B"
        router = route.Router(effective, {"available": {"google": {
            "ids": ["gemini-sample-flash-low"], "checked": route.now().date().isoformat()}}}, {},
            installed=installed)
        self.assertEqual(router.plan("google"), "free")
        self.assertEqual(router.cell_grade("gemini-sample-flash", "low"), "B")


if __name__ == "__main__":
    unittest.main()
