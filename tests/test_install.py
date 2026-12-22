import contextlib
import copy
import hashlib
import io
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

INSTALL = Path(__file__).resolve().parent.parent / "install.py"
REAL_STATE = INSTALL.parent / "harness/tagteam/state.py"
REAL_GUARD = INSTALL.parent / "harness/tagteam/role_guard.py"
REAL_SESSION_ENV = INSTALL.parent / "harness/tagteam/session_env.py"
REAL_PAYLOADS = INSTALL.parent / "harness/tagteam/tests/fixtures/codex_payloads.json"
REAL_SETTINGS = INSTALL.parent / "harness/claude/settings.json"
REAL_AGY_HOOKS = INSTALL.parent / "harness/agy/hooks.json"
REAL_CODEX_HOOKS = INSTALL.parent / "harness/codex/hooks.json"
sys.path.insert(0, str(INSTALL.parent))
import install  # noqa: E402

REAL_RUN_CMD = install.run_cmd  # the tests replace it with a guard; one test needs the real one (with subprocess.run mocked)
REAL_PROBE = install.probe_cli  # the tests replace install.probe_cli with a fake; one test needs the real one
REAL_APPLY = install.apply_model_check  # the weekly-check step of install; the tests below the policy class opt in to it
_guards = []
_home_tmp = None
REAL_POPEN = subprocess.Popen


def guarded_popen(argv, *args, **kwargs):
    executable = kwargs.get("executable") or (argv[0] if isinstance(argv, (list, tuple)) else argv)
    if Path(executable).stem.lower() in ("schtasks", "launchctl", "crontab"):
        raise AssertionError("real scheduler command forbidden in tests")
    return REAL_POPEN(argv, *args, **kwargs)


# Guard inside the child too: parent mocks are not inherited by a Python subprocess.
SCRIPT_ENTRY = '''import runpy, subprocess, sys
from pathlib import Path
real_popen = subprocess.Popen
def guarded_popen(argv, *args, **kwargs):
    executable = kwargs.get("executable") or (argv[0] if isinstance(argv, (list, tuple)) else argv)
    if Path(executable).stem.lower() in ("schtasks", "launchctl", "crontab"):
        raise AssertionError("real scheduler command forbidden in tests")
    return real_popen(argv, *args, **kwargs)
subprocess.Popen = guarded_popen
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
'''


def run_script(script, *args):
    return subprocess.run([sys.executable, "-c", SCRIPT_ENTRY, str(script), *map(str, args)],
                          capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          env=dict(os.environ, **{install.SKIP_SCHEDULER_ENV: "1"}), timeout=120)


def setUpModule():
    """No test may register, query or remove a real scheduled task (this machine has real ones): main() runs no scheduler
    step unless a test restores REAL_APPLY and hands main its own runner; the default command runner refuses; and a process
    started by a test (the installer as a script) inherits TAGTEAM_SKIP_SCHEDULER."""
    global _home_tmp
    _home_tmp = tempfile.TemporaryDirectory()  # the machine folder of every test that does not make its own: never the real ~/.tagteam
    for guard in (mock.patch.object(install, "apply_model_check", lambda *a, **k: None),
                  mock.patch.object(install, "run_cmd", side_effect=AssertionError("real command runner forbidden in tests")),
                  mock.patch.object(subprocess, "Popen", guarded_popen),
                  mock.patch.dict(os.environ, {install.SKIP_SCHEDULER_ENV: "1",  # inherited by every subprocess a test starts
                                               "TAGTEAM_HOME": str(Path(_home_tmp.name) / "tagteam-home"),
                                               "HOME": str(Path(_home_tmp.name) / "home"),
                                               "USERPROFILE": str(Path(_home_tmp.name) / "home"),
                                               "TAGTEAM_CLI_P4": "[]"})):  # no p4: no test runs this machine's real p4
        guard.start()
        _guards.append(guard)
    os.environ.pop("TAGTEAM_STATE_DIR", None)  # (restored at the end; a real one would send every state-folder deletion of a test there)
    for name in ("P4CONFIG", "P4PORT"):  # (restored at the end) a test that wants a Perforce workspace sets up a fake one
        os.environ.pop(name, None)


def tearDownModule():
    while _guards:
        _guards.pop().stop()
    _home_tmp.cleanup()



STUB = '''import json, os, sys
event = sys.argv[1]
d = json.load(sys.stdin)
state = os.path.join(os.environ["TAGTEAM_STATE_DIR"], d["session_id"] + ".json")
if event in ("SessionStart", "UserPromptSubmit"):  # --check wants the session env file trimmed
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import session_env
    session_env.trim_session(d["session_id"])
if event == "SessionStart":
    print("TAGTEAM: stub")
    sys.exit(0)
if event == "UserPromptSubmit":
    if not os.path.exists(state):
        worker = any(l.startswith("HARNESS ROLE: DELEGATE") for l in d.get("prompt", "").splitlines())
        open(state, "w").write("worker" if worker else "orchestrator")
    sys.exit(0)
if event == "PreToolUse":
    role = "worker" if os.environ.get("HARNESS_DELEGATE_RUN") else open(state).read() if os.path.exists(state) else "orchestrator"
    ti = d.get("tool_input", {})
    if d["tool_name"].endswith("start_session") and not ti.get("model") and not ti.get("effort"):
        sys.stderr.write("deny"); sys.exit(2)
    if role == "worker" and "git commit" in ti.get("command", ""):
        sys.stderr.write("deny"); sys.exit(2)
sys.exit(0)
'''
FAKE_COLLECT = '''import json, os, sys
COLLECTOR_SCHEMA = 4
cfg = os.path.dirname(os.path.abspath(__file__))
if "--write-available" in sys.argv:
    with open(os.path.join(cfg, "avail.log"), "a") as f:
        f.write(" ".join(sys.argv[1:]) + "\\n")
    path =os.path.join(cfg, "models.local.json")
    data = json.load(open(path)) if os.path.exists(path) else {}
    data["available"] = {"openai": {"ids": ["m1"]}}
    json.dump(data, open(path, "w"))
    print("wrote available for openai to models.local.json")
    sys.exit(0)
with open(os.path.join(cfg, "calls.log"), "a") as f:
    f.write(" ".join(sys.argv[1:]) + "|" + os.environ.get("TAGTEAM_AA_API_KEY", "") + "\\n")
if os.environ.get("FAKE_COLLECT_FAIL"):
    sys.stderr.write("AA error: HTTP 500\\n")
    sys.exit(1)
open(os.path.join(cfg, "bench.local.json"), "w").write("{}")
'''
ALLOW_ALL = "import sys\nsys.exit(0)\n"

TEMPLATE_AGENTS = "# Agents\n\nintro v2\n{{vcs:isolation}}\n\n## 5. Commit\n\n{{vcs:commit}}\n\n## Project policy\n\ntemplate placeholder\n"
LEGACY_AGENTS = "# Agents\n\nintro v2\n\n## Project policy\n\ntemplate placeholder\n"  # a template from before the fragments


def fragment_agents(tool):
    return f"<!-- slot: isolation -->\n   {tool} isolation\n<!-- slot: commit -->\n- {tool} commit rule\n  second line\n\n"


def fragment_skill(tool):
    return f"# Version control: {tool}\n\n- {tool} entry\n"


def hook(event, **extra):
    h = {"type": "command", "command": f"python3 .claude/tagteam/role_guard.py {event} --host codex", "timeout": 10,
         "statusMessage": "tagteam role guard", "commandWindows": f"python .claude/tagteam/role_guard.py {event} --host codex"}
    h.update(extra)
    return h


HOOKS_TEMPLATE = {"hooks": {
    "SessionStart": [{"hooks": [hook("SessionStart")]}],
    "PreToolUse": [{"matcher": ".*", "hooks": [hook("PreToolUse")]}],
}}


def build_source(root, guard=STUB):
    h = root / "harness"
    files = {
        "claude/settings.json": REAL_SETTINGS.read_text(encoding="utf-8"),  # the stub guard answers all three events
        "claude/agents/a.md": "agent",
        "skills/s1/SKILL.md": "skill",
        "tagteam/role_guard.py": guard,
        "tagteam/state.py": REAL_STATE.read_text(encoding="utf-8"),
        "tagteam/session_env.py": REAL_SESSION_ENV.read_text(encoding="utf-8"),
        "tagteam/models.json": "{}",
        "tagteam/route.py": "def read_model_override(cdir, models): return models\n",
        "tagteam/models_collect.py": FAKE_COLLECT,
        "tagteam/models.local.json.example": '{"models": {}, "roles": {}, "tasks": {}}',
        "codex/hooks.json": json.dumps(HOOKS_TEMPLATE),
        "codex/agents/b.toml": "x = 1",
        "agy/hooks.json": REAL_AGY_HOOKS.read_text(encoding="utf-8"),
        "tagteam/tests/fixtures/codex_payloads.json": REAL_PAYLOADS.read_text(encoding="utf-8"),  # read from the source by --check
    }
    for tool in ("git", "perforce", "none"):  # minimal version-control fragments, one slot each for the two placeholders
        files[f"vcs/{tool}/agents.md"] = fragment_agents(tool)
        files[f"vcs/{tool}/vcs.md"] = fragment_skill(tool)
    for rel, text in files.items():
        p = h / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    (root / "AGENTS.md.template").write_text(TEMPLATE_AGENTS, encoding="utf-8")
    (root / "CLAUDE.md.template").write_text("@AGENTS.md\n", encoding="utf-8")
    return root


class InstallTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.src = build_source(base / "src")
        self.dst = base / "proj"
        self.dst.mkdir()
        env = mock.patch.dict(os.environ)  # no real key, no network: the collector here is a fake
        env.start()
        self.addCleanup(env.stop)
        for k in ("TAGTEAM_AA_API_KEY", "TAGTEAM_CONFIG_DIR", "FAKE_COLLECT_FAIL", "TAGTEAM_STATE_DIR"):
            os.environ.pop(k, None)
        probe = mock.patch.object(install, "probe_cli", lambda argv, path: (0, ""))  # --schedule must not start a real CLI
        probe.start()
        self.addCleanup(probe.stop)
        self.calls = self.dst / ".claude/tagteam/calls.log"
        self.bench = self.dst / ".claude/tagteam/bench.local.json"

    def run_install(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = install.main([str(self.dst), "--source", str(self.src), "--yes", *extra])
        return code, out.getvalue()

    def test_fresh_install_file_set(self):
        code, out = self.run_install()
        self.assertEqual(code, 0)
        for rel in [".claude/settings.json", ".claude/agents/a.md", ".claude/skills/s1/SKILL.md",
                    ".claude/tagteam/role_guard.py", ".claude/tagteam/models.json",
                    ".codex/hooks.json", ".codex/agents/b.toml", "AGENTS.md", "CLAUDE.md",
                    ".claude/tagteam/models.local.json"]:
            self.assertTrue((self.dst / rel).is_file(), rel)
        self.assertIn("created", out)
        self.assertFalse((self.dst / ".claude/tagteam/models.local.json.example").exists())

    def test_skills_installed_to_both_locations_with_the_same_content(self):
        (self.src / "harness/skills/s1/extra.md").write_text("helper", encoding="utf-8")
        self.run_install()
        for root in (".claude/skills", ".agents/skills"):
            self.assertEqual((self.dst / root / "s1/SKILL.md").read_text(encoding="utf-8"), "skill", root)
            self.assertEqual((self.dst / root / "s1/extra.md").read_text(encoding="utf-8"), "helper", root)
        self.assertEqual(install.skill_copy_errors(self.dst), [])
        (self.src / "harness/skills/s1/SKILL.md").write_text("skill v2", encoding="utf-8")
        self.run_install("--update")
        for root in (".claude/skills", ".agents/skills"):
            self.assertEqual((self.dst / root / "s1/SKILL.md").read_text(encoding="utf-8"), "skill v2", root)

    def git_init(self, path):
        subprocess.run(["git", "-C", str(path), "init", "-q"], check=True, capture_output=True)

    def write_old(self, rel, text):
        p = self.dst / ".git/tagteam" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def test_install_and_update_move_the_old_state_folder(self):
        self.git_init(self.dst)
        self.write_old("exhausted.json", "old")
        self.write_old("sessions/s1.json", "s1")
        code, out = self.run_install("--update")
        self.assertEqual(code, 0)
        self.assertEqual((self.dst / ".tagteam/exhausted.json").read_text(encoding="utf-8"), "old")
        self.assertEqual((self.dst / ".tagteam/sessions/s1.json").read_text(encoding="utf-8"), "s1")
        self.assertFalse((self.dst / ".git/tagteam").exists())
        self.assertTrue((self.dst / ".git/tagteam.moved/exhausted.json").is_file())
        self.assertIn("state", out)
        self.assertIn("tagteam.moved", out)
        code, out = self.run_install("--update")  # once: nothing more to move
        self.assertNotIn("tagteam.moved", out)

    def test_conflicting_old_file_is_kept_aside_and_reported(self):
        self.git_init(self.dst)
        (self.dst / ".tagteam").mkdir()
        (self.dst / ".tagteam/exhausted.json").write_text("new", encoding="utf-8")
        self.write_old("exhausted.json", "old")
        code, out = self.run_install()
        self.assertEqual(code, 0)
        self.assertEqual((self.dst / ".tagteam/exhausted.json").read_text(encoding="utf-8"), "new")
        self.assertEqual((self.dst / ".git/tagteam.moved/exhausted.json").read_text(encoding="utf-8"), "old")
        self.assertIn("conflict", out)

    def test_unwritable_new_state_folder_only_warns(self):
        self.git_init(self.dst)
        self.write_old("exhausted.json", "old")
        (self.dst / ".tagteam").write_text("a file in the way", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, _ = self.run_install()
        self.assertEqual(code, 0)
        self.assertIn("could not move the old state folder", err.getvalue())
        self.assertEqual((self.dst / ".git/tagteam/exhausted.json").read_text(encoding="utf-8"), "old")

    def test_nothing_is_moved_outside_git_or_with_the_override(self):
        code, out = self.run_install()
        self.assertEqual(code, 0)
        self.assertNotIn("tagteam.moved", out)
        self.git_init(self.dst)
        self.write_old("exhausted.json", "old")
        os.environ["TAGTEAM_STATE_DIR"] = str(self.dst.parent / "elsewhere")
        self.run_install("--update")
        self.assertTrue((self.dst / ".git/tagteam/exhausted.json").is_file())

    def test_old_source_without_state_py_installs_without_migrating(self):
        (self.src / "harness/tagteam/state.py").unlink()
        self.git_init(self.dst)
        self.write_old("exhausted.json", "old")
        code, _ = self.run_install()
        self.assertEqual(code, 0)
        self.assertTrue((self.dst / ".git/tagteam/exhausted.json").is_file())

    # ---- U7: Codex hook drift, --repair-hooks, --check split -----------------------------------

    def hooks_path(self):
        return self.dst / ".codex/hooks.json"

    def hooks(self):
        return json.loads(self.hooks_path().read_text(encoding="utf-8"))

    def write_hooks(self, data):
        self.hooks_path().write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def issues(self):
        expected = install.expected_codex_hooks(self.src, self.dst)
        current, err = install.load_codex_hooks(self.dst)
        self.assertIsNone(err)
        return install.diagnose_hooks(self.dst, expected, current)

    def kinds(self):
        return sorted((e, k) for e, k, _ in self.issues())

    def use_real_guard(self):
        self.src = build_source(self.src.parent / "src-real", guard=REAL_GUARD.read_text(encoding="utf-8"))

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = install.main([str(self.dst), "--source", str(self.src), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_fresh_install_has_no_hook_drift(self):
        self.run_install()
        self.assertEqual(self.issues(), [])

    def test_drift_is_found_per_event_and_field(self):
        self.run_install()
        data = self.hooks()
        del data["hooks"]["SessionStart"]
        data["hooks"]["PreToolUse"][0]["matcher"] = "Bash"
        data["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"] = 99
        self.write_hooks(data)
        found = self.issues()
        self.assertEqual(sorted((e, k) for e, k, _ in found), [("PreToolUse", "different"), ("PreToolUse", "different"),
                                                                ("SessionStart", "missing")])
        text = "\n".join(t for _, _, t in found)
        self.assertIn('matcher: have "Bash", want ".*"', text)
        self.assertIn("timeout: have 99, want 10", text)

    def test_wrong_guard_path_is_reported(self):
        self.run_install()
        data = self.hooks()
        h = data["hooks"]["SessionStart"][0]["hooks"][0]
        h["command"] = h["command"].replace(str(self.dst.resolve()).replace("\\", "/"), "C:/gone/elsewhere")
        self.write_hooks(data)
        kinds = self.kinds()
        self.assertIn(("SessionStart", "different"), kinds)
        self.assertIn(("SessionStart", "path"), kinds)
        # the file is simply not installed: same definition, missing script
        self.run_main("--repair-hooks", "--yes")  # --update keeps an existing hooks.json
        self.assertEqual(self.issues(), [])
        (self.dst / ".claude/tagteam/role_guard.py").unlink()
        self.assertEqual({k for _, k in self.kinds()}, {"path"})

    def test_other_entries_are_ignored_and_extra_tagteam_entries_only_noted(self):
        self.run_install()
        data = self.hooks()
        data["hooks"]["PreToolUse"][0]["hooks"].append({"type": "command", "command": "python3 mine.py"})
        data["hooks"]["PreToolUse"].insert(0, {"hooks": [{"type": "command", "command": "echo mine", "timeout": 1}]})
        data["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "echo stop"}]}]
        self.write_hooks(data)
        self.assertEqual(self.issues(), [])
        data["hooks"]["PreToolUse"].append(copy.deepcopy(data["hooks"]["PreToolUse"][1]))  # an exact second copy
        self.write_hooks(data)
        self.assertEqual(self.kinds(), [("PreToolUse", "extra")])
        data["hooks"]["PreToolUse"][-1]["matcher"] = "Bash"  # a second, different tagteam hook
        self.write_hooks(data)
        self.assertEqual(self.kinds(), [("PreToolUse", "stale")])

    def test_repair_previews_by_default_and_changes_nothing(self):
        self.run_install()
        data = self.hooks()
        del data["hooks"]["SessionStart"]
        self.write_hooks(data)
        before = self.hooks_path().read_bytes()
        code, out, _ = self.run_main("--repair-hooks")
        self.assertEqual(code, 0, out)
        self.assertIn("preview only", out)
        self.assertIn("SessionStart: appended", out)
        self.assertIn("+", out)
        self.assertEqual(self.hooks_path().read_bytes(), before)
        self.assertFalse((self.dst / ".codex/hooks.json.bak").exists())

    def test_repair_yes_keeps_other_entries_in_place_and_leaves_a_backup(self):
        self.run_install()
        data = self.hooks()
        foreign_group = {"hooks": [{"type": "command", "command": "echo mine", "timeout": 1}]}
        data["hooks"]["PreToolUse"].insert(0, foreign_group)  # tagteam's hook is now group 1
        data["hooks"]["PreToolUse"][1]["hooks"][0]["timeout"] = 99
        data["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "echo stop"}]}]
        del data["hooks"]["SessionStart"]
        data["hooks"] = {"Stop": data["hooks"]["Stop"], "PreToolUse": data["hooks"]["PreToolUse"]}  # order matters to Codex
        self.write_hooks(data)
        original = self.hooks_path().read_bytes()
        code, out, _ = self.run_main("--repair-hooks", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("trust", out)
        self.assertIn("silently", out)
        self.assertEqual((self.dst / ".codex/hooks.json.bak").read_bytes(), original)
        new = self.hooks()
        self.assertEqual(list(new["hooks"]), ["Stop", "PreToolUse", "SessionStart"])  # the missing event goes last
        self.assertEqual(new["hooks"]["PreToolUse"][0], foreign_group)  # same index, same content
        self.assertEqual(new["hooks"]["Stop"], data["hooks"]["Stop"])
        self.assertEqual(new["hooks"]["PreToolUse"][1]["hooks"][0]["timeout"], 10)  # replaced in place (group 1)
        self.assertEqual(len(new["hooks"]["PreToolUse"]), 2)
        self.assertEqual(self.issues(), [])

    def test_repair_appends_a_missing_hook_at_the_end_of_an_existing_event(self):
        self.run_install()
        data = self.hooks()
        data["hooks"]["SessionStart"] = [{"hooks": [{"type": "command", "command": "echo mine"}]}]  # no tagteam hook here
        self.write_hooks(data)
        self.run_main("--repair-hooks", "--yes")
        groups = self.hooks()["hooks"]["SessionStart"]
        self.assertEqual(groups[0]["hooks"][0]["command"], "echo mine")
        self.assertEqual(len(groups), 2)
        self.assertEqual(groups[1], {"hooks": [install.expected_codex_hooks(self.src, self.dst)["hooks"]["SessionStart"][0]["hooks"][0]]})

    def test_repair_is_idempotent_and_numbers_backups(self):
        self.run_install()
        data = self.hooks()
        data["hooks"]["PreToolUse"][0]["matcher"] = "Bash"
        self.write_hooks(data)
        self.run_main("--repair-hooks", "--yes")
        code, out, _ = self.run_main("--repair-hooks", "--yes")
        self.assertEqual(code, 0)
        self.assertIn("nothing to do", out)
        self.assertEqual(sorted(p.name for p in (self.dst / ".codex").glob("hooks.json*")), ["hooks.json", "hooks.json.bak"])
        data = self.hooks()
        data["hooks"]["PreToolUse"][0]["matcher"] = "Edit"
        self.write_hooks(data)
        self.run_main("--repair-hooks", "--yes")
        self.assertTrue((self.dst / ".codex/hooks.json.bak-2").is_file())

    def test_repair_creates_a_missing_file_without_a_backup(self):
        self.run_install()
        self.hooks_path().unlink()
        code, out, _ = self.run_main("--repair-hooks", "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.issues(), [])
        self.assertFalse((self.dst / ".codex/hooks.json.bak").exists())

    def test_repair_refuses_a_file_it_cannot_understand(self):
        self.run_install()
        for body in ("{broken", '{"hooks": []}', "[1]"):
            self.hooks_path().write_text(body, encoding="utf-8")
            code, out, err = self.run_main("--repair-hooks", "--yes")
            self.assertEqual(code, 1, body)
            self.assertEqual(self.hooks_path().read_text(encoding="utf-8"), body)
            self.assertFalse((self.dst / ".codex/hooks.json.bak").exists())
        code, out, err = self.run_main("--check", "--host", "codex")
        self.assertEqual(code, 1)

    def test_repair_never_edits_a_group_that_shares_its_matcher_with_other_hooks(self):
        expected = install.expected_codex_hooks(self.src, self.dst)
        shared = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"},
                                               hook("PreToolUse", timeout=99)]}
        new, actions = install.plan_repair({"hooks": {"PreToolUse": [shared]}}, expected)
        self.assertEqual(new["hooks"]["PreToolUse"][0], shared)  # untouched
        self.assertEqual(new["hooks"]["PreToolUse"][1], expected["hooks"]["PreToolUse"][0])
        self.assertTrue(any("shares a matcher" in a for a in actions))

    def test_a_drifted_hook_sharing_a_matcher_is_repaired_once(self):
        self.use_real_guard()
        self.run_install()
        data = self.hooks()
        shared = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}, hook("PreToolUse", timeout=99)]}
        data["hooks"]["PreToolUse"] = [shared]
        self.write_hooks(data)
        self.assertEqual({k for _, k in self.kinds()}, {"different"})
        code, out, _ = self.run_main("--repair-hooks", "--yes")
        self.assertEqual(code, 0, out)
        groups = self.hooks()["hooks"]["PreToolUse"]
        self.assertEqual(groups[0], shared)  # the user's group is untouched
        self.assertEqual(len(groups), 2)
        self.assertEqual(self.kinds(), [("PreToolUse", "stale")])  # the old entry is classified apart, not as drift
        code, out, _ = self.run_main("--repair-hooks", "--yes")
        self.assertIn("nothing to do", out)
        self.assertEqual(len(self.hooks()["hooks"]["PreToolUse"]), 2)  # a second repair appends nothing
        self.assertEqual(sorted(p.name for p in (self.dst / ".codex").glob("hooks.json*")), ["hooks.json", "hooks.json.bak"])
        code, out, _ = self.codex_check()
        self.assertEqual(code, 0, out)  # a warning, not a failure
        self.assertIn("WARN", out)
        self.assertIn("differs from the template", out)

    def test_an_exact_entry_is_found_wherever_it_stands(self):
        self.run_install()
        data = self.hooks()
        data["hooks"]["PreToolUse"].insert(0, {"matcher": "Bash", "hooks": [hook("PreToolUse", timeout=1)]})  # stale first
        self.write_hooks(data)
        self.assertEqual(self.kinds(), [("PreToolUse", "stale")])  # the correct one (second) is recognized
        new, actions = install.plan_repair(data, install.expected_codex_hooks(self.src, self.dst))
        self.assertEqual(actions, [])
        self.assertEqual(new, data)

    def test_repair_refuses_structures_it_cannot_edit_without_writing(self):
        self.run_install()
        good = self.hooks()
        for mutate in (lambda d: d["hooks"].update(PreToolUse="oops"),
                       lambda d: d["hooks"].update(PreToolUse={"hooks": []}),
                       lambda d: d["hooks"].update(PreToolUse=["x"]),
                       lambda d: d["hooks"].update(PreToolUse=[{"matcher": "Bash"}]),
                       lambda d: d["hooks"].update(PreToolUse=[{"hooks": "x"}]),
                       lambda d: d["hooks"].update(PreToolUse=[{"hooks": ["x"]}]),
                       lambda d: d["hooks"].update(SessionStart=5)):
            data = copy.deepcopy(good)
            mutate(data)
            self.write_hooks(data)
            before = self.hooks_path().read_bytes()
            code, out, err = self.run_main("--repair-hooks", "--yes")
            self.assertEqual(code, 1, data)
            self.assertIn("nothing was written", err)
            self.assertEqual(self.hooks_path().read_bytes(), before)
            self.assertFalse((self.dst / ".codex/hooks.json.bak").exists())
            self.assertEqual(self.run_main("--repair-hooks")[0], 1)  # the preview refuses too
        self.use_real_guard()
        code, out, _ = self.codex_check()
        self.assertEqual(code, 1)
        self.assertIn("structure repair does not edit", out)
        # an odd event the template does not use is none of our business
        data = copy.deepcopy(good)
        data["hooks"]["Stop"] = "whatever"
        data["hooks"]["PreToolUse"][0]["matcher"] = "Bash"
        self.write_hooks(data)
        code, out, _ = self.run_main("--repair-hooks", "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.hooks()["hooks"]["Stop"], "whatever")

    def test_install_gives_trust_guidance_and_warns_about_drift(self):
        code, out = self.run_install()
        self.assertIn("trust", out)
        self.assertNotIn("--repair-hooks", out)
        data = self.hooks()
        data["hooks"]["PreToolUse"][0]["matcher"] = "Bash"
        self.write_hooks(data)
        code, out = self.run_install("--update")
        self.assertIn("kept (machine-local trust)", out)
        self.assertIn("--repair-hooks", out)
        self.run_main("--repair-hooks", "--yes")
        code, out = self.run_install("--update")
        self.assertNotIn("--repair-hooks", out)

    def test_flag_combinations(self):
        for argv in (["--repair-hooks", "--check"], ["--live"], ["--host", "codex"], ["--repair-hooks", "--update"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit, msg=argv):
                install.main([str(self.dst), *argv])

    def codex_check(self, *extra, **env):
        with mock.patch.dict(os.environ, env):
            return self.run_main("--check", "--host", "codex", *extra)

    def test_check_codex_reports_static_handler_and_live_parts(self):
        self.use_real_guard()
        self.run_install()
        code, out, _ = self.codex_check()
        self.assertEqual(code, 0, out)
        self.assertIn("check host=codex", out)
        self.assertIn("static: ok", out)
        self.assertIn("handler (codex): ok", out)
        self.assertIn("handler (claude): unverified", out)
        self.assertIn("handler (agy): unverified", out)
        self.assertIn("live (codex): unverified (not requested", out)
        self.assertIn("git writes", out)  # the approval note
        self.assertIn("needs approval" if False else "need approval", out)

    def test_check_codex_fails_on_drift_with_the_fix(self):
        self.use_real_guard()
        self.run_install()
        data = self.hooks()
        del data["hooks"]["SessionStart"]
        self.write_hooks(data)
        code, out, _ = self.codex_check()
        self.assertEqual(code, 1)
        self.assertIn("ERROR    hooks.json missing: SessionStart", out)
        self.assertIn("--repair-hooks", out)
        self.assertIn("static: FAILED", out)
        self.hooks_path().unlink()
        code, out, _ = self.codex_check()
        self.assertEqual(code, 1)
        self.assertIn("hooks.json is missing", out)

    def use_real_codex_hooks(self):
        self.use_real_guard()
        shutil.copy(REAL_CODEX_HOOKS, self.src / "harness/codex/hooks.json")

    @unittest.skipIf(os.name == "nt", "POSIX Codex shell profile")
    def test_codex_check_runs_matching_installed_commands_in_project_with_temporary_state(self):
        import pwd

        self.dst = self.dst.parent / "project \ud55c\uae00 with spaces"
        self.use_real_codex_hooks()
        self.assertEqual(self.run_install()[0], 0)
        installed = self.hooks()
        installed["hooks"]["SessionStart"].append({"hooks": [{"type": "command", "command": "exit 94"}]})
        self.write_hooks(installed)
        original = self.hooks_path().read_bytes()
        seen = []
        run = install.run_bounded
        persistent_state = self.dst.parent / "persistent"

        def spy(argv, input_text, env, timeout, cwd):
            payload = json.loads(input_text)
            event = payload["hook_event_name"]
            definition = installed["hooks"][event][0]["hooks"][0]
            self.assertEqual(argv, ["/bin/sh", "-c", definition["command"]])
            self.assertEqual(cwd, str(self.dst.resolve()))
            self.assertEqual(payload["cwd"], cwd)
            self.assertEqual(timeout, definition["timeout"])
            state = Path(env["TAGTEAM_STATE_DIR"])
            self.assertNotEqual(state, persistent_state)
            seen.append((event, state))
            return run(argv, input_text, env, timeout, cwd)

        with mock.patch.object(install, "run_bounded", spy), \
                mock.patch.object(pwd, "getpwuid", return_value=mock.Mock(pw_shell="/bin/sh")):
            code, out, _ = self.codex_check(TAGTEAM_STATE_DIR=str(persistent_state))
        self.assertEqual(code, 0, out)
        self.assertIn("hook commands (codex): ok", out)
        self.assertEqual([event for event, _ in seen],
                         ["SessionStart", "UserPromptSubmit", "PreToolUse", "PreToolUse", "SubagentStart"])
        self.assertEqual(len({state for _, state in seen}), 1)
        self.assertFalse(seen[0][1].exists())
        self.assertFalse(persistent_state.exists())
        self.assertEqual(self.hooks_path().read_bytes(), original)

    @unittest.skipIf(os.name == "nt", "POSIX Codex shell profile")
    def test_codex_command_check_rejects_silent_missing_role_and_model_records(self):
        self.use_real_codex_hooks()
        self.run_install()
        run = install.run_bounded

        for missing in ("UserPromptSubmit", "SubagentStart"):
            with self.subTest(event=missing):
                def skip_record(argv, input_text, env, timeout, cwd):
                    if json.loads(input_text)["hook_event_name"] == missing:
                        return subprocess.CompletedProcess(argv, 0, "", "")
                    return run(argv, input_text, env, timeout, cwd)

                with mock.patch.object(install, "run_bounded", skip_record):
                    code, out, _ = self.codex_check()
                self.assertEqual(code, 1, out)
                self.assertIn("hook commands (codex): FAILED", out)
                self.assertRegex(out, rf"hook command '{missing} [^']+': missing or invalid state evidence")

    @unittest.skipIf(os.name == "nt", "POSIX Codex shell profile")
    def test_codex_command_check_uses_configured_timeout(self):
        self.use_real_codex_hooks()
        source = self.src / "harness/codex/hooks.json"
        doc = json.loads(source.read_text(encoding="utf-8"))
        doc["hooks"]["SessionStart"][0]["hooks"][0]["timeout"] = 3
        source.write_text(json.dumps(doc), encoding="utf-8")
        self.run_install()

        def timeout(argv, input_text, env, seconds, cwd):
            self.assertEqual(seconds, 3)
            raise subprocess.TimeoutExpired(argv, seconds)

        with mock.patch.object(install, "run_bounded", timeout):
            code, out, _ = self.codex_check()
        self.assertEqual(code, 1, out)
        self.assertIn("hook commands (codex): FAILED", out)
        self.assertIn("no answer within the hook timeout (3s)", out)

    def test_codex_command_check_skips_drifted_commands(self):
        self.use_real_codex_hooks()
        self.run_install()
        doc = self.hooks()
        event = doc["hooks"]["SessionStart"][0]["hooks"][0]
        event["command"] += " && exit 94"
        event["commandWindows"] += " && exit 94"
        self.write_hooks(doc)
        with mock.patch.object(install, "run_bounded", side_effect=AssertionError("drifted command ran")):
            code, out, _ = self.codex_check()
        self.assertEqual(code, 1, out)
        self.assertIn("hook commands (codex): unverified (SessionStart has no complete match", out)

    @unittest.skipIf(os.name == "nt", "POSIX Codex shell profile")
    def test_codex_command_check_leaves_unknown_shell_unverified(self):
        import pwd

        self.use_real_codex_hooks()
        self.run_install()
        with mock.patch.object(pwd, "getpwuid", return_value=mock.Mock(pw_shell="/unverified/shell")), \
                mock.patch.object(install, "run_bounded", side_effect=AssertionError("unverified shell ran")):
            code, out, _ = self.codex_check()
        self.assertEqual(code, 0, out)
        self.assertIn("hook commands (codex): unverified (Codex command-hook shell profile", out)

    @unittest.skipIf(os.name == "nt", "POSIX guard path fixtures")
    def test_codex_rejects_unsafe_guard_path_before_install_update_repair_and_check(self):
        self.use_real_codex_hooks()
        for name in ("with$variable", "with`backtick`", 'with"quote', "with\\backslash", "with\nnewline"):
            with self.subTest(name=name):
                self.dst = self.dst.parent / name
                code, _, err = self.run_main()
                self.assertEqual(code, 0, err)
                self.assertIn("Codex hooks not installed", err)
                self.assertFalse(self.hooks_path().exists())

                self.hooks_path().parent.mkdir(parents=True, exist_ok=True)
                original = b'{ "hooks": {"SessionStart": [{"hooks": [{"command": "user hook"}]}]} }\n'
                self.hooks_path().write_bytes(original)
                self.assertIn("Codex hooks not installed", self.run_main("--update")[2])
                for args in (("--repair-hooks",), ("--repair-hooks", "--yes")):
                    code, _, err = self.run_main(*args)
                    self.assertEqual(code, 1, err)
                    self.assertIn("cannot be used literally in a Codex hook command", err)
                with mock.patch.object(install, "run_bounded", side_effect=AssertionError("unsafe command ran")):
                    code, out, _ = self.codex_check()
                self.assertEqual(code, 1, out)
                self.assertIn("hook commands (codex): unverified", out)
                self.assertIn("cannot be used literally in a Codex hook command", out)
                self.assertEqual(self.hooks_path().read_bytes(), original)
                self.assertEqual(list(self.hooks_path().parent.glob("hooks.json*")), [self.hooks_path()])

    def test_codex_windows_guard_path_rejects_expansion_and_preserves_separators(self):
        for name in ("%TEMP%", "has!bang"):
            self.dst = self.dst.parent / name
            with mock.patch.object(install, "is_windows", return_value=True):
                code, _, err = self.run_main("--repair-hooks")
                self.assertEqual(code, 1, err)
                self.assertIn("cannot be used literally in a Codex hook command", err)
        with mock.patch.object(install, "is_windows", return_value=True), \
                mock.patch.object(Path, "resolve", return_value=r"C:\test\space " + "\ud55c\uae00" + r"\project"):
            self.assertIsNone(install.codex_guard_path_problem(self.dst))

    def test_check_codex_needs_the_codex_files(self):
        self.use_real_guard()
        self.run_install()
        for f in (self.dst / ".codex/agents").glob("*.toml"):
            f.unlink()
        code, out, _ = self.codex_check()
        self.assertEqual(code, 1)
        self.assertIn(".codex/agents has no agent definition", out)

    def test_check_codex_handler_fails_when_the_guard_denies_nothing(self):
        self.src = build_source(self.src.parent / "src-allow", guard=ALLOW_ALL)
        self.run_install()
        code, out, _ = self.codex_check()
        self.assertEqual(code, 1)
        self.assertIn("handler (codex): FAILED", out)
        self.assertIn("codex 'subagent git commit'", out)
        self.assertIn("codex 'worker apply_patch on AGENTS.md'", out)

    def test_check_codex_handler_is_unverified_without_the_fixture(self):
        self.use_real_guard()
        self.run_install()
        (self.src / "harness/tagteam/tests/fixtures/codex_payloads.json").unlink()
        code, out, _ = self.codex_check()
        self.assertEqual(code, 0, out)
        self.assertIn("handler (codex): unverified (payload fixture not found", out)

    def test_check_without_host_runs_the_claude_handler_only(self):
        self.run_install()
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 0, out)
        self.assertIn("handler (claude): ok", out)
        self.assertIn("handler (codex): unverified (run with --host codex)", out)
        self.assertIn("handler (agy): unverified", out)

    # ---- agy: .agents/hooks.json, --check --host agy ----------------------------------------------

    def agy_path(self):
        return self.dst / ".agents/hooks.json"

    def agy_doc(self):
        return json.loads(self.agy_path().read_text(encoding="utf-8"))

    def write_agy(self, doc):
        self.agy_path().parent.mkdir(parents=True, exist_ok=True)
        self.agy_path().write_text(doc if isinstance(doc, str) else json.dumps(doc, indent=2), encoding="utf-8")

    def agy_check(self, *extra, **env):
        with mock.patch.dict(os.environ, env):
            return self.run_main("--check", "--host", "agy", *extra)

    def test_install_writes_the_agy_hooks_for_this_machine(self):
        code, out = self.run_install()
        self.assertEqual(code, 0)
        self.assertRegex(out, r"created\s+\.agents/hooks\.json")
        entry = self.agy_doc()["tagteam"]
        self.assertEqual(set(entry), {"SessionStart", "PreInvocation", "PreToolUse"})
        guard = '"' + str((self.dst / ".claude/tagteam/role_guard.py").resolve()).replace("\\", "/") + '"'
        commands = [h["command"] for g in entry["PreToolUse"] for h in g["hooks"]] + [h["command"] for e in ("SessionStart", "PreInvocation") for h in entry[e]]
        for event, command in zip(("PreToolUse", "SessionStart", "PreInvocation"), commands):
            self.assertEqual(command, f"{install.agy_interpreter()} {guard} {event} --host agy")
        self.assertIn("run_command", entry["PreToolUse"][0]["matcher"])
        self.assertEqual(len(entry["PreToolUse"]), 1)  # one group
        for tool in ("run_command", "invoke_subagent", "define_subagent", "run_workflow", "swarm", "write_file", "edit_file"):
            self.assertTrue(install.matcher_hits(entry["PreToolUse"][0]["matcher"], tool), tool)
        for tool in ("read_file", "send_message", "write_file2"):
            self.assertFalse(install.matcher_hits(entry["PreToolUse"][0]["matcher"], tool), tool)
        self.assertEqual(entry["PreToolUse"][0]["hooks"][0]["timeout"], 10)
        self.assertIn(".agents/hooks.json", (self.dst / ".gitignore").read_text(encoding="utf-8").splitlines())

    def test_agy_interpreter_by_platform(self):
        with mock.patch.object(install, "is_windows", return_value=True):
            self.assertEqual(install.agy_interpreter(), "python")
        with mock.patch.object(install, "is_windows", return_value=False):
            with mock.patch.object(install.shutil, "which", side_effect=lambda n, **k: "/bin/" + n if n == "python3" else None):
                self.assertEqual(install.agy_interpreter(), "python3")
            with mock.patch.object(install.shutil, "which", return_value=None):
                self.assertEqual(install.agy_interpreter(), "python")

    def test_agy_hooks_keep_other_keys_and_their_order(self):
        self.write_agy({"herdr": {"SessionStart": [{"type": "command", "command": "herdr"}]}, "tagteam": {"old": 1}, "zzz": 2})
        self.run_install()
        doc = self.agy_doc()
        self.assertEqual(list(doc), ["herdr", "tagteam", "zzz"])
        self.assertEqual((doc["herdr"], doc["zzz"]), ({"SessionStart": [{"type": "command", "command": "herdr"}]}, 2))
        self.assertIn("PreToolUse", doc["tagteam"])
        self.write_agy({"herdr": 1})
        self.run_install("--update")
        self.assertEqual(list(self.agy_doc()), ["herdr", "tagteam"])  # a new key goes last

    def test_agy_hooks_update_is_idempotent_and_rewrites_edits(self):
        self.run_install()
        before = self.agy_path().read_bytes()
        code, out = self.run_install("--update")
        self.assertRegex(out, r"kept\s+\.agents/hooks\.json")
        self.assertEqual(self.agy_path().read_bytes(), before)
        doc = self.agy_doc()
        doc["tagteam"]["PreToolUse"][0]["matcher"] = "nothing"
        self.write_agy(doc)
        code, out = self.run_install("--update")
        self.assertRegex(out, r"updated\s+\.agents/hooks\.json")
        self.assertEqual(self.agy_path().read_bytes(), before)

    def test_a_tracked_agy_hooks_file_is_not_written_and_fails_the_check(self):
        self.use_real_guard()
        self.git_init(self.dst)
        self.write_agy({"theirs": 1})
        subprocess.run(["git", "-C", str(self.dst), "add", ".agents/hooks.json"], check=True, capture_output=True)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, _ = self.run_install()
        self.assertEqual(code, 0)
        self.assertIn("agy hooks not installed: .agents/hooks.json is tracked by git", err.getvalue())
        self.assertEqual(self.agy_doc(), {"theirs": 1})
        code, out, _ = self.agy_check()
        self.assertEqual(code, 1)
        self.assertIn("ERROR    .agents/hooks.json is tracked by git", out)
        self.assertIn("static: FAILED", out)

    def test_agy_hooks_that_are_not_a_json_object_are_left_alone(self):
        for body in ("{broken", "[1]"):
            self.write_agy(body)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.run_install("--update")
            self.assertIn("agy hooks not installed", err.getvalue(), body)
            self.assertEqual(self.agy_path().read_text(encoding="utf-8"), body)

    def test_agy_hooks_are_not_written_through_a_link(self):
        real = self.dst / "config"
        real.mkdir()
        (real / "hooks.json").write_text('{"theirs": 3}', encoding="utf-8")
        try:
            os.symlink(real, self.dst / ".agents", target_is_directory=True)
        except (OSError, NotImplementedError):
            if os.name != "nt" or subprocess.run(["cmd", "/c", "mklink", "/J", str(self.dst / ".agents"), str(real)],
                                                 capture_output=True).returncode != 0:
                self.skipTest("cannot create links here")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.run_install()
        self.assertIn("is a link or resolves elsewhere", err.getvalue())
        self.assertEqual(json.loads((real / "hooks.json").read_text(encoding="utf-8")), {"theirs": 3})
        self.assertEqual(sorted(p.name for p in real.iterdir()), ["hooks.json"], "the skills were copied through the link")
        self.assertTrue((self.dst / ".claude/skills/s1/SKILL.md").is_file())  # the rest of the install went on

    def test_a_linked_skills_folder_under_a_real_agents_folder_is_not_written_through(self):
        real = self.dst / "elsewhere"
        real.mkdir()
        (self.dst / ".agents").mkdir()
        try:
            os.symlink(real, self.dst / ".agents/skills", target_is_directory=True)
        except (OSError, NotImplementedError):
            if os.name != "nt" or subprocess.run(["cmd", "/c", "mklink", "/J", str(self.dst / ".agents/skills"), str(real)],
                                                 capture_output=True).returncode != 0:
                self.skipTest("cannot create links here")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.run_install()
        self.assertIn(".agents/skills is a link or resolves elsewhere", err.getvalue())
        self.assertEqual(list(real.iterdir()), [])
        self.assertFalse(self.agy_path().exists())
        self.assertTrue((self.dst / ".claude/skills/s1/SKILL.md").is_file())

    def test_a_hard_linked_agy_hooks_file_is_refused_and_a_normal_one_is_replaced_atomically(self):
        other = self.dst / "other.json"
        other.write_text('{"theirs": 5}', encoding="utf-8")
        self.agy_path().parent.mkdir()
        try:
            os.link(other, self.agy_path())
        except OSError:
            self.skipTest("cannot create hard links here")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.run_install()
        self.assertIn("hard links", err.getvalue())
        self.assertEqual(other.read_text(encoding="utf-8"), '{"theirs": 5}')
        self.agy_path().unlink()
        self.write_agy({"mine": 1})
        replaced = []
        real_replace = os.replace
        with mock.patch.object(install.os, "replace", side_effect=lambda a, b: (replaced.append((Path(a).name, Path(b).name)), real_replace(a, b))[1]):
            self.run_install()
        self.assertEqual(len(replaced), 1)
        self.assertTrue(replaced[0][0].startswith("hooks.json.") and replaced[0][0].endswith(".tmp") and replaced[0][1] == "hooks.json",
                        replaced)
        self.assertEqual(self.agy_doc()["mine"], 1)
        self.assertEqual([p.name for p in self.agy_path().parent.iterdir() if ".tmp" in p.name], [])

    def test_the_temporary_file_is_never_a_predictable_name_that_could_be_a_link(self):
        victim = self.dst / "victim.txt"
        victim.write_text("precious", encoding="utf-8")
        self.agy_path().parent.mkdir()
        old_name = self.agy_path().with_name(f"hooks.json.tmp-{os.getpid()}")  # what an earlier version opened
        try:
            os.link(victim, old_name)
        except OSError:
            self.skipTest("cannot create hard links here")
        self.run_install()
        self.assertEqual(victim.read_text(encoding="utf-8"), "precious")
        self.assertIn("tagteam", self.agy_doc())
        made = []
        real = tempfile.mkstemp
        with mock.patch.object(install.tempfile, "mkstemp", side_effect=lambda **kw: made.append(kw) or real(**kw)):
            self.write_agy({"mine": 1})
            self.run_install("--update")
        # next to the target, exclusive creation (MAC18: the folder may be reached through a link, /var -> /private/var on macOS)
        self.assertEqual([os.path.realpath(kw["dir"]) for kw in made if kw.get("suffix") == ".tmp"],
                         [os.path.realpath(self.agy_path().parent)])

    def test_a_failed_replacement_is_a_warning_and_leaves_no_temporary_file(self):
        self.write_agy({"mine": 1})
        before = self.agy_path().read_bytes()
        err = io.StringIO()
        with mock.patch.object(install.os, "replace", side_effect=PermissionError("sharing violation")), contextlib.redirect_stderr(err):
            code, out = self.run_install()
        self.assertEqual(code, 0)
        self.assertIn("agy hooks not installed: could not replace .agents/hooks.json (PermissionError", err.getvalue())
        self.assertEqual(self.agy_path().read_bytes(), before)
        self.assertEqual([p.name for p in self.agy_path().parent.iterdir() if p.name.endswith(".tmp")], [])
        self.assertTrue((self.dst / "AGENTS.md").is_file())  # the later steps ran
        self.assertTrue((self.dst / ".gitignore").is_file())

    @unittest.skipIf(os.name == "nt", "POSIX access bits")
    def test_the_access_bits_of_the_replaced_hooks_file_are_kept(self):
        self.write_agy({"mine": 1})
        os.chmod(self.agy_path(), 0o600)
        self.run_install()
        self.assertEqual(self.agy_path().stat().st_mode & 0o777, 0o600)
        self.agy_path().unlink()
        self.run_install()
        self.assertEqual(self.agy_path().stat().st_mode & 0o777, 0o644)

    def test_a_tracked_file_under_another_case_is_still_tracked(self):
        self.git_init(self.dst)
        self.agy_path().parent.mkdir()
        (self.agy_path().parent / "Hooks.json").write_text('{"theirs": 1}', encoding="utf-8")
        subprocess.run(["git", "-C", str(self.dst), "add", "-f", ".agents/Hooks.json"], check=True, capture_output=True)
        self.assertEqual(install.git_tracking(self.dst, ".agents/hooks.json"), "tracked")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.run_install()
        self.assertIn("is tracked by git", err.getvalue())
        self.assertEqual(sorted(p.name for p in self.agy_path().parent.iterdir() if p.is_file()), ["Hooks.json"])

    def test_a_failed_git_lookup_is_not_proof_that_there_is_no_repository(self):
        self.git_init(self.dst)
        self.agy_path().parent.mkdir()
        self.write_agy({"theirs": 1})
        subprocess.run(["git", "-C", str(self.dst), "add", "-f", ".agents/hooks.json"], check=True, capture_output=True)
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.dst.parent / "missing.git")}):
            self.assertEqual(install.git_tracking(self.dst, ".agents/hooks.json"), "unknown")  # was: no repository
        with mock.patch.dict(os.environ, {"GIT_WORK_TREE": str(self.dst)}):
            self.assertEqual(install.git_tracking(self.dst.parent, "x"), "unknown")
        broken = self.dst.parent / "broken"
        broken.mkdir()
        (broken / ".git").write_text("gitdir: " + str(self.dst.parent / "nowhere"), encoding="utf-8")  # a worktree pointer that leads nowhere
        self.assertEqual(install.git_tracking(broken, ".agents/hooks.json"), "unknown")
        (broken / "sub").mkdir()
        self.assertEqual(install.git_tracking(broken / "sub", ".agents/hooks.json"), "unknown")  # the marker is above
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.dst.parent / "missing.git")}), contextlib.redirect_stderr(err):
            self.run_install("--update")
        self.assertIn("cannot tell whether git tracks", err.getvalue())
        self.assertEqual(self.agy_doc(), {"theirs": 1})

    def test_git_that_cannot_answer_is_not_taken_for_not_tracked(self):
        self.git_init(self.dst)
        for label, outcome in (("git missing or timed out", (None, "", "")),
                               ("index unreadable", (128, "", "fatal: index file corrupt"))):
            err = io.StringIO()
            with mock.patch.object(install, "git_says", return_value=outcome), contextlib.redirect_stderr(err):
                self.run_install()
            self.assertIn("cannot tell whether git tracks .agents/hooks.json", err.getvalue(), label)
            self.assertFalse(self.agy_path().exists(), label)
        # confirmed: not a repository, or no git at all and no checkout around
        plain = self.dst.parent / "plain"
        plain.mkdir()
        self.assertEqual(install.git_tracking(plain, ".agents/hooks.json"), "no repository")
        with mock.patch.object(install, "git_says", return_value=(None, "", "")):
            self.assertEqual(install.git_tracking(plain, ".agents/hooks.json"), "no repository")
            self.assertEqual(install.git_tracking(self.dst, ".agents/hooks.json"), "unknown")  # a .git is there
        code, _ = self.run_install("--update")
        self.assertTrue(self.agy_path().exists())  # git answers again

    def test_unsafe_path_characters_depend_on_the_hook_shell(self):
        for path, windows, bad in (("C:/a b/c", True, []), ("C:/a$b`c!d^e&f(g)", True, []), ("C:/100%PATH%x", True, ["%"]),
                                   ("C:/a\"b", True, ['"']), ("/a b/c", False, []), ("/a%b!c^d&e(f)", False, []),
                                   ("/a$HOME", False, ["$"]), ("/b`id`", False, ["`"]), ('/d"q', False, ['"']),
                                   ("/e\\f", False, ["\\"])):
            self.assertEqual(install.unsafe_path_chars(path, windows), bad, (path, windows))

    def test_a_guard_path_the_hook_shell_would_expand_is_refused_and_a_literal_one_is_not(self):
        windows = os.name == "nt"
        names = {"100%PATH%x": windows, "a$HOME": not windows, "bq`id`": not windows, 'dq"x': True, "bs\\x": not windows,
                 "pct%x": windows, "bang!x": False, "caret^x": False, "amp&x": False, "dollarless$": not windows}
        for name, refused in names.items():
            proj = self.dst.parent / name
            try:
                proj.mkdir()
            except OSError:
                continue  # not a possible name here
            self.use_real_guard()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.run_install_into(proj)
            if refused:
                self.assertIn("agy hooks not installed: the guard path", err.getvalue(), name)
                self.assertFalse((proj / ".agents/hooks.json").exists(), name)
                self.assertTrue((proj / ".claude/tagteam/role_guard.py").is_file(), name)  # the rest of the install went on
            else:
                self.assertNotIn("agy hooks not installed", err.getvalue(), name)
                with contextlib.redirect_stdout(io.StringIO()) as out:  # the written command really starts the guard
                    code = install.main([str(proj), "--check", "--host", "agy", "--source", str(self.src)])
                self.assertEqual(code, 0, (name, out.getvalue()))
                self.assertIn("hook commands (agy): ok", out.getvalue(), name)
        self.assertIsNone(install.guard_path_problem(self.dst))

    def test_install_without_an_agy_template_writes_nothing(self):
        (self.src / "harness/agy/hooks.json").unlink()
        self.run_install()
        self.assertFalse(self.agy_path().exists())

    def test_check_agy_runs_every_part_and_leaves_no_trace(self):
        self.use_real_guard()
        self.run_install()
        state = self.dst.parent / "real-state"
        before = self.tree(self.dst)
        code, out, _ = self.agy_check(TAGTEAM_STATE_DIR=str(state))
        self.assertEqual(code, 0, out)
        for line in ("check host=agy", "static: ok", "handler (agy): ok", "hook commands (agy): ok",
                     "handler (claude): unverified", "handler (codex): unverified", "live (agy): unverified (not requested"):
            self.assertIn(line, out)
        self.assertNotIn("no hook adapter", out)
        self.assertIn("blocks run_command, the delegation tools and the edit tools (PreToolUse)", out)
        self.assertFalse((state / "sessions").exists(), "the handler cases must not write records into the real state folder")
        self.assertEqual(self.tree(self.dst), before)

    def test_check_agy_passes_on_a_machine_with_common_memory(self):
        """The guard hands the PC common memory to an orchestrator's first model call; the handler cases expect an
        empty answer there, so they must not read this machine's memory."""
        self.use_real_guard()
        (self.src / "harness/tagteam/common_memory.py").write_text(
            (REAL_GUARD.parent / "common_memory.py").read_text(encoding="utf-8"), encoding="utf-8")
        self.run_install()
        home = self.dst.parent / "machine-home"
        home.mkdir()
        (home / "memory.md").write_text("- answer in Korean\n", encoding="utf-8")
        code, out, _ = self.agy_check(TAGTEAM_HOME=str(home), TAGTEAM_STATE_DIR=str(self.dst.parent / "real-state"))
        self.assertEqual(code, 0, out)
        self.assertIn("handler (agy): ok", out)
        self.assertEqual((home / "memory.md").read_text(encoding="utf-8"), "- answer in Korean\n")

    def test_check_agy_handler_fails_when_the_guard_does_not_answer_in_json(self):
        self.src = build_source(self.src.parent / "src-allow", guard=ALLOW_ALL)
        self.run_install()
        code, out, _ = self.agy_check()
        self.assertEqual(code, 1)
        self.assertIn("handler (agy): FAILED", out)
        self.assertIn("hook commands (agy): FAILED", out)
        for case in ("worker git commit", "orchestrator invoke_subagent", "broken payload", "SessionStart",
                     "PreInvocation without user input", "worker write_file in .claude", "worker edit_file on AGENTS.md",
                     "worker write_file in src", "orchestrator write_file in .claude"):
            self.assertIn(f"agy '{case}'", out)
        self.assertIn("agy hook command 'worker write_file in .claude'", out)

    def test_check_agy_needs_the_hooks_file(self):
        self.use_real_guard()
        self.run_install()
        self.agy_path().unlink()
        code, out, _ = self.agy_check()
        self.assertEqual(code, 1)
        self.assertIn(".agents/hooks.json is missing", out)
        self.assertIn("hook commands (agy): unverified", out)

    def test_check_agy_reports_drift_a_missing_interpreter_and_a_missing_guard(self):
        self.use_real_guard()
        self.run_install()
        doc = self.agy_doc()
        doc["tagteam"]["PreToolUse"][0]["matcher"] = "nothing"
        self.write_agy(doc)
        code, out, _ = self.agy_check()
        self.assertEqual(code, 1)
        self.assertIn('"tagteam" differs from the template', out)
        self.assertIn("hook commands (agy): unverified (skipped: static checks failed)", out)
        self.run_install("--update")
        doc = self.agy_doc()
        for event in ("SessionStart", "PreInvocation"):
            doc["tagteam"][event][0]["command"] = "no-such-python-xyz " + doc["tagteam"][event][0]["command"].split(" ", 1)[1]
        self.write_agy(doc)
        code, out, _ = self.agy_check()
        self.assertEqual(code, 1)
        self.assertIn('"tagteam" differs from the template', out)
        self.assertNotIn("no-such-python-xyz", out)  # a command that is not ours is not inspected any further
        self.run_install("--update")
        real = shutil.which
        with mock.patch.object(install.shutil, "which", side_effect=lambda n, **k: None if n in ("python", "python3") else real(n, **k)):
            code, out, _ = self.agy_check()
        self.assertEqual(code, 1)
        self.assertIn(f"{install.agy_interpreter()} is not on PATH", out)
        self.assertIn("blocks run_command, the delegation tools and the edit tools", out)
        self.run_install("--update")
        (self.dst / ".claude/tagteam/role_guard.py").unlink()
        code, out, _ = self.agy_check()
        self.assertIn("role_guard.py is missing", out)

    def test_check_agy_runs_the_command_as_written(self):
        self.use_real_guard()
        self.run_install()
        (self.dst / ".claude/tagteam/role_guard.py").write_text(
            "import json, sys\nprint(json.dumps({'decision': 'ask'}))\n", encoding="utf-8")  # answers ask to everything
        code, out, _ = self.agy_check()
        self.assertEqual(code, 1)
        self.assertIn("hook commands (agy): FAILED", out)  # the worker's git commit is not denied
        self.assertIn("agy hook command 'worker git commit'", out)
        self.assertIn("agy hook command 'worker write_file in .claude'", out)  # nor is a worker's edit of the control plane

    def test_check_agy_handler_catches_a_guard_that_does_not_look_at_edit_tools(self):
        self.use_real_guard()
        self.run_install()
        guard = self.dst / ".claude/tagteam/role_guard.py"
        real = guard.read_text(encoding="utf-8")
        blind = real.replace('AGY_EDIT_TOOLS = {"write_file": "Path", "edit_file": "Path"}', "AGY_EDIT_TOOLS = {}")
        self.assertNotEqual(blind, real)
        guard.write_text(blind, encoding="utf-8")
        code, out, _ = self.agy_check()
        self.assertEqual(code, 1, out)
        for case in ("worker write_file in .claude", "worker edit_file on AGENTS.md"):
            self.assertIn(f"agy '{case}'", out)
        self.assertIn("agy hook command 'worker write_file in .claude'", out)
        self.assertNotIn("agy 'worker git commit'", out)  # the shell cases still pass
        self.assertNotIn("agy 'worker write_file in src'", out)  # and so does an ordinary edit (ask)

    def test_check_agy_never_runs_a_hook_command_that_the_static_check_rejected(self):
        self.use_real_guard()
        self.run_install()
        marker = self.dst.parent / "ran.txt"
        script = self.dst.parent / "mark.py"
        script.write_text(f"open({str(marker)!r}, 'w').write('x')\nprint('{{}}')\n", encoding="utf-8")
        for label, edit in (("a drifted command", lambda: None), ("a tracked file", lambda: (
                self.git_init(self.dst), subprocess.run(["git", "-C", str(self.dst), "add", "-f", ".agents/hooks.json"],
                                                        check=True, capture_output=True)))):
            doc = self.agy_doc()
            doc["tagteam"]["PreToolUse"][0]["hooks"][0]["command"] = f'"{sys.executable}" "{script}"'
            self.write_agy(doc)
            edit()
            code, out, _ = self.agy_check("--live", TAGTEAM_CLI_GOOGLE=json.dumps([sys.executable, str(script)]))
            self.assertEqual(code, 1, label)
            self.assertFalse(marker.exists(), f"{label}: the command was run")
            self.assertIn("hook commands (agy): unverified (", out)
            self.assertIn("live (agy): unverified (", out)

    def test_check_agy_does_not_run_a_hooks_file_it_cannot_compare_with_a_template(self):
        self.use_real_guard()
        self.run_install()
        (self.src / "harness/agy/hooks.json").unlink()
        code, out, _ = self.agy_check()
        self.assertEqual(code, 0, out)
        self.assertIn("hook commands (agy): unverified (not run: no template", out)

    def test_hook_command_agy_fails_when_no_hook_selects_run_command(self):
        self.use_real_guard()
        self.run_install()
        entry = self.agy_doc()["tagteam"]
        entry["PreToolUse"][0]["matcher"] = "nothing"
        fails, why = install.hook_command_agy(self.dst, entry)
        self.assertIsNone(why)
        self.assertIn("selects run_command", fails[0])

    def test_hook_command_agy_fails_when_no_hook_selects_the_edit_tools(self):
        self.use_real_guard()
        self.run_install()
        entry = self.agy_doc()["tagteam"]
        for matcher in ("run_command|invoke_subagent|define_subagent|run_workflow|swarm",  # the matcher before edits were checked
                        "run_command|write_file"):  # one of the two edit tools is not enough
            entry["PreToolUse"][0]["matcher"] = matcher
            fails, why = install.hook_command_agy(self.dst, entry)
            self.assertIsNone(why)
            self.assertEqual(len(fails), 1, (matcher, fails))
            self.assertIn("selects write_file/edit_file, so agy would not check edits", fails[0])
        entry["PreToolUse"][0]["matcher"] = "run_command|write_file|edit_file"
        self.assertEqual(install.hook_command_agy(self.dst, entry), ([], None))

    def test_update_moves_an_install_with_the_old_agy_matcher_to_the_edit_checking_one(self):
        self.use_real_guard()
        self.run_install()
        doc = self.agy_doc()
        old = "run_command|invoke_subagent|define_subagent|run_workflow|swarm"
        self.assertEqual(doc["tagteam"]["PreToolUse"][0]["matcher"], old + "|write_file|edit_file")
        doc["tagteam"]["PreToolUse"][0]["matcher"] = old
        doc["herdr"] = {"SessionStart": [{"type": "command", "command": "herdr"}]}  # someone else's key stays
        self.write_agy(doc)
        code, out, _ = self.agy_check()
        self.assertEqual(code, 1)
        self.assertIn('"tagteam" differs from the template', out)
        self.assertIn("--update", out)
        code, out = self.run_install("--update")
        self.assertRegex(out, r"updated\s+\.agents/hooks\.json")
        after = self.agy_doc()
        self.assertTrue(install.matcher_hits(after["tagteam"]["PreToolUse"][0]["matcher"], "edit_file"))
        self.assertEqual(after["herdr"], doc["herdr"])
        code, out, _ = self.agy_check()
        self.assertEqual(code, 0, out)
        self.assertNotIn("differs from the template", out)

    def test_check_agy_reports_malformed_hook_data_as_static_failures(self):
        self.use_real_guard()
        self.run_install()
        good = self.agy_doc()["tagteam"]
        bad = {
            "PreToolUse is a number": lambda e: e.update(PreToolUse=5),
            "PreToolUse is missing": lambda e: e.pop("PreToolUse"),
            "a matcher that is not a string": lambda e: e["PreToolUse"][0].update(matcher=5),
            "a group without hooks": lambda e: e["PreToolUse"][0].pop("hooks"),
            "an invalid type": lambda e: e["PreToolUse"][0]["hooks"][0].update(type="shell"),
            "a command that is not a string": lambda e: e["PreToolUse"][0]["hooks"][0].update(command=7),
            "a timeout of zero": lambda e: e["PreToolUse"][0]["hooks"][0].update(timeout=0),
            "SessionStart is a string": lambda e: e.update(SessionStart="x"),
            "a hook that is not an object": lambda e: e["PreInvocation"].append("x"),
            "a NUL in a command": lambda e: e["SessionStart"][0].update(command="py\x00thon x"),
        }
        for label, mutate in bad.items():
            entry = copy.deepcopy(good)
            mutate(entry)
            self.write_agy({"tagteam": entry})
            code, out, err = self.agy_check("--live", TAGTEAM_CLI_GOOGLE=json.dumps([sys.executable, "-c", "raise SystemExit(5)"]))
            self.assertEqual(code, 1, label)
            self.assertNotIn("Traceback", err, label)
            self.assertIn("static: FAILED", out, label)
            self.assertIn("hook commands (agy): unverified (", out, label)
            # without a template to compare with, the format check alone must still stop it
            (self.src / "harness/agy/hooks.json").rename(self.src / "harness/agy/hooks.json.off")
            try:
                code, out, err = self.agy_check()
            finally:
                (self.src / "harness/agy/hooks.json.off").rename(self.src / "harness/agy/hooks.json")
            self.assertEqual(code, 1, label)
            self.assertNotIn("Traceback", err, label)
        self.write_agy({"tagteam": ["x"]})
        self.assertEqual(self.agy_check()[0], 1)  # an entry that is not an object

    def test_a_later_negation_does_not_leave_the_hooks_file_unignored(self):
        self.git_init(self.dst)
        (self.dst / ".gitignore").write_text("node_modules\n.agents/hooks.json\n!.agents/hooks.json\n", encoding="utf-8")
        self.run_install()
        lines = (self.dst / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[-1], ".agents/hooks.json")
        self.assertEqual(subprocess.run(["git", "-C", str(self.dst), "check-ignore", "-q", ".agents/hooks.json"]).returncode, 0)
        before = (self.dst / ".gitignore").read_text(encoding="utf-8")
        self.run_install("--update")
        self.assertEqual((self.dst / ".gitignore").read_text(encoding="utf-8"), before)  # once is enough

    def test_the_ignore_repair_leaves_tracked_files_alone_and_reports_a_rule_it_cannot_beat(self):
        self.git_init(self.dst)
        # a rule of higher precedence in a deeper .gitignore: appending to the root file cannot help
        self.agy_path().parent.mkdir()
        (self.agy_path().parent / ".gitignore").write_text("!hooks.json\n", encoding="utf-8")
        for _ in range(2):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.run_install("--update")
            self.assertIn("git still does not ignore .agents/hooks.json", err.getvalue())
            rules = (self.dst / ".gitignore").read_text(encoding="utf-8").splitlines()
            self.assertEqual(rules.count(".agents/hooks.json"), 1, rules)  # never appended again
        (self.agy_path().parent / ".gitignore").unlink()
        # a tracked file reads as "not ignored" too: the repair does not touch .gitignore for it
        (self.dst / ".gitignore").write_text("node_modules\n!.agents/hooks.json\n", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.run_install("--update")  # untracked and negated: repaired
        self.assertEqual(subprocess.run(["git", "-C", str(self.dst), "check-ignore", "-q", ".agents/hooks.json"]).returncode, 0)
        subprocess.run(["git", "-C", str(self.dst), "add", "-f", ".agents/hooks.json"], check=True, capture_output=True)
        before = (self.dst / ".gitignore").read_bytes()
        with contextlib.redirect_stderr(io.StringIO()):
            self.run_install("--update")
        self.assertEqual((self.dst / ".gitignore").read_bytes(), before)

    def test_check_agy_warns_when_the_hooks_file_is_not_ignored(self):
        self.use_real_guard()
        self.run_install()
        self.git_init(self.dst)
        (self.dst / ".gitignore").write_text("node_modules\n", encoding="utf-8")
        code, out, _ = self.agy_check()
        self.assertEqual(code, 0, out)
        self.assertIn("WARN     .agents/hooks.json is not git-ignored", out)

    # ---- agy --live ----------------------------------------------------------------------------

    MODELS_FOR_LIVE = {"vendors": {"google": {"cli": "agy", "model_arg": "{model}-{effort}"}},
                       "models": {"gemini-3.8-flash": {"vendor": "google"}, "gemini-4-hydrogen": {"vendor": "google"}},
                       "defaults": {"google": {"C": ["gemini-3.8-flash:low", "gemini-4-hydrogen:low"]}}}

    def live_agy(self, body, models=None):
        """--check --host agy --live with a stand-in agy CLI. `body` is the Python it runs (after `state` is defined)."""
        self.use_real_guard()
        self.run_install()
        (self.dst / ".claude/tagteam/models.json").write_text(json.dumps(models or self.MODELS_FOR_LIVE), encoding="utf-8")
        state, env = self.live_env()
        script = self.dst.parent / "agycli.py"
        script.write_text("import json, os, sys, time\nstate = os.environ['TAGTEAM_STATE_DIR']\n"
                          "def record(name, role='worker', host='agy', ts=0):\n"
                          "    os.makedirs(os.path.join(state, 'sessions'), exist_ok=True)\n"
                          "    open(os.path.join(state, 'sessions', name), 'w').write(json.dumps({'role': role, 'host': host, 'ts': int(time.time()) + ts}))\n"
                          + body, encoding="utf-8")
        env["TAGTEAM_CLI_GOOGLE"] = json.dumps([sys.executable, str(script)])
        code, out, _ = self.agy_check("--live", **env)
        return code, out, state

    def test_live_agy_accepts_the_only_new_agy_record(self):
        code, out, state = self.live_agy(
            "open(os.path.join(state, 'argv.txt'), 'w').write(json.dumps(sys.argv[1:]))\n"
            "open(os.path.join(state, 'env.txt'), 'w').write(json.dumps({k: os.environ.get(k) for k in "
            "('HARNESS_DELEGATE_RUN', 'CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'ANTIGRAVITY_CONVERSATION_ID')}))\n"
            "record('some-cid.json')\nprint('{\"response\": \"ok\"}')\n")
        self.assertEqual(code, 0, out)
        self.assertIn("live (agy): ok", out)
        argv = json.loads((state / "argv.txt").read_text(encoding="utf-8"))
        self.assertEqual(argv[0], "-p")
        self.assertTrue(argv[1].startswith("HARNESS ROLE: DELEGATE\n"), argv[1])
        self.assertEqual(argv[2:], ["--model", "gemini-3.8-flash-low", "--effort", "low", "--mode", "accept-edits",
                                    "--settings", '{"permissions":{"allow":[]}}', "--output-format", "json"])
        self.assertEqual(set(json.loads((state / "env.txt").read_text(encoding="utf-8")).values()), {None})

    def test_live_agy_env_is_cleaned_of_host_markers(self):
        with mock.patch.dict(os.environ, {"HARNESS_DELEGATE_RUN": "1", "CLAUDECODE": "1", "ANTIGRAVITY_CONVERSATION_ID": "c"}):
            code, out, state = self.live_agy(
                "open(os.path.join(state, 'env.txt'), 'w').write(json.dumps([k for k in os.environ if k in "
                "('HARNESS_DELEGATE_RUN', 'CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'ANTIGRAVITY_CONVERSATION_ID')]))\n"
                "record('c1.json')\n")
        self.assertEqual(json.loads((state / "env.txt").read_text(encoding="utf-8")), [])

    def test_live_agy_uses_the_printed_conversation_id_when_there_is_one(self):
        body = "record('other.json')\nrecord('cid-7.json')\nprint(json.dumps({'conversationId': 'cid-7', 'response': 'ok'}))\n"
        code, out, _ = self.live_agy(body)
        self.assertEqual(code, 0, out)  # two new agy records, but the printed id names ours
        self.assertIn("live (agy): ok", out)
        code, out, _ = self.live_agy("record('other.json')\nprint(json.dumps({'conversationId': 'cid-7'}))\n")
        self.assertEqual(code, 1, out)
        self.assertIn("live (agy): FAILED", out)

    def test_live_agy_ignores_records_that_existed_before_the_launch(self):
        self.use_real_guard()
        self.run_install()
        for label, body in (("agy wrote nothing and printed no id", "pass\n"),
                            ("agy printed the id of an old conversation", "print(json.dumps({'conversationId': 'old'}))\n")):
            state, env = self.live_env()
            (state / "sessions" / "old.json").write_text(
                json.dumps({"role": "worker", "host": "agy", "ts": int(time.time())}), encoding="utf-8")  # a second ago
            self.live_agy_with(body, state, env)
            code, out, _ = self.agy_check("--live", **env)
            self.assertEqual(code, 1, label)
            self.assertIn("live (agy): FAILED", out, label)
            self.assertNotIn("live (agy): ok", out, label)

    def live_agy_with(self, body, state, env):
        (self.dst / ".claude/tagteam/models.json").write_text(json.dumps(self.MODELS_FOR_LIVE), encoding="utf-8")
        script = self.dst.parent / "agycli2.py"
        script.write_text("import json\n" + body, encoding="utf-8")
        env["TAGTEAM_CLI_GOOGLE"] = json.dumps([sys.executable, str(script)])

    def test_live_agy_is_unverified_when_the_record_cannot_be_told_from_others(self):
        code, out, _ = self.live_agy("record('a.json')\nrecord('b.json')\n")
        self.assertEqual(code, 0, out)
        self.assertIn("live (agy): unverified (agy printed no conversation id and 2 new agy records", out)

    def test_live_agy_fails_without_a_worker_record_of_this_run(self):
        cases = {"no record": "pass\n", "an orchestrator record": "record('a.json', role='orchestrator')\n",
                 "a record of another host": "record('a.json', host='codex')\n", "an old record": "record('a.json', ts=-3600)\n",
                 "the CLI failed": "record('a.json')\nsys.exit(1)\n"}
        for label, body in cases.items():
            code, out, _ = self.live_agy(body)
            self.assertEqual(code, 1, label)
            self.assertIn("live (agy): FAILED", out, label)

    def test_live_agy_is_unverified_when_the_model_is_not_available_or_unknown(self):
        code, out, _ = self.live_agy("sys.stderr.write('Error: model gemini-3.8-flash-low is not available for this account\\n')\nsys.exit(1)\n")
        self.assertEqual(code, 0, out)
        self.assertIn("live (agy): unverified (this account cannot use gemini-3.8-flash-low", out)
        code, out, _ = self.live_agy("record('a.json')\n", models={"vendors": {}})
        self.assertEqual(code, 0, out)
        self.assertIn("live (agy): unverified (no google default model", out)

    def test_live_agy_model_is_googles_own_cheapest_default(self):
        """Without a google C cell the check takes the first default of the next grade, never another maker's model."""
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / ".claude" / "tagteam"
            cdir.mkdir(parents=True)
            models = {"vendors": {"google": {"model_arg": "{model}-{effort}"}},
                      "models": {"sample-pro": {"vendor": "google"},
                                 "other-maker@agy": {"vendor": "google", "maker": "claude", "cli_id": "other-maker"}},
                      "defaults": {"google": {"S": [], "C": ["other-maker@agy:medium"],
                                              "B": ["other-maker@agy:high", "sample-pro:medium"]}}}
            (cdir / "models.json").write_text(json.dumps(models), encoding="utf-8")
            self.assertEqual(install.agy_live_model(Path(tmp)), ("sample-pro-medium", "medium"))
            unknown = [("only another maker's model", {"defaults": {"google": {"C": ["other-maker@agy:medium"]}}}),
                       ("no registry", {"models": None}), ("a model the registry does not describe", {"models": {}}),
                       ("a record that is not an object", {"models": {"sample-pro": "unexpected"}}),
                       ("another vendor's model", {"models": {"sample-pro": {"vendor": "openai"}}}),
                       ("an entry without an effort", {"defaults": {"google": {"B": ["sample-pro", "sample-pro:", ":medium"]}}}),
                       ("no ladder", {"defaults": {"google": {}}}),
                       ("a ladder that is not a list", {"defaults": {"google": {"C": {"sample-pro:medium": True}}}}),
                       ("a malformed ladder before a good one",
                        {"defaults": {"google": {"C": [7], "B": ["sample-pro:medium"]}}}),
                       ("a malformed ladder after a good one",
                        {"defaults": {"google": {"C": ["sample-pro:low"], "B": [7]}}}),
                       ("a null ladder", {"defaults": {"google": {"C": None, "B": ["sample-pro:medium"]}}})]
            for label, change in unknown:
                data = {**models, **change}
                if data["models"] is None:
                    del data["models"]
                (cdir / "models.json").write_text(json.dumps(data), encoding="utf-8")
                self.assertIsNone(install.agy_live_model(Path(tmp)), label)

    def test_live_agy_without_the_cli_is_unverified(self):
        self.use_real_guard()
        self.run_install()
        real = shutil.which  # read before patching: install.shutil is this same module
        with mock.patch.object(install.shutil, "which", side_effect=lambda n, **k: None if n == "agy" else real(n, **k)):
            code, out, _ = self.agy_check("--live")
        self.assertIn("live (agy): unverified (the agy CLI was not found)", out)

    def fake_cli(self, name, writes=True, host="codex", role="worker", exit_code=0, ts_offset=0, session_name=None,
                 raw=None, print_id=True, record_host=None):
        """A stand-in CLI: records its argv and (like a trusted hook would) writes a role record."""
        script = self.dst.parent / (name + ".py")
        lines = ["import json, os, sys, time", "state = os.environ['TAGTEAM_STATE_DIR']",
                 "open(os.path.join(state, 'argv.txt'), 'w').write(' '.join(sys.argv[1:]))"]
        if host == "codex" and print_id:  # what codex exec --json prints first
            lines.append("print(json.dumps({'type': 'thread.started', 'thread_id': 'thread-under-test'}))")
        if writes:
            lines += ["name = %r or 'thread-under-test.json'" % session_name,
                      "if %r is None and '--session-id' in sys.argv:" % session_name,
                      "    name = sys.argv[sys.argv.index('--session-id') + 1] + '.json'",
                      "os.makedirs(os.path.join(state, 'sessions'), exist_ok=True)",
                      "rec = %r if %r is not None else json.dumps({'role': %r, 'host': %r, 'ts': int(time.time()) + %d})"
                      % (raw, raw, role, record_host or host, ts_offset),
                      "open(os.path.join(state, 'sessions', name), 'w').write(rec)"]
        lines.append("sys.exit(%d)" % exit_code)
        script.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return json.dumps([sys.executable, str(script)])

    def live_env(self):
        state = self.dst.parent / "live-state"
        (state / "sessions").mkdir(parents=True, exist_ok=True)
        for f in (state / "sessions").glob("*"):
            f.unlink()
        return state, {"TAGTEAM_STATE_DIR": str(state)}

    def live_codex(self, **cli):
        state, env = self.live_env()
        return self.codex_check("--live", TAGTEAM_CLI_OPENAI=self.fake_cli("codexcli", **cli), **env) + (state,)

    def test_live_check_accepts_the_record_of_its_own_run(self):
        self.use_real_guard()
        self.run_install()
        code, out, _, state = self.live_codex()
        self.assertEqual(code, 0, out)
        self.assertIn("live (codex): ok", out)
        argv = (state / "argv.txt").read_text(encoding="utf-8")
        self.assertTrue(argv.startswith("exec --json -s read-only"), argv)
        self.assertIn("HARNESS ROLE: DELEGATE", argv)  # the marker that makes the record a worker's
        state, env = self.live_env()
        with mock.patch.dict(os.environ, {"TAGTEAM_CLI_CLAUDE": self.fake_cli("claudecli", host="claude"), **env}):
            code, out, _ = self.run_main("--check", "--live")
        self.assertEqual(code, 0, out)
        self.assertIn("live (claude): ok", out)
        self.assertIn("-p", (state / "argv.txt").read_text(encoding="utf-8"))
        self.assertIn("--session-id", (state / "argv.txt").read_text(encoding="utf-8"))

    def test_live_check_rejects_everything_that_is_not_this_run(self):
        self.use_real_guard()
        self.run_install()
        cases = {
            "no record (hooks did not run)": dict(writes=False),
            "record of an ordinary session": dict(role="orchestrator"),
            "record of another host": dict(record_host="claude"),
            "record from before the run": dict(ts_offset=-3600),
            "record that is not JSON": dict(raw="not json"),
            "record that is not an object": dict(raw="[1]"),
            "the CLI failed": dict(exit_code=1),
        }
        for label, cli in cases.items():
            code, out, _, _ = self.live_codex(**cli)
            self.assertEqual(code, 1, label)
            self.assertIn("live (codex): FAILED", out, label)
        self.assertIn("trust them", self.live_codex(writes=False)[1])
        self.assertIn("exited 1", self.live_codex(exit_code=1)[1])

    def test_codex_live_reports_role_record_only_and_leaves_pretooluse_unverified(self):
        self.use_real_guard()
        self.run_install()
        code, out, _, _ = self.live_codex()
        self.assertEqual(code, 0, out)
        self.assertIn("live (codex): ok (UserPromptSubmit role recording only", out)
        self.assertIn("live PreToolUse protection (codex): unverified", out)

    def test_live_check_needs_the_record_of_the_reported_session_not_any_codex_record(self):
        self.use_real_guard()
        self.run_install()
        # an unrelated worker session (valid, recent, same host) writes its record meanwhile; ours never does
        code, out, _, _ = self.live_codex(session_name="unrelated-concurrent-worker.json")
        self.assertEqual(code, 1, out)
        self.assertIn("live (codex): FAILED", out)
        self.assertNotIn("live (codex): ok", out)
        # the CLI never reports its session id: nothing can be tied to this run, however valid the record looks
        code, out, _, _ = self.live_codex(print_id=False)
        self.assertEqual(code, 0, out)
        self.assertIn("live (codex): unverified (the session id was not found", out)
        self.assertNotIn("live (codex): ok", out)
        # the id is read from the thread.started event only
        self.assertEqual(install.codex_thread_id('noise\n{"type": "turn.started"}\n{"type": "thread.started", "thread_id": "abc-1"}\n'), "abc-1")
        for text in ("", "not json", '{"type": "thread.started"}', '{"type": "thread.started", "thread_id": 5}',
                     '{"type": "turn.started", "thread_id": "x"}', '[1]'):
            self.assertIsNone(install.codex_thread_id(text), text)

    def test_live_check_ignores_records_that_existed_before(self):
        self.use_real_guard()
        self.run_install()
        state, env = self.live_env()
        (state / "sessions" / "live.json").write_text(
            json.dumps({"role": "worker", "host": "codex", "ts": int(time.time())}), encoding="utf-8")  # another session, just now
        code, out, _ = self.codex_check("--live", TAGTEAM_CLI_OPENAI=self.fake_cli("codexno", writes=False), **env)
        self.assertEqual(code, 1)
        self.assertIn("live (codex): FAILED", out)

    def test_live_claude_record_must_carry_the_session_id_it_was_given(self):
        self.run_install()
        state, env = self.live_env()
        with mock.patch.dict(os.environ, {"TAGTEAM_CLI_CLAUDE": self.fake_cli("claudecli", host="claude", session_name="other.json"), **env}):
            code, out, _ = self.run_main("--check", "--live")
        self.assertEqual(code, 1)
        self.assertIn("live (claude): FAILED", out)

    def test_live_is_off_unless_asked(self):
        self.run_install()
        called = []
        with mock.patch.object(install, "live_check", lambda *a: called.append(a) or ("ok", "")):
            self.run_main("--check", "--host", "codex")
        self.assertEqual(called, [])

    def test_windows_elevated_sandbox_warning(self):
        self.use_real_guard()
        self.run_install()
        home = self.dst.parent / "codex-home"
        home.mkdir()
        cfg = home / "config.toml"
        cases = (('[windows]\nsandbox = "elevated"\n', True), ('windows.sandbox = "elevated"\n', True),
                 ('[windows]\nsandbox = "unelevated"\n', False), ('[other]\nsandbox = "elevated"\n', False), ("", False))
        for text, warns in cases:
            cfg.write_text(text, encoding="utf-8")
            with mock.patch.dict(os.environ, {"CODEX_HOME": str(home)}):
                with mock.patch.object(install, "is_windows", return_value=True):
                    code, out, _ = self.run_main("--check", "--host", "codex")
                    self.assertEqual(code, 0, out)
                    self.assertEqual("windows.sandbox is elevated" in out, warns, text)
                with mock.patch.object(install, "is_windows", return_value=False):
                    code, out, _ = self.run_main("--check", "--host", "codex")
                    self.assertNotIn("windows.sandbox is elevated", out)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(home / "none")}):
            self.assertIsNone(install.codex_windows_sandbox())

    def test_check_state_folder_problems(self):
        self.run_install()
        self.git_init(self.dst)
        with mock.patch.dict(os.environ, {"TAGTEAM_STATE_DIR": str(self.dst / ".git" / "tagteam")}):
            code, out, _ = self.run_main("--check")
        self.assertEqual(code, 1)
        self.assertIn("is inside .git", out)
        blocker = self.dst.parent / "blocker"
        blocker.write_text("x", encoding="utf-8")
        with mock.patch.dict(os.environ, {"TAGTEAM_STATE_DIR": str(blocker / "state")}):
            code, out, _ = self.run_main("--check")
        self.assertEqual(code, 1)
        self.assertIn("not writable", out)
        (self.dst / ".gitignore").write_text("node_modules\n", encoding="utf-8")
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 0, out)
        self.assertIn("does not ignore .tagteam/", out)


    def test_static_checks_call_no_file_creating_operation(self):
        import builtins
        import pathlib
        import shutil as shutil_mod
        self.use_real_guard()
        self.run_install()
        real_open = builtins.open

        def guarded_open(file, mode="r", *a, **k):
            if set(mode) & set("wax+"):
                raise AssertionError(f"static check opened {file!r} for writing")
            return real_open(file, mode, *a, **k)

        def boom(name):
            def f(*a, **k):
                raise AssertionError(f"static check called {name}")
            return f
        patches = [mock.patch.object(builtins, "open", guarded_open)]
        for obj, attr in ((tempfile, "mkstemp"), (tempfile, "mkdtemp"), (tempfile, "NamedTemporaryFile"), (os, "makedirs"),
                          (os, "mkdir"), (shutil_mod, "copy2"), (shutil_mod, "copyfile"), (pathlib.Path, "mkdir"),
                          (pathlib.Path, "write_text"), (pathlib.Path, "write_bytes"), (pathlib.Path, "touch")):
            patches.append(mock.patch.object(obj, attr, boom(f"{obj.__name__}.{attr}")))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        notes = []
        for host in ("claude", "codex", "agy"):
            with contextlib.redirect_stdout(io.StringIO()):
                errors, warnings, n = install.static_checks(self.dst, self.src, host)
            notes += n
            self.assertEqual([e for e in errors if "static check" in e], [], host)
        self.assertTrue(any("writability unverified" in n for n in notes), notes)

    def test_state_access_problem_reads_flags_only(self):
        blocker = self.dst.parent / "blocker"
        blocker.write_text("x", encoding="utf-8")
        self.assertIn("is not a folder", install.state_access_problem(blocker / "state"))
        self.assertIsNone(install.state_access_problem(self.dst / "does" / "not" / "exist"))
        self.assertFalse((self.dst / "does").exists())
        with mock.patch.object(install.os, "access", return_value=False):
            self.assertIn("no write permission", install.state_access_problem(self.dst))

    def test_check_codex_creates_nothing_not_even_bytecode(self):
        self.use_real_guard()
        self.run_install()
        os.environ.pop("PYTHONDONTWRITEBYTECODE", None)  # the parent allows bytecode; restored by the setUp patch
        before = self.tree(self.dst)
        code, out, _ = self.codex_check()
        self.assertEqual(code, 0, out)
        self.assertIn("handler (codex): ok", out)
        self.assertEqual(self.tree(self.dst), before)
        self.assertEqual([t for t in self.tree(self.dst) if "__pycache__" in t], [])
        self.assertFalse((self.dst / ".tagteam").exists())

    def tree(self, root):
        return sorted(p.relative_to(root).as_posix() for p in Path(root).rglob("*") if ".git" not in p.relative_to(root).parts)

    def test_install_and_check_leave_no_bytecode_in_the_project(self):
        self.src = build_source(self.src.parent / "src2", guard="import state\n" + STUB)  # a guard that imports state.py
        os.environ.pop("PYTHONDONTWRITEBYTECODE", None)  # restored by the setUp patch
        self.git_init(self.dst)
        self.write_old("exhausted.json", "old")
        self.run_install()
        self.assertEqual([t for t in self.tree(self.dst) if "__pycache__" in t], [])
        before = self.tree(self.dst)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(install.main([str(self.dst), "--check"]), 0, out.getvalue())
        self.assertEqual(self.tree(self.dst), before)

    def make_super(self):
        """A superproject with the target as its submodule `libs/sub` (local paths only)."""
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@example.invalid", GIT_CONFIG_COUNT="1",
                   GIT_CONFIG_KEY_0="protocol.file.allow", GIT_CONFIG_VALUE_0="always")

        def git(cwd, *args):
            subprocess.run(["git", "-C", str(cwd)] + list(args), check=True, capture_output=True, env=env)
        base = self.dst.parent
        sub, sup = base / "subsrc", base / "sup"
        for d in (sub, sup):
            d.mkdir()
            git(d, "init", "-q")
            git(d, "commit", "-q", "--allow-empty", "-m", "i")
        git(sup, "submodule", "add", "-q", str(sub), "libs/sub")
        git(sup, "commit", "-q", "-m", "sm")
        return sup, sup / "libs" / "sub", git

    def test_state_ignore_rule_goes_to_the_checkout_that_holds_the_state_folder(self):
        sup, sub, git = self.make_super()
        wt = self.dst.parent / "subwt"
        git(sub, "worktree", "add", "-q", str(wt), "-b", "w")
        main = self.dst.parent / "main"
        main.mkdir()
        git(main, "init", "-q")
        git(main, "commit", "-q", "--allow-empty", "-m", "i")
        mainwt = self.dst.parent / "mainwt"
        git(main, "worktree", "add", "-q", str(mainwt), "-b", "w2")
        for target, root in ((sub, sup), (wt, sup), (mainwt, main)):
            code, out = self.run_install_into(target)
            self.assertEqual(code, 0, out)
            root_lines = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
            self.assertEqual(root_lines.count(".tagteam/"), 1, target)
            own = (target / ".gitignore").read_text(encoding="utf-8").splitlines()
            self.assertIn(".claude/tagteam/models.local.json", own)
            self.assertNotIn(".tagteam/", own, target)  # nothing is created in the target itself
            self.run_install_into(target)  # again: no duplicate rule
            self.assertEqual((root / ".gitignore").read_text(encoding="utf-8").splitlines().count(".tagteam/"), 1)

    def run_install_into(self, target):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = install.main([str(target), "--source", str(self.src), "--yes"])
        return code, out.getvalue()

    def test_check_warns_about_an_old_state_folder_and_stops_after_update(self):
        self.run_install()
        self.git_init(self.dst)
        self.write_old("exhausted.json", "old")
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 0, out)
        self.assertIn("old state folder", out)
        self.run_install("--update")
        self.assertNotIn("old state folder", self.run_main("--check")[1])

    def test_check_fails_when_the_skill_copies_differ_or_one_is_missing(self):
        self.run_install()
        (self.dst / ".agents/skills/s1/SKILL.md").write_text("changed", encoding="utf-8")
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 1)
        self.assertIn("differ", out)
        self.run_install("--update")
        self.assertEqual(self.run_main("--check")[0], 0)
        shutil.rmtree(self.dst / ".agents/skills")
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 1)
        self.assertIn("missing", out)

    def test_codex_hooks_absolute_path(self):
        self.run_install()
        raw = (self.dst / ".codex/hooks.json").read_text(encoding="utf-8")
        h = json.loads(raw)["hooks"]["PreToolUse"][0]["hooks"][0]
        guard = (self.dst / ".claude/tagteam/role_guard.py").resolve().as_posix()
        self.assertEqual(h["command"], f'python3 "{guard}" PreToolUse --host codex')
        self.assertEqual(h["commandWindows"], f'python "{guard}" PreToolUse --host codex')

    def test_update_preserves_local_state(self):
        self.run_install()
        (self.dst / "AGENTS.md").write_text(
            "# old head\n\n## Project policy\n\nMY POLICY\n", encoding="utf-8")
        (self.dst / ".claude/tagteam/models.local.json").write_text('{"mine": 1, "available": {"google": {"ids": ["g"]}}}', encoding="utf-8")
        (self.dst / ".codex/hooks.json").write_text('{"trusted": true}', encoding="utf-8")
        (self.dst / ".claude/settings.json").write_text(json.dumps(
            {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "./mine.sh"}]}]}, "permissions": {"allow": ["x"]},
             "subagentPromptCacheTtl": "5m"}),
            encoding="utf-8")
        code, out = self.run_install("--update")
        self.assertEqual(code, 0)
        agents = (self.dst / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("intro v2", agents)
        self.assertIn("MY POLICY", agents)
        self.assertNotIn("template placeholder", agents)
        self.assertNotIn("old head", agents)
        self.assertEqual((self.dst / ".claude/tagteam/models.local.json").read_text(), '{"mine": 1, "available": {"google": {"ids": ["g"]}}}')
        self.assertEqual((self.dst / ".codex/hooks.json").read_text(), '{"trusted": true}')
        self.assertIn("kept", out)
        s = json.loads((self.dst / ".claude/settings.json").read_text(encoding="utf-8"))
        self.assertEqual(s["hooks"]["Stop"], [{"hooks": [{"type": "command", "command": "./mine.sh"}]}])  # the project's own hook stays
        self.assertEqual(list(s["hooks"]), ["Stop", "SessionStart", "UserPromptSubmit", "PreToolUse"])
        self.assertEqual(s["subagentPromptCacheTtl"], "5m")  # the project's value stays
        self.assertEqual(s["permissions"], {"allow": ["x"]})

    def test_existing_agents_md_without_policy_marker_is_kept_under_policy(self):
        (self.dst / "AGENTS.md").write_text("# My rules\n\nDo X.\nDo Y.\n", encoding="utf-8")
        code, out = self.run_install()
        self.assertEqual(code, 0)
        agents = (self.dst / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("intro v2", agents)
        self.assertNotIn("template placeholder", agents)
        self.assertEqual(agents.count("## Project policy"), 1)
        self.assertGreater(agents.index("# My rules"), agents.index("## Project policy"))
        self.assertIn("Do X.\nDo Y.\n", agents)
        self.assertIn("kept (moved under Project policy)", out)
        again = self.run_install("--update")[1]  # now the marker exists: no second move
        self.assertEqual((self.dst / "AGENTS.md").read_text(encoding="utf-8"), agents)
        self.assertNotIn("moved under Project policy", again)

    def test_claude_md_handling(self):
        (self.dst / "CLAUDE.md").write_text("# mine", encoding="utf-8")
        self.run_install()
        text = (self.dst / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# mine"))
        self.assertIn("@AGENTS.md", text.splitlines())
        self.run_install("--update")
        self.assertEqual((self.dst / "CLAUDE.md").read_text(encoding="utf-8"), text)

    def test_claude_md_with_import_untouched(self):
        (self.dst / "CLAUDE.md").write_text("@AGENTS.md\nextra\n", encoding="utf-8")
        self.run_install()
        self.assertEqual((self.dst / "CLAUDE.md").read_text(encoding="utf-8"), "@AGENTS.md\nextra\n")

    def test_gitignore_lists_local_files_and_the_state_folder_in_every_project(self):
        local = [".claude/tagteam/models.local.json", ".claude/tagteam/bench.local.json", ".claude/tagteam/install.local.json",
                 ".codex/hooks.json", ".agents/hooks.json"]
        self.run_install()
        text = (self.dst / ".gitignore").read_text(encoding="utf-8")
        for line in local + [".tagteam/"]:
            self.assertIn(line, text.splitlines())
        self.run_install("--update")
        self.assertEqual((self.dst / ".gitignore").read_text(encoding="utf-8"), text)
        git_dst = self.dst.parent / "gitproj"  # a git project ignores .tagteam/ too (state is no longer inside .git)
        (git_dst / ".git").mkdir(parents=True)
        (git_dst / ".gitignore").write_text("node_modules\n.claude/tagteam/models.local.json", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            install.main([str(git_dst), "--source", str(self.src), "--yes"])
        lines = (git_dst / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, ["node_modules", *local, ".tagteam/"])

    def test_install_never_writes_bench_with_a_key_and_update_removes_existing_file(self):
        os.environ["TAGTEAM_AA_API_KEY"] = "k-123"
        code, out = self.run_install()
        self.assertEqual(code, 0)
        self.assertFalse(self.bench.exists() or self.calls.exists())
        self.bench.write_text('{"models":{"legacy":[]}}', encoding="utf-8")
        override = self.bench.with_name("models.override.json")
        override.write_text('{"schema":1}', encoding="utf-8")
        code, out = self.run_install("--update")
        self.assertEqual(code, 0, out)
        self.assertIn("removed  .claude/tagteam/bench.local.json", out)
        self.assertFalse(self.bench.exists() or self.calls.exists())
        self.assertEqual(override.read_text(encoding="utf-8"), '{"schema":1}')

    def test_available_written_once(self):
        code, out = self.run_install()
        self.assertEqual(code, 0)
        avail_log = self.dst / ".claude/tagteam/avail.log"
        self.assertEqual(avail_log.read_text().splitlines(), ["--write-available --timeout 30"])
        local = json.loads((self.dst / ".claude/tagteam/models.local.json").read_text(encoding="utf-8"))
        self.assertEqual(local["available"], {"openai": {"ids": ["m1"]}})
        self.assertEqual(local["models"], {})  # other keys kept
        self.assertNotIn("plans", local)  # the installer writes no plans
        self.assertIn("available model lists written", out)
        self.run_install("--update")  # lists exist: not asked again
        self.assertEqual(len(avail_log.read_text().splitlines()), 1)

    def test_available_retried_for_missing_vendor(self):
        self.run_install()
        avail_log = self.dst / ".claude/tagteam/avail.log"
        (self.src / "harness/tagteam/models.json").write_text(json.dumps(
            {"vendors": {"openai": {}, "claude": {}}}), encoding="utf-8")
        self.run_install("--update")  # claude has no list yet: asked again
        self.assertEqual(len(avail_log.read_text().splitlines()), 2)

    def test_available_asked_again_when_the_claude_list_names_an_unregistered_model(self):
        self.run_install()
        avail_log = self.dst / ".claude/tagteam/avail.log"
        local = self.dst / ".claude/tagteam/models.local.json"
        (self.src / "harness/tagteam/models.json").write_text(json.dumps(
            {"vendors": {"openai": {}, "claude": {}}, "models": {"claude-x-2": {}, "m2": {}}}), encoding="utf-8")

        def runs_after_update(claude_ids, plans=None):
            data = {"available": {"openai": {"ids": ["m1"]}, "claude": {"ids": claude_ids}}, "plans": plans or {}}
            local.write_text(json.dumps(data), encoding="utf-8")
            before = len(avail_log.read_text().splitlines())
            self.assertEqual(self.run_install("--update")[0], 0)
            return len(avail_log.read_text().splitlines()) - before

        self.assertEqual(runs_after_update(["claude-x-1"]), 1)  # superseded by the update: the new model would stay hidden
        self.assertEqual(runs_after_update(["claude-x-2"]), 0)  # openai's unregistered m1 is the CLI's own list: no reason
        self.assertEqual(runs_after_update([]), 0)
        self.assertEqual(runs_after_update(["claude-x-1"], {"claude": "none"}), 0)
        self.assertEqual(runs_after_update(None), 1)  # a malformed list counts as none
        self.assertEqual(runs_after_update(["claude-x-1"], {"claude": "none", "openai": "none"}), 0)
        self.assertEqual(runs_after_update(["claude-x-1"], ["none"]), 0)  # malformed plans: no crash, nothing asked

    def test_bench_not_written_without_key(self):
        self.run_install()
        self.assertFalse(self.bench.exists() or self.calls.exists())

    def test_failed_router_install_preserves_bench_until_retry(self):
        self.run_install()
        self.bench.write_text("legacy", encoding="utf-8")
        router = self.src / "harness/tagteam/route.py"
        replacement = router.read_bytes()
        router.write_text("# old router", encoding="utf-8")
        code, out = self.run_install("--update")
        self.assertEqual(code, 0)
        self.assertIn("replacement router is not installed", out)
        self.assertEqual(self.bench.read_text(encoding="utf-8"), "legacy")
        router.write_bytes(replacement)
        self.assertEqual(self.run_install("--update")[0], 0)
        self.assertFalse(self.bench.exists())

    def test_bench_removal_error_reports_path_and_update_retries(self):
        self.run_install()
        self.bench.write_text("legacy", encoding="utf-8")
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.resolve() == self.bench.resolve():
                raise PermissionError("benchmark is open")
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", unlink):
            code, out = self.run_install("--update")
        self.assertEqual(code, 0)
        self.assertIn(str(self.bench.resolve()), out)
        self.assertIn("benchmark is open", out)
        self.assertTrue(self.bench.exists())
        self.assertEqual(self.run_install("--update")[0], 0)
        self.assertFalse(self.bench.exists())

    def test_absent_bench_under_linked_directory_needs_no_cleanup(self):
        rep = install.Report()
        with mock.patch.object(install, "linked_path", side_effect=AssertionError("absent path should not be checked")):
            install.retire_bench(rep, self.dst, self.src)
        self.assertEqual(rep.notes, [])
        self.assertEqual(rep.items, [])

    def test_dangling_bench_link_is_preserved_and_reported(self):
        self.bench.parent.mkdir(parents=True)
        try:
            self.bench.symlink_to(self.dst / "missing-bench")
        except OSError as exc:
            if os.name != "nt":
                raise
            self.skipTest(f"cannot create a symlink: {exc}")
        rep = install.Report()
        install.retire_bench(rep, self.dst, self.src)
        self.assertTrue(self.bench.is_symlink())
        self.assertIn("path is linked", rep.notes[0])

    def test_retirement_recognizes_pre_move_skill_revisions(self):
        blobs = {"b03aa530394a2054cff36e4275f4a282a992aebc", "8ab682382688fbead0014c8ea7b6b816cfe791b5",
                 "8127d535b6a7bf46fee32a9598312e3e9cdce1bb", "aa573158772dc5a9961d3af61d4e88686886130d"}
        self.assertTrue(blobs <= install.RETIRED_SKILL_BLOBS)

    def test_retired_skill_removes_only_managed_copies(self):
        self.run_install()
        data = b"historic managed skill\n"
        digest = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        claude = self.dst / ".claude/skills/model-update/SKILL.md"
        codex = self.dst / ".agents/skills/model-update/SKILL.md"
        for path, content in ((claude, data.replace(b"\n", b"\r\n")), (codex, data + b"user edit\n")):
            path.parent.mkdir()
            path.write_bytes(content)
        with mock.patch.object(install, "RETIRED_SKILL_BLOBS", {digest}):
            self.assertEqual(dict(install.retired_skills(self.dst.resolve())),
                             {claude.parent.resolve(): True, codex.parent.resolve(): False})
            self.assertEqual(install.skill_copy_errors(self.dst.resolve()), [])
            code, out = self.run_install("--update")
        self.assertEqual(code, 0)
        self.assertFalse(claude.parent.exists())
        self.assertEqual(codex.read_bytes(), data + b"user edit\n")
        self.assertIn(str(codex.parent.resolve()), out)

    def test_linked_retired_skill_is_preserved(self):
        self.run_install()
        other = self.dst.parent / "custom-skill"
        other.mkdir()
        data = b"historic managed skill\n"
        (other / "SKILL.md").write_bytes(data)
        path = self.dst / ".agents/skills/model-update"
        if os.name == "nt":
            done = subprocess.run(["cmd", "/c", "mklink", "/J", str(path), str(other)], capture_output=True)
            if done.returncode:
                self.skipTest("cannot create a junction")
        else:
            path.symlink_to(other, target_is_directory=True)
        marker = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        with mock.patch.object(install, "RETIRED_SKILL_BLOBS", {marker}):
            self.assertEqual(dict(install.retired_skills(self.dst)), {path: False})
            code, out = self.run_install("--update")
        self.assertEqual(code, 0)
        self.assertIn(str(path), out)
        self.assertEqual((other / "SKILL.md").read_bytes(), data)
        self.assertTrue(path.is_dir())

    def test_check_and_dry_run_do_not_fetch_or_need_the_file(self):
        self.run_install()
        os.environ["TAGTEAM_AA_API_KEY"] = "k-123"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(install.main([str(self.dst), "--check"]), 0)
            self.assertEqual(install.main([str(self.dst), "--source", str(self.src), "--schedule", "--dry-run"],
                                          runner=lambda argv, input_text=None: (1, "no crontab"), plat="linux"), 0)
        self.assertFalse(self.bench.exists() or self.calls.exists())

    def test_check_passes_with_stub(self):
        self.run_install()
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 0, out)

    def use_real_hooks(self):
        self.use_real_guard()
        shutil.copy(REAL_SETTINGS, self.src / "harness/claude/settings.json")

    def test_check_runs_the_installed_hook_commands_as_written(self):
        self.use_real_hooks()
        self.run_install()
        if not install.hook_shell():
            self.skipTest("no sh / Git Bash")
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 0, out)
        self.assertIn("hook commands (claude): ok", out)
        # the wiring in the template's settings.json is what is tested: a guard that allows everything fails it
        (self.dst / ".claude/tagteam/role_guard.py").write_text(ALLOW_ALL, encoding="utf-8")
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 1)
        self.assertIn("hook commands (claude): FAILED", out)
        self.assertIn("hook command 'PreToolUse worker git commit': expected exit 2, got 0", out)

    def test_check_fails_when_a_hook_command_does_not_trim_the_session_env_file(self):
        self.use_real_hooks()
        self.run_install()
        if not install.hook_shell():
            self.skipTest("no sh / Git Bash")
        real = self.dst.parent / "real-config"  # stands for the user's own config folder: the check must not touch it
        mine = [real / "session-env" / sid / "x.sh" for sid in ("hook-smoke", "smoke-orch", "smoke-worker")]
        for path in mine:
            path.parent.mkdir(parents=True)
            path.write_bytes(install.ENV_FILE_LINES * 25)
        module = self.dst / install.SESSION_ENV_REL
        self.assertTrue(module.is_file())
        line = "hook command '%s': a session env file full of duplicate lines was not trimmed%s; run install.py --update"
        events = ("SessionStart", "UserPromptSubmit")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(real)}):
            code, out, _ = self.run_main("--check")
            self.assertEqual(code, 0, out)
            module.write_text("def trim_session(session_id, warn=False):\n    return []\n", encoding="utf-8")
            self.assertEqual(install.hook_command_test(self.dst), ([line % (event, "") for event in events], None))
            module.unlink()  # a project installed before the module existed
            code, out, _ = self.run_main("--check")
            self.assertEqual(code, 1, out)
            self.assertIn("hook commands (claude): FAILED", out)
            for event in events:
                self.assertIn(line % (event, f" ({install.SESSION_ENV_REL} is missing)"), out)
            self.run_install("--update")
            self.assertEqual(module.read_text(encoding="utf-8"), REAL_SESSION_ENV.read_text(encoding="utf-8"))
            code, out, _ = self.run_main("--check")
            self.assertEqual(code, 0, out)
        for path in mine:
            self.assertEqual(path.read_bytes(), install.ENV_FILE_LINES * 25)

    def test_check_reports_a_hook_command_whose_interpreter_is_not_on_path(self):
        # MAC4: an old settings.json calls a bare `python`. The shell cannot find it (127), the host reads that as
        # 'no objection', and the sys.executable smoke test never sees it.
        self.use_real_hooks()
        self.run_install()
        if not install.hook_shell():
            self.skipTest("no sh / Git Bash")
        path = self.dst / ".claude/settings.json"
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
        for groups in data["hooks"].values():
            for g in groups:
                for h in g["hooks"]:
                    h["command"] = 'python9.99 "${CLAUDE_PROJECT_DIR}/.claude/tagteam/role_guard.py" ' \
                                   + h["command"].rsplit(" ", 1)[1]
        path.write_text(json.dumps(data), encoding="utf-8")
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 1, out)
        self.assertIn("hook commands (claude): FAILED", out)
        self.assertIn("hook command 'PreToolUse worker git commit': expected exit 2, got 127", out)
        self.assertIn("python3/python was not found", out)

    def edit_settings(self, fn):
        path = self.dst / ".claude/settings.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        fn(data)
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_check_fails_when_the_pretooluse_matcher_does_not_select_bash(self):
        # Claude Code calls the hook only for tools the matcher selects: a Read-only matcher guards nothing
        self.use_real_hooks()
        self.run_install()
        if not install.hook_shell():
            self.skipTest("no sh / Git Bash")
        self.edit_settings(lambda d: d["hooks"]["PreToolUse"][0].update(matcher="Read"))
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 1, out)
        self.assertIn("hook commands (claude): FAILED", out)
        self.assertIn("no tagteam hook selects Bash (matchers: 'Read')", out)
        for matcher, hits in (("Bash", True), ("Edit|Bash", True), (None, True), ("*", True), ("", True), ("Bas", False),
                              ("Bash2", False), ("(", False)):
            self.assertEqual(install.matcher_hits(matcher, "Bash"), hits, matcher)
        self.edit_settings(lambda d: d["hooks"]["PreToolUse"][0].update(matcher="Edit|Bash"))
        self.assertIn("hook commands (claude): ok", self.run_main("--check")[1])  # (still drift from the template: exit 1)

    def test_check_tests_every_split_tagteam_group_and_reports_the_split_as_drift(self):
        self.use_real_hooks()
        self.run_install()
        if not install.hook_shell():
            self.skipTest("no sh / Git Bash")

        def split(d):
            group = d["hooks"]["PreToolUse"][0]
            other = copy.deepcopy(group)
            group["matcher"], other["matcher"] = "Bash", "Edit|Write"
            d["hooks"]["PreToolUse"].append(other)
        self.edit_settings(split)
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 1, out)  # the handler test passes; the split is drift from the template
        self.assertIn("settings.json different: PreToolUse: matcher", out)
        self.assertIn("hook commands (claude): ok", out)
        self.assertEqual([m for m, _, _ in install.settings_guard_hooks(self.dst, "PreToolUse")], ["Bash", "Edit|Write"])
        # the Bash group is the one that counts: without it nothing guards shell commands
        self.edit_settings(lambda d: d["hooks"]["PreToolUse"][0].update(matcher="Read"))
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 1)
        self.assertIn("no tagteam hook selects Bash (matchers: 'Read', 'Edit|Write')", out)

    def test_check_runs_the_hooks_in_the_project_wherever_it_is_started_from(self):
        # a hook with a relative path works only from the project folder, which is where Claude Code runs it
        self.use_real_hooks()
        self.run_install()
        if not install.hook_shell():
            self.skipTest("no sh / Git Bash")
        py = Path(sys.executable).as_posix()

        def relative(d):
            for event, groups in d["hooks"].items():
                for g in groups:
                    for h in g["hooks"]:
                        h["command"] = f'"{py}" .claude/tagteam/role_guard.py {event}'
        self.edit_settings(relative)
        elsewhere = self.dst.parent / "elsewhere"
        elsewhere.mkdir()
        here = os.getcwd()
        os.chdir(elsewhere)
        try:
            code, out, _ = self.run_main("--check")
        finally:
            os.chdir(here)
        self.assertEqual(code, 1, out)  # these commands differ from the template (drift), but they run
        self.assertIn("hook commands (claude): ok", out)

    def test_check_runs_each_hook_within_its_own_timeout(self):
        self.use_real_hooks()
        self.run_install()
        if not install.hook_shell():
            self.skipTest("no sh / Git Bash")
        self.edit_settings(lambda d: d["hooks"]["PreToolUse"][0]["hooks"][0].update(timeout=7))
        seen = []
        real = install.run_bounded

        def spy(argv, input_text, env, timeout, cwd):
            seen.append(timeout)
            if timeout == 7:
                raise subprocess.TimeoutExpired(argv, 7)  # the shim is slower than the hook may be
            return real(argv, input_text, env, timeout, cwd)
        with mock.patch.object(install, "run_bounded", spy):
            fails, _ = install.hook_command_test(self.dst)
        self.assertEqual(seen.count(7), 2)  # both PreToolUse runs
        self.assertEqual(seen.count(10), 2)  # SessionStart and UserPromptSubmit keep the template's 10 seconds
        self.assertEqual(len(fails), 2)
        self.assertIn("no answer within the hook's timeout of 7s", fails[0])
        self.edit_settings(lambda d: d["hooks"]["PreToolUse"][0]["hooks"][0].pop("timeout"))
        self.assertEqual(install.settings_guard_hooks(self.dst, "PreToolUse")[0][1], install.HOOK_TIMEOUT_DEFAULT)

    def test_check_fails_when_no_python_name_is_on_path(self):
        self.use_real_hooks()
        self.run_install()
        shell = install.hook_shell()
        if not shell:
            self.skipTest("no sh / Git Bash")
        empty = self.dst.parent / "empty-path"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty), "CLAUDE_CODE_GIT_BASH_PATH": shell}):
            code, out, _ = self.run_main("--check")
        self.assertEqual(code, 1, out)
        self.assertIn("neither python3 nor python is on PATH", out)
        self.assertIn("python3/python was not found", out)
        self.assertIn("hook commands (claude): FAILED", out)

    def test_check_names_the_python_the_codex_hooks_call(self):
        self.use_real_guard()
        self.run_install()
        empty = self.dst.parent / "empty-path"
        empty.mkdir()
        name = "python" if install.is_windows() else "python3"
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            code, out, _ = self.run_main("--check", "--host", "codex")
        self.assertEqual(code, 1, out)
        self.assertIn(f"{name} is not on PATH: the Codex hooks call it", out)

    def test_check_does_not_stand_in_python_for_python3(self):
        self.run_install()
        only = self.dst.parent / "only-python"
        only.mkdir()
        fake = only / ("python.bat" if os.name == "nt" else "python")
        fake.write_text("x", encoding="utf-8")
        fake.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(only)}):
            self.assertEqual(install.interpreter_problems("claude")[0], [])  # one of the two names is enough for Claude
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                install.static_checks(self.dst, self.src, "claude")
        self.assertIn("found    python:", printed.getvalue())
        self.assertNotIn("found    python3", printed.getvalue())

    @unittest.skipIf(os.name == "nt", "the system PATH of an app started from the desktop is a macOS/Linux matter")
    def test_check_warns_when_python_is_only_on_the_shell_path(self):
        self.run_install()
        only = self.dst.parent / "shell-only"
        only.mkdir()
        fake = only / "python3"
        fake.write_text("x", encoding="utf-8")
        fake.chmod(0o755)
        real = shutil.which  # read before patching: install.shutil is this same module, so inside the patch it is the mock
        with mock.patch.dict(os.environ, {"PATH": str(only)}), mock.patch.object(install.shutil, "which") as w:
            w.side_effect = lambda n, path=None: None if path == install.SYSTEM_PATH else real(n, path=path)
            errors, warnings = install.interpreter_problems("claude")
        self.assertEqual(errors, [])
        self.assertTrue(any("found through your shell PATH only" in x for x in warnings), warnings)

    def test_check_fails_when_guard_allows_everything(self):
        self.run_install()
        (self.dst / ".claude/tagteam/role_guard.py").write_text(ALLOW_ALL, encoding="utf-8")
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 1)
        self.assertIn("ERROR", out)

    def test_check_fails_when_guard_missing(self):
        self.assertEqual(self.run_main("--check")[0], 1)

    def test_no_test_can_reach_the_real_scheduler(self):
        self.assertEqual(os.environ.get(install.SKIP_SCHEDULER_ENV), "1")  # what every subprocess of a test inherits
        with self.assertRaisesRegex(AssertionError, "real command runner forbidden"):
            install.run_cmd(["schtasks", "/Query"])
        self.assertIsNone(install.apply_model_check(self.dst, "windows", None))
        script = self.dst / "try-scheduler.py"
        script.write_text("import os, subprocess, sys\nos.environ.pop('TAGTEAM_SKIP_SCHEDULER', None)\n"
                          "subprocess.run([sys.argv[1], '/Query'])\n", encoding="utf-8")
        for executable in ("schtasks", "launchctl", "crontab"):
            with self.subTest(executable=executable):
                with self.assertRaisesRegex(AssertionError, "real scheduler command forbidden"):
                    subprocess.run([executable, "/Query"])
                child = run_script(script, executable)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn("real scheduler command forbidden", child.stderr)

    def test_cli_runs_as_script(self):
        for policy in ("weekly", "off"):
            (self.dst / "AGENTS.md").write_text(f"## Project policy\n- Model list check: {policy}\n", encoding="utf-8")
            p = run_script(INSTALL, self.dst, "--source", self.src, "--yes")
            self.assertIn("left alone", p.stdout)
            self.assertEqual(p.returncode, 0, p.stderr)

    # ---- M7 U3: Codex warnings (P1), .codex/hooks.json ignored and never untracked (P5), MAC19, P4, R3 ----------

    def make_codex_home(self, rules=None, config=None):
        home = self.dst.parent / "codex-home"
        home.mkdir(exist_ok=True)
        for name, text in (rules or {}).items():
            (home / "rules").mkdir(exist_ok=True)
            (home / "rules" / name).write_text(text, encoding="utf-8")
        if config is not None:
            (home / "config.toml").write_text(config, encoding="utf-8")
        return home

    def snapshot(self, root):
        return {p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns) for p in Path(root).rglob("*") if p.is_file()}

    def trust_toml(self, path, level="trusted", table="projects"):
        return f"[{table}.'{path}']\ntrust_level = \"{level}\"\n"

    def test_p1_rules_that_allow_git_commit_or_push_are_warned_about_and_nothing_is_written(self):
        self.use_real_guard()
        self.run_install()
        allow = lambda w: f'prefix_rule(pattern=["git", "{w}"], decision="allow")\n'  # noqa: E731
        home = self.make_codex_home(rules={
            "a.rules": allow("commit"),
            "b.rules": 'prefix_rule(\n    pattern = ["git", "push"],  # why "quoted"\n    decision = "allow",\n)\n',
            "c.rules": 'prefix_rule(pattern=["git", ["commit", "push"]], decision="allow", justification="x")\n',
            "d.rules": 'prefix_rule(pattern=["git", "commit"], decision="forbidden")\nprefix_rule(pattern=["git", "push"], decision="prompt")\n',
            "e.rules": allow("status") + allow("add") + 'prefix_rule(pattern=["ls"], decision="allow")\n',
            "f.rules": "# " + allow("commit"),
            "g.rules": 'prefix_rule(pattern=["git", "commit"',  # never closes
            "h.txt": allow("commit"),  # not a rules file
        })
        before = self.snapshot(home)
        code, out, _ = self.codex_check(CODEX_HOME=str(home))
        self.assertEqual(code, 0, out)  # a warning, not a failure
        found = sorted(re.findall(r'allow "git (\w+)" \((.*?\.rules)\):', out))
        self.assertEqual([(w, Path(f).name) for w, f in found],
                         [("commit", "a.rules"), ("commit", "c.rules"), ("push", "b.rules"), ("push", "c.rules")])
        self.assertIn("stopped only by the tagteam hooks", out)
        self.assertEqual(self.snapshot(home), before)  # read only: not one byte or timestamp of the user's files changed

    def test_p1_missing_and_unreadable_codex_files_are_quiet(self):
        self.use_real_guard()
        self.run_install()
        code, out, _ = self.codex_check(CODEX_HOME=str(self.dst.parent / "no-such-home"))
        self.assertEqual(code, 0, out)
        for text in ("your Codex rules allow", "not in Codex's trusted projects", "Traceback"):
            self.assertNotIn(text, out)
        self.assertIn("Codex project trust: unverified", out)
        home = self.make_codex_home(config="[projects.\n")
        (home / "rules").mkdir()
        (home / "rules" / "bad.rules").write_bytes(b"\xff\xfe\x00bad")
        (home / "rules" / "dir.rules").mkdir()  # reading a folder fails
        code, out, _ = self.codex_check(CODEX_HOME=str(home))
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("Codex rules: unverified (cannot read"), 2)
        self.assertNotIn("your Codex rules allow", out)

    @unittest.skipUnless(install.tomllib, "reading config.toml needs Python 3.11+")
    def test_p1_the_project_trust_is_read_from_config_toml(self):
        self.use_real_guard()
        self.run_install()
        real = str(self.dst.resolve())
        parent = str(self.dst.resolve().parent)
        double = "[projects.\"" + real.replace("\\", "\\\\") + "\"]\ntrust_level = \"trusted\"\n"
        cases = [
            ("trusted", self.trust_toml(real), None),
            ("trusted, double-quoted key", double, None),
            ("trusted after other tables", "[windows]\nsandbox = \"x\"\n\n" + self.trust_toml(real) + "\n[other]\nk = 1\n", None),
            ("untrusted level", self.trust_toml(real, "untrusted"), "not in Codex's trusted projects"),
            ("another project", self.trust_toml(real + "-other"), "not in Codex's trusted projects"),
            ("no entry", "[windows]\nsandbox = \"x\"\n", "not in Codex's trusted projects"),
            ("trust_level in another table", self.trust_toml(real, table="other"), "not in Codex's trusted projects"),
            ("trusted parent only", self.trust_toml(parent), "a parent folder is trusted"),
            # text inside a string is not a table: a line scan would have taken it for one
            ("fake table in a multiline string", "note = '''\n" + self.trust_toml(real) + "'''\n", "not in Codex's trusted projects"),
        ]
        for label, text, warning in cases:
            home = self.make_codex_home(config=text)
            got, note = install.codex_trust_check(self.dst, home)
            self.assertIsNone(note, label)
            if warning is None:
                self.assertIsNone(got, label)
            else:
                self.assertIn(warning, got, label)
                self.assertIn(str(home / "config.toml"), got)
        (home / "config.toml").unlink()
        got, note = install.codex_trust_check(self.dst, home)
        self.assertEqual(got, None)
        self.assertIn("not found", note)
        home = self.make_codex_home(config="[projects.\n")
        got, note = install.codex_trust_check(self.dst, home)
        self.assertEqual(got, None)
        self.assertIn("cannot be used", note)  # broken TOML: unverified, not a verdict
        home = self.make_codex_home(config=self.trust_toml(real, "untrusted"))  # end to end: a warning, not a failure
        code, out, _ = self.codex_check(CODEX_HOME=str(home))
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"WARN\s+this project is not in Codex's trusted projects")

    def test_p1_without_tomllib_the_trust_is_unverified_and_never_guessed(self):
        real = str(self.dst.resolve())
        home = self.make_codex_home(config=self.trust_toml(real))
        with mock.patch.object(install, "tomllib", None):
            got, note = install.codex_trust_check(self.dst, home)
        self.assertIsNone(got)
        self.assertIn("unverified", note)
        self.assertIn("Python 3.11", note)

    @unittest.skipUnless(install.tomllib, "reading config.toml needs Python 3.11+")
    def test_p1_trust_ignores_case_and_slash_kind_on_windows_only(self):
        self.run_install()
        real = str(self.dst.resolve())
        home = self.make_codex_home(config=self.trust_toml(real.swapcase().replace("\\", "/")))
        with mock.patch.object(install, "is_windows", return_value=True):
            self.assertEqual(install.codex_trust_check(self.dst, home), (None, None))
        with mock.patch.object(install, "is_windows", return_value=False):
            self.assertIn("not in Codex's trusted projects", install.codex_trust_check(self.dst, home)[0])

    def test_p1_a_binary_config_does_not_break_the_check_and_one_reader_serves_both_readers(self):
        self.use_real_guard()
        self.run_install()
        home = self.make_codex_home()
        (home / "config.toml").write_bytes(b"\xff\xfe[windows]\nsandbox = \"elevated\"\n")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(home)}):
            self.assertIsNone(install.codex_windows_sandbox())  # was: UnicodeDecodeError
        with mock.patch.object(install, "is_windows", return_value=True):
            code, out, err = self.codex_check(CODEX_HOME=str(home))
        self.assertEqual(code, 0, out)
        self.assertNotIn("Traceback", out + err)
        if install.tomllib:
            self.assertIn("Codex project trust: unverified", out)

    def test_p1_user_files_are_read_with_bounds(self):
        folder = self.dst.parent / "bounds"
        folder.mkdir()
        small, big, empty_dir = folder / "small.txt", folder / "big.txt", folder / "adir"
        small.write_text("hello", encoding="utf-8")
        big.write_text("x" * 40, encoding="utf-8")
        empty_dir.mkdir()
        self.assertEqual(install.read_user_text(small), ("hello", None))
        self.assertEqual(install.read_user_text(folder / "none.txt"), (None, "not found"))
        self.assertEqual(install.read_user_text(empty_dir), (None, "not a regular file"))
        with mock.patch.object(install, "USER_FILE_MAX", 39):  # no huge file is made: the cap is lowered
            text, why = install.read_user_text(big)
        self.assertIsNone(text)
        self.assertIn("larger than 39 bytes", why)
        with mock.patch.object(install, "USER_FILE_MAX", 39):  # a file whose size on disk is wrong is cut by the bounded read
            with mock.patch.object(install.os, "stat", return_value=os.stat(small)):
                self.assertIn("larger than", install.read_user_text(big)[1])
        if os.name != "nt":  # a link to a device that never ends, and a pipe
            link = folder / "zero.rules"
            link.symlink_to("/dev/zero")
            self.assertEqual(install.read_user_text(link), (None, "not a regular file"))
            fifo = folder / "pipe.rules"
            os.mkfifo(fifo)
            self.assertEqual(install.read_user_text(fifo), (None, "not a regular file"))
            home = self.make_codex_home(rules={})
            (home / "rules").mkdir()
            (home / "rules" / "zero.rules").symlink_to("/dev/zero")
            warnings, notes = install.codex_rules_check(home)
            self.assertEqual(warnings, [])
            self.assertIn("not a regular file", notes[0])

    @unittest.skipUnless(install.tomllib, "reading config.toml needs Python 3.11+")
    def test_p1_a_config_that_cannot_be_parsed_is_unverified_not_a_crash(self):
        home = self.make_codex_home(config="a = " + "[" * 5000 + "]" * 5000 + "\n")  # deep nesting
        got, note = install.codex_trust_check(self.dst, home)
        self.assertIsNone(got)
        self.assertIn("unverified", note)
        with mock.patch.object(install.tomllib, "loads", side_effect=MemoryError):
            got, note = install.codex_trust_check(self.dst, home)
        self.assertIn("MemoryError", note)

    def test_p1_more_ways_a_rule_allows_git_writes(self):
        found = install.rules_allowing_git_writes
        self.assertEqual(found('prefix_rule(pattern=["git", "commit"])\n'), ["commit"])  # decision omitted: allow
        self.assertEqual(found('prefix_rule(pattern=["git"], decision="allow")\n'), ["commit", "push"])  # every git command
        self.assertEqual(found('prefix_rule(pattern=["git"])\n'), ["commit", "push"])
        self.assertEqual(found('prefix_rule(pattern=[["git", "hub"], ["push", "pull"]])\n'), ["push"])
        self.assertEqual(found("prefix_rule(\n    pattern = [\n        'git',  # tool\n        'commit',\n    ],\n)\n"), ["commit"])
        self.assertEqual(found('prefix_rule(pattern=["git"], decision="prompt")\nprefix_rule(pattern=["git", "push"], decision="forbidden")\n'), [])
        self.assertEqual(found('prefix_rule(pattern=["git", "status"])\nprefix_rule(pattern=["gitk"])\nprefix_rule(pattern=[])\n'), [])
        self.assertEqual(found('prefix_rule(pattern=["git", "commit"], match=[["git", "commit", "-m", "x"]])\n'), ["commit"])
        # text inside a string argument or a comment is not a keyword
        self.assertEqual(found('prefix_rule(pattern=["git", "commit"], justification="decision=\'prompt\'", decision="allow")\n'), ["commit"])
        self.assertEqual(found('prefix_rule(\n    pattern=["git", "push"],  # decision="forbidden"\n    justification="decision=\'prompt\'",\n)\n'), ["push"])
        self.assertEqual(found('prefix_rule(pattern=["git", "push"], justification="decision=\'allow\'", decision="prompt")\n'), [])
        self.assertEqual(found('# prefix_rule(pattern=["git", "push"])\nx = "prefix_rule(pattern=[\'git\', \'push\'])"\nprefix_rule(pattern=PATTERN)\n'), [])
        for bad in ('prefix_rule(pattern=["git", "push"]', "prefix_rule(" * 3, "this is not python at all ("):
            with self.assertRaises((SyntaxError, ValueError, RecursionError)):
                found(bad)

    def test_p1_a_rules_file_that_does_not_parse_or_a_folder_that_cannot_be_listed_is_unverified(self):
        self.use_real_guard()
        self.run_install()
        home = self.make_codex_home(rules={"ok.rules": 'prefix_rule(pattern=["git", "push"], decision="allow")\n',
                                           "bad.rules": 'prefix_rule(pattern=["git", "push"]\n'})
        code, out, _ = self.codex_check(CODEX_HOME=str(home))
        self.assertEqual(code, 0, out)
        self.assertIn('allow "git push"', out)  # the readable file is still judged
        self.assertRegex(out, r"Codex rules: unverified \(cannot parse .*bad\.rules")
        # rules is a file, not a folder: present but not enumerable
        other = self.dst.parent / "codex-home2"
        other.mkdir()
        (other / "rules").write_text("x", encoding="utf-8")
        code, out, _ = self.codex_check(CODEX_HOME=str(other))
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"Codex rules: unverified \(cannot list .*rules")
        with mock.patch.object(install.os, "listdir", side_effect=PermissionError("denied")):
            warnings, notes = install.codex_rules_check(home)
        self.assertEqual(warnings, [])
        self.assertIn("cannot list", notes[0])
        self.assertIn("PermissionError", notes[0])
        # an absent folder is not a problem
        self.assertEqual(install.codex_rules_check(self.dst.parent / "nowhere"), ([], []))

    def test_unknown_tracking_never_lets_the_codex_hooks_file_be_written(self):
        self.git_init(self.dst)
        self.run_install()
        data = self.hooks()
        del data["hooks"]["SessionStart"]
        self.write_hooks(data)
        before = self.hooks_path().read_bytes()
        unknown = mock.patch.object(install, "git_says", return_value=(128, "", "fatal: index file corrupt"))
        with unknown:
            code, out, err = self.run_main("--repair-hooks", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("cannot tell whether git tracks .codex/hooks.json", err)
        self.assertEqual(self.hooks_path().read_bytes(), before)
        self.assertEqual([p.name for p in self.hooks_path().parent.iterdir() if ".bak" in p.name], [])
        with unknown:
            code, out, err = self.run_main("--repair-hooks")  # the preview still works
        self.assertEqual(code, 0)
        self.assertIn("preview only", out)
        # install: an existing file is kept, a missing one is not recreated; the install itself goes on
        with unknown, contextlib.redirect_stderr(io.StringIO()) as err:
            code, out = self.run_install("--update")
        self.assertEqual(code, 0)
        self.assertIn("cannot tell whether git tracks", err.getvalue())
        self.assertEqual(self.hooks_path().read_bytes(), before)
        self.hooks_path().unlink()
        with unknown, contextlib.redirect_stderr(io.StringIO()) as err:
            code, out = self.run_install("--update")
        self.assertEqual(code, 0)
        self.assertFalse(self.hooks_path().exists())
        self.assertIn("cannot tell whether git tracks", err.getvalue())
        self.assertIn("was not written", err.getvalue())
        self.assertTrue((self.dst / "AGENTS.md").is_file())  # the rest of the install ran
        code, out = self.run_install("--update")  # git answers again: written
        self.assertTrue(self.hooks_path().is_file())

    def test_p1_user_codex_files_are_never_opened_for_writing(self):
        import builtins
        self.use_real_guard()
        self.run_install()
        home = self.make_codex_home(rules={"a.rules": 'prefix_rule(pattern=["git", "commit"], decision="allow")\n'},
                                    config=self.trust_toml("/elsewhere"))
        real_open = builtins.open

        def guarded_open(file, mode="r", *a, **k):
            if str(home) in str(file) and set(mode) & set("wax+"):
                raise AssertionError(f"opened {file!r} for writing")
            return real_open(file, mode, *a, **k)
        before = self.snapshot(home)
        with mock.patch.object(builtins, "open", guarded_open):
            code, out, _ = self.codex_check(CODEX_HOME=str(home))
        self.assertEqual(code, 0, out)
        self.assertIn("your Codex rules allow", out)
        self.assertEqual(self.snapshot(home), before)

    def test_p6_the_elevated_sandbox_warning_names_the_versions_measured(self):
        self.use_real_guard()
        self.run_install()
        home = self.make_codex_home(config='[windows]\nsandbox = "elevated"\n')
        with mock.patch.object(install, "is_windows", return_value=True):
            code, out, _ = self.codex_check(CODEX_HOME=str(home))
        for text in ("0.169.0", "0.170.0", "one PC", "unelevated"):
            self.assertIn(text, out)

    def git_add_f(self, rel):
        subprocess.run(["git", "-C", str(self.dst), "add", "-f", rel], check=True, capture_output=True)

    def git_ls(self):
        return subprocess.run(["git", "-C", str(self.dst), "ls-files"], capture_output=True, text=True).stdout.split()

    def test_p5_a_fresh_install_makes_git_ignore_the_codex_hooks_file(self):
        self.git_init(self.dst)
        self.run_install()
        gi = self.dst / ".gitignore"
        self.assertIn(".codex/hooks.json", gi.read_text(encoding="utf-8").splitlines())
        self.assertEqual(subprocess.run(["git", "-C", str(self.dst), "check-ignore", "-q", ".codex/hooks.json"]).returncode, 0)
        subprocess.run(["git", "-C", str(self.dst), "add", "-A"], check=True, capture_output=True)
        tracked = self.git_ls()
        self.assertNotIn(".codex/hooks.json", tracked)
        self.assertNotIn(".agents/hooks.json", tracked)
        self.assertIn(".codex/agents/b.toml", tracked)
        text = gi.read_text(encoding="utf-8")
        self.run_install("--update")
        self.assertEqual(gi.read_text(encoding="utf-8"), text)  # once is enough
        (self.dst / ".gitignore").write_text("node_modules\n", encoding="utf-8")  # an older project: the line is added on --update
        self.run_install("--update")
        self.assertIn(".codex/hooks.json", gi.read_text(encoding="utf-8").splitlines())

    def test_p5_a_tracked_codex_hooks_file_is_reported_and_the_repository_is_left_alone(self):
        self.git_init(self.dst)
        self.hooks_path().parent.mkdir(parents=True)
        self.hooks_path().write_text('{"hooks": {}}\n', encoding="utf-8")
        self.git_add_f(".codex/hooks.json")
        index = (self.dst / ".git/index").read_bytes()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, out = self.run_install()
        self.assertEqual(code, 0)
        self.assertEqual(self.hooks_path().read_text(encoding="utf-8"), '{"hooks": {}}\n')  # not touched
        self.assertIn("is tracked by git", err.getvalue())
        self.assertIn("git rm --cached .codex/hooks.json", err.getvalue())
        self.assertEqual((self.dst / ".git/index").read_bytes(), index)  # tagteam never untracks, adds or refreshes anything
        self.assertIn(".codex/hooks.json", self.git_ls())
        # a tracked file that was deleted is not written back (that would change a tracked file)
        self.hooks_path().unlink()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.run_install("--update")
        self.assertFalse(self.hooks_path().exists())
        self.assertIn("is tracked by git", err.getvalue())
        self.assertIn("not written", err.getvalue())
        self.assertEqual((self.dst / ".git/index").read_bytes(), index)

    def test_p5_repair_hooks_writes_no_tracked_file_but_still_previews(self):
        self.git_init(self.dst)
        self.run_install()
        data = self.hooks()
        del data["hooks"]["SessionStart"]
        self.write_hooks(data)
        self.git_add_f(".codex/hooks.json")
        before, index = self.hooks_path().read_bytes(), (self.dst / ".git/index").read_bytes()
        code, out, err = self.run_main("--repair-hooks")
        self.assertEqual(code, 0)
        self.assertIn("preview only", out)
        self.assertIn("SessionStart", out)
        code, out, err = self.run_main("--repair-hooks", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("git rm --cached .codex/hooks.json", err)
        self.assertEqual(self.hooks_path().read_bytes(), before)
        self.assertEqual([p.name for p in self.hooks_path().parent.iterdir() if ".bak" in p.name], [])  # no backup either
        self.assertEqual((self.dst / ".git/index").read_bytes(), index)
        subprocess.run(["git", "-C", str(self.dst), "rm", "--cached", "-q", ".codex/hooks.json"], check=True, capture_output=True)
        code, out, err = self.run_main("--repair-hooks", "--yes")  # the user untracked it: now it is repaired
        self.assertEqual(code, 0, err)
        self.assertEqual(self.issues(), [])

    def test_p5_check_warns_about_a_tracked_hooks_file_and_is_unverified_when_git_cannot_answer(self):
        self.use_real_guard()
        self.git_init(self.dst)
        self.run_install()
        home = self.make_codex_home(config=self.trust_toml(str(self.dst.resolve())))
        code, out, _ = self.codex_check(CODEX_HOME=str(home))
        self.assertEqual(code, 0, out)
        self.assertNotIn("is tracked by git", out)
        self.git_add_f(".codex/hooks.json")
        code, out, _ = self.codex_check(CODEX_HOME=str(home))
        self.assertEqual(code, 0, out)  # a warning: the guard still runs
        self.assertRegex(out, r"WARN\s+\.codex/hooks\.json is tracked by git;.*git rm --cached \.codex/hooks\.json")
        with mock.patch.object(install, "git_says", return_value=(128, "", "fatal: index file corrupt")):
            code, out, _ = self.codex_check(CODEX_HOME=str(home))
        self.assertEqual(code, 0, out)
        self.assertIn("whether git tracks it is unverified", out)
        self.assertNotIn("is tracked by git", out)

    def with_agy_interpreter(self, word):
        doc = self.agy_doc()
        for event in ("SessionStart", "PreInvocation"):
            for h in doc["tagteam"][event]:
                h["command"] = word + " " + h["command"].split(" ", 1)[1]
        for g in doc["tagteam"]["PreToolUse"]:
            for h in g["hooks"]:
                h["command"] = word + " " + h["command"].split(" ", 1)[1]
        self.write_agy(doc)

    def test_mac19_only_the_interpreter_word_is_loosened_in_the_drift_comparison(self):
        self.use_real_guard()
        self.run_install()
        want = install.expected_agy_hooks(self.src, self.dst)

        def edit(fn):
            def walk(v, key=None):
                if isinstance(v, dict):
                    return {k: walk(x, k) for k, x in v.items()}
                if isinstance(v, list):
                    return [walk(x) for x in v]
                return fn(v) if key == "command" else v
            return walk(want)
        same = install.agy_same_entry
        for word in ("python", "python3"):
            self.assertTrue(same(edit(lambda c: re.sub(r"^\S+", word, c)), want), word)
        for word in ("python3.11", "python2", "pythonw", "/usr/bin/python3", '"python3"', "py", "python3.", ""):
            self.assertFalse(same(edit(lambda c: re.sub(r"^\S+", word, c, count=1)), want), word)
        self.assertFalse(same(edit(lambda c: c + " --extra"), want))
        self.assertFalse(same(edit(lambda c: c.replace("--host agy", "--host codex")), want))
        self.assertFalse(same(edit(lambda c: "echo " + c), want))  # not the first word
        other = copy.deepcopy(want)
        other["PreToolUse"][0]["matcher"] = "nothing"
        self.assertFalse(same(other, want))
        other = copy.deepcopy(want)
        other["SessionStart"][0]["timeout"] = 11
        self.assertFalse(same(other, want))
        other = copy.deepcopy(want)
        other["SessionStart"][0]["type"] = "python3"  # only "command" values are looked at
        self.assertFalse(same(other, want))
        swapped = copy.deepcopy(want)
        swapped["SessionStart"][0]["extra"] = "python3 x"
        self.assertFalse(same(swapped, want))

    def test_mac19_a_missing_interpreter_is_reported_as_missing_not_as_drift(self):
        self.use_real_guard()
        self.run_install()
        real = shutil.which
        nothing = lambda n, **k: None if n in ("python", "python3") else real(n, **k)  # noqa: E731
        for installed in ("python3", "python"):
            self.with_agy_interpreter(installed)
            with mock.patch.object(install.shutil, "which", side_effect=nothing):
                code, out, _ = self.agy_check()
            self.assertEqual(code, 1, out)
            self.assertIn(f"{installed} is not on PATH", out)
            self.assertNotIn("differs from the template", out)
        for word in ("python3.11", "python3 --version;"):  # not the same interpreter word, or an extra argument: drift
            self.with_agy_interpreter(word)
            code, out, _ = self.agy_check()
            self.assertEqual(code, 1, out)
            self.assertIn('"tagteam" differs from the template', out)

    def test_mac19_the_installed_command_runs_as_written_whatever_this_machine_would_install(self):
        self.use_real_guard()
        self.run_install()
        for installed, would_install in (("python3", "python"), ("python", "python3")):
            self.with_agy_interpreter(installed)
            with mock.patch.object(install, "agy_interpreter", return_value=would_install):
                entry, why = install.agy_runnable_hooks(self.dst, self.src)
            self.assertIsNone(why)
            self.assertTrue(all(c.startswith(installed + " ") for e in ("SessionStart", "PreInvocation", "PreToolUse")
                                for _, _, c in install.agy_commands(entry, e)))  # not rewritten to this machine's word
        self.with_agy_interpreter("python3.11")
        entry, why = install.agy_runnable_hooks(self.dst, self.src)
        self.assertIsNone(entry)
        self.assertIn("differs from the template", why)

    def test_p4_a_file_that_differs_only_in_line_endings_is_kept(self):
        p = self.dst / "t.txt"
        cases = [(b"a\r\nb\r\n", b"a\nb\n", "kept"), (b"a\r\nb\n", b"a\nb\n", "kept"), (b"a\nb\n", b"a\r\nb\r\n", "kept"),
                 (b"a\r\n", b"a\r\n", "kept"), (b"", b"", "kept"),
                 (b"a\r\nB\r\n", b"a\nb\n", "updated"), (b"a\r\nb\r\n", b"a\nb\nc\n", "updated"),
                 (b"a \r\n", b"a\n", "updated"), (b"a\r\n", b"a\n\n", "updated"), (b"a\rb\r", b"a\nb\n", "updated"),
                 (b"a\r\n\x00b", b"a\n\x00b", "updated"), (b"\x00a\n", b"\x00a\r\n", "updated"),  # NUL: a binary file, exact
                 (b"\xff\r\n", b"\xff\n", "updated"), (b"\xff\n", b"\xff\r\n", "updated"),  # not UTF-8, no NUL: still exact
                 (b"\xc3\xa9\r\n", b"\xc3\xa9\n", "kept")]  # UTF-8 text with a non-ASCII letter
        for old, new, state in cases:
            p.write_bytes(old)
            rep = install.Report()
            install.put(rep, self.dst, Path("t.txt"), new)
            self.assertEqual([s for s, _ in rep.items], [state], (old, new))
            self.assertEqual(p.read_bytes(), old if state == "kept" else new, (old, new))
        p.unlink()
        rep = install.Report()
        install.put(rep, self.dst, Path("t.txt"), b"a\r\n")
        self.assertEqual([s for s, _ in rep.items], ["created"])

    def test_p4_update_of_a_crlf_working_tree_rewrites_only_real_changes(self):
        self.use_real_guard()
        self.run_install()
        self.run_install("--update")  # settings.json is merged and re-dumped once; after that an update is a no-op
        files = [p for p in self.dst.rglob("*") if p.is_file() and p.suffix in (".md", ".py", ".json", ".toml", "")
                 and "__pycache__" not in p.parts]
        for p in files:
            p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))  # what core.autocrlf=true checks out
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}
        self.assertTrue(any(b"\r\n" in b for b, _ in before.values()))
        code, out = self.run_install("--update")
        self.assertEqual(code, 0)
        self.assertNotRegex(out, r"(?m)^\s+updated\s", out)
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}, before)  # not one file was written
        (self.src / "harness/claude/agents/a.md").write_text("agent v2", encoding="utf-8")  # a real change still goes through
        code, out = self.run_install("--update")
        self.assertRegex(out, r"updated\s+\.claude/agents/a\.md")
        self.assertEqual((self.dst / ".claude/agents/a.md").read_text(encoding="utf-8"), "agent v2")

    def test_every_ignored_machine_local_file_is_one_the_launcher_checks_as_a_control_file(self):
        import ast
        run_py = INSTALL.parent / "harness/tagteam/run.py"
        tree = ast.parse(run_py.read_text(encoding="utf-8"))
        lists = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id in (
                    "CONTROL_HOOK_FILES", "CONTROL_SETTING_FILES"):
                lists[node.targets[0].id] = set(ast.literal_eval(node.value))
        self.assertEqual(set(lists), {"CONTROL_HOOK_FILES", "CONTROL_SETTING_FILES"})
        not_control = {}  # entry -> why it is ignored but not a control file (none now: add the reason when one appears)
        checked = lists["CONTROL_HOOK_FILES"] | lists["CONTROL_SETTING_FILES"]
        for entry in install.LOCAL_IGNORES:
            self.assertTrue(entry in checked or entry in not_control,
                            f"{entry} is git-ignored by the installer but run.py does not compare it before and after a run")
        for entry, why in not_control.items():
            self.assertIn(entry, install.LOCAL_IGNORES)
            self.assertTrue(why)

    def test_r3_a_failure_judged_from_the_output_does_not_claim_a_wrong_exit_code(self):
        self.use_real_hooks()
        self.run_install()
        if not install.hook_shell():
            self.skipTest("no sh / Git Bash")

        def start_hook(guard_source):
            (self.dst / ".claude/tagteam/role_guard.py").write_text(guard_source, encoding="utf-8")
            code, out, _ = self.run_main("--check")
            self.assertEqual(code, 1, out)
            return out
        out = start_hook("import sys\nsys.exit(0)\n")  # exit 0, but no TAGTEAM: line: the guard did not run
        self.assertIn("hook command 'SessionStart': exit 0 as expected, but the output shows the guard did not run.", out)
        self.assertNotIn("expected exit 0, got 0", out)
        out = start_hook('print("role_guard.py: python3/python not found on PATH")\n')
        self.assertIn("exit 0 as expected, but the output shows the guard did not run (python3/python was not found by the command)", out)
        self.assertNotIn("expected exit 0, got 0", out)
        out = start_hook("import sys\nprint('TAGTEAM: x')\nsys.exit(3)\n")  # a wrong exit code keeps its own message
        self.assertIn("hook command 'SessionStart': expected exit 0, got 3.", out)
        self.assertNotIn("as expected", out)


