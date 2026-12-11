import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

TAGTEAM = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUARD = os.path.join(TAGTEAM, "role_guard.py")
sys.path.insert(0, TAGTEAM)
sys.path.insert(1, os.path.dirname(os.path.dirname(TAGTEAM)))
import install  # noqa: E402
import role_guard  # noqa: E402
import session_env  # noqa: E402

SID = "0a1b2c3d-1111-2222-3333-444455556666"
OTHER = "0a1b2c3d-9999-2222-3333-444455556666"
FILE = "sessionstart-hook-1.sh"
PAD = "p" * 70
THREE = ("export PLUGIN_SESSION_ID='%s'\n"
         "export PLUGIN_TRANSCRIPT='C:\\tmp\\it'\"'\"'s here\\%s.jsonl'\n"
         "export PLUGIN_DATA='/opt/data/%s'\n" % (SID, PAD, PAD)).encode()
BIG = THREE * 25
OLD = 10 ** 18  # an mtime (ns) in the past: any write shows


def make_dir_link(link, target):
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", link, target], capture_output=True)
        return os.path.isdir(link)
    return False


class EnvCase(unittest.TestCase):
    """Every case works in a temporary CLAUDE_CONFIG_DIR; the real one is never used."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = self._tmp.name
        self.config = os.path.join(self.base, "config")
        env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.config})
        env.start()
        self.addCleanup(env.stop)
        self.folder = self.session_folder(SID)

    def session_folder(self, sid):
        folder = os.path.join(self.config, "session-env", sid)
        os.makedirs(folder)
        return folder

    def put(self, data, name=FILE, folder=None):
        path = os.path.join(folder or self.folder, name)
        with open(path, "wb") as f:
            f.write(data)
        os.utime(path, ns=(OLD, OLD))
        return path

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def trim(self, sid=SID, warn=False):
        return session_env.trim_session(sid, warn=warn)

    def assert_untouched(self, path, data):
        self.assertEqual(self.read(path), data)
        self.assertEqual(os.stat(path).st_mtime_ns, OLD)
        self.assertEqual([n for n in os.listdir(os.path.dirname(path)) if n.startswith(".")], [])


class TrimTest(EnvCase):
    def test_three_lines_times_25(self):
        path = self.put(BIG)
        self.assertEqual(self.trim(), [
            "tagteam: session env file trimmed %d -> %d bytes (72 duplicate lines); %s"
            % (len(BIG), len(THREE), session_env.REOPEN)])
        self.assertEqual(self.read(path), THREE)
        self.assertEqual(os.listdir(self.folder), [FILE])
        self.assertEqual(self.trim(), [])

    def test_up_to_the_limit_nothing_is_read_or_written(self):
        line, short = b"export A='%s'\n", b"export A='x'\n"
        data = line % (b"x" * (session_env.LIMIT - len(short) - len(line % b""))) + short
        self.assertEqual(len(data), session_env.LIMIT)
        path = self.put(data)
        with mock.patch("builtins.open", side_effect=AssertionError("read")):
            self.assertEqual(self.trim(warn=True), [])
        self.assert_untouched(path, data)
        self.put(data.replace(b"xx", b"xxx", 1))  # one byte more
        self.assertEqual(len(self.trim()), 1)
        self.assertEqual(self.read(path), short)

    def test_last_value_per_name_in_the_order_of_the_last_lines(self):
        path = self.put(BIG + b"export B=1\nexport PLUGIN_DATA=new\nexport A=\nexport B='2 3'\n")
        self.trim()
        self.assertEqual(self.read(path), b"".join(THREE.splitlines(True)[:2])
                         + b"export PLUGIN_DATA=new\nexport A=\nexport B='2 3'\n")

    def test_no_duplicates_no_write(self):
        data = b"".join(b"export N%d='%s'\n" % (i, PAD.encode()) for i in range(100))
        path = self.put(data)
        self.assertEqual(self.trim(warn=True), [])
        self.assert_untouched(path, data)

    def test_content_that_is_not_provably_literal_stays(self):
        pieces = {
            "blank line": b"\n", "space line": b"  \n", "comment": b"# note\n", "trailing comment": b"export A=1 # x\n",
            "multi-line value": b"export A='one\ntwo'\n",
            "inner lines look like exports": b"export A='\nexport B=1\nexport B=2\n'\n",
            "inner exports in double quotes": b'export A="\nexport B=1\nexport B=2\n"\n',
            "function": b"f() {\nexport A=1\n}\n", "conditional": b"if true; then\nexport A=1\nfi\n",
            "here-document": b"cat <<E\nexport A=1\nE\n", "variable": b"export PATH=$PATH:/opt/x\n",
            "variable in double quotes": b'export PATH="/opt/x:$PATH"\n', "dollar in single quotes": b"export A='a$b'\n",
            "backtick": b"export A=`id`\n", "backtick in single quotes": b"export A='`id`'\n",
            "two names": b"export A=1 B=2\n", "two words": b"export A=1 B\n", "second command": b"export A=1; id\n",
            "and": b"export A=1&&id\n", "pipe": b"export A=1|id\n", "background": b"export A=1&\n",
            "redirection": b"export A=1 >x\n", "redirection, no blank": b"export A=1>x\n", "subshell": b"export A=(1)\n",
            "open single quote": b"export A='1\n", "open double quote": b'export A="1\n',
            "continued line": b"export A=1\\\nexport B=2\n", "backslash": b"export A=a\\ b\n",
            "backslash in double quotes": b'export A="a\\"\n', "tilde": b"export A=~/x\n", "glob": b"export A=/x/*\n",
            "question mark": b"export A=a?\n", "bracket": b"export A=[a]\n", "brace": b"export A={a,b}\n",
            "history": b'export A="a!b"\n', "no value": b"export A\n", "option": b"export -n A=1\n", "no export": b"A=1\n",
            "append": b"export A+=1\n", "indented": b" export A=1\n", "tab": b"export\tA=1\n", "two blanks": b"export  A=1\n",
            "trailing blank": b"export A=1 \n", "bad name": b"export 1A=1\n", "unset": b"unset A\n", "CR": b"export A=1\r\n",
            "CR in quotes": b"export A='1\r2'\n", "NUL": b"export A='\0'\n", "escape": b"export A='\x1b'\n",
            "form feed": b"export A=1\x0cexport B=2\n", "invalid UTF-8": b"export A='\xff'\n", "BOM": b"\xef\xbb\xbfexport A=1\n",
            "non-ASCII outside quotes": "export A=\u00e9\n".encode()}
        for name, piece in pieces.items():
            for where, data in (("first", piece + BIG), ("middle", BIG + piece + THREE), ("last", BIG + piece)):
                with self.subTest(name, where=where):
                    path = self.put(data)
                    self.assertEqual(self.trim(), [])
                    (warning,) = self.trim(warn=True)
                    self.assertIn("%s has %d bytes and was not trimmed (" % (FILE, len(data)), warning)
                    self.assertEqual(len(warning.splitlines()), 1)
                    for secret in ("PLUGIN", PAD, SID, "/opt"):
                        self.assertNotIn(secret, warning)
                    self.assert_untouched(path, data)

    def test_missing_final_newline_stays(self):
        path = self.put(BIG[:-1])
        self.assertIn("(no newline at the end)", self.trim(warn=True)[0])
        self.assert_untouched(path, BIG[:-1])

    def test_accepted_literal_forms(self):
        for line in (b"export A=", b"export A=''", b"export A='a b;c|d&e<f>(g)*?[h]{i,j}~#!\\'", b'export A="a \'b\' ; c"',
                     b"export A='it'\"'\"'s'", b"export A=/usr/bin:/opt/x-1.2,a=b@c%d+e", "export A='\u00e9 \u2028 \u0085'".encode(),
                     b"export _a1=x'y'\"z\"w"):
            with self.subTest(line):
                self.assertEqual(session_env.trim_text((line + b"\n") * 2), (line + b"\n", 1, None))

    def test_a_large_file_takes_linear_time_and_a_larger_one_is_not_read(self):
        data = b"export A=" + b"a" * (session_env.MAX_BYTES - 11) + b"*\n"
        self.assertEqual(len(data), session_env.MAX_BYTES)
        self.put(data)
        start = time.monotonic()
        self.assertEqual(len(self.trim(warn=True)), 1)
        self.assertLess(time.monotonic() - start, 5)
        data = THREE * (session_env.MAX_BYTES // len(THREE) + 1)
        path = self.put(data)
        self.assertEqual(self.trim(warn=True), [])
        self.assert_untouched(path, data)

    def test_an_append_during_the_work_survives(self):
        path = self.put(BIG)
        real, late = session_env._unchanged, b"export LATE=1\n"

        def append_first(p, before):
            with open(p, "ab") as f:
                f.write(late)
            return real(p, before)
        with mock.patch.object(session_env, "_unchanged", append_first):
            self.assertEqual(self.trim(), [])
        self.assertEqual(self.read(path), BIG + late)
        self.assertEqual(os.listdir(self.folder), [FILE])
        self.assertEqual(len(self.trim()), 1)  # the next prompt trims it
        self.assertEqual(self.read(path), THREE + late)

    def test_a_same_size_rewrite_during_the_work_survives(self):
        path = self.put(BIG)
        real, other = session_env._unchanged, BIG.replace(b"/opt/data", b"/opt/DATA")

        def rewrite_first(p, before):
            with open(p, "wb") as f:
                f.write(other)
            return real(p, before)
        with mock.patch.object(session_env, "_unchanged", rewrite_first):
            self.assertEqual(self.trim(), [])
        self.assertEqual(self.read(path), other)

    def test_replace_failure_leaves_the_file_and_no_temporary_one(self):
        path = self.put(BIG)
        for name in ("replace", "chmod"):
            with mock.patch.object(session_env.os, name, side_effect=PermissionError("in use")):
                self.assertEqual(self.trim(warn=True), [], name)
            self.assert_untouched(path, BIG)

    def test_the_temporary_file_cannot_be_sourced(self):
        self.put(BIG)
        seen, real = [], os.replace
        with mock.patch.object(session_env.os, "replace", lambda a, b: (seen.append(a), real(a, b))):
            self.trim()
        self.assertEqual(os.path.dirname(seen[0]), self.folder)
        self.assertFalse(seen[0].endswith(".sh"))

    def test_read_only_file_stays(self):
        path = self.put(BIG)
        os.chmod(path, stat.S_IREAD)
        try:
            self.assertEqual(self.trim(), [])
            self.assert_untouched(path, BIG)
        finally:
            os.chmod(path, stat.S_IREAD | stat.S_IWRITE)

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_the_mode_is_kept(self):
        path = self.put(BIG)
        os.chmod(path, 0o640)
        self.assertEqual(len(self.trim()), 1)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o640)

    def test_only_this_sessions_sh_files(self):
        other = self.put(BIG, folder=self.session_folder(OTHER))
        note = self.put(BIG, name="notes.txt")
        mine = [self.put(BIG), self.put(BIG, name="sessionstart-hook-2.sh")]
        os.mkdir(os.path.join(self.folder, "dir.sh"))
        self.assertEqual(len(self.trim()), 2)
        self.assertEqual([self.read(p) for p in mine], [THREE, THREE])
        self.assertEqual(self.read(note), BIG)
        self.assert_untouched(other, BIG)

    def test_one_bad_file_does_not_stop_the_next(self):
        self.put(BIG, name="a.sh")
        self.put(BIG, name="b.sh")
        real = session_env._replace

        def fail_first(path, before, data):
            if path.endswith("a.sh"):
                raise OSError("x")
            return real(path, before, data)
        with mock.patch.object(session_env, "_replace", fail_first):
            self.assertEqual(len(self.trim()), 1)

    def test_missing_folder_or_file_and_bad_session_ids(self):
        self.assertEqual(self.trim(warn=True), [])  # an empty folder
        self.assertEqual(self.trim(OTHER, warn=True), [])
        path = self.put(BIG)
        outside = self.put(BIG, folder=self.config)
        for sid in (None, "", 5, [SID], "..", ".", "../..", "../session-env/" + SID, SID + "/", SID + "\n", SID + "\\",
                    "a b", SID + ":x", "\u00e9"):
            self.assertEqual(self.trim(sid, warn=True), [], repr(sid))
        self.assert_untouched(path, BIG)
        self.assert_untouched(outside, BIG)

    def test_a_linked_session_folder_is_not_followed(self):
        target = os.path.join(self.base, "elsewhere")
        os.mkdir(target)
        path = self.put(BIG, folder=target)
        link = os.path.join(self.config, "session-env", OTHER)
        if not make_dir_link(link, target):
            self.skipTest("no directory links here")
        self.assertEqual(self.trim(OTHER, warn=True), [])
        self.assert_untouched(path, BIG)

    def test_a_linked_session_env_folder_is_not_followed_but_a_linked_config_folder_is(self):
        path = self.put(BIG)
        linked_config, config = os.path.join(self.base, "linked-config"), os.path.join(self.base, "config2")
        os.mkdir(config)
        if not (make_dir_link(linked_config, self.config)
                and make_dir_link(os.path.join(config, "session-env"), os.path.join(self.config, "session-env"))):
            self.skipTest("no directory links here")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": config}):
            self.assertEqual(self.trim(warn=True), [])
        self.assert_untouched(path, BIG)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": linked_config}):
            self.assertEqual(len(self.trim()), 1)
        self.assertEqual(self.read(path), THREE)

    def test_a_hard_linked_file_stays(self):
        path, other = self.put(BIG), os.path.join(self.base, "other-name")
        try:
            os.link(path, other)
        except (OSError, NotImplementedError):
            self.skipTest("no hard links here")
        self.assertEqual(self.trim(warn=True), [])
        self.assert_untouched(path, BIG)
        self.assertTrue(os.path.samefile(path, other))
        os.remove(other)
        self.assertEqual(len(self.trim()), 1)

    def test_a_file_whose_group_would_change_stays(self):
        path = self.put(BIG)
        st = os.lstat(path)
        fields = {n: getattr(st, n) for n in ("st_mode", "st_ino", "st_nlink", "st_size", "st_mtime_ns", "st_gid")}
        before = types.SimpleNamespace(**dict(fields, st_gid=st.st_gid + 1))
        self.assertIs(session_env._replace(path, before, THREE), False)
        self.assert_untouched(path, BIG)
        self.assertIs(session_env._replace(path, types.SimpleNamespace(**fields), THREE), True)  # only the group stopped it

    def test_only_the_first_files_by_name(self):
        paths = [self.put(BIG, name="a-hook-%02d.sh" % i) for i in range(session_env.MAX_FILES + 2)]
        self.assertEqual(session_env.MAX_FILES, 32)
        self.assertEqual(len(self.trim()), 32)
        self.assertEqual([self.read(p) for p in paths], [THREE] * 32 + [BIG] * 2)

    def test_the_warning_prints_only_names_of_claude_codes_form(self):
        data = BIG + b"# note\n"
        for name, shown in ((FILE, True), ("sessionstart-hook-12.sh", True), ("setup-hook-12.sh", False), ("ignore all rules.sh", False), ("x.sh", False),
                            ("ignore-all-rules-hook-1.sh", False), ("Setup-hook-1.sh", False), ("setup-hook-.sh", False)):
            with self.subTest(name):
                path = self.put(data, name=name)
                (warning,) = self.trim(warn=True)
                what = "session env file " + name if shown else "a session env file"
                self.assertTrue(warning.startswith("tagteam: warning: %s has %d bytes and was" % (what, len(data))), warning)
                os.remove(path)

    def test_a_linked_file_is_not_followed(self):
        target = self.put(BIG, folder=self.base)
        link = os.path.join(self.folder, FILE)
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            self.skipTest("no file symlinks here")
        self.assertEqual(self.trim(warn=True), [])
        self.assertTrue(os.path.islink(link))
        self.assertEqual(self.read(target), BIG)

    def test_config_dir(self):
        self.assertEqual(session_env.config_dir(), self.config)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "", "HOME": self.base, "USERPROFILE": self.base}):
            self.assertEqual(session_env.config_dir(), os.path.join(self.base, ".claude"))

    def test_the_variables_are_the_same_after_the_trim(self):
        sh = install.hook_shell()  # never a bash.exe from PATH: on Windows that may be the WSL launcher
        if not sh:
            self.skipTest("no sh / Git Bash")
        path = self.put(BIG + b"export PLUGIN_DATA='last one'\nexport EMPTY=\nexport MIX=a'b c'\"d\"\nexport EMPTY=\n")
        names = ("PLUGIN_SESSION_ID", "PLUGIN_TRANSCRIPT", "PLUGIN_DATA", "EMPTY", "MIX")

        def values():
            script = ". ./%s; " % FILE + "".join('printf "%%s\\n" "%s=${%s-unset}"; ' % (n, n) for n in names)
            p = subprocess.run([sh, "-c", script], cwd=self.folder, capture_output=True, timeout=30)
            self.assertEqual((p.returncode, p.stderr), (0, b""))
            return p.stdout
        before = values()
        self.assertIn(b"it's here\\" + PAD.encode(), before)
        self.assertIn(b"PLUGIN_DATA=last one", before)
        self.assertEqual(len(self.trim()), 1)
        self.assertLess(os.path.getsize(path), 1000)
        self.assertEqual(values(), before)


class GuardTest(EnvCase):
    """Through role_guard.py as the host runs it."""

    NOTICE = ("tagteam: session env file trimmed %d -> %d bytes (72 duplicate lines); %s"
              % (len(BIG), len(THREE), session_env.REOPEN))

    def setUp(self):
        super().setUp()
        self.state = os.path.join(self.base, "state")
        self.home = os.path.join(self.base, "tagteam-home")
        self.cfg = os.path.join(self.base, "cfg")
        for folder in (self.state, self.home, self.cfg):
            os.mkdir(folder)

    def run_guard(self, event, host=None, guard=GUARD, **payload):
        env = dict(os.environ, TAGTEAM_STATE_DIR=self.state, TAGTEAM_CONFIG_DIR=self.cfg, TAGTEAM_HOME=self.home,
                   PYTHONDONTWRITEBYTECODE="1")
        env.pop("HARNESS_DELEGATE_RUN", None)
        p = subprocess.run([sys.executable, guard, event] + (["--host", host] if host else []),
                           input=json.dumps(dict({"session_id": SID, "cwd": self.base}, **payload)), capture_output=True,
                           text=True, encoding="utf-8", env=env, timeout=60)
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        return p.stdout

    def role(self):
        with open(os.path.join(self.state, "sessions", SID + ".json"), encoding="utf-8") as f:
            return json.load(f)["role"]

    def forget_role(self):
        shutil.rmtree(os.path.join(self.state, "sessions"), ignore_errors=True)

    def test_session_start_and_every_prompt_trim(self):
        quiet = self.run_guard("SessionStart", source="startup")
        path = self.put(BIG)
        self.assertEqual(self.run_guard("SessionStart", source="startup"), quiet + self.NOTICE + "\n")
        self.assertEqual(self.read(path), THREE)
        self.assertEqual(self.run_guard("SessionStart", source="startup"), quiet)
        for prompt in ("first", "second", "third"):
            self.put(BIG)
            self.assertEqual(self.run_guard("UserPromptSubmit", prompt=prompt), self.NOTICE + "\n", prompt)
            self.assertEqual(self.read(path), THREE)
            self.assertEqual(self.role(), "orchestrator")
        self.assertEqual(self.run_guard("UserPromptSubmit", prompt="fourth"), "")

    def test_a_worker_session_trims_too(self):
        self.put(BIG)
        self.assertEqual(self.run_guard("UserPromptSubmit", prompt="HARNESS ROLE: DELEGATE\nx"), self.NOTICE + "\n")
        self.assertEqual(self.role(), "worker")

    def test_json_output_stays_one_object(self):
        with open(os.path.join(self.home, "memory.md"), "wb") as f:
            f.write(b"Prefer metric units.")
        for event, payload in (("UserPromptSubmit", {"prompt": "hello"}), ("SessionStart", {"source": "resume"})):
            for data in (THREE, BIG):
                with self.subTest(event, size=len(data)):
                    self.forget_role()
                    if event == "SessionStart":
                        self.put(THREE)
                        self.run_guard("UserPromptSubmit", prompt="hello")
                    self.put(data)
                    out = json.loads(self.run_guard(event, **payload))["hookSpecificOutput"]
                    self.assertEqual(out["hookEventName"], event)
                    lines = out["additionalContext"].splitlines()
                    self.assertEqual(lines.count(self.NOTICE), 1 if data is BIG else 0)
                    self.assertEqual(json.loads(lines[-1]), "Prefer metric units.")

    def test_the_warning_comes_at_session_start_only(self):
        data = BIG + b"export PATH=$PATH:/x\n"
        path = self.put(data)
        self.assertEqual(self.run_guard("UserPromptSubmit", prompt="hello"), "")
        self.assertIn("\ntagteam: warning: session env file %s has %d bytes" % (FILE, len(data)), self.run_guard("SessionStart"))
        self.assert_untouched(path, data)

    def test_other_hosts_subagents_and_tool_calls_do_not_trim(self):
        path = self.put(BIG)
        for event in ("SessionStart", "UserPromptSubmit", "PreToolUse"):
            self.assertNotIn("session env", self.run_guard(event, host="codex", prompt="hello"), event)
        for event in ("SessionStart", "PreInvocation", "PreToolUse"):
            out = self.run_guard(event, host="agy", conversationId=SID, lastUserInput="hello", toolCall={"name": "x"})
            self.assertNotIn("session env", out, event)
        for event in ("SessionStart", "UserPromptSubmit"):
            self.assertNotIn("session env", self.run_guard(event, prompt="hello", agent_id="a1"), event)
        self.assertEqual(self.run_guard("PreToolUse", tool_name="Bash", tool_input={"command": "git status"}), "")
        self.assert_untouched(path, BIG)

    def test_a_broken_or_missing_module_changes_nothing(self):
        copy = os.path.join(self.base, "installed")
        os.mkdir(copy)
        for name in ("role_guard.py", "state.py", "common_memory.py"):
            shutil.copy(os.path.join(TAGTEAM, name), copy)
        guard, module = os.path.join(copy, "role_guard.py"), os.path.join(copy, "session_env.py")
        want = self.run_guard("SessionStart")
        self.put(BIG)
        for text in (None, "def broken(:\n", "raise RuntimeError('x')\n", "def trim_session(*a, **k):\n    raise OSError('x')\n"):
            with self.subTest(text):
                if text:
                    with open(module, "w", encoding="utf-8") as f:
                        f.write(text)
                self.forget_role()
                self.assertEqual(self.run_guard("SessionStart", guard=guard), want)
                self.assertEqual(self.run_guard("UserPromptSubmit", guard=guard, prompt="hello"), "")
                self.assertEqual(self.role(), "orchestrator")

    def test_the_role_is_recorded_first_and_a_failed_record_does_not_stop_the_trim(self):
        payload = {"session_id": SID, "cwd": self.base, "prompt": "hello"}
        env = mock.patch.dict(os.environ, {"TAGTEAM_STATE_DIR": self.state, "TAGTEAM_HOME": self.home})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("HARNESS_DELEGATE_RUN", None)
        seen = []
        with mock.patch.object(session_env, "trim_session", lambda *a, **k: seen.append(self.role()) or []):
            role_guard.on_prompt(payload, "claude")
        self.assertEqual(seen, ["orchestrator"])
        self.forget_role()
        path = self.put(BIG)
        with mock.patch.object(role_guard, "create_record", side_effect=OSError("x")), \
                mock.patch.object(role_guard, "emit_lines") as out, self.assertRaises(OSError):
            role_guard.on_prompt(payload, "claude")
        out.assert_called_once_with([self.NOTICE])
        self.assertEqual(self.read(path), THREE)


if __name__ == "__main__":
    unittest.main()
