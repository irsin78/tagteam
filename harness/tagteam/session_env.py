#!/usr/bin/env python3
"""Trim duplicated lines from Claude Code's session env files.

Claude Code gives a SessionStart hook a file, <config>/session-env/<session id>/*.sh, whose lines it runs before each
Bash command. A hook that appends the same `export` lines at every start makes the file grow until Claude Code on
Windows refuses Bash commands (file size and command length count together). role_guard.py calls trim_session at
SessionStart and at each prompt (Claude only).

A file is rewritten only when every line is provably one `export NAME=<literal>`; then the last value per name stays.
Any doubt leaves the file as it is. Messages never hold a variable name or a value. The result is the same for a shell
that plainly sources the file; shell state that others set up before that (a readonly or integer variable of the same
name, an ERR trap) is not covered.

The link and identity checks guard against accidents, not against another process of the same user that swaps folders or
files while this runs: such a process can write the env files itself. Data attached to the file (NTFS streams, extended
attributes) is not carried over.
"""
import os
import re
import stat

import state  # same folder

LIMIT = 4096  # bytes; a file up to this size is never read or changed
MAX_BYTES = 1024 * 1024  # a larger file is not read: the hook has a timeout
MAX_FILES = 32  # *.sh files read per call, the first by name; listing the folder itself is not bounded
SESSION_ID = re.compile(r"[A-Za-z0-9_-]+")
# The form of the names Claude Code was seen to use for SessionStart hooks (sessionstart-hook-4.sh). Any other name is not printed: the host shows the message to
# the model, and someone else chose that text.
OWN_NAME = re.compile(r"sessionstart-hook-[0-9]{1,6}\.sh")
# One shell word made of '...', "..." and plain characters. No $ or backtick anywhere (also not inside '...': deliberately
# conservative), no backslash outside '...', and no ~, glob, brace, operator or blank outside quotes. Control characters
# are refused everywhere. The three alternatives start with different bytes, so matching takes linear time.
LINE = re.compile(rb"""export ([A-Za-z_][A-Za-z0-9_]*)=(?:'[^'$`\x00-\x1f\x7f]*'|"[^"$`\\!\x00-\x1f\x7f]*"|[A-Za-z0-9_./:@%+,=-])*""")
REOPEN = ("if Bash commands are still refused, close this session and reopen it (claude --resume): "
          "Claude Code was seen to keep the content it had already read")


def config_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def trim_text(data):
    """(new bytes, number of dropped lines, None), or (None, 0, reason) when the content is not provably literal. Kept
    lines are the original bytes, in the order of each name's last occurrence. A blank line or a comment is a reason
    too: the writers this is for produce neither."""
    if b"\0" in data or b"\r" in data:
        return None, 0, "NUL or CR byte"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return None, 0, "not UTF-8"
    if not data.endswith(b"\n"):  # maybe a write that is still going on
        return None, 0, "no newline at the end"
    lines = data[:-1].split(b"\n")  # not splitlines(): the shell ends a line at LF only
    last = {}
    for line in lines:
        m = LINE.fullmatch(line)
        if not m:
            return None, 0, "a line is not a plain one-line export of a literal"
        last.pop(m.group(1), None)
        last[m.group(1)] = line
    return b"".join(line + b"\n" for line in last.values()), len(lines) - len(last), None


def _is_link(st):
    """A symlink, or on Windows any reparse point (a junction's mode says plain folder)."""
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


def _identity(st):
    return st.st_ino, st.st_nlink, st.st_size, st.st_mtime_ns


def _unchanged(path, before):
    now = os.lstat(path)
    return stat.S_ISREG(now.st_mode) and not _is_link(now) and _identity(now) == _identity(before)


def _replace(path, before, data):
    """Put data in place of the file that `before` describes. False when the file changed meanwhile or the new file would
    get another group. Windows ACLs, and POSIX ACLs set on the file itself, are not copied: the new file gets the ones it
    inherits from the folder, like the file Claude Code creates."""
    # The name ends in hex digits, never in .sh: a half-written or left-over temporary file must not be sourced.
    fd, tmp = state.create_exclusive(os.path.dirname(path), ".tagteam-env-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if os.stat(tmp).st_gid != before.st_gid:  # always 0 on Windows
            return False
        os.chmod(tmp, stat.S_IMODE(before.st_mode))
        if not _unchanged(path, before):
            return False
        # A line appended between the check above and this replace is lost; on POSIX so is one that a writer adds later
        # through a handle it opened before the replace (it writes to the unlinked file). No portable call closes that window.
        os.replace(tmp, path)
        return True
    finally:
        try:
            os.remove(tmp)
        except OSError:  # renamed into place
            pass


def _trim_file(path, warn):
    """The message for one file, or None."""
    before = os.lstat(path)
    if _is_link(before) or not stat.S_ISREG(before.st_mode) or not LIMIT < before.st_size <= MAX_BYTES:
        return None
    if before.st_nlink != 1:  # a hard link: the replace would part it from its other names
        return None
    with open(path, "rb") as f:
        if _identity(os.fstat(f.fileno())) != _identity(before):
            return None
        data = f.read(MAX_BYTES + 1)
    if len(data) != before.st_size:  # it is being written right now
        return None
    new, dropped, reason = trim_text(data)
    if reason:
        if not warn:
            return None
        name = os.path.basename(path)
        what = "session env file " + name if OWN_NAME.fullmatch(name) else "a session env file"
        return ("tagteam: warning: %s has %d bytes and was not trimmed (%s); on Windows Claude Code refuses Bash commands "
                "when such a file is too large" % (what, len(data), reason))
    if not dropped:
        return None
    # A read-only file stays (Windows would refuse the replace, POSIX would not), and so does another user's file: the
    # replacement would belong to this user.
    if not before.st_mode & stat.S_IWUSR or (hasattr(os, "geteuid") and before.st_uid != os.geteuid()):
        return None
    if not _replace(path, before, new):
        return None
    return ("tagteam: session env file trimmed %d -> %d bytes (%d duplicate line%s); %s"
            % (len(data), len(new), dropped, "" if dropped == 1 else "s", REOPEN))


def trim_session(session_id, warn=False):
    """Trim the env files of one session and return the messages. `warn` adds one for each file over LIMIT whose content
    cannot be trimmed safely. A file or folder that cannot be used is skipped."""
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        return []
    root = os.path.join(config_dir(), "session-env")  # the config folder may be a link: people link ~/.claude
    folder = os.path.join(root, session_id)
    try:
        for part in (root, folder):
            st = os.lstat(part)
            if _is_link(st) or not stat.S_ISDIR(st.st_mode):
                return []
        names = sorted(n for n in os.listdir(folder) if n.endswith(".sh"))[:MAX_FILES]
    except OSError:
        return []
    messages = []
    for name in names:
        try:
            message = _trim_file(os.path.join(folder, name), warn)
        except OSError:
            continue
        if message:
            messages.append(message)
    return messages