class KillTreeTests(unittest.TestCase):
    def test_taskkill_gets_a_short_timeout(self):
        seen = []

        class Proc:
            pid = 4242

            def kill(self):
                pass
        with mock.patch.object(install, "is_windows", return_value=True), \
                mock.patch.object(install.subprocess, "run", side_effect=lambda argv, **kw: seen.append((argv, kw.get("timeout")))):
            install.kill_tree(Proc())
        self.assertEqual(seen, [(["taskkill", "/T", "/F", "/PID", "4242"], install.KILL_TIMEOUT)])
        self.assertLessEqual(install.KILL_TIMEOUT, 5)


class RunBoundedTests(unittest.TestCase):
    """The timeout of a hook run holds for the whole process tree (a child that keeps the pipes open used to hold it)."""

    CHILD = ("import subprocess, sys, time\n"
             "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
             "time.sleep(30)\n")

    def test_a_timeout_ends_the_tree_and_does_not_wait_for_the_pipes(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "holder.py"
            script.write_text(self.CHILD, encoding="utf-8")
            argv = "cmd /c " + subprocess.list2cmdline([sys.executable, str(script)]) if os.name == "nt" else \
                ["sh", "-c", f'"{sys.executable}" "{script}"']
            t0 = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                install.run_bounded(argv, "", dict(os.environ), 0.5, tmp)
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.5 + install.PIPE_DRAIN_SECONDS + 3, elapsed)  # plain run() waited the child's 30 s

    def test_a_normal_run_returns_like_subprocess_run(self):
        p = install.run_bounded([sys.executable, "-c", "import sys; print(sys.stdin.read().upper()); sys.exit(3)"], "abc",
                                dict(os.environ), 30, None)
        self.assertEqual((p.returncode, p.stdout.strip(), p.stderr), (3, "ABC", ""))

    def test_output_in_any_encoding_is_read_not_dropped(self):
        # a hook printing non-ASCII UTF-8 (or bytes no code page decodes) left stdout None under cp949 and crashed --check
        code = ("import sys; sys.stdout.buffer.write('caf\\u00e9 \\u4f5c'.encode('utf-8') + bytes([0xff, 0xfe])); "
                "sys.stderr.buffer.write(bytes([0x80]))")
        p = install.run_bounded([sys.executable, "-c", code], "", dict(os.environ), 30, None)
        # the whole strings: each undecodable byte is one U+FFFD (errors="ignore" would drop them, a locale code page would crash)
        self.assertEqual(p.stdout, "café 作��")
        self.assertEqual(p.stderr, "�")


