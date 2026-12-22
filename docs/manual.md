# tagteam manual

How to install, run and maintain the harness. Why it is built this way: [design.md](design.md). The rules the agents follow,
and the term table (orchestrator, worker, router, launcher, session pool, ...): [AGENTS.md.template](../AGENTS.md.template).
Terms are defined only there.

Paths: `install.py`, `harness/...` and `docs/...` are in the cloned repository. `.claude/...`, `.codex/...` and `AGENTS.md`
are in the project you installed into. Commands are written `python3`; on Windows use `python`.

## What is where

| Section | Answers |
|---|---|
| [1. Install and update](#1-install-and-update) | What is overwritten? What else does the installer do? 1.1 is it working? 1.2 Codex hook trust, repair after a move; 1.3 agy hooks and their recovery; 1.4 updating with the skill |
| [2. Where things live](#2-where-things-live) | Which file holds what; which are committed; the state folder |
| [3. Running a mission](#3-running-a-mission) | How a mission runs; when sessions open and what to do if the host refuses (3.1); worker definitions (3.2); Codex and agy as orchestrators (3.3–3.4); handoff and PC common memory (3.5–3.6) |
| [4. Verification and review](#4-verification-and-review) | Who reviews; how a review is made read-only |
| [5. The router](#5-the-router) | How a model is chosen (5.1); grades; pin or hide a model (5.2); mark a quota exhausted (5.3) |
| [6. The role hook](#6-the-role-hook) | What the hook does; fix a wrong session role |
| [7. The launcher](#7-the-launcher) | Run a worker on another vendor; read-only limits; git check; exit codes |
| [8. Keeping the model list current](#8-keeping-the-model-list-current) | CLI diagnostics, manual emergency updates (8.1), scheduling (8.2) and the machine cache (8.3) |
| [9. When something goes wrong](#9-when-something-goes-wrong) | What a message means; recover from a broken hook (9.1) |
| [10. Model-compensation rules](#10-model-compensation-rules) | List the rules that exist for one model's mistake |
| [11. Developing the harness](#11-developing-the-harness) | Tests; uninstall |

## 1. Install and update

    python3 install.py <project dir> [--update] [--vcs git|perforce|none] [--yes] [--source DIR]
    python3 install.py <project dir> --check [--host claude|codex|agy] [--live]
    python3 install.py <project dir> --repair-hooks [--yes]
    python3 install.py <project dir> --schedule | --unschedule [--dry-run]

Supported CLIs (each optional except that you need one orchestrator):

| CLI | Orchestrator (host) | Worker | Notes |
|---|---|---|---|
| Claude Code (`claude`) | yes | native subagent or session, or launcher | the session pool needs the session tool of the Claude Code desktop app; without it, subagents and the launcher still work |
| Codex CLI (`codex`) | yes (section 3.3) | native subagent, or launcher | |
| Antigravity CLI (`agy`, Gemini models) | yes, interactive only, with the built-in Orchestrator model (section 3.4) | launcher only | headless `agy -p` is a worker, not an orchestrator |

**Warning: install and update overwrite harness-owned files, in a plain run as well.** Customizations in the files marked
"overwritten" below are lost. In an existing `.claude/settings.json` only tagteam's own hook handlers are replaced
(next paragraph). Commit or back up the project first. Put per-machine changes in `.claude/tagteam/models.local.json` (section 5.2);
edit `models.json` only in a copy of the repository you maintain yourself.

A plain run creates the project folder if needed, copies the files and prints one line per file as `created`, `updated` or
`kept`. `--update` runs the same copy (only the wording changes). The installer asks no questions. `--source DIR`
installs from another copy of the repository.

**Version control (`--vcs`).** The rules and the `cycle` skill come in wording for one of three tools: `git`, `perforce`
or `none`. The order is: `--vcs`; else the tool recorded in `.claude/tagteam/install.json` (`"vcs"`); else detection.
Only detection can stop the install. A git work tree never contacts the Perforce server: it is `git`, or both tools
when a `P4CONFIG` file lies in the folder or above it, and then the installer stops and asks for `--vcs`. Outside git,
a `P4CONFIG` file makes it `perforce`; without one, the server is asked only when `p4` is installed and a `P4PORT` is
set, and its answer that the folder is inside the client root makes it `perforce` (a server that cannot answer stops
the install the same way); anything else is `none`. The wording goes into
two slots of `AGENTS.md` (section 3, item 4 and section 5) and into `cycle/vcs.md` in both skill folders; the other
tools' wording is not installed. `--update --vcs <tool>` switches it. For `perforce` the machine-local files are listed in
`.p4ignore` instead of `.gitignore`. The role guard blocks a worker's `p4 submit`, `p4 shelve` and `p4 obliterate` for
every tool. The Perforce commands in `vcs.md` and the detection through `p4` have not been verified against a real
server. `--check` warns when the recorded tool no longer matches the folder.

| Source | Goes to | On update |
|---|---|---|
| `harness/claude/settings.json` | `.claude/settings.json` | tagteam's own hook handlers are replaced; your other hooks and keys stay; `subagentPromptCacheTtl` is set only when missing (a different value of yours is kept and reported) |
| `harness/claude/agents` | `.claude/agents` | overwritten |
| `harness/skills` | `.claude/skills` and `.agents/skills` | overwritten (Codex reads `.agents/skills`) |
| `harness/tagteam/*` (not `tests/`) | `.claude/tagteam/` | overwritten, `models.json` included; files with `.local.` in the name are not copied (the example file only seeds `models.local.json`) |
| `harness/codex/hooks.json` | `.codex/hooks.json` | written once, then kept; the installer adds an ignore rule for it; a file git tracks is never written, untracked or backed up (section 1.2) |
| `harness/codex/agents` | `.codex/agents` | overwritten |
| `harness/agy/hooks.json` | `.agents/hooks.json` | only the `tagteam` key is written, with this machine's interpreter and the absolute guard path; rewritten on every install and `--update` (section 1.3) |
| `harness/vcs/<tool>/` | the slots of `AGENTS.md`; `cycle/vcs.md` in `.claude/skills` and `.agents/skills` | overwritten, only the recorded tool's wording (`--vcs`, below) |
| `AGENTS.md.template` | `AGENTS.md` | the part above the `## Project policy` heading is replaced; that heading and everything below it is kept (marker rule below) |
| `CLAUDE.md.template` | `CLAUDE.md` | created, or the line `@AGENTS.md` is appended if missing |

Also kept as they are: `models.local.json`, the project-owned `models.override.json`, the machine-local `.codex/hooks.json`, and every key of
`.agents/hooks.json` except `tagteam`.

**Your hooks in `.claude/settings.json`.** Install and `--update` take out only the handlers whose command is a call of
`.claude/tagteam/role_guard.py` (as the template and earlier templates write it, also in an event the template no longer uses
or inside a group shared with your hooks), and put the template's groups back where the first group they emptied was, or
at the end of the event when no whole group was emptied. Your
other handlers, groups, events and keys keep their content and order, and a handler that only mentions the guard is yours.
A second `--update` changes nothing. When the file changes, the original is copied byte for byte to
`.tagteam/backups/settings.json.<UTC time>` first (next to the file when the state folder cannot be used) and the path
is printed; backups are never deleted, remove old ones yourself. If other hooks run on an event tagteam uses, the installer lists
them (event, file, kind, matcher, program name; never the full command) in a `note:` and does not judge them. Claude Code runs
hooks of one event in parallel and a deny wins, and tagteam's guard only denies, so your hooks cannot allow what it denies.
Limit: a hook of yours that rewrites tool input (`updatedInput`) is checked by tagteam on the input before the rewrite
(not confirmed against Claude Code). Settings in `.claude/settings.local.json` are read for the note and never changed.

The installer stops with exit code 1 and writes **no file at all** when `.claude/settings.json` cannot be read, is not valid
JSON, is not an object, has `hooks` that is not an object, an event that is not a list, a group or handler that is not an
object, is nested too deeply, is read-only, or is a link (symlink or junction) or has several hard links (a replacement would
turn it into a plain file or cut the link): the message names the reason and ends `nothing was written`. Fix the file, or
make it a plain file, and run again. `.claude/tagteam/install.json` and `install.local.json` are refused the same way when
they are links.

**The `AGENTS.md` marker rule.** The installer looks for the exact text `## Project policy`. Present: that line and
everything below it is kept, everything above is replaced by the template. Absent: the whole old file is kept, unchanged,
under a new `## Project policy` heading after the template body (`kept (moved under Project policy)`). Either way, review
`AGENTS.md` afterwards and move your rules where you want them; commit or copy the old file first.

Other things the installer does:

| What | Behaviour |
|---|---|
| `models.local.json` | If missing, copied from `models.local.json.example` (no plans in it). Plans are an optional override you write yourself (section 5.2); without one, a vendor is usable when its CLI is present and its `available` list is not empty, and agy's plan is inferred from that list (section 5.1). |
| Available models | If a vendor with a plan other than `none` has no `available` list, or the Claude list names a model that `models.json` no longer registers (an update to a newer Claude version), runs `models_collect.py --write-available` once. The collector uses the machine-wide CLI cache and fetches stale or missing lists (section 8.3). A failure prints a warning and the install continues. |
| Legacy benchmark file and skill | Once the new router is installed, an update removes the target project's `.claude/tagteam/bench.local.json` and reports cleanup failures. The existing machine-wide `cache/aa.json` is preserved. Update cleans up installed copies of the retired `model-update` skill that it can verify as tagteam-owned, and reports the paths of custom or unverified copies it preserves. |
| install record | Writes `.claude/tagteam/install.json` (committed: the template's `commit`, exact `tag` or null, `describe`, `dirty`) and `.claude/tagteam/install.local.json` (git-ignored: `checkout`, the folder that holds `install.py`; relative to the project when the checkout lies inside it, else an absolute path with `/`). The remote URL is never recorded. A template that is not a git checkout records a null commit and a warning. Installing a different commit that is known not to descend from the recorded one, or from a checkout with uncommitted changes, prints a warning and continues; reinstalling the recorded commit does not. |
| `.gitignore` | Adds `.claude/tagteam/models.local.json`, `.claude/tagteam/bench.local.json`, `.claude/tagteam/install.local.json`, `.codex/hooks.json`, `.agents/hooks.json` and `.tagteam/`. For `--vcs perforce` the same lines go to `.p4ignore` and no `.gitignore` is written. Whether Perforce reads `.p4ignore` without `P4IGNORE` set depends on the client and server version; `p4 ignores -v` shows the rules in effect, and `P4IGNORE` names the file when it is not read. |
| Line endings | A file whose content differs from the new one only in `\r\n` versus `\n` (a clone with `core.autocrlf=true`) is reported `kept` and not rewritten, so `--update` makes no change that git shows. Only valid UTF-8 text without a NUL byte is compared this way; any other file is compared exactly. |
| State folder | Moves records of an old `<git common dir>/tagteam/` into `.tagteam/` once (section 2). |
| Weekly check | On by default. The line `Model list check: weekly\|off` in `## Project policy` of `AGENTS.md` decides (a missing line means `weekly`); install and `--update` apply it. `weekly` (the word predates the daily job) puts the project into the machine's check: it updates the collector copy in `~/.tagteam/bin/`, lists the project in `~/.tagteam/projects.json`, registers the machine's one daily task when it is missing or still weekly, and removes this project's own task from an older install. `off` takes the project out again (section 8.2). |

### 1.1 Check

    python3 install.py <project dir> --check [--host claude|codex|agy] [--live]

Needs a finished install. `--host` (default `claude`) picks the host to check. What was not run is reported `unverified`;
a failure ends with `check: FAILED` (exit code 1), otherwise `check: ok`.

- **static**: the tools on PATH (a missing CLI is a warning), the tagteam hook handlers of `.claude/settings.json` against the
  template (a missing or changed handler is an error; a duplicate, a handler of an event the template no longer uses or one
  sharing a group with your hooks is a warning; the fix is `--update`), the install record (a missing record or an
  `install.py`-less checkout path is a warning, an unusable `install.json` an error) and one note
  `installed <version> / checkout <version>[ (N commits newer)]`, the interpreter the host's hooks call (`python3` or `python`
  for Claude; `python3`, on Windows `python`, for Codex; a missing one is an error, one found only through your shell
  PATH a warning), the installed files, the state folder (path, `.gitignore`, an old folder left over), and for Codex the
  drift of `.codex/hooks.json` and three warnings about your own Codex setup (section 1.2). Your Codex files are only read.
- **handler**: fake payloads in the host's own format through the installed `role_guard.py`.
  Claude: `start_session` without model (denied), a worker `git commit` (denied), a worker `git status` (allowed); it also
  runs **hook commands**: each tagteam command of `.claude/settings.json`, exactly as written, in the shell Claude Code uses
  (`sh`; Git Bash on Windows) with your PATH, from the project folder, within the hook's timeout. A command that finds no
  Python, or does not answer in time, is a failure: the guard would be off without a word. The session start and prompt commands
  must also trim a session env file full of duplicates (section 6), in a temporary `CLAUDE_CONFIG_DIR`.
  Codex: `spawn_agent` by a worker, without model and effort, or with them for a custom agent; a subagent `git commit`; a
  worker `apply_patch` on `AGENTS.md` (all denied); `git status` and a plain custom-agent spawn (allowed).
  agy: fake agy payloads through the installed guard, each of which must answer one JSON object with exit 0: a worker's
  `git commit` and `invoke_subagent` (`deny`), a worker's `git status` and the orchestrator's `invoke_subagent` (`ask`), a
  broken payload (`ask`), SessionStart (an object), the first model call of an orchestrator (`{}`), and the first model
  call without user input (`{}`, and a worker record is written). It uses a temporary state folder.
- **hook commands**: for Codex, the installed `.codex/hooks.json` commands that match the managed template run as written
  from the project folder, with synthetic events and a temporary state folder. The check verifies startup output,
  the first prompt's worker record, a denied and an allowed tool call, and the subagent model record. It reports
  `unverified` when it cannot reproduce the command shell or establish a match to the installed definitions.
  For agy, the PreToolUse commands of `.agents/hooks.json` run exactly as written, the way agy runs them
  (`cmd /c` on Windows, `sh -c` elsewhere), from the folder `.agents`, within each hook's own timeout. A worker's `git commit`
  must be denied and `git status` must get `ask`; a bad quote, a wrong guard path, a missing interpreter or an answer that
  comes too late is a failure.
- **weekly check**: information only, it never fails the check. `weekly check: machine task registered|missing`,
  `weekly check: this project registered|not registered`, `weekly check: cache claude 0d, google 0d, aa 2d` (the age of
  each cache file, or `none`), and `WARN weekly check: <n> per-project task(s) left from an older install (removed when each
  project is updated)`, and `WARN weekly check: the machine task tagteam-models still runs weekly` (an older install; `--update` or
  `--schedule` registers it daily). With policy `weekly`, a missing machine task or a project that is not registered is a WARN too.
  What the scheduler or the registry could not tell is printed `unverified`; the check reads and changes nothing there.
- **live** (`--live`, uses tokens): runs the real CLI once as a marked worker and requires a valid role record. On Codex
  run it after trusting the hooks (section 1.2). The no-tool prompt checks live `UserPromptSubmit` role recording.
  Live `PreToolUse` protection is reported separately as `unverified`. On agy it starts `agy -p` with the
  first google default of the lowest grade that has one in `models.json` (another maker's model served by agy is skipped), mode `accept-edits`, an empty allow list and no host variables, and
  looks for a role record written after the start. If agy prints a conversation id the record named by it must say
  `worker` with host `agy`; if not, exactly one new agy record, a worker, counts as ok, and several new records leave the
  result `unverified`. An account that cannot use that model also gives `unverified`, not a failure.

`--check` cannot see whether Codex trusts the hooks (section 1.2). For agy the static part reads `.agents/hooks.json`: the
interpreter on PATH, the `tagteam` key equal to the template's (after the paths are filled in), the guard files present,
and the file git-ignored (not ignored: a warning; tracked: an error). `--check --host agy` prints `live (agy): unverified`
unless `--live` is given.

### 1.4 Updating tagteam

An installed project records where it came from, and the skill `tagteam-update` updates it from that checkout. It runs only
when you ask for it (Claude Code: `/tagteam-update`; Codex and agy: ask in words), never in a worker and never by itself.

1. It stops if a worker is running: `run.py --running` (section 7) must exit 0, and the orchestrator asks you once whether
   another session works in the project or the checkout (sessions and subagents leave no file to look at).
2. It stops unless the harness paths of the project (`.claude`, `.codex`, `.agents`, `AGENTS.md`, `CLAUDE.md`, `.gitignore`), the index and the
   checkout are clean.
3. It fetches the checkout, shows the commits and changed files between the installed commit and the upstream branch, and
   moves the checkout by fast-forward only; a checkout with local commits or a diverged branch stops it. No tag is used.
4. It runs `install.py <project> --update --yes` and then `--check` for every host the project uses. Any error stops it with nothing
   committed (the output names the backups; section 9).
5. It commits only the files the installer wrote (plus the submodule pointer if the checkout is a submodule of the project),
   by explicit path, as `tagteam: update to <version>`, with the WARN lines of the check in the message. Push mode in `## Project policy` decides
   whether it pushes (`solo`) or asks (`team`).

That commit needs no review when every checked host passes without `unverified` handler or hook-command lines
(exact rule: AGENTS.md section 4); otherwise it is reviewed as usual. A new session picks up the updated harness; the session
that ran the update keeps the old text. Nothing updates by itself: the session-start line `tagteam update available (...)`
only tells the orchestrator that the checkout, as it is on this machine, has commits the project lacks (no network is used,
so commits that exist only on the remote are not seen).

A project installed before the install record existed has no record and no skill. Update it once by hand from the checkout,
with `python3 <checkout>/install.py <project dir> --update`; that run already keeps your own hooks (section 1) and writes
the record, and later updates can use the skill.

### 1.2 Moving a project

Codex ties its trust of a hook to the hook definition and the guard path, and **skips a new or changed entry without any
message**. After `install.py` (first run), `--update` or `--repair-hooks`, open `codex` in the project and trust the hooks
with `/hooks`; until then the role guard is off there. Two steps, in this order: trust the **project** (the question
codex asks in a new folder, or `codex exec --trust`), then trust the **hooks**; without the first, Codex does not load the
project's `.codex/hooks.json` at all. `.codex/hooks.json` is machine-local: it holds the absolute path of the guard, the
installer adds an ignore rule for it, and the installer never rewrites an existing file.
The Codex hook path may contain spaces and non-ASCII text. If it contains control characters or characters that
can change the quoted command, the installer skips writing the Codex hook file, repair exits before making
a backup, and the Codex check reports the path error.

**On a new machine or a fresh clone:** `python3 install.py <project dir> --update --yes`, then `--check --host <host>` for
each host you use (Codex also needs the two trust steps above: the project, then the hooks).

**What `--check --host codex` warns about.** Use `--check --live` to verify live role recording. Your files under
`$CODEX_HOME` (default `~/.codex`) are read, never written; a file that is missing,
larger than 1 MB, not a regular file or not valid is reported `unverified`, quietly.

- `your Codex rules allow "git commit" (<file>): ...` (also `"git push"`): a `prefix_rule` in `rules/*.rules` that allows
  those commands (decision `allow` or none, a pattern that starts with `git` and names the word or stops at `git`). Codex
  runs such a command outside its sandbox, so a worker's commit is stopped only by the tagteam hooks: keep the project and
  its hooks trusted. The rules are read as Starlark through Python's parser; a file that does not parse is `unverified`.
- `this project is not in Codex's trusted projects (<config>): ...`: `config.toml` has no `[projects.'<path>']` table with
  `trust_level = "trusted"` for exactly this path (Windows ignores case). Whether Codex also trusts a project below a
  trusted parent folder is unverified, so the installer counts only the exact path and merely mentions a trusted parent.
  Codex skips the project's hooks when the project is not trusted. This needs Python 3.11 or newer (`tomllib`); on an older Python, such as the
  3.9 that macOS ships, the answer is `unverified`.
- `.codex/hooks.json is tracked by git; ...`: the file holds this machine's absolute guard path, so it should not be in
  a commit. Untrack it yourself with `git rm --cached .codex/hooks.json` and commit; tagteam never changes your repository.
  While git tracks it, install and `--update` do not write it (a tracked file that was deleted is not recreated; the
  installer says so, and `--check` then reports the missing file as an error, as for any missing file). The same holds when
  git cannot say whether it tracks the file (missing, timed out, unreadable index). `--repair-hooks` with nothing to repair
  says so and exits 0; when it would write, it asks git first and, for a tracked file or an unanswered question, writes
  nothing, makes no backup and exits 1 (the preview still works). The check that an ignore rule really applies (a later
  rule can undo it) exists for `.agents/hooks.json` only; for `.codex/hooks.json` the installer adds the rule.

After moving or copying a project, or in a worktree that received a copy of the file, or when `--check --host codex`
reports drift (an entry missing, or a wrong path):

    python3 install.py <project dir> --repair-hooks          # preview
    python3 install.py <project dir> --repair-hooks --yes    # apply

It touches only the tagteam entries, writes `hooks.json.bak` first when it overwrites an existing file, and prints the
diff. Then trust the hooks again.

### 1.3 agy hooks

agy reads `.agents/hooks.json`; tagteam owns the key `tagteam` in it and nothing else. The file is machine-local: the
guard path in it is absolute and the interpreter is the one of the machine that wrote it (`python` on Windows, else
`python3` when it exists, else `python`). It is git-ignored. agy has no hook trust to confirm, so install and `--update`
rewrite the key every time; after moving the project, run `--update` again.

    python3 install.py <project dir> --update
    python3 install.py <project dir> --check --host agy [--live]

The install report shows `.agents/hooks.json` as `created`, `updated` or `kept`. The installer **writes nothing** and prints
`warning: agy hooks not installed: <reason>; --check --host agy fails until this is fixed` (the rest of the install goes on)
when:

- git tracks `.agents/hooks.json`, or git cannot say whether it does (missing, timed out, unreadable index): the file would
  end up in a commit with machine paths in it;
- `.agents` or the file is a link or resolves elsewhere, or the file has several hard links;
- the file is not a JSON object (a file of yours that tagteam does not understand);
- the guard path holds a character the hook shell would still expand inside double quotes (`%` or `"` on Windows; `$`,
  a backtick, `"` or `\` elsewhere): move the project;
- the file cannot be replaced (for example another program holds it open).

The `tagteam` entry has three events: SessionStart and PreInvocation (10 second timeout each) and PreToolUse, whose matcher
is `run_command|invoke_subagent|define_subagent|run_workflow|swarm|write_file|edit_file` (10 seconds): the edit tools are
matched, so a worker's `write_file` or `edit_file` on `.claude/`, `.codex/`, `.agents/`, `AGENTS.md` or `CLAUDE.md` is
denied, and every other edit stays with your permission rules.

**Recovery.** On agy a PreToolUse hook that fails to start or answer blocks the tool, so a broken guard (no Python, a wrong
guard path, a moved project) blocks `run_command`, the delegation tools **and the edit tools**: agy cannot fix it from the
inside, and the orchestrator cannot write its mission records either. From a terminal or another editor:

1. `python3 install.py <project dir> --update` rewrites the key; `--check --host agy` then says what is still wrong.
2. To switch the hooks off, delete the `"tagteam"` key from `.agents/hooks.json` (your other keys stay), or add
   `"enabled": false` inside the key (`/hooks` then lists them as disabled; agy 1.5.11). The opening screen of the
   interactive `/hooks` view shows a count per event type, not hook names, and SessionStart is not listed as a type
   although it runs (agy 1.5.12 Windows; the detail screens were not looked at).
3. A role recorded wrongly. The guard decides the role at the first model call of a conversation and never changes it.
   If it refuses the orchestrator's `git commit` and the reason ends with `role recorded as worker: the first model call had
   no user input`, or the role is `unresolved` (the first decision was lost or the record is unreadable), delete the record
   `<state folder>/sessions/<conversation id>.json` (the newest file there with `"host": "agy"`; for `unresolved` the reason
   names the path) and **start a new conversation**: in the same conversation the next model call is no longer the first
   one, so the guard would record `unresolved` again. Deleting it is your decision, not the agent's. Whether an interactive conversation's first model call carries your input is unconfirmed.

## 2. Where things live

| Location | Contents | Committed |
|---|---|---|
| `AGENTS.md` | rules; `## Project policy` is yours | yes |
| `.claude/settings.json`, `.codex/hooks.json`, `.agents/hooks.json` | hook wiring | settings yes; both `hooks.json` files are machine-local by design (absolute guard path; git-ignored) |
| `.claude/agents`, `.codex/agents` | worker definitions with fixed model and effort | yes |
| `.claude/skills`, `.agents/skills` (`cycle`, `tagteam-update`) | orchestrator procedures, the same copy for each host | yes |
| `.claude/tagteam/models.json` | vendors, roles, models, grades, defaults | yes |
| `.claude/tagteam/install.json` | the template version this project was installed from (section 1) | yes |
| `.claude/tagteam/install.local.json` | this machine's tagteam checkout folder | no |
| `.claude/tagteam/models.local.json` | plans, hidden models, available lists, role overrides | no |
| `.claude/tagteam/models.override.json` | project-wide grade and selection-order changes relative to the installed baseline | yes, when present |
| state folder | records below | no |

The *state folder* is `<main work tree>/.tagteam/` (git-ignored), so all worktrees of one repository share it; a project
inside a submodule uses the superproject's work tree, and outside git it is `<project>/.tagteam/`. It is outside `.git`
because Codex sandboxes cannot write there. `TAGTEAM_STATE_DIR` overrides the location. `--update` moves the contents of an
old `<git common dir>/tagteam/` here once (nothing is deleted: the old folder is renamed `tagteam.moved`); `--check` warns
while one remains. If the folder cannot be written, `run.py`, `route.py --mark-exhausted`/`--clear-exhausted` and the collector stop with a
message that names it (plain routing only reads it); on Claude Code and Codex the hook only warns and allows the action, so a
role record that cannot be written leaves the guard off for that session. On agy, if the state folder is not writable the guard
cannot keep the first role, so it denies git commit/push and delegation even for the orchestrator; fix the folder (or set
`TAGTEAM_STATE_DIR`), or remove `<state>/sessions/<cid>.json` to decide the role again.

| Entry | Written by | Meaning |
|---|---|---|
| `sessions/<id>.json` | hook | role of each session (`worker`, `orchestrator`, or on agy `unresolved`: the first decision was lost, so protected calls get a worker's rules), recorded once |
| `agents.jsonl` | hook (Codex `SubagentStart`) | the model each Codex subagent really runs on |
| `agy-models.jsonl` | hook (agy PreInvocation) | one line `{ts, cid, model}` each time an agy conversation's model changes: which half of the Orchestrator model did what |
| `model-update.log` | the per-project job of an older install (macOS, Linux) | its output; the machine task logs to `~/.tagteam/weekly.log` (section 8.3), and `--unschedule` still deletes this file |
| `backups/settings.json.<time>` | `install.py` | the original `.claude/settings.json`, copied before the installer changed it (section 1); never deleted |
| `exhausted.json` | `run.py`, `route.py` | quotas (pools: `claude`, `openai`, `google`, `google-partner`) temporarily used up, with `until` |
| `runs/<id>/` | `run.py` | one launcher run (section 7) |
| `model-update.json` | `models_collect.py` | CLI diagnostics (section 8) |
| `model-update-history/<digest>.json` | `models_collect.py` | previous proposal archived before CLI diagnostics replace it |
| `model-update.applied` | older collectors | digest of the last handled legacy proposal |
| `collect.log` | `models_collect.py` | one line per collector run |

## 3. Running a mission

The procedure is the skill `cycle` ([SKILL.md](../harness/skills/cycle/SKILL.md)); the rules are AGENTS.md section 3.
In short: for anything with more than one unit the orchestrator writes `docs/missions/<purpose>/intent.md` and `spec.md`
and waits for your confirmation of the spec, then opens the session pool on a turn you started (one worker per role, model
and effort from the router). The orchestrator checks every return against the real diff and commits; reviews follow the
unit's tier (section 4) and the full test suite runs at chosen cut points.

### 3.1 The session pool and automatic turns

**Rule: open the sessions a phase needs at its start; when another is needed later, try first, and if the host refuses,
reuse one by message.** A turn that starts because a worker reported back is an *automatic turn*. On Claude Code
desktop 2.1, `start_session` is refused in an automatic turn, but a message to an already open session works.
This is a host limit, not a harness rule; the instructions tag it `[host: ...]` so it is re-tested after host updates.
Consequences:

- While the host refuses new sessions in automatic turns, say "go" on a user turn when new roles are needed; until then
  the orchestrator continues with the sessions it already has.
- A reused session keeps its prompt cache for 1 hour; after a longer pause the next task pays for the prompt again, and a
  brand-new session costs roughly 90,000 tokens before any work. Keep sessions per role, not per task.
- The worker marker line `HARNESS ROLE: DELEGATE` counts only in the **first** prompt of a session; a task sent later by
  message is not seen by the hook that records the role. The orchestrator puts the line in every session's first prompt.
- A new git worktree does not initialize submodules. If a unit edits a submodule, its brief must start with `git
  submodule update --init <path>`.
- Most of a long mission's cost is the orchestrator re-reading its own growing context. An option, not a rule: at the end
  of a phase (never mid-unit), hand the mission to a fresh orchestrator session after `status.md` holds the decisions,
  open questions, work in flight and next step. Try it once and compare before relying on it.

### 3.2 Worker definitions

Subagents with a fixed definition carry their own model and effort. The router does not choose them, and an update restores
them to the shipped values. Each one pins its host vendor's grade pick for the role (the first entry of
`defaults.<vendor>.<grade>`), so the default route launches it.

| Host | Name | Model, effort | Tools or limits |
|---|---|---|---|
| Claude | `designer` | `claude-opus-5-6`, medium | Read, Grep, Glob, Write; writes one design document |
| Claude | `implementer` | `claude-sonnet-5-6`, medium | Read, Write, Edit, Bash, Grep, Glob |
| Claude | `reader` | `claude-sonnet-5-6`, low | Read, Grep, Glob, Bash; read-only |
| Codex | `designer` | `gpt-6.3-astra`, medium | `.codex/agents/designer.toml`; writes one design document |
| Codex | `implementer` | `gpt-6.2-sol`, medium | `.codex/agents/implementer.toml` |
| Codex | `reader` | `gpt-6.1-terra`, medium | `.codex/agents/reader.toml` |

A review by another vendor goes through the launcher (section 7); the router says which to use (`launch.kind`, section 5).

### 3.3 Codex as the orchestrator

Details per operation: [hosts.md](../harness/skills/cycle/hosts.md). What to do as the user:

1. Install (or `--update`), then run `python3 install.py <project dir> --check --host codex`.
2. Start `codex` in the project's **main checkout** (a worktree session needs `--add-dir <state folder>`), run `/hooks` and
   trust the tagteam entries (section 1.2). Optionally run `--check --host codex --live` now, then give it the mission.
3. Workers are Codex subagents or `run.py` workers on another vendor. The orchestrator uses `spawn_agent` and
   `followup_task` for assignment and waits for its subagents before ending the turn. Workers can report with
   `send_message` and use agent status and wait tools.
4. The Codex sandbox protects `.git` and does not let nested CLIs start, so `git add/commit`, branches, worktrees and
   every `run.py` launch are escalation requests. Interactive Codex shows each as an approval prompt: a small mission
   (design, implementation, one review, two commits) shows one prompt per commit, branch, worktree, `run.py` launch and
   test run. If a commit is refused the unit is
   verified but not committed; a refused review launch leaves it incomplete.
5. On Windows, `windows.sandbox = "elevated"` breaks `codex exec` and temporary folders may be denied inside the sandbox
   (`--check` and the tests then need escalation): [platform/windows.md](platform/windows.md#codex).

### 3.4 agy as the orchestrator

Details per operation and the limits: [hosts.md](../harness/skills/cycle/hosts.md#agy-notes). What to do as the user:

1. Install (or `--update`), then run `python3 install.py <project dir> --check --host agy`. Optionally `--live` (one model
   call). Recovery if the hooks misbehave: section 1.3.
2. Start `agy` **interactively** in the project and pick the built-in "Orchestrator" model. A headless `agy -p` cannot
   orchestrate: it waits only three minutes for a background command. The built-in Orchestrator has more than one id
   (agy 1.6.1 lists `gemini-pro-orchestrator-neon` "Orchestrator (Neon)" and `gemini-pro-orchestrator` "Orchestrator
   (Carbon)"; 1.5.20 also listed `gemini-pro-orchestrator-argon`; in 1.5.12 the interactive model list offered one entry). The orchestrator passes `--host agy
   --orchestrator-model <the id of its own conversation>` to the router, for example `gemini-pro-orchestrator-neon`.
   It takes it from `<state folder>/agy-models.jsonl`: the most recent non-executor line with its conversation id (`cid`,
   the `ANTIGRAVITY_CONVERSATION_ID` of its shell), ignoring execution models such as `gemini-flash-worker-agy`. If it
   matches an `orchestrators` id in `models.json` (or short planner label `neon`/`carbon` ->
   `gemini-pro-orchestrator-neon`/`gemini-pro-orchestrator`), it passes that built-in id with no
   `--orchestrator-effort` (giving one is a usage error, exit 2); if it is a registered model with a trailing `-<effort>`
   suffix (e.g. `gemini-4-neon-high`), it splits it into `--orchestrator-model gemini-4-neon --orchestrator-effort high`.
   `agy models` lists the Orchestrator ids but not which one is selected. The router compares Neon as `gemini-4-neon:high`
   and Carbon as `gemini-4-carbon:high`, an assumption, and says so in the notice. Your
   account must list the model (`agy models`); some accounts do not.
3. Every worker is a `run.py` run (the router returns `run` for every role on agy), started by the orchestrator's shell
   command. Which worker vendor does what is the router's decision as on any host. A review starts from the author's grade, as on any host.
4. Expect approval prompts: the hook answers `ask` for shell commands that are neither refused nor covered by an allow rule, so
   agy's own permission rules decide. In interactive agy on Linux it asks several times per mission and
   "always allow" does not stop the questions [host: agy 1.5.12 Linux interactive, measured 2026-11-19 / re-test after an
   agy update]. On Windows interactive agy runs commands in a sandbox that cannot write the work folder or `.git`, so
   `run.py` launches and commits go out with `BypassSandbox: true`; the user recalled approval prompts on those
   commands, whether every such call asks is unconfirmed [host: agy 1.5.12 Windows interactive, one session, measured
   2026-11-19 / re-test after an agy update]. On macOS `run_command` inside the sandbox fails when running `agy` CLI
   (`open ~/.gemini/antigravity-cli/installation_id: operation not permitted`), so `run.py` launches also require
   `BypassSandbox: true` on macOS [host: agy 1.5.25 macOS, measured 2026-12-06 / re-test after an agy update]. **Stay present for
   the whole mission**; on Linux a subagent's command that waits for your approval for 60 seconds fails. Whether "always
   allow" also covers the same command with other arguments, and how many approvals a mission needs, is
   unconfirmed; on Windows an allow rule has to match the
   command exactly ([platform/windows.md](platform/windows.md#agy-google)). The orchestrator tells you at the start of a
   mission roughly how many to expect.
5. The Orchestrator model hands its plan to an execution model that can be a Flash-class model (for a long or complex mission: unconfirmed). The
   harness mitigates it with a rule (the execution side edits only mission records and launches every implementation unit
   through `run.py`), a review that repeats the comparison of the worker's report with `git diff`,
   and `<state folder>/agy-models.jsonl`, which shows the model of each conversation. If you need more, pick a single model
   such as `gemini-4-neon` instead of the Orchestrator model (an alternative, not the default; it has its own weekly limit).
   The orchestrator then gives the router that real model and effort (`--orchestrator-model gemini-4-neon
   --orchestrator-effort <effort>`) instead of the Orchestrator id.
6. The orchestrator and its google workers draw on the same agy account limits. A google worker that uses the limit up also
   stops the orchestrator; `exhausted.json` only sends later workers to another vendor.

### 3.5 Handing off a mission

Use the mission's existing `intent.md` and `status.md`. Update `status.md` when a
decision, verification result, or next step changes. It holds two parts: the current
state (open units, work in flight, open decisions, the next place to start) and a
summary of earlier work (results, decisions with their reason, accepted limits, what is
still unverified). Finished detail moves to `status-history-<YYYY-MM>.md` in the same
folder when a phase ends or the file grows past about 400 lines or 40 KB (a judgement,
not a cap). Before switching hosts or closing a session, ask
the active orchestrator to save any pending handoff details. In the next
session, identify the current repository and mission, then read both files and
reconcile them with Git status and recent commits.

Claude Code and Codex have session-end hooks for cleanup or prepared state.
They cannot request a final model turn to write the handoff. Closing the
process therefore relies on the latest saved mission status, including when
hooks are unavailable or termination is abrupt. The handoff contains a mission
summary. Conversation transcripts and tool logs stay where the host keeps them.
[Claude Code hooks](https://code.claude.com/docs/en/hooks#sessionend)
[Codex hooks](https://learn.chatgpt.com/docs/hooks#sessionend)

### 3.6 PC common memory

Save short personal working conventions once and reuse them across projects
on the same PC. It uses `~/.tagteam/memory.md` or `$TAGTEAM_HOME/memory.md`
when configured. Claude and Codex load it on the first prompt of an orchestrator
session and on resume when the role is already known; agy injects it on the first
orchestrator model call via `PreInvocation` and on resumed `SessionStart` when the
role is `orchestrator`. The hook reads it locally
and passes it into the orchestrator's model context. Delegates and subagents
receive task-specific guidance in their briefs. The role guard blocks direct
worker edits to the memory file through its recognized editing tools. If the
file is missing or unreadable, mission handoff still uses the project documents.

Ask the orchestrator to remember, show, change, or forget a preference. A request
just for the current task stays with that task. You can also edit `memory.md`
directly in a text editor. Save it as UTF-8 and keep it within 2,048 bytes.
The following commands work from the installed project's root.

```text
python .claude/tagteam/common_memory.py show
python .claude/tagteam/common_memory.py replace --if-revision REV --file PATH
python .claude/tagteam/common_memory.py clear --if-revision REV
```

`show` returns JSON with the current text and revision. For an explicit edit,
pass that revision to `replace` and provide the complete updated text through
UTF-8 standard input or a UTF-8 file. Use `clear` to remove all saved rules on
request. If the revision has changed, show the latest text before attempting
the edit again. A failed write preserves the prior memory. If `show` rejects
invalid UTF-8 or oversized memory, repair the file manually or move it aside
before starting a new memory file. Keep the repaired text within the limit.

The limit is 2,048 UTF-8 bytes. The orchestrator can combine duplicate
preferences and shorten them while keeping their scope, exceptions, and
prohibitions. If a lower-priority preference needs to make room, it explains
the proposed removal and addition before saving the replacement. It keeps
rules marked for retention and asks you to decide if no replacement is clear.
Keep credentials and mission progress in their existing locations. Saved
preferences apply within current instructions and permissions.

## 4. Verification and review

**The tier sets the review** (AGENTS.md section 4; when unsure, the higher tier). A maker is the company that built the model;
for a model run through another vendor's CLI, that company, not the CLI's vendor. Tier 0 (trivial, easily reverted): no model
review, only the affected checks and the orchestrator's comparison of the report with the diff, with one line in status.md
saying why it is Tier 0. Tier 1: one review by another maker. Tier 2: one review by another maker; a
blocker means fixes and another review, until a review has none. The commit of a complete `tagteam-update` run whose checks
passed also needs no review (section 1.4). Every review is recorded in status.md (run id, reviewer model, blockers and
should-fixes, how many applied). Operationally:

- Fill in `Verification commands` in `## Project policy` with the exact commands and what counts as passing. Workers run
  the commands named in their brief.
- A reviewer runs at the author's grade. Ask the router (section 5) with `--author-vendor` (the author's
  maker as a vendor id: `claude`, `openai` or `google`; `anthropic` is accepted for `claude`) and `--grade`.
  For a change the orchestrator made itself, `--grade` is that change's difficulty (the grade a worker
  would have been routed at), not the grade of the orchestrator's own model and effort. If it exits 3, report the review as incomplete rather than reviewing with the author's maker. A
  Claude author is never reviewed by Claude, also not by a Claude model that agy serves (`@agy`, section 5).
- **Read-only review.** The router adds `--read-only` only to a `run.py` launch, and the launcher passes it to the
  vendor CLI (limits: section 7). A native review session (a Claude or Codex subagent or session) gets no such setting from
  the router; its read-only behaviour comes from the brief and from the worker definition's tools, so state it in the brief.

## 5. The router

Run it before every new session or launcher run (AGENTS.md section 1).

    python3 .claude/tagteam/route.py (--role ROLE | --task NAME) --host claude-desktop|claude|codex|agy
        [--author-vendor VENDOR] [--grade S|A|B|C|D | --author-model ID --author-effort EFFORT
        | --author-model ORCHESTRATOR_ID --grade S|A|B|C|D] [--raise-effort]
        [--orchestrator-model ID] [--orchestrator-effort EFFORT] [--json]

Always pass `--host`; a guess from the environment can be wrong (without it, `ANTIGRAVITY_CONVERSATION_ID` in the environment
means `agy`, checked before `CLAUDECODE`, which an agy started from Claude inherits). Without `--json` it prints one notice line, which the
orchestrator relays to you: `<role> -> <model> (<effort>, <vendor>, grade <g>) via session|subagent <name>|run.py, host=<h>.`
`--task NAME` routes a preference you recorded in `models.local.json` (section 5.2) as its base role.

| Role | Default grade | Read-only | Why / notes |
|---|---|---|---|
| `design` | A | no | judgement is the product |
| `implement` | B | no | bounded units with a brief and checks |
| `review` | the author's | yes | needs the author's grade, other maker; `--author-vendor` (the author's maker) required unless `--author-model` names the author; pass `--author-model` and `--author-effort` (the author's cell grade is then the grade) or `--grade`; an `orchestrators` id as `--author-model` takes no effort and needs `--grade` (the unit's difficulty) |
| `read` | C | yes | bulk reading; conclusions carry `path:line` evidence |
| `translate` | B | no | vendors in the order google, openai, claude |

With `--json` the result has `status`, `role`, `model`, `effort`, `vendor`, `maker`, `pool`, `grade` (the grade routed at; for a
pinned model the pinned cell's own grade), `cell_grade` (the chosen cell's own grade, see Grades below), `launch`, `ask_user`,
`ask_reason`, `reason` and `notice`; a successful result (`status` ok) for `design`, `implement` and `read` also has `off_host_vendor` (true when the model is not of the host vendor, the
first vendor of `hosts.<host>`) and, when true, `off_host_cause`. `launch.kind` is `session` (Claude Code desktop: `start_session` with that model and effort), `subagent` (a worker
definition that fixes model and effort, or on Codex the `default` agent with `model` and `reasoning_effort`) or `run`
(execute `launch.command`, a `run.py` call with `<PROMPT_FILE>` to fill in, run by the Python that runs the router; on Codex and agy
`escalate: true` means request escalated permissions / `BypassSandbox: true`). A `subagent` is offered only when the definition's model and effort
equal the chosen ones. When the notice ends "Not the host vendor (<vendor>): <cause>." the orchestrator tells you that cause
before it opens the worker. How to open each kind: [hosts.md](../harness/skills/cycle/hosts.md).

**Raises.** The router never raises by itself: not a higher grade, not a higher effort, and never xhigh or max. When a vendor
has no usable cell at the grade, the route goes to another vendor at the same grade; when none has one it fails: exit 4 with "no
usable model found at grade <g>", a review exit 3 with "no independent reviewer available at grade <g>". A raise is asked for, after a failure: `--grade <next grade>` above
the role's grade (a review: above the author's cell grade), or `--raise-effort`, which takes the chosen cell's model at its next
effort within the vendor's `max_effort` (exit 4 with "cannot raise the effort of ..." when there is none). Every raise is stated
in the notice ("Grade raised from B to A (requested).", "effort raised from medium to high (requested)") and tagged in `reason`
(`raised:grade:B->A`, `raised:effort:medium->high`). `ask_user` is `true` only when a raise reaches grade S or effort xhigh or max:
ask the user first (reason and rough cost in one line). A grade the role, a `roles` pin or a task sets is not a raise, and a
worker stronger or more expensive than the orchestrator is no reason to ask.

Exit codes: 0 chosen; 2 usage or configuration error; 3 no independent reviewer (`status` is `incomplete`); 4 no usable
model.

**agy host.** `--host agy` returns `launch.kind` `run` for every role. A review there starts from the author's grade, as on any
host. `--orchestrator-model gemini-pro-orchestrator-neon` (or the other built-in id, `gemini-pro-orchestrator`) names a model of the
`orchestrators` block of `models.json`: the router compares it as that entry's `compare_as` model and effort, appends `Orchestrator compared as
gemini-4-neon high (assumed, not measured).` (for Neon) to the notice, and takes no `--orchestrator-effort` (exit 2). `run.py` refuses
that id (`not registered`): it can orchestrate, not be launched. On Claude hosts a missing `--orchestrator-effort` falls back
to `CLAUDE_EFFORT` for the native session cap; on other hosts it does not, since an agy started from Claude inherits that variable.

**Registry fields (`models.json`).** Each model has a `vendor` (the CLI that runs it), optionally:

| Field | Meaning |
|---|---|
| `maker` | the company that built the model; default: the `vendor`. The unit of review independence |
| `pool` | the quota the model draws on; default: the `vendor`. The key in `exhausted.json` |
| `cli_id` | the name the vendor's CLI knows the model by; default: the id. `run.py` passes it, with the effort, through the vendor's `model_arg` |
| `fallback_only` | `true`: the router never picks it in the normal way, only as a stand-in (below) |
| `min_plan` | `free`, `pro` or `ultra` (default `free`): the lowest plan of the vendor that offers the model (section 5.2). `gemini-4-carbon` is `pro`: agy (1.5.20) lists it on the Google Pro plan, not on the free tier |

agy has **two quotas**: one for Google's models and one for other companies' models. The two Claude models agy serves from another
company are registered as `claude-opus-5-5@agy` and `claude-sonnet-5-5@agy` (`vendor` google, `maker` claude, `pool`
`google-partner`, `cli_id` the plain id, `fallback_only` true). agy is asked for `claude-opus-5-5-high` and the like.

A vendor can set `max_effort` (`low`, `medium`, `high`, `xhigh` or `max`) in `models.json` to limit effort and subscription
usage. A role or task can explicitly pin a higher effort. An unknown effort is a configuration error (exit 2).

**Grades.** Grades belong to a model at a specific effort. Each model's `grades` object maps efforts to grades S through D
or `null` for an ungraded cell. Only the efforts in `grading.efforts` (now low, medium and high) are picked automatically;
xhigh and max cells keep their grade for a pin, a raise or an author's grade. Most low cells are excluded from every grade (section 8.1). `defaults.<vendor>.<grade>` lists candidates in
priority order, using strings such as `gpt-6.2-sol:medium`. Put one candidate on each line so a Git diff shows priority changes. Keep the registry and ladder order
when editing because routing uses both. Distributions ship this baseline in `models.json`.

**Project routing settings.** An optional `.claude/tagteam/models.override.json` can override grades and candidate lists
for all supported hosts. Its fields are `schema` (currently `1`), `base_fingerprint` (the fingerprint of the installed
baseline), `grades` (model ID → effort → grade or `null`) and `defaults` (vendor → grade → ordered list of `model:effort`
strings). Include only the grade cells and ladders that change. An override can only reference registered models and efforts.
The fingerprint covers routing data and meaningful order. Formatting changes alone keep it valid.

Git can share this file across checkouts with the same baseline. A different baseline or an invalid override makes the router
report the reason and use the distributed grades and ladders. When editing an existing override, keep its
`base_fingerprint` and place each ladder candidate on a separate line. To create an override by hand, run this from the
project root and use the printed fingerprint:

```sh
python -c "import json,sys; sys.path.insert(0,'.claude/tagteam'); from grading import base_fingerprint; print(base_fingerprint(json.load(open('.claude/tagteam/models.json',encoding='utf-8'))))"
```

Each host still uses its own vendor order, and each machine uses its CLI availability, plan, exhaustion and local pins.
Review independence and effort limits continue to apply. Plan inference uses the distributed baseline.

### 5.1 How a choice is made

1. **Vendor order.** From `hosts.<host>` in `models.json` (Claude host: claude, openai, google; Codex host: openai,
   claude, google), with plan `free` vendors moved last (a named plan, or google's inferred one: section 5.2), except the host vendor for
   `design`, `implement` and `read`, which stays first (not when a task names the model or vendor). A role with its own `vendors` list in `models.json` (only
   `translate`: google, openai, claude) uses that list instead: it wins over the host order and is not reordered for `free`
   plans. In both cases vendors with plan `none` are dropped, the author's maker is dropped for a review (only for a review;
   `--author-vendor` does not reorder other roles), and vendors whose
   CLI is missing are skipped. A vendor whose own pool is in `exhausted.json` is skipped too, after the stand-in below.
   The first vendor that has a candidate wins.
2. **Candidates.** Every registered model (not `fallback_only`) and effort (of `grading.efforts`, unless you fixed the effort) of that vendor that qualifies for the role's grade (Grades, above), not above the vendor's `max_effort` unless you fixed that effort, and that
   is usable: plan not `none` and not below the model's `min_plan` (section 5.2), not hidden by `models.<id>.enabled`, and listed in a fresh `available` list (no list, or a stale one, counts as offering
   everything: section 5.2). A model marked `"candidate": true` in `models.json` is never a candidate here; only a model pin
   (`roles.<role>.model` or `tasks.<name>.model`) can select it. It keeps its grades, so it still works as the orchestrator's
   model and as `--author-model` of a review. At present this is `claude-fable-5-2`.
3. **Pick order.** The effective `defaults.<vendor>.<grade>` ladder orders the eligible candidates. The first usable
   candidate wins. The router uses the effective grades, the registry order and effort as fallbacks for cells outside the ladder.
4. **Orchestrator cap.** A native Claude session may not use a model listed earlier in `models.json` than the
   orchestrator's (earlier means stronger) or a higher effort. The cap does not change the pick: such a pick is launched as a
   `run.py` command instead (`native_model_cap`). Without `--orchestrator-model` and `--orchestrator-effort` the notice adds
   "Check orchestrator cap."

**Stand-in models (`fallback_only`).** They are picked only when the quota a role slot wants is used up, never otherwise, so
without an exhaustion the route table is as if they were not registered. When the pool `google` is exhausted and the role wants
google (translation, work on the agy host), or the pool `claude` is exhausted and the role wants claude (design,
implementation, reading on a Claude host), the router first looks for a same-grade `fallback_only` model (an `@agy` Claude)
whose own pool is not exhausted and whose maker is allowed (never the author's maker in a review); the launch is then a
`run.py` command through agy, not a session, and the notice says `claude exhausted until HH:MM UTC, substituted
claude-opus-5-5@agy (google-partner quota)`. If there is none, or `google-partner` is exhausted as well, the router goes
to the next vendor as before.

`reason` lists what happened: `default`, `substituted:<from>→<to>` (a vendor, or the pool of a stand-in), `plan_free_last:<vendor>`,
`author_vendor_excluded:<vendor>` (review only), `pin_other_vendor:<role>`, `exhausted_skip:<vendor>`, `cli_missing:<vendor>`, `native_model_cap`, `effort_clamped`,
`user_override`, `raised:grade:<from>-><to>`, `raised:effort:<from>-><to>`,
`raise_effort_impossible`.

### 5.2 Per-machine settings: `models.local.json`

| Key | Effect |
|---|---|
| `plans.<vendor>` | optional. The levels are `none` < `free` < `pro` < `ultra` (case ignored); `max` reads as `ultra`, so an older file keeps working. An unknown word counts as no entry. `none` removes the vendor; `free` moves it last in the default order (not the host vendor for `design`, `implement` and `read`); a model whose `min_plan` is above the vendor's plan is never routed. A vendor with no entry: claude and openai count as `pro`, google is inferred (below). An entry always wins over the inference. Whether the CLI lists a model is judged separately, through `available` (no fresh list: assumed to offer everything) |
| `models.<id>.enabled` | `false` hides a model; `true` skips the `available` check for it |
| `available.<vendor>.ids` | ids the vendor CLI really offers (`checked` records the date); written by the daily machine job (section 8.2) and by `--write-available` |
| `roles.<role>` | `model`, `effort`, `vendor`, `grade` to pin for a role; optional `hosts` (list of host names) limits the whole entry to those hosts. Session start shows each pin as `TAGTEAM: pin <role> - <model or vendor> [<effort>] [grade <grade>] (hosts: <list, all or none>)` (an entry with only effort or grade prints `effort <e>` / `grade <g>`) |
| `tasks.<name>` | `{about, base, vendor?, model?, effort?, grade?}`: a preference for one kind of work (for example web pages on one vendor), used by `route.py --task <name>` on top of the `base` role; an unusable preference falls back to the role and the result says `task_applied: false`. Session start lists each `about` as `TAGTEAM: task <name> - <about> (route.py --task <name>)` |

**Host scope of a pin.** With `hosts`, the entry (model, vendor, effort and grade) applies only on those hosts and is ignored
elsewhere; an unknown host name is a configuration error. Without `hosts`, a `design`, `implement` or `read` pin whose model or
vendor is of another vendor than the host vendor is not applied on that host at all: `reason` gets `pin_other_vendor:<role>`
and the notice says "roles.<role> pin (<model or vendor>) not applied on host <host>: add hosts to apply it." An entry that names a
host-vendor model together with another vendor counts as another vendor's entry. An unknown model or vendor in an entry is
reported only where the entry applies and no task replaces it. Such an entry applies on a host when its model and vendor
are of that host's vendor; an entry with only `effort` or `grade`, and any `review` or `translate` pin, apply on every host. To use another vendor's model
on a host on purpose, list that host in `hosts`; the notice then ends "Not the host vendor (<vendor>): roles.<role> pin in
models.local.json." Other causes it names: `task <name>`, `<vendor> exhausted until <HH:MM> UTC`, `<vendor> plan free`,
`<vendor> CLI missing`, `no usable <vendor> model`.

A pinned model is used when it is usable, its pool is not exhausted, and it is not the author's maker for a review. A pin
may name a `fallback_only` id such as `claude-sonnet-5-5@agy`: an explicit choice is allowed and needs no exhaustion. If
the launch would go through `run.py` its vendor CLI must also be present; a native launch of the host's own vendor needs no
check. A model whose `min_plan` is above the vendor's plan is not usable, so a pin does not get around it (`plans.<vendor>` is
the way to allow it; the reason then also has `plan_below:<model>`). Otherwise the router falls back to
the normal choice and `reason` says why (`override_unusable`, `override_exhausted`, `override_same_vendor_as_author`,
`cli_missing:<vendor>`). A `roles.<role>.effort` pin keeps limiting the candidates of that fallback. A pinned reviewer of
another grade than the author's is allowed, with `override_grade_mismatch` in the notice.

**Plan levels and inference.** `none` < `free` < `pro` < `ultra`. A model whose `min_plan` (default `free`) is above the vendor's
plan is never a candidate, also not through a `roles` or `tasks` model pin; set `plans.<vendor>` to allow it. Claude and Codex are
judged by availability alone and count as `pro` when no plan is named. Google, with no `plans.google` entry, is inferred from the
fresh `available` list (from `agy models`): an id of a `min_plan: ultra` model means `ultra`, otherwise a Pro-class id means
`pro`, otherwise (an empty list included) `free`. Pro-class is read from `models.json`: the built-in orchestrator ids
(`orchestrators`) and every effort of a model that reaches grade B at some effort. With no fresh list (missing, or `checked` older
than 3 days, in the future or unreadable) nothing can be inferred and google counts as `free`: models that need `pro` or `ultra`
(Carbon, `pro`) drop out, and google moves last in the default order (on `--host agy` it stays first for `design`, `implement`
and `read`). The route's `reason` gets `plan_free_last:google` (not in that host-first case), with
`plan_inferred_free:google` when it is the inference (also in the host-first case), and `available_stale:<vendor>` for a stale list. A list that is
missing or stale still counts as offering everything to a vendor whose plan is named or is `pro`. The daily machine job keeps
the list fresh: it writes each project's `available` lists without asking (section 8.2), so a list is stale only after a few
days without a run (`models_collect.py --write-available` does it by hand). Set `plans.google` to `pro`,
`ultra` (or `max`) to turn the inference off for a machine where it is wrong.

### 5.3 Exhaustion

A quota with a usage limit is recorded in `exhausted.json`, and the router takes the same grade from a stand-in model (section
5.1) or from another vendor. The keys are **pool names**: `claude`, `openai`, `google` (agy's Google models) and
`google-partner` (the other companies' models agy serves). A `google` entry from an older file is the Google quota.

    python3 .claude/tagteam/route.py --mark-exhausted POOL --evidence TEXT [--until ISO8601]
    python3 .claude/tagteam/route.py --clear-exhausted POOL

Without `--until` the entry lasts `cooldown_minutes` of the pool's vendor (60; a pool has no cooldown of its own). The
launcher records exhaustion itself under the **pool of the model that ran** (`google-partner` for an `@agy` model; when agy's
message does not say which quota it means, the pool of the model that was run) when a run shows a usage-limit message, and
clears that pool's entry after a successful run. A message such as `You’ve hit your usage limit. ... try again at 4:14 AM.`
(straight or curly apostrophe) sets `until` from that time, read as local time (a time that has passed today means tomorrow).

## 6. The role hook

The single hook is `.claude/tagteam/role_guard.py`, called as `role_guard.py <SessionStart|UserPromptSubmit|PreToolUse|
SubagentStart|PreInvocation> [--host claude|codex|agy]` with the host's JSON payload on stdin. A Claude denial is exit code
2 with a one-line reason on stderr; a Codex denial is a JSON answer with exit 0 (Codex ignores exit 2); an agy answer is always
one JSON object with exit 0: `{"decision":"deny","reason":"tagteam: ..."}` for a refusal, `{"decision":"ask"}` when the
guard has no objection (agy's permission rules then decide), `{}` for the other events. What it blocks, host by host, and
what it cannot block: [design.md](design.md#5-enforcement).

At session start it prints `TAGTEAM: role=<role> host=<host>`, then the task lines and the role pin lines of
`models.local.json` (section 5.2). On agy the role is not known at session start (`role=pending`): the first model call of the
conversation decides it, and that first call is final. A line starting with `HARNESS ROLE: DELEGATE` makes a worker; so does an
empty input (an agy subagent starts that way) and `HARNESS_DELEGATE_RUN=1`; anything else is the orchestrator. A leading
slash command such as `/plan ` is ignored when looking for the marker, on every host. The role `unresolved` (agy only) means
the first decision was lost or the record is unreadable; protected calls then get a worker's rules and the reason says so.

**Session env files (Claude Code only).** At session start and on every prompt the hook also looks at this session's files
`<config>/session-env/<session id>/*.sh` (`<config>` is `CLAUDE_CONFIG_DIR`, else `~/.claude`), to which another hook may
append the same `export` lines again and again. A file over 4096 bytes (tagteam's own threshold) is rewritten with the last
value per variable, but only when every line is a plain one-line `export NAME=<literal>`; with anything else in it (a
blank line, a comment, `$`, a backtick, a multi-line value) it stays as it is, and the session start prints a warning with its
size and reason, and its name when it has Claude Code's own form (`sessionstart-hook-4.sh`). Skipped without a
message: links, hard-linked and read-only files, files over 1 MiB, and anything past the first 32 files by name. After a trim one line `tagteam: session env file trimmed ...` appears. In the
measurement trimming did not help a process that already refused Bash commands; closing the session and reopening it
(`claude --resume`) did ([windows.md](platform/windows.md#git-bash)).

If a session was recorded with the wrong role (for example an orchestrator whose first prompt quoted the marker line),
delete `sessions/<id>.json` in the state folder and restart that session; otherwise the role is fixed. On agy, delete the
record and start a new conversation (section 1.3).

A worker's edit of the control plane is judged against two trees, its own git top and the install root, so a worker in a
linked worktree cannot edit the main checkout's control plane either. On Windows a name with a trailing dot or space
(`AGENTS.md.`) counts as the name Win32 creates (`AGENTS.md`). One exemption: a subagent that Claude Code runs with
`isolation: "worktree"` works in `<project>/.claude/worktrees/<name>/`, inside the main checkout's `.claude/`. When that
folder is a linked worktree of the project's own repository (the same git common dir) and is the worktree of the cwd the
host reports in the hook payload (the worker does not set that field), only the worktree's own control plane counts for a
path in it. The rest of `.claude/worktrees/`, another worker's worktree there and a link from the worktree into the main
`.claude/` stay blocked. The refusal tells the worker to report `NEEDS_INPUT` rather than write through a shell.

## 7. The launcher

Runs one worker through another vendor's CLI.

    python3 .claude/tagteam/run.py --vendor claude|openai|google --model ID --effort E
        --prompt-file PATH [--cwd DIR] [--timeout SECONDS] [--read-only] [--run-commands]
        [--allow-command "<exact command>" ...]
    python3 .claude/tagteam/run.py --status ID
    python3 .claude/tagteam/run.py --wait ID [--secs N]

The router prints the first command ready to fill in; `--status` and `--wait` look a run up (below). A model that another vendor's CLI serves (`<name>@agy`) is registered under the CLI's vendor `google` and run as its `cli_id`;
the `ACTUAL_MODEL` check reads agy's display name with the effort word in any letter case (`Gemini Helium (XHigh)` for
`xhigh`). Checks before the run (exit 2 on failure): the process is not itself a
launcher worker (`HARNESS_DELEGATE_RUN=1`), the model is registered for the vendor, the effort is one of its `grades`, a
Google model has a `label`, the CLI exists, the prompt file is readable. The prompt gets the marker line `HARNESS ROLE:
DELEGATE` on top if its first line is not already that, and the child runs with `HARNESS_DELEGATE_RUN=1`. The default
timeout is 1800 seconds.

**Read-only limits (read first).** The launcher is an accident check, not a sandbox: `--read-only` asks the CLI for its
read-only mode and does not replace review of what a worker changed. For Google, only `--read-only` alone is truly read-only
(it cannot run tests or `git diff`); `--read-only --run-commands` is enforced only by the git check, which is **not a
security boundary** (mode table and git check below).

| Vendor | CLI | Notable arguments |
|---|---|---|
| `claude` | `claude` | `-p --output-format json`, `--permission-mode plan` (read-only) or `auto` |
| `openai` | `codex` | `exec -s read-only|workspace-write`, `-C <cwd>`; on Windows also `-c windows.sandbox=unelevated` |
| `google` | `agy` | `-p`, `--mode plan` (read-only) or `accept-edits`, `--settings <json>`, `--log-file`; a very long prompt is passed as a file reference |

**Commands in `agy` runs.** In headless `accept-edits` mode `agy` denies every shell command unless it is allowed (the default
mode of 1.5.10 runs a command without a rule but cannot write), and `--mode plan` never runs commands. A Google run always gets `--settings '{"permissions":{"allow":["command(*)"]}}'` (that run only). So
`--read-only` alone is mode `plan` (no tests, no `git diff`); `--read-only --run-commands` is `accept-edits` with the allow
list (a reviewer that runs tests; read-only only by the git check); neither is an implementation run.
`--run-commands` and `--allow-command "<exact command>"` are Google only (exit 2 for other vendors). `--allow-command` is
repeatable and replaces the wildcard with `command(<cmd>)` for each given command. On Windows the rule must match the
command exactly ([platform/windows.md](platform/windows.md#agy-google)). An allow list that makes the command line too
long: exit 2.

**Git check (every vendor).** It catches common accidents and is **not a security boundary**, like the role guard's commit
check: ignored files, paths outside the repository, stashes and other refs are not looked at. It also sees every change in
the checkout during the run, other workers' included, so run read-only reviews while no other writer uses the checkout, or
in a separate worktree. Mission records (`docs/missions/`) are the exception: they may be updated while a review runs (below).

When `--cwd` is inside a git work tree, the launcher records before and after the run: `git rev-parse HEAD`, the symbolic
ref (`git symbolic-ref -q HEAD`, empty when detached), `git status --porcelain` (untracked files included) and a sha256 of
every listed file (at most 2000 files and 50 MB per snapshot; past that the check is partial and the report says so).
Results:

- HEAD or the branch moved: status `git_head_moved` (exit 7).
- With `--read-only`, the status listing or the content of a listed file changed (this includes overwriting a file that
  was already modified): status `wrote_files` (exit 8).
- With `--read-only`, a change of mission records sets no status by itself (another problem, such as a timeout, still
  decides it). The report gets one `WARNING: mission records changed during the read-only run (...)` line and `result.json`
  lists the paths under `mission_records_changed`. These are files under `docs/missions/` of the run's own work tree (not of a submodule) that were
  added, modified, deleted or staged, because the orchestrator and design workers update them while a review runs. A rename
  or copy, also one inside that folder, a path that is or goes through a link (hard links included), every change when the
  check is partial, and anything else unclear stay `wrote_files`; when other files changed too, both lines appear. Limit: a reviewer that itself writes only under `docs/missions/` gives this `WARNING`, not a failed status, so if
  nobody else edited the named files, the worker did. Not recognized: git's own index flags
  (`skip-worktree`), a record that a nested repository tracks as well, a symlink checked out as a text file, and a link made
  and removed during the run. A review whose subject is one of them read a moving text.
- The first two add an `ERROR:` line naming the change. If git itself fails the report gets `WARNING: git check unavailable (...)`
  and `result.json` gets `"git_check": "unavailable"`; the run is not failed for it. Outside a work tree, or without
  `git`, the check is skipped silently. The run folder and the state folder are left out.

**Control-plane check (every vendor).** The `git` check cannot see files git ignores, and the machine-local hook files are
exactly those. So the launcher also compares, before and after the run, the content hash of every control-plane path that
`git status` lists (`.claude/`, `.codex/`, `.agents/`, `AGENTS.md`, `CLAUDE.md`, the lists of the role guard; Python caches
and `.claude/worktrees/` are left out) and of these machine-local files: the hook files `.agents/hooks.json` and
`.codex/hooks.json`, and the setting files `.claude/settings.local.json`, `.claude/tagteam/models.local.json` and
`.claude/tagteam/bench.local.json`. It also notes whether a top-level control folder became a link. The snapshot is taken
after the agy hooks are copied into a worktree (above), so that copy is not a finding. Only a difference between the two
snapshots counts; an edit made before the run does not. Without git, or outside a work tree, the `git` check is skipped but
the named machine-local files and the link markers are still compared (the paths `git status` would list are not).

- A run without `--read-only` that changed a control-plane path or a hook file in its own checkout: status
  `control_plane_changed` (exit 10, subject to the order below) and an `ERROR: the control plane changed during the run
  (...)` line. The cause may be the worker or any other process in
  this checkout, **the orchestrator included**: do not edit the control plane yourself while a worker runs.
- A setting file that changed, or a hook file changed in a `--read-only` run, only gives a `WARNING:` line. Setting files
  change when the host writes an "always allow" approval, or when the collector updates the `available` lists in
  `models.local.json`. The scheduled daily run also writes CLI diagnostics under the state folder. A read-only run that changed another
  control-plane path gets `ERROR` if the git check also saw a write (`wrote_files`, exit 8), else a `WARNING`; it never
  gets exit 10.
- In a linked worktree the main checkout is compared as well, and a change there only warns (it may be someone else's).
- A file over 16 MiB is compared by size and modification time; the `WARNING` saying so appears when that marker is the
  same before and after (a changed marker is a change). A file of the run's own checkout that cannot be read is named in
  `WARNING: the control-plane check is incomplete`; the main checkout of a worktree gets no such warning.
- Limits: a change made and undone inside the run is not seen, and so are changes to files that git ignores and the lists
  above do not name. Like the git check, this is an accident check, not a security boundary. `result.json` keeps the list
  under `control_plane`.

**Codex hooks check.** After a clean exit of an `openai` run the launcher looks in the state folder for a new Codex role
record written since the start. None means the hooks did not run, or ran and could not write the record (an unwritable
state folder); the usual cause is that Codex skips project hooks until the project is trusted (the report quotes Codex's
own `Untrusted project-local configuration is disabled` line when it is there), but a missing record does not prove it. A
new record that cannot be read is treated like an unreadable sessions folder (`hook check unavailable`, below), not as
"hooks did not run". A missing record is status `hooks_not_run` (exit 11) with an `ERROR:` line that says to run `codex`
once in the project (in a linked worktree: the main checkout), trust it, then trust the hooks with `/hooks`; the worker ran
without the role guard, so review its changes. This holds in a linked worktree too: in a trusted project the hooks run
there and leave a record (Codex seems to load the main checkout's project configuration; unconfirmed); a worktree of a project
Codex does not trust is unconfirmed (it should leave no record and end `hooks_not_run`). If the sessions folder cannot be
read the report says `WARNING: hook check unavailable`. The check is made only when the CLI exited cleanly. [host: codex-cli
0.170.0 Windows, trusted project, linked worktrees under and outside the main tree, measured 2026-11-19 / re-test after a
Codex update]

**Model check.** After a clean exit the launcher compares the model that answered with the one requested, from `modelUsage`
in the Claude JSON, the `model:` line in the Codex stderr header, or the model label in the `agy` log. A model it cannot
confirm counts as a mismatch. This exists because sessions opened without a model ran on the wrong one.

**Environment of the child.** Besides `HARNESS_DELEGATE_RUN=1`, the child gets no variable that names another host:
`CLAUDECODE` and `CLAUDE_CODE_ENTRYPOINT` are removed unless the vendor is `claude`, and `ANTIGRAVITY_CONVERSATION_ID` unless
it is `google`, so a tool run inside a worker does not take the host for another CLI.

**Git worktrees and agy hooks.** When a `google` run starts in a linked git worktree of a checkout whose
`.agents/hooks.json` has the `tagteam` key, the launcher writes that key into the worktree's `.agents/hooks.json` before the
first git snapshot (other keys stay; the guard path is absolute, so the copy calls the main checkout's guard) and the report
gets `HOOKS copied to <path>`. If git tracks that file there, or it is a link, or cannot be read or written, nothing is
written and the report gets `WARNING: agy hooks not copied (...)`: the worker may then run without the guard. A run in the main
checkout, or outside git, copies nothing and says nothing.

**Output.** Records go to `runs/<id>/` in the state folder: `prompt.txt`, `started.json` (written before the CLI starts: the
launcher's pid, the start time, vendor, model, effort and timeout), `stdout.txt`, `stderr.txt`, `cmd.json`, `last.txt` (the
worker's final text), `result.json` (it holds `run_exit`, the launcher's own exit code; a Claude run that ended with JSON
output also keeps the CLI's whole-run accounting: `usage` with `input_tokens`, `output_tokens`, `cache_read_input_tokens`
and `cache_creation_input_tokens`, `total_cost_usd`, `num_turns` and `stop_reason`. Each is kept only when valid: integers
for the token counts and `num_turns`, a finite number for the cost, a string for `stop_reason`; `usage` is left out when
none of the four counts qualifies), `report.txt` (the report below,
written last, so a file that exists is complete), and `agy.log` for Google. The first line printed is `RUN <id> started
run_dir=...`, so a running worker's logs can be found. The report is `RUN <id> vendor=... model=... effort=... status=...
exit=... secs=...`, then `ACTUAL_MODEL: <model> (match)`, `EXHAUSTED:`, `ERROR:` or `WARNING:` lines where they apply
(`HOOKS copied to` or `WARNING: agy hooks not copied` among them), the `OUTPUT:` path of `last.txt`, and the first 4000
characters of the final text.

**Looking a run up.** The report goes to stdout only once, and a long command may leave the orchestrator's shell before it
ends (agy hands a command to the background after about ten seconds), so the stored report can be fetched again. The id is
the name after `RUN` in the first line, and the lookup works from any folder of the same repository, also in a later session:

- `run.py --status ID` prints the stored report and exits with the launcher's original exit code. If there is no report and the
  launcher process named in `started.json` is alive, it prints `RUN <id> running secs=<n> run_dir=<dir>` and exits **9**. If
  there is no report and that process is gone, it prints `RUN <id> ended without a report` and exits 6.
- `run.py --wait ID [--secs N]` does the same, but waits up to N seconds (default 8, at most 9) for the report, looking once
  a second. The limit is below the ten seconds after which agy moves a command to the background, so a call returns inside
  one wait; repeat it while it exits 9. [host: agy 1.5.10, measured 2026-11-18 / re-test after an agy update]
- `run.py --running` lists the launcher runs that may still be going, one line each
  (`RUN <id> running vendor=<v> model=<m> secs=<n> pid=<pid> run_dir=<dir>`), and exits 9 if there is one, else 0 with
  `no running runs`. It reads files only (no CLI is started) and takes no other option. It fails closed, because the
  `tagteam-update` skill uses it as a stop sign: a run counts until its report exists or its pid is known to be gone,
  however long it has run, so a reused pid keeps blocking; a run whose `started.json` is unreadable, has no usable pid,
  or whose pid cannot be asked, or a `runs/` folder that cannot be listed, prints `RUN <id> unknown <reason>` (or `RUNS unknown ...`)
  and exits 13 (9 wins if both occur). If nothing is going, check the listed `runs/<id>` and remove a damaged record by hand.
  A launcher registers `started.json` before it touches the checkout; sessions and subagents are not launcher runs and are not listed.
- `run.py --control-mark` stores the state of the control plane (every file under `.claude/`, `.codex/` and `.agents/` except Python caches, `.claude/worktrees/` and the state folder,
  `AGENTS.md`, `CLAUDE.md` and the machine-local hook and setting files) in `control_mark.json` in the state folder;
  `run.py --control-check` compares the present state with that mark and prints `CONTROL changed|added|removed <path>`
  lines (exit 14) or `CONTROL unchanged ...` (exit 0). It is for a worker the launcher did not start (a subagent, a
  session): mark before opening it, check when it returns. Both take only `--cwd`. One mark per state folder; the check
  never changes it, so mark only while no such worker is out (a later mark hides what an earlier worker changed).
  Without a usable mark of the same checkout, or when a control folder cannot be listed, the check exits 2. Not
  seen: empty folders, a change made and undone in between, the content behind a linked folder below the top level (the
  link itself and its target are recorded), a file over 16 MiB whose size and time did not change; an unreadable file
  gives a `WARNING` line and does not count as a change. Git-ignored files and setting files there count, so a change
  the host or the orchestrator made is reported too. Like the check around a run, it is an accident check, not a
  security boundary. (With these two options, an abbreviated `--c` no longer means `--cwd`: write options in full.)
- A bad or unknown id, or another option together with `--status`, exits 2. Whether the process is alive is asked of the
  operating system (on Windows through the Windows API: `os.kill` is not a liveness check there). A pid that the system
  reused for another program after the launcher died looks like a running worker until the run's timeout plus two minutes
  have passed.

| Exit | Status | Meaning |
|---|---|---|
| 0 | `ok` | |
| 1 | `cli_failed` | CLI failed; an error that is not a usage-limit message (for example a short-lived authentication failure) is this, not exhaustion; run it again |
| 2 | | usage, configuration or pre-run check |
| 3 | `exhausted` | the model's quota (pool) exhausted |
| 4 | `model_mismatch` | model differs or cannot be confirmed |
| 5 | `timeout` | timeout |
| 6 | `no_output` | the CLI exited cleanly with an empty answer (the report names any tools the CLI denied in headless mode); also `--status`/`--wait` on a run that ended without a report |
| 7 | `git_head_moved` | git HEAD or branch moved during the run |
| 8 | `wrote_files` | the work tree changed during a read-only run (the worker, or another writer in the checkout); a plain edit of mission records (`docs/missions/`) is only a `WARNING`, but a rename or copy there, a link, a partial check or an unclear case is still this status (above) |
| 9 | (`running`) | `--status`/`--wait`: the run has not reported yet; `--running`: a run may still be going |
| 10 | `control_plane_changed` | a write run changed the control plane (below) |
| 11 | `hooks_not_run` | a Codex worker's hooks wrote no role record (below) |
| 12 | `refused` | the CLI exited cleanly and the answer's first line starts with `REFUSED:` (the worker's refusal, AGENTS.md section 2) |
| 13 | (`unknown`) | `--running` only: a record, process or folder could not be judged, so a run may be going |
| 14 | (`control changed`) | `--control-check` only: the control plane differs from the mark |

When several apply, 3 wins, then 7, 10, 11, 12, 5, 4, 8, 1, 6.

`refused` is judged on a clean CLI exit only, from the first line of the answer (a leading BOM or blank space is ignored; the
text must be written `REFUSED:` as in AGENTS.md), for every vendor and for read-only runs. The report shows an `ERROR:` line with
the refusal; read the reason, it is often a blocked tool or a missing input, not a failed task. A first line `NEEDS_INPUT:` is a
normal question: the status stays `ok`, and that line is repeated in the report header so it is not missed.

## 8. Keeping the model list current

The collector refreshes CLI availability for the registered models. The router takes grades and pick order from the
distributed model file and any compatible project override.

    python3 .claude/tagteam/models_collect.py [--project DIR] [--timeout 60] [--refresh]
    python3 .claude/tagteam/models_collect.py --write-available [--timeout 60] [--refresh]
    python3 .claude/tagteam/models_collect.py --from-cache [--project DIR]
    python3 ~/.tagteam/bin/models_collect.py --daily [--timeout 60]

The collector asks `codex debug models`, `agy models` and `claude -p /model`. Claude Code lists model families, so its
availability is tracked per family. A normal run reads the shared CLI cache and fetches stale or missing lists.
`--refresh` fetches regardless of age. `--from-cache` uses only cached CLI results. `--write-available` updates
`models.local.json` for vendors whose results pass validation. The legacy `--weekly` flag runs the same job as `--daily`.

Collector diagnostics are written to `model-update.json` under the project state folder. They list CLI statuses and
model list differences, such as new CLI models or missing registered ones. Exit codes are 0 for success, 1 for a partial failure,
2 for usage or configuration errors, and 3 when every vendor CLI refresh fails.

### 8.1 Manual emergency update of project routing

Use this update when you need to revise the grades or selection order in an installed project before a new baseline is
available from tagteam. It uses the [Artificial Analysis Data API](https://artificialanalysis.ai/) for the registered model
and effort pairs. The same Python command works across supported hosts.

The script accepts only Intelligence Index v5.1. A cell gets the highest grade whose minimum its score reaches and whose
`grading.excluded` list in `models.json` does not name it: S 58, A 54, B 40, C 28, D without a minimum. The exclusions are
explicit cells: S is only for each maker's top model (Claude Opus 5.6, GPT 6.3 Astra, Gemini 4 Carbon) at high effort or
above; A excludes the model that serves B (Claude Sonnet, GPT 6.2 Sol, Gemini Helium), so A goes to a stronger model; C excludes each
maker's bottom model and Google's own models; D is only the bottom Claude or OpenAI model above low. B excludes
no model beyond the low cells. Low cells are excluded as well: where low would be the cheapest pick, the grade
takes the same model at medium, except when a higher grade already picks that medium cell; then it stays at low (at present only C
with Claude Sonnet 5.6, whose medium serves B). Claude Fable 5.2 is a
`candidate`: the script leaves its installed grades alone and the router never chooses it by itself. These are the conditions
of the current model set, chosen again at each model update, not permanent rules.
With the 2026-12-22 measurements no Google cell reaches S either (Carbon high scores 55), so at present Google's own models offer no S, C or D, and such a request normally goes to another
vendor. The agy stand-in `claude-sonnet-5-5@agy` (`fallback_only`) still qualifies for C, so it can serve a C request under
the stand-in conditions of section 5 (a used-up quota).

Get an Artificial Analysis API key and set `TAGTEAM_AA_API_KEY` in the terminal where you will run the command. In
PowerShell use `$env:TAGTEAM_AA_API_KEY = '<key>'`. In a POSIX shell use `export TAGTEAM_AA_API_KEY='<key>'`.
From the installed project's root run:

    python .claude/tagteam/update_models_from_aa.py

Use `python3` if that is your Python executable. The script validates the response and shows the project, the routing
changes and the file to review. It writes only the computed grades and selection order to
`.claude/tagteam/models.override.json`. Missing measurements for individual cells fall back to the distributed baseline.
An invalid or incomplete response, including a response with no matching measurements, leaves the current settings in place.
The script reads the key from its environment and keeps the source measurements in memory. Check the data provider's terms
before publishing settings derived from its data.

Check `git status --short -- .claude/tagteam/models.override.json` and
`git diff -- .claude/tagteam/models.override.json`. For a new file, inspect its contents or stage it and check
`git diff --cached -- .claude/tagteam/models.override.json`. Commit the override on its own to share it through the
project's Git repository. The router reads the override immediately in the current checkout. Other checkouts apply that
same override when they have the matching baseline. See [section 5](#5-the-router) for the file format.

To undo before committing, restore the previous contents or remove the override if the command created it. After
committing, use `git revert <update-commit>` to restore the previous routing settings.

### 8.2 Scheduling

    python3 install.py <project dir> --schedule [--dry-run]
    python3 install.py <project dir> --unschedule [--dry-run]

There is **one daily task per machine**, not one per project: every day at 09:00, running
`<python> ~/.tagteam/bin/models_collect.py --daily` in the folder `~/.tagteam/`. Its name is fixed: `tagteam-models`
(Windows Task Scheduler), the launchd agent `net.tagteam.models` (macOS, `~/Library/LaunchAgents/net.tagteam.models.plist`),
or a crontab line ending in `# tagteam-models` (Linux). A run refreshes each CLI list once, then updates the validated
`available` lists for registered projects. A vendor whose refresh failed keeps its previous list. A vendor with plan
`none` is excluded. An update replaces a recognized older weekly task and reports older or unverified tasks that remain.
The daily job writes a list only when it looks like a real answer: a CLI reply with no valid model id is a failed refresh
(cache and lists stay; a header row is not an id), and a list that names no id `models.json` knows for that vendor (a
registered model at one of its efforts, stand-ins included, or a built-in orchestrator id) is held whatever came before: the
previous ids and `checked` stay (with no previous list there is still none, so the vendor stays unknown), and the project's
run exits 1 with the reason in its `collect.log`.

Install, `--update` and `--schedule` (policy `weekly`) do four things, all under `~/.tagteam/registry.lock`:

1. Update the collector copy `~/.tagteam/bin/` (`models_collect.py` and `state.py`) when it is missing or incomplete, or this
   project's `COLLECTOR_SCHEMA` is not lower than the copy's. A project with an older collector never puts an older copy
   back; the installer says so and leaves the copy. A project whose collector is older than schema 3 (no `--daily`) is refused
   with an error, and its own older task is left as it is.
   If the shared collector was removed when the last project was unregistered, run scheduling with the current installer.
   An older installer predating schema 4 can recreate an older collector when there is no shared copy.
2. List the project in `~/.tagteam/projects.json`.
3. Register the machine task when it is missing (`--schedule` registers it again).
4. Remove this project's own task from an older install (`tagteam-models-<8 hex digits>`, `net.tagteam.tagteam-models-<8
   hex digits>`, or the crontab line ending in `# tagteam-models-<8 hex digits>`), after the machine task is in place and
   only when that task names this project. Other projects' older tasks are not touched; each goes when its project is
   updated.

Policy `off` and `--unschedule` take the project out of `projects.json` and delete its own older task. Explicit
`--unschedule` also deletes the project's own `model-update.json`, `model-update.applied` and `model-update.log`.
When no other project is listed they delete the machine task and `~/.tagteam/bin/`. The cache stays. If `projects.json` cannot be read, the machine task and the
copy stay, because other projects may depend on them. An unreadable `projects.json` found by install is moved aside as
`projects.json.corrupt` and a new one is started. `--dry-run` prints what would be done and changes nothing (on Linux the
crontab line, as `  crontab  <line>`). Setting `TAGTEAM_SKIP_SCHEDULER` (to anything) makes install and `--update` leave
the scheduler alone (CI, tests). `--check` reports the state (section 1.1).

All platforms run the same CLI-only job. It leaves any legacy machine-wide `cache/aa.json` in place.

On macOS and Linux a launchd or cron job gets only `/usr/bin:/bin:/usr/sbin:/sbin`, so the installer gives the job its own
`PATH`: the folders of the CLIs, of the runtime a CLI script needs (for example `node`), of the Python that runs the
collector, and those system folders. `--schedule` prints that PATH and runs each CLI's `--version` with it (a failure is a
WARN; with `--dry-run` it only says what it would run). launchd (`StandardOutPath`) and cron (a `>>` redirect) write the
job's output to `~/.tagteam/weekly.log`, so a failing run leaves a trace: without it cron mails the output, and a server
without a mail system loses it.

The check is on by default: install and `--update` apply it unless `## Project policy` in `AGENTS.md` has the line
`Model list check: off` (`weekly` or no line registers it). `--schedule` and `--unschedule` still work by hand.

### 8.3 The machine folder and the shared cache

All of it lives in `~/.tagteam/` (Windows `%USERPROFILE%\.tagteam\`); the environment variable `TAGTEAM_HOME` replaces
that folder and is made absolute once at the start of a run.

| Entry | Meaning |
|---|---|
| `cache/cli-<vendor>.json` | the vendor CLI's own list, its `--version` and the time fetched. Claude's is the list of model families; each project maps them to its ids |
| `cache/attempts.json` | the last attempt of each item with its time and result, failures included |
| `projects.json` | the registered projects: path, time added, and the last daily result (`at`, `exit`) |
| `bin/` | the collector copy the machine task runs: `models_collect.py` and `state.py`, nothing else |
| `refresh.lock`, `registry.lock` | lock files (below); never deleted |
| `weekly.log` | one line per daily refresh and per project, plus the job's own output on macOS and Linux (the name predates the daily job) |

- **Freshness.** CLI cache files written less than 6 days ago are fresh. A stale or missing list is fetched again. A
  failed refresh keeps the old list. The daily job and a manual run with `--refresh` fetch CLI lists regardless of age.
- **One fetch at a time.** A refresh holds an OS advisory lock on `refresh.lock` (`flock`, `msvcrt.locking`), so two
  sessions that start together fetch once; the other waits up to 5 minutes (polling every 5 seconds) and then reads the cache.
  The lock is released by the operating system when its process ends, however it ends. Every attempt is recorded in
  `attempts.json`: a run that began while another one was fetching and failed does not repeat the failed call, it reports that
  failure and keeps the old cache. `registry.lock` is the same kind of lock around every change of `projects.json`, taken by
  the installer and by the daily run.
- **Machine-level only.** The refresh looks the CLIs up by their default names on PATH (`claude`, `codex`, `agy`) and runs
  them in `~/.tagteam/`; no project's `models.json` decides what is cached. A project's comparison, registration and
  `plans` stay its own.
- **`--daily`** (and `--weekly`) refreshes the CLI cache, then passes CLI results to each registered project's
  collector. For projects with an older collector, the current machine copy refreshes availability and preserves the older project's
  proposal. The job logs each project's result and updates the registry.

## 9. When something goes wrong

| Symptom | Likely cause | Action |
|---|---|---|
| `start_session needs an explicit model and effort` | session opened without both | take both from `route.py`; a stored proposal started by `proposal_id` alone is allowed |
| `workers may not run git commit or git push` | worker tried to commit | the orchestrator commits; keep the worker's files and commit them yourself |
| the same message on the **agy orchestrator**, ending `role recorded as worker: the first model call had no user input` or `role unresolved: ...` | the guard recorded the interactive conversation as a worker, or lost the first decision | section 1.3, item 3 (delete the conversation's record, start a new conversation); if it names the state folder, fix the folder first (section 2) |
| `worker sessions may not open sessions` or `spawn subagents` | worker tried to delegate | do the split in the orchestrator |
| agy: every `run_command` is blocked, with a message from the hook (or none) | the guard cannot start or answer (no Python, wrong guard path, moved project, timeout) | section 1.3: `install.py <project dir> --update`, `--check --host agy`; or delete the `"tagteam"` key |
| `run.py --status`/`--wait` exits 9 | the run is still going | repeat `--wait`; read `runs/<id>/stderr.txt` if it never ends. `run.py` ends the worker itself when the `--timeout` given at launch has passed (default 1800 s); to stop it earlier, end the `run.py` process by hand and check that its CLI is gone |
| `RUN <id> ended without a report` (exit 6) | the launcher died before it could report (killed, machine restarted) | read the files in `runs/<id>/`; check the work tree with `git status`; launch again with a fresh brief |
| Router exit 3 or 4 | no vendor other than the author's can review at that grade (3), or no usable model (4) | start a review elsewhere or report it incomplete (3); check `plans`, `enabled`, `available`, `exhausted.json` (4); the result's `reason` names an inferred plan (`plan_inferred_free:google`) |
| Notice says "Check orchestrator cap" | router was not told the orchestrator's model or effort | pass `--orchestrator-model` and `--orchestrator-effort` |
| Launcher `model_mismatch` (4) | CLI used another model, or the model line was not found | read `runs/<id>/stderr.txt` and `cmd.json`; do not use the output as if it came from the requested model |
| Launcher `exhausted` (3), `git_head_moved` (7), `wrote_files` (8) | usage limit; a worker committed; the work tree changed during a read-only run (the worker, or another writer in the checkout), other than by plain edits of mission records | wait for `until` or let the router use a stand-in or another vendor; read the `ERROR:` line and review the diff (section 7) |
| Launcher `control_plane_changed` (10) | a write run changed `.claude/`, `.codex/`, `.agents/`, `AGENTS.md`, `CLAUDE.md` or a hook file (the worker, or another process in the checkout) | read the `ERROR:` line; check `git status` and `git diff` of those paths, restore what is wrong (section 9.1), and do not edit them while a worker runs |
| Launcher `refused` (12) | the worker answered `REFUSED: <reason>`: for example a hook or the sandbox blocked every tool, or the brief asked for something outside its limits | read the reason in the `ERROR:` line; fix the cause (a broken guard: `install.py --check`) or the brief, then run it again |
| Launcher `hooks_not_run` (11) | a Codex worker's hooks wrote no role record: usually the project or its hooks are not trusted; or the hooks ran and could not write it (state folder) | run `codex` once in the project, trust it, then the hooks (`/hooks`, section 1.2); `install.py <project dir> --check --host codex --live`; review what the worker changed |
| Automatic turn cannot open a session | host limit | open it on your next turn, or reuse a pool session by message |
| `tagteam: python3/python not found on PATH; tool calls are blocked ...` | no working Python for the Claude hooks | install Python 3.9+ (`python3`, on Windows `python`); a Windows Store stub does not count |
| `Claude Code did not run this command: the set-up that it runs before each command takes up nearly all that the shell on Windows accepts` | a session env file grew too large (section 6) | close the session and reopen it with `claude --resume`; if it is still refused, see [windows.md](platform/windows.md#git-bash) |
| `install.py` ends `.claude/settings.json: ... nothing was written` (exit 1) | the file is unreadable, not valid JSON, not the expected shape, read-only, or a link or hard-linked file | fix the file as the message says (a link: replace it with a plain copy); run again; nothing else was changed |
| `.claude/settings.json` lost a hook of yours, or got one you did not expect | the installer took out a handler it took for tagteam's (a command that is exactly a guard call), or another tool edited the file | the `backup` line of the run names the original in `.tagteam/backups/`; copy your handler back and report a wrong match; `git diff .claude/settings.json` shows the change |
| `tagteam-update` stops: `run.py --running` exits 9 or 13 | a launcher run is going, or a record or pid cannot be judged | wait for the run, or read the listed `runs/<id>`; a damaged or stale record that blocks forever is removed by hand (section 7) |
| `--check` reports `FAILED` | hook missing or changed, or no interpreter | read the line; `install.py <project dir> --update` (Codex: `--repair-hooks`, section 1.2), then `--check` again |
| Codex ignores a worker's `git commit` | hooks not trusted, or `python3` missing | `/hooks` in Codex (section 1.2); `--check --host codex` |

### 9.1 Recovering from a broken hook

If a change to a hook or to `.claude/settings.json` leaves Claude Code unable to work, repair it from a terminal, outside
Claude Code. **`git checkout <commit> -- <path>` overwrites that path's working copy, including uncommitted changes**: run
`git status` first. The paths must be tracked in git. Restore only the broken file, from a commit you know worked
(`git log --oneline -- <path>` lists candidates):

    git checkout <good commit> -- .claude/settings.json

The same works for `.claude/tagteam/role_guard.py`; for `.codex/hooks.json` prefer `--repair-hooks`; for agy see section 1.3
(`.agents/hooks.json` is git-ignored, so git cannot restore it). If you cannot tell
which file is broken, `git checkout HEAD~1 -- .claude .codex AGENTS.md` restores them all (assuming the previous commit
worked) and also reverts your own edits to `AGENTS.md` and the agent definitions. Then start a new session. The guard script
itself fails open: an internal error prints a warning and allows the action.

## 10. Model-compensation rules

Some rules exist only to correct one model's repeated mistake. Each ends with `[fix: <reason> / remove when <condition>]`.
List them with:

    grep -rn "\[fix:" AGENTS.md .claude .codex .agents

After a model change, check each against its removal condition and delete the rule when the new model no longer needs it.
Rules without the tag are harness structure and stay. Handling and rationale:
[design.md](design.md#8-model-compensation-rules).

## 11. Developing the harness

In this repository:

    python3 -m unittest discover -s harness/tagteam/tests
    python3 -m unittest discover -s tests

The first covers the router, launcher, hook and collector (with fake CLIs); the second covers the installer, including
the hook commands run in a real shell with fake interpreters. Both are expected to pass before a change is merged.

There is no uninstall command. Remove the installed files by hand, run `--unschedule` first for each project that is in
the weekly check (the last one also removes the machine task); `~/.tagteam/` keeps its cache and logs and can be deleted by hand.
