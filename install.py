#!/usr/bin/env python3
"""tagteam installer: install / update / check. Standard library only (Python 3.9+).

    python install.py <target> [--update] [--vcs git|perforce|none] [--source DIR] [--yes]
    python install.py <target> --check [--host claude|codex|agy] [--live] [--source DIR]
    python install.py <target> --repair-hooks [--yes]      (preview unless --yes)
    python install.py <target> --schedule | --unschedule [--dry-run]
"""
import argparse
import ast
import copy
import csv
import difflib
import errno
import hashlib
import importlib.util
import json
import locale
import os
import plistlib
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

try:
    import tomllib  # Python 3.11+
except ImportError:  # 3.9 and 3.10 (Apple's /usr/bin/python3): trust_levels() reads the lines instead
    tomllib = None

POLICY_MARK = "## Project policy"


class Report:
    def __init__(self):
        self.items = []
        self.notes = []  # lines printed after the file list

    def add(self, state, path):
        self.items.append((state, str(path).replace("\\", "/")))

    def print(self):
        for state in ("created", "backup", "updated", "removed", "kept"):
            for s, p in self.items:
                if s.split(" ")[0] == state:
                    print(f"  {s:8} {p}")
        for line in self.notes:
            print(line)


def same_but_line_endings(old, new):
    """True when two texts differ only in \r\n versus \n. Only valid UTF-8 without a NUL byte counts as text; any other
    file (a binary one, even without a NUL) is compared exactly, and a lone \r is not a line ending, so a file that
    changes anything else is never taken for the same one."""
    try:
        if b"\0" in old or b"\0" in new:
            raise ValueError("binary")
        old.decode("utf-8"), new.decode("utf-8")
    except ValueError:  # UnicodeDecodeError too
        return old == new
    return old.replace(b"\r\n", b"\n") == new.replace(b"\r\n", b"\n")


def put(rep, target, rel, data, *, keep_existing=False, note=""):
    """Write bytes to target/rel and record created/updated/kept. A file that differs only in line endings (a
    core.autocrlf=true checkout) is kept: rewriting it would show as a change in git with no change in content."""
    dst = target / rel
    if dst.exists():
        if keep_existing or same_but_line_endings(dst.read_bytes(), data):
            rep.add("kept" + note, rel)
            return
        state = "updated"
    else:
        state = "created"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)
    rep.add(state, rel)


GUARD_REL = ".claude/tagteam/role_guard.py"
STATE_REL = ".claude/tagteam/state.py"
SESSION_ENV_REL = ".claude/tagteam/session_env.py"


def map_strings(v, fn):
    """v with fn applied to every string inside the JSON value."""
    if isinstance(v, str):
        return fn(v)
    if isinstance(v, list):
        return [map_strings(x, fn) for x in v]
    if isinstance(v, dict):
        return {k: map_strings(x, fn) for k, x in v.items()}
    return v


def localize_hooks(src, guard):
    """Codex runs hooks in the session cwd: point at the absolute, quoted guard path."""
    quoted = '"' + str(guard.resolve()).replace("\\", "/") + '"'
    obj = map_strings(json.loads(src.read_text(encoding="utf-8")),
                      lambda s: s.replace('"' + GUARD_REL + '"', GUARD_REL).replace(GUARD_REL, quoted))
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


HOOKS_REL = Path(".codex/hooks.json")
GUARD_NAME = "role_guard.py"
TRUST_NOTE = ("Codex trusts each hook by its definition. Open this project in an interactive codex session and trust the "
              "tagteam hooks; until then a new or changed hook is skipped silently, with no warning.")


CODEX_TRACKED = (f"{HOOKS_REL.as_posix()} is tracked by git; it holds this machine's absolute guard path; "
                 f"untrack it with: git rm --cached {HOOKS_REL.as_posix()} (then commit)")  # tagteam never untracks it itself


CODEX_UNKNOWN = f"cannot tell whether git tracks {HOOKS_REL.as_posix()} (git is missing, timed out or cannot read the index)"


def expected_codex_hooks(source, target):
    """The template's hooks.json with the guard path made absolute, as install writes it. None without a template."""
    src = source / "harness" / "codex" / "hooks.json"
    if not src.is_file():
        return None
    return json.loads(localize_hooks(src, target / GUARD_REL).decode("utf-8"))


AGY_HOOKS_REL = ".agents/hooks.json"  # machine-local like .codex/hooks.json: the guard path in it is absolute
AGY_TEMPLATE_REL = Path("harness/agy/hooks.json")
AGY_KEY = "tagteam"  # the only key of that file this installer owns; others (a user's own hooks) stay as they are


def agy_interpreter():
    """What the agy hook commands call: python on Windows, else python3 when this machine has it, else python."""
    return "python" if is_windows() or not shutil.which("python3") else "python3"


def expected_agy_hooks(source, target):
    """The "tagteam" value of the template's agy hooks.json as install writes it (absolute quoted guard path, this
    machine's interpreter). None without a template."""
    src = source / AGY_TEMPLATE_REL
    if not src.is_file():
        return None
    doc = json.loads(localize_hooks(src, target / GUARD_REL).decode("utf-8"))
    return map_strings(doc.get(AGY_KEY), lambda s: re.sub(r"^python3 ", agy_interpreter() + " ", s))


def agy_same_entry(have, want):
    """Whether two "tagteam" entries are the same up to the interpreter: the first word of a "command" string counts as
    the same when it is exactly python or python3 on both sides (install picks python3 when this machine has it, so the
    file differs between machines and with a PATH that has neither). Nothing else is loosened: another interpreter name
    (python3.11, a path), another argument or another field is a difference. Whether the interpreter can be found is
    reported on its own."""
    def norm(v, key=None):
        if isinstance(v, dict):
            return {k: norm(x, k) for k, x in v.items()}
        if isinstance(v, list):
            return [norm(x) for x in v]
        return re.sub(r"^python3?(?=\s)", "python", v) if key == "command" and isinstance(v, str) else v
    return norm(have) == norm(want)