class HookCommandTests(unittest.TestCase):
    """The commands of harness/claude/settings.json, run as the host runs them (sh -c; Git Bash on Windows), with
    fake interpreters on a PATH that holds nothing else."""

    def setUp(self):
        self.shell = install.hook_shell()
        if not self.shell:
            self.skipTest("no sh / Git Bash")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.project = self.base / "my proj"  # a space: the guard path must stay one argument
        (self.project / ".claude").mkdir(parents=True)
        shutil.copy(REAL_SETTINGS, self.project / ".claude/settings.json")
        self.bin = self.base / "bin"
        self.bin.mkdir()

    def fake(self, name, body):
        f = self.bin / name
        f.write_text("#!/bin/sh\n" + body, encoding="utf-8", newline="\n")
        f.chmod(0o755)

    def probing(self, tag, code=3):
        """A fake interpreter: -c (the probe) succeeds; running the guard prints its tag, then one line per argument."""
        return f'if [ "$1" = "-c" ]; then exit 0; fi\necho "{tag}"\nfor a in "$@"; do echo "[$a]"; done\nexit {code}\n'

    def run_hook(self, event):
        (command,) = [c for _, _, c in install.settings_guard_hooks(self.project, event)]
        env = {k: v for k, v in os.environ.items() if k not in ("HARNESS_DELEGATE_RUN", "PATH")}
        env.update(PATH=str(self.bin), CLAUDE_PROJECT_DIR=str(self.project.as_posix() if os.name == "nt" else self.project))
        p = subprocess.run([self.shell, "-c", command], input="{}", capture_output=True, text=True, env=env, timeout=60)
        return p.returncode, p.stdout.strip(), p.stderr.strip()

    def test_without_any_python_pretooluse_blocks_and_the_others_warn(self):
        code, out, err = self.run_hook("PreToolUse")
        self.assertEqual(code, 2)  # fail closed: 127 would read as 'no objection'
        self.assertIn("python3/python not found on PATH", err)
        for event in ("SessionStart", "UserPromptSubmit"):  # exit 2 here would stop every prompt, and the fix with it
            code, out, err = self.run_hook(event)
            self.assertEqual(code, 0, event)
            self.assertIn("role guard is off", out, event)

    def test_python3_only_python_only_and_both(self):
        self.fake("python3", self.probing("p3"))
        code, out, _ = self.run_hook("PreToolUse")
        self.assertEqual(code, 3)  # the guard's own exit code comes through
        # exactly two arguments: the guard path (with its space, in one piece) and the event
        guard = f"[{self.project.as_posix()}/.claude/tagteam/role_guard.py]"
        self.assertEqual(out.splitlines(), ["p3", guard, "[PreToolUse]"])
        self.fake("python", self.probing("p2"))
        self.assertEqual(self.run_hook("SessionStart")[1].splitlines(), ["p3", guard, "[SessionStart]"], "python3 comes first")
        (self.bin / "python3").unlink()
        self.assertEqual(self.run_hook("UserPromptSubmit")[1].splitlines(), ["p2", guard, "[UserPromptSubmit]"])

    def test_a_python3_that_cannot_run_is_skipped(self):
        # the Microsoft Store alias, or a pyenv shim without a version: present on PATH, unusable
        self.fake("python3", "exit 9\n")
        self.fake("python", self.probing("p2"))
        code, out, _ = self.run_hook("PreToolUse")
        self.assertEqual((code, out.splitlines()[0]), (3, "p2"))
        (self.bin / "python").unlink()
        code, _, err = self.run_hook("PreToolUse")
        self.assertEqual(code, 2)
        self.assertIn("not found on PATH", err)

    def test_a_denial_is_never_followed_by_the_other_interpreter(self):
        self.fake("python3", self.probing("p3", code=2))
        self.fake("python", self.probing("p2"))
        code, out, _ = self.run_hook("PreToolUse")
        self.assertEqual(code, 2)
        self.assertEqual(out.splitlines()[0], "p3")
        self.assertNotIn("p2", out)

    def test_all_three_commands_name_the_guard_and_their_event(self):
        for event in ("SessionStart", "UserPromptSubmit", "PreToolUse"):
            (command,) = [c for _, _, c in install.settings_guard_hooks(self.project, event)]
            self.assertTrue(command.endswith(f'role_guard.py" {event}'), command)
            self.assertEqual(command.count("role_guard.py"), 1, "the guard is named once: no 'python3 ... || python ...'")


