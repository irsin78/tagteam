# tagteam

A small harness for one developer who works with several coding-agent CLIs on the same project. One session, the
*orchestrator*, splits the work. Worker sessions design, implement and read. Changes are reviewed as their risk tier requires,
by a model of another maker. Only the orchestrator commits. Supported CLIs and their roles: [manual section
1](docs/manual.md#1-install-and-update).

What it adds to a project:

- One instruction file, `AGENTS.md`, read by every supported orchestrator CLI.
- A router that picks model and effort for each role from a grade table, so that a worker never silently runs on the
  wrong model.
- A launcher that runs another vendor's CLI as a worker and checks which model really answered.
- One hook that enforces the rules text cannot enforce: workers do not commit, push or open sessions, and a session is
  never opened without model and effort.
- Two skills: `cycle` (how the orchestrator runs a mission) and `tagteam-update` (how an installed project is updated
  from its tagteam checkout, when you ask).

It does not ship a service, a UI or a message relay (scope and known gaps: [docs/design.md](docs/design.md)).

## Before you install: warnings

- **Install and update overwrite harness-owned files**, in a plain run as well: `.claude/agents`, `.claude/skills`,
  `.claude/tagteam/` (including `models.json`) and `.codex/agents`; in `.claude/settings.json` they replace only tagteam's
  own hook handlers (your other hooks stay; the original is backed up first). Customizations in the overwritten files are lost. **Commit or back up your project
  first.** Put per-machine changes in `.claude/tagteam/models.local.json`.
- Kept as they are: `models.local.json`, `models.override.json`, the machine-local `.codex/hooks.json`, other keys of
  `settings.json`, and your `AGENTS.md` from the heading `## Project policy` down. An existing `AGENTS.md` without that
  heading is kept whole under a new one. An update removes the legacy benchmark file from the target project after
  installing the new router. [Manual section 1](docs/manual.md#1-install-and-update)
- The git check in the launcher and the role hook are accident checks, not a security boundary ([design section
  5](docs/design.md#5-enforcement)).

## Requirements

- Python 3.9 or newer (standard library only) and git.
- At least one supported orchestrator CLI; the others are optional, and a vendor whose CLI is missing is skipped by the
  router. Which CLI can do what: [manual section 1](docs/manual.md#1-install-and-update).
- Windows is the verified platform; macOS and Linux are checked on one machine each (Linux: a server without a desktop
  app); see [docs/platform/](docs/platform/windows.md).

## Quick start

Clone this repository, then install into your project (commands are written `python3`; on Windows use `python`):

    python3 install.py <project dir>
    python3 install.py <project dir> --check
    python3 install.py <project dir> --update

`--check` looks for the CLIs on PATH and feeds fake payloads to the installed hook; `--update` refreshes an existing
install. Then open the project in your orchestrator CLI and give it a mission; it follows `AGENTS.md` and the `cycle`
procedure. Fill
in the `## Project policy` section at the bottom of the installed `AGENTS.md` (verification commands, conventions, protected
scope, push mode).

The rules come in wording for one version control tool: `git`, `perforce` or `none`. The installer takes `--vcs`, else
the tool recorded by an earlier install, else it detects one. Detection never contacts the Perforce server from a git
work tree; a `P4CONFIG` file in the folder or above it makes it both, and the installer stops and asks for `--vcs` (only
when it detects). Outside git the server is asked only when `p4` is installed, a `P4PORT` is set and no `P4CONFIG` file
decided it. The wording goes into slots of `AGENTS.md` and into `cycle/vcs.md`; for Perforce the machine-local files are
listed in `.p4ignore` (whether Perforce reads it without `P4IGNORE` set depends on the client and server version;
`p4 ignores -v` shows the rules in effect, and `P4IGNORE` names the file when it is not read). The guard blocks a worker's `p4 submit`, `p4 shelve` and `p4 obliterate` whatever the tool. The Perforce commands in
`vcs.md` and the detection through `p4` have not been verified against a real server
([manual section 1](docs/manual.md#1-install-and-update)).

Some CLIs need a step of their own before they can be the orchestrator: trusting the project's hooks (a CLI may skip new
or changed hooks silently until you do) and, in a sandbox, permission for git writes and `run.py` launches
([manual section 3.3](docs/manual.md#33-codex-as-the-orchestrator),
[hook trust and moved projects](docs/manual.md#12-moving-a-project)). `agy` can orchestrate only in its interactive mode, with
its built-in orchestrator model ([manual section 3.4](docs/manual.md#34-agy-as-the-orchestrator),
[its hooks](docs/manual.md#13-agy-hooks)).
`python3 install.py <project dir> --check --host <cli>` checks files and hook handling (not trust); the optional `--live`
also runs the CLI once and uses tokens.

A daily check of the vendors' model lists is set up by install and `--update` unless the Project policy line
`Model list check: off` says otherwise. It is one task per machine, shared by all projects: every day it fetches the CLI
lists once into `~/.tagteam/cache/` and refreshes each registered project's `available` lists. Run
`python3 install.py <project dir> --schedule` or `--unschedule` to manage it by hand. [Manual section 8.2](docs/manual.md#82-scheduling)

## What is in this repository

| Path | Installed as | Purpose |
|---|---|---|
| `install.py` | (not installed) | install, update, check, schedule |
| `AGENTS.md.template`, `CLAUDE.md.template` | `AGENTS.md`, `CLAUDE.md` | the instruction file and a one-line import of it |
| `harness/claude/` | `.claude/` | hook settings, worker agent definitions |
| `harness/skills/` | `.claude/skills/` | the `cycle` and `tagteam-update` procedures |
| `harness/vcs/` | slots of `AGENTS.md`, `cycle/vcs.md` | version control wording for `git`, `perforce` and `none`; only one is installed |
| `harness/codex/` | `.codex/` | hook settings, worker agent definitions |
| `harness/agy/` | `.agents/hooks.json` | hook wiring for `agy`: only the `tagteam` key is written, per machine and git-ignored |
| `harness/tagteam/` | `.claude/tagteam/` | `route.py`, `run.py`, `role_guard.py`, `models_collect.py`, `models.json` |
| `harness/tagteam/tests/`, `tests/` | (not installed) | unit tests |
| `docs/` | (not installed) | manual, design, platform notes |

## Documentation

| Read | For |
|---|---|
| [docs/manual.md](docs/manual.md) | install and update, daily use, router, launcher (exit codes, read-only limits), model updates, recovery |
| [docs/design.md](docs/design.md) | principles, scope, enforcement and its limits, grading, known gaps |
| [docs/platform/windows.md](docs/platform/windows.md), [macos.md](docs/platform/macos.md), [linux.md](docs/platform/linux.md) | platform notes |
| [AGENTS.md.template](AGENTS.md.template) | the rules themselves and the term table |

## License

See LICENSE.