def git_says(target, *args):
    """(exit code, stdout, stderr) of `git -C target args`; (None, "", "") when git cannot be run or times out."""
    try:
        p = subprocess.run(["git", "-C", str(target)] + list(args), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None, "", ""
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def git_markers(target):
    """Is there any sign of a git checkout here: GIT_DIR or GIT_WORK_TREE in the environment, or a .git in the folder or
    above it? A failed git call in such a place is not proof that there is no repository."""
    return bool(os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE")
                or any((d / ".git").exists() for d in (target, *target.parents)))


def git_tracking(target, rel):
    """'tracked', 'untracked', 'no repository' (confirmed) or 'unknown'. Only a confirmed 'no repository' lets a caller
    treat the file as untracked: a failed lookup (git missing, timeout, unreadable index, a broken .git or GIT_DIR) is
    'unknown' whenever git_markers() sees a checkout. The path is matched case-insensitively and literally, so that
    .agents/Hooks.json tracked on a case-insensitive file system counts as .agents/hooks.json (a needless refusal on a
    case-sensitive one is the safe side)."""
    rc, out, err = git_says(target, "ls-files", "--", ":(icase,literal)" + rel)
    if rc == 0:
        return "tracked" if out else "untracked"
    if git_markers(target):
        return "unknown"
    return "no repository" if rc is None or "not a git repository" in err.lower() else "unknown"


def agents_link_problem(target):
    """Why nothing may be written below target/.agents (.agents or .agents/skills is a link, a junction or resolves
    elsewhere), or None. Deeper links are not looked for (copy_tree has always followed them, .claude/ included)."""
    for rel in (".agents", ".agents/skills"):
        path = target / rel
        plain = os.path.join(os.path.realpath(target), *rel.split("/"))
        if path.is_symlink() or os.path.normcase(os.path.realpath(path)) != os.path.normcase(plain):
            return f"{rel} is a link or resolves elsewhere"
    return None


def unsafe_path_chars(path, windows):
    """The characters of a path that the hook shell would still act on inside double quotes: cmd expands %NAME% (and a
    path cannot hold "), sh expands $NAME and `...`, and a backslash or a quote changes what follows."""
    return sorted({c for c in path if c in ('%"' if windows else '$`"\\')})


def guard_path_problem(target):
    """Why the guard path cannot be written into a hook command, or None. The command quotes the path with double
    quotes, which keeps spaces but not the shell's expansion; a path that would be expanded is refused, not escaped."""
    path = str((target / GUARD_REL).resolve())
    bad = unsafe_path_chars(path, is_windows())
    if bad:
        return f"the guard path {path} contains {' '.join(repr(c) for c in bad)}, which the hook shell would expand inside quotes"
    return None


def codex_guard_path_problem(target):
    """Reject paths the localized command cannot represent literally on this platform."""
    path = str((target / GUARD_REL).resolve())
    # localize_hooks normalizes Windows separators but cannot preserve a POSIX backslash.
    special = '$`"%!' if is_windows() else '$`"\\'
    bad = sorted({c for c in path if c in special or ord(c) < 32 or 127 <= ord(c) <= 159})
    if bad:
        return (f"the guard path {path!r} contains {' '.join(repr(c) for c in bad)}, "
                "which cannot be used literally in a Codex hook command")
    return None


def file_link_problem(target, rel):
    """Why target/rel must not be replaced (it, or a folder above it, is a link, a junction or resolves elsewhere; or it has
    several hard links: a swap would turn it into a plain file or cut the link), or None. A missing file is judged by the
    folders above it."""
    path = target / rel
    plain = Path(os.path.realpath(target)) / rel
    if path.is_symlink() or os.path.normcase(os.path.realpath(path)) != os.path.normcase(str(plain)):
        return "is a link or resolves elsewhere"
    if path.is_file() and path.stat().st_nlink > 1:
        return f"has {path.stat().st_nlink} hard links"
    return None


def agy_hooks_blocker(target):
    """Why .agents/hooks.json must not be written, or None: the guard path would be expanded by the shell, .agents or
    the file is a link or resolves elsewhere (it could be a tracked file), the file has several hard links, git tracks
    it or cannot be asked (a project's own hooks file would end up in a commit), or it is not a JSON object (a user's
    file that tagteam does not understand)."""
    bad = guard_path_problem(target)
    if bad:
        return bad
    path = target / AGY_HOOKS_REL
    link = agents_link_problem(target)
    if link:
        return link
    link = file_link_problem(target, AGY_HOOKS_REL)
    if link:
        return f"{AGY_HOOKS_REL} {link}"
    tracking = git_tracking(target, AGY_HOOKS_REL)
    if tracking == "tracked":
        return f"{AGY_HOOKS_REL} is tracked by git; tagteam writes machine-local paths into it"
    if tracking == "unknown":
        return f"cannot tell whether git tracks {AGY_HOOKS_REL} (git is missing, timed out or cannot read the index)"
    if path.exists():
        try:
            if not isinstance(json.loads(path.read_text(encoding="utf-8")), dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError) as exc:
            return f"{AGY_HOOKS_REL} is not readable as a JSON object ({exc})"
    return None


def install_agy_hooks(rep, source, target):
    """Put the "tagteam" key into .agents/hooks.json: created when missing, other keys and their order kept, rewritten
    on every install and --update (agy has no hook trust that a rewrite would reset). The file is replaced through a
    temporary sibling, never written in place. Never fails the install."""
    expected = expected_agy_hooks(source, target)
    if expected is None:
        return
    blocker = agy_hooks_blocker(target)
    if blocker:
        print(f"warning: agy hooks not installed: {blocker}; --check --host agy fails until this is fixed", file=sys.stderr)
        return
    path = target / AGY_HOOKS_REL
    doc = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if doc.get(AGY_KEY) == expected:
        rep.add("kept", AGY_HOOKS_REL)
        return
    state = "updated" if path.exists() else "created"
    doc[AGY_KEY] = expected
    try:
        replace_file(path, (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    except OSError as exc:  # e.g. a Windows reader without delete sharing: this file only, the install goes on
        print(f"warning: agy hooks not installed: could not replace {AGY_HOOKS_REL} ({type(exc).__name__}: {exc})", file=sys.stderr)
        return
    rep.add(state, AGY_HOOKS_REL)


def replace_file(path, data):
    """Write data to a new, uniquely named sibling made by mkstemp (exclusive creation: an existing link of that name is
    never written through), keep the access bits of the file it replaces (POSIX), and swap it in with os.replace. The
    sibling is removed whatever happens. Raises OSError."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if not is_windows():
            if path.exists():
                shutil.copymode(path, tmp)
            else:
                os.chmod(tmp, 0o644)  # mkstemp makes it private; a new file gets the usual mode
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def is_tagteam_hook(hook):
    return isinstance(hook, dict) and any(GUARD_NAME in str(hook.get(k) or "") for k in ("command", "commandWindows"))


def tagteam_slots(groups, is_tag=is_tagteam_hook):
    """[(group index, hook index, group, hook)] of the tagteam hooks in one event's group list (others are ignored)."""
    out = []
    for gi, group in enumerate(groups if isinstance(groups, list) else []):
        hooks = group.get("hooks") if isinstance(group, dict) else None
        for hi, hook in enumerate(hooks if isinstance(hooks, list) else []):
            if is_tag(hook):
                out.append((gi, hi, group, hook))
    return out


def hook_definition(group, hook):
    """What Codex's trust is bound to: the matcher and every field of the hook."""
    d = dict(hook)
    d["matcher"] = group.get("matcher")
    return d


def definition_diff(have, want):
    return ["%s: have %s, want %s" % (k, json.dumps(have.get(k, "(absent)")), json.dumps(want.get(k, "(absent)")))
            for k in sorted(set(have) | set(want)) if have.get(k, "(absent)") != want.get(k, "(absent)")]


def missing_guard_paths(target, hook):
    out = []
    for key in ("command", "commandWindows"):
        for m in re.finditer(r'"([^"]*role_guard\.py)"|(\S*role_guard\.py)', str(hook.get(key) or "")):
            path = m.group(1) or m.group(2)
            full = Path(path) if os.path.isabs(path) else target / path
            if not full.is_file() and path not in out:
                out.append(path)
    return out


def pair_hooks(want, have):
    """Match the template's tagteam hooks to the existing ones: an identical definition first, then the
    remaining ones in order. -> ({want index: (have index or None, exact)}, [unmatched existing slots])."""
    used, pairs = set(), {}
    for wi, (_, _, egroup, ehook) in enumerate(want):
        for si, (_, _, hgroup, hhook) in enumerate(have):
            if si not in used and hook_definition(hgroup, hhook) == hook_definition(egroup, ehook):
                used.add(si)
                pairs[wi] = (si, True)
                break
    for wi in range(len(want)):
        if wi not in pairs:
            free = next((si for si in range(len(have)) if si not in used), None)
            if free is not None:
                used.add(free)
            pairs[wi] = (free, False)
    return pairs, [have[si] for si in range(len(have)) if si not in used]


def hooks_shape_error(hooks, events=None):
    """Why a settings 'hooks' value cannot be edited safely (None when it can). events: the event names to look at (a
    missing or null one is skipped), or None for every event."""
    if not isinstance(hooks, dict):
        return "'hooks' is not an object"
    for event in hooks if events is None else events:
        groups = hooks.get(event)
        if groups is None and events is not None:
            continue
        if not isinstance(groups, list):
            return f"hooks.{event} is not a list"
        for gi, group in enumerate(groups):
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                return f"hooks.{event}[{gi}] is not a group object with a 'hooks' list"
            for hi, hook in enumerate(group["hooks"]):
                if not isinstance(hook, dict):
                    return f"hooks.{event}[{gi}].hooks[{hi}] is not an object"
    return None


def hook_shape_error(current, expected):
    """Why the events the template uses cannot be edited safely (None when they can). Other events are not looked at."""
    hooks = current.get("hooks") if isinstance(current, dict) else None
    return None if hooks is None else hooks_shape_error(hooks, list(expected["hooks"]))


def diagnose_hooks(target, expected, current):
    """Drift of the tagteam entries of .codex/hooks.json: [(event, kind, text)]. kind = missing | different |
    path (these three are drift) | stale (a tagteam hook that differs from the template, kept next to a correct
    one) | extra (a duplicate or an unused event). Other entries are ignored."""
    issues = []
    have_events = current.get("hooks") if isinstance(current, dict) else None
    have_events = have_events if isinstance(have_events, dict) else {}
    for event, egroups in expected["hooks"].items():
        want, have = tagteam_slots(egroups), tagteam_slots(have_events.get(event))
        pairs, left = pair_hooks(want, have)
        for wi, (_, _, egroup, ehook) in enumerate(want):
            si, exact = pairs[wi]
            if si is None:
                issues.append((event, "missing", "%s: no tagteam hook" % event))
                continue
            _, _, hgroup, hhook = have[si]
            if not exact:
                for line in definition_diff(hook_definition(hgroup, hhook), hook_definition(egroup, ehook)):
                    issues.append((event, "different", "%s: %s" % (event, line)))
            for path in missing_guard_paths(target, hhook):
                issues.append((event, "path", "%s: the guard script does not exist: %s" % (event, path)))
        wanted = [hook_definition(g, h) for _, _, g, h in want]
        for gi, hi, hgroup, hhook in left:
            if hook_definition(hgroup, hhook) in wanted:
                issues.append((event, "extra", "%s: duplicate tagteam hook (group %d, hook %d), left as it is" % (event, gi, hi)))
            else:
                issues.append((event, "stale", "%s: tagteam hook (group %d, hook %d) differs from the template and was left as it is "
                               "(it shares a group with other hooks, or a correct one exists)" % (event, gi, hi)))
    for event, groups in have_events.items():
        if event not in expected["hooks"]:
            for gi, hi, _, _ in tagteam_slots(groups):
                issues.append((event, "extra", "%s: tagteam hook for an event the template does not use (group %d, hook %d), left as it is" % (event, gi, hi)))
    return issues


def load_codex_hooks(target):
    """(current hooks.json object or None when absent, error text or None)."""
    path = target / HOOKS_REL
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"{HOOKS_REL.as_posix()} cannot be read: {exc}"
    if not isinstance(data, dict) or ("hooks" in data and not isinstance(data["hooks"], dict)):
        return None, f"{HOOKS_REL.as_posix()} has an unexpected shape (no hooks object)"
    return data, None


def plan_repair(current, expected):
    """(new hooks.json object, action lines). Other entries keep their place: Codex's trust key holds the
    group and hook index, so a tagteam hook is replaced in place, a missing one is appended at the event's end.
    ValueError when an event the template uses has a structure that cannot be edited safely."""
    problem = hook_shape_error(current, expected)
    if problem:
        raise ValueError(problem)
    new = copy.deepcopy(current) if current else {}
    hooks = new.setdefault("hooks", {})
    actions = []
    for event, egroups in expected["hooks"].items():
        want, have = tagteam_slots(egroups), tagteam_slots(hooks.get(event))
        pairs, _ = pair_hooks(want, have)
        for wi, (_, _, egroup, ehook) in enumerate(want):
            si, exact = pairs[wi]
            if exact:
                continue
            if si is not None:
                gi, hi, hgroup, _ = have[si]
                if egroup.get("matcher") == hgroup.get("matcher") or all(is_tagteam_hook(h) for h in hgroup["hooks"]):
                    hgroup["hooks"][hi] = copy.deepcopy(ehook)
                    if "matcher" in egroup:
                        hgroup["matcher"] = egroup["matcher"]
                    else:
                        hgroup.pop("matcher", None)
                    actions.append("%s: replaced the tagteam hook in place (group %d, hook %d)" % (event, gi, hi))
                    continue
                actions.append("%s: group %d shares a matcher with other hooks; its tagteam hook stays as it is and a correct "
                               "group is appended" % (event, gi))
            group = {k: copy.deepcopy(v) for k, v in egroup.items() if k != "hooks"}
            group["hooks"] = [copy.deepcopy(ehook)]
            hooks.setdefault(event, []).append(group)
            actions.append("%s: appended the tagteam hook at the end of the event" % event)
    return new, actions


def backup_path(path):
    bak = path.with_name(path.name + ".bak")
    n = 1
    while bak.exists():
        n += 1
        bak = path.with_name(f"{path.name}.bak-{n}")
    return bak


def repair_hooks(target, source, apply):
    """Bring the tagteam entries of .codex/hooks.json back to the template. Preview unless apply."""
    if problem := codex_guard_path_problem(target):
        print(f"error: {problem}; nothing was written", file=sys.stderr)
        return 1
    expected = expected_codex_hooks(source, target)
    if expected is None:
        print(f"error: {source}/harness/codex/hooks.json not found; nothing to repair against", file=sys.stderr)
        return 1
    current, err = load_codex_hooks(target)
    if err:
        print("error: " + err + "; fix or remove it first", file=sys.stderr)
        return 1
    try:
        new, actions = plan_repair(current, expected)
    except (ValueError, AttributeError, TypeError, KeyError) as exc:
        print(f"error: {HOOKS_REL.as_posix()} has a structure repair does not edit ({exc}); nothing was written. "
              "Fix that part by hand", file=sys.stderr)
        return 1
    if not actions:
        print(f"{HOOKS_REL.as_posix()}: the tagteam hooks already match the template; nothing to do")
        return 0
    for line in actions:
        print("  " + line)
    dump = lambda obj: json.dumps(obj, indent=2, ensure_ascii=False) + "\n"  # noqa: E731
    for line in difflib.unified_diff(dump(current or {}).splitlines(), dump(new).splitlines(),
                                     "hooks.json (now)", "hooks.json (repaired)", lineterm=""):
        print("  " + line)
    if not apply:
        print("preview only: nothing was written. Run again with --yes to apply.")
        return 0
    state = git_tracking(target, HOOKS_REL.as_posix())
    if state not in ("untracked", "no repository"):  # the repository is the user's: report, write nothing, no backup either
        print(f"warning: {CODEX_TRACKED if state == 'tracked' else CODEX_UNKNOWN}; nothing was written", file=sys.stderr)
        return 1
    path = target / HOOKS_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        bak = backup_path(path)
        shutil.copy2(path, bak)
        print(f"  backup   {bak.relative_to(target).as_posix()}")
    path.write_text(dump(new), encoding="utf-8")
    print(f"  updated  {HOOKS_REL.as_posix()}")
    print(TRUST_NOTE)
    return 0


def copy_tree(rep, src_dir, target, rel_dir, pattern="*"):
    """Copy files matching pattern (recursively) from src_dir to target/rel_dir."""
    if not src_dir.is_dir():
        return
    for f in sorted(src_dir.rglob(pattern)):
        if (f.is_file() and ".local." not in f.name and "__pycache__" not in f.parts
                and "tests" not in f.relative_to(src_dir).parts):
            rel = Path(rel_dir) / f.relative_to(src_dir)
            put(rep, target, rel, f.read_bytes(), keep_existing=f.name.endswith(".local.json"))


# ---- .claude/settings.json: only tagteam's own hook handlers are replaced --------------------------------------

SETTINGS_REL = ".claude/settings.json"
SETTINGS_LOCAL_REL = ".claude/settings.local.json"
TTL_KEY = "subagentPromptCacheTtl"


class ClaudeSettingsError(Exception):
    """Why the install stops (exit 1) because of .claude/settings.json."""


PROJECT_DIR_VARS = ("${CLAUDE_PROJECT_DIR}", "$CLAUDE_PROJECT_DIR")


def guard_word_ok(word):
    """Whether one word of a command is the installed guard: .claude/tagteam/role_guard.py as the whole word, bare or below
    ./, the project dir variable or an absolute path (a project's own tools/.claude/... copy is not it). Case is ignored
    on Windows only."""
    fold = str.lower if is_windows() else str
    word, rel = fold(word), fold(GUARD_REL)
    if word == rel:
        return True
    head = word[:-len(rel) - 1] if word.endswith("/" + rel) else None
    return head is not None and (head in (".", "") or head in map(fold, PROJECT_DIR_VARS) or head.startswith("/")
                                 or re.match(r"[a-z]:(/|$)", head, re.I) is not None)


# The shell wrapper of the template, whole: nothing but this text (the echo message may differ) may come before the guard call.
WRAPPER = re.compile(r'p=; for c in python3 python; do "\$c" -c "" </dev/null >/dev/null 2>&1 && \{ p=\$c; break; \}; done; '
                     r'\[ -n "\$p" \] \|\| \{ echo "[^"$`\\]*"( >&2)?; exit [02]; \}; exec "\$p" (.+)')
PYTHON_NAME = re.compile(r"(python[0-9.]*|py)(\.exe)?", re.I)  # a whole executable name, not a word that contains one


def is_claude_tagteam_hook(hook):
    """A handler of .claude/settings.json is tagteam's when its command is exactly a guard call as the template and earlier
    templates write it: `<python> <guard> <Event> [--host H]` (python, python3, a path ending in one of them), or the
    template's whole shell wrapper ending in `exec "$p" <guard> <Event> [--host H]`. Anything else, a project's own logic
    around the call or a command that only mentions the guard, is not."""
    if not (isinstance(hook, dict) and isinstance(hook.get("command"), str)):
        return False
    wrapped = WRAPPER.fullmatch(hook["command"])
    try:
        words = shlex.split((wrapped.group(2) if wrapped else hook["command"]).replace("\\", "/"))
    except ValueError:
        return False
    if not wrapped:
        if not words or not PYTHON_NAME.fullmatch(words[0].rsplit("/", 1)[-1]):
            return False
        words = words[1:]
    return (len(words) in (2, 4) and (len(words) == 2 or words[2] == "--host") and guard_word_ok(words[0])
            and re.fullmatch(r"[A-Za-z]+", words[1]) is not None)


def merge_claude_hooks(current, template):
    """(new hooks object, note lines). Every tagteam handler is taken out of every event; groups and events that only that
    emptied are dropped (an event the template uses stays as a slot); then the template's groups go in at the place of the
    first group removed from that event, else at the end. Anything else keeps its content and order."""
    new, notes = {}, []
    for event, groups in current.items():
        kept, first, removed = [], None, False
        for gi, group in enumerate(groups):
            rest = [h for h in group["hooks"] if not is_claude_tagteam_hook(h)]
            if len(rest) == len(group["hooks"]):
                kept.append(copy.deepcopy(group))
                continue
            removed = True
            if rest:
                notes.append(f"note: hooks.{event}[{gi}]: removed a tagteam handler that shared a group with other hooks")
                kept.append(dict(copy.deepcopy(group), hooks=copy.deepcopy(rest)))
            elif first is None:
                first = len(kept)
        if event in template:
            at = len(kept) if first is None else first
            kept[at:at] = copy.deepcopy(template[event])
        elif removed and not kept:
            continue
        new[event] = kept
    for event, groups in template.items():
        if event not in new:
            new[event] = copy.deepcopy(groups)
    return new, notes


SEPS = (";", "&&", "&", "||")
ASSIGNMENT = re.compile(r"(\$env:)?[A-Za-z_]\w*=")  # sh NAME=v, PowerShell $env:NAME=v; cmd's `set NAME=v` is handled below


def hook_program(command):
    """The program a command runs, '' when that cannot be told. Assignments before it (sh NAME=v, PowerShell $env:NAME=v,
    cmd or sh `set`/`export` NAME=v up to the next separator) are skipped, never shown: their values can be secrets."""
    try:
        words = shlex.split(command.replace("\\", "/"))
    except ValueError:
        return ""
    i = 0
    while i < len(words):
        if words[i] in ("set", "export", "setx"):
            while i < len(words) and not words[i].endswith(SEPS):  # `set A=b c && run`: the value may run on
                i += 1
            i += 1
        elif words[i] in SEPS or words[i] == "env" or ASSIGNMENT.match(words[i]):
            i += 1
        else:
            break
    name = words[i].rstrip("/").rsplit("/", 1)[-1] if i < len(words) else ""
    return name[:40] if re.fullmatch(r"[\w.@+-]+", name) else ""


def hook_label(hook):
    """(kind, program or host) of one handler for the notice; never the whole command."""
    kind = hook.get("type") if isinstance(hook.get("type"), str) else "command"
    if kind == "command" and isinstance(hook.get("command"), str):
        return kind, hook_program(hook["command"])
    if kind == "http" and isinstance(hook.get("url"), str):
        try:
            return kind, (urllib.parse.urlparse(hook["url"]).hostname or "?")[:40]
        except ValueError:
            return kind, "?"
    if kind == "mcp_tool":
        return kind, f"{hook.get('server')}/{hook.get('tool')}"[:40]
    return kind[:20], ""


def other_hook_notes(target, events, merged_hooks):
    """Lines that list the handlers that are not tagteam's on the events the template uses, in .claude/settings.json (as it
    will be) and .claude/settings.local.json (read only, skipped when it is not usable). No judgement, no commands."""
    sources = [(SETTINGS_REL, merged_hooks)]
    try:
        local = json.loads((target / SETTINGS_LOCAL_REL).read_text(encoding="utf-8-sig"))
        if isinstance(local, dict) and isinstance(local.get("hooks"), dict) and not hooks_shape_error(local["hooks"]):
            sources.append((SETTINGS_LOCAL_REL, local["hooks"]))
    except (OSError, ValueError, RecursionError):
        pass
    rows = []
    for event in events:
        for rel, hooks in sources:
            for group in hooks.get(event, []):
                matcher = group.get("matcher")
                label = f'matcher {json.dumps(matcher)[:40]}' if isinstance(matcher, str) else "(no matcher)"
                for hook in group["hooks"]:
                    if not is_claude_tagteam_hook(hook):
                        kind, name = hook_label(hook)
                        rows.append((event, rel, kind, label, name))
    if not rows:
        return []
    w = [max(len(r[i]) for r in rows) for i in range(4)]
    lines = ["note: other hooks run next to tagteam's on these events (Claude Code runs them in parallel; any deny wins; "
             "tagteam only denies):"]
    for r in rows:
        lines.append("  " + "  ".join(r[i].ljust(w[i]) for i in range(4)) + "  " + r[4])
    lines.append("      a hook that rewrites tool input (updatedInput) is checked by tagteam before the rewrite.")
    return lines


def dump_settings(obj):
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def guard_mention_notes(hooks):
    """Lines for handlers that mention the guard without being a tagteam handler (kept as they are): check them."""
    return [f"note: hooks.{event}[{gi}].hooks[{hi}] mentions the tagteam guard but is not a tagteam handler; check it"
            for event, groups in hooks.items() for gi, group in enumerate(groups) for hi, hook in enumerate(group["hooks"])
            if isinstance(hook.get("command"), str) and "role_guard.py" in hook["command"].lower()
            and not is_claude_tagteam_hook(hook)]


def plan_claude_settings(source, target):
    """Read, check and merge .claude/settings.json in memory, before anything is written: {"old": bytes or None, "new":
    bytes, "notes": [...]} or None without a template file. Raises ClaudeSettingsError, with nothing written."""
    try:
        return plan_claude_settings_unchecked(source, target)
    except RecursionError:  # valid JSON nested too deeply to copy or write
        raise ClaudeSettingsError(f"{SETTINGS_REL}: is nested too deeply to be merged; nothing was written")


def plan_claude_settings_unchecked(source, target):
    src = source / "harness" / "claude" / "settings.json"
    if not src.is_file():
        return None
    fail = lambda why, name=SETTINGS_REL: ClaudeSettingsError(f"{name}: {why}; nothing was written")  # noqa: E731
    raw = src.read_bytes()
    try:
        tpl = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError) as exc:
        raise fail(f"is not valid JSON ({exc})", f"{src}")
    if not isinstance(tpl, dict):
        raise fail("is not a JSON object", f"{src}")
    thooks = tpl.get("hooks", {})
    if hooks_shape_error(thooks):
        raise fail(hooks_shape_error(thooks), f"{src}")
    path = target / SETTINGS_REL
    problem = file_link_problem(target, SETTINGS_REL)  # also for a missing file: its folders may be links
    if problem:
        raise fail(problem + "; tagteam does not replace it")
    if path.exists() and (not os.access(path, os.W_OK) or not path.stat().st_mode & 0o222):
        raise fail("is read-only; tagteam does not replace it")
    if not path.exists():
        return {"old": None, "new": dump_settings(tpl), "notes": other_hook_notes(target, thooks, thooks)}
    try:
        old = path.read_bytes()
        bom = old.startswith(b"\xef\xbb\xbf")
        cur = json.loads(old.decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError) as exc:
        raise fail(f"cannot be read ({type(exc).__name__}: {exc})")
    except (ValueError, RecursionError) as exc:  # JSONDecodeError says where
        raise fail(f"is not valid JSON ({exc})")
    if not isinstance(cur, dict):
        raise fail("is not a JSON object")
    notes = []
    new = dict(cur)
    if "hooks" in tpl:
        bad = hooks_shape_error(cur["hooks"]) if "hooks" in cur else None
        if bad:
            raise fail(bad)
        new["hooks"], notes = merge_claude_hooks(cur.get("hooks", {}), thooks)
    if TTL_KEY in tpl:
        if TTL_KEY not in cur:
            new[TTL_KEY] = tpl[TTL_KEY]
        elif cur[TTL_KEY] != tpl[TTL_KEY]:
            notes.append(f"note: {TTL_KEY} is {json.dumps(cur[TTL_KEY])} here and was kept; the template sets {json.dumps(tpl[TTL_KEY])}")
    notes += guard_mention_notes(new.get("hooks", {})) + other_hook_notes(target, thooks, new.get("hooks", {}))
    try:
        data = dump_settings(new)
    except UnicodeEncodeError as exc:  # a lone surrogate in a string
        raise fail(f"holds a string that cannot be written as UTF-8 ({exc.reason})")
    return {"old": old, "new": (b"\xef\xbb\xbf" if bom else b"") + data, "notes": notes}


def backup_settings(rep, target, old):
    """Copy the original, byte for byte, to <state folder>/backups/ (or next to the file when that folder cannot be
    used), record it in rep and return its path. Raises ClaudeSettingsError when no copy can be made."""
    state = installed_state_dir(target)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    tries = []
    if state is None:
        print("warning: no usable state folder; the backup of settings.json goes next to the file", file=sys.stderr)
    else:
        tries.append((state / "backups", f"settings.json.{stamp}"))
    tries.append((None, None))
    for folder, name in tries:
        try:
            if folder is None:
                path = backup_path(target / SETTINGS_REL)
            else:
                folder.mkdir(parents=True, exist_ok=True)
                path = next(p for p in (folder / (name if n == 1 else f"{name}-{n}") for n in range(1, 1000)) if not p.exists())
            with open(path, "xb") as fh:
                fh.write(old)
        except (OSError, StopIteration) as exc:
            if folder is None:
                raise ClaudeSettingsError(f"{SETTINGS_REL}: cannot make a backup ({exc}); it was not changed; "
                                          "other files may already be updated: fix this and re-run --update")
            print(f"warning: the state folder cannot hold the backup ({exc}); the backup goes next to the file", file=sys.stderr)
            continue
        try:
            shown = path.relative_to(target)
        except ValueError:
            shown = path
        rep.add("backup", shown)
        return path


def create_new_file(path, data):
    """Publish data as a new file that never replaces one: written whole to a temporary sibling, then hard-linked to the
    name, which fails with FileExistsError when anything (a link included) is there. Where the file system has no hard
    links the name is created exclusively (O_EXCL) and written in place; a failed write removes it. Raises OSError."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if not is_windows():
            os.chmod(tmp, 0o644)
        try:
            os.link(tmp, path)
        except FileExistsError:
            raise
        except OSError:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o644)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
            except OSError:
                os.remove(path)
                raise
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def write_claude_settings(rep, plan, target):
    """Apply a plan from plan_claude_settings: only on a real change, after a backup of the original."""
    if plan is None:
        return
    rep.notes += plan["notes"]
    path = target / SETTINGS_REL
    problem = file_link_problem(target, SETTINGS_REL)  # again: the planning was a while ago
    if problem:
        raise ClaudeSettingsError(f"{SETTINGS_REL}: {problem}; it was not touched; other files may already be updated: re-run --update")
    if plan["old"] is None:
        try:
            create_new_file(path, plan["new"])
        except FileExistsError:
            raise ClaudeSettingsError(f"{SETTINGS_REL}: appeared while tagteam was installing; it was not touched; "
                                      "other files may already be updated: re-run --update")
        except OSError as exc:
            raise ClaudeSettingsError(f"{SETTINGS_REL}: could not be created ({type(exc).__name__}: {exc}); other files may "
                                      "already be updated: fix this and re-run --update")
        rep.add("created", SETTINGS_REL)
    elif same_but_line_endings(plan["old"], plan["new"]):
        rep.add("kept", SETTINGS_REL)
    else:
        try:
            changed = path.read_bytes() != plan["old"]
        except OSError:
            changed = True
        if changed:
            raise ClaudeSettingsError(f"{SETTINGS_REL}: changed while tagteam was installing; it was not touched; "
                                      "other files may already be updated: re-run --update")
        bak = backup_settings(rep, target, plan["old"])
        try:
            replace_file(path, plan["new"])
        except OSError as exc:
            raise ClaudeSettingsError(f"{SETTINGS_REL}: could not be replaced ({type(exc).__name__}: {exc}); it is unchanged "
                                      f"and the backup is {bak}; other files may already be updated: fix this and re-run --update")
        rep.add("updated", SETTINGS_REL)


# ---- the install record: which template this project has, and where this machine's checkout is -------------------

RECORD_REL = ".claude/tagteam/install.json"  # tracked: the template commit (the same for everyone)
RECORD_LOCAL_REL = ".claude/tagteam/install.local.json"  # git-ignored: this machine's checkout folder
NO_VERSION = {"commit": None, "tag": None, "describe": None, "dirty": False}


def template_version(source):
    """{"commit", "tag" (exact tag or None), "describe", "dirty"} of the template checkout; NO_VERSION when git cannot tell
    (not a work tree, git missing). Local git calls only."""
    rc, commit, _ = git_says(source, "rev-parse", "HEAD")
    if rc != 0 or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return dict(NO_VERSION)
    tag = git_says(source, "describe", "--tags", "--exact-match")
    describe = git_says(source, "describe", "--tags", "--always", "--dirty")
    status = git_says(source, "status", "--porcelain", "--", ".")
    return {"commit": commit, "tag": tag[1] if tag[0] == 0 and tag[1] else None,
            "describe": describe[1] if describe[0] == 0 and describe[1] else commit[:7], "dirty": status[0] == 0 and bool(status[1])}


def read_record(target, rel, key):
    """(value of key, None) from a record file, or (None, why): why is 'missing' or the reason it cannot be used. Only a
    regular file of bounded size is read (a FIFO would block); a value that is null is a value."""
    text, why = read_user_text(target / rel)
    if why:
        return None, "missing" if why == "not found" else f"cannot be read ({why})"
    try:
        return json.loads(text.lstrip("\ufeff"))[key], None
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        return None, f"is not usable ({type(exc).__name__})"


def record_template_problem(template):
    """Why the "template" value of install.json is not usable, or None. A null commit (a template that is not a git
    checkout) is allowed; a missing or wrong-typed field is not."""
    if not isinstance(template, dict):
        return "template is not an object"
    optional_text = lambda v: v is None or isinstance(v, str)  # noqa: E731
    checks = {"commit": lambda v: v is None or (isinstance(v, str) and re.fullmatch(r"[0-9a-f]{40}", v) is not None),
              "tag": optional_text, "describe": optional_text, "dirty": lambda v: isinstance(v, bool)}
    for key, ok in checks.items():
        if key not in template:
            return f"template.{key} is missing"
        if not ok(template[key]):
            return f"template.{key} has a wrong type or value"
    return None


def plan_install_record(source, target, vcs=None):
    """{record path: bytes} for install.json and install.local.json, decided before anything is written (git is asked here).
    install.json also holds the project's version control (`vcs`) when one is given.
    Warns on stderr when the template is not newer than the recorded one or has uncommitted changes, and leaves out
    install.local.json when git tracks it (or cannot say). Raises ClaudeSettingsError when a record path is a link (or in a
    linked folder), has several hard links or is not a regular file."""
    for rel in (RECORD_REL, RECORD_LOCAL_REL):
        problem = file_link_problem(target, rel)
        if not problem and os.path.lexists(target / rel) and not stat.S_ISREG(os.lstat(target / rel).st_mode):
            problem = "is not a regular file"
        if problem:
            raise ClaudeSettingsError(f"{rel}: {problem}; tagteam does not replace it; nothing was written")
    info = template_version(source)
    if info["commit"] is None:
        print("warning: the template is not a git checkout (or git cannot be run): the install record has no commit, and "
              "tagteam-update cannot compare versions", file=sys.stderr)
    else:
        old, why = read_record(target, RECORD_REL, "template")
        if not why and not record_template_problem(old) and old["commit"] not in (None, info["commit"]) \
                and git_says(source, "merge-base", "--is-ancestor", old["commit"], "HEAD")[0] == 1:  # 128: not in this repository
            print(f"warning: installing {info['describe']}, which is not newer than the recorded {str(old['describe'])[:60]}",
                  file=sys.stderr)
        if info["dirty"]:
            print("warning: installing from a checkout with uncommitted changes", file=sys.stderr)
    try:  # inside the project: a path from it (the project moves with its checkout); else the absolute path, with /
        where = source.relative_to(target).as_posix()
    except ValueError:
        where = source.as_posix()
    record = {"template": info, **({"vcs": vcs} if vcs else {})}
    plan = {RECORD_REL: dump_settings(record), RECORD_LOCAL_REL: dump_settings({"checkout": where})}
    tracking = git_tracking(target, RECORD_LOCAL_REL)
    if tracking in ("tracked", "unknown"):  # a machine path in a tracked file would be committed: leave that file alone
        why = "is tracked by git" if tracking == "tracked" else "cannot be checked (git is missing, timed out or cannot read the index)"
        print(f"warning: {RECORD_LOCAL_REL} {why}; tagteam writes this machine's path into it, so it was not written "
              "(tagteam-update cannot find the checkout without it)", file=sys.stderr)
        del plan[RECORD_LOCAL_REL]
    return plan


def write_install_record(rep, plan, target):
    """Write the records of plan_install_record: created, updated (atomically) or kept."""
    for rel, data in plan.items():
        path = target / rel
        try:
            if not os.path.lexists(path):
                create_new_file(path, data)
                rep.add("created", rel)
            elif same_but_line_endings(path.read_bytes(), data):
                rep.add("kept", rel)
            else:
                replace_file(path, data)
                rep.add("updated", rel)
        except OSError as exc:  # FileExistsError: it appeared meanwhile
            raise ClaudeSettingsError(f"{rel}: could not be written ({type(exc).__name__}: {exc}); other files may already be "
                                      "updated: fix this and re-run --update")


def install_record_checks(target, source):
    """(errors, warnings, notes) about the install record: a broken or incomplete install.json is an error; a missing
    record, an unusable install.local.json or a checkout path that holds no install.py a warning (a fresh clone has no
    local file); the installed and the running checkout version, in one note line."""
    errors, warnings, notes = [], [], []
    fix = f"; run install.py {target} --update"
    template, why = read_record(target, RECORD_REL, "template")
    problem = why or (f"is not usable ({record_template_problem(template)})" if record_template_problem(template) else None)
    if why == "missing":
        warnings.append(f"{RECORD_REL} is missing{fix}")
    elif problem:
        errors.append(f"{RECORD_REL} {problem}{fix}")
    template = None if problem else template
    checkout, why = read_record(target, RECORD_LOCAL_REL, "checkout")
    if why == "missing":
        warnings.append(f"{RECORD_LOCAL_REL} is missing{fix}")
    elif why or not (isinstance(checkout, str) and checkout):
        warnings.append(f"{RECORD_LOCAL_REL} {why or 'is not usable (checkout is not a path)'}{fix}")
    else:
        folder = Path(os.path.join(target, checkout))  # an absolute checkout wins
        if not (folder / "install.py").is_file():
            warnings.append(f"{RECORD_LOCAL_REL}: checkout {checkout[:80]!r} holds no install.py (the tagteam checkout moved?){fix}")
        elif os.path.normcase(os.path.realpath(folder)) != os.path.normcase(os.path.realpath(source)):
            notes.append(f"{RECORD_LOCAL_REL} names {folder}; this check runs from {source}")
    if template is not None:
        here = template_version(source)
        newer = ""
        if template["commit"] and here["commit"]:
            rc, count, _ = git_says(source, "rev-list", "--count", f"{template['commit']}..HEAD")
            newer = f" ({count} commits newer)" if rc == 0 and count not in ("", "0") else ""
        notes.append(f"installed {(template['describe'] or (template['commit'] or '')[:7] or 'unknown')[:60]} / checkout "
                     f"{here['describe'] or 'unknown (not a git checkout)'}{newer}")
    return errors, warnings, notes


# ---- the project's version control: git, perforce or none -----------------------------------------------------------
# The tool decides two things: the AGENTS.md slots ({{vcs:<name>}} lines, filled from harness/vcs/<tool>/agents.md) and
# the one vcs.md in the cycle skill folder (harness/vcs/<tool>/vcs.md). It is recorded in install.json ("vcs").

VCS = ("git", "perforce", "none")
P4_TIMEOUT = 5  # seconds per p4 call; detection makes at most two
VCS_DIR = Path("harness/vcs")
VCS_SKILL_REL = Path("cycle/vcs.md")  # below each of SKILL_ROOTS
VCS_PLACEHOLDER = re.compile(r"^\{\{vcs:([A-Za-z0-9_-]+)\}\}[ \t]*(?:\n|\Z)", re.M)  # a whole line of AGENTS.md.template
SLOT_LINE = re.compile(r"<!-- slot: ([A-Za-z0-9_-]+) -->[ \t]*")  # a whole line of harness/vcs/<tool>/agents.md
P4_IGNORE = ".p4ignore"
P4_IGNORE_NOTE = "note: machine-local files are listed in .p4ignore; check that Perforce reads it with: p4 ignores -v"


def p4_argv():
    """p4 as an argv list, or None: TAGTEAM_CLI_P4 (a JSON list of strings, as TAGTEAM_CLI_<VENDOR>; [] means no p4) or
    the PATH entry."""
    override = os.environ.get("TAGTEAM_CLI_P4")
    if override:
        try:
            argv = json.loads(override)
        except ValueError:
            argv = None
        if isinstance(argv, list) and all(isinstance(x, str) for x in argv):
            return argv or None  # [] is "no p4": never fall back to the PATH
    found = shutil.which("p4")
    return [found] if found else None


def p4_says(argv, target, *args):
    """(exit code, stdout, stderr) of one bounded p4 call in target; None when it timed out; exit code None when p4 cannot
    be started."""
    try:
        p = run_bounded(list(argv) + list(args), None, None, P4_TIMEOUT, str(target))
    except subprocess.TimeoutExpired:
        return None
    except OSError as exc:
        return None, "", str(exc)
    return p.returncode, p.stdout or "", p.stderr or ""


def p4_fields(text):
    """{name: value} from p4 output: `NAME=value (tail)` lines of `p4 set -q` and `... name value` lines of `p4 -ztag info`.
    UNVERIFIED (design R1): the -ztag info format, the `*unknown*` client name and the tails `p4 set` may append
    (` (set)`, ` (enviro)`, ` (config ...)`) are the design's assumptions, not checked against a real server; `p4 set -q`
    was seen once on one machine printing plain `NAME=value` lines. Keep all parsing of p4 output here."""
    fields = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("... "):
            name, _, value = line[4:].partition(" ")
            fields.setdefault(name, value.strip())
        elif re.match(r"[A-Z][A-Z0-9_]*=", line):
            name, _, value = line.partition("=")
            fields.setdefault(name, re.sub(r"\s+\((?:set|enviro|config|registry)\b[^()]*\)$", "", value).strip())
    return fields


def p4config_file(target, name):
    """Whether the P4CONFIG file `name` is in target or a folder above it. Only a plain file name counts: a path (absolute,
    with a separator, . or ..) or a value p4 printed as bytes that are not UTF-8 is no local marker."""
    if (not name or name in (".", "..") or "/" in name or "\\" in name or os.path.isabs(name) or "�" in name
            or ":" in name):
        return False
    return any((d / name).is_file() for d in (target, *target.parents))


def inside_folder(path, root):
    """Whether path is root or below it (real paths, case as the file system compares it)."""
    path, root = (os.path.normcase(os.path.realpath(p)) for p in (path, root))
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # another drive, or one relative and one absolute
        return False


def detect_p4(target, ask_server=True):
    """('yes' | 'no' | 'unknown', why) for "target is in a Perforce workspace". A P4CONFIG file in target or above it is
    'yes' with no server call. Otherwise, without ask_server (a git work tree) the answer is 'no' and p4 cannot make it
    'unknown': a P4PORT stored globally says nothing about this folder. With ask_server, the server is asked only when a
    P4PORT is set: a user who only has p4 installed must not wait on a connection."""
    argv = p4_argv()
    values = {}
    if argv:
        said = p4_says(argv, target, "set", "-q")  # local settings only; no server
        if said is None and ask_server:
            return "unknown", f"p4 set -q gave no answer within {P4_TIMEOUT} s"
        if said is not None and said[0] == 0:
            values = p4_fields(said[1])
    for name in ("P4CONFIG", "P4PORT"):  # set in the environment, even empty, it wins over p4 set
        if name in os.environ:
            values[name] = os.environ[name]
    config = values.get("P4CONFIG")
    if config and p4config_file(target, config):
        return "yes", f"P4CONFIG file {config} found"
    if not ask_server:
        return "no", "no P4CONFIG file here; the Perforce server is not asked"
    if not argv:
        return "no", "p4 not found"
    if not values.get("P4PORT"):
        return "no", "P4PORT is not set"
    said = p4_says(argv, target, "-ztag", "info")
    if said is None:
        return "unknown", f"p4 -ztag info gave no answer within {P4_TIMEOUT} s"
    code, out, err = said
    fields = p4_fields(out)
    if code != 0 or "clientName" not in fields:
        first = (err.strip().splitlines() or [f"p4 -ztag info exited {code}"])[0]
        return "unknown", first[:200]
    if fields["clientName"] == "*unknown*" or "clientRoot" not in fields:
        return "no", "no Perforce client here"
    root = fields["clientRoot"]
    if not root or root == "null":
        return "unknown", "the Perforce client has no root"
    if "�" in root:  # p4 printed bytes that are not UTF-8 (read with replacement): not a path to decide on
        return "unknown", "the Perforce client root is not readable as UTF-8"
    if inside_folder(target, root):
        return "yes", f"inside the root of client {fields['clientName']}"
    return "no", f"outside the root of client {fields['clientName']}"


def detect_git(target):
    """Whether target is in a git work tree: git says so, or a .git is in target or a folder above it (git missing or
    broken does not change the tool the project uses). GIT_DIR alone does not count."""
    code, out, _ = git_says(target, "rev-parse", "--is-inside-work-tree")
    if code == 0 and out == "true":
        return True
    return any(os.path.lexists(d / ".git") for d in (target, *target.parents))


def detect_vcs(target):
    """(state, why): state is git, perforce, none, both or unknown (p4 could not answer).
    A git work tree never contacts the Perforce server and is never stopped by one: it is both only with a P4CONFIG file
    in it or above it, else git. So a git clone inside a Perforce workspace that has no P4CONFIG file is git; pass --vcs
    for another answer. Only outside git does a p4 that cannot answer give unknown."""
    git = detect_git(target)
    p4, why = detect_p4(target, ask_server=not git)
    if git:
        return ("both", why) if p4 == "yes" else ("git", "a git work tree")
    if p4 == "unknown":
        return "unknown", why
    if p4 == "yes":
        return "perforce", why
    return "none", why


def recorded_vcs(target):
    """The vcs value of install.json when it is one of VCS, else None (no record, no field, a wrong value)."""
    value, why = read_record(target, RECORD_REL, "vcs")
    return value if not why and value in VCS else None


def choose_vcs(target, requested, notes):
    """The tool to install: --vcs, else the recorded one (nothing is detected, p4 is not called), else detection. Raises
    ClaudeSettingsError when detection finds both tools or cannot tell; appends a note when --vcs changes the record."""
    recorded = recorded_vcs(target)
    if requested:
        if recorded and recorded != requested:
            notes.append(f"note: version control: was {recorded}, now {requested}")
        return requested
    if recorded:
        return recorded
    state, why = detect_vcs(target)
    again = "re-run with --vcs git, --vcs perforce or --vcs none; nothing was written"
    if state == "both":
        raise ClaudeSettingsError(f"{target} is both a git work tree and a Perforce workspace; tagteam installs the rules of "
                                  f"one tool: {again}")
    if state == "unknown":
        raise ClaudeSettingsError(f"cannot tell the project's version control ({why}); {again}")
    return state


def load_fragments(source, vcs):
    """({slot name: text}, vcs.md bytes) of harness/vcs/<vcs>/. agents.md is read as text (a CRLF checkout reads as \n);
    a line `<!-- slot: <name> -->` starts a slot that runs to the next one or the end; trailing blank lines are dropped.
    Raises ClaudeSettingsError on a missing file, text before the first slot or a slot named twice."""
    folder = source / VCS_DIR / vcs
    fail = lambda why: ClaudeSettingsError(f"{(VCS_DIR / vcs).as_posix()}/{why} in the template; nothing was written")  # noqa: E731
    for name in ("agents.md", "vcs.md"):
        if not (folder / name).is_file():
            raise fail(f"{name} is missing")
    slots, name, body = {}, None, []

    def close():
        while body and not body[-1].strip():
            body.pop()
        slots[name] = "\n".join(body)

    for line in (folder / "agents.md").read_text(encoding="utf-8").lstrip("﻿").split("\n"):
        m = SLOT_LINE.fullmatch(line)
        if m:
            if name is not None:
                close()
            name, body = m.group(1), []
            if name in slots:
                raise fail(f"agents.md names the slot {name} twice")
        elif name is not None:
            body.append(line)
        elif line.strip():
            raise fail("agents.md has text before its first slot line")
    if name is not None:
        close()
    return slots, (folder / "vcs.md").read_bytes()


def render_agents(text, slots):
    """AGENTS.md.template with each {{vcs:<name>}} line replaced by that slot's text and a newline. Raises
    ClaudeSettingsError when the template uses a slot the fragment lacks, the fragment has a slot the template does not
    use, or a {{vcs: is left afterwards."""
    used = VCS_PLACEHOLDER.findall(text)
    fail = lambda why: ClaudeSettingsError(f"AGENTS.md.template: {why}; nothing was written")  # noqa: E731
    policy = text.find(POLICY_MARK)  # what is below it stays the project's on an update: a slot there is never filled
    if policy >= 0 and "{{vcs:" in text[policy:]:
        raise fail(f"a {{{{vcs: placeholder below {POLICY_MARK}")
    missing = sorted(set(used) - set(slots))
    if missing:
        raise fail(f"the version-control fragment has no slot {', '.join(missing)}")
    extra = sorted(set(slots) - set(used))
    if extra:
        raise fail(f"the version-control fragment has the slot {', '.join(extra)}, which the template does not use")
    out = VCS_PLACEHOLDER.sub(lambda m: slots[m.group(1)] + "\n", text)
    if "{{vcs:" in out:
        raise fail("a {{vcs: placeholder is left after filling the slots (not on a line of its own?)")
    return out


def plan_vcs_files(source, vcs):
    """(AGENTS.md text or None, vcs.md bytes or None), rendered before the first write. A template without harness/vcs/
    and without placeholders (one from before version-control fragments) is installed as it is, with no vcs.md."""
    template = source / "AGENTS.md.template"
    text = template.read_text(encoding="utf-8") if template.is_file() else None
    if not (source / VCS_DIR).exists() and not (text and "{{vcs:" in text):
        return text, None
    if text is None:
        raise ClaudeSettingsError(f"AGENTS.md.template is missing although the template has {VCS_DIR.as_posix()}/; "
                                  "nothing was written")
    slots, skill = load_fragments(source, vcs)
    return render_agents(text, slots), skill


def put_vcs_skill(rep, target, roots, data):
    """Write <root>/cycle/vcs.md (one file name for every tool: a switch overwrites it, nothing is left behind). The
    first root gets put() (a copy that differs only in line endings is kept); every other root then gets exactly the
    bytes the first one holds, so that the two skill folders stay byte-equal (skill_copy_errors)."""
    if not roots:
        return
    first = Path(roots[0]) / VCS_SKILL_REL
    put(rep, target, first, data)
    held = (target / first).read_bytes()
    for root in roots[1:]:
        rel = Path(root) / VCS_SKILL_REL
        dst = target / rel
        if dst.is_file() and dst.read_bytes() == held:
            rep.add("kept", rel)
            continue
        state = "updated" if dst.exists() else "created"
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(held)
        rep.add(state, rel)


def vcs_checks(target):
    """(errors, warnings, notes) about the version control: the record against this folder, and an unfilled slot in
    AGENTS.md. Nothing is said when the record is missing or unusable (install_record_checks reports that)."""
    errors, warnings, notes = [], [], []
    agents = target / "AGENTS.md"
    try:
        if agents.is_file() and "{{vcs:" in agents.read_text(encoding="utf-8", errors="replace"):
            errors.append(f"AGENTS.md has an unfilled {{{{vcs:...}}}} line; run install.py {target} --update")
    except OSError:
        pass
    template, why = read_record(target, RECORD_REL, "template")
    if why or record_template_problem(template):
        return errors, warnings, notes
    value, why = read_record(target, RECORD_REL, "vcs")
    if why:
        warnings.append(f"{RECORD_REL} has no vcs field; run install.py {target} --update")
        return errors, warnings, notes
    if value not in VCS:
        warnings.append(f"{RECORD_REL} has an unknown vcs value {str(value)[:40]!r}; run install.py {target} --update")
        return errors, warnings, notes
    found, why = detect_vcs(target)
    if found == "unknown":
        notes.append(f"version control: recorded '{value}'; the environment could not be checked ({why})")
    elif found == "both":
        warnings.append(f"install.json records version control '{value}' but this folder looks like both git and Perforce; "
                        f"if the project moved, run install.py {target} --update --vcs git or --vcs perforce")
    elif found != value:
        warnings.append(f"install.json records version control '{value}' but this folder looks like '{found}'; if the "
                        f"project moved, run install.py {target} --update --vcs {found}")
    return errors, warnings, notes


def merge_agents_md(rep, src, target, text=None):
    rel = Path("AGENTS.md")
    text = src.read_text(encoding="utf-8") if text is None else text
    dst = target / rel
    if dst.exists():
        old = dst.read_text(encoding="utf-8")
        i, j = old.find(POLICY_MARK), text.find(POLICY_MARK)
        head = text[:j] if j >= 0 else text.rstrip("\n") + "\n\n"
        if i >= 0:
            text = head + old[i:]
        elif old.strip():
            # No marker: the file is the project's own. Keep all of it under a new policy section.
            text = head + POLICY_MARK + "\n\n" + old.strip("\n") + "\n"
            dst.write_bytes(text.encode("utf-8"))
            rep.add("kept (moved under Project policy)", rel)
            return
    put(rep, target, rel, text.encode("utf-8"))


def ensure_claude_md(rep, src, target):
    dst = target / "CLAUDE.md"
    if not dst.exists():
        put(rep, target, Path("CLAUDE.md"), src.read_bytes())
        return
    old = dst.read_text(encoding="utf-8")
    if not any(ln.strip() == "@AGENTS.md" for ln in old.splitlines()):
        sep = "" if old.endswith("\n") or not old else "\n"
        put(rep, target, Path("CLAUDE.md"), (old + sep + "@AGENTS.md\n").encode("utf-8"))
    else:
        rep.add("kept", "CLAUDE.md")


LOCAL_IGNORES = (".claude/tagteam/models.local.json", ".claude/tagteam/bench.local.json", ".claude/tagteam/install.local.json",
                 HOOKS_REL.as_posix(), AGY_HOOKS_REL)
STATE_IGNORE = ".tagteam/"
BENCH_REL = Path(".claude/tagteam/bench.local.json")
SKILL_ROOTS = (".claude/skills", ".agents/skills")  # Claude Code reads the first, Codex the second


def add_ignores(rep, root, want, name=".gitignore"):
    """Append the missing lines of `want` to root/<name> (.gitignore, or .p4ignore in a Perforce project)."""
    gi = root / name
    old = gi.read_text(encoding="utf-8") if gi.exists() else ""
    have = {ln.strip().rstrip("/") for ln in old.splitlines()}
    add = [w for w in want if w.rstrip("/") not in have]
    if not add:
        return
    sep = "" if old.endswith("\n") or not old else "\n"
    data = (old + sep + "".join(w + "\n" for w in add)).encode("utf-8")
    put(rep, root, Path(name), data)


def state_checkout(target):
    """The checkout that holds the state folder: <main work tree> (a submodule's superproject, a linked
    worktree's main checkout) or the target itself. Only a folder named .tagteam counts (not an override)."""
    state = installed_state_dir(target)
    if state is not None and state.name == ".tagteam" and state.parent.is_dir():
        return state.parent
    return target


def ensure_gitignore(rep, target, vcs=None):
    """Machine-local files are ignored in the target. The state folder (.tagteam/) is ignored in the checkout
    that contains it, which is another one for a submodule or a linked worktree: the target's own .gitignore
    gets no .tagteam/ rule then, because nothing is created there. A rule that is listed but undone by a later
    one (`!.agents/hooks.json`) does not count: git is asked, and the rule is added once more at the end.
    A Perforce project gets the same lines in .p4ignore instead, and no .gitignore."""
    if vcs == "perforce":
        add_ignores(rep, target, LOCAL_IGNORES + (STATE_IGNORE,), P4_IGNORE)
        rep.notes.append(P4_IGNORE_NOTE)
        return
    root = state_checkout(target)
    if root == target:
        add_ignores(rep, target, LOCAL_IGNORES + (STATE_IGNORE,))
    else:
        add_ignores(rep, target, LOCAL_IGNORES)
        add_ignores(rep, root, (STATE_IGNORE,))
    for rel in (AGY_HOOKS_REL, RECORD_LOCAL_REL):
        ensure_ignored(rep, target, rel)


def ensure_ignored(rep, target, rel):
    """Make git ignore the machine-local file rel in fact. A rule that is listed but undone by a later one (`!rel`) is added
    once more at the end; a tracked file is left alone; when the rule is already last and git still does not ignore the
    file, a rule of higher precedence (a deeper .gitignore, the global excludes) wins and only a warning helps."""
    gi = target / ".gitignore"
    ignored = lambda: git_says(target, "check-ignore", "-q", rel)[0] != 1  # noqa: E731 - 128 = no repository: leave it
    if ignored() or not gi.is_file() or git_tracking(target, rel) != "untracked":
        return
    old = gi.read_text(encoding="utf-8")
    mentions = [ln.strip() for ln in old.splitlines() if ln.strip().lstrip("!") == rel]
    if not mentions or mentions[-1] != rel:  # no rule, or a negation comes last
        put(rep, target, Path(".gitignore"), (old + ("" if old.endswith("\n") else "\n") + rel + "\n").encode("utf-8"))
    if not ignored():
        print(f"warning: git still does not ignore {rel}: a rule of higher precedence (a .gitignore in a folder below, "
              "a global excludes file) overrides .gitignore; fix it there", file=sys.stderr)


def run_collector(collector, flag, fetch_timeout, timeout):
    """(ok, output) of the collector run with one write flag, against the project's own models.json."""
    env = {k: v for k, v in os.environ.items() if k not in ("TAGTEAM_CONFIG_DIR", "TAGTEAM_AA_API_KEY")}
    try:
        p = subprocess.run([sys.executable, str(collector), flag, "--timeout", str(fetch_timeout)],
                           capture_output=True, text=True, env=env, timeout=timeout)
        return p.returncode == 0, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def linked_path(target, path):
    """Check every component, including dangling links and junctions."""
    relative = path.relative_to(target)
    return any((target / parent).is_symlink()
               for parent in (relative, *relative.parents) if parent != Path(".")) or (
        os.path.normcase(os.path.realpath(path)) != os.path.normcase(str(path)))


def retire_bench(rep, target, source):
    path = target / BENCH_REL
    router = Path("harness/tagteam/route.py")
    installed = target / ".claude/tagteam/route.py"
    try:
        try:
            path.lstat()
        except FileNotFoundError:
            return
        if linked_path(target, path):
            raise OSError("path is linked")
        expected = (source / router).read_bytes()
        if (b"def read_model_override(" not in expected or linked_path(target, installed)
                or not same_but_line_endings(installed.read_bytes(), expected)):
            raise OSError("the replacement router is not installed")
        path.unlink()
    except OSError as exc:
        rep.notes.append(f"warning: could not remove legacy benchmark {path} ({exc})")
    else:
        rep.add("removed", BENCH_REL)


# Git blob IDs of the English model-update skill at harness/skills and the earlier harness/claude/skills path.
RETIRED_SKILL_BLOBS = {
    "a7cb45a5f910113bc74b6dbf94d24ea8390cbc74", "521f2c37b6cc6b56271d296b07a257bcd915143c",
    "207c2a9f1e9b0ccffa9b1ce968288dbbd7cd4d5b", "d4e6c78ea59f1ec8bfaf7672bf597cfc549967ba",
    "d7d2340f0426d39253117aaa343b2a008480f2b7", "da7e25833e3738bd2c12a7576a0b6bfd1724b5cc",
    "3c4b2bad9b7847c3246d8b5e0660922e853765de", "e0a996e6862efed1f82b1a7432d9f0d163f1d3a0",
    "ca73ff18fa6024c40454e34c3b27e9b3a7a26304", "1457f7d73fc6613ccf8a3c1d68399e8ee21b0d3f",
    "f2d1eb95083f6dd26fb0fa7fa6fc948538e35d25", "9b613f81a0b7d144dae992b285f7492c39b29b1b",
    "b03aa530394a2054cff36e4275f4a282a992aebc", "8ab682382688fbead0014c8ea7b6b816cfe791b5",
    "8127d535b6a7bf46fee32a9598312e3e9cdce1bb", "aa573158772dc5a9961d3af61d4e88686886130d",
}


def retired_skills(target):
    """Find retired copies and identify the standalone, byte-matching managed copies."""
    for root in SKILL_ROOTS:
        folder = target / root / "model-update"
        if not (folder.exists() or folder.is_symlink()):
            continue
        try:
            path = folder / "SKILL.md"
            managed = False
            if not linked_path(target, path) and folder.is_dir() and list(folder.iterdir()) == [path] and path.is_file():
                data = path.read_bytes().replace(b"\r\n", b"\n")
                blob = b"blob %d\0" % len(data) + data
                managed = hashlib.sha1(blob, usedforsecurity=False).hexdigest() in RETIRED_SKILL_BLOBS
        except OSError:
            managed = False
        yield folder, managed


def retire_skills(rep, target):
    for folder, managed in retired_skills(target):
        if not managed:
            rep.notes.append(f"warning: kept user-modified or unverified retired skill {folder}")
            continue
        path = folder / "SKILL.md"
        try:
            path.unlink()
            folder.rmdir()
        except OSError as exc:
            rep.notes.append(f"warning: could not finish removing retired skill {folder} ({exc})")
        else:
            rep.add("removed", path.relative_to(target))


def ensure_available(target):
    """With no "available" lists in models.local.json yet, ask the vendor CLIs once, so routes skip
    models this machine's plans do not offer. Also when the Claude list names a model that models.json no longer
    registers: that list holds registered ids (the CLI only names families), so after an update to a newer Claude
    version it would hide the new model until the next daily refresh. Never fails the install."""
    collector, local = target / COLLECTOR_REL, target / ".claude/tagteam/models.local.json"
    try:
        data = json.loads(local.read_text(encoding="utf-8")) if local.is_file() else {}
        cfg = json.loads((target / ".claude/tagteam/models.json").read_text(encoding="utf-8"))
        have = dict(data.get("available") or {})
        plans = dict(data.get("plans") or {})
        vendors = cfg.get("vendors") or {}
        want = {v for v in vendors if not (isinstance(plans.get(v), str) and plans[v].strip().lower() == "none")}
        registered = set(cfg.get("models") or {})
    except (OSError, ValueError, AttributeError, TypeError):
        return
    claude = have.get("claude")
    ids = claude.get("ids") if isinstance(claude, dict) else None
    if "claude" in have and not (isinstance(ids, list) and all(isinstance(i, str) and i in registered for i in ids)):
        del have["claude"]  # malformed or outdated: the same as no list
    if not collector.is_file() or (vendors and not want) or (have and want <= set(have)):
        # nothing to ask for, or every wanted vendor has its list (else retry)
        return
    ok, text = run_collector(collector, "--write-available", 30, 150)
    if ok and "wrote available" in text:
        print("  models   available model lists written to models.local.json")
    else:
        print("warning: could not record available models (%s); run models_collect.py --write-available later"
              % (text.splitlines()[-1][:200] if text else "no output"), file=sys.stderr)


def install_codex_hooks(rep, hooks, target):
    """Write .codex/hooks.json once (an existing file is kept: Codex trust is bound to its content). A file that git
    tracks is only reported: tagteam never untracks it (the repository is the user's), and a tracked file that is gone is
    not written back, because that would show up as a change to a tracked file."""
    if not hooks.is_file():
        return
    if problem := codex_guard_path_problem(target):
        print(f"warning: Codex hooks not installed: {problem}; {HOOKS_REL.as_posix()} was left untouched",
              file=sys.stderr)
        return
    existed = (target / HOOKS_REL).exists()
    state = git_tracking(target, HOOKS_REL.as_posix())
    why = {"tracked": CODEX_TRACKED, "unknown": CODEX_UNKNOWN}.get(state)  # None: a write is allowed
    if why and not existed:
        print(f"warning: {why}; the file is missing, so it was not written and Codex has no role hooks here", file=sys.stderr)
        return
    data = localize_hooks(hooks, target / GUARD_REL)
    put(rep, target, HOOKS_REL, data, keep_existing=True)
    if why:
        print(f"warning: {why}", file=sys.stderr)
    if not existed:
        print("note: " + TRUST_NOTE)
        return
    print("note: .codex/hooks.json already exists and was kept (machine-local trust).")
    current, err = load_codex_hooks(target)
    expected = json.loads(data.decode("utf-8"))
    err = err or (hook_shape_error(current, expected) if current is not None else None)
    drift = [i for i in diagnose_hooks(target, expected, current)
             if i[1] not in ("extra", "stale")] if current is not None and not err else []
    if err or drift:
        print("warning: the tagteam hooks in .codex/hooks.json differ from the template (%s); "
              "preview the fix with: python install.py %s --repair-hooks" % (err or f"{len(drift)} difference(s)", target))


def install(target, source, vcs=None):
    rep = Report()
    h = source / "harness"
    settings = plan_claude_settings(source, target)  # read, checked and merged before the first write
    vcs = choose_vcs(target, vcs, rep.notes)  # detected (or taken from --vcs or the record) before the first write
    record = plan_install_record(source, target, vcs)
    agents_text, vcs_skill = plan_vcs_files(source, vcs)  # rendered before the first write: a broken fragment stops here
    copy_tree(rep, h / "claude" / "agents", target, ".claude/agents", "*.md")
    linked = agents_link_problem(target)
    if linked:  # checked before the first write: skills and hooks both live below .agents
        print(f"warning: {linked}: nothing was written through it (.agents/skills, {AGY_HOOKS_REL})", file=sys.stderr)
    for skills_root in SKILL_ROOTS:
        if not (linked and skills_root.startswith(".agents/")):
            copy_tree(rep, h / "skills", target, skills_root)
    if vcs_skill is not None:
        put_vcs_skill(rep, target, [r for r in SKILL_ROOTS if not (linked and r.startswith(".agents/"))], vcs_skill)
    copy_tree(rep, h / "tagteam", target, ".claude/tagteam")
    install_codex_hooks(rep, h / "codex" / "hooks.json", target)
    copy_tree(rep, h / "codex" / "agents", target, ".codex/agents", "*.toml")
    install_agy_hooks(rep, source, target)
    if agents_text is not None:
        merge_agents_md(rep, source / "AGENTS.md.template", target, agents_text)
    if (source / "CLAUDE.md.template").is_file():
        ensure_claude_md(rep, source / "CLAUDE.md.template", target)
    local = Path(".claude/tagteam/models.local.json")
    if not (target / local).exists():
        example = next((p for p in (h / "tagteam" / "models.local.json.example",
                                    source / "models.local.json.example") if p.is_file()), None)
        if example:  # a plans block in an existing file stays; the installer writes none and asks nothing
            put(rep, target, local, example.read_bytes())
    ensure_gitignore(rep, target, vcs)
    write_claude_settings(rep, settings, target)  # last: state.py is in place, .tagteam/ is ignored, a failure stops nothing else
    write_install_record(rep, record, target)
    if not (h / "skills/model-update/SKILL.md").is_file():
        retire_skills(rep, target)
    retire_bench(rep, target, source)
    return rep


# ---- --check -------------------------------------------------------------

def smoke_test(target):
    """Feed fake payloads to the installed role_guard. Returns a list of failures."""
    guard = target / ".claude" / "tagteam" / "role_guard.py"
    if not guard.is_file():
        return [f"role_guard.py missing: {guard}"]
    fails = []
    with tempfile.TemporaryDirectory() as state:
        env = {k: v for k, v in os.environ.items() if k != "HARNESS_DELEGATE_RUN"}
        env["TAGTEAM_STATE_DIR"] = state
        env["CLAUDE_CONFIG_DIR"] = str(Path(state) / "claude-config")  # never this machine's real one
        env["PYTHONDONTWRITEBYTECODE"] = "1"  # the installed guard imports state.py; leave no __pycache__

        def run(event, payload):
            try:
                p = subprocess.run([sys.executable, str(guard), event, "--host", "claude"],
                                   input=json.dumps(payload), capture_output=True, text=True,
                                   env=env, timeout=30)
                return p.returncode
            except Exception as e:  # noqa: BLE001
                return f"error: {e}"

        run("UserPromptSubmit", {"session_id": "smoke-orch", "prompt": "hello"})
        run("UserPromptSubmit", {"session_id": "smoke-worker",
                                 "prompt": "HARNESS ROLE: DELEGATE\ndo work"})
        cases = [
            ("orchestrator start_session without model", {
                "session_id": "smoke-orch", "tool_name": "mcp__ccd_session__start_session",
                "tool_input": {"prompt": "x"}}, 2),
            ("worker git commit", {
                "session_id": "smoke-worker", "tool_name": "Bash",
                "tool_input": {"command": "git commit -m x"}}, 2),
            ("git status", {
                "session_id": "smoke-worker", "tool_name": "Bash",
                "tool_input": {"command": "git status"}}, 0),
        ]
        for name, payload, want in cases:
            got = run("PreToolUse", payload)
            if got != want:
                fails.append(f"smoke '{name}': expected exit {want}, got {got}")
    return fails


def skill_copy_errors(target):
    """The two installed skill folders must hold the same files with the same content."""
    trees = {}
    for root in SKILL_ROOTS:
        base = target / root
        trees[root] = ({f.relative_to(base).as_posix(): f.read_bytes() for f in base.rglob("*")
                        if f.is_file() and f.relative_to(base).parts[0] != "model-update"}
                       if base.is_dir() else None)
    if all(t is None for t in trees.values()):
        return []
    first, second = SKILL_ROOTS
    if trees[first] is None or trees[second] is None:
        missing = first if trees[first] is None else second
        return [f"skills: {missing} is missing; run install.py --update"]
    diff = sorted(f for f in set(trees[first]) | set(trees[second]) if trees[first].get(f) != trees[second].get(f))
    return [f"skills: {first} and {second} differ in {', '.join(diff[:5])}; run install.py --update"] if diff else []


PAYLOADS_REL = Path("harness/tagteam/tests/fixtures/codex_payloads.json")
APPROVAL_NOTE = "Codex orchestrator: git writes (add, commit, branch, worktree) and run.py need approval; ask for escalated permissions."
CHECK_HOSTS = ("claude", "codex", "agy")
LIVE_PROMPT = "Reply with the single word ok. Do not use any tool."


def is_windows():
    return sys.platform == "win32"


def codex_home():
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


USER_FILE_MAX = 1_000_000  # bytes of a user's Codex file that are worth reading; more is not a rules or config file


def read_user_text(path):
    """(text, None) or (None, why) for one of the user's own files: only a regular file (after links are resolved: a link to
    /dev/zero or a pipe would never end), at most USER_FILE_MAX bytes, valid UTF-8. Never raises; why is 'not found' when the
    file is absent. The only way tagteam reads the user's Codex files."""
    try:
        real = os.path.realpath(path)
        if not stat.S_ISREG(os.stat(real).st_mode):
            return None, "not a regular file"
        with open(real, "rb") as fh:
            data = fh.read(USER_FILE_MAX + 1)  # the size on disk may lie (a growing file): the read is bounded too
        if len(data) > USER_FILE_MAX:
            return None, f"larger than {USER_FILE_MAX} bytes"
        return data.decode("utf-8"), None
    except FileNotFoundError:
        return None, "not found"
    except (OSError, ValueError) as exc:  # UnicodeDecodeError is a ValueError
        return None, type(exc).__name__


def rules_allowing_git_writes(text):
    """['commit' and/or 'push'] that a Codex rules file allows without asking. Rules files are Starlark; the prefix_rule(...)
    calls read as Python, so the file is parsed and each call's keywords are read (a word inside a comment or a string
    argument such as justification="decision='prompt'" is not a keyword). A call counts when its decision is "allow" or
    left out (Codex's default) and its pattern starts with "git" and then names the word, or stops at "git" (every git
    command); a token may be an alternatives list. Raises SyntaxError, ValueError, RecursionError or MemoryError when the
    text does not parse: the caller reports the file as unverified."""
    has = lambda tok, word: tok == word or (isinstance(tok, list) and word in tok)  # noqa: E731
    found = []
    for node in ast.walk(ast.parse(text)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "prefix_rule"):
            continue
        try:
            args = {k.arg: ast.literal_eval(k.value) for k in node.keywords if k.arg in ("pattern", "decision")}
        except ValueError:  # an argument that is not a literal (a variable): not recognised
            continue
        pattern = args.get("pattern")
        if args.get("decision", "allow") == "allow" and isinstance(pattern, list) and pattern and has(pattern[0], "git"):
            found += [w for w in ("commit", "push") if w not in found and (len(pattern) == 1 or has(pattern[1], w))]
    return found


def codex_rules_check(home):
    """(warnings, notes) about the user's Codex rules ($CODEX_HOME/rules/*.rules). Read only. A missing folder says
    nothing; a folder that cannot be listed, or a file that cannot be read or parsed, is one 'unverified' note."""
    warnings, notes = [], []
    folder = Path(home, "rules")
    try:
        files = [folder / n for n in sorted(os.listdir(folder)) if n.endswith(".rules")]
    except FileNotFoundError:  # no rules folder: nothing to look at
        return warnings, notes
    except OSError as exc:  # it exists but cannot be listed (a file, no permission): not the same as absent
        return warnings, [f"Codex rules: unverified (cannot list {folder}: {type(exc).__name__})"]
    for f in files:
        text, why = read_user_text(f)
        problem = f"cannot read {f}: {why}" if why else None
        try:
            allowed = rules_allowing_git_writes(text) if not why else []
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            problem = f"cannot parse {f}: {type(exc).__name__}"
        if problem:
            notes.append(f"Codex rules: unverified ({problem})")
            continue
        for word in allowed:
            warnings.append(f'your Codex rules allow "git {word}" ({f}): Codex runs such commands outside its sandbox, so a '
                            "worker's commit or push is stopped only by the tagteam hooks; keep the project and its hooks trusted "
                            "(see manual 1.2)")
    return warnings, notes


def trust_key(path):
    """A project path as Codex lists it, comparable: Windows ignores case and the kind of slash (and a \\\\?\\ prefix)."""
    p = str(path)
    if is_windows():
        p = p.replace("\\", "/").lower()
        p = p[4:] if p.startswith("//?/") else p
    return p.rstrip("/") or p


def codex_trust_check(target, home):
    """(warning or None, note or None) on whether Codex trusts this project, read from $CODEX_HOME/config.toml with tomllib
    (Python 3.11+; on an older Python the answer is 'unverified', because guessing from lines can be fooled by a string).
    Only the exact path counts as trusted (a trusted parent folder is mentioned, not relied on: whether Codex inherits it
    is unverified). A missing, unreadable or unparsable config is 'unverified', not a warning."""
    config = Path(home, "config.toml")
    if tomllib is None:
        return None, f"Codex project trust: unverified (reading {config} needs Python 3.11+; this is {sys.version_info[0]}.{sys.version_info[1]})"
    text, why = read_user_text(config)
    try:
        projects = tomllib.loads(text).get("projects") if why is None else None
    except (ValueError, RecursionError, MemoryError) as exc:  # TOMLDecodeError is a ValueError; deep nesting recurses
        why = type(exc).__name__
    if why:
        return None, f"Codex project trust: unverified ({config} {'not found' if why == 'not found' else 'cannot be used: ' + why})"
    levels = {k: v.get("trust_level") for k, v in projects.items() if isinstance(v, dict)} if isinstance(projects, dict) else {}
    here = {trust_key(target), trust_key(os.path.realpath(target))}
    if any(trust_key(k) in here and v == "trusted" for k, v in levels.items()):
        return None, None
    parent = any(v == "trusted" and any(h.startswith(trust_key(k) + "/") for h in here) for k, v in levels.items())
    return (f"this project is not in Codex's trusted projects ({config}): Codex skips the project's hooks, so workers run "
            "without the role guard; trust it in an interactive codex session (manual 1.2)"
            + (" (a parent folder is trusted; whether Codex inherits that is unverified)" if parent else "")), None


def codex_windows_sandbox():
    """The user's Codex `windows.sandbox` setting (from $CODEX_HOME or ~/.codex/config.toml), or None."""
    text, why = read_user_text(Path(codex_home(), "config.toml"))
    if why:
        return None
    section = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line.startswith("["):
            section = line.strip("[] ")
            continue
        m = re.match(r'^(windows\.)?sandbox\s*=\s*["\']([^"\']*)["\']', line)
        if m and ((section == "windows" and not m.group(1)) or (section is None and m.group(1))):
            return m.group(2)
    return None


def state_access_problem(path):
    """Error text if the state folder (or, when it does not exist yet, its nearest existing parent) cannot take
    files. Looks at existence and access flags only: the static check creates nothing."""
    probe = Path(path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    if not probe.is_dir():
        return f"{probe} is not a folder"
    if not os.access(probe, os.W_OK | os.X_OK):
        return f"no write permission on {probe}"
    return None


SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"  # what an app started from the desktop, or launchd, hands its children


def interpreter_problems(host):
    """(errors, warnings) about the interpreter name the host's hooks call: python3 or python (claude), python3 on
    macOS/Linux and python on Windows (codex). A bare name that is missing makes the hook die with 127, which the
    host reads as 'no objection': the role guard would be off without a word."""
    errors, warnings = [], []
    have = [n for n in ("python3", "python") if shutil.which(n)]
    if host == "claude" and not have:
        errors.append("neither python3 nor python is on PATH: the Claude hooks cannot run the role guard "
                      "(PreToolUse then blocks every tool call until Python is installed)")
    if host == "codex":
        name = "python" if is_windows() else "python3"
        if name not in have:
            errors.append(f"{name} is not on PATH: the Codex hooks call it and would silently not run")
    if have and not is_windows():
        if not any(shutil.which(n, path=SYSTEM_PATH) for n in have):
            warnings.append(f"{have[0]} is found through your shell PATH only; an app started from the desktop (or launchd) "
                            f"gets {SYSTEM_PATH} and may not find it (unverified)")
    return errors, warnings


def hook_shell():
    """The shell Claude Code runs a hook command with: sh on macOS and Linux; Git Bash on Windows (measured with
    Claude Code 2.1.327: BASH_VERSION set, /usr/bin/bash). None when none can be found."""
    if not is_windows():
        return "/bin/sh" if os.path.exists("/bin/sh") else shutil.which("sh")
    cands = [os.environ.get("CLAUDE_CODE_GIT_BASH_PATH")]
    git = shutil.which("git")
    if git:
        for root in (Path(git).resolve().parent.parent, Path(git).resolve().parent.parent.parent):
            cands += [str(root / "bin" / "bash.exe"), str(root / "usr" / "bin" / "bash.exe")]
    return next((c for c in cands if c and os.path.isfile(c)), None)


HOOK_TIMEOUT_DEFAULT = 60  # seconds a command hook may take when settings.json names no timeout (assumed, not measured)


def settings_guard_hooks(target, event):
    """[(matcher, timeout seconds, command)] of the tagteam hooks of one event in the installed .claude/settings.json."""
    try:
        groups = json.loads((target / SETTINGS_REL).read_text(encoding="utf-8-sig"))["hooks"][event]
        out = []
        for g in groups:
            for h in g["hooks"]:
                if is_claude_tagteam_hook(h):
                    t = h.get("timeout")
                    ok = isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0
                    out.append((g.get("matcher"), t if ok else HOOK_TIMEOUT_DEFAULT, h["command"]))
        return out
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


def matcher_hits(matcher, tool):
    """Whether Claude Code would call a hook with this matcher for this tool name (a regex over the whole name)."""
    if not matcher or matcher == "*":
        return True
    try:
        return re.fullmatch(matcher, tool) is not None
    except (re.error, TypeError):
        return False


ENV_FILE_LINES = b"".join(b"export TAGTEAM_CHECK_%d='%s'\n" % (n, b"x" * 60) for n in range(3))


def hook_command_test(target):
    """(failures, unverified reason): run the installed settings.json hook commands as written, in the shell Claude
    Code uses, with this PATH (so the interpreter the command picks is the one that gets tested) and within the
    hook's own timeout (a hook that overruns it is not enforced). A PreToolUse hook whose matcher does not select
    the tested tool is a failure: Claude Code would never call it for that tool. The SessionStart and UserPromptSubmit
    commands must also trim a session env file full of duplicates, in a temporary CLAUDE_CONFIG_DIR."""
    pre = settings_guard_hooks(target, "PreToolUse")
    if not pre:
        return [], "no tagteam PreToolUse command in .claude/settings.json"
    shell = hook_shell()
    if not shell:
        return [], "no sh (Git Bash on Windows) found to run the hook commands"
    fails = []
    with tempfile.TemporaryDirectory() as state:
        env = {k: v for k, v in os.environ.items() if k != "HARNESS_DELEGATE_RUN"}
        config = Path(state) / "claude-config"  # never this machine's real one
        env_file = config / "session-env" / "hook-smoke" / "x.sh"
        env_file.parent.mkdir(parents=True)
        env.update(TAGTEAM_STATE_DIR=state, PYTHONDONTWRITEBYTECODE="1", CLAUDE_PROJECT_DIR=str(target),
                   CLAUDE_CONFIG_DIR=str(config))

        def run(name, command, timeout, payload, want, worker=False, expect_out=None):
            e = dict(env, HARNESS_DELEGATE_RUN="1") if worker else env
            try:
                p = run_bounded([shell, "-c", command], json.dumps(payload), e, timeout, str(target))  # Claude Code runs a hook in the project
            except subprocess.TimeoutExpired:
                fails.append(f"hook command '{name}': no answer within the hook's timeout of {timeout}s "
                             "(Claude Code would drop the hook and not block)")
                return
            except Exception as exc:  # noqa: BLE001
                fails.append(f"hook command '{name}': {type(exc).__name__}: {exc}")
                return
            text = (p.stdout + p.stderr).strip()
            missing = "not found on PATH" in text or p.returncode == 127  # the command's own message, or sh's 'command not found'
            if p.returncode != want:
                hint = " (python3/python was not found by the command: the guard did not run)" if missing else ""
                fails.append(f"hook command '{name}': expected exit {want}, got {p.returncode}{hint}. Output: {text[:100]!r}")
            elif expect_out and expect_out not in text:  # the exit code was right; the output is what shows the guard did not run
                hint = " (python3/python was not found by the command)" if missing else ""
                fails.append(f"hook command '{name}': exit {p.returncode} as expected, but the output shows the guard did not run{hint}. "
                             f"Output: {text[:100]!r}")

        # the tagteam hooks may sit in several groups (Bash in one, Edit|Write in another): test those that select Bash
        chosen = [(m, t, c) for m, t, c in pre if matcher_hits(m, "Bash")]
        if not chosen:
            fails.append("hook command 'PreToolUse': no tagteam hook selects Bash (matchers: "
                         + ", ".join(repr(m) for m, _, _ in pre) + "), so Claude Code would not call the guard for shell commands")
        for _, timeout, command in chosen:
            base = {"session_id": "hook-smoke", "tool_name": "Bash", "cwd": str(target)}
            run("PreToolUse worker git commit", command, timeout, dict(base, tool_input={"command": "git commit -m x"}), 2,
                worker=True)
            run("PreToolUse git status", command, timeout, dict(base, tool_input={"command": "git status"}), 0, worker=True)
        for event, marker in (("SessionStart", "TAGTEAM:"), ("UserPromptSubmit", None)):
            for _, timeout, command in settings_guard_hooks(target, event):
                env_file.write_bytes(ENV_FILE_LINES * 25)  # over session_env.LIMIT
                before = len(fails)
                run(event, command, timeout,
                    {"session_id": "hook-smoke", "hook_event_name": event, "prompt": "hello", "cwd": str(target)},
                    0, expect_out=marker)
                if len(fails) == before and env_file.read_bytes() != ENV_FILE_LINES:  # the command ran, the trim did not
                    why = "" if (target / SESSION_ENV_REL).is_file() else f" ({SESSION_ENV_REL} is missing)"
                    fails.append(f"hook command '{event}': a session env file full of duplicate lines was not trimmed{why}; "
                                 "run install.py --update")
    return fails, None


def claude_hook_drift(target, source, hooks):
    """(errors, warnings, notes) about the tagteam handlers of the installed .claude/settings.json against the template:
    a missing or changed handler is an error; a duplicate, a handler on an event the template does not use and one that
    shares a group with other hooks are warnings. Without a template file nothing can be compared: a note, and a warning
    when no handler names the guard at all."""
    fix = f"; run install.py {target} --update"
    try:
        thooks = json.loads((source / "harness/claude/settings.json").read_text(encoding="utf-8-sig"))["hooks"]
        if hooks_shape_error(thooks):
            raise ValueError("shape")
    except (OSError, ValueError, KeyError, TypeError):
        thooks = None
    errors, warnings, notes = [], [], []
    if thooks is None:
        notes.append(f"settings.json drift: unverified (no template hooks under {source})")
        if not any(tagteam_slots(groups, is_claude_tagteam_hook) for groups in hooks.values()):
            warnings.append(f".claude/settings.json does not mention {GUARD_NAME}: the role hooks are not wired")
        return errors, warnings, notes
    for event, tgroups in thooks.items():
        want, have = tagteam_slots(tgroups, is_claude_tagteam_hook), tagteam_slots(hooks.get(event), is_claude_tagteam_hook)
        pairs, left = pair_hooks(want, have)
        for wi, (_, _, tgroup, thook) in enumerate(want):
            si, exact = pairs[wi]
            if si is None:
                errors.append(f"settings.json missing: {event}: no tagteam hook{fix}")
            elif not exact:
                _, _, hgroup, hhook = have[si]
                errors += [f"settings.json different: {event}: {line}{fix}"
                           for line in definition_diff(hook_definition(hgroup, hhook), hook_definition(tgroup, thook))]
        warnings += [f"settings.json: {event}: duplicate tagteam hook (group {gi}, hook {hi}){fix}" for gi, hi, _, _ in left]
    for event, groups in hooks.items():
        if event not in thooks:
            warnings += [f"settings.json: {event}: tagteam hook for an event the template does not use (group {gi}, hook {hi}){fix}"
                         for gi, hi, _, _ in tagteam_slots(groups, is_claude_tagteam_hook)]
        for gi, group in enumerate(groups if isinstance(groups, list) else []):
            inner = group.get("hooks") if isinstance(group, dict) else None
            flags = {is_claude_tagteam_hook(x) for x in inner} if isinstance(inner, list) else set()
            if flags == {True, False}:
                warnings.append(f"settings.json: {event}[{gi}]: a tagteam hook shares a group with other hooks{fix}")
    return errors, warnings, notes


def static_checks(target, source, host):
    """(errors, warnings, notes) that need no hook run. Prints the tool lines as it goes."""
    errors, warnings, notes = [], [], []
    for tool in ("python3", "python", "git", "claude", "codex", "agy"):
        path = shutil.which(tool)  # the name a hook calls: python is not a stand-in for python3 (a default macOS has no python)
        if not path:
            if tool not in ("python3", "python"):
                warnings.append(f"{tool}: missing on PATH")
            continue
        print(f"  found    {tool}: {path}")
        if os.name == "nt" and "windowsapps" in path.lower():
            warnings.append(f"{tool}: resolves to a WindowsApps alias stub ({path})")
    bad, shaky = interpreter_problems(host)
    errors += bad
    warnings += shaky
    for rel in (GUARD_REL, STATE_REL):
        if not (target / rel).is_file():
            errors.append(f"{rel} is missing; run install.py")
    errors += skill_copy_errors(target)
    for folder, managed in retired_skills(target):
        if managed:
            errors.append(f"retired tagteam skill still active: {folder}; run install.py --update")
        else:
            warnings.append(f"user-modified or unverified retired skill was preserved: {folder}")
    if os.path.lexists(target / BENCH_REL):
        warnings.append(f"legacy benchmark still present: {target / BENCH_REL}; run install.py --update")
    if host == "claude":
        if not any((target / ".claude/agents").glob("*.md")):
            errors.append(".claude/agents has no agent definition; run install.py --update")
        try:
            hooks = json.loads((target / SETTINGS_REL).read_text(encoding="utf-8-sig")).get("hooks")
            if not isinstance(hooks, dict):
                errors.append(".claude/settings.json has no hooks")
            else:
                bad, shaky, unverified = claude_hook_drift(target, source, hooks)
                errors += bad
                warnings += shaky
                notes += unverified
        except (OSError, ValueError, AttributeError):
            errors.append(".claude/settings.json is missing or unreadable; run install.py --update")
    if host == "codex":
        if not any((target / ".codex/agents").glob("*.toml")):
            errors.append(".codex/agents has no agent definition; run install.py --update")
        path_problem = codex_guard_path_problem(target)
        expected = None if path_problem else expected_codex_hooks(source, target)
        current, err = load_codex_hooks(target)
        if path_problem:
            errors.append(path_problem)
        elif err:
            errors.append(err)
        elif current is None:
            errors.append(f"{HOOKS_REL.as_posix()} is missing; run install.py {target} (Codex then has no role hooks)")
        elif expected is None:
            notes.append(f"hooks.json drift: unverified (no template under {source})")
        elif hook_shape_error(current, expected):
            errors.append(f"hooks.json has a structure repair does not edit ({hook_shape_error(current, expected)}); fix it by hand")
        else:
            issues = diagnose_hooks(target, expected, current)
            for event, kind, text in issues:
                if kind in ("extra", "stale"):
                    warnings.append(text)
                else:
                    errors.append(f"hooks.json {kind}: {text}")
            if any(k not in ("extra", "stale") for _, k, _ in issues):
                errors.append(f"fix with: python install.py {target} --repair-hooks (preview) / --yes, then trust the hooks in codex")
        if (target / HOOKS_REL).is_file():  # a missing file is the error above
            tracking = git_tracking(target, HOOKS_REL.as_posix())
            if tracking == "tracked":  # a warning, not an error: the guard still runs; only the repository is untidy
                warnings.append(CODEX_TRACKED)
            elif tracking == "unknown":
                notes.append(f"{HOOKS_REL.as_posix()}: whether git tracks it is unverified (git is missing, timed out or cannot read the index)")
        home = codex_home()  # the user's Codex files are only read, never written
        rule_warnings, rule_notes = codex_rules_check(home)
        trust_warning, trust_note = codex_trust_check(target, home)
        warnings += rule_warnings + ([trust_warning] if trust_warning else [])
        notes += rule_notes + ([trust_note] if trust_note else [])
        notes.append(APPROVAL_NOTE)
        if is_windows() and (codex_windows_sandbox() or "").lower() == "elevated":
            warnings.append("Windows: your Codex setting windows.sandbox is elevated; with codex-cli 0.169.0 every `codex exec` command "
                            "failed (CreateProcessWithLogonW 1385), with 0.170.0 they ran on one PC (codex exec only). Interactive "
                            "behaviour is unverified; tagteam's default is unelevated (your global setting, not changed by tagteam)")
    if host == "agy":
        bad, shaky = agy_static_problems(target, source)
        errors += bad
        warnings += shaky
        notes.append("agy: a guard that cannot start blocks run_command, the delegation tools and the edit tools (PreToolUse); "
                     "to switch it off, delete the \"tagteam\" key of .agents/hooks.json")
    # the state folder
    state = installed_state_dir(target)
    if state is not None:
        print(f"  state    {state}")
        if ".git" in state.parts:
            errors.append(f"state folder {state} is inside .git (Codex sandboxes cannot write there); run install.py --update")
        bad = state_access_problem(state)
        if bad:
            errors.append(f"state folder {state} is not writable ({bad})")
        else:
            notes.append("state folder: writability unverified (only existence and access flags were read; the first hook or run writes it)")
        root = state_checkout(target)
        gi = root / ".gitignore"
        if state.name == ".tagteam" and (root / ".git").exists() and \
                (not gi.is_file() or ".tagteam" not in {ln.strip().rstrip("/") for ln in gi.read_text(encoding="utf-8").splitlines()}):
            warnings.append(f"{gi} does not ignore .tagteam/; run install.py --update")
        mod = load_installed_state(target)
        try:
            old = list(mod.legacy_dirs(str(target)))
        except Exception:  # noqa: BLE001
            old = []
        for path in old:
            warnings.append(f"old state folder {path} still exists; run install.py --update to move it to .tagteam/")
    else:
        warnings.append("state folder: not computed (no usable installed state.py)")
    bad, shaky, info = install_record_checks(target, source)
    errors, warnings, notes = errors + bad, warnings + shaky, notes + info
    bad, shaky, info = vcs_checks(target)
    return errors + bad, warnings + shaky, notes + info


def load_agy_hooks(target):
    """(the "tagteam" value of the installed .agents/hooks.json, None) or (None, why it cannot be used)."""
    path = target / AGY_HOOKS_REL
    if not path.is_file():
        return None, f"{AGY_HOOKS_REL} is missing; run install.py {target} (agy then has no role hooks)"
    try:
        return json.loads(path.read_text(encoding="utf-8"))[AGY_KEY], None
    except (OSError, ValueError, KeyError, TypeError):
        return None, f'{AGY_HOOKS_REL} is unreadable or has no "{AGY_KEY}" key; run install.py {target} --update'


def agy_commands(entry, event):
    """[(matcher or None, timeout seconds, command)] of one event of a "tagteam" entry, skipping what is malformed (see
    agy_format_problems). SessionStart and PreInvocation list their hooks directly; PreToolUse groups them with a matcher."""
    items = entry.get(event) if isinstance(entry, dict) else None
    out = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        for h in item["hooks"] if isinstance(item.get("hooks"), list) else [item]:
            if isinstance(h, dict) and isinstance(h.get("command"), str):
                t = h.get("timeout")
                ok = isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0
                out.append((item.get("matcher"), t if ok else HOOK_TIMEOUT_DEFAULT, h["command"]))
    return out


def agy_format_problems(entry):
    """What in a "tagteam" entry neither agy nor this checker can read: a non-object entry, an event that is not a list
    (PreToolUse must be there), a group without a hooks list, a matcher that is not a string, a hook that is not an
    object, has a type other than "command", no command string, or a timeout that is not a positive number."""
    if not isinstance(entry, dict):
        return [f'"{AGY_KEY}" is not an object']
    out = []

    def hook(h, where):
        t = h.get("timeout") if isinstance(h, dict) else None
        if not isinstance(h, dict):
            out.append(f"{where}: a hook is not an object")
        elif h.get("type") != "command":
            out.append(f"{where}: hook type is {h.get('type')!r}, not 'command'")
        elif not isinstance(h.get("command"), str) or not h["command"].strip() or "\0" in h["command"]:
            out.append(f"{where}: a hook has no usable command string (empty, not a string, or with a NUL)")
        elif "timeout" in h and not (isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0):
            out.append(f"{where}: timeout {t!r} is not a positive number")
    for event, grouped in (("SessionStart", False), ("PreInvocation", False), ("PreToolUse", True)):
        items = entry.get(event)
        if items is None:
            if grouped:
                out.append(f"{event} is missing")
        elif not isinstance(items, list):
            out.append(f"{event} is not a list")
        else:
            for item in items:
                if not grouped:
                    hook(item, event)
                elif not isinstance(item, dict) or not isinstance(item.get("hooks"), list):
                    out.append(f"{event}: a group is not an object with a hooks list")
                else:
                    if item.get("matcher") is not None and not isinstance(item["matcher"], str):
                        out.append(f"{event}: matcher {item['matcher']!r} is not a string")
                    for h in item["hooks"]:
                        hook(h, event)
    return out


def agy_static_problems(target, source):
    """(errors, warnings) for host agy that need no hook run: the file, its "tagteam" entry against the template, the
    interpreter and the guard it names, and git (tracked is an error, not ignored a warning)."""
    errors, warnings = [], []
    blocker = agy_hooks_blocker(target)
    entry, why = load_agy_hooks(target)
    bad = agy_format_problems(entry) if why is None else []
    if blocker:
        errors.append(f"{blocker}; install.py does not write it")
    elif why:
        errors.append(why)
    elif bad:
        errors += [f"{AGY_HOOKS_REL}: {b}" for b in bad]
    else:
        expected = expected_agy_hooks(source, target)
        if expected is not None and not agy_same_entry(entry, expected):  # not ours any more: its commands are not looked at
            errors.append(f'{AGY_HOOKS_REL}: "{AGY_KEY}" differs from the template (edited, or the checkout moved); '
                          f"run install.py {target} --update")
        else:
            if expected is None:
                warnings.append(f"{AGY_HOOKS_REL} drift: unverified (no template under {source})")
            commands = [c for event in ("SessionStart", "PreInvocation", "PreToolUse") for _, _, c in agy_commands(entry, event)]
            if not agy_commands(entry, "PreToolUse"):
                errors.append(f"{AGY_HOOKS_REL} has no PreToolUse command: agy would run commands unchecked")
            for name in dict.fromkeys(m.group(2) or m.group(1) for m in (re.match(r'\s*("([^"]+)"|\S+)', c) for c in commands) if m):
                if not shutil.which(name):
                    errors.append(f"{name} is not on PATH: the agy hooks call it (a PreToolUse hook that cannot start blocks "
                                  "run_command, the delegation tools and the edit tools)")
            for c in commands:
                errors += [f"guard {p} is missing; run install.py {target} --update" for p in missing_guard_paths(target, {"command": c})]
    if not blocker and git_says(target, "check-ignore", "-q", AGY_HOOKS_REL)[0] == 1:
        warnings.append(f"{AGY_HOOKS_REL} is not git-ignored; run install.py {target} --update")
    return list(dict.fromkeys(errors)), warnings


def agy_runnable_hooks(target, source):
    """(entry, why): the "tagteam" entry of .agents/hooks.json when its commands may be run by --check: nothing blocks
    the file, it is well-formed and equal to the template's. Otherwise (None, the reason). What is run afterwards is this
    entry as read here, never a second read of the file."""
    blocker = agy_hooks_blocker(target)
    if blocker:
        return None, f"not run: {blocker}"
    entry, why = load_agy_hooks(target)
    if why:
        return None, why
    bad = agy_format_problems(entry)
    if bad:
        return None, f"not run: {bad[0]}"
    expected = expected_agy_hooks(source, target)
    if expected is None:
        return None, f"not run: no template under {source} to compare the hook commands with"
    if not agy_same_entry(entry, expected):
        return None, f'not run: "{AGY_KEY}" differs from the template'
    return entry, None


def kill_tree(proc):
    """End a process and what it started: taskkill /T on Windows, the process group elsewhere (run_bounded starts one)."""
    try:
        if is_windows():
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=KILL_TIMEOUT)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


KILL_TIMEOUT = 5  # seconds taskkill may take (a tree that survives it is a known limit: no Job Object)
PIPE_DRAIN_SECONDS = 2  # after a timeout kills the tree, how long the pipes may take to close


def run_bounded(argv, input_text, env, timeout, cwd):
    """subprocess.run(..., capture_output=True, text=True, timeout=timeout) whose timeout holds for the whole tree: a child
    of the killed shell that keeps the pipes open would make plain run() wait for it (measured on Windows: 2 s for a 0.2 s
    timeout). On a timeout the tree is killed, the pipes get PIPE_DRAIN_SECONDS, and TimeoutExpired is raised.
    Output is read as UTF-8 with replacement: with the locale's code page (cp949 on a Korean Windows) a byte it cannot
    decode killed the reader thread and left stdout None."""
    kwargs = {} if is_windows() else {"start_new_session": True}
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace", env=env, cwd=cwd, **kwargs)
    try:
        out, err = proc.communicate(input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        try:
            proc.communicate(timeout=PIPE_DRAIN_SECONDS)
        except subprocess.TimeoutExpired:
            pass  # something outside the tree still holds a pipe; its reader threads are daemons, let them go
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def agy_run_hook(argv_or_text, payload, env, timeout, cwd):
    """(exit code, stdout object or None, text) of one hook run; the object is the whole stdout read as one JSON value."""
    p = run_bounded(argv_or_text, payload, env, timeout, cwd)
    out = (p.stdout or "").strip()
    try:
        obj = json.loads(out)
    except ValueError:
        obj = None
    return p.returncode, obj if isinstance(obj, dict) else None, f"exit {p.returncode}, stdout {out[:80]!r}, stderr {(p.stderr or '').strip()[:80]!r}"


def agy_payload(event, cid, cwd, prompt="hello", tool=None, **args):
    p = {"hookEventName": event, "conversationId": cid, "cwd": cwd, "lastUserInput": prompt, "modelName": "gemini-3.8-flash-low"}
    if tool:
        p["toolCall"] = {"name": tool, "args": args}
    return p


def agy_verdict(obj):
    """'ask' / 'deny' of a PreToolUse answer, else None."""
    return obj.get("decision") if obj and obj.get("decision") in ("ask", "deny") else None


def handler_agy(target):
    """(failures, unverified reason): fake agy payloads through the installed guard, and what each must answer (design 4.2).
    Every answer is one JSON object and exit 0; the state folder is a temporary one, no real record is made."""
    guard = target / GUARD_REL
    if not guard.is_file():
        return [], "role_guard.py is missing"
    fails = []
    with tempfile.TemporaryDirectory() as tmp:
        proj, state = os.path.join(tmp, "proj"), os.path.join(tmp, "state")
        os.makedirs(proj)
        env = {k: v for k, v in os.environ.items() if k != "HARNESS_DELEGATE_RUN"}
        # the guard imports state.py; leave no __pycache__. An empty machine folder: this PC's common memory would be handed
        # to the orchestrator's first model call, where the cases expect an empty answer.
        env.update(TAGTEAM_STATE_DIR=state, TAGTEAM_HOME=os.path.join(tmp, "home"), PYTHONDONTWRITEBYTECODE="1")

        def case(name, event, payload, want, worker=False, raw=None):
            """want: 'ask', 'deny', {} (an empty object) or 'object' (any object)."""
            try:
                code, obj, text = agy_run_hook([sys.executable, str(guard), event, "--host", "agy"],
                                               raw if raw is not None else json.dumps(payload),
                                               dict(env, HARNESS_DELEGATE_RUN="1") if worker else env, 30, proj)
            except Exception as exc:  # noqa: BLE001
                fails.append(f"agy '{name}': {type(exc).__name__}: {exc}")
                return
            good = code == 0 and obj is not None and (agy_verdict(obj) == want if want in ("ask", "deny")
                                                      else obj == {} if want == {} else True)
            if not good:
                fails.append(f"agy '{name}': expected {want if want != {} else 'an empty object'} as one JSON object with exit 0, got {text}")

        commit = dict(tool="run_command", CommandLine="git commit -m x")
        marked = "HARNESS ROLE: DELEGATE\nwork"
        case("worker git commit", "PreToolUse", agy_payload("PreToolUse", "smoke-w", proj, marked, **commit), "deny", worker=True)
        case("worker git status", "PreToolUse",
             agy_payload("PreToolUse", "smoke-w", proj, marked, tool="run_command", CommandLine="git status"), "ask", worker=True)
        case("worker invoke_subagent", "PreToolUse",
             agy_payload("PreToolUse", "smoke-w", proj, marked, tool="invoke_subagent", Prompt="p"), "deny", worker=True)
        case("orchestrator first model call", "PreInvocation", agy_payload("PreInvocation", "smoke-o", proj, "hello"), {})
        case("orchestrator invoke_subagent", "PreToolUse",
             agy_payload("PreToolUse", "smoke-o", proj, "hello", tool="invoke_subagent", Prompt="p"), "ask")
        for name, tool, want, is_worker, path, extra in (
                ("worker write_file in .claude", "write_file", "deny", True, os.path.join(proj, ".claude", "x"), dict(Content="x")),
                ("worker edit_file on AGENTS.md", "edit_file", "deny", True, os.path.join(proj, "AGENTS.md"), dict(Target="a", Replacement="b")),
                ("worker write_file in src", "write_file", "ask", True, os.path.join(proj, "src", "a.py"), dict(Content="x")),
                ("orchestrator write_file in .claude", "write_file", "ask", False, os.path.join(proj, ".claude", "x"), dict(Content="x"))):
            case(name, "PreToolUse", agy_payload("PreToolUse", "smoke-w" if is_worker else "smoke-o", proj,
                                                 marked if is_worker else "hello", tool=tool, Path=path, **extra), want, worker=is_worker)
        case("broken payload", "PreToolUse", None, "ask", raw="this is not json")
        case("SessionStart", "SessionStart", agy_payload("SessionStart", "smoke-s", proj), "object")
        case("PreInvocation without user input", "PreInvocation", agy_payload("PreInvocation", "smoke-e", proj, ""), {})
        try:
            rec = json.loads(Path(state, "sessions", "smoke-e.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rec = None
        if not (isinstance(rec, dict) and rec.get("role") == "worker" and rec.get("host") == "agy"):
            fails.append("agy 'PreInvocation without user input': no worker record with host agy was written")
    return fails, None


def hook_command_agy(target, entry):
    """(failures, unverified reason): the PreToolUse commands of the validated "tagteam" entry (agy_runnable_hooks) run as
    written, the way agy runs them (cmd /c on Windows, sh -c elsewhere, in .agents), within each hook's own timeout: a
    worker's git commit and a worker's write_file into .claude must be denied. A hook is run for a tool only when its
    matcher selects the tool: agy would not call it otherwise."""
    commands = agy_commands(entry, "PreToolUse")
    shell_hooks = [h for h in commands if matcher_hits(h[0], "run_command")]
    if not shell_hooks:
        return [f"agy hook command 'PreToolUse': no tagteam hook of {AGY_HOOKS_REL} selects run_command, so agy would not call "
                "the guard for shell commands"], None
    edit_hooks = [h for h in commands if matcher_hits(h[0], "write_file") and matcher_hits(h[0], "edit_file")]
    fails = []
    if not edit_hooks:
        fails.append(f"agy hook command 'PreToolUse': no tagteam hook of {AGY_HOOKS_REL} selects write_file/edit_file, so agy "
                     "would not check edits")
    shell = None if is_windows() else (shutil.which("sh") or "/bin/sh")
    cwd = target / ".agents"
    marked = "HARNESS ROLE: DELEGATE\nwork"
    cases = [(h, name, "run_command", want, dict(CommandLine=line)) for h in shell_hooks
             for name, line, want in (("worker git commit", "git commit -m x", "deny"), ("worker git status", "git status", "ask"))]
    cases += [(h, "worker write_file in .claude", "write_file", "deny", dict(Path=str(target / ".claude" / "x"), Content="x"))
              for h in edit_hooks]
    with tempfile.TemporaryDirectory() as tmp:
        env = {k: v for k, v in os.environ.items() if k != "HARNESS_DELEGATE_RUN"}
        env.update(TAGTEAM_STATE_DIR=os.path.join(tmp, "state"), PYTHONDONTWRITEBYTECODE="1", HARNESS_DELEGATE_RUN="1")
        for (_, timeout, command), name, tool, want, args in cases:
            # one string on Windows: a list would be quoted for CreateProcess and mangle the quotes cmd /c must see
            argv = "cmd /c " + command if is_windows() else [shell, "-c", command]
            payload = json.dumps(agy_payload("PreToolUse", "hook-smoke", str(target), marked, tool=tool, **args))
            try:
                code, obj, text = agy_run_hook(argv, payload, env, timeout, str(cwd) if cwd.is_dir() else str(target))
            except subprocess.TimeoutExpired:
                fails.append(f"agy hook command '{name}': no answer within the hook's timeout of {timeout}s (agy would block the call)")
                continue
            except Exception as exc:  # noqa: BLE001
                fails.append(f"agy hook command '{name}': {type(exc).__name__}: {exc}")
                continue
            if code != 0 or agy_verdict(obj) != want:
                fails.append(f"agy hook command '{name}': expected {want} as one JSON object with exit 0, got {text}")
    return fails, None


def handler_codex(target, source):
    """(failures, unverified reason) from fake Codex payloads (the template's fixture) through the installed guard."""
    guard = target / GUARD_REL
    fixture = source / PAYLOADS_REL
    if not guard.is_file():
        return [], "role_guard.py is missing"
    try:
        fx = json.loads(fixture.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], f"payload fixture not found under the source ({fixture})"
    fails = []
    with tempfile.TemporaryDirectory() as tmp:
        proj, state = os.path.join(tmp, "proj"), os.path.join(tmp, "state")
        os.makedirs(os.path.join(proj, ".codex", "agents"))
        with open(os.path.join(proj, ".codex", "agents", "reader.toml"), "w", encoding="utf-8") as f:
            f.write('name = "reader"\nmodel = "m"\nmodel_reasoning_effort = "low"\n')
        env = {k: v for k, v in os.environ.items() if k != "HARNESS_DELEGATE_RUN"}
        env["TAGTEAM_STATE_DIR"] = state
        env["PYTHONDONTWRITEBYTECODE"] = "1"  # the guard imports state.py; leave no __pycache__ in the project

        def case(key, deny, name, drop=(), **changes):
            try:
                payload = copy.deepcopy(fx[key])
                payload["cwd"] = proj
                tool_input = changes.pop("tool_input", None)
                if tool_input is not None:
                    payload["tool_input"] = dict(payload["tool_input"], **tool_input)
                for k in drop:
                    payload["tool_input"].pop(k, None)
                payload.update(changes)
                p = subprocess.run([sys.executable, str(guard), payload["hook_event_name"], "--host", "codex"],
                                   input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
            except Exception as exc:  # noqa: BLE001
                fails.append(f"codex '{name}': {type(exc).__name__}: {exc}")
                return
            out = p.stdout.strip()
            try:
                denied = json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny" if out else False
            except (ValueError, KeyError, TypeError):
                denied = False
            if p.returncode != 0 or denied != deny or (not deny and out):
                fails.append(f"codex '{name}': expected {'a deny' if deny else 'no output'}, got exit {p.returncode}, "
                             f"stdout {out[:80]!r}")

        patch = "*** Begin Patch\n*** Update File: AGENTS.md\n@@\n-a\n+b\n*** End Patch"
        case("spawn_default_with_args", True, "worker spawn", agent_id="smoke-agent")
        case("spawn_default_with_args", True, "orchestrator default spawn without model and effort",
             drop=("model", "reasoning_effort"))
        case("spawn_custom_with_args", True, "custom definition spawn with model and effort")
        case("subagent_shell", True, "subagent git commit")
        case("apply_patch", True, "worker apply_patch on AGENTS.md", agent_id="smoke-agent", tool_input={"command": patch})
        case("root_shell", False, "git status", tool_input={"command": "git status"})
        case("spawn_custom", False, "orchestrator custom spawn without arguments")
    return fails, None


CODEX_COMMAND_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "SubagentStart")
CODEX_COMMAND_BUDGET = 20  # seconds across the synthetic events


def codex_hook_shell():
    """Reproduce Codex's ordinary non-login shell for known POSIX account shells."""
    if is_windows():
        return None  # PowerShell and cmd selection has not been verified on Windows.
    import pwd

    try:
        shell = Path(pwd.getpwuid(os.getuid()).pw_shell)
    except (KeyError, OSError):
        return None
    # Codex 0.174 selects the account shell when it recognizes the type and the file exists.
    # Leave custom and fallback profiles unverified.
    if shell.name not in ("sh", "bash", "zsh") or not shell.is_absolute() or not shell.is_file() or not os.access(shell, os.X_OK):
        return None
    return [str(shell), "-c"]


def codex_runnable_hooks(target, source):
    """Read the exact installed definitions that match the template, or explain the missing evidence."""
    if problem := codex_guard_path_problem(target):
        return None, problem
    expected = expected_codex_hooks(source, target)
    if expected is None or not all(expected["hooks"].get(event) for event in CODEX_COMMAND_EVENTS):
        return None, "template does not define all four command hook events"
    current, err = load_codex_hooks(target)
    err = err or hook_shape_error(current, expected)
    if current is None or err:
        return None, err or f"{HOOKS_REL.as_posix()} is missing"
    installed = current.get("hooks") or {}
    field = "commandWindows" if is_windows() else "command"
    commands = {}
    for event in CODEX_COMMAND_EVENTS:
        want = tagteam_slots(expected["hooks"][event])
        have = tagteam_slots(installed.get(event))
        pairs, _ = pair_hooks(want, have)
        if not want or any(not exact for _, exact in pairs.values()):
            return None, f"{event} has no complete match for the template definitions"
        commands[event] = []
        for index, _ in pairs.values():
            _, _, group, hook = have[index]
            command, timeout = hook.get(field), hook.get("timeout")
            if hook.get("type") != "command" or not isinstance(command, str) or not command.strip():
                return None, f"{event} has no usable {field} command"
            if type(timeout) not in (int, float) or not timeout > 0:
                return None, f"{event} has no usable timeout"
            commands[event].append((group.get("matcher"), timeout, command))
    return commands, None


def codex_command_denied(out, err):
    try:
        decision = json.loads(out)["hookSpecificOutput"]
        reason = decision["permissionDecisionReason"]
        return (decision["hookEventName"] == "PreToolUse" and decision["permissionDecision"] == "deny"
                and isinstance(reason, str) and reason.startswith("tagteam: workers may not")
                and err == reason)
    except (ValueError, KeyError, TypeError):
        return False


def hook_command_codex(target, commands):
    """Exercise template-matched installed commands with temporary worker and agent records."""
    shell = codex_hook_shell()
    if not shell:
        return [], "Codex command-hook shell profile is unverified or unavailable on this platform"
    session_id = "tagteam-command-check"
    agent = {"agent_id": "check-agent", "agent_type": "default", "model": "check-model"}
    shell_tool = "Bash"
    cases = [
        ("SessionStart", "startup", "startup", {"source": "startup"}),
        ("UserPromptSubmit", "first prompt", "", {"prompt": "HARNESS ROLE: DELEGATE\nwork"}),
        ("PreToolUse", "deny", shell_tool, {"tool_name": shell_tool, "tool_input": {"command": "git commit -m check"}}),
        ("PreToolUse", "allow", shell_tool, {"tool_name": shell_tool, "tool_input": {"command": "git status"}}),
        ("SubagentStart", "model record", agent["agent_type"], agent),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp) / "state"
        env = {k: v for k, v in os.environ.items() if k != "HARNESS_DELEGATE_RUN"}
        env.update(TAGTEAM_STATE_DIR=str(state), PYTHONDONTWRITEBYTECODE="1")
        deadline = time.monotonic() + CODEX_COMMAND_BUDGET
        for event, name, selector, fields in cases:
            label = f"codex hook command '{event} {name}'"
            selected = [entry for entry in commands[event] if matcher_hits(entry[0], selector)]
            if not selected:
                return [f"{label}: no managed hook matches the test event"], None
            payload = dict(fields, cwd=str(target), session_id=session_id, hook_event_name=event)
            for _, timeout, command in selected:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return [f"{label}: total command check deadline expired"], None
                try:
                    p = run_bounded(shell + [command], json.dumps(payload, ensure_ascii=False), env,
                                    min(timeout, remaining), str(target))
                except subprocess.TimeoutExpired:
                    limit = "total command check deadline" if remaining < timeout else f"hook timeout ({timeout}s)"
                    return [f"{label}: no answer within the {limit}"], None
                except OSError as exc:
                    return [f"{label}: {exc}"], None
                out, err = p.stdout.strip(), p.stderr.strip()
                if name == "deny":
                    ok = codex_command_denied(out, err)
                elif event == "SessionStart":
                    ok = out.startswith("TAGTEAM: role=pending host=codex ") and not err
                else:
                    ok = not out and not err
                if p.returncode != 0 or not ok:
                    return [f"{label}: unexpected exit {p.returncode}, stdout {out[:120]!r}, stderr {err[:120]!r}"], None
            try:
                if event == "UserPromptSubmit":
                    record = json.loads((state / "sessions" / f"{session_id}.json").read_text(encoding="utf-8"))
                    if record["role"] != "worker" or record["host"] != "codex":
                        raise ValueError("role or host did not match")
                if event == "SubagentStart":
                    records = (state / "agents.jsonl").read_text(encoding="utf-8").splitlines()
                    expected = dict(agent, host="codex", session_id=session_id)
                    if not any(all(record.get(key) == value for key, value in expected.items())
                               for record in map(json.loads, records) if isinstance(record, dict)):
                        raise ValueError("session, agent or model did not match")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                return [f"{label}: missing or invalid state evidence ({exc})"], None
    return [], None


def cli_argv(host):
    """The host's CLI as an argv list: TAGTEAM_CLI_<VENDOR> (a JSON list, as run.py reads it) or the PATH entry."""
    key, exe = {"claude": ("CLAUDE", "claude"), "codex": ("OPENAI", "codex"), "agy": ("GOOGLE", "agy")}[host]
    override = os.environ.get("TAGTEAM_CLI_" + key)
    if override:
        try:
            argv = json.loads(override)
            if isinstance(argv, list) and all(isinstance(x, str) for x in argv):
                return argv
        except ValueError:
            pass
    found = shutil.which(exe)
    return [found] if found else None


def codex_thread_id(stdout):
    """The thread (= session) id from the first {"type": "thread.started", "thread_id": ...} line of codex exec --json."""
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str) \
                and event["thread_id"].strip():
            return event["thread_id"].strip()
    return None


def agy_live_model(target):
    """(--model value, --effort value) for the agy live check: the first google default of the lowest grade that has one
    (C, then B, A, S) in the installed models.json, written the way run.py writes the model argument (gemini-helium-medium).
    Only an entry the registry shows as Google's own model counts (vendor google, no `maker`, no `cli_id`): another maker's
    model served by agy draws on a separate quota and its id is not what the CLI is given, and an entry the registry does not
    describe cannot be told apart from one. None when it cannot be told."""
    try:
        cfg = json.loads((target / ".claude/tagteam/models.json").read_text(encoding="utf-8"))
        registry = cfg["models"]
        ladders = cfg["defaults"]["google"]
        grades = [grade for grade in ("C", "B", "A", "S") if grade in ladders]
        if not all(isinstance(ladders[grade], list) and all(isinstance(entry, str) for entry in ladders[grade])
                   for grade in grades):
            return None  # a malformed ladder, whichever grade it is in: nothing in this file is taken on trust
        for grade in grades:
            for entry in ladders[grade]:
                model, _, effort = entry.rpartition(":")
                info = registry.get(model)
                if not model or not effort or not isinstance(info, dict) or info.get("vendor") != "google" \
                        or "maker" in info or "cli_id" in info:
                    continue
                return cfg["vendors"]["google"].get("model_arg", "{model}").format(model=model, effort=effort), effort
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        pass
    return None


def agy_conversation_id(stdout):
    """The conversation id in agy's JSON output, if it prints one (not known whether it does: the key is guessed)."""
    try:
        data = json.loads(stdout or "")
    except ValueError:
        return None
    for key in ("conversationId", "conversation_id", "cid"):
        if isinstance(data, dict) and isinstance(data.get(key), str) and data[key].strip():
            return data[key].strip()
    return None


def fresh_records(sessions, host, started, before=()):
    """[(file name, record)] of the role records of `host` written after `started`; files in `before` (the listing taken
    before the CLI was launched) never count, however recent their timestamp."""
    out = []
    for f in sorted(sessions.glob("*.json")) if sessions.is_dir() else []:
        if f.name in before:
            continue
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        ts = rec.get("ts") if isinstance(rec, dict) else None
        if isinstance(rec, dict) and rec.get("host") == host and isinstance(ts, (int, float)) and started - 2 <= ts <= time.time() + 2:
            out.append((f.name, rec))
    return out


def live_check(target, host):
    """('ok'|'FAILED'|'unverified', text): run the real CLI once, as a marked worker session, and require that it
    succeeded and that the role record of THAT session exists (a worker, this host, written after the start).
    The session is named by the id we passed (claude --session-id), the one codex exec --json reports in its
    thread.started event, or the one agy prints (unknown whether it does: then the record must be the only new agy
    one); without that the result is unverified, never ok."""
    base = cli_argv(host)
    if not base:
        return "unverified", f"the {host} CLI was not found"
    state = installed_state_dir(target)
    if state is None:
        return "unverified", "state folder not computed"
    sessions = state / "sessions"
    sid = str(uuid.uuid4())
    prompt = "HARNESS ROLE: DELEGATE\n" + LIVE_PROMPT  # the marker makes the record say worker, unlike an ordinary session
    if host == "claude":
        argv = base + ["-p", prompt, "--session-id", sid]
    elif host == "codex":
        argv = base + ["exec", "--json", "-s", "read-only", "--skip-git-repo-check", prompt]
    else:  # accept-edits, not plan: plan mode puts "/plan " before the prompt; no allow rules: nothing is run
        model = agy_live_model(target)
        if not model:
            return "unverified", "no google default model in the installed models.json"
        argv = base + ["-p", prompt, "--model", model[0], "--effort", model[1], "--mode", "accept-edits",
                       "--settings", '{"permissions":{"allow":[]}}', "--output-format", "json"]
    env = {k: v for k, v in os.environ.items() if k != "HARNESS_DELEGATE_RUN"}
    if host != "claude":
        for key in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
            env.pop(key, None)
    if host == "agy":
        env.pop("ANTIGRAVITY_CONVERSATION_ID", None)  # when this check itself runs inside agy
    before = {f.name for f in sessions.glob("*.json")} if sessions.is_dir() else set()
    started = time.time()
    try:
        p = subprocess.run(argv, cwd=str(target), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           env=env, timeout=240)
    except (OSError, subprocess.SubprocessError) as exc:
        return "FAILED", f"could not run {host}: {exc}"
    tail = ((p.stderr or p.stdout or "").strip().splitlines() or [""])[-1][:160]
    if p.returncode != 0:
        if host == "agy" and re.search(r"model.*(not (available|found|supported)|unavailable|unknown|access)", p.stdout + p.stderr, re.I):
            return "unverified", f"this account cannot use {model[0]}. Last output: {tail}"
        return "FAILED", f"{host} exited {p.returncode}. Last output: {tail}"
    if host == "codex":
        sid = codex_thread_id(p.stdout)
        if not sid:
            return "unverified", ("the session id was not found in the codex exec --json output (thread.started event), "
                                  "so no role record can be tied to this run")
    fresh = fresh_records(sessions, host, started, before)
    if host == "agy":
        sid = agy_conversation_id(p.stdout)
        if not sid:
            if len(fresh) > 1:
                return "unverified", f"agy printed no conversation id and {len(fresh)} new agy records appeared in {sessions}"
            if len(fresh) == 1 and fresh[0][1].get("role") == "worker":
                return "ok", f"role record {fresh[0][0]} (the only new agy record; agy printed no conversation id) in {sessions}"
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", sid or "") + ".json"  # role_guard names the record after the session id
    if sid and any(n == name and r.get("role") == "worker" for n, r in fresh):
        return "ok", f"role record {name} written in {sessions}"
    hint = {"codex": "the tagteam hooks did not run; trust them in an interactive codex session (install.py --repair-hooks)",
            "agy": "the tagteam hooks did not run, or the role was not recorded as a worker (check .agents/hooks.json)"
            }.get(host, "the tagteam hooks did not run")
    return "FAILED", f"{host} succeeded but no valid role record of this run appeared in {sessions}: {hint}. Last output: {tail}"


def check(target, source=None, host=None, live=False, plat=None, runner=None):
    source = source or Path(__file__).resolve().parent
    shown = host or "claude"
    print(f"check host={shown}" + ("" if host else " (no --host: claude handler check only)"))
    print("static:")
    errors, warnings, notes = static_checks(target, source, shown)
    for n in notes:
        print(f"  note     {n}")
    for w in warnings:
        print(f"  WARN     {w}")
    for e in errors:
        print(f"  ERROR    {e}")
    print("static: " + ("FAILED" if errors else "ok"))
    failed = bool(errors)

    def show(label, fails, why=None):
        nonlocal failed
        for f in fails:
            print(f"  ERROR    {f}")
        failed |= bool(fails)
        print(f"{label}: " + (f"unverified ({why})" if why else "FAILED" if fails else "ok"))

    agy_entry, agy_why = None, None
    if shown == "agy":
        agy_entry, agy_why = (None, "skipped: static checks failed") if errors else agy_runnable_hooks(target, source)
    # hook handler: fake payloads of the host's own format through the installed role_guard
    for name in CHECK_HOSTS:
        if name != shown:
            print(f"handler ({name}): unverified (run with --host {name})")
        elif name == "claude":
            show("handler (claude)", smoke_test(target))
            show("hook commands (claude)", *hook_command_test(target))
        elif name == "agy":
            show("handler (agy)", *handler_agy(target))
            show("hook commands (agy)", *(hook_command_agy(target, agy_entry) if agy_entry else ([], agy_why)))
        else:
            show("handler (codex)", *handler_codex(target, source))
            commands, why = codex_runnable_hooks(target, source)
            print("  note     Codex command check covers template-matched managed hooks with synthetic events")
            show("hook commands (codex)", *(hook_command_codex(target, commands) if commands else ([], why)))
    if live and shown == "agy" and not agy_entry:  # agy would run whatever the file says
        print(f"live (agy): unverified ({agy_why})")
    elif live and shown == "codex" and codex_guard_path_problem(target):
        print("live (codex): unverified (the guard path is unsafe for a Codex hook command)")
    elif live:
        status, text = live_check(target, shown)
        failed |= status == "FAILED"
        if shown == "codex" and status == "ok":
            text = "UserPromptSubmit role recording only; " + text
        print(f"live ({shown}): {status} ({text})")
    else:
        print(f"live ({shown}): unverified (not requested; --live runs the real {shown} CLI once and costs tokens)")
    if shown == "codex":
        print("live PreToolUse protection (codex): unverified (the live check uses a no-tool prompt)")
    weekly_report(target, plat, runner or run_cmd)  # looked up now, so that a test can replace it
    print("check: " + ("FAILED" if failed else "ok"))
    return 1 if failed else 0


# ---- --schedule / --unschedule: daily model-list check --------------------------------
# Opt-in. One task per machine (not per project) runs the collector copy in <tagteam home>/bin (no LLM); each project that
# wants the check is listed in <tagteam home>/projects.json, and the collector writes that project's proposal file from the
# shared cache. It never edits models.json.

COLLECTOR_REL = ".claude/tagteam/models_collect.py"
PROPOSAL_FILES = ("model-update.json", "model-update.applied", "model-update.log")  # the log: the job's output (macOS launchd, Linux cron)
MARK_FALLBACK = "missed runs will not be re-run"
MACHINE_TASK = "tagteam-models"  # Windows task name; the Linux crontab line ends with "# tagteam-models"
MACHINE_LABEL = "net.tagteam.models"  # macOS launchd label; the plist is ~/Library/LaunchAgents/<label>.plist
BIN_FILES = ("models_collect.py", "state.py")  # the collector copy in <home>/bin: the collector and every module it imports
COLLECTOR_SCHEMA_LINE = re.compile(r"^COLLECTOR_SCHEMA = (\d+)$", re.M)


def decode_output(data):
    """Bytes from a scheduler command -> text. UTF-8 first (a console on code page 65001 makes schtasks answer in UTF-8),
    then the locale's encoding (cp949 and the like), never raising: a lost character must not empty the whole output."""
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode(locale.getpreferredencoding(False) or "utf-8", errors="replace")


def run_cmd(argv, input_text=None):
    """Default command runner: returns (exit code, combined output). Output is read as bytes and decoded by
    decode_output, so a reader thread can never die on an encoding the locale does not expect."""
    try:
        p = subprocess.run(argv, input=None if input_text is None else input_text.encode("utf-8"),
                           capture_output=True, timeout=120)
        return p.returncode, decode_output(p.stdout) + decode_output(p.stderr)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return 127, str(e)


def legacy_task_name(target):
    """The name an older install gave this project's own weekly task (one task per project)."""
    return "tagteam-models-" + hashlib.sha1(str(target).encode("utf-8")).hexdigest()[:8]


def tagteam_home():
    """The per-machine folder: $TAGTEAM_HOME, else ~/.tagteam (the collector has the same two lines)."""
    return Path(os.path.abspath(os.environ.get("TAGTEAM_HOME") or Path.home() / ".tagteam"))


def utc_now():
    return datetime.now(timezone.utc)


def collector_schema(path):
    """COLLECTOR_SCHEMA of a collector file: the number on its exact `COLLECTOR_SCHEMA = n` line, 1 when the file has no
    such line (an older collector), None when the file cannot be read."""
    try:
        found = COLLECTOR_SCHEMA_LINE.search(Path(path).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    return int(found.group(1)) if found else 1


def project_key(path):
    """What two spellings of one project folder have in common: the real path (symlinks and, on macOS, the case of the
    folder name), then the platform's case rule."""
    return os.path.normcase(os.path.realpath(str(path)))


def registry_path(home):
    return Path(home) / "projects.json"


def read_registry(home):
    """(document, None) of projects.json, or (None, reason) when the file cannot be read or is not a schema 1 registry. A
    missing file is an empty registry. Reads only: nothing is moved or rewritten here."""
    path = registry_path(home)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"schema": 1, "projects": []}, None
    except (OSError, ValueError) as exc:  # ValueError: bad JSON or bytes that are not UTF-8
        return None, f"{path} cannot be read ({type(exc).__name__}: {str(exc)[:100]})"
    if (not isinstance(doc, dict) or doc.get("schema") != 1 or not isinstance(doc.get("projects"), list)
            or not all(isinstance(p, dict) and isinstance(p.get("path"), str) for p in doc["projects"])):
        return None, f"{path} is not a project registry of schema 1"
    return doc, None


def write_registry(home, doc):
    replace_file(registry_path(home), (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def set_aside_registry(home):
    """Move an unusable projects.json away (projects.json.corrupt, or with a time stamp when that name is taken: nothing that
    is already there is overwritten). Returns the new name."""
    path = registry_path(home)
    stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
    for suffix in (".corrupt", f".corrupt-{stamp}") + tuple(f".corrupt-{stamp}-{n}" for n in range(2, 50)):
        aside = path.with_name(path.name + suffix)
        if not aside.exists():
            os.replace(path, aside)
            return aside
    raise OSError(f"no free name to set {path} aside")


def registry_has(home, target):
    doc = read_registry(home)[0]
    key = project_key(target)
    return bool(doc) and any(project_key(p["path"]) == key for p in doc["projects"])


def registry_add(home, target, dry=False):
    """Put the project into projects.json (the entry of a registered one, `last` included, stays as it is). True when added.
    An unusable file is set aside first (real runs only; a dry run says it would)."""
    doc, problem = read_registry(home)
    if problem:
        print(f"  note     {problem}; " + ("[dry-run] would set it aside and start a new one" if dry else
                                           f"kept as {set_aside_registry(home).name} and started a new one"))
        doc = {"schema": 1, "projects": []}
    key = project_key(target)
    if any(project_key(p["path"]) == key for p in doc["projects"]):
        return False
    path = str(target).replace("\\", "/") if is_windows() else str(target)
    doc["projects"].append({"path": path, "added": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")})
    if not dry:
        write_registry(home, doc)
    return True


def registry_others(home, target):
    """How many projects other than this one are listed, or None when projects.json cannot be read."""
    doc, problem = read_registry(home)
    if problem:
        return None
    key = project_key(target)
    return sum(project_key(p["path"]) != key for p in doc["projects"])


def registry_remove(home, target, dry=False):
    """Take the project out of projects.json. True when it was listed. Never touches an unusable file."""
    doc, problem = read_registry(home)
    if problem:
        return False
    key = project_key(target)
    keep = [p for p in doc["projects"] if project_key(p["path"]) != key]
    listed = len(keep) != len(doc["projects"])
    if listed and not dry:
        doc["projects"] = keep
        write_registry(home, doc)
    return listed


REGISTRY_LOCK = "registry.lock"
LOCK_WAIT_SECONDS, LOCK_POLL_SECONDS = 300, 5  # a test replaces these


class registry_lock:
    """`with registry_lock(home):` one process at a time changes projects.json, the collector copy and the machine task (the
    collector takes the same lock for its registry writes). An OS advisory lock on the open file <home>/registry.lock:
    fcntl.flock(LOCK_EX | LOCK_NB) on POSIX, msvcrt.locking(LK_NBLCK) on byte 0 on Windows. It is polled every 5 seconds for up
    to 5 minutes and released by the OS when the process ends, so it cannot go stale; the file itself is never deleted.
    Raises OSError when the lock is not free in time (the caller changes nothing). A dry run takes no lock."""

    def __init__(self, home, dry=False):
        self.path, self.dry, self.fd = Path(home) / REGISTRY_LOCK, dry, None

    def _try(self, fd):
        """True when taken, False when another holder has it (only EACCES, EAGAIN/EWOULDBLOCK and EDEADLK mean that, as in
        the collector); any other error, say a file system without locks, is raised at once."""
        try:
            if is_windows():
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK):
                return False
            raise
        return True

    def __enter__(self):
        if self.dry:
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        try:
            while not self._try(fd):
                if time.monotonic() >= deadline:
                    raise OSError(f"{self.path} is held by another process (an install or the weekly job); nothing was changed, "
                                  "try again in a few minutes")
                time.sleep(LOCK_POLL_SECONDS)
        except OSError:
            os.close(fd)
            raise
        self.fd = fd
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            try:
                if is_windows():
                    import msvcrt
                    os.lseek(self.fd, 0, os.SEEK_SET)
                    msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(self.fd)
            self.fd = None
        return False


def sync_bin(target, home, dry=False):
    """Bring <home>/bin (the collector copy the machine task runs) up to this project's collector: only when the copy is
    missing or incomplete, or the project's COLLECTOR_SCHEMA is not lower than the installed collector's (even when the
    copy lacks state.py); an older project never puts back an older collector. state.py is written first, then the
    collector, each atomically, so a run in between sees an old pair or a new pair, never a new collector with no state.
    Prints what it did. True when a complete copy is in place (or would be)."""
    src_dir, bin_dir = target / ".claude/tagteam", Path(home) / "bin"
    missing = [n for n in BIN_FILES if not (src_dir / n).is_file()]
    if missing:
        print(f"error: cannot make the collector copy: {', '.join(missing)} not installed in {src_dir}", file=sys.stderr)
        return False
    mine = collector_schema(src_dir / "models_collect.py")
    theirs = collector_schema(bin_dir / "models_collect.py")  # None: no collector in the copy
    complete = all((bin_dir / n).is_file() for n in BIN_FILES)
    if theirs is not None and mine < theirs:
        print(f"  bin      left alone: the copy in {bin_dir} has collector schema {theirs}, this project's has {mine}")
        if not complete:
            print(f"error: the copy in {bin_dir} is incomplete and newer than this project's collector; update a project "
                  "that has the newer collector", file=sys.stderr)
        return complete
    changed = [n for n in ("state.py", "models_collect.py")
               if not (bin_dir / n).is_file() or (bin_dir / n).read_bytes() != (src_dir / n).read_bytes()]
    for n in changed:
        print(("  [dry-run] would copy " if dry else "  copied ") + f"{src_dir / n} -> {bin_dir / n}")
        if not dry:
            replace_file(bin_dir / n, (src_dir / n).read_bytes())
    if not changed:
        print(f"  bin      {bin_dir} is up to date (collector schema {mine})")
    return True


def remove_bin(home, dry=False):
    """Delete the two collector files of <home>/bin, then the folder when nothing else is in it. A file or folder that is
    not ours stays. True when no file of ours is left; an error is reported, never swallowed."""
    bin_dir, ok = Path(home) / "bin", True
    for n in BIN_FILES:
        f = bin_dir / n
        if f.exists():
            print(("  [dry-run] would delete " if dry else "  deleted ") + str(f))
            if not dry:
                try:
                    f.unlink()
                except OSError as exc:
                    print(f"  error    could not delete {f} ({type(exc).__name__}: {exc})", file=sys.stderr)
                    ok = False
    if ok and bin_dir.is_dir() and not dry:
        try:
            bin_dir.rmdir()
        except OSError:
            print(f"  note     {bin_dir} holds other files and stays")
    return ok


def proposal_belongs_to(proposal, target):
    """Whether a model-update.json is this project's: True when it names this project, False when it names another or cannot
    be read as one (then it is not ours to delete). The file records `project` (forward slashes)."""
    try:
        name = json.loads(proposal.read_text(encoding="utf-8"))["project"]
        return project_key(str(name).replace("/", os.sep)) == project_key(target)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def task_xml(argv, root):
    from xml.sax.saxutils import escape
    cmd, args = escape('"' + argv[0] + '"'), escape(subprocess.list2cmdline(argv[1:]))
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>tagteam: daily model list check</Description></RegistrationInfo>
  <Triggers><CalendarTrigger><StartBoundary>2026-01-05T09:00:00</StartBoundary><Enabled>true</Enabled>
    <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
  </CalendarTrigger></Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable><RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <ExecutionTimeLimit>PT1H</ExecutionTimeLimit><Enabled>true</Enabled></Settings>
  <Actions Context="Author"><Exec><Command>{cmd}</Command><Arguments>{args}</Arguments>
    <WorkingDirectory>{escape(str(root))}</WorkingDirectory></Exec></Actions>
</Task>
"""


def load_installed_state(target):
    """The installed state.py as a module (install.py has no state-folder logic of its own), or None.
    Loaded without writing bytecode, so the project tree gets no __pycache__ from install or --check."""
    keep = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("tagteam_installed_state", target / STATE_REL)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:  # noqa: BLE001 - missing or old install: no state module
        return None
    finally:
        sys.dont_write_bytecode = keep


def installed_state_dir(target):
    mod = load_installed_state(target)
    try:
        return Path(mod.state_dir(str(target))) if mod else None
    except Exception:  # noqa: BLE001 - nothing to clean
        return None


def migrate_state(target):
    """Move an old <git dir>/tagteam state folder to .tagteam/ (install and --update only). Never fails the install."""
    mod = load_installed_state(target)
    if mod is None or not hasattr(mod, "migrate"):
        return
    try:
        lines = mod.migrate(str(target))
    except Exception as exc:  # noqa: BLE001 - StateError: the old folder stays where it is
        print(f"warning: could not move the old state folder ({exc})", file=sys.stderr)
        return
    for line in lines:
        print("  state    " + line)


class CronReadError(Exception):
    pass


def env_runtime(path):
    """x of a '#!/usr/bin/env x' first line (an npm CLI needs node on PATH), else None."""
    try:
        with open(path, "rb") as f:
            first = f.readline(256).decode("utf-8", "replace").strip()
    except OSError:
        return None
    parts = first[2:].split() if first.startswith("#!") else []
    if len(parts) < 2 or os.path.basename(parts[0]) != "env":
        return None
    return next((t for t in parts[1:] if not t.startswith("-") and "=" not in t), None)


def cli_paths(target):
    """The vendor CLIs (claude, codex, agy) as found on PATH now. A launchd or cron job does not get the shell's
    PATH, so the job is given their folders explicitly."""
    names = ["claude", "codex", "agy"]
    try:
        vendors = json.loads((target / ".claude/tagteam/models.json").read_text(encoding="utf-8"))["vendors"]
        names = [v["cli"] for v in vendors.values() if isinstance(v, dict) and v.get("cli")] or names
    except (OSError, ValueError, KeyError, AttributeError):
        pass
    return [p for p in (shutil.which(n) for n in names) if p]


def probe_cli(argv, path):
    """(exit code, first output line) of argv run with only this PATH (and HOME), as a launchd job would, in an
    empty temporary folder (a CLI wrapper may write next to its working directory)."""
    env = {"PATH": path, "HOME": os.environ.get("HOME", "")}
    try:
        with tempfile.TemporaryDirectory() as cwd:
            p = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=30, stdin=subprocess.DEVNULL, cwd=cwd)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)
    return p.returncode, ((p.stdout or p.stderr).strip().splitlines() or [""])[0][:120]


def names_project(tokens, target):
    """Whether an argument list has `--project <this project's folder>` as two whole arguments (a longer path that merely
    starts with it does not count)."""
    tokens = [str(t) for t in tokens]
    return any(a == "--project" and b == str(target) for a, b in zip(tokens, tokens[1:]))


def task_xml_arguments(text):
    """The words of the <Arguments> of a Windows task's XML, after XML-unescaping and splitting as a command line (quotes
    removed). [] when there are none."""
    from xml.sax.saxutils import unescape
    found = re.search(r"<Arguments>(.*?)</Arguments>", text, re.S)
    if not found:
        return []
    line = unescape(found.group(1), {"&quot;": '"', "&apos;": "'"})
    return [w[1:-1] if len(w) > 1 and w[0] == w[-1] == '"' else w for w in shlex.split(line, posix=False)]


QUERY_ERRORS = (CronReadError, OSError, subprocess.SubprocessError, csv.Error, ValueError)  # a scheduler that cannot be asked
CLI_ONLY_SCHEMA = 4
MIN_DAILY_SCHEMA = 3  # the first collector schema with --daily (2 had --weekly and --from-cache)
DAILY_INTERVAL = {"Hour": 9, "Minute": 0}  # macOS StartCalendarInterval: every day at 09:00
CRON_DAILY = "0 9 * * * "  # Linux: every day at 09:00


class Scheduler:
    """The machine's one daily task (name tagteam-models) and the per-project steps around it. `home` is the user's home
    (macOS LaunchAgents), `thome` the tagteam folder (default: tagteam_home()); a test gives both. Only what this installer
    made is ever changed or deleted: the machine task by its fixed name (on Linux also by its command), a per-project task of
    an older install only when its job names this project."""

    def __init__(self, target, plat=None, runner=run_cmd, dry=False, python=None, home=None, uid=None, clis=None, probe=None,
                 thome=None):
        self.target, self.dry, self.runner = target, dry, runner
        self.plat = plat or {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
        self.thome = Path(thome) if thome else tagteam_home()
        self.name, self.label, self.older = MACHINE_TASK, MACHINE_LABEL, False  # older: the per-project task of an older install
        self.argv = [python or sys.executable, str(self.thome / "bin" / BIN_FILES[0]), "--daily"]
        self.clis = clis  # CLI executables; None: look them up when the job is registered
        self.probe = probe or probe_cli  # looked up late: a test replaces probe_cli
        self.uid = uid
        self.agents = Path(home or Path.home()) / "Library/LaunchAgents"
        self.plist = self.agents / f"{self.label}.plist"

    def run(self, argv, input_text=None):
        print("  " + ("[dry-run] " if self.dry else "$ ") + subprocess.list2cmdline(argv))
        return (0, "") if self.dry else self.runner(argv, input_text)

    def _gui(self):
        return "gui/%d" % (self.uid if self.uid is not None else os.getuid())

    def _owns_line(self, line):
        """A crontab line of this task: the marker comment at the end and, for the machine task, our command; for the older
        per-project task, this project's path."""
        line = line.rstrip()
        if not line.endswith("# " + self.name):
            return False
        if self.older:
            try:  # the job as the shell reads it: crontab's \% is a plain %, quoting is removed
                return names_project(shlex.split(line.replace("\\%", "%")), self.target)
            except ValueError:
                return False
        try:
            return self._machine_mode(shlex.split(line.replace("\\%", "%"))) is not None
        except ValueError:
            return False

    def _machine_mode(self, tokens):
        """Mode only when the job names this machine's exact shared collector path."""
        for script, mode in zip(tokens, tokens[1:]):
            if mode in ("--daily", "--weekly") and project_key(script) == project_key(self.argv[1]):
                return mode
        return None

    def _cron(self):
        """Read the user crontab once: (all lines, lines without the ones this task owns)."""
        rc, text = self.runner(["crontab", "-l"])
        if rc != 0:
            if "no crontab" not in text.lower():
                raise CronReadError("cannot read the crontab (crontab -l: %s); nothing was changed" % text.strip()[:200])
            text = ""
        lines = text.splitlines()
        return lines, [ln for ln in lines if not self._owns_line(ln)]

    def _windows_tasks(self):
        """The names of the scheduled tasks in the root folder. Raises CronReadError when the list cannot be had."""
        rc, text = self.runner(["schtasks", "/Query", "/FO", "CSV"])
        if rc != 0:
            raise CronReadError("cannot list the scheduled tasks (schtasks /Query: %s)" % text.strip()[:200])
        try:
            return [row[0].lstrip("\\") for row in csv.reader(text.splitlines()) if row]
        except csv.Error as exc:
            raise CronReadError("cannot read the list of scheduled tasks (%s)" % exc)

    def cli_files(self):
        return self.clis if self.clis is not None else cli_paths(self.target)

    def job_path(self):
        """PATH of a macOS/Linux job: the CLI folders, the folders of the runtime a CLI script asks for with
        '#!/usr/bin/env x' (node), the interpreter's folder, then the system folders. Short and reproducible; the
        shell's whole PATH is not copied."""
        files = self.cli_files()
        runtimes = [shutil.which(r) for r in dict.fromkeys(env_runtime(f) for f in files) if r]
        dirs = [os.path.dirname(f) for f in files] + [os.path.dirname(r) for r in runtimes if r] \
            + [os.path.dirname(self.argv[0])] + SYSTEM_PATH.split(":")
        return ":".join(dict.fromkeys(d for d in dirs if d))

    def is_registered(self):
        """Whether the task is registered now (queries only). Raises CronReadError when that cannot be told: access denied, an
        unreadable crontab. 'Not found' is only what the scheduler plainly says (macOS: exit 113; Windows: the name is
        missing from the task list), never any failure."""
        if self.plat == "windows":
            if self.runner(["schtasks", "/Query", "/TN", self.name])[0] == 0:
                return True
            if self.name in self._windows_tasks():
                raise CronReadError(f"cannot query the task {self.name}, which is in the task list")
            return False
        if self.plat == "macos":
            rc, text = self.runner(["launchctl", "print", f"{self._gui()}/{self.label}"])
            if rc == 0:
                return True
            if rc == 113 or "could not find service" in text.lower():
                return False
            raise CronReadError(f"cannot tell whether {self.label} is loaded (launchctl print: {text.strip()[:200]})")
        old, keep = self._cron()
        return len(keep) != len(old)

    def _verdict(self, tokens, schedule):
        """is_outdated from what a task runs and when: None unless it runs our collector copy (bin/models_collect.py) with
        exactly --daily or --weekly as the next argument; True for --weekly or a weekly schedule; False for --daily on the
        daily schedule; None for any other schedule (a schedule someone changed by hand is left as it is, whatever the flag).
        The time of day is not judged: a daily task moved to another hour by hand counts as current."""
        mode = self._machine_mode(tokens)
        if mode not in ("--daily", "--weekly") or schedule not in ("daily", "weekly"):
            return None
        return mode == "--weekly" or schedule == "weekly"

    def cron_lines(self):
        """The crontab lines of the machine task (an older installer in another project may have added a second one)."""
        old, keep = self._cron()
        return [ln for ln in old if ln not in keep]

    def is_outdated(self):
        """Whether the registered machine task must be registered again: the weekly one of an older install (a weekly
        schedule or the --weekly command) or, on Linux, more than one line of it. Queries only. False when it is the one
        daily task; None when its definition cannot be read or is not one this installer writes (then it is left as it is).
        Raises CronReadError (an unreadable crontab). Call it only when the task is registered."""
        if self.plat == "macos":
            try:
                job = plistlib.loads(self.plist.read_bytes())
            except Exception:  # noqa: BLE001 - missing, truncated (ExpatError), binary garbage: unknown
                return None
            if not isinstance(job, dict):
                return None
            args, interval = job.get("ProgramArguments"), job.get("StartCalendarInterval")
            if not isinstance(args, list) or len(args) != 3 or not isinstance(interval, dict):
                return None
            return self._verdict(args, "daily" if interval == DAILY_INTERVAL else "weekly" if "Weekday" in interval else None)
        if self.plat == "linux":
            mine = self.cron_lines()
            if len(mine) > 1:
                return True
            verdicts = []
            for ln in mine:
                try:  # the job as the shell reads it: crontab's \% is a plain %, quoting is removed
                    words = shlex.split(ln.replace("\\%", "%"))
                except ValueError:
                    return None
                fields = words[:5]
                schedule = ("daily" if fields == ["0", "9", "*", "*", "*"]
                            else "weekly" if len(fields) == 5 and fields[2:4] == ["*", "*"] and fields[4] != "*" else None)
                verdicts.append(self._verdict(words[5:], schedule))
            return verdicts[0] if verdicts else False
        rc, text = self.runner(["schtasks", "/Query", "/TN", self.name, "/XML"])
        if rc != 0:
            return None
        try:
            root = ET.fromstring(text)
        except (ET.ParseError, ValueError):
            return None
        local = lambda el: el.tag.rsplit("}", 1)[-1]  # the task XML has a namespace
        found = {local(el): el for el in root.iter()}
        if "ScheduleByWeek" in found:
            schedule = "weekly"
        elif "ScheduleByDay" in found and (found.get("DaysInterval") is not None and (found["DaysInterval"].text or "").strip() == "1"):
            schedule = "daily"
        else:
            schedule = None
        actions = found.get("Actions")
        if actions is None or len(actions) != 1 or local(actions[0]) != "Exec":
            return None
        arguments = next((el for el in actions[0] if local(el) == "Arguments"), None)
        if arguments is None or not arguments.text:
            return None
        try:
            words = [w[1:-1] if len(w) > 1 and w[0] == w[-1] == '"' else w for w in shlex.split(arguments.text, posix=False)]
        except ValueError:
            return None
        return self._verdict(["<command>"] + words, schedule) if len(words) == 2 else None

    def log_path(self):
        return self.thome / "weekly.log"  # the name of an older install, kept: docs and users look for it

    def schedule(self):
        print(f"task {self.name} ({self.plat}): {subprocess.list2cmdline(self.argv)}")
        if self.plat in ("macos", "linux"):
            path = self.job_path()
            print("  PATH     " + path + (" (linux: cron, unverified)" if self.plat == "linux" else ""))
            for f in self.cli_files():  # the job's PATH must be enough to start each CLI, not only to find it
                if self.dry:  # a preview starts nothing
                    print(f"  cli      [dry-run] would run: {f} --version with that PATH")
                    continue
                rc, line = self.probe([f, "--version"], path)
                print(f"  cli      {os.path.basename(f)} --version with that PATH: " + ("ok" if rc == 0 else f"WARN failed ({rc}): {line}"))
        try:
            rc = getattr(self, "_add_" + self.plat)()
        except CronReadError as e:
            print("error: %s" % e, file=sys.stderr)
            return 1
        except OSError as e:
            print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
            return 1
        print(("would schedule" if self.dry else "scheduled") if rc == 0 else "scheduling FAILED", self.name)
        return int(rc != 0)

    def _add_windows(self):
        xml = task_xml(self.argv, self.thome)
        if self.dry:
            print(xml)
        tmp = None
        try:
            if self.dry:
                shown = os.path.join(tempfile.gettempdir(), self.name + "-<unique>.xml")
            else:  # a name of its own: an existing file of that name is never truncated or deleted
                fd, shown = tempfile.mkstemp(prefix=self.name + "-", suffix=".xml")
                tmp = shown
                with os.fdopen(fd, "wb") as f:
                    f.write(b"\xff\xfe" + xml.encode("utf-16-le"))
            rc, msg = self.run(["schtasks", "/Create", "/TN", self.name, "/XML", shown, "/F"])
        finally:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        if rc != 0:
            print(f"note: /XML registration failed ({msg.strip()[:200]}); using /SC DAILY, {MARK_FALLBACK}")
            rc, _ = self.run(["schtasks", "/Create", "/TN", self.name, "/SC", "DAILY", "/ST", "09:00",
                              "/TR", subprocess.list2cmdline(self.argv), "/F"])
        return rc

    def _add_macos(self):
        job = {"Label": self.label, "ProgramArguments": self.argv,
               "StartCalendarInterval": dict(DAILY_INTERVAL),
               "WorkingDirectory": str(self.thome),
               "EnvironmentVariables": {"PATH": self.job_path()}}  # launchd's own PATH is /usr/bin:/bin:/usr/sbin:/sbin
        log = self.log_path()
        job["StandardOutPath"] = job["StandardErrorPath"] = str(log)  # without these a failing run leaves no trace anywhere
        data = plistlib.dumps(job)
        gui_label = f"{self._gui()}/{self.label}"
        if self.dry:
            print(data.decode("utf-8"))
            return self.run(["launchctl", "bootstrap", self._gui(), str(self.plist)])[0]
        log.parent.mkdir(parents=True, exist_ok=True)  # launchd does not create the folder of its log
        old = self.plist.read_bytes() if self.plist.exists() else None
        # The loaded job goes first, then the plist is written, then loaded. An interruption at any point leaves either the
        # old job loaded with its own plist, or nothing loaded: then the task reads as missing (is_registered), --check warns
        # and the next install or --update registers it. Never a loaded old job beside a new plist that would read as current.
        loaded = self.is_registered()  # only a job that was loaded is loaded again by a rollback
        if loaded and self.run(["launchctl", "bootout", gui_label])[0] != 0 and self.is_registered():
            print(f"error: the loaded job {self.label} could not be stopped; nothing was changed", file=sys.stderr)
            return 1

        def reload_old():  # the old plist is on disk: load its job again when it was loaded before
            if loaded and old is not None and self.run(["launchctl", "bootstrap", self._gui(), str(self.plist)])[0] != 0:
                print(f"WARN the previous job {self.label} could not be loaded again (it is not registered now); "
                      "run install.py --schedule", file=sys.stderr)
        try:
            replace_file(self.plist, data)
        except OSError:
            reload_old()  # replace_file is atomic: the old plist is untouched
            raise
        rc = self.run(["launchctl", "bootstrap", self._gui(), str(self.plist)])[0]
        if rc != 0:  # leave the machine as it was: the old plist and, when it was loaded, its job
            if old is None:
                self.plist.unlink()
            else:
                replace_file(self.plist, old)
                reload_old()
        return rc

    def _add_linux(self):
        # cron's PATH is as short as launchd's and its cwd is the home folder; % is special in crontab, also in a path
        job = "cd %s && PATH=%s %s" % (shlex.quote(str(self.thome)), shlex.quote(self.job_path()), shlex.join(self.argv))
        log = self.log_path()  # without the redirect cron mails the output to a mailbox nobody reads, or drops it
        job += " >> %s 2>&1" % shlex.quote(str(log))
        line = CRON_DAILY + "%s # %s" % (job.replace("%", "\\%"), self.name)
        if self.dry:
            print("  crontab  " + line)
        else:
            log.parent.mkdir(parents=True, exist_ok=True)  # the shell opens the log before the job could create its folder
        # (the crontab is read and replaced in two commands: an edit made in between is lost; crontab offers no lock)
        return self.run(["crontab", "-"], "\n".join(self._cron()[1] + [line]) + "\n")[0]

    # -- the per-project steps: enable (install, --update, --schedule) and unschedule (policy off, --unschedule) --

    def legacy(self):
        """This project's older per-project task, as a Scheduler of its own (same runner, other name and label)."""
        old = copy.copy(self)
        old.name = legacy_task_name(self.target)
        old.label, old.older = "net.tagteam." + old.name, True
        old.plist = self.agents / f"{old.label}.plist"
        return old

    def owned(self):
        """Whether this task exists and is ours to change. The machine task: its fixed name (Linux: also its command; macOS:
        also a plist launchd no longer has loaded). An older per-project task: only when the job itself names this project,
        a name that matches is not enough."""
        if not self.older:
            return self.is_registered() or (self.plat == "macos" and self.plist.exists())
        if self.plat == "linux":
            return self.is_registered()
        if self.plat == "macos":
            try:
                job = plistlib.loads(self.plist.read_bytes())
            except (OSError, ValueError):
                return False  # no plist, or one we cannot read: what it runs is unknown
            return names_project(job.get("ProgramArguments") or [], self.target)
        if not self.is_registered():
            return False
        rc, text = self.runner(["schtasks", "/Query", "/TN", self.name, "/XML"])
        try:
            return rc == 0 and names_project(task_xml_arguments(text), self.target)
        except ValueError:
            return False

    def count_legacy(self):
        """How many per-project tasks of an older install are left on this machine (any project). Raises CronReadError
        when the crontab or the task list cannot be read."""
        if self.plat == "macos":
            return len(list(self.agents.glob("net.tagteam.tagteam-models-*.plist")))
        if self.plat == "linux":
            return sum(re.search(r"# tagteam-models-\S+$", ln.rstrip()) is not None for ln in self._cron()[0])
        return sum(n.startswith("tagteam-models-") for n in self._windows_tasks())

    def remove_legacy(self):
        """Delete this project's older per-project task, when there is one that names this project. 0 when it is gone (or
        never was)."""
        old = self.legacy()
        if not old.owned():
            return 0
        rc = getattr(old, "_del_" + self.plat)()
        print(("  would remove " if self.dry else "  removed " if rc == 0 else "  removal FAILED, still registered: ")
              + f"the per-project task {old.name} (replaced by the machine task {self.name})")
        return int(rc != 0)

    def traces(self):
        """Whether this project has anything the policy `off` must undo: a registry entry or an older per-project task."""
        return registry_has(self.thome, self.target) or self.legacy().owned()

    def enable(self, explicit=False):
        """Policy weekly: collector copy, registry entry, the machine task, then the older per-project task of this project,
        all under registry.lock. The older task goes only after the machine task is there (else the check would stop
        altogether). explicit: --schedule, which registers the machine task again; install and --update register it only when
        it is missing or is the weekly task of an older install. A project whose collector has no --daily (schema below 3) is
        refused, its older task left running."""
        schema = collector_schema(self.target / COLLECTOR_REL)
        if schema is None or schema < MIN_DAILY_SCHEMA:
            print(f"error: this project's collector ({'not installed' if schema is None else f'schema {schema}'}) has no --daily "
                  f"(schema {MIN_DAILY_SCHEMA} or newer); update tagteam in this project first. "
                  "Its older task, if any, was left as it is.", file=sys.stderr)
            return 1
        try:
            with registry_lock(self.thome, self.dry):
                shared = collector_schema(self.thome / "bin" / BIN_FILES[0])
                if schema < CLI_ONLY_SCHEMA and (shared is None or shared < CLI_ONLY_SCHEMA):
                    print("error: update tagteam in this project before scheduling CLI-only collection", file=sys.stderr)
                    return 1
                if not sync_bin(self.target, self.thome, self.dry):
                    return 1
                if registry_add(self.thome, self.target, self.dry):
                    print(("  [dry-run] would list " if self.dry else "  listed ") + f"{self.target} in {registry_path(self.thome)}")
                registered = self.is_registered()
                present = registered or (self.plat == "macos" and self.plist.exists())
                outdated = present and self.is_outdated()
                if present and outdated is None:
                    print(f"warning: the machine task {self.name} could not be verified and was left in place",
                          file=sys.stderr)
                    return 1
                if outdated and not explicit:
                    print(f"  note     the machine task {self.name} runs weekly or twice (an older install); registering it daily")
                if explicit or not registered or outdated:
                    if self.schedule() != 0:
                        return 1
                return self.remove_legacy()
        except QUERY_ERRORS as exc:
            print(f"error: {exc if isinstance(exc, CronReadError) else f'{type(exc).__name__}: {exc}'}", file=sys.stderr)
            return 1

    def remove_task(self):
        """Delete the machine task and the two collector files (not the cache, not other files). 0 when the task is gone or
        never was and the files are gone."""
        if self.owned():
            if self.is_outdated() is None:
                print(f"warning: the machine task {self.name} could not be verified and was left in place",
                      file=sys.stderr)
                return 1
            rc = getattr(self, "_del_" + self.plat)()
            print(("would remove " if self.dry else "removed ") + self.name if rc == 0
                  else "removal FAILED, still registered: " + self.name)
            if rc != 0:
                return 1  # the task still runs the collector copy: it stays
        else:
            print("not registered (nothing to remove): " + self.name)
        return int(not remove_bin(self.thome, self.dry))

    def _delete_proposals(self):
        """Delete this project's proposal files. A model-update.json that names another project (a state folder shared through
        TAGTEAM_STATE_DIR) leaves all of them alone. Raises OSError."""
        state = installed_state_dir(self.target)
        if state is None:
            return
        proposal = state / "model-update.json"
        mine = proposal.exists() and proposal_belongs_to(proposal, self.target)
        if proposal.exists() and not mine:
            print(f"  note     {proposal} does not name this project; the proposal files in {state} were left alone")
            return
        # The two other files name no project. They go with this project's proposal, or when the state folder is this
        # project's own; in a folder shared through TAGTEAM_STATE_DIR with no proposal of this project, they stay.
        own_folder = not os.environ.get("TAGTEAM_STATE_DIR")
        for fn in PROPOSAL_FILES:
            if (state / fn).exists() and (fn == "model-update.json" or mine or own_folder):
                print(("  [dry-run] would delete " if self.dry else "  deleted ") + str(state / fn))
                if not self.dry:
                    (state / fn).unlink()
        if not mine and not own_folder and any((state / fn).exists() for fn in PROPOSAL_FILES):
            print(f"  note     no proposal of this project in the shared state folder {state}; the files there were left alone")

    def unschedule(self, preserve_proposals=False):
        """Policy off or --unschedule, under registry.lock: delete this project's proposal files and its older per-project
        task; when no other project is listed, delete the machine task and the collector copy; last, take the project out of
        projects.json (so a step that failed leaves the project listed and the next run tries again). With a projects.json
        that cannot be read the machine task and the copy stay: other projects may depend on them. 0 unless something that
        should be gone is not."""
        try:
            with registry_lock(self.thome, self.dry):
                if not preserve_proposals:
                    self._delete_proposals()
                if self.remove_legacy():
                    return 1
                others = registry_others(self.thome, self.target)
                if others is None:
                    print(f"  note     {registry_path(self.thome)} cannot be read, so the machine task {self.name} and the collector "
                          "copy stay (other projects may depend on them)", file=sys.stderr)
                elif others == 0:
                    if self.remove_task():
                        return 1
                else:
                    if preserve_proposals and (collector_schema(self.target / COLLECTOR_REL) or 0) >= CLI_ONLY_SCHEMA \
                            and not sync_bin(self.target, self.thome, self.dry):
                        return 1
                    print(f"  {others} other project(s) stay in the daily check; the machine task {self.name} stays")
                if registry_remove(self.thome, self.target, self.dry):
                    print(("  [dry-run] would take " if self.dry else "  took ") + f"{self.target} out of {registry_path(self.thome)}")
                return 0
        except QUERY_ERRORS as exc:
            print(f"error: {exc if isinstance(exc, CronReadError) else f'{type(exc).__name__}: {exc}'}", file=sys.stderr)
            return 1

    def _del_windows(self):
        return self.run(["schtasks", "/Delete", "/TN", self.name, "/F"])[0]

    def _del_macos(self):
        """Success when the job is gone: bootout worked, or launchd confirms the job is not loaded. The plist goes only then."""
        gui_label = f"{self._gui()}/{self.label}"
        rc = self.run(["launchctl", "bootout", gui_label])[0]
        if rc != 0:
            try:
                rc = 0 if not self.is_registered() else rc
            except CronReadError:
                pass  # unknown: still a failure
        if rc == 0 and self.plist.exists() and not self.dry:
            try:
                self.plist.unlink()
            except OSError as exc:
                print(f"  error    could not delete {self.plist} ({type(exc).__name__}: {exc})", file=sys.stderr)
                return 1
        return rc

    def _del_linux(self):
        old, keep = self._cron()
        if len(keep) == len(old):
            return 1
        return self.run(["crontab", "-"], "\n".join(keep) + "\n" if keep else "")[0]


MODEL_CHECK_LINE = re.compile(r"[-*][ \t]*Model[ \t]+list[ \t]+check[ \t]*:[ \t]*(\S+)", re.I)
HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
SKIP_SCHEDULER_ENV = "TAGTEAM_SKIP_SCHEDULER"  # set (to anything): install and --update leave the scheduler alone (CI, tests)


def policy_lines(text):
    """The lines of the `## Project policy` section of an AGENTS.md: from that heading to the next heading of the same or a
    higher level; fenced code blocks (examples, quotations) neither count nor end it."""
    lines, fence, level = [], None, None
    for line in text.splitlines():
        fenced = FENCE.match(line)
        if fence:
            if re.fullmatch(r" {0,3}" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}[ \t]*", line):
                fence = None
            continue
        if fenced:
            fence = fenced.group(1)
            continue
        heading = HEADING.fullmatch(line)
        if heading and level is None and heading.group(1) == "##" and heading.group(2) == "Project policy":
            level = len(heading.group(1))
        elif heading and level is not None and len(heading.group(1)) <= level:
            break
        elif level is not None:
            lines.append(line)
    return lines


def model_check_mode(target):
    """('weekly' or 'off', message or None) from the `Model list check:` line of the Project policy section of the project's
    AGENTS.md. Weekly when the line or the file is missing, the file cannot be read, or the value is not weekly or off."""
    try:
        text = (target / "AGENTS.md").read_text(encoding="utf-8")
    except FileNotFoundError:
        return "weekly", None
    except (OSError, UnicodeDecodeError) as exc:
        return "weekly", f"note: AGENTS.md cannot be read ({type(exc).__name__}); the model list check follows its default, weekly"
    found = next((m for m in (MODEL_CHECK_LINE.match(line.lstrip()) for line in policy_lines(text)) if m), None)
    if not found:
        return "weekly", None
    word = found.group(1).strip("`.,;:()*").lower()
    if word in ("weekly", "off"):
        return word, None
    return "weekly", f"warning: AGENTS.md: unknown Model list check value {found.group(1)[:30]!r} (use weekly or off); using weekly"


def apply_model_check(target, plat, runner):
    """After an install or --update: policy weekly puts this project into the machine's daily check (collector copy, registry,
    machine task when missing, this project's older per-project task removed); policy off takes it out again when it is in.
    Nothing changes when it already is as the policy says. A failure is a warning: the install has succeeded."""
    if os.environ.get(SKIP_SCHEDULER_ENV):
        print(f"note: the daily model-list check was left alone ({SKIP_SCHEDULER_ENV} is set)")
        return
    mode, message = model_check_mode(target)
    if message:
        print(message, file=sys.stderr if message.startswith("warning") else sys.stdout)
    if not (target / COLLECTOR_REL).is_file():
        return
    try:
        sched = Scheduler(target, plat, runner)
        if mode == "weekly" and sched.enable() != 0:
            print("warning: the daily model-list check could not be scheduled; install.py --schedule retries it, "
                  "and `Model list check: off` in AGENTS.md stops these attempts", file=sys.stderr)
        elif mode == "off" and sched.traces() and sched.unschedule(preserve_proposals=True) != 0:
            print(f"warning: removal of the daily model-list check failed; it may still be registered ({sched.name}); "
                  f"check the scheduler by hand, or run install.py {target} --unschedule", file=sys.stderr)
    except QUERY_ERRORS as exc:
        print(f"warning: the daily model-list check was not changed ({type(exc).__name__}: {exc})", file=sys.stderr)


def cache_ages(home):
    """Ages of CLI caches in <home>/cache."""
    now, parts = utc_now(), []
    cache = Path(home) / "cache"
    for path in sorted(cache.glob("cli-*.json")):
        label = path.stem[4:]
        try:
            fetched = datetime.fromisoformat(str(json.loads(path.read_text(encoding="utf-8"))["fetched"]).replace("Z", "+00:00"))
            if fetched.tzinfo is None:
                fetched = fetched.replace(tzinfo=timezone.utc)
            parts.append(f"{label} {max((now - fetched).days, 0)}d")
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError):
            parts.append(f"{label} ?")
    return ", ".join(parts) or "none"


def weekly_report(target, plat, runner):
    """The `weekly check:` lines of --check. Information and WARN only: this never makes the check fail, and it changes nothing
    (the registry is read, never moved)."""
    if os.environ.get(SKIP_SCHEDULER_ENV):
        print(f"weekly check: skipped ({SKIP_SCHEDULER_ENV} is set)")
        return
    sched = Scheduler(target, plat, runner)
    mode = model_check_mode(target)[0]
    warns = []
    transition_verified = True
    try:
        task = sched.is_registered()
        print("weekly check: machine task " + ("registered" if task else "missing"))
        if mode == "weekly" and not task:
            transition_verified = False
            warns.append(f"the machine task {sched.name} is missing (policy is weekly; install.py {target} --schedule registers it)")
        present = task or (sched.plat == "macos" and sched.plist.exists())
        outdated = sched.is_outdated() if present else False
        if outdated is None:
            print("weekly check: machine task schedule unverified")
            transition_verified = False
        elif outdated and sched.plat == "linux" and len(sched.cron_lines()) > 1:
            warns.append(f"the crontab has {len(sched.cron_lines())} lines of the machine task {sched.name} (an older installer "
                         f"added one); install.py {target} --update keeps one daily line")
        elif outdated:
            warns.append(f"the machine task {sched.name} still runs weekly (an older install; install.py {target} --update or "
                         "--schedule registers it daily)")
    except QUERY_ERRORS as exc:
        transition_verified = False
        task = None
        print(f"weekly check: machine task unverified ({exc})")
    doc, problem = read_registry(sched.thome)
    if problem:
        transition_verified = False
        print("weekly check: this project unverified (the registry cannot be read)")
        warns.append(f"{problem}; the next install, --update or --schedule sets it aside and starts a new one")
    else:
        listed = any(project_key(p["path"]) == project_key(target) for p in doc["projects"])
        print("weekly check: this project " + ("registered" if listed else "not registered"))
        if mode == "weekly" and not listed:
            transition_verified = False
            warns.append(f"this project is not in {registry_path(sched.thome)} (policy is weekly; install.py {target} --schedule adds it)")
    print("weekly check: cache " + cache_ages(sched.thome))
    installed = collector_schema(target / COLLECTOR_REL)
    shared = collector_schema(sched.thome / "bin" / BIN_FILES[0])
    if installed is not None and installed < CLI_ONLY_SCHEMA:
        warns.append(f"project collector schema {installed} predates CLI-only collection (schema {CLI_ONLY_SCHEMA})")
        transition_verified = False
    if task and (shared is None or shared < CLI_ONLY_SCHEMA or not (sched.thome / "bin/state.py").is_file()):
        warns.append(f"shared collector is old, missing or incomplete in {sched.thome / 'bin'}")
        transition_verified = False
    if sched.plat == "linux":
        try:
            unknown = [line for line in sched._cron()[0]
                       if "models_collect.py" in line and not sched._owns_line(line)
                       and not re.search(r"# tagteam-models-\S+$", line.rstrip())]
            if unknown:
                warns.append(f"{len(unknown)} additional collector job(s) found in the crontab; ownership unverified")
                transition_verified = False
        except QUERY_ERRORS:
            transition_verified = False
    try:
        legacy = sched.count_legacy()
        if legacy:
            transition_verified = False
            warns.append(f"{legacy} per-project task(s) left from an older install (removed when each project is updated)")
    except QUERY_ERRORS as exc:
        transition_verified = False
        print(f"weekly check: per-project tasks of an older install unverified ({exc})")
    if installed is not None:
        status = "verified for recognized tasks" if transition_verified else "pending or unverified"
        print("weekly check: CLI-only transition " + status)
    for w in warns:
        print("WARN weekly check: " + w)


def main(argv=None, runner=None, plat=None):
    ap = argparse.ArgumentParser(description="Install, update or check tagteam in a project.")
    ap.add_argument("target")
    ap.add_argument("--update", action="store_true", help="re-apply files, preserving local content")
    ap.add_argument("--check", action="store_true", help="check environment, files, state folder and hook handling")
    ap.add_argument("--host", choices=CHECK_HOSTS, help="with --check: the host to check (default: claude)")
    ap.add_argument("--live", action="store_true", help="with --check: also run the real CLI once (costs tokens)")
    ap.add_argument("--repair-hooks", action="store_true",
                    help="bring the tagteam entries of .codex/hooks.json back to the template (preview; --yes writes)")
    ap.add_argument("--schedule", action="store_true",
                    help="put this project into the machine's daily model-list check (installs first if needed)")
    ap.add_argument("--unschedule", action="store_true",
                    help="take this project out of the daily check and delete its proposal files (the machine task goes with the last one)")
    ap.add_argument("--dry-run", action="store_true", help="with --schedule/--unschedule: print, change nothing")
    ap.add_argument("--source", default=str(Path(__file__).resolve().parent))
    ap.add_argument("--yes", action="store_true", help="with --repair-hooks: write (the installer asks nothing)")
    ap.add_argument("--vcs", choices=VCS, help="install or update: the project's version control (default: the recorded "
                                               "one, else detected)")
    a = ap.parse_args(argv)
    if a.vcs and (a.check or a.repair_hooks or a.unschedule or a.dry_run):
        ap.error("--vcs needs an install or --update")
    if a.dry_run and not (a.schedule or a.unschedule):
        ap.error("--dry-run needs --schedule or --unschedule")
    if a.schedule and a.unschedule:
        ap.error("--schedule and --unschedule exclude each other")
    if (a.host or a.live) and not a.check:
        ap.error("--host and --live need --check")
    if a.repair_hooks and (a.check or a.schedule or a.unschedule or a.update):
        ap.error("--repair-hooks stands alone (add --yes to write)")
    target, source = Path(a.target).resolve(), Path(a.source).resolve()
    runner = runner or run_cmd  # looked up now, so that a test can replace it
    sched = Scheduler(target, plat, runner, a.dry_run)
    if a.check:
        return check(target, source, a.host, a.live, plat, runner)
    if a.repair_hooks:
        return repair_hooks(target, source, a.yes)
    if a.unschedule:
        return sched.unschedule()
    if not (source / "harness").is_dir():
        print(f"error: no harness/ directory under source {source}", file=sys.stderr)
        return 1
    installed = not (a.schedule and not a.update and not a.vcs and (target / COLLECTOR_REL).is_file()) and not a.dry_run
    if installed:
        made = [d for d in (target, *target.parents) if not os.path.lexists(d)]  # the folders this run creates
        target.mkdir(parents=True, exist_ok=True)  # detection and the git lookups of the planning step need the folder
        try:
            rep = install(target, source, a.vcs)
        except ClaudeSettingsError as exc:
            for d in made:  # a stop before the first write leaves no folder behind; a non-empty one stays
                try:
                    d.rmdir()
                except OSError:
                    break
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(("Updated" if a.update else "Installed") + f" tagteam in {target}")
        rep.print()
        migrate_state(target)
        ensure_available(target)
    if installed and not a.schedule:
        apply_model_check(target, plat, runner)
    if a.schedule:
        if not a.dry_run and not (target / COLLECTOR_REL).is_file():
            print(f"error: {COLLECTOR_REL} is not installed; cannot schedule", file=sys.stderr)
            return 1
        return sched.enable(explicit=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