SKILL = INSTALL.parent / "harness/skills/model-update/SKILL.md"
STATE_STUB = "import os\ndef state_dir(cwd=None):\n    return os.environ['TAGTEAM_STATE_DIR']\n"
CLI_FILES = ["/opt/cli/claude", "/home/u/.local/bin/codex"]
JOB_PATH = "/opt/cli:/home/u/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"  # CLI folders, the interpreter's (/usr/bin), system


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.proj = (base / "proj").resolve()
        (self.proj / ".claude/tagteam").mkdir(parents=True)
        (self.proj / ".claude/tagteam/models_collect.py").write_text("# collector\nCOLLECTOR_SCHEMA = 4\n", encoding="utf-8")
        (self.proj / ".claude/tagteam/state.py").write_text(STATE_STUB, encoding="utf-8")
        self.state = base / "state"
        self.state.mkdir()
        self.home = base / "home"
        self.thome = base / "thome"
        self.calls = []
        self.fail_cmd = lambda argv: False
        self.crontab = ""
        self.probed = []
        self.probe_rc = 0

        def fake_probe(argv, path):  # never start a real CLI from a test
            self.probed.append((argv, path))
            return (self.probe_rc, "cli 1.0" if self.probe_rc == 0 else "env: node: No such file or directory")
        patcher = mock.patch.object(install, "probe_cli", fake_probe)
        patcher.start()
        self.addCleanup(patcher.stop)

    def runner(self, argv, input_text=None):
        self.calls.append((argv, input_text))
        if argv[:2] == ["crontab", "-l"]:
            return (0, self.crontab) if self.crontab else (1, "no crontab")
        if self.fail_cmd(argv):
            return 1, "boom"
        if argv == ["schtasks", "/Query", "/TN", self.name(), "/XML"]:
            return 0, install.task_xml(self.cmd(), self.thome)
        return 0, ""

    def sched(self, plat, dry=False):
        return install.Scheduler(self.proj, plat, self.runner, dry, python="/usr/bin/py", home=self.home, uid=501,
                                 clis=CLI_FILES, thome=self.thome)

    def name(self):
        return "tagteam-models"

    def legacy_name(self):
        return "tagteam-models-" + hashlib.sha1(str(self.proj).encode("utf-8")).hexdigest()[:8]

    def quiet(self, fn):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = fn()
        return code, out.getvalue()

    def cmd(self):
        return ["/usr/bin/py", str(self.thome / "bin/models_collect.py"), "--daily"]

    def test_windows_schedule_xml_and_argv(self):
        captured = {}

        def runner(argv, input_text=None):
            self.calls.append(argv)
            if "/XML" in argv:
                data = Path(argv[argv.index("/XML") + 1]).read_bytes()
                captured["raw"] = data
            return 0, ""
        s = install.Scheduler(self.proj, "windows", runner, False, python="C:/Py/python.exe", thome=self.thome)
        code, _ = self.quiet(s.schedule)
        self.assertEqual(code, 0)
        name = self.name()
        self.assertEqual(self.calls[0][:4], ["schtasks", "/Create", "/TN", name])
        self.assertEqual(self.calls[0][4], "/XML")
        self.assertEqual(self.calls[0][-1], "/F")
        raw = captured["raw"]
        self.assertTrue(raw.startswith(b"\xff\xfe"))
        xml = raw[2:].decode("utf-16-le")
        for want in ("<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>", "<LogonType>InteractiveToken</LogonType>", "<StartWhenAvailable>true</StartWhenAvailable>",
                     "<ExecutionTimeLimit>PT1H</ExecutionTimeLimit>", "<RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>",
                     '<Command>"C:/Py/python.exe"</Command>', "models_collect.py", "--daily", f"<WorkingDirectory>{self.thome}</WorkingDirectory>"):
            self.assertIn(want, xml)
        self.assertFalse(Path(self.calls[0][5]).exists(), "temp xml removed")

    def test_the_machine_task_has_a_fixed_name_and_the_old_per_project_name_stays_for_cleanup(self):
        self.assertEqual((install.MACHINE_TASK, install.MACHINE_LABEL), ("tagteam-models", "net.tagteam.models"))
        self.assertEqual(install.legacy_task_name(self.proj), self.legacy_name())
        self.assertNotEqual(install.legacy_task_name(self.proj), install.legacy_task_name(self.proj / "other"))
        self.assertRegex(self.legacy_name(), r"^tagteam-models-[0-9a-f]{8}$")

    def test_windows_xml_failure_falls_back_to_daily(self):
        self.fail_cmd = lambda argv: "/XML" in argv
        code, out = self.quiet(self.sched("windows").schedule)
        self.assertEqual(code, 0)
        fallback = self.calls[1][0]
        self.assertEqual(fallback[:2], ["schtasks", "/Create"])
        for tok in ("/SC", "DAILY", "/ST", "09:00", "/TR", "/F"):
            self.assertIn(tok, fallback)
        self.assertIn("will not be re-run", out)

    def test_dry_run_runs_nothing_and_shows_xml(self):
        code, out = self.quiet(self.sched("windows", dry=True).schedule)
        self.assertEqual((code, self.calls), (0, []))
        self.assertIn("InteractiveToken", out)
        self.assertIn("schtasks /Create /TN", out)

    def test_macos_schedule_and_remove(self):
        s = self.sched("macos")
        code, out = self.quiet(s.schedule)
        plist = self.home / "Library/LaunchAgents/net.tagteam.models.plist"
        data = plistlib.loads(plist.read_bytes())
        self.assertEqual(data["Label"], "net.tagteam.models")
        self.assertEqual(data["ProgramArguments"], self.cmd())
        self.assertEqual(data["StartCalendarInterval"], {"Hour": 9, "Minute": 0})
        self.assertEqual(data["WorkingDirectory"], str(self.thome))
        # launchd hands a job /usr/bin:/bin:/usr/sbin:/sbin: the CLI folders and the interpreter's must be named
        self.assertEqual(data["EnvironmentVariables"], {"PATH": JOB_PATH})
        self.assertIn("PATH     " + JOB_PATH, out)
        # a failing run must leave a trace: the log is in the machine folder, which launchd does not create
        log = str(self.thome / "weekly.log")
        self.assertEqual((data["StandardOutPath"], data["StandardErrorPath"]), (log, log))
        self.assertTrue(self.thome.is_dir())
        self.assertEqual(self.calls[-1][0], ["launchctl", "bootstrap", "gui/501", str(plist)])
        self.quiet(self.sched("macos").schedule)  # overwrite: boots out the old one first
        self.assertIn(["launchctl", "bootout", "gui/501/net.tagteam.models"], [c[0] for c in self.calls])
        self.calls.clear()
        self.assertEqual(self.quiet(self.sched("macos").remove_task)[0], 0)
        self.assertEqual(self.calls[-1][0], ["launchctl", "bootout", "gui/501/net.tagteam.models"])
        self.assertFalse(plist.exists())

    def test_macos_dry_run_shows_path_and_log_but_creates_nothing(self):
        code, out = self.quiet(self.sched("macos", dry=True).schedule)
        self.assertEqual(code, 0)
        self.assertIn("EnvironmentVariables", out)
        self.assertIn(JOB_PATH, out)
        self.assertIn("StandardOutPath", out)
        self.assertEqual(self.probed, [], "a preview starts no CLI")
        for f in CLI_FILES:
            self.assertIn(f"[dry-run] would run: {f} --version", out)
        self.assertFalse(self.thome.exists())
        self.assertFalse((self.home / "Library").exists())

    def proposal_of(self, project):
        return json.dumps({"schema": 1, "project": Path(project).as_posix()})

    def test_unschedule_deletes_the_proposal_files_and_the_old_job_log(self):
        for fn in ("model-update.applied", "model-update.log", "keep.txt"):
            (self.state / fn).write_text("x", encoding="utf-8")
        (self.state / "model-update.json").write_text(self.proposal_of(self.proj), encoding="utf-8")
        with mock.patch.dict(os.environ, {"TAGTEAM_STATE_DIR": str(self.state)}):
            self.quiet(self.sched("macos").unschedule)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["keep.txt"])

    def test_the_proposal_of_another_project_survives_an_unschedule(self):
        for fn in install.PROPOSAL_FILES:
            (self.state / fn).write_text("x", encoding="utf-8")
        (self.state / "model-update.json").write_text(self.proposal_of(self.proj.parent / "other"), encoding="utf-8")
        with mock.patch.dict(os.environ, {"TAGTEAM_STATE_DIR": str(self.state)}):
            code, out = self.quiet(self.sched("windows").unschedule)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), sorted(install.PROPOSAL_FILES))
        self.assertIn("does not name this project", out)

    def test_without_a_proposal_a_shared_state_folder_keeps_the_applied_marker_and_the_log(self):
        for fn in ("model-update.applied", "model-update.log"):
            (self.state / fn).write_text("x", encoding="utf-8")
        with mock.patch.dict(os.environ, {"TAGTEAM_STATE_DIR": str(self.state)}):  # an override: a folder others may share
            code, out = self.quiet(self.sched("windows").unschedule)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["model-update.applied", "model-update.log"])
        self.assertIn("left alone", out)

    def make_cli(self, folder, name, first_line=None):
        folder.mkdir(exist_ok=True)
        f = folder / (name + (".bat" if os.name == "nt" else ""))
        f.write_text((first_line + "\n" if first_line else "") + "x\n", encoding="utf-8", newline="\n")
        f.chmod(0o755)
        return f

    def test_cli_paths_are_the_vendor_clis_found_on_path(self):
        a, b = self.state / "a", self.state / "b"
        fa, fb = self.make_cli(a, "claude"), self.make_cli(b, "codex")
        self.make_cli(b, "other")
        models = self.proj / ".claude/tagteam/models.json"
        models.write_text(json.dumps(
            {"vendors": {"claude": {"cli": "claude"}, "openai": {"cli": "codex"}, "google": {"cli": "agy"}}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([stored(a), stored(b)])}):
            self.assertEqual(install.cli_paths(self.proj), [shutil.which("claude"), shutil.which("codex")])
            models.unlink()  # no models.json: the three known names
            self.assertEqual(len(install.cli_paths(self.proj)), 2)
            s = install.Scheduler(self.proj, "macos", self.runner, True, python="/opt/py/python3")
            self.assertEqual(s.job_path(), f"{stored(a)}:{stored(b)}:/opt/py:/usr/bin:/bin:/usr/sbin:/sbin")

    def test_a_cli_script_that_needs_node_gets_the_folder_of_node(self):
        # npm CLI in ~/.npm-global/bin, node in /opt/homebrew/bin: '#!/usr/bin/env node' fails unless node is on PATH
        cli, node = self.state / "npm-global-bin", self.state / "brew-bin"
        script = self.make_cli(cli, "codex", "#!/usr/bin/env node")
        native = self.make_cli(cli, "claude")
        self.make_cli(node, "node")
        self.assertEqual((install.env_runtime(script), install.env_runtime(native)), ("node", None))
        with mock.patch.dict(os.environ, {"PATH": str(node)}):
            s = install.Scheduler(self.proj, "macos", self.runner, True, python="/usr/bin/py", clis=[str(script), str(native)])
            self.assertEqual(s.job_path(), f"{cli}:{node}:/usr/bin:/bin:/usr/sbin:/sbin")
        for first, want in (("#!/usr/bin/env -S node --no-warnings", "node"), ("#!/usr/bin/env FOO=1 python3", "python3"),
                            ("#!/bin/sh", None), ("#!/usr/bin/env", None), ("", None)):
            f = self.make_cli(cli, "t", first)
            self.assertEqual(install.env_runtime(f), want, first)
        self.assertIsNone(install.env_runtime(cli / "missing"))

    def test_the_version_check_runs_in_an_empty_folder_with_only_the_job_path(self):
        here = os.getcwd()
        code = "import os; print(os.getcwd() + '|' + os.environ.get('PATH', '') + '|' + str(sorted(os.listdir('.'))))"
        rc, line = REAL_PROBE([sys.executable, "-c", code], "/the/job/path")
        self.assertEqual(rc, 0, line)
        cwd, path, listing = line.split("|")
        self.assertNotEqual(os.path.realpath(cwd), os.path.realpath(here))
        self.assertEqual((path, listing), ("/the/job/path", "[]"))
        self.assertEqual(REAL_PROBE([str(self.state / "no-such-cli"), "--version"], "/x")[0], 127)

    def test_schedule_starts_each_cli_with_the_job_path_and_warns_when_it_fails(self):
        code, out = self.quiet(self.sched("macos").schedule)
        self.assertEqual(code, 0)
        self.assertEqual([a for a, _ in self.probed], [[f, "--version"] for f in CLI_FILES])
        self.assertTrue(all(path == JOB_PATH for _, path in self.probed))
        self.assertIn("claude --version with that PATH: ok", out)
        self.probe_rc = 127
        code, out = self.quiet(self.sched("macos").schedule)
        self.assertEqual(code, 0, "a CLI that does not start is a warning, not a refusal to schedule")
        self.assertIn("WARN failed (127): env: node: No such file or directory", out)
        self.probed.clear()
        self.quiet(self.sched("windows").schedule)  # no PATH problem on Windows: nothing to probe
        self.assertEqual(self.probed, [])

    def test_linux_crontab_replaces_only_the_line_that_is_ours(self):
        mark = "# " + self.name()
        old_mark = "# " + self.legacy_name()  # an older per-project line is not ours to replace here
        foreign = f"0 3 * * * /usr/local/bin/backup.sh {mark}"  # somebody else's line with a similar comment
        ours = f"0 9 * * 1 cd /h && /usr/bin/py '{self.thome / 'bin/models_collect.py'}' --weekly >> /h/weekly.log 2>&1 {mark}"
        self.crontab = f"5 5 * * * other job\n{foreign}\n{ours}\n0 9 * * 1 legacy {old_mark}\n"
        self.quiet(self.sched("linux").schedule)
        written = self.calls[-1][1]
        self.assertEqual(self.calls[-1][0], ["crontab", "-"])
        lines = written.splitlines()
        self.assertEqual(lines[:3], ["5 5 * * * other job", foreign, f"0 9 * * 1 legacy {old_mark}"])
        self.assertNotIn(ours, lines)
        self.assertEqual(len(lines), 4)
        # cron's PATH is minimal and its cwd is the home folder: the job changes into the machine folder first
        self.assertTrue(lines[3].startswith(f"0 9 * * * cd {install.shlex.quote(str(self.thome))} && PATH={JOB_PATH} /usr/bin/py "), lines[3])
        self.assertIn(f"{install.shlex.quote(str(self.thome / 'bin/models_collect.py'))} --daily", lines[3])
        self.crontab = written
        self.calls.clear()
        self.quiet(self.sched("linux").remove_task)
        self.assertEqual(self.calls[-1][1], f"5 5 * * * other job\n{foreign}\n0 9 * * 1 legacy {old_mark}\n")

    def test_a_foreign_crontab_line_is_not_a_registered_machine_task(self):
        self.crontab = f"0 3 * * * /usr/local/bin/backup.sh # {self.name()}\n"
        s = self.sched("linux")
        self.assertFalse(s.is_registered())
        self.assertEqual(self.quiet(s.remove_task)[0], 0)
        self.assertEqual([c for c in self.calls if c[0] == ["crontab", "-"]], [], "nothing of ours: nothing written")

    def test_linux_cron_line_logs_to_the_machine_folder(self):
        mark = "# " + self.name()
        thome = self.state / "new home%dir"  # does not exist yet; a space and a percent sign in the path
        s = install.Scheduler(self.proj, "linux", self.runner, False, python="/usr/bin/py", clis=CLI_FILES, thome=thome)
        self.quiet(s.schedule)
        line = self.calls[-1][1].splitlines()[-1]
        words = install.shlex.split(line[len("0 9 * * * "):])
        self.assertEqual(words[words.index(">>") + 1].replace("\\%", "%"), str(thome / "weekly.log"))
        self.assertTrue(line.endswith(" 2>&1 " + mark), line)
        self.assertTrue(thome.is_dir(), "the folder of the log is made when the job is registered")

    def test_linux_dry_run_prints_the_crontab_line_and_writes_nothing(self):
        mark = "# " + self.name()
        code, out = self.quiet(self.sched("linux", dry=True).schedule)
        self.assertEqual(code, 0)
        (line,) = [ln for ln in out.splitlines() if ln.startswith("  crontab  ")]
        self.assertTrue(line.startswith(f"  crontab  0 9 * * * cd {install.shlex.quote(str(self.thome))} && PATH={JOB_PATH} /usr/bin/py ")
                        and line.endswith(f" 2>&1 {mark}"), line)
        words = install.shlex.split(line[len("  crontab  0 9 * * * "):])  # the shell command as cron would hand it to sh
        self.assertEqual(words[words.index(">>") + 1], str(self.thome / "weekly.log"))
        self.assertFalse(self.thome.exists())
        self.assertNotIn(["crontab", "-"], [c[0] for c in self.calls])

    def test_crontab_read_error_never_writes(self):
        reads = []

        def runner(argv, input_text=None):
            self.calls.append((argv, input_text))
            if argv == ["crontab", "-l"]:
                reads.append(1)
                return 1, "crontab: error while loading shared libraries"
            return 0, ""
        for op in ("schedule", "unschedule"):
            self.calls.clear()
            s = install.Scheduler(self.proj, "linux", runner, False, python="/usr/bin/py", thome=self.thome)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                code = getattr(s, op)()
            self.assertEqual(code, 1, op)
            self.assertIn("cannot read the crontab", err.getvalue())
            self.assertEqual([c for c in self.calls if c[0] == ["crontab", "-"]], [], op)
        self.assertEqual(len(reads), 2, "one read per operation")

    def test_crontab_read_once_and_percent_escaped(self):
        odd = self.state / "100%done"
        s = install.Scheduler(self.proj, "linux", self.runner, False, python="/usr/bin/py", thome=odd)
        self.quiet(s.schedule)
        self.assertEqual(sum(c[0] == ["crontab", "-l"] for c in self.calls), 1)
        line = self.calls[-1][1].splitlines()[-1]
        self.assertIn("100\\%done", line)
        self.assertNotIn("100%done", line)

    def test_remove_task_when_not_registered_is_ok(self):
        for plat in ("windows", "macos", "linux"):
            machine = FakeMachine(self.home)  # a pretend scheduler that plainly says: no such task
            s = install.Scheduler(self.proj, plat, machine, False, python="/usr/bin/py", home=self.home, uid=501, thome=self.thome)
            code, out = self.quiet(s.remove_task)
            self.assertEqual(code, 0, plat)
            self.assertIn("not registered", out)
            self.assertEqual(machine.writes(), [], plat)

    def test_a_scheduler_that_cannot_be_asked_is_not_the_same_as_a_missing_task(self):
        seen = []
        denied = lambda argv, input_text=None: seen.append(argv) or (1, "ERROR: Access is denied.")
        for plat in ("windows", "macos", "linux"):
            s = install.Scheduler(self.proj, plat, denied, False, python="/usr/bin/py", home=self.home, uid=501, thome=self.thome)
            with self.assertRaises(install.CronReadError, msg=plat):
                self.quiet(s.remove_task)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self.quiet(s.unschedule)[0], 1, plat)  # reported, nothing deleted
        self.assertFalse(any(a[:2] in (["schtasks", "/Delete"], ["launchctl", "bootout"], ["crontab", "-"]) for a in seen))

    def test_unschedule_deletes_proposal_files_and_uses_delete_argv(self):
        for fn in ("model-update.applied", "keep.txt"):
            (self.state / fn).write_text("x", encoding="utf-8")
        (self.state / "model-update.json").write_text(self.proposal_of(self.proj), encoding="utf-8")
        with mock.patch.dict(os.environ, {"TAGTEAM_STATE_DIR": str(self.state)}):
            code, _ = self.quiet(self.sched("windows").unschedule)
        self.assertEqual(code, 0)
        self.assertIn(["schtasks", "/Delete", "/TN", self.name(), "/F"], [c[0] for c in self.calls])
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["keep.txt"])

    def test_unschedule_deletes_proposal_files_from_the_new_state_folder(self):
        shutil.copy(REAL_STATE, self.proj / ".claude/tagteam/state.py")
        subprocess.run(["git", "-C", str(self.proj), "init", "-q"], check=True, capture_output=True)
        new = self.proj / ".tagteam"
        new.mkdir()
        old = self.proj / ".git/tagteam"
        old.mkdir()
        for folder in (new, old):
            (folder / "keep.txt").write_text("x", encoding="utf-8")
            (folder / "model-update.json").write_text(self.proposal_of(self.proj), encoding="utf-8")
        (new / "model-update.log").write_text("x", encoding="utf-8")
        with mock.patch.dict(os.environ):
            os.environ.pop("TAGTEAM_STATE_DIR", None)
            self.assertEqual(install.installed_state_dir(self.proj), self.proj / ".tagteam")
            code, out = self.quiet(self.sched("windows").unschedule)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(p.name for p in new.iterdir()), ["keep.txt"])
        self.assertIn(str(new / "model-update.json"), out)
        self.assertTrue((old / "model-update.json").exists())  # the old location is not this command's business

    def test_installed_state_dir_is_none_without_an_installed_state_py(self):
        (self.proj / ".claude/tagteam/state.py").unlink()
        self.assertIsNone(install.installed_state_dir(self.proj))

    def test_main_flags(self):
        machine = FakeMachine(self.home)
        calls = []
        def runner(argv, input_text=None):
            calls.append(argv)
            return machine(argv, input_text)
        with mock.patch.dict(os.environ, {"TAGTEAM_HOME": str(self.thome)}), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(install.main([str(self.proj), "--schedule", "--dry-run"], runner, "linux"), 0)
            self.assertEqual(install.main([str(self.proj), "--schedule"], runner, "windows"), 0)
            self.assertEqual(install.main([str(self.proj), "--unschedule", "--yes"], runner, "windows"), 0)
        self.assertIn("[dry-run] crontab -", out.getvalue())
        self.assertEqual([c[:2] for c in calls if c[0] == "schtasks" and c[1] in ("/Create", "/Delete")],
                         [["schtasks", "/Create"], ["schtasks", "/Delete"]])
        self.assertFalse((self.proj / "AGENTS.md").exists(), "schedule-only must not reinstall")
        self.assertFalse((self.thome / "bin").exists(), "the last project went: the machine task and the copy go with it")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            install.main([str(self.proj), "--dry-run"])

    def test_schedule_without_installed_collector_fails_without_registering(self):
        (self.proj / ".claude/tagteam/models_collect.py").unlink()
        calls = []
        runner = lambda argv, input_text=None: calls.append(argv) or (0, "")
        src = self._tmp.name + "/nosrc"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = install.main([str(self.proj), "--schedule", "--source", src], runner, "windows")
        self.assertEqual((code, calls), (1, []))

    def test_retired_skill_is_absent_from_template(self):
        self.assertFalse(SKILL.exists())


class InstallRecordTests(unittest.TestCase):
    """install.json (tracked: which template) and install.local.json (ignored: this machine's checkout)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.src = build_source(self.base / "src")
        self.dst = self.base / "proj"
        self.dst.mkdir()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for k in ("TAGTEAM_AA_API_KEY", "TAGTEAM_CONFIG_DIR", "TAGTEAM_STATE_DIR"):
            os.environ.pop(k, None)
        self.record, self.local = self.dst / install.RECORD_REL, self.dst / install.RECORD_LOCAL_REL

    def git(self, *args, where=None):
        out = subprocess.run(["git", "-C", str(where or self.src), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                              "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True)
        return out.stdout.strip()

    def make_repo(self, where=None):
        where = where or self.src
        self.git("init", "-q", where=where)
        self.git("add", ".", where=where)
        self.git("commit", "-q", "-m", "one", where=where)
        return self.git("rev-parse", "HEAD", where=where)

    def commit_again(self, where=None):
        (where or self.src).joinpath("harness/skills/s1/SKILL.md").write_text("skill two", encoding="utf-8")
        self.git("commit", "-q", "-am", "two", where=where)
        return self.git("rev-parse", "HEAD", where=where)

    def run_main(self, *argv, src=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = install.main([str(self.dst), "--source", str(src or self.src), *argv])
        return code, out.getvalue(), err.getvalue()

    def rec(self, path=None):
        return json.loads((path or self.record).read_text(encoding="utf-8"))

    def test_the_record_holds_the_template_commit_and_this_machines_checkout(self):
        first = self.make_repo()
        code, out, err = self.run_main("--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.rec(), {"template": {"commit": first, "tag": None, "describe": self.git("describe", "--always"),
                                                   "dirty": False}, "vcs": "none"})
        self.assertEqual(self.rec(self.local), {"checkout": self.src.as_posix()})  # outside the project: absolute, with /
        self.assertRegex(out, r"created\s+\.claude/tagteam/install\.json")
        self.assertRegex(out, r"created\s+\.claude/tagteam/install\.local\.json")
        ignored = (self.dst / ".gitignore").read_text(encoding="utf-8").split()
        self.assertIn(install.RECORD_LOCAL_REL, ignored)
        self.assertNotIn(install.RECORD_REL, ignored)  # install.json is committed
        self.assertNotIn("\\\\", self.local.read_text(encoding="utf-8"))

    def test_an_exact_tag_is_recorded_and_otherwise_null(self):
        self.make_repo()
        self.git("tag", "v1")
        self.run_main("--yes")
        self.assertEqual((self.rec()["template"]["tag"], self.rec()["template"]["describe"]), ("v1", "v1"))
        self.commit_again()
        self.run_main("--yes", "--update")
        self.assertIsNone(self.rec()["template"]["tag"])
        self.assertRegex(self.rec()["template"]["describe"], r"^v1-1-g[0-9a-f]+$")

    def test_updates_keep_the_files_until_the_checkout_moves(self):
        first = self.make_repo()
        self.run_main("--yes")
        before = (self.record.read_bytes(), self.local.read_bytes())
        for _ in range(2):
            code, out, err = self.run_main("--yes", "--update")
            self.assertRegex(out, r"kept\s+\.claude/tagteam/install\.json")
            self.assertRegex(out, r"kept\s+\.claude/tagteam/install\.local\.json")
            self.assertEqual((self.record.read_bytes(), self.local.read_bytes()), before)
        second = self.commit_again()
        code, out, err = self.run_main("--yes", "--update")
        self.assertEqual(self.rec()["template"]["commit"], second)
        self.assertRegex(out, r"updated\s+\.claude/tagteam/install\.json")
        self.assertRegex(out, r"kept\s+\.claude/tagteam/install\.local\.json")
        self.assertNotIn("not newer", err)
        self.git("reset", "-q", "--hard", first)  # the checkout went back
        code, out, err = self.run_main("--yes", "--update")
        self.assertEqual(code, 0)
        self.assertIn("is not newer than the recorded", err)
        self.assertEqual(self.rec()["template"]["commit"], first)

    def test_a_template_that_is_not_a_git_checkout_gets_a_record_without_a_commit(self):
        code, out, err = self.run_main("--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.rec(), {"template": {"commit": None, "tag": None, "describe": None, "dirty": False},
                                      "vcs": "none"})
        self.assertIn("not a git checkout", err)
        self.make_repo()
        with mock.patch.object(install, "git_says", return_value=(None, "", "")):  # git cannot be run at all
            code, out, err = self.run_main("--yes", "--update")
        self.assertEqual((code, self.rec()["template"]["commit"]), (0, None))

    def test_uncommitted_changes_in_the_checkout_are_flagged(self):
        self.make_repo()
        (self.src / "harness/skills/s1/SKILL.md").write_text("edited", encoding="utf-8")
        code, out, err = self.run_main("--yes")
        self.assertTrue(self.rec()["template"]["dirty"])
        self.assertTrue(self.rec()["template"]["describe"].endswith("-dirty"))
        self.assertIn("uncommitted changes", err)

    def test_a_checkout_inside_the_project_is_recorded_as_a_path_from_the_project(self):
        inside = build_source(self.dst / "vendor/tagteam")
        (inside / "install.py").write_text("# the installer", encoding="utf-8")
        self.make_repo(inside)
        code, out, err = self.run_main("--yes", src=inside)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.rec(self.local), {"checkout": "vendor/tagteam"})
        self.assertNotIn(str(self.base), self.record.read_text(encoding="utf-8") + self.local.read_text(encoding="utf-8"))
        code, out, err = self.run_main("--check", src=inside)
        self.assertNotIn("holds no install.py", out)

    def test_a_linked_record_file_is_refused_and_nothing_is_written(self):
        (self.dst / ".claude/tagteam").mkdir(parents=True)
        real = self.dst / "elsewhere.json"
        real.write_text("{}", encoding="utf-8")
        try:
            os.link(real, self.record)
        except OSError:
            self.skipTest("cannot create hard links here")
        before = {p.relative_to(self.dst).as_posix() for p in self.dst.rglob("*")}
        code, out, err = self.run_main("--yes")
        self.assertEqual(code, 1)
        self.assertIn("hard links; tagteam does not replace it; nothing was written", err)
        self.assertEqual({p.relative_to(self.dst).as_posix() for p in self.dst.rglob("*")}, before)
        self.assertEqual(real.read_text(encoding="utf-8"), "{}")

    def check(self, *extra, src=None):
        return self.run_main("--check", *extra, src=src)

    def test_check_says_which_version_is_installed_and_how_far_the_checkout_is_ahead(self):
        first = self.make_repo()
        self.run_main("--yes")
        code, out, err = self.check()
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"note\s+installed [0-9a-f]{7} / checkout [0-9a-f]{7}\n")
        self.commit_again()
        out = self.check()[1]
        self.assertRegex(out, r"installed [0-9a-f]{7} / checkout [0-9a-f]{7} \(1 commits newer\)")
        self.assertIn(first[:7], out)

    def test_check_warns_about_a_missing_record_and_a_checkout_that_moved_and_fails_on_a_broken_one(self):
        self.make_repo()
        self.run_main("--yes")
        self.local.unlink()
        out = self.check()[1]
        self.assertIn("WARN     .claude/tagteam/install.local.json is missing; run install.py", out)
        self.record.unlink()
        out = self.check()[1]
        self.assertIn("WARN     .claude/tagteam/install.json is missing; run install.py", out)
        self.assertNotIn("installed ", out.split("check:")[0].replace("installed 0", ""))
        self.local.write_text(json.dumps({"checkout": "nowhere/tagteam"}), encoding="utf-8")
        out = self.check()[1]
        self.assertRegex(out, r"WARN     .*install\.local\.json: checkout 'nowhere/tagteam' holds no install\.py")
        other = build_source(self.base / "other")
        (other / "install.py").write_text("# another checkout", encoding="utf-8")
        self.local.write_text(json.dumps({"checkout": other.as_posix()}), encoding="utf-8")
        self.assertRegex(self.check()[1], r"note\s+\.claude/tagteam/install\.local\.json names .*other; this check runs from")
        self.record.write_text("{broken", encoding="utf-8")
        code, out, err = self.check()
        self.assertEqual(code, 1)
        self.assertIn("ERROR    .claude/tagteam/install.json is not usable (JSONDecodeError); run install.py", out)
        self.record.write_text('{"template": []}', encoding="utf-8")
        self.assertEqual(self.check()[0], 1)

    def test_check_rejects_an_install_json_without_the_required_fields(self):
        self.make_repo()
        self.run_main("--yes")
        good = self.rec()["template"]
        sha = "a" * 40
        cases = [("null", {"template": None}, "template is not an object"), ("empty", {"template": {}}, "template.commit is missing"),
                 ("no dirty", {"template": {k: v for k, v in good.items() if k != "dirty"}}, "template.dirty is missing"),
                 ("short commit", {"template": dict(good, commit="abc")}, "template.commit has a wrong type or value"),
                 ("commit number", {"template": dict(good, commit=5)}, "template.commit has a wrong type or value"),
                 ("tag number", {"template": dict(good, tag=1)}, "template.tag has a wrong type or value"),
                 ("dirty text", {"template": dict(good, dirty="no")}, "template.dirty has a wrong type or value"),
                 ("no template", {"other": 1}, "is not usable (KeyError)"), ("a list", [], "is not usable (TypeError)")]
        for name, data, why in cases:
            with self.subTest(name):
                self.record.write_text(json.dumps(data), encoding="utf-8")
                code, out, err = self.check()
                self.assertEqual(code, 1, out)
                self.assertIn(why, out)
                self.assertNotIn("installed None", out)
        self.record.write_text(json.dumps({"template": dict(good, commit=sha, describe="x", tag=None)}), encoding="utf-8")
        self.assertEqual(self.check()[0], 0)  # a well-formed record that this checkout does not know is not an error
        self.record.write_text(json.dumps({"template": {"commit": None, "tag": None, "describe": None, "dirty": False}}), encoding="utf-8")
        code, out, err = self.check()  # the documented record of a template that is not a git checkout
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"installed unknown / checkout")

    def test_check_warns_about_an_unusable_install_local_json(self):
        self.make_repo()
        self.run_main("--yes")
        for text in ('{"checkout": 3}', '{"checkout": ""}', "{}", "[1]", "{broken"):
            self.local.write_text(text, encoding="utf-8")
            code, out, err = self.check()
            self.assertEqual(code, 0, out)
            self.assertRegex(out, r"WARN     \.claude/tagteam/install\.local\.json (is not usable|cannot be read)", text)

    def test_an_install_record_path_that_is_not_a_regular_file_stops_the_install_before_any_write(self):
        (self.dst / ".claude/tagteam").mkdir(parents=True)
        for kind in ("directory", "fifo"):
            with self.subTest(kind):
                if kind == "directory":
                    self.record.mkdir()
                else:
                    self.record.rmdir()
                    if not hasattr(os, "mkfifo"):
                        self.skipTest("no FIFOs here")
                    os.mkfifo(self.record)
                before = {p.relative_to(self.dst).as_posix() for p in self.dst.rglob("*")}
                code, out, err = self.run_main("--yes")
                self.assertEqual(code, 1)
                self.assertIn("is not a regular file; tagteam does not replace it; nothing was written", err)
                self.assertEqual({p.relative_to(self.dst).as_posix() for p in self.dst.rglob("*")}, before)
        if hasattr(os, "mkfifo"):  # --check must not wait on it either
            self.assertIn("cannot be read (not a regular file)", self.check()[1])

    def test_check_does_not_choke_on_a_directory_where_a_record_belongs(self):
        (self.dst / ".claude/tagteam/install.json").mkdir(parents=True)
        code, out, err = self.check()
        self.assertEqual(code, 1)
        self.assertIn("ERROR    .claude/tagteam/install.json cannot be read (not a regular file)", out)

    def git_project(self):
        self.git("init", "-q", where=self.dst)

    def test_a_negated_ignore_rule_for_the_local_record_is_repaired(self):
        self.make_repo()
        self.git_project()
        rule = install.RECORD_LOCAL_REL
        (self.dst / ".gitignore").write_text(f"{rule}\n!{rule}\n", encoding="utf-8")
        code, out, err = self.run_main("--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(subprocess.run(["git", "-C", str(self.dst), "check-ignore", "-q", rule]).returncode, 0)
        self.assertEqual((self.dst / ".gitignore").read_text(encoding="utf-8").splitlines()[-1], rule)

    def test_a_rule_of_higher_precedence_is_reported(self):
        self.make_repo()
        self.git_project()
        (self.dst / ".claude/tagteam").mkdir(parents=True)
        (self.dst / ".claude/tagteam/.gitignore").write_text("!install.local.json\n", encoding="utf-8")
        code, out, err = self.run_main("--yes")
        self.assertEqual(code, 0, err)
        self.assertIn(f"git still does not ignore {install.RECORD_LOCAL_REL}", err)

    def test_a_tracked_local_record_is_left_alone_and_the_other_record_is_still_written(self):
        self.make_repo()
        self.git_project()
        self.local.parent.mkdir(parents=True)
        self.local.write_text('{"checkout": "committed/by/mistake"}\n', encoding="utf-8")
        self.git("add", "-f", install.RECORD_LOCAL_REL, where=self.dst)
        self.git("commit", "-q", "-m", "oops", where=self.dst)
        code, out, err = self.run_main("--yes")
        self.assertEqual(code, 0, err)
        self.assertIn(f"{install.RECORD_LOCAL_REL} is tracked by git", err)
        self.assertEqual(self.local.read_text(encoding="utf-8"), '{"checkout": "committed/by/mistake"}\n')
        self.assertEqual(self.rec()["template"]["commit"], self.git("rev-parse", "HEAD"))
        self.assertNotRegex(out, r"(created|updated|kept)\s+\.claude/tagteam/install\.local\.json")
        with mock.patch.object(install, "git_tracking", return_value="unknown"):  # git cannot say: the same
            self.local.unlink()
            code, out, err = self.run_main("--yes", "--update")
        self.assertIn("cannot be checked", err)
        self.assertFalse(self.local.exists())


FAKE_P4 = r'''import os, sys, time
args = sys.argv[1:]
with open(os.environ["FAKE_P4_LOG"], "a", encoding="utf-8") as f:
    f.write(" ".join(args) + "\n")
mode = os.environ.get("FAKE_P4_MODE", "workspace")
if args == ["set", "-q"]:
    if mode == "hang-set":
        time.sleep(60)
    if mode != "noport":
        print("P4PORT=ssl:p4.example.invalid:1666 (set)")
    print("P4USER=bob (enviro)")
    if os.environ.get("FAKE_P4_CONFIG"):
        print("P4CONFIG=" + os.environ["FAKE_P4_CONFIG"])
    if mode == "badconfig":  # a byte that is not UTF-8
        sys.stdout.flush()
        sys.stdout.buffer.write(b"P4CONFIG=\xff.cfg\n")
    sys.exit(0)
if args == ["-ztag", "info"]:
    if mode == "hang":
        time.sleep(60)
    if mode == "unreachable":
        sys.stderr.write("Perforce client error:\n\tConnect to server failed; check $P4PORT.\n")
        sys.exit(1)
    print("... userName bob")
    if mode in ("noclient", "badconfig"):
        print("... clientName *unknown*")
        sys.exit(0)
    print("... clientName ws1")
    if mode == "badroot":  # the root itself, then a byte that is not UTF-8
        sys.stdout.flush()
        sys.stdout.buffer.write(b"... clientRoot " + os.environ["FAKE_P4_ROOT"].encode("utf-8") + b"\xff\n")
        sys.exit(0)
    print("... clientRoot " + (os.environ["FAKE_P4_OTHER"] if mode == "outside" else os.environ["FAKE_P4_ROOT"]))
    print("... serverAddress p4.example.invalid:1666")
    sys.exit(0)
sys.stderr.write("fake p4: unexpected " + " ".join(args) + "\n")
sys.exit(3)
'''


class VcsTests(unittest.TestCase):
    """The project's version control: detection, --vcs, the record, AGENTS.md slots, the cycle skill's vcs.md, --check."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.src = build_source(self.base / "src")
        self.dst = self.base / "proj"
        self.dst.mkdir()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for k in ("TAGTEAM_AA_API_KEY", "TAGTEAM_CONFIG_DIR", "TAGTEAM_STATE_DIR", "P4CONFIG", "P4PORT", "FAKE_P4_CONFIG"):
            os.environ.pop(k, None)
        self.record = self.dst / install.RECORD_REL
        self.p4log = self.base / "p4.log"

    def fake_p4(self, mode="workspace"):
        script = self.base / "fake_p4.py"
        script.write_text(FAKE_P4, encoding="utf-8")
        other = self.base / "elsewhere"
        other.mkdir(exist_ok=True)
        os.environ.update({"TAGTEAM_CLI_P4": json.dumps([sys.executable, str(script)]), "FAKE_P4_MODE": mode,
                           "FAKE_P4_LOG": str(self.p4log), "FAKE_P4_ROOT": str(self.dst), "FAKE_P4_OTHER": str(other)})

    def p4_calls(self):
        return self.p4log.read_text(encoding="utf-8").splitlines() if self.p4log.exists() else []

    def git_init(self):
        subprocess.run(["git", "-C", str(self.dst), "init", "-q"], check=True, capture_output=True)

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = install.main([str(self.dst), "--source", str(self.src), "--yes", *argv])
        return code, out.getvalue(), err.getvalue()

    def check(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = install.main([str(self.dst), "--source", str(self.src), "--check"])
        return code, out.getvalue()

    def rec(self):
        return json.loads(self.record.read_text(encoding="utf-8"))

    def files(self):
        return {p.relative_to(self.dst).as_posix() for p in self.dst.rglob("*") if ".git" not in p.relative_to(self.dst).parts}

    def skill(self, root=".claude/skills"):
        return (self.dst / root / "cycle/vcs.md").read_bytes()

    def source_skill(self, tool):
        return (self.src / "harness/vcs" / tool / "vcs.md").read_bytes()

    # ---- detection

    def test_a_git_folder_is_recorded_as_git_and_gets_the_git_rules(self):
        self.git_init()
        code, out, err = self.run_main()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.rec()["vcs"], "git")
        agents = (self.dst / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("intro v2\n   git isolation\n\n## 5. Commit\n\n- git commit rule\n  second line\n\n## Project policy", agents)
        self.assertNotIn("{{vcs:", agents)
        self.assertEqual(self.skill(), self.source_skill("git"))
        self.assertTrue((self.dst / ".gitignore").is_file())
        self.assertFalse((self.dst / install.P4_IGNORE).exists())

    def test_a_perforce_workspace_is_recorded_and_gets_p4ignore_instead_of_gitignore(self):
        self.fake_p4("workspace")
        code, out, err = self.run_main()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.rec()["vcs"], "perforce")
        self.assertEqual(self.p4_calls(), ["set -q", "-ztag info"])
        self.assertEqual(self.skill(), self.source_skill("perforce"))
        self.assertIn("   perforce isolation\n", (self.dst / "AGENTS.md").read_text(encoding="utf-8"))
        self.assertFalse((self.dst / ".gitignore").exists())
        ignored = (self.dst / install.P4_IGNORE).read_text(encoding="utf-8").split()
        for rel in install.LOCAL_IGNORES + (install.STATE_IGNORE,):
            self.assertIn(rel, ignored)
        self.assertIn(install.P4_IGNORE_NOTE, out)

    def test_a_folder_with_neither_tool_is_none(self):
        code, out, err = self.run_main()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.rec()["vcs"], "none")
        self.assertEqual(self.skill(), self.source_skill("none"))
        self.assertEqual(self.p4_calls(), [])

    def test_a_client_root_elsewhere_or_no_client_is_not_perforce(self):
        for mode in ("outside", "noclient"):
            with self.subTest(mode):
                self.fake_p4(mode)
                self.assertEqual(install.detect_vcs(self.dst)[0], "none")
        sibling = self.base / "proj2"  # a sibling whose name starts with the root's is not inside it
        sibling.mkdir()
        self.fake_p4("workspace")
        self.assertEqual(install.detect_p4(sibling)[0], "no")
        (self.dst / "sub").mkdir()
        self.assertEqual(install.detect_p4(self.dst / "sub")[0], "yes")

    def p4config(self):
        """A P4CONFIG file above the project, named by p4 set."""
        os.environ["FAKE_P4_CONFIG"] = ".p4config"
        (self.base / ".p4config").write_text("P4CLIENT=ws1\n", encoding="utf-8")

    def test_both_tools_stop_before_any_write(self):
        self.git_init()
        self.fake_p4("unreachable")
        self.p4config()
        before = self.files()
        code, out, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("is both a git work tree and a Perforce workspace; tagteam installs the rules of one tool: re-run with "
                      "--vcs git, --vcs perforce or --vcs none; nothing was written", err)
        self.assertEqual(self.files(), before)
        self.assertNotIn("-ztag info", self.p4_calls())

    def test_a_stop_leaves_no_new_target_folder_behind(self):
        def at(target):
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                code = install.main([str(target), "--source", str(self.src), "--yes"])
            return code, err.getvalue()

        self.git_init()
        cases = {"both": (lambda: (self.fake_p4("unreachable"), self.p4config()), self.dst / "new/deeper",
                          "is both a git work tree and a Perforce workspace"),
                 "unknown": (lambda: os.environ.pop("FAKE_P4_CONFIG"), self.base / "new/deeper",
                             "cannot tell the project's version control"),
                 "fragment": (lambda: (os.environ.update(TAGTEAM_CLI_P4="[]"), shutil.rmtree(self.src / "harness/vcs/none")),
                              self.base / "new/deeper", "harness/vcs/none/agents.md is missing")}
        for name, (prepare, target, why) in cases.items():
            with self.subTest(name):
                prepare()
                code, err = at(target)
                self.assertEqual(code, 1, err)
                self.assertIn(why, err)
                self.assertIn("nothing was written", err)
                self.assertFalse(target.parent.exists(), name)  # neither the target nor the folder made for it
        build_source(self.src)  # the fragments are back: the same new folder is installed
        code, err = at(self.base / "new/deeper")
        self.assertEqual(code, 0, err)
        self.assertTrue((self.base / "new/deeper/AGENTS.md").is_file())

    def test_only_a_plain_p4config_name_is_a_local_marker(self):
        (self.base / "x").mkdir()
        (self.base / "x/p4.cfg").write_text("P4CLIENT=ws1\n", encoding="utf-8")
        absolute = self.base / "abs.cfg"
        absolute.write_text("P4CLIENT=ws1\n", encoding="utf-8")
        for value in (str(absolute), "../x/p4.cfg", "x/p4.cfg", ".", ".."):
            with self.subTest(value):
                os.environ["P4CONFIG"] = value
                self.assertEqual(install.detect_p4(self.dst), ("no", "p4 not found"))
        os.environ["P4CONFIG"] = "p4.cfg"
        (self.dst / "p4.cfg").write_text("P4CLIENT=ws1\n", encoding="utf-8")
        self.assertEqual(install.detect_p4(self.dst)[0], "yes")

    def test_an_empty_environment_value_overrides_p4_set(self):
        self.fake_p4("noclient")
        self.p4config()  # p4 set names .p4config, and the file is there
        self.assertEqual(install.detect_vcs(self.dst)[0], "perforce")
        os.environ["P4CONFIG"] = ""
        self.assertEqual(install.detect_vcs(self.dst), ("none", "no Perforce client here"))  # the server was asked
        self.p4log.unlink()
        os.environ["P4PORT"] = ""
        self.assertEqual(install.detect_vcs(self.dst), ("none", "P4PORT is not set"))
        self.assertEqual(self.p4_calls(), ["set -q"])

    def test_p4_output_that_is_not_utf8_is_not_used_for_a_path(self):
        (self.dst / "�.cfg").write_text("P4CLIENT=ws1\n", encoding="utf-8")  # what the replaced name would find
        self.fake_p4("badconfig")
        self.assertEqual(install.detect_vcs(self.dst), ("none", "no Perforce client here"))
        self.fake_p4("badroot")
        self.assertEqual(install.detect_vcs(self.dst), ("unknown", "the Perforce client root is not readable as UTF-8"))

    def test_a_git_project_never_asks_the_perforce_server(self):
        self.git_init()
        for mode in ("workspace", "hang", "unreachable"):  # a P4PORT is set (p4 set), the server would say "inside"
            with self.subTest(mode):
                self.p4log.unlink(missing_ok=True)
                self.fake_p4(mode)
                started = time.monotonic()
                self.assertEqual(install.detect_vcs(self.dst), ("git", "a git work tree"))
                self.assertLess(time.monotonic() - started, 5)
                self.assertEqual(self.p4_calls(), ["set -q"])
        self.p4log.unlink()
        self.fake_p4("workspace")
        code, out, err = self.run_main()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.rec()["vcs"], "git")
        self.assertNotIn("-ztag info", self.p4_calls())

    def test_a_p4_set_that_hangs_in_a_git_project_is_git(self):
        self.git_init()
        self.fake_p4("hang-set")
        with mock.patch.object(install, "P4_TIMEOUT", 1):
            self.assertEqual(install.detect_vcs(self.dst)[0], "git")
        self.assertEqual(self.p4_calls(), ["set -q"])

    def test_a_p4_that_hangs_stops_within_the_time_limit(self):
        for mode, call in (("hang", "p4 -ztag info"), ("hang-set", "p4 set -q")):
            with self.subTest(mode):
                self.p4log.unlink(missing_ok=True)
                self.fake_p4(mode)
                before = self.files()
                started = time.monotonic()
                with mock.patch.object(install, "P4_TIMEOUT", 1):
                    code, out, err = self.run_main()
                self.assertLess(time.monotonic() - started, 15)
                self.assertEqual(code, 1)
                self.assertIn(f"cannot tell the project's version control ({call} gave no answer within 1 s); re-run with --vcs", err)
                self.assertEqual(self.files(), before)
                if mode == "hang-set":
                    self.assertEqual(self.p4_calls(), ["set -q"])  # no server call after a local one that hung

    def test_an_unreachable_server_stops_with_its_message(self):
        self.fake_p4("unreachable")
        before = self.files()
        code, out, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("cannot tell the project's version control (Perforce client error:); re-run with --vcs git", err)
        self.assertEqual(self.files(), before)

    def test_a_p4config_file_is_perforce_without_asking_the_server(self):
        self.fake_p4("unreachable")  # the server would fail: it must not be asked
        os.environ["FAKE_P4_CONFIG"] = ".p4config"
        (self.base / ".p4config").write_text("P4CLIENT=ws1\n", encoding="utf-8")  # in a folder above the project
        code, out, err = self.run_main()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.rec()["vcs"], "perforce")
        self.assertNotIn("-ztag info", self.p4_calls())
        self.assertIn("set -q", self.p4_calls())

    def test_a_p4config_from_the_environment_counts_even_without_p4(self):
        os.environ["P4CONFIG"] = "p4.cfg"
        (self.dst / "p4.cfg").write_text("P4CLIENT=ws1\n", encoding="utf-8")
        self.assertEqual(install.detect_vcs(self.dst)[0], "perforce")
        os.environ["P4CONFIG"] = "absent.cfg"
        self.assertEqual(install.detect_vcs(self.dst), ("none", "p4 not found"))

    def test_no_p4port_means_no_server_call(self):
        self.fake_p4("noport")
        self.assertEqual(install.detect_vcs(self.dst), ("none", "P4PORT is not set"))
        self.assertEqual(self.p4_calls(), ["set -q"])
        os.environ["P4PORT"] = "ssl:p4.example.invalid:1666"  # the environment wins over p4 set
        self.assertEqual(install.detect_vcs(self.dst)[0], "perforce")

    def test_an_empty_override_means_no_p4_and_the_path_is_not_searched(self):
        os.environ["TAGTEAM_CLI_P4"] = "[]"
        with mock.patch.object(install.shutil, "which", side_effect=AssertionError("PATH searched for p4")):
            self.assertIsNone(install.p4_argv())
            self.assertEqual(install.detect_p4(self.dst), ("no", "p4 not found"))

    def test_p4_fields_reads_both_output_shapes(self):
        self.assertEqual(install.p4_fields("P4PORT=ssl:h:1666 (set)\nP4CONFIG=.p4config (config 'noconfig')\nP4USER=bob\n"),
                         {"P4PORT": "ssl:h:1666", "P4CONFIG": ".p4config", "P4USER": "bob"})
        self.assertEqual(install.p4_fields("... clientName ws\n... clientRoot C:\\a b\\c\n"),
                         {"clientName": "ws", "clientRoot": "C:\\a b\\c"})

    def test_git_without_an_answer_still_counts_when_a_git_folder_is_there(self):
        self.git_init()
        with mock.patch.object(install, "git_says", return_value=(None, "", "")):
            self.assertTrue(install.detect_git(self.dst))
            self.assertFalse(install.detect_git(self.base / "src"))
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.base / "missing.git")}):
            self.assertFalse(install.detect_git(self.base / "src"))  # GIT_DIR alone is no sign

    # ---- --vcs and the record

    def test_vcs_beats_detection_even_when_both_tools_are_there(self):
        self.git_init()
        self.fake_p4("workspace")
        self.p4config()
        code, out, err = self.run_main("--vcs", "perforce")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.rec()["vcs"], "perforce")
        self.assertEqual(self.p4_calls(), [])

    def test_a_recorded_tool_is_used_and_p4_is_not_called(self):
        self.run_main("--vcs", "none")
        self.fake_p4("hang")  # detection would stop the update
        code, out, err = self.run_main("--update")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.rec()["vcs"], "none")
        self.assertEqual(self.p4_calls(), [])
        self.assertNotIn("version control: was", out)

    def test_switching_the_tool_replaces_vcs_md_and_says_so(self):
        self.git_init()
        self.run_main()
        self.assertEqual(self.skill(), self.source_skill("git"))
        code, out, err = self.run_main("--update", "--vcs", "none")
        self.assertEqual(code, 0, err)
        self.assertIn("note: version control: was git, now none", out)
        for root in install.SKILL_ROOTS:
            self.assertEqual(self.skill(root), self.source_skill("none"), root)
            self.assertEqual([p.name for p in (self.dst / root / "cycle").iterdir()], ["vcs.md"])
        self.assertIn("   none isolation\n", (self.dst / "AGENTS.md").read_text(encoding="utf-8"))
        self.assertEqual(self.rec()["vcs"], "none")

    def test_an_update_of_an_install_without_a_vcs_field_detects_the_tool(self):
        self.git_init()
        self.run_main()
        doc = self.rec()
        del doc["vcs"]
        self.record.write_text(json.dumps(doc), encoding="utf-8")
        code, out, err = self.run_main("--update")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.rec()["vcs"], "git")
        self.assertNotIn("version control: was", out)

    def test_vcs_is_refused_where_nothing_is_installed(self):
        for extra in (["--check"], ["--repair-hooks"], ["--unschedule"], ["--schedule", "--dry-run"]):
            with self.subTest(extra), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                install.main([str(self.dst), "--vcs", "git", *extra])
            self.assertEqual(cm.exception.code, 2)

    # ---- fragments and rendering

    def test_both_skill_roots_get_one_identical_vcs_md(self):
        self.git_init()
        self.run_main()
        first, second = (self.dst / root / "cycle/vcs.md" for root in install.SKILL_ROOTS)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(install.skill_copy_errors(self.dst), [])

    def test_vcs_md_is_byte_equal_in_both_roots_whatever_line_endings_were_there(self):
        self.run_main()
        text = fragment_skill("none")
        for first_ending, second_ending in (("\n", "\r\n"), ("\r\n", "\n")):
            with self.subTest(first=repr(first_ending)):
                first, second = (self.dst / root / "cycle/vcs.md" for root in install.SKILL_ROOTS)
                first.write_bytes(text.replace("\n", first_ending).encode("utf-8"))
                second.write_bytes(text.replace("\n", second_ending).encode("utf-8"))
                code, out, err = self.run_main("--update")
                self.assertEqual(code, 0, err)
                self.assertEqual(first.read_bytes(), text.replace("\n", first_ending).encode("utf-8"))  # kept
                self.assertEqual(second.read_bytes(), first.read_bytes())
                self.assertEqual(install.skill_copy_errors(self.dst), [])
                self.assertNotIn("skills:", self.check()[1])

    def test_a_template_from_before_the_fragments_installs_as_today(self):
        shutil.rmtree(self.src / "harness/vcs")
        (self.src / "AGENTS.md.template").write_text(LEGACY_AGENTS, encoding="utf-8")
        code, out, err = self.run_main()
        self.assertEqual(code, 0, err)
        self.assertEqual((self.dst / "AGENTS.md").read_text(encoding="utf-8"), LEGACY_AGENTS)
        for root in install.SKILL_ROOTS:
            self.assertFalse((self.dst / root / "cycle").exists(), root)
        self.assertEqual(self.rec()["vcs"], "none")

    def test_fragments_of_another_tool_only_stop_the_install_before_any_write(self):
        shutil.rmtree(self.src / "harness/vcs/none")
        before = self.files()
        code, out, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("error: harness/vcs/none/agents.md is missing in the template; nothing was written", err)
        self.assertEqual(self.files(), before)

    def test_template_defects_stop_the_install_before_any_write(self):
        agents = self.src / "harness/vcs/none/agents.md"
        template = self.src / "AGENTS.md.template"
        cases = [
            ("no vcs.md", lambda: (self.src / "harness/vcs/none/vcs.md").unlink(), "harness/vcs/none/vcs.md is missing"),
            ("slot missing", lambda: agents.write_text("<!-- slot: isolation -->\nx\n", encoding="utf-8"),
             "the version-control fragment has no slot commit"),
            ("slot unused", lambda: agents.write_text(fragment_agents("none") + "<!-- slot: extra -->\ny\n", encoding="utf-8"),
             "the version-control fragment has the slot extra, which the template does not use"),
            ("left over", lambda: template.write_text(TEMPLATE_AGENTS.replace("intro v2", "see {{vcs:commit}} here"),
                                                      encoding="utf-8"), "a {{vcs: placeholder is left"),
            ("text first", lambda: agents.write_text("stray\n" + fragment_agents("none"), encoding="utf-8"),
             "agents.md has text before its first slot line"),
            ("slot twice", lambda: agents.write_text(fragment_agents("none") + "<!-- slot: commit -->\ny\n", encoding="utf-8"),
             "agents.md names the slot commit twice"),
            ("below policy", lambda: template.write_text(TEMPLATE_AGENTS + "{{vcs:commit}}\n", encoding="utf-8"),
             "a {{vcs: placeholder below ## Project policy"),
            ("no template", lambda: template.unlink(), "AGENTS.md.template is missing although the template has harness/vcs/"),
        ]
        for name, breaks, why in cases:
            with self.subTest(name):
                shutil.rmtree(self.src)
                build_source(self.src)
                breaks()
                before = self.files()
                code, out, err = self.run_main()
                self.assertEqual(code, 1, name)
                self.assertIn(why, err)
                self.assertIn("nothing was written", err)
                self.assertEqual(self.files(), before)

    def test_a_crlf_fragment_renders_like_an_lf_one(self):
        (self.src / "harness/vcs/git/agents.md").write_bytes(fragment_agents("git").encode("utf-8"))
        slots_lf, _ = install.load_fragments(self.src, "git")
        (self.src / "harness/vcs/git/agents.md").write_bytes(fragment_agents("git").replace("\n", "\r\n").encode("utf-8"))
        slots_crlf, _ = install.load_fragments(self.src, "git")
        self.assertEqual(slots_crlf, {"isolation": "   git isolation", "commit": "- git commit rule\n  second line"})
        self.assertEqual(slots_crlf, slots_lf)
        rendered = install.render_agents(TEMPLATE_AGENTS, slots_crlf)
        self.assertNotIn("\r", rendered)
        self.assertEqual(rendered, "# Agents\n\nintro v2\n   git isolation\n\n## 5. Commit\n\n- git commit rule\n  second line\n\n"
                                   "## Project policy\n\ntemplate placeholder\n")

    def test_an_update_keeps_the_projects_policy_under_the_rendered_head(self):
        self.git_init()
        self.run_main()
        (self.dst / "AGENTS.md").write_text("# old head\n\n## Project policy\n\nMY POLICY\n", encoding="utf-8")
        self.run_main("--update")
        agents = (self.dst / "AGENTS.md").read_text(encoding="utf-8")
        self.assertTrue(agents.startswith("# Agents\n\nintro v2\n   git isolation\n"), agents)
        self.assertTrue(agents.endswith("## Project policy\n\nMY POLICY\n"), agents)

    # ---- --check

    def test_check_is_silent_when_the_record_matches(self):
        self.git_init()
        self.run_main()
        code, out = self.check()
        self.assertNotIn("version control", out)
        self.assertNotIn("vcs", out)

    def test_check_warns_when_the_folder_looks_like_another_tool(self):
        self.run_main()  # none
        self.git_init()
        code, out = self.check()
        self.assertIn("WARN     install.json records version control 'none' but this folder looks like 'git'; if the project "
                      f"moved, run install.py {self.dst} --update --vcs git", out)
        self.fake_p4("workspace")
        self.p4config()
        out = self.check()[1]
        self.assertIn("WARN     install.json records version control 'none' but this folder looks like both git and Perforce", out)

    def test_check_of_a_git_project_makes_no_server_call(self):
        self.git_init()
        self.run_main()
        self.fake_p4("hang")
        started = time.monotonic()
        code, out = self.check()
        self.assertLess(time.monotonic() - started, 60)
        self.assertNotIn("version control", out)
        self.assertNotIn("-ztag info", self.p4_calls())

    def test_check_warns_about_a_record_without_a_vcs_field(self):
        self.run_main()
        clean = self.check()[0]
        doc = self.rec()
        del doc["vcs"]
        self.record.write_text(json.dumps(doc), encoding="utf-8")
        code, out = self.check()
        self.assertEqual(code, clean)  # a WARN does not change the exit code
        self.assertIn(f"WARN     .claude/tagteam/install.json has no vcs field; run install.py {self.dst} --update", out)
        self.record.unlink()
        out = self.check()[1]
        self.assertNotIn("vcs field", out)  # a missing record is reported once, by the record check

    def test_check_notes_an_environment_it_cannot_check(self):
        self.run_main("--vcs", "perforce")
        self.fake_p4("unreachable")
        code, out = self.check()
        self.assertIn("note     version control: recorded 'perforce'; the environment could not be checked (Perforce client "
                      "error:)", out)
        self.assertNotIn("WARN     install.json records", out)

    def test_check_fails_on_an_unfilled_slot_in_agents_md(self):
        self.run_main()
        path = self.dst / "AGENTS.md"
        path.write_text(path.read_text(encoding="utf-8") + "{{vcs:commit}}\n", encoding="utf-8")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("ERROR    AGENTS.md has an unfilled {{vcs:...}} line", out)


class FakeMachine:
    """A pretend scheduler for the three platforms: the tasks of this one machine, kept between calls. The only scheduler
    these tests may reach. Calls that change something are listed in `writes`."""

    def __init__(self, home):
        self.home, self.tasks, self.crontab, self.loaded, self.calls, self.fail = Path(home), set(), "", set(), [], lambda argv: False
        self.task_text = {}  # Windows: what `schtasks /Query /XML` shows of a task

    def __call__(self, argv, input_text=None):
        self.calls.append(argv)
        if self.fail(argv):
            return 1, "ERROR: Access is denied."
        if argv[0] == "schtasks":
            name = argv[argv.index("/TN") + 1] if "/TN" in argv else None
            if argv[1] == "/Query":
                if name and "/XML" in argv:
                    return (0, self.task_text.get(name, "<Task/>")) if name in self.tasks else (1, "ERROR: not found")
                if name:
                    return (0, "") if name in self.tasks else (1, "ERROR: The system cannot find the file specified.")
                rows = ['"TaskName","Next Run Time","Status"'] + [f'"\\{t}","N/A","Ready"' for t in sorted(self.tasks)]
                return 0, "\n".join(rows + ['"\\Microsoft\\Windows\\Other","N/A","Ready"']) + "\n"
            if argv[1] == "/Create":
                self.tasks.add(name)
                if "/XML" in argv:
                    self.task_text[name] = Path(argv[argv.index("/XML") + 1]).read_bytes()[2:].decode("utf-16-le")
                else:
                    self.task_text[name] = argv[argv.index("/TR") + 1]
                return 0, ""
            if argv[1] == "/Delete":
                return (0, "") if name in self.tasks and not self.tasks.discard(name) else (1, "ERROR: not found")
        if argv[0] == "crontab":
            if argv[1] == "-l":
                return (0, self.crontab) if self.crontab else (1, "no crontab for user")
            self.crontab = input_text
            return 0, ""
        if argv[0] == "launchctl":
            if argv[1] == "bootstrap":
                self.loaded.add(plistlib.loads(Path(argv[3]).read_bytes())["Label"])
                return 0, ""
            label = argv[2].rsplit("/", 1)[1]
            if argv[1] == "print":
                return (0, "") if label in self.loaded else (113, "Could not find service")  # launchctl's "not loaded"
            if argv[1] == "bootout":
                return (0, "") if label in self.loaded and not self.loaded.discard(label) else (3, "No such process")
        return 0, ""

    def writes(self):
        return [a[:2] for a in self.calls if a[:2] in (["schtasks", "/Create"], ["schtasks", "/Delete"], ["crontab", "-"],
                                                         ["launchctl", "bootstrap"], ["launchctl", "bootout"])]

    def agents(self):
        return self.home / "Library/LaunchAgents"

    def add_legacy(self, plat, project):
        """An older install's own task of this project."""
        name = install.legacy_task_name(project)
        if plat == "windows":
            self.tasks.add(name)
            self.task_text[name] = f'<Arguments>/path/models_collect.py --project "{project}"</Arguments>'
        elif plat == "macos":
            self.agents().mkdir(parents=True, exist_ok=True)
            job = {"Label": "net.tagteam." + name, "WorkingDirectory": str(project),
                   "ProgramArguments": ["/usr/bin/python3", f"{project}/.claude/tagteam/models_collect.py", "--project", str(project)]}
            (self.agents() / f"net.tagteam.{name}.plist").write_bytes(plistlib.dumps(job))
            self.loaded.add("net.tagteam." + name)
        else:
            argument = install.shlex.quote(str(project)).replace("%", "\\%")
            self.crontab += f"0 9 * * 1 /usr/bin/python3 /x/models_collect.py --project {argument} # {name}\n"

    def machine_tasks(self, plat):
        """How many machine tasks (tagteam-models, not tagteam-models-<hash>) are registered."""
        if plat == "windows":
            return len([t for t in self.tasks if t == "tagteam-models"])
        if plat == "macos":
            return len([l for l in self.loaded if l == "net.tagteam.models"])
        return len([ln for ln in self.crontab.splitlines() if ln.rstrip().endswith("# tagteam-models")])

    def legacy_tasks(self, plat):
        if plat == "windows":
            return sorted(t for t in self.tasks if t.startswith("tagteam-models-"))
        if plat == "macos":
            return sorted(p.name for p in self.agents().glob("net.tagteam.tagteam-models-*.plist")) if self.agents().exists() else []
        return [ln for ln in self.crontab.splitlines() if re.search(r"# tagteam-models-\S+$", ln)]


PLATFORMS = ("windows", "macos", "linux")


def stored(path):
    """How projects.json spells a project folder: forward slashes on Windows only."""
    return str(path).replace("\\", "/") if os.name == "nt" else str(path)


class ModelCheckPolicyTests(unittest.TestCase):
    """The installer asks nothing; the `Model list check:` line of the project's AGENTS.md decides about the weekly check."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.src = build_source(base / "src")
        self.dst = base / "proj"
        self.dst.mkdir()
        self.thome = base / "thome"
        env = mock.patch.dict(os.environ, {"TAGTEAM_HOME": str(self.thome), "HOME": str(base / "home"), "USERPROFILE": str(base / "home")})
        env.start()
        self.addCleanup(env.stop)
        for k in ("TAGTEAM_AA_API_KEY", "TAGTEAM_CONFIG_DIR", "TAGTEAM_STATE_DIR", install.SKIP_SCHEDULER_ENV):
            os.environ.pop(k, None)  # (the module sets the last one; this class tests the step, with a pretend scheduler)
        for patch in (mock.patch.object(install, "apply_model_check", REAL_APPLY),
                      mock.patch.object(install, "probe_cli", lambda argv, path: (0, ""))):
            patch.start()
            self.addCleanup(patch.stop)
        self.machine = FakeMachine(base / "home")

    def policy(self, line):
        (self.dst / "AGENTS.md").write_text(f"# mine\n\n## Project policy\n\n{line}\n", encoding="utf-8")

    def run_main(self, *extra, tty=False):
        out, err = io.StringIO(), io.StringIO()
        stdin = mock.Mock(isatty=lambda: tty)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(install.sys, "stdin", stdin), \
                mock.patch("builtins.input", side_effect=AssertionError("the installer must not ask")):
            code = install.main([str(self.dst), "--source", str(self.src), *extra], self.machine, "windows")
        return code, out.getvalue(), err.getvalue()

    def kinds(self):
        return [w[1] for w in self.machine.writes()]

    def listed(self):
        return [p["path"] for p in install.read_registry(self.thome)[0]["projects"]]

    def test_nothing_is_asked_even_at_a_terminal_and_no_plans_are_written(self):
        code, out, err = self.run_main(tty=True)
        self.assertEqual(code, 0, err)
        local = json.loads((self.dst / ".claude/tagteam/models.local.json").read_text(encoding="utf-8"))
        self.assertNotIn("plans", local)
        code, out, err = self.run_main("--update", tty=True)
        self.assertEqual(code, 0, err)

    def test_an_existing_plans_block_is_kept(self):
        self.run_main()
        path = self.dst / ".claude/tagteam/models.local.json"
        path.write_text(json.dumps({"plans": {"google": "free"}}), encoding="utf-8")
        self.run_main("--update")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"plans": {"google": "free"}, "available": {"openai": {"ids": ["m1"]}}})

    def test_weekly_is_the_default_and_registers_once(self):
        code, out, err = self.run_main()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.kinds(), ["/Create"])
        self.assertEqual(self.machine.tasks, {"tagteam-models"})
        self.assertEqual(self.listed(), [stored(self.dst)])
        self.assertIn("scheduled tagteam-models", out)
        for rel in install.BIN_FILES:
            self.assertTrue((self.thome / "bin" / rel).is_file(), rel)
        self.machine.calls.clear()
        self.run_main("--update")
        self.assertEqual(self.kinds(), [])  # already registered and listed: no change

    def test_off_takes_the_project_out_and_keeps_it_out(self):
        self.run_main()
        self.policy("- MODEL LIST CHECK: Off (this machine does not schedule it)")  # case does not matter
        self.machine.calls.clear()
        code, out, err = self.run_main("--update")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.kinds(), ["/Delete"])  # the last project: the machine task goes with it
        self.assertEqual((self.machine.tasks, self.listed()), (set(), []))
        self.assertFalse((self.thome / "bin").exists())
        self.machine.calls.clear()
        self.run_main("--update")
        self.assertEqual(self.kinds(), [])

    def test_only_the_project_policy_section_counts_and_code_blocks_do_not(self):
        text = ("# Rules\n\n- Model list check: off\n\n## Project policy\n\n- Push mode: team\n```\n## Not a heading\n"
                "- Model list check: off\n```\n### Detail\n{line}\n## Examples\n\n- Model list check: off\n")
        for line, want in (("- Model list check: weekly", "weekly"), ("- no line here", "weekly"),
                           ("- Model   list \t check :   Off", "off"), ("  * MODEL LIST CHECK: off", "off")):
            (self.dst / "AGENTS.md").write_text(text.format(line=line), encoding="utf-8")
            self.assertEqual(install.model_check_mode(self.dst), (want, None), line)
        (self.dst / "AGENTS.md").write_text("## Project policy\n~~~\n- Model list check: off\n```\n- still inside\n~~~\n"
                                            "- Model list check: weekly\n", encoding="utf-8")
        self.assertEqual(install.model_check_mode(self.dst), ("weekly", None))
        for text in ("Example: ## Project policy\n- Model list check: off\n",
                     "### Project policy\n- Model list check: off\n",
                     "```md\n## Project policy\n- Model list check: off\n```\n",
                     "## Project policy\n````\n```\n- Model list check: off\n````\n",
                     "## Project policy\n```\n```python\n- Model list check: off\n```\n"):
            (self.dst / "AGENTS.md").write_text(text, encoding="utf-8")
            self.assertEqual(install.model_check_mode(self.dst), ("weekly", None), text)
        self.run_main()
        self.policy("- Model   list   check: off")  # as the installer reads it
        self.run_main("--update")
        self.assertEqual(self.machine.tasks, set())

    def test_a_removal_that_fails_is_a_warning_that_says_the_task_is_still_registered(self):
        self.run_main()
        self.policy("- Model list check: off")
        self.machine.fail = lambda argv: argv[:2] == ["schtasks", "/Delete"]
        code, out, err = self.run_main("--update")
        self.assertEqual(code, 0)
        self.assertIn("removal FAILED, still registered: tagteam-models", out)
        self.assertIn("removal of the daily model-list check failed; it may still be registered", err)
        self.assertEqual(self.machine.tasks, {"tagteam-models"})
        self.assertTrue((self.thome / "bin" / "models_collect.py").is_file(), "the task that is still there keeps its collector")
        with mock.patch.object(install.Scheduler, "traces", side_effect=OSError("no schtasks")):
            code, out, err = self.run_main("--update")
        self.assertEqual(code, 0)
        self.assertIn("the daily model-list check was not changed (OSError: no schtasks)", err)

    def test_the_skip_flag_leaves_the_scheduler_alone(self):
        with mock.patch.dict(os.environ, {install.SKIP_SCHEDULER_ENV: "1"}):
            code, out, err = self.run_main()
        self.assertEqual(code, 0, err)
        self.assertIn("left alone", out)
        self.assertEqual(self.machine.calls, [])
        self.assertFalse(self.thome.exists())

    def test_a_value_that_is_not_weekly_or_off_is_a_warning_and_means_weekly(self):
        self.policy("- Model list check: sometimes")
        code, out, err = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("unknown Model list check value 'sometimes'", err)
        self.assertEqual(self.kinds(), ["/Create"])

    def test_an_unreadable_agents_md_means_the_default_with_a_note(self):
        (self.dst / "AGENTS.md").write_bytes(b"\xff\xfe## Project policy\n")
        self.assertEqual(install.model_check_mode(self.dst)[0], "weekly")
        self.assertIn("cannot be read (UnicodeDecodeError)", install.model_check_mode(self.dst)[1])
        (self.dst / "AGENTS.md").unlink()
        (self.dst / "AGENTS.md").mkdir()
        self.assertIn("cannot be read", install.model_check_mode(self.dst)[1])
        (self.dst / "AGENTS.md").rmdir()
        self.assertEqual(install.model_check_mode(self.dst), ("weekly", None))  # no file: no note
        for text, want in (("- Model list check: off\n", "weekly"),  # above the Project policy heading: not policy
                           ("## Project policy\n- model list check: `off`.\n", "off"), ("## Project policy\n* Model list check: weekly\n", "weekly")):
            (self.dst / "AGENTS.md").write_text(text, encoding="utf-8")
            self.assertEqual(install.model_check_mode(self.dst)[0], want, text)

    def test_a_failure_to_schedule_is_a_warning_and_the_install_goes_on(self):
        self.machine.fail = lambda argv: argv[:2] == ["schtasks", "/Create"]
        code, out, err = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("scheduling FAILED", out)
        self.assertIn("the daily model-list check could not be scheduled", err)
        self.assertTrue((self.dst / ".claude/tagteam/role_guard.py").is_file())
        with mock.patch.object(install.Scheduler, "enable", side_effect=OSError("no schtasks")):
            code, out, err = self.run_main("--update")
        self.assertEqual(code, 0)
        self.assertIn("the daily model-list check was not changed (OSError: no schtasks)", err)

    def test_explicit_commands_stay_and_the_policy_is_not_applied_twice(self):
        self.policy("- Model list check: off")
        code, out, err = self.run_main("--schedule")  # explicit: schedules although the policy says off
        self.assertEqual(code, 0, err)
        self.assertEqual(self.kinds(), ["/Create"])
        self.machine.calls.clear()
        self.assertEqual(self.run_main("--unschedule")[0], 0)
        self.assertEqual(self.kinds(), ["/Delete"])

    def test_dry_run_stays_a_preview(self):
        self.run_main("--update")  # installed, weekly registered by the policy
        self.machine.calls.clear()
        before = sorted(str(p) for p in self.thome.rglob("*"))
        code, out, err = self.run_main("--schedule", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("[dry-run]", out)
        self.assertEqual(self.machine.writes(), [])
        self.assertEqual(sorted(str(p) for p in self.thome.rglob("*")), before)


def collector_text(schema=None):
    """A small fake collector; the schema line only when given (an older collector has none)."""
    return "# fake collector\n" + (f"COLLECTOR_SCHEMA = {schema}\n" if schema is not None else "") + "import sys\n"


class MachineTaskTests(unittest.TestCase):
    """One weekly task per machine, a registry of projects, the collector copy and the cleanup of per-project tasks."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.thome, self.home = self.base / "thome", self.base / "home"
        env = mock.patch.dict(os.environ, {"TAGTEAM_HOME": str(self.thome), "HOME": str(self.home), "USERPROFILE": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        for k in ("TAGTEAM_AA_API_KEY", "TAGTEAM_CONFIG_DIR", "TAGTEAM_STATE_DIR", install.SKIP_SCHEDULER_ENV):
            os.environ.pop(k, None)
        getuid = mock.patch.object(os, "getuid", create=True, return_value=501)
        getuid.start()
        self.addCleanup(getuid.stop)
        for patch in (mock.patch.object(install, "apply_model_check", REAL_APPLY),
                      mock.patch.object(install, "probe_cli", lambda argv, path: (0, ""))):
            patch.start()
            self.addCleanup(patch.stop)
        self.machine = FakeMachine(self.home)
        self.src = build_source(self.base / "src")
        self.set_schema(4)

    def set_schema(self, schema):
        (self.src / "harness/tagteam/models_collect.py").write_text(collector_text(schema), encoding="utf-8")

    def project(self, name):
        path = self.base / name
        path.mkdir(exist_ok=True)
        return path

    def run_main(self, project, plat, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = install.main([str(project), "--source", str(self.src), "--yes", *extra], self.machine, plat)
        return code, out.getvalue(), err.getvalue()

    def listed(self):
        return [p["path"] for p in install.read_registry(self.thome)[0]["projects"]]

    def bin_text(self):
        return (self.thome / "bin/models_collect.py").read_text(encoding="utf-8")

    def test_two_projects_on_one_machine_register_one_task(self):
        for plat in PLATFORMS:
            with self.subTest(plat=plat):
                self.machine = FakeMachine(self.home)
                shutil.rmtree(self.thome, ignore_errors=True)
                a, b = self.project("a-" + plat), self.project("b-" + plat)
                for proj in (a, b):
                    code, out, err = self.run_main(proj, plat)
                    self.assertEqual(code, 0, err)
                self.assertEqual(self.machine.machine_tasks(plat), 1)
                self.assertEqual(self.machine.legacy_tasks(plat), [])
                self.assertEqual(self.listed(), [stored(a), stored(b)])
                self.assertTrue((self.thome / "bin/models_collect.py").is_file() and (self.thome / "bin/state.py").is_file())
                if plat == "macos":
                    self.assertEqual([p.name for p in self.machine.agents().glob("*.plist")], ["net.tagteam.models.plist"])
                    job = plistlib.loads((self.machine.agents() / "net.tagteam.models.plist").read_bytes())
                    self.assertEqual(job["ProgramArguments"][1:], [str(self.thome / "bin/models_collect.py"), "--daily"])
                    self.assertEqual(job["WorkingDirectory"], str(self.thome))
                    self.assertEqual(job["StandardOutPath"], str(self.thome / "weekly.log"))
                if plat == "linux":
                    (line,) = self.machine.crontab.splitlines()
                    collector = install.shlex.quote(str(self.thome / "bin/models_collect.py"))
                    log = install.shlex.quote(str(self.thome / "weekly.log"))
                    self.assertIn(f"{collector} --daily >> {log} 2>&1 # tagteam-models", line)
                if plat == "windows":
                    self.assertEqual(self.machine.tasks, {"tagteam-models"})

    def make_weekly(self, plat, command_only=False):
        """Turn the registered machine task back into the weekly one of an older install (schedule and command, or only
        the command)."""
        m = self.machine
        if plat == "windows":
            text = m.task_text["tagteam-models"].replace("--daily", "--weekly")
            if not command_only:
                text = text.replace("<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>",
                                    "<ScheduleByWeek><DaysOfWeek><Monday /></DaysOfWeek><WeeksInterval>1</WeeksInterval></ScheduleByWeek>")
            m.task_text["tagteam-models"] = text
        elif plat == "macos":
            plist = m.agents() / "net.tagteam.models.plist"
            job = plistlib.loads(plist.read_bytes())
            job["ProgramArguments"] = [a.replace("--daily", "--weekly") for a in job["ProgramArguments"]]
            if not command_only:
                job["StartCalendarInterval"] = {"Weekday": 1, "Hour": 9, "Minute": 0}
            plist.write_bytes(plistlib.dumps(job))
        else:
            line = m.crontab.replace("--daily", "--weekly")
            m.crontab = line if command_only else line.replace("0 9 * * * ", "0 9 * * 1 ")

    def assert_daily(self, plat):
        m = self.machine
        self.assertEqual(m.machine_tasks(plat), 1)
        if plat == "windows":
            self.assertEqual(m.tasks, {"tagteam-models"})
            self.assertIn("<ScheduleByDay>", m.task_text["tagteam-models"])
            self.assertIn("--daily", m.task_text["tagteam-models"])
            self.assertNotIn("--weekly", m.task_text["tagteam-models"])
        elif plat == "macos":
            job = plistlib.loads((m.agents() / "net.tagteam.models.plist").read_bytes())
            self.assertEqual(job["StartCalendarInterval"], {"Hour": 9, "Minute": 0})
            self.assertEqual(job["ProgramArguments"][-1], "--daily")
        else:
            (line,) = m.crontab.splitlines()
            self.assertTrue(line.startswith("0 9 * * * "), line)
            self.assertIn("models_collect.py", line)
            self.assertIn("--daily ", line)

    def test_a_weekly_task_of_an_older_install_is_reported_and_registered_again_as_daily(self):
        for plat in PLATFORMS:
            for command_only in (False, True):
                with self.subTest(plat=plat, command_only=command_only):
                    self.machine = FakeMachine(self.home)
                    shutil.rmtree(self.thome, ignore_errors=True)
                    shutil.rmtree(self.home, ignore_errors=True)
                    a = self.project("a-" + plat)
                    code, out, err = self.run_main(a, plat)
                    self.assertEqual(code, 0, err)
                    self.assert_daily(plat)
                    self.make_weekly(plat, command_only)
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        install.weekly_report(a, plat, self.machine)
                    self.assertIn("weekly check: machine task registered\n", out.getvalue())
                    self.assertIn("WARN weekly check: the machine task tagteam-models still runs weekly (an older install; "
                                  f"install.py {a} --update or --schedule registers it daily)", out.getvalue())
                    code, out, err = self.run_main(a, plat, "--update")
                    self.assertEqual(code, 0, err)
                    self.assertIn("runs weekly or twice (an older install); registering it daily", out)
                    self.assert_daily(plat)
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        install.weekly_report(a, plat, self.machine)
                    self.assertNotIn("still runs weekly", out.getvalue())
                    self.machine.calls.clear()
                    self.run_main(a, plat, "--update")
                    self.assertEqual(self.machine.writes(), [], "daily already: nothing registered again")

    def report(self, project, plat):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            install.weekly_report(project, plat, self.machine)
        return out.getvalue()

    def test_a_task_whose_definition_cannot_be_read_is_left_as_it_is_and_reported_unverified(self):
        plist_cases = (("truncated", b'<?xml version="1.0"?><plist version="1.0"><dict><key>Label'),
                       ("array", plistlib.dumps(["not", "a", "dict"])), ("garbage", b"\x00\x01 not a plist"),
                       ("foreign", plistlib.dumps({"ProgramArguments": ["/bin/true"], "StartCalendarInterval": {"Hour": 3}})))
        cases = [("macos", name, data) for name, data in plist_cases] + [("windows", "query fails", None)]
        for plat, name, data in cases:
            with self.subTest(plat=plat, case=name):
                self.machine = FakeMachine(self.home)
                shutil.rmtree(self.thome, ignore_errors=True)
                shutil.rmtree(self.home, ignore_errors=True)
                a = self.project("a-" + plat)
                self.assertEqual(self.run_main(a, plat)[0], 0)
                if plat == "macos":
                    (self.machine.agents() / "net.tagteam.models.plist").write_bytes(data)
                else:
                    self.machine.fail = lambda argv: argv[:2] == ["schtasks", "/Query"] and "/XML" in argv
                self.assertIsNone(install.Scheduler(a, plat, self.machine, home=self.home, uid=501).is_outdated())
                text = self.report(a, plat)
                self.assertIn("weekly check: machine task registered\n", text)
                self.assertIn("weekly check: machine task schedule unverified\n", text)
                self.assertNotIn("still runs weekly", text)
                self.machine.calls.clear()
                code, out, err = self.run_main(a, plat, "--update")
                self.assertEqual(code, 0, err)
                self.assertIn("the machine task tagteam-models could not be verified and was left in place", err)
                self.assertEqual(self.run_main(a, plat, "--schedule")[0], 1)
                self.assertEqual(self.machine.writes(), [])

    def test_macos_boots_the_old_job_out_before_the_new_plist_is_written(self):
        a = self.project("a")
        self.run_main(a, "macos")
        self.make_weekly("macos")
        plist = self.machine.agents() / "net.tagteam.models.plist"
        weekly = plist.read_bytes()
        seen = []
        real = install.replace_file

        def interrupted(path, data):
            if Path(path) == plist:
                seen.append("net.tagteam.models" in self.machine.loaded)
                raise KeyboardInterrupt  # the install is stopped right after the bootout
            return real(path, data)
        with mock.patch.object(install, "replace_file", interrupted), self.assertRaises(KeyboardInterrupt):
            self.run_main(a, "macos", "--schedule")
        self.assertEqual(seen, [False], "the weekly job was no longer loaded when the plist was written")
        self.assertEqual(plist.read_bytes(), weekly)
        text = self.report(a, "macos")
        self.assertIn("weekly check: machine task missing\n", text)
        self.assertIn("WARN weekly check: the machine task tagteam-models is missing", text)
        code, out, err = self.run_main(a, "macos", "--update")
        self.assertEqual(code, 0, err)
        self.assert_daily("macos")
        self.assertIn("net.tagteam.models", self.machine.loaded)

    def test_macos_a_failed_bootstrap_and_rollback_leaves_the_task_missing(self):
        a = self.project("a")
        self.run_main(a, "macos")
        self.make_weekly("macos")
        plist = self.machine.agents() / "net.tagteam.models.plist"
        weekly = plist.read_bytes()
        self.machine.fail = lambda argv: argv[:2] == ["launchctl", "bootstrap"]
        code, out, err = self.run_main(a, "macos", "--update")
        self.assertIn("could not be loaded again (it is not registered now)", err)
        self.assertEqual(plist.read_bytes(), weekly, "the old plist is back")
        self.assertNotIn("net.tagteam.models", self.machine.loaded)
        self.machine.fail = lambda argv: False
        text = self.report(a, "macos")
        self.assertIn("weekly check: machine task missing\n", text)
        self.assertIn("WARN weekly check: the machine task tagteam-models is missing", text)
        self.assertEqual(self.run_main(a, "macos", "--update")[0], 0)
        self.assert_daily("macos")
        self.assertIn("net.tagteam.models", self.machine.loaded)

    def test_macos_a_job_that_cannot_be_stopped_is_not_replaced(self):
        a = self.project("a")
        self.run_main(a, "macos")
        self.make_weekly("macos")
        plist = self.machine.agents() / "net.tagteam.models.plist"
        weekly = plist.read_bytes()
        self.machine.fail = lambda argv: argv[:2] == ["launchctl", "bootout"]
        code, out, err = self.run_main(a, "macos", "--schedule")
        self.assertNotEqual(code, 0)
        self.assertIn("could not be stopped; nothing was changed", err)
        self.assertEqual(plist.read_bytes(), weekly)
        self.assertIn("net.tagteam.models", self.machine.loaded)

    def test_linux_a_second_line_of_an_older_installer_is_reported_and_collapsed(self):
        a = self.project("a")
        self.run_main(a, "linux")
        (daily,) = self.machine.crontab.splitlines()
        weekly = daily.replace("0 9 * * * ", "0 9 * * 1 ").replace("--daily", "--weekly")
        self.machine.crontab = f"5 5 * * * other job\n{daily}\n{weekly}\n"
        text = self.report(a, "linux")
        self.assertIn("WARN weekly check: the crontab has 2 lines of the machine task tagteam-models", text)
        self.assertEqual(self.run_main(a, "linux", "--update")[0], 0)
        self.assertEqual(self.machine.crontab.splitlines(), ["5 5 * * * other job", daily])
        self.machine.crontab = f"{daily}\n{daily}\n"  # two daily lines: also collapsed
        self.assertIn("2 lines of the machine task", self.report(a, "linux"))
        self.run_main(a, "linux", "--update")
        self.assertEqual(self.machine.crontab.splitlines(), [daily])
        self.assertNotIn("WARN", self.report(a, "linux"))

    def test_update_replaces_this_projects_old_task_and_leaves_the_others(self):
        for plat in PLATFORMS:
            with self.subTest(plat=plat):
                self.machine = FakeMachine(self.home)
                shutil.rmtree(self.thome, ignore_errors=True)
                a, b = self.project("a-" + plat), self.project("b-" + plat)
                self.machine.add_legacy(plat, a)
                self.machine.add_legacy(plat, b)
                self.assertEqual(len(self.machine.legacy_tasks(plat)), 2)
                code, out, err = self.run_main(a, plat, "--update")
                self.assertEqual(code, 0, err)
                (left,) = self.machine.legacy_tasks(plat)
                self.assertIn(install.legacy_task_name(b), left)
                self.assertNotIn(install.legacy_task_name(a), left)
                self.assertEqual(self.machine.machine_tasks(plat), 1)
                self.assertEqual(self.listed(), [stored(a)])
                self.assertIn(f"removed the per-project task {install.legacy_task_name(a)}", out)
                self.run_main(b, plat, "--update")
                self.assertEqual(self.machine.legacy_tasks(plat), [])
                self.assertEqual(self.machine.machine_tasks(plat), 1)
                self.assertEqual(self.listed(), [stored(a), stored(b)])

    def test_the_old_task_stays_when_the_machine_task_cannot_be_registered(self):
        a = self.project("a")
        self.machine.add_legacy("windows", a)
        self.machine.fail = lambda argv: argv[:2] == ["schtasks", "/Create"]
        code, out, err = self.run_main(a, "windows", "--update")
        self.assertEqual(code, 0)
        self.assertIn("could not be scheduled", err)
        self.assertEqual(self.machine.tasks, {install.legacy_task_name(a)})

    def test_update_registers_a_missing_task_and_only_schedule_registers_it_again(self):
        a = self.project("a")
        self.run_main(a, "windows")
        self.machine.calls.clear()
        self.run_main(a, "windows", "--update")
        self.assertEqual(self.machine.writes(), [])
        self.machine.tasks.clear()  # somebody deleted the task by hand
        self.run_main(a, "windows", "--update")
        self.assertEqual(self.machine.writes(), [["schtasks", "/Create"]])
        self.machine.calls.clear()
        self.run_main(a, "windows", "--schedule")
        self.assertEqual(self.machine.writes(), [["schtasks", "/Create"]])

    def test_unschedule_the_last_project_removes_the_machine_task_and_the_copy(self):
        for plat in PLATFORMS:
            with self.subTest(plat=plat):
                self.machine = FakeMachine(self.home)
                shutil.rmtree(self.thome, ignore_errors=True)
                a, b = self.project("a-" + plat), self.project("b-" + plat)
                for proj in (a, b):
                    self.run_main(proj, plat)
                (self.thome / "cache").mkdir()
                (self.thome / "cache/aa.json").write_text("{}", encoding="utf-8")
                code, out, err = self.run_main(a, plat, "--unschedule")
                self.assertEqual(code, 0, err)
                self.assertEqual(self.listed(), [stored(b)])
                self.assertEqual(self.machine.machine_tasks(plat), 1, "another project still wants the check")
                self.assertTrue((self.thome / "bin/models_collect.py").is_file())
                self.assertIn("1 other project(s) stay", out)
                code, out, err = self.run_main(b, plat, "--unschedule")
                self.assertEqual(code, 0, err)
                self.assertEqual((self.listed(), self.machine.machine_tasks(plat)), ([], 0))
                self.assertFalse((self.thome / "bin").exists())
                self.assertTrue((self.thome / "cache/aa.json").is_file(), "the cache is kept")
                if plat == "macos":
                    self.assertEqual(list(self.machine.agents().glob("*.plist")), [])

    def test_unschedule_removes_this_projects_old_task_and_not_the_others(self):
        for plat in PLATFORMS:
            with self.subTest(plat=plat):
                self.machine = FakeMachine(self.home)
                a, b = self.project("a-" + plat), self.project("b-" + plat)
                self.machine.add_legacy(plat, a)
                self.machine.add_legacy(plat, b)
                self.assertEqual(self.run_main(a, plat, "--unschedule")[0], 0)
                (left,) = self.machine.legacy_tasks(plat)
                self.assertIn(install.legacy_task_name(b), left)

    def test_a_failed_removal_of_the_machine_task_keeps_the_copy_and_reports_failure(self):
        a = self.project("a")
        self.run_main(a, "windows")
        self.machine.fail = lambda argv: argv[:2] == ["schtasks", "/Delete"]
        code, out, err = self.run_main(a, "windows", "--unschedule")
        self.assertEqual(code, 1)
        self.assertIn("removal FAILED, still registered: tagteam-models", out)
        self.assertTrue((self.thome / "bin/models_collect.py").is_file())

    def test_the_policy_off_leaves_a_project_without_traces_alone(self):
        a = self.project("a")
        (a / "AGENTS.md").write_text("## Project policy\n- Model list check: off\n", encoding="utf-8")
        proposal = a / ".tagteam/model-update.json"
        self.run_main(a, "windows")
        proposal.parent.mkdir(parents=True, exist_ok=True)
        proposal.write_text("{}", encoding="utf-8")
        self.assertFalse(self.machine.writes(), "off, never listed: nothing registered")
        self.assertTrue(proposal.is_file(), "a pending proposal of a project that was never in the weekly check is not deleted")
        self.run_main(a, "windows", "--update")
        self.assertTrue(proposal.is_file())

    def test_the_collector_copy_follows_the_schema_number(self):
        a, b = self.project("a"), self.project("b")
        self.run_main(a, "windows")
        self.assertIn("COLLECTOR_SCHEMA = 4", self.bin_text())
        (self.thome / "bin/models_collect.py").write_text(collector_text(3), encoding="utf-8")
        self.run_main(b, "windows")
        self.assertIn("COLLECTOR_SCHEMA = 4", self.bin_text())  # newer project: overwrites
        self.set_schema(3)
        code, out, err = self.run_main(a, "windows", "--update")
        self.assertIn("COLLECTOR_SCHEMA = 4", self.bin_text())  # an older project never puts back an older one
        self.assertIn("left alone", out)
        self.assertIn("schema 4, this project's has 3", out)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.machine.machine_tasks("windows"), 1, "the project is still listed and the task registered")
        self.set_schema(4)
        (self.thome / "bin/models_collect.py").write_text(collector_text(4) + "# local edit\n", encoding="utf-8")
        self.run_main(a, "windows", "--update")  # equal: overwrites
        self.assertNotIn("local edit", self.bin_text())
        (self.src / "harness/tagteam/models_collect.py").write_text(collector_text(None), encoding="utf-8")  # no line: schema 1
        self.machine.calls.clear()
        code, out, err = self.run_main(a, "windows", "--update")
        self.assertIn("COLLECTOR_SCHEMA = 4", self.bin_text())
        self.assertEqual(install.collector_schema(a / ".claude/tagteam/models_collect.py"), 1)
        self.assertIsNone(install.collector_schema(a / "nope.py"))
        self.assertIn("could not be scheduled", err)  # a schema 1 collector has no --daily: refused, nothing registered
        self.assertIn("has no --daily", err)
        self.assertEqual(self.machine.writes(), [])
        self.set_schema(3)
        (self.thome / "bin/state.py").unlink()  # the copy lost state.py: the schema 4 collector is still not replaced by schema 3
        code, out, err = self.run_main(a, "windows", "--update")
        self.assertIn("COLLECTOR_SCHEMA = 4", self.bin_text())
        self.assertFalse((self.thome / "bin/state.py").exists())
        self.assertIn("incomplete and newer", err)
        self.set_schema(4)  # a project that has the newer collector completes the copy
        self.run_main(a, "windows", "--update")
        self.assertTrue((self.thome / "bin/state.py").is_file())
        self.assertEqual(self.bin_text(), collector_text(4))

    def test_new_scheduler_cannot_start_an_old_shared_collector(self):
        a = self.project("a")
        self.set_schema(3)
        code, out, err = self.run_main(a, "windows", "--schedule")
        self.assertEqual(code, 1)
        self.assertIn("before scheduling CLI-only collection", err)
        self.assertEqual(self.machine.writes(), [])
        self.assertFalse((self.thome / "bin").exists())

    def test_the_copy_is_written_state_first_and_each_file_atomically(self):
        a = self.project("a")
        order = []
        real = install.replace_file
        with mock.patch.object(install, "replace_file", lambda path, data: (order.append(Path(path).name), real(path, data))[1]):
            self.run_main(a, "windows")
        copied = [n for n in order if n in install.BIN_FILES]
        self.assertEqual(copied, ["state.py", "models_collect.py"])
        self.assertEqual([p.name for p in (self.thome / "bin").iterdir()].count("models_collect.py"), 1)
        self.assertEqual([p.name for p in (self.thome / "bin").glob("*.tmp")], [], "no half-written sibling is left")

    def test_the_schema_line_must_be_exact(self):
        f = self.base / "c.py"
        for text, want in (("COLLECTOR_SCHEMA = 7\n", 7), ("x = 1\nCOLLECTOR_SCHEMA = 12\ny = 2\n", 12), ("COLLECTOR_SCHEMA = 4\r\n", 4),
                           ("COLLECTOR_SCHEMA=7\n", 1), (" COLLECTOR_SCHEMA = 7\n", 1), ("COLLECTOR_SCHEMA = 7 # x\n", 1),
                           ("# COLLECTOR_SCHEMA = 7\n", 1), ("", 1)):
            f.write_bytes(text.encode("utf-8"))
            self.assertEqual(install.collector_schema(f), want, repr(text))

    def test_without_a_state_module_there_is_no_copy_and_no_task(self):
        a = self.project("a")
        self.run_main(a, "windows")
        (a / ".claude/tagteam/state.py").unlink()
        shutil.rmtree(self.thome)
        self.machine.tasks.clear()
        self.machine.calls.clear()
        code, out, err = self.run_main(a, "windows", "--schedule")
        self.assertEqual(code, 1)
        self.assertIn("state.py not installed", err)
        self.assertEqual((self.machine.tasks, self.machine.writes()), (set(), []))
        self.assertFalse((self.thome / "bin").exists())

    def test_the_registry_entry_is_normalised_and_kept(self):
        a = self.project("a")
        self.assertTrue(install.registry_add(self.thome, a))
        self.assertFalse(install.registry_add(self.thome, str(a) + os.sep))  # the same folder spelled differently
        doc = install.read_registry(self.thome)[0]
        self.assertEqual((doc["schema"], len(doc["projects"])), (1, 1))
        self.assertEqual(set(doc["projects"][0]), {"path", "added"})
        self.assertEqual(doc["projects"][0]["path"], stored(a))
        self.assertRegex(doc["projects"][0]["added"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        doc["projects"][0]["last"] = {"at": "2026-11-23T09:00:00Z", "exit": 0}  # written by the collector
        install.write_registry(self.thome, doc)
        install.registry_add(self.thome, a)
        self.assertEqual(install.read_registry(self.thome)[0]["projects"][0]["last"], {"at": "2026-11-23T09:00:00Z", "exit": 0})
        self.assertEqual(install.registry_others(self.thome, a), 0)
        self.assertEqual(install.registry_others(self.thome, self.base / "other"), 1)
        self.assertTrue(install.registry_remove(self.thome, a))
        self.assertFalse(install.registry_remove(self.thome, a))

    @unittest.skipIf(os.name == "nt", "a backslash is a path character on POSIX only")
    def test_a_backslash_in_a_posix_folder_name_is_kept_and_a_symlink_spelling_is_the_same_project(self):
        odd = self.project("odd\\name")
        install.registry_add(self.thome, odd)
        self.assertEqual(install.read_registry(self.thome)[0]["projects"][0]["path"], str(odd))
        link = self.base / "link"
        try:
            os.symlink(odd, link)
        except OSError:
            self.skipTest("no symlinks")
        self.assertFalse(install.registry_add(self.thome, link))
        self.assertTrue(install.registry_has(self.thome, link))

    def break_registry(self, text="{not json"):
        self.thome.mkdir(parents=True, exist_ok=True)
        (self.thome / "projects.json").write_text(text, encoding="utf-8")

    def test_reading_the_registry_never_moves_it(self):
        a = self.project("a")
        for text in ("{not json", json.dumps({"schema": 2, "projects": []}), json.dumps({"schema": 1, "projects": [{"nopath": 1}]}),
                     json.dumps(["x"])):
            self.break_registry(text)
            doc, problem = install.read_registry(self.thome)
            self.assertIsNone(doc)
            self.assertIn("projects.json", problem)
            install.registry_has(self.thome, a)
            install.registry_others(self.thome, a)
            self.assertFalse(install.registry_remove(self.thome, a))
            self.assertEqual((self.thome / "projects.json").read_text(encoding="utf-8"), text)
            self.assertEqual(sorted(p.name for p in self.thome.iterdir()), ["projects.json"])
        (self.thome / "projects.json").write_bytes(b"\xff\xfe\x00bad")  # not UTF-8 at all
        self.assertIsNotNone(install.read_registry(self.thome)[1])

    def test_check_and_dry_run_leave_a_broken_registry_where_it_is_and_check_warns(self):
        a = self.project("a")
        self.run_main(a, "windows")
        self.break_registry()
        before = sorted(str(p) for p in self.thome.rglob("*"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            install.weekly_report(a, "windows", self.machine)
        self.assertIn("weekly check: this project unverified", out.getvalue())
        self.assertIn("WARN weekly check: ", out.getvalue())
        self.assertIn("cannot be read", out.getvalue())
        for flag in ("--schedule", "--unschedule"):
            code, out_, err = self.run_main(a, "windows", flag, "--dry-run")
            self.assertEqual(code, 0, err)
        self.assertEqual(sorted(str(p) for p in self.thome.rglob("*")), before)
        self.assertEqual((self.thome / "projects.json").read_text(encoding="utf-8"), "{not json")

    def test_install_sets_a_broken_registry_aside_and_never_overwrites_an_earlier_one(self):
        a, b = self.project("a"), self.project("b")
        self.break_registry("{first")
        code, out, err = self.run_main(a, "windows")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.thome / "projects.json.corrupt").read_text(encoding="utf-8"), "{first")
        self.assertEqual(self.listed(), [stored(a)])
        self.break_registry("{second")
        self.run_main(b, "windows")
        self.assertEqual((self.thome / "projects.json.corrupt").read_text(encoding="utf-8"), "{first")
        (aside,) = [p for p in self.thome.glob("projects.json.corrupt-*")]
        self.assertEqual(aside.read_text(encoding="utf-8"), "{second")
        self.assertEqual(self.listed(), [stored(b)])

    def test_unschedule_with_an_unreadable_registry_keeps_the_machine_task_and_the_copy(self):
        a = self.project("a")
        self.run_main(a, "windows")
        self.break_registry()
        code, out, err = self.run_main(a, "windows", "--unschedule")
        self.assertEqual(code, 0)
        self.assertIn("cannot be read, so the machine task tagteam-models and the collector copy stay", err)
        self.assertEqual(self.machine.tasks, {"tagteam-models"})
        self.assertTrue((self.thome / "bin/models_collect.py").is_file())
        self.assertEqual((self.thome / "projects.json").read_text(encoding="utf-8"), "{not json")

    def test_the_registry_lock_is_one_os_lock_on_one_file_that_is_never_deleted(self):
        lock = self.thome / "registry.lock"
        with mock.patch.object(install, "LOCK_WAIT_SECONDS", 0.05), mock.patch.object(install, "LOCK_POLL_SECONDS", 0.01):
            with install.registry_lock(self.thome):
                self.assertTrue(lock.is_file())
                with self.assertRaisesRegex(OSError, "held by another process"):
                    with install.registry_lock(self.thome):
                        self.fail("the lock was taken twice")
                a = self.project("a")  # a whole install, while somebody holds the lock: changes nothing, says so
                code, out, err = self.run_main(a, "windows")
                self.assertIn("held by another process", err)
                self.assertIn("could not be scheduled", err)
                self.assertEqual((self.machine.writes(), self.machine.tasks), ([], set()))
                self.assertFalse((self.thome / "bin").exists())
                self.assertFalse((self.thome / "projects.json").exists())
                code, out, err = self.run_main(a, "windows", "--unschedule")
                self.assertEqual(code, 1)
            with install.registry_lock(self.thome):  # released: free again
                pass
        self.assertTrue(lock.is_file(), "the file stays")
        with install.registry_lock(self.thome, dry=True):  # a preview takes no lock
            with install.registry_lock(self.thome):
                pass

    def test_the_registry_lock_waits_for_a_holder_that_lets_go(self):
        import threading
        released = threading.Event()
        holder = install.registry_lock(self.thome)
        holder.__enter__()
        threading.Timer(0.15, lambda: (holder.__exit__(None, None, None), released.set())).start()
        with mock.patch.object(install, "LOCK_WAIT_SECONDS", 5), mock.patch.object(install, "LOCK_POLL_SECONDS", 0.02):
            with install.registry_lock(self.thome):
                self.assertTrue(released.is_set())

    def test_an_older_task_is_removed_only_when_its_job_names_this_project(self):
        other = self.base / "somewhere-else"
        for plat in PLATFORMS:
            with self.subTest(plat=plat):
                self.machine = FakeMachine(self.home)
                a = self.project("a-" + plat)
                self.machine.add_legacy(plat, a)  # the task has the name of a's task ...
                name = install.legacy_task_name(a)
                if plat == "windows":
                    self.machine.task_text[name] = f'<Arguments>--project "{other}"</Arguments>'  # ... but it runs another project
                elif plat == "macos":
                    path = self.machine.agents() / f"net.tagteam.{name}.plist"
                    path.write_bytes(plistlib.dumps({"Label": "net.tagteam." + name, "ProgramArguments": ["x", "--project", str(other)],
                                                     "WorkingDirectory": str(other)}))
                else:
                    self.machine.crontab = f"0 9 * * 1 py collector --project {other} # {name}\n"
                for argv in ([a, "--update"], [a, "--unschedule"]):
                    self.assertEqual(self.run_main(a, plat, *argv[1:])[0], 0)
                self.assertEqual(len(self.machine.legacy_tasks(plat)), 1, "somebody else's job stays")

    def test_an_older_task_of_a_project_whose_path_only_starts_the_same_is_not_ours(self):
        longer = self.base / "app-2"
        for plat in PLATFORMS:
            with self.subTest(plat=plat):
                self.machine = FakeMachine(self.home)
                app = self.project("app")
                self.machine.add_legacy(plat, app)
                name = install.legacy_task_name(app)  # a name collision, the job runs the longer path
                if plat == "windows":
                    self.machine.task_text[name] = f'<Arguments>/x/models_collect.py --project "{longer}"</Arguments>'
                elif plat == "macos":
                    (self.machine.agents() / f"net.tagteam.{name}.plist").write_bytes(plistlib.dumps(
                        {"Label": "net.tagteam." + name, "ProgramArguments": ["py", "c.py", "--project", str(longer)]}))
                else:
                    self.machine.crontab = f"0 9 * * 1 py c.py --project {longer} >> /l 2>&1 # {name}\n"
                self.assertEqual(self.run_main(app, plat, "--update")[0], 0)
                self.assertEqual(len(self.machine.legacy_tasks(plat)), 1, "the other project's job stays")

    def test_the_path_is_matched_as_a_whole_argument_in_every_job_format(self):
        proj = self.base / "my proj%1"  # a space and a percent sign: quoted and escaped in the job
        tgt = install.Scheduler(proj, "linux", self.machine, thome=self.thome)
        old = tgt.legacy()
        line = "0 9 * * 1 PATH=/b py /x/models_collect.py --project %s >> /l 2>&1 # %s" % (
            install.shlex.quote(str(proj)).replace("%", "\\%"), old.name)
        self.assertTrue(old._owns_line(line))
        self.assertFalse(old._owns_line(line.replace("proj", "proj2")))
        self.assertFalse(old._owns_line(line.replace("'", '"x')))  # broken quoting: not ours
        from xml.sax.saxutils import escape
        odd = f'{proj}&<x>'  # XML-escaped in the task file
        xml = '<Exec><Arguments>%s</Arguments></Exec>' % escape(subprocess.list2cmdline(["/x/c.py", "--project", odd]))
        self.assertTrue(install.names_project(install.task_xml_arguments(xml), odd))
        xml = '<Exec><Arguments>%s</Arguments></Exec>' % escape(subprocess.list2cmdline(["/x/c.py", "--project", str(proj)]))
        self.assertTrue(install.names_project(install.task_xml_arguments(xml), proj))
        self.assertFalse(install.names_project(install.task_xml_arguments(xml), str(proj) + "-2"))
        self.assertFalse(install.names_project(install.task_xml_arguments("<Task/>"), proj))
        self.assertFalse(install.names_project(["--project"], proj))

    def test_only_lock_contention_is_waited_for(self):
        if os.name == "nt":
            self.skipTest("flock errors are POSIX")
        import errno
        import fcntl
        for code, waits in ((errno.EAGAIN, True), (errno.EACCES, True), (errno.EDEADLK, True), (errno.ENOLCK, False),
                            (errno.EOPNOTSUPP, False)):
            with mock.patch.object(fcntl, "flock", side_effect=OSError(code, os.strerror(code))), \
                    mock.patch.object(install, "LOCK_WAIT_SECONDS", 0.05), mock.patch.object(install, "LOCK_POLL_SECONDS", 0.01):
                with self.assertRaises(OSError) as ctx:
                    install.registry_lock(self.thome).__enter__()
            self.assertEqual("held by another process" in str(ctx.exception), waits, os.strerror(code))
            if not waits:
                self.assertEqual(ctx.exception.errno, code, "the error itself, at once")

    def test_a_macos_plist_that_is_gone_but_loaded_is_not_proven_ours(self):
        a = self.project("a")
        self.machine.loaded.add("net.tagteam." + install.legacy_task_name(a))  # loaded, no plist to read
        self.run_main(a, "macos")
        self.assertIn("net.tagteam." + install.legacy_task_name(a), self.machine.loaded)

    def test_the_proposal_files_of_another_project_in_a_shared_state_folder_are_kept(self):
        a, b = self.project("a"), self.project("b")
        shared = self.base / "shared-state"
        shared.mkdir()
        with mock.patch.dict(os.environ, {"TAGTEAM_STATE_DIR": str(shared)}):
            for proj in (a, b):
                self.run_main(proj, "windows")
            for fn in install.PROPOSAL_FILES:
                (shared / fn).write_text("{}", encoding="utf-8")
            (shared / "model-update.json").write_text(json.dumps({"project": b.as_posix()}), encoding="utf-8")
            code, out, err = self.run_main(a, "windows", "--unschedule")
            self.assertEqual(code, 0, err)
            self.assertIn("does not name this project", out)
            self.assertEqual(sorted(p.name for p in shared.iterdir()), sorted(install.PROPOSAL_FILES))
            self.assertEqual(self.listed(), [stored(b)])
            (shared / "model-update.json").write_text(json.dumps({"project": b.as_posix()}), encoding="utf-8")
            self.run_main(b, "windows", "--unschedule")  # b's own proposal, b the last project
            self.assertEqual(list(shared.iterdir()), [])
            self.assertEqual(self.listed(), [])
            for fn in install.PROPOSAL_FILES:
                (shared / fn).write_text("{}", encoding="utf-8")
            (shared / "model-update.json").write_text("{broken", encoding="utf-8")  # cannot tell whose it is: kept
            self.run_main(a, "windows", "--unschedule")
            self.assertEqual(len(list(shared.iterdir())), 3)
            (shared / "model-update.json").unlink()  # no proposal at all, a shared folder: the other files might be b's
            code, out, err = self.run_main(a, "windows", "--unschedule")
            self.assertEqual(sorted(p.name for p in shared.iterdir()), ["model-update.applied", "model-update.log"])
            self.assertIn("left alone", out)
            (shared / "model-update.json").write_text(json.dumps({"project": a.as_posix()}), encoding="utf-8")  # a's own: all go
            self.run_main(a, "windows", "--unschedule")
            self.assertEqual(sorted(p.name for p in shared.iterdir()), [])

    def test_the_machine_folder_bin_keeps_files_that_are_not_ours(self):
        a = self.project("a")
        self.run_main(a, "windows")
        (self.thome / "bin/mine.txt").write_text("x", encoding="utf-8")
        code, out, err = self.run_main(a, "windows", "--unschedule")
        self.assertEqual(code, 0, err)
        self.assertEqual([p.name for p in (self.thome / "bin").iterdir()], ["mine.txt"])
        self.assertIn("holds other files and stays", out)

    def test_a_file_that_cannot_be_deleted_is_reported_and_fails_the_removal(self):
        a = self.project("a")
        self.run_main(a, "windows")
        real = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.name == "models_collect.py" and path.parent.name == "bin":
                raise PermissionError("in use")
            return real(path, *args, **kwargs)
        with mock.patch.object(Path, "unlink", unlink):
            code, out, err = self.run_main(a, "windows", "--unschedule")
        self.assertEqual(code, 1)
        self.assertIn("could not delete", err)
        self.assertEqual(self.listed(), [stored(a)], "still listed: the next run tries again")

    def test_a_project_with_an_old_collector_is_refused_and_keeps_its_old_task(self):
        a = self.project("a")
        self.machine.add_legacy("windows", a)
        for schema, extra in ((1, ()), (1, ("--update",)), (1, ("--schedule",)), (2, ("--update",)), (2, ("--schedule",))):
            self.set_schema(schema)  # 2: --weekly but no --daily
            code, out, err = self.run_main(a, "windows", *extra)
            self.assertIn("has no --daily (schema 3 or newer)", err)
            self.assertEqual(self.machine.tasks, {install.legacy_task_name(a)})
        self.assertEqual((self.machine.writes(), self.listed()), ([], []))
        self.assertFalse((self.thome / "bin").exists())

    def test_the_windows_task_file_has_a_name_of_its_own(self):
        fixed = self.base / "tagteam-models.xml"
        fixed.write_text("somebody's file", encoding="utf-8")
        seen = []
        real = self.machine.__call__

        def runner(argv, input_text=None):
            if "/XML" in argv and argv[1] == "/Create":
                seen.append(argv[argv.index("/XML") + 1])
            return real(argv, input_text)
        a = self.project("a")
        with mock.patch.object(tempfile, "tempdir", str(self.base)):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(install.main([str(a), "--source", str(self.src), "--schedule"], runner, "windows"), 0)
        self.assertEqual(fixed.read_text(encoding="utf-8"), "somebody's file")
        (path,) = seen
        self.assertNotEqual(Path(path).name, "tagteam-models.xml")
        self.assertFalse(Path(path).exists(), "removed after the registration")

    def macos_scheduler(self, project):
        return install.Scheduler(project, "macos", self.machine, False, python="/usr/bin/py", home=self.home, uid=501,
                                 clis=[], thome=self.thome)

    def test_macos_a_plist_that_was_not_loaded_is_not_activated_by_a_rollback(self):
        a = self.project("a")
        self.run_main(a, "macos")
        self.make_weekly("macos")
        plist = self.machine.agents() / "net.tagteam.models.plist"
        weekly = plist.read_bytes()
        self.machine.loaded.clear()  # the plist is there, launchd has not loaded it
        self.machine.calls.clear()
        self.machine.fail = lambda argv: argv[:2] == ["launchctl", "bootstrap"]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.macos_scheduler(a).schedule(), 1)
        self.assertEqual(self.machine.writes(), [["launchctl", "bootstrap"]], "no bootout, no second bootstrap of the old job")
        self.assertEqual(plist.read_bytes(), weekly)
        self.assertEqual(self.machine.loaded, set())

    def test_macos_a_failed_write_and_a_failed_rollback_warn_and_leave_the_task_missing(self):
        a = self.project("a")
        self.run_main(a, "macos")
        plist = self.machine.agents() / "net.tagteam.models.plist"
        old = plist.read_bytes()
        self.machine.fail = lambda argv: argv[:2] == ["launchctl", "bootstrap"]

        def broken(path, data):
            raise OSError("disk full")
        err = io.StringIO()
        with mock.patch.object(install, "replace_file", broken), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            self.assertEqual(self.macos_scheduler(a).schedule(), 1)
        self.assertIn("could not be loaded again (it is not registered now); run install.py --schedule", err.getvalue())
        self.assertEqual(plist.read_bytes(), old)
        self.machine.fail = lambda argv: False
        self.assertIn("weekly check: machine task missing\n", self.report(a, "macos"))

    def test_the_schedule_is_judged_by_the_collector_arguments_and_the_trigger(self):
        argv = ["C:/Py/python.exe", str(self.thome / "bin/models_collect.py")]
        daily = install.task_xml(argv + ["--daily"], "C:/u/tools--weekly-tools")  # --weekly in a folder name is not the flag
        weekly = daily.replace("<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>",
                               "<ScheduleByWeek><DaysOfWeek><Monday /></DaysOfWeek><WeeksInterval>1</WeeksInterval></ScheduleByWeek>")
        cases = ((daily, False), (weekly, True), (install.task_xml(argv + ["--weekly"], "C:/u"), True),
                 (daily[:daily.index("</Exec>")], None),  # truncated
                 (daily.replace("--daily", "--daily-x"), None), (daily.replace("models_collect.py", "other.py"), None),
                 (daily.replace("<DaysInterval>1<", "<DaysInterval>2<"), None),
                 # --weekly on a schedule someone changed by hand (every two days) is left as it is
                 (install.task_xml(argv + ["--weekly"], "C:/u").replace("<DaysInterval>1<", "<DaysInterval>2<"), None),
                 # the hour is not judged: a daily task moved by hand to 17:30 counts as current
                 (re.sub(r"T09:00:00", "T17:30:00", daily), False))
        for text, want in cases:
            with self.subTest(want=want, text=text[-120:]):
                s = install.Scheduler(self.base, "windows", lambda argv, input_text=None: (0, text))
                self.assertIs(s.is_outdated(), want)
        self.machine.agents().mkdir(parents=True, exist_ok=True)
        plist = self.machine.agents() / "net.tagteam.models.plist"
        s = install.Scheduler(self.base, "macos", self.machine, home=self.home, uid=501)
        for args, interval, want in ((["/usr/bin/py", "/t/bin/models_collect.py", "--daily"], {"Hour": 9, "Minute": 0}, False),
                                     (["/usr/bin/py", "/t/bin/models_collect.py", "--weekly"], {"Hour": 9, "Minute": 0}, True),
                                     (["/usr/bin/py", "/t/bin/models_collect.py", "--daily"], {"Weekday": 1, "Hour": 9, "Minute": 0}, True),
                                     (["/bin/echo", "--weekly"], {"Weekday": 1, "Hour": 9, "Minute": 0}, None),  # not our collector
                                     (["/usr/bin/py", "/t/bin/models_collect.py", "--weekly-x"], {"Weekday": 1}, None)):
            with self.subTest(args=args, interval=interval):
                args = [str(self.thome / "bin/models_collect.py") if a == "/t/bin/models_collect.py" else a for a in args]
                plist.write_bytes(plistlib.dumps({"ProgramArguments": args, "StartCalendarInterval": interval}))
                self.assertIs(s.is_outdated(), want)
        s = install.Scheduler(self.base, "linux", self.machine)
        for line, want in (("0 9 * * * cd /t && /usr/bin/py /t/bin/models_collect.py --daily >> /t/weekly.log 2>&1 # tagteam-models", False),
                           ("0 9 * * 1 cd /t && /usr/bin/py /t/bin/models_collect.py --daily >> /t/weekly.log 2>&1 # tagteam-models", True),
                           ("0 9 * * * cd /t && /usr/bin/py /t/bin/models_collect.py --weekly >> /t/weekly.log 2>&1 # tagteam-models", True),
                           ("0 9 * * * cd /t && /usr/bin/py /t/bin/models_collect.py --weekly-x # tagteam-models", None),
                           ("0 9 1 * * cd /t && /usr/bin/py /t/bin/models_collect.py --daily # tagteam-models", None)):
            with self.subTest(line=line):
                self.machine.crontab = line.replace("/t/bin/models_collect.py", f'\"{self.thome / "bin/models_collect.py"}\"') + "\n"
                self.assertIs(s.is_outdated(), False if "--weekly-x" in line else want)

    def test_macos_a_plist_that_cannot_be_written_brings_the_old_job_back(self):
        a = self.project("a")
        self.run_main(a, "macos")
        plist = self.machine.agents() / "net.tagteam.models.plist"
        old = plist.read_bytes()
        self.machine.calls.clear()

        def broken(path, data):
            raise OSError("disk full")
        with mock.patch.object(install, "replace_file", broken), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.macos_scheduler(a).schedule(), 1)
        # the job goes before the plist is written (see test_macos_boots_the_old_job_out_before_the_new_plist_is_written);
        # a write that fails loads the old job from its untouched plist again
        self.assertEqual(self.machine.writes(), [["launchctl", "bootout"], ["launchctl", "bootstrap"]])
        self.assertIn("net.tagteam.models", self.machine.loaded)
        self.assertEqual(plist.read_bytes(), old)

    def test_macos_a_failed_bootstrap_is_a_failure_and_the_old_job_comes_back(self):
        a = self.project("a")
        self.run_main(a, "macos")
        plist = self.machine.agents() / "net.tagteam.models.plist"
        old = plist.read_bytes()
        first = []

        def fail(argv):
            if argv[:2] == ["launchctl", "bootstrap"]:
                first.append(1)
                return len(first) == 1  # the new one is refused, the old one loads again
            return False
        self.machine.fail = fail
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = self.macos_scheduler(a).schedule()
        self.assertEqual(code, 1)
        self.assertIn("scheduling FAILED", out.getvalue())
        self.assertEqual(plist.read_bytes(), old)
        self.assertIn("net.tagteam.models", self.machine.loaded)
        # no previous job: the failed plist is removed
        plist.unlink()
        self.machine.loaded.clear()
        self.machine.fail = lambda argv: argv[:2] == ["launchctl", "bootstrap"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.macos_scheduler(a).schedule(), 1)
        self.assertFalse(plist.exists())

    def test_macos_removal_counts_only_when_the_job_is_gone(self):
        a = self.project("a")
        self.run_main(a, "macos")
        plist = self.machine.agents() / "net.tagteam.models.plist"
        self.machine.fail = lambda argv: argv[:2] == ["launchctl", "bootout"]  # bootout refused, the job is still loaded
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.macos_scheduler(a).remove_task(), 1)
        self.assertIn("removal FAILED, still registered", out.getvalue())
        self.assertTrue(plist.exists() and (self.thome / "bin/models_collect.py").is_file())
        self.machine.loaded.clear()  # bootout fails with "not loaded" and launchd confirms it: gone
        self.machine.fail = lambda argv: argv[:2] == ["launchctl", "bootout"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.macos_scheduler(a).remove_task(), 0)
        self.assertFalse(plist.exists())
        self.assertFalse((self.thome / "bin/models_collect.py").exists())

    def test_windows_an_unknown_query_result_is_never_treated_as_missing(self):
        a = self.project("a")
        self.run_main(a, "windows")
        denied = lambda argv, input_text=None: (1, "ERROR: Access is denied.")
        s = install.Scheduler(a, "windows", denied, False, thome=self.thome)
        with self.assertRaises(install.CronReadError):
            s.is_registered()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            install.weekly_report(a, "windows", denied)
        self.assertIn("weekly check: machine task unverified", out.getvalue())
        self.assertNotIn("machine task missing", out.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            code = install.Scheduler(a, "windows", denied, False, thome=self.thome).unschedule()
        self.assertEqual(code, 1)
        self.assertTrue((self.thome / "bin/models_collect.py").is_file(), "nothing is deleted on a guess")

    def test_scheduler_output_that_cannot_be_parsed_does_not_abort_the_check(self):
        a = self.project("a")
        huge = lambda argv, input_text=None: (0, '"' + "x" * 200000 + '"\n') if argv[-2:] == ["/FO", "CSV"] else (0, "")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            install.weekly_report(a, "windows", huge)
        self.assertIn("older install unverified", out.getvalue())
        with mock.patch.dict(os.environ):
            os.environ.pop(install.SKIP_SCHEDULER_ENV, None)
            self.run_main(a, "windows")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                install.check(a, self.src, plat="windows", runner=huge)
        self.assertTrue(out.getvalue().rstrip().splitlines()[-1].startswith("check:"), out.getvalue()[-300:])
        with mock.patch.object(subprocess, "run", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")):
            self.assertEqual(REAL_RUN_CMD(["x"])[0], 127)

    def test_dry_run_changes_nothing(self):
        for plat in PLATFORMS:
            with self.subTest(plat=plat):
                self.machine = FakeMachine(self.home)
                a = self.project("a-" + plat)
                self.run_main(a, plat)  # installed
                self.machine.add_legacy(plat, a)
                shutil.rmtree(self.thome)
                self.machine.calls.clear()
                for flag in ("--schedule", "--unschedule"):
                    code, out, err = self.run_main(a, plat, flag, "--dry-run")
                    self.assertEqual(code, 0, err)
                    self.assertIn("[dry-run]", out)
                self.assertEqual(self.machine.writes(), [])
                self.assertFalse(self.thome.exists())
                self.assertEqual(len(self.machine.legacy_tasks(plat)), 1)

    def test_check_reports_the_machine_task_the_project_the_cache_and_old_tasks(self):
        a, b = self.project("a"), self.project("b")
        self.machine.add_legacy("windows", b)
        self.run_main(a, "windows")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            install.weekly_report(a, "windows", self.machine)
        text = out.getvalue()
        self.assertIn("weekly check: machine task registered\n", text)
        self.assertIn("weekly check: this project registered\n", text)
        self.assertIn("weekly check: cache none\n", text)
        self.assertIn("WARN weekly check: 1 per-project task(s) left from an older install (removed when each project is updated)\n", text)
        self.assertIn("CLI-only transition pending or unverified", text)

    def test_check_warns_when_the_policy_is_weekly_but_nothing_is_registered(self):
        a = self.project("a")
        cache = self.thome / "cache"
        cache.mkdir(parents=True)
        stamp = lambda days: (install.utc_now() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (cache / "cli-claude.json").write_text(json.dumps({"fetched": stamp(0)}), encoding="utf-8")
        (cache / "cli-openai.json").write_text(json.dumps({"fetched": stamp(3)}), encoding="utf-8")
        (cache / "aa.json").write_text(json.dumps({"fetched": stamp(7)}), encoding="utf-8")
        (cache / "cli-google.json").write_text("{broken", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            install.weekly_report(a, "windows", self.machine)
        text = out.getvalue()
        self.assertIn("weekly check: machine task missing\n", text)
        self.assertIn("weekly check: this project not registered\n", text)
        self.assertIn("weekly check: cache claude 0d, google ?, openai 3d\n", text)
        self.assertIn("WARN weekly check: the machine task tagteam-models is missing", text)
        self.assertIn("WARN weekly check: this project is not in", text)
        (a / "AGENTS.md").write_text("## Project policy\n- Model list check: off\n", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            install.weekly_report(a, "windows", self.machine)
        self.assertNotIn("WARN", out.getvalue(), "policy off: missing is as it should be")

    def test_check_goes_on_when_the_scheduler_cannot_be_asked(self):
        a = self.project("a")
        self.machine.fail = lambda argv: True
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            install.weekly_report(a, "linux", self.machine)  # crontab -l fails with something that is not "no crontab"
        self.assertIn("weekly check: machine task unverified", out.getvalue())
        self.assertIn("older install unverified", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            install.weekly_report(a, "windows", self.machine)
        self.assertIn("older install unverified", out.getvalue())

    def test_check_through_main_runs_the_weekly_report_unless_the_scheduler_is_skipped(self):
        a = self.project("a")
        self.run_main(a, "windows")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {install.SKIP_SCHEDULER_ENV: "1"}), contextlib.redirect_stdout(out):
            install.check(a, self.src, plat="windows", runner=self.machine)
        self.assertIn("weekly check: skipped", out.getvalue())
        with mock.patch.object(install, "weekly_report") as report, contextlib.redirect_stdout(io.StringIO()):
            install.main([str(a), "--check", "--source", str(self.src)], self.machine, "windows")
        report.assert_called_once()
        self.assertEqual(report.call_args[0][1:], ("windows", self.machine))

    def test_old_task_counts_on_each_platform(self):
        for plat in PLATFORMS:
            with self.subTest(plat=plat):
                self.machine = FakeMachine(self.home)
                a = self.project("a-" + plat)
                for name in ("x", "y", "z"):
                    self.machine.add_legacy(plat, self.project(name + plat))
                self.run_main(a, plat)  # a machine task next to them: not counted
                sched = install.Scheduler(a, plat, self.machine, home=self.home, thome=self.thome)
                self.assertEqual(sched.count_legacy(), 3)
                self.assertEqual(self.machine.machine_tasks(plat), 1)

    def test_commands_per_platform(self):
        a = self.project("a")
        self.run_main(a, "windows")
        self.assertEqual([c[:4] for c in self.machine.calls if c[:2] == ["schtasks", "/Create"]],
                         [["schtasks", "/Create", "/TN", "tagteam-models"]])
        self.run_main(a, "windows", "--unschedule")
        self.assertIn(["schtasks", "/Delete", "/TN", "tagteam-models", "/F"], self.machine.calls)
        self.machine = FakeMachine(self.home)
        self.run_main(a, "macos")
        plist = self.machine.agents() / "net.tagteam.models.plist"
        self.assertIn(["launchctl", "bootstrap", "gui/501", str(plist)], self.machine.calls)
        self.run_main(a, "macos", "--unschedule")
        self.assertIn(["launchctl", "bootout", "gui/501/net.tagteam.models"], self.machine.calls)
        self.assertFalse(plist.exists())
        self.machine = FakeMachine(self.home)
        self.machine.crontab = "5 5 * * * other job\n"
        self.run_main(a, "linux")
        self.assertEqual(self.machine.crontab.splitlines()[0], "5 5 * * * other job")
        self.run_main(a, "linux", "--unschedule")
        self.assertEqual(self.machine.crontab, "5 5 * * * other job\n")


OWN_HOOKS = {
    "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "./scripts/block-rm.sh --strict", "timeout": 5}]}],
    "PostToolUse": [{"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "prettier --write"}]}],
    "SessionStart": [{"hooks": [{"type": "command", "command": "direnv export json"}]},
                     {"hooks": [{"type": "http", "url": "http://localhost:9/start"}]}],
}
OLD_GUARD = "python3 .claude/tagteam/role_guard.py {} --host claude"


def old_hook(event, spelling=OLD_GUARD):
    return {"type": "command", "command": spelling.format(event)}


class ClaudeSettingsMergeTests(unittest.TestCase):
    """install and --update replace only tagteam's own handlers in .claude/settings.json."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.src = build_source(base / "src")
        shutil.copy(REAL_SETTINGS, self.src / "harness/claude/settings.json")
        self.dst = base / "proj"
        (self.dst / ".claude").mkdir(parents=True)
        self.path = self.dst / ".claude/settings.json"
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for k in ("TAGTEAM_AA_API_KEY", "TAGTEAM_CONFIG_DIR", "TAGTEAM_STATE_DIR"):
            os.environ.pop(k, None)

    def write(self, obj, raw=None):
        self.path.write_bytes(raw if raw is not None else json.dumps(obj, indent=2).encode("utf-8"))

    def doc(self):
        return json.loads(self.path.read_text(encoding="utf-8-sig"))

    def run_install(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = install.main([str(self.dst), "--source", str(self.src), "--yes", *extra])
        return code, out.getvalue(), err.getvalue()

    def backups(self):
        folder = self.dst / ".tagteam/backups"
        return sorted(folder.iterdir()) if folder.is_dir() else []

    def tree(self):
        """Every file of the project (a link as its target), to prove that a refused install wrote nothing."""
        seen = {}
        for root, dirs, files in os.walk(self.dst):
            for name in dirs + files:
                p = Path(root, name)
                seen[p.relative_to(self.dst).as_posix()] = (os.readlink(p) if p.is_symlink()
                                                            else p.read_bytes() if p.is_file() else None)
        return seen

    def tagteam_count(self, hooks, event):
        return sum(install.is_claude_tagteam_hook(h) for g in hooks[event] for h in g["hooks"])

    def test_the_projects_own_hooks_stay_and_each_event_gets_one_tagteam_handler(self):
        self.write({"permissions": {"allow": ["x"]}, "hooks": copy.deepcopy(OWN_HOOKS)})
        code, out, err = self.run_install()
        self.assertEqual(code, 0, err)
        doc = self.doc()
        self.assertEqual(doc["permissions"], {"allow": ["x"]})
        self.assertEqual(doc["subagentPromptCacheTtl"], "1h")
        hooks = doc["hooks"]
        self.assertEqual(list(hooks), ["PreToolUse", "PostToolUse", "SessionStart", "UserPromptSubmit"])
        self.assertEqual(hooks["PostToolUse"], OWN_HOOKS["PostToolUse"])
        self.assertEqual(hooks["PreToolUse"][0], OWN_HOOKS["PreToolUse"][0])
        self.assertEqual(hooks["SessionStart"][:2], OWN_HOOKS["SessionStart"])
        for event in ("PreToolUse", "SessionStart", "UserPromptSubmit"):
            self.assertEqual(self.tagteam_count(hooks, event), 1, event)
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(self.backups()[0].parent.parent.name, ".tagteam")
        self.assertRegex(out, r"backup\s+\.tagteam/backups/settings\.json\.\d{8}T\d{6}Z")
        self.assertRegex(out, r"updated\s+\.claude/settings\.json")

    def test_a_second_update_keeps_the_file_and_makes_no_backup(self):
        original = json.dumps({"hooks": copy.deepcopy(OWN_HOOKS)}, indent=2).encode("utf-8")
        self.write(None, original)
        self.run_install()
        first = self.path.read_bytes()
        self.assertEqual(self.backups()[0].read_bytes(), original)
        for _ in range(2):
            code, out, err = self.run_install("--update")
            self.assertEqual(code, 0, err)
            self.assertRegex(out, r"kept\s+\.claude/settings\.json")
            self.assertNotIn("backup", out)
            self.assertEqual(self.path.read_bytes(), first)
        self.assertEqual(len(self.backups()), 1)

    def test_a_new_file_is_the_template_and_gets_no_backup(self):
        code, out, err = self.run_install()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.doc(), json.loads(REAL_SETTINGS.read_text(encoding="utf-8")))
        self.assertRegex(out, r"created\s+\.claude/settings\.json")
        self.assertEqual(self.backups(), [])
        self.assertRegex(self.run_install("--update")[1], r"kept\s+\.claude/settings\.json")

    def test_old_template_handlers_are_replaced_wherever_they_sit(self):
        project = {"type": "command", "command": "./mine.sh"}
        self.write({"hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [old_hook("PreToolUse"), project]},       # mixed with a project hook
                           {"matcher": "Read", "hooks": [old_hook("PreToolUse")]},               # another matcher, tagteam only
                           {"matcher": "Edit", "hooks": [{"type": "command", "command": "./edit.sh"}]}],
            "SessionStart": [{"hooks": [old_hook("SessionStart", "python .claude\\tagteam\\role_guard.py {}")]}],
            "Stop": [{"hooks": [old_hook("Stop")]}],                                              # an event the template does not use
            "Notification": [{"hooks": [project, old_hook("Notification")]}],
        }})
        code, out, err = self.run_install()
        self.assertEqual(code, 0, err)
        hooks = self.doc()["hooks"]
        self.assertNotIn("Stop", hooks)
        self.assertEqual(hooks["Notification"], [{"hooks": [project]}])
        self.assertEqual(hooks["PreToolUse"][0], {"matcher": "Bash", "hooks": [project]})
        self.assertEqual(hooks["PreToolUse"][2], {"matcher": "Edit", "hooks": [{"type": "command", "command": "./edit.sh"}]})
        self.assertEqual(len(hooks["PreToolUse"]), 3)  # the template group sits where the first removed group was
        self.assertEqual(self.tagteam_count(hooks, "PreToolUse"), 1)
        self.assertEqual(self.tagteam_count(hooks, "SessionStart"), 1)
        self.assertEqual(hooks["PreToolUse"][1]["hooks"][0]["command"], json.loads(REAL_SETTINGS.read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
        self.assertIn("hooks.PreToolUse[0]: removed a tagteam handler that shared a group with other hooks", out)
        self.assertIn("hooks.Notification[0]", out)
        self.assertEqual(install.claude_hook_drift(self.dst, self.src, hooks)[:2], ([], []))
        self.assertRegex(self.run_install("--update")[1], r"kept\s+\.claude/settings.json")

    def test_a_group_that_was_empty_before_is_the_projects_and_stays(self):
        self.write({"hooks": {"PreToolUse": [{"matcher": "X", "hooks": []}, {"matcher": "Bash", "hooks": [old_hook("PreToolUse")]}]}})
        self.run_install()
        groups = self.doc()["hooks"]["PreToolUse"]
        self.assertEqual(groups[0], {"matcher": "X", "hooks": []})
        self.assertEqual(len(groups), 2)

    def test_the_template_group_takes_the_place_of_the_one_it_replaces(self):
        own = {"hooks": [{"type": "command", "command": "./own.sh"}]}
        self.write({"hooks": {"SessionStart": [own], "UserPromptSubmit": [{"hooks": [old_hook("UserPromptSubmit")]}],
                              "PreToolUse": [{"matcher": "Bash", "hooks": [old_hook("PreToolUse")]}],
                              "PostToolUse": [own]}})
        self.run_install()
        self.assertEqual(list(self.doc()["hooks"]), ["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse"])
        self.write({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [old_hook("PreToolUse")]}, own]}})
        self.run_install()
        groups = self.doc()["hooks"]["PreToolUse"]
        self.assertEqual([g["hooks"][0]["command"] == "./own.sh" for g in groups], [False, True])  # in place, not at the end

    def test_the_guard_is_recognised_by_its_invocation_not_by_a_mention(self):
        yes = install.is_claude_tagteam_hook
        template = json.loads(REAL_SETTINGS.read_text(encoding="utf-8"))["hooks"]
        self.assertTrue(all(yes(h) for g in template.values() for gr in g for h in gr["hooks"]))
        for command in ('python3 "${CLAUDE_PROJECT_DIR}/.claude/tagteam/role_guard.py" X', "python .claude\\tagteam\\role_guard.py X",
                        'python3 "/abs/dir/.claude/tagteam/role_guard.py" PreToolUse --host claude',
                        '"C:\\Python\\python.exe" "C:\\proj\\.claude\\tagteam\\role_guard.py" PreToolUse',
                        "python ./.claude/tagteam/role_guard.py Stop"):
            self.assertTrue(yes({"command": command}), command)
        wrapper = template["PreToolUse"][0]["hooks"][0]["command"]
        for command in ('./project-audit.sh; exec "$p" ".claude/tagteam/role_guard.py" PreToolUse',
                        'my-python-wrapper ".claude/tagteam/role_guard.py" PreToolUse',
                        'xpython ".claude/tagteam/role_guard.py" PreToolUse', "echo hi; " + wrapper,
                        wrapper.replace("exit 2;", "exit 2; ./audit.sh;"), wrapper + "; ./after.sh", "./wrap-role_guard.py X", "python tools/role_guard.py X", "./protect.sh # .claude/tagteam/role_guard.py",
                        "./protect.sh # .claude/tagteam/role_guard.py PreToolUse",
                        "python tools/.claude/tagteam/role_guard.py.custom", "python tools/.claude/tagteam/role_guard.py PreToolUse",
                        "./w.sh .claude/tagteam/role_guard.py X", "python .claude/tagteam/role_guard.py",
                        'python ".claude/tagteam/role_guard.py X', "python .claude/tagteam/role_guard.py X Y"):
            self.assertFalse(yes({"command": command}), command)
        self.assertFalse(yes({"type": "http", "url": "http://x/.claude/tagteam/role_guard.py"}))
        self.assertFalse(yes("python .claude/tagteam/role_guard.py X"))
        shout = {"command": "python .CLAUDE/TAGTEAM/ROLE_GUARD.PY PreToolUse"}
        with mock.patch.object(install, "is_windows", return_value=True):
            self.assertTrue(yes(shout))  # Windows ignores case in paths
        with mock.patch.object(install, "is_windows", return_value=False):
            self.assertFalse(yes(shout))

    def test_project_hooks_that_only_mention_the_guard_stay_and_are_listed(self):
        mine = [{"type": "command", "command": c} for c in (
            "./protect.sh # .claude/tagteam/role_guard.py", "python tools/.claude/tagteam/role_guard.py.custom",
            "python tools/.claude/tagteam/role_guard.py PreToolUse", "./wrap-role_guard.py PreToolUse")]
        self.write({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": mine + [old_hook("PreToolUse")]}]}})
        code, out, err = self.run_install()
        self.assertEqual(code, 0, err)
        group = self.doc()["hooks"]["PreToolUse"][0]
        self.assertEqual(group["hooks"], mine)
        for i in range(4):
            self.assertIn(f"hooks.PreToolUse[0].hooks[{i}] mentions the tagteam guard but is not a tagteam handler; check it", out)
        self.assertEqual([m for m, _, _ in install.settings_guard_hooks(self.dst, "PreToolUse")],
                         ["mcp__ccd_session__start_session|Bash|PowerShell|Agent|Edit|Write|MultiEdit|NotebookEdit"])

    def test_a_windows_case_variant_is_replaced_not_duplicated(self):
        self.write({"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "python .CLAUDE/TAGTEAM/ROLE_GUARD.PY PreToolUse"}]}]}})
        with mock.patch.object(install, "is_windows", return_value=True):
            self.assertEqual(self.run_install()[0], 0)
            self.assertEqual(self.tagteam_count(self.doc()["hooks"], "PreToolUse"), 1)
            self.assertEqual(len(self.doc()["hooks"]["PreToolUse"]), 1)

    def test_a_read_only_settings_file_is_refused(self):
        self.write({"permissions": {}})
        before = self.tree()
        os.chmod(self.path, 0o444)
        self.addCleanup(os.chmod, self.path, 0o666)
        code, out, err = self.run_install()
        self.assertEqual((code, self.tree()), (1, before))
        self.assertIn("is read-only", err)

    def test_the_link_check_is_repeated_just_before_the_file_is_replaced(self):
        original = json.dumps({"hooks": copy.deepcopy(OWN_HOOKS)}).encode("utf-8")
        self.write(None, original)
        real, calls = install.file_link_problem, []

        def later_a_link(target, rel):
            if rel != install.SETTINGS_REL:
                return real(target, rel)
            calls.append(rel)
            return real(target, rel) if len(calls) == 1 else "is a link or resolves elsewhere"
        with mock.patch.object(install, "file_link_problem", later_a_link):
            code, out, err = self.run_install()
        self.assertEqual(code, 1)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertIn("is a link or resolves elsewhere; it was not touched", err)
        self.assertEqual(self.backups(), [])

    BAD = [("not json", b"{ nope", "is not valid JSON"),
           ("not utf-8", b'{"a": "\xff"}', "cannot be read"),
           ("a list", b"[]", "is not a JSON object"),
           ("hooks list", b'{"hooks": []}', "'hooks' is not an object"),
           ("hooks null", b'{"hooks": null}', "'hooks' is not an object"),
           ("event string", b'{"hooks": {"Stop": "x"}}', "hooks.Stop is not a list"),
           ("group string", b'{"hooks": {"Stop": ["x"]}}', "hooks.Stop[0] is not a group object"),
           ("group without hooks", b'{"hooks": {"Stop": [{"matcher": "x"}]}}', "hooks.Stop[0] is not a group object"),
           ("group hooks object", b'{"hooks": {"Stop": [{"hooks": {}}]}}', "hooks.Stop[0] is not a group object"),
           ("handler number", b'{"hooks": {"Other": [{"hooks": [1]}]}}', "hooks.Other[0].hooks[0] is not an object")]

    def test_a_settings_file_that_cannot_be_merged_stops_the_install_and_writes_nothing(self):
        for name, raw, why in self.BAD:
            with self.subTest(name):
                self.write(None, raw)
                (self.dst / "AGENTS.md").write_text("mine\n", encoding="utf-8")
                before = self.tree()
                code, out, err = self.run_install("--update")
                self.assertEqual(code, 1, err)
                self.assertIn(why, err)
                self.assertIn("nothing was written", err)
                self.assertEqual(out, "")
                self.assertEqual(self.tree(), before)  # not one file added or changed, no state folder, no backup

    def test_a_broken_template_stops_the_install_too(self):
        (self.src / "harness/claude/settings.json").write_text('{"hooks": {"PreToolUse": ["new"]}}', encoding="utf-8")
        before = self.tree()
        code, out, err = self.run_install()
        self.assertEqual((code, self.tree()), (1, before))
        self.assertIn("hooks.PreToolUse[0] is not a group object", err)

    def test_a_linked_settings_file_is_refused(self):
        real = self.dst / "dotfiles-settings.json"
        real.write_text('{"permissions": {}}', encoding="utf-8")
        made = 0
        for kind in ("symlink", "hard link"):
            with self.subTest(kind):
                if self.path.exists() or self.path.is_symlink():
                    self.path.unlink()
                try:
                    (os.symlink if kind == "symlink" else os.link)(real, self.path)
                except (OSError, NotImplementedError):
                    continue  # this platform or account cannot make that kind of link
                made += 1
                before = self.tree()
                code, out, err = self.run_install()
                self.assertEqual(code, 1, err)
                self.assertRegex(err, r"link|hard links")
                self.assertEqual(self.tree(), before)
                self.assertEqual(real.read_text(encoding="utf-8"), '{"permissions": {}}')
        if not made:
            self.skipTest("cannot create links here")

    def test_a_byte_order_mark_is_kept_and_a_crlf_file_with_the_same_content_is_kept(self):
        self.write(None, b"\xef\xbb\xbf" + json.dumps({"hooks": copy.deepcopy(OWN_HOOKS)}).encode("utf-8"))
        self.run_install()
        merged = self.path.read_bytes()
        self.assertTrue(merged.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(self.tagteam_count(self.doc()["hooks"], "PreToolUse"), 1)
        self.assertEqual(self.doc()["hooks"]["PostToolUse"], OWN_HOOKS["PostToolUse"])
        self.path.write_bytes(merged.replace(b"\n", b"\r\n"))
        code, out, err = self.run_install("--update")
        self.assertRegex(out, r"kept\s+\.claude/settings.json")
        self.assertEqual(self.path.read_bytes(), merged.replace(b"\n", b"\r\n"))
        self.assertEqual(len(self.backups()), 1)

    def test_the_backup_is_a_byte_exact_copy_and_names_do_not_collide(self):
        original = b'{"hooks":{"Stop":[]},   "x":  1}\r\n'
        self.write(None, original)
        with mock.patch.object(install.time, "strftime", return_value="20260101T000000Z"):
            self.run_install()
            self.path.write_bytes(original)
            self.run_install("--update")
        self.assertEqual([b.name for b in self.backups()], ["settings.json.20260101T000000Z", "settings.json.20260101T000000Z-2"])
        self.assertTrue(all(b.read_bytes() == original for b in self.backups()))

    def test_when_the_state_folder_cannot_hold_the_backup_it_goes_next_to_the_file(self):
        original = json.dumps({"hooks": {}}).encode("utf-8")
        self.write(None, original)
        blocker = self.dst / "blocker"
        blocker.write_text("a file", encoding="utf-8")
        with mock.patch.object(install, "installed_state_dir", return_value=blocker / "state"):
            code, out, err = self.run_install()
        self.assertEqual(code, 0, err)
        self.assertIn("the state folder cannot hold the backup", err)
        self.assertEqual((self.dst / ".claude/settings.json.bak").read_bytes(), original)
        self.assertRegex(out, r"backup\s+\.claude/settings\.json\.bak")

    def test_a_failed_replacement_is_an_error_with_the_backup_and_leaves_the_original(self):
        original = json.dumps({"hooks": copy.deepcopy(OWN_HOOKS)}).encode("utf-8")
        self.write(None, original)
        real = install.replace_file

        def refuse(path, data):
            if path.name == "settings.json":
                raise PermissionError("sharing violation")
            return real(path, data)
        with mock.patch.object(install, "replace_file", refuse):
            code, out, err = self.run_install()
        self.assertEqual(code, 1)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.backups()[0].read_bytes(), original)
        self.assertIn("PermissionError", err)
        self.assertIn(str(self.backups()[0]), err)
        self.assertIn("re-run --update", err)
        self.assertIn(".tagteam", (self.dst / ".gitignore").read_text(encoding="utf-8"))  # the backup is ignored even then

    def test_a_missing_state_folder_is_a_warning_and_the_backup_goes_next_to_the_file(self):
        self.write({"hooks": {}})
        with mock.patch.object(install, "installed_state_dir", return_value=None):
            code, out, err = self.run_install()
        self.assertEqual(code, 0, err)
        self.assertIn("no usable state folder", err)
        self.assertTrue((self.dst / ".claude/settings.json.bak").is_file())

    def test_a_lone_surrogate_is_a_refusal_not_a_traceback(self):
        self.write(None, rb'{"note": "\ud800"}')
        before = self.tree()
        code, out, err = self.run_install()
        self.assertEqual((code, self.tree()), (1, before))
        self.assertIn("cannot be written as UTF-8", err)

    def test_a_symlinked_settings_file_is_refused_where_symlinks_cannot_be_made(self):
        self.write({"permissions": {}})
        before = self.tree()
        with mock.patch.object(Path, "is_symlink", lambda p: p.name == "settings.json"):
            code, out, err = self.run_install()
        self.assertEqual((code, self.tree()), (1, before))
        self.assertIn("is a link or resolves elsewhere", err)

    def test_a_file_changed_during_the_install_is_not_overwritten(self):
        self.write({"hooks": copy.deepcopy(OWN_HOOKS)})
        real = install.copy_tree
        late = b'{"late": 1}'

        def edit_then_copy(*a, **kw):
            self.path.write_bytes(late)
            return real(*a, **kw)
        with mock.patch.object(install, "copy_tree", edit_then_copy):
            code, out, err = self.run_install()
        self.assertEqual(code, 1)
        self.assertEqual(self.path.read_bytes(), late)
        self.assertIn("changed while tagteam was installing", err)

    def test_other_hooks_are_listed_without_their_commands(self):
        secret = {"type": "command", "command": 'API_TOKEN="s3cr3t value" ./hooks/check.sh --password hunter2'}
        self.write({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [secret]}],
                              "PostToolUse": [{"hooks": [{"type": "command", "command": "other-tool"}]}]}})
        (self.dst / ".claude/settings.local.json").write_text(json.dumps({"hooks": {"SessionStart": [
            {"hooks": [{"type": "http", "url": "https://user:pw@hooks.example.com/x?token=abc"},
                       {"type": "mcp_tool", "server": "srv", "tool": "t"}, {"type": "prompt", "prompt": "do secret things"}]}]}}),
            encoding="utf-8")
        code, out, err = self.run_install()
        self.assertEqual(code, 0, err)
        self.assertIn("note: other hooks run next to tagteam's on these events", out)
        self.assertRegex(out, r'PreToolUse\s+\.claude/settings\.json\s+command\s+matcher "Bash"\s+check\.sh')
        self.assertRegex(out, r"SessionStart\s+\.claude/settings\.local\.json\s+http\s+\(no matcher\)\s+hooks\.example\.com")
        self.assertRegex(out, r"mcp_tool\s+\(no matcher\)\s+srv/t")
        self.assertNotIn("other-tool", out)  # PostToolUse is not an event tagteam uses
        self.assertIn("updatedInput", out)
        for leak in ("s3cr3t", "hunter2", "pw@", "token=abc", "--password", "secret things"):
            self.assertNotIn(leak, out + err)
        out2 = self.run_install("--update")[1]  # the same notice every time
        self.assertIn("check.sh", out2)

    def test_no_notice_without_other_hooks(self):
        self.write({"hooks": {"PostToolUse": copy.deepcopy(OWN_HOOKS["PostToolUse"])}})
        self.assertNotIn("other hooks", self.run_install()[1])

    def test_the_cache_ttl_is_added_only_when_the_project_has_none(self):
        self.write({"subagentPromptCacheTtl": "5m"})
        code, out, err = self.run_install()
        self.assertEqual(self.doc()["subagentPromptCacheTtl"], "5m")
        self.assertIn('subagentPromptCacheTtl is "5m" here and was kept', out)
        self.write({"subagentPromptCacheTtl": "1h"})
        self.assertNotIn("subagentPromptCacheTtl", self.run_install("--update")[1])
        self.write({})
        self.run_install("--update")
        self.assertEqual(self.doc()["subagentPromptCacheTtl"], "1h")

    def test_check_reports_a_missing_or_changed_handler_as_an_error_and_duplicates_as_warnings(self):
        self.run_install()
        template = json.loads(REAL_SETTINGS.read_text(encoding="utf-8"))["hooks"]
        hooks = self.doc()["hooks"]
        self.assertEqual(install.claude_hook_drift(self.dst, self.src, hooks), ([], [], []))
        gone = copy.deepcopy(hooks)
        gone["PreToolUse"] = []
        errors, warnings, _ = install.claude_hook_drift(self.dst, self.src, gone)
        self.assertEqual([e.split(";")[0] for e in errors], ["settings.json missing: PreToolUse: no tagteam hook"])
        self.assertIn("--update", errors[0])
        changed = copy.deepcopy(hooks)
        changed["SessionStart"][0]["hooks"][0]["timeout"] = 99
        errors, warnings, _ = install.claude_hook_drift(self.dst, self.src, changed)
        self.assertEqual(len(errors), 1)
        self.assertIn("settings.json different: SessionStart: timeout: have 99, want 10", errors[0])
        dup = copy.deepcopy(hooks)
        dup["PreToolUse"].append(copy.deepcopy(template["PreToolUse"][0]))
        dup["Stop"] = [{"hooks": [old_hook("Stop")]}]
        dup["UserPromptSubmit"][0]["hooks"].append({"type": "command", "command": "./mine.sh"})
        errors, warnings, _ = install.claude_hook_drift(self.dst, self.src, dup)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 3, warnings)
        self.assertTrue(any("PreToolUse: duplicate tagteam hook" in w for w in warnings))
        self.assertTrue(any("Stop: tagteam hook for an event the template does not use" in w for w in warnings))
        self.assertTrue(any("UserPromptSubmit[0]: a tagteam hook shares a group with other hooks" in w for w in warnings))
        no_template = install.claude_hook_drift(self.dst, self.src / "nowhere", hooks)
        self.assertEqual((no_template[0], no_template[1]), ([], []))
        self.assertIn("unverified", no_template[2][0])
        self.assertIn("does not mention role_guard.py", install.claude_hook_drift(self.dst, self.src / "nowhere", {})[1][0])

    def test_a_folder_that_is_a_link_is_refused_even_when_settings_json_is_missing(self):
        elsewhere = self.dst.parent / "elsewhere"
        elsewhere.mkdir()
        (self.dst / ".claude").rmdir()
        try:
            if os.name == "nt":  # a junction needs no privilege
                subprocess.run(["cmd", "/c", "mklink", "/J", str(self.dst / ".claude"), str(elsewhere)], check=True, capture_output=True)
            else:
                os.symlink(elsewhere, self.dst / ".claude")
        except (OSError, subprocess.SubprocessError):
            self.skipTest("cannot create a directory link here")
        before = self.tree()
        code, out, err = self.run_install()
        self.assertEqual((code, self.tree()), (1, before))
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertIn("is a link or resolves elsewhere", err)

    def test_a_new_settings_file_is_created_without_replacing_one_that_appears_meanwhile(self):
        real = install.copy_tree
        late = b'{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "./mine.sh"}]}]}}'

        def appear_then_copy(*a, **kw):
            self.path.write_bytes(late)
            return real(*a, **kw)
        with mock.patch.object(install, "copy_tree", appear_then_copy):
            code, out, err = self.run_install()
        self.assertEqual(code, 1)
        self.assertEqual(self.path.read_bytes(), late)
        self.assertIn("appeared while tagteam was installing", err)
        self.assertEqual([p.name for p in self.path.parent.iterdir() if p.name.endswith(".tmp")], [])
        with mock.patch.object(install, "create_new_file", side_effect=PermissionError("denied")):
            self.path.unlink()
            code, out, err = self.run_install()
        self.assertEqual(code, 1)
        self.assertIn("could not be created (PermissionError", err)
        self.assertFalse(self.path.exists())

    def test_create_new_file_never_replaces_and_leaves_no_temporary_file(self):
        target = self.dst / "sub/x.json"
        install.create_new_file(target, b"one")
        with self.assertRaises(FileExistsError):
            install.create_new_file(target, b"two")
        self.assertEqual(target.read_bytes(), b"one")
        self.assertEqual([p.name for p in target.parent.iterdir()], ["x.json"])
        other = self.dst / "sub/y.json"
        with mock.patch.object(install.os, "link", side_effect=OSError("no hard links here")):  # e.g. FAT
            install.create_new_file(other, b"three")
            with self.assertRaises(FileExistsError):
                install.create_new_file(other, b"four")
        self.assertEqual(other.read_bytes(), b"three")
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["x.json", "y.json"])
        third = self.dst / "sub/z.json"

        def appears_then_no_links(src, dst):  # another process wins the race, and this file system has no hard links
            Path(dst).write_bytes(b"theirs")
            raise OSError("no hard links here")
        with mock.patch.object(install.os, "link", appears_then_no_links), self.assertRaises(FileExistsError):
            install.create_new_file(third, b"mine")
        self.assertEqual(third.read_bytes(), b"theirs")
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["x.json", "y.json", "z.json"])

    def test_json_nested_too_deeply_to_copy_is_a_refusal_not_a_traceback(self):
        deep = b"[" * 600 + b"]" * 600
        self.write(None, b'{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "./x.sh", "extra": ' + deep + b"}]}]}}")
        before = self.tree()
        code, out, err = self.run_install()
        self.assertEqual((code, self.tree()), (1, before))
        self.assertIn("nested too deeply", err)

    def test_the_notice_never_shows_assignment_values_or_unparseable_commands(self):
        commands = ["$env:API_TOKEN='supersecret'; ./protect.ps1", "set API_TOKEN=supersecret and more && ./run.cmd",
                    "export API_TOKEN=supersecret; ./sh-hook.sh", 'API_TOKEN="supersecret', "API_TOKEN=supersecret ./plain.sh"]
        self.write({"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": c} for c in commands]}]}})
        code, out, err = self.run_install()
        self.assertEqual(code, 0, err)
        self.assertNotIn("supersecret", out + err)
        self.assertNotIn("more", out.split("other hooks")[1])
        for name in ("protect.ps1", "run.cmd", "sh-hook.sh", "plain.sh"):
            self.assertIn(name, out)
        self.assertEqual([install.hook_program(c) for c in commands], ["protect.ps1", "run.cmd", "sh-hook.sh", "", "plain.sh"])

    def test_a_byte_order_mark_does_not_hide_the_installed_commands_from_check(self):
        self.run_install()
        self.path.write_bytes(b"\xef\xbb\xbf" + self.path.read_bytes())
        self.assertEqual(len(install.settings_guard_hooks(self.dst, "PreToolUse")), 1)
        self.assertEqual(install.claude_hook_drift(self.dst, self.src, self.doc()["hooks"])[:2], ([], []))

    def test_check_exits_0_with_a_warning_for_a_duplicate_only(self):
        self.run_install()
        doc = self.doc()
        doc["hooks"]["PreToolUse"].append(copy.deepcopy(doc["hooks"]["PreToolUse"][0]))
        self.write(doc)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = install.main([str(self.dst), "--source", str(self.src), "--check"])
        self.assertIn("WARN     settings.json: PreToolUse: duplicate tagteam hook", out.getvalue())
        self.assertEqual(code, 0, out.getvalue())

    def test_check_fails_for_a_file_with_the_handler_removed(self):
        self.run_install()
        doc = self.doc()
        del doc["hooks"]["PreToolUse"]
        self.write(doc)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = install.main([str(self.dst), "--source", str(self.src), "--check"])
        self.assertEqual(code, 1)
        self.assertIn("ERROR    settings.json missing: PreToolUse: no tagteam hook", out.getvalue())


class DecodeOutputTests(unittest.TestCase):
    """A Windows console on code page 65001 makes schtasks answer in UTF-8 while Python's locale encoding is cp949."""
    AM = b"\xec\x98\xa4\xec\xa0\x84"  # a two-character time marker in UTF-8, as schtasks printed it
    AM_CP949 = b"\xbf\xc0\xc0\xfc"  # the same marker in cp949

    def test_utf8_output_is_read_whole(self):
        line = b'"\\tagteam-models-28055827","2026-11-23 ' + self.AM + b' 9:00:00","Ready"'
        text = install.decode_output(line)
        self.assertIn("tagteam-models-28055827", text)
        self.assertIn("9:00:00", text)

    def test_locale_output_never_raises_and_keeps_the_ascii(self):
        line = b'"\\tagteam-models-28055827","2026-11-23 ' + self.AM_CP949 + b' 9:00:00","Ready"'
        text = install.decode_output(line)
        self.assertIn("tagteam-models-28055827", text)

    def test_utf8_and_cp949_markers_both_decode_to_the_same_text(self):
        marker = "\uc624\uc804"
        self.assertIn(marker, install.decode_output(b"x " + self.AM + b" y"))
        with mock.patch.object(install.locale, "getpreferredencoding", return_value="cp949"):
            self.assertIn(marker, install.decode_output(b"x " + self.AM_CP949 + b" y"))

    def test_run_cmd_reads_bytes_and_passes_input(self):
        code, out = REAL_RUN_CMD([sys.executable, "-c",
                                     "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read() + bytes([0xec, 0x98]))"],
                                    "crontab line\n")
        self.assertEqual(code, 0)
        self.assertIn("crontab line", out)  # an undecodable tail does not empty the output


if __name__ == "__main__":
    unittest.main()
