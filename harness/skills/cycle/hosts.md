# Workers on each host

Part of the skill `cycle` (installed as `.claude/skills/cycle/hosts.md` and `.agents/skills/cycle/hosts.md`).
AGENTS.md and SKILL.md say what to do with a worker; this file says how on each host. The *host* is the
CLI the orchestrator runs in. Rules tagged `[host: ...]` record a measured limit of one host version;
when to re-test them after a host update is in AGENTS.md section 6. "Unconfirmed" marks behaviour that is not established yet: try it, and
record what happened in status.md.

Hosts known today, with the router's `--host` value: Claude Code desktop (`claude-desktop`), Claude Code CLI (`claude`),
Codex CLI (`codex`) and agy (`agy`). The launcher `run.py` runs the CLIs claude, codex and agy as workers. A host not
named here: AGENTS.md section 1.

## Launch kinds (`route.py --json`, field `launch`)

| `kind` | How to open the worker |
|---|---|
| `session` | `start_session` with the returned `model` and `effort`; the first prompt carries the line `HARNESS ROLE: DELEGATE`. `also` may offer a `subagent` alternative for a short mechanical task |
| `subagent` (`host: claude`) | the `Agent` tool with `subagent_type` = `agent`; the definition fixes model and effort |
| `subagent` (`host: codex`) | `spawn_agent` with `agent_type` = `agent`, a `task_name`, `fork_turns: "none"` and the brief as `message`. For `agent: "default"` also pass the returned `model` and `reasoning_effort` (the hook denies a spawn of any agent type other than a custom one without both); for a custom agent pass neither (the hook denies them, see Codex notes) |
| `run` | the returned `command` with `<PROMPT_FILE>` replaced by the brief's file. `escalate: true` means: request escalated permissions (Codex notes) or `BypassSandbox: true` on agy (agy notes 8) for this command |

The first line `run.py` prints is `RUN <id> started run_dir=...`; the run's logs are in that folder while it runs.

## Operations

| Operation | Claude Code desktop | Claude Code CLI | Codex CLI | agy |
|---|---|---|---|---|
| Open | `start_session` | `Agent` (definition), else `run.py` | `spawn_agent` (definition, or `default` with `model` and `reasoning_effort`); another vendor through `run.py` with escalation | `run.py` only, started with the orchestrator's `run_command` (`BypassSandbox: true` when the sandbox blocks `run.py`; each command may ask the user to approve; agy notes 2, 8) |
| Follow-up | `SendMessage` | resume the subagent | `followup_task` (starts a new turn of an idle worker); `send_message` only queues text and starts no turn | none: one-shot runs; relaunch with a fresh brief (routing policy) |
| Progress | sidebar | not visible until it ends; a run: `RUN <id> started` line and `run.py --status <id>` | `list_agents` (`running`, or `completed` with the last answer); `wait_agent` (10 s to 1 h) | `RUN <id> started` line and its run folder; `run.py --status <id>` |
| Wait | the worker's report arrives as a message | in the foreground the call returns; started in the background: the completion notice starts a new turn (a subagent's report arrives as a message; a run: `run.py --status <id>`; Claude notes 5) | in the turn: `wait_agent` for a subagent (a user message is answered during it); `run.py --wait <id>` for a run, which returns within its bounded wait (9 while running): repeat it, and a user message is taken up between calls at the latest (Codex notes 5) | the completion notice agy sends when its background command ends, or `run.py --wait <id>` (agy notes 3) |
| Stop | stop the session | - | `interrupt_agent` | `run.py` ends the worker when the `--timeout` given at launch has passed; to stop earlier, end the `run.py` process by hand |
| Later turns | automatic turns: try `start_session`; if refused, reuse the pool (Claude notes 1) | a turn started by a completion notice opens workers with `Agent` and `run.py` as usual (Claude notes 5) | resumed turns can spawn and follow up (Codex notes 6); in the interactive Codex CLI a finishing worker started no orchestrator turn while it was watched; the next user turn checks `list_agents` and `run.py --status <id>` (notes 5) | unconfirmed (agy notes 8) |
| Parallel writers | a worktree per session when needed | same | a subagent works in the orchestrator's workspace; give it a worktree inside the workspace in the brief, or use `run.py --cwd <worktree>` with escalation (unconfirmed) | `run.py --cwd <worktree>`; the launcher copies the `tagteam` hooks into it (agy notes 4) |
| Commit, branch, worktree | as usual | as usual | escalation request (Codex notes 9) | ordinary commands, or `BypassSandbox: true` when the sandbox blocks `.git`; each may ask the user to approve (agy notes 8) |
| Read-only review | `run.py --read-only` or a session | `run.py --read-only` | `run.py --read-only` with escalation (Codex notes 4) | `run.py --read-only` (`BypassSandbox: true` when the sandbox blocks `run.py`, agy notes 8) |

The *session pool* is made of the workers a follow-up can reach (row Follow-up): Claude Code desktop sessions, Claude Code
CLI subagents that can be resumed, and Codex subagents. `run.py` runs are one-shot and never pool members.

## Claude Code notes

1. `start_session` is refused in a turn that a worker's report started; `SendMessage` to an existing
   session works there. So open the pool on a user turn and reuse it later. [host: Claude Code desktop 2.1,
   measured 2026-11-17 / re-test after a host update]
2. A task sent by `SendMessage` does not pass the prompt hook, so the worker marker must be in the first
   prompt. [host: Claude Code desktop 2.1, measured 2026-11-16 / re-test after a host update]
3. The role hook rejects `start_session` without both `model` and `effort`, except an orchestrator's call that
   starts a stored proposal by `proposal_id` alone (no `model`, `effort` or `prompt`). A worker's `start_session` is
   always rejected. `run.py` launches are not checked by this hook.
4. Claude Code loads AGENTS.md through the line `@AGENTS.md` in CLAUDE.md. `install.py --check --host claude` covers
   both Claude Code desktop and the CLI.
5. A shell command started in the background and a subagent started in the background return at once. When each
   ends, the orchestrator gets a completion notice (the subagent's report arrives as a message), also after its turn
   has ended, and that starts a new turn. On the CLI such a turn opens workers with `Agent` and `run.py` as usual (a
   review run was started from a turn a subagent's report had started); on Claude Code desktop it is under note 1.
   [host: Claude Code CLI 2.1.340 Windows, measured 2026-12-09 / re-test after a host update]
6. On Windows Claude Code refuses Bash commands when the session's env file (`session-env/<session id>/*.sh` in
   the Claude config folder) is too large: with 7,000 bytes `echo ok` worked, with 7,200 it was refused. Just below
   that only longer commands are refused, which looks intermittent. The tagteam hooks made no difference.
   The prompt hook still runs in such a session. The role hook trims duplicated lines at session start and on
   each prompt. In the measurement a trim before the first Bash call of the process worked; it did not help a
   process that already refused, nor did the next prompt or `/compact`; reopening the session did. Tell the user
   to close the session and reopen it (`claude --resume`).
   Whether Claude Code ever reads the file again within a process is unknown. [host: Claude Code CLI 2.1.341
   Windows, measured 2026-12-10 / re-test after a host update]

## Codex notes

1. Start the Codex orchestrator in the main checkout. Its sandbox writes only inside the workspace, and the
   state folder `.tagteam/` is in the main checkout; a session started in a worktree needs `--add-dir <state
   folder>`. [host: codex-cli 0.170.0 Windows workspace-write sandbox, measured 2026-11-19 / re-test after a Codex update]
2. On Windows `run.py` passes `windows.sandbox = "unelevated"` to Codex itself (tagteam's default). `elevated` fails
   `codex exec` commands with `CreateProcessWithLogonW failed: 1385` on codex-cli 0.169.0 and works on 0.170.0 (one PC,
   `codex exec` only); interactive Codex with `elevated`: unconfirmed. `install.py --check --host codex` warns about
   `elevated`; the setting is the user's. [host: codex-cli 0.169.0 and 0.170.0 Windows, codex exec, measured 2026-11-18 /
   re-test after a Codex update]
3. A custom agent (`.codex/agents/*.toml`) runs on its definition's model and effort; `model` and
   `reasoning_effort` passed to `spawn_agent` are silently ignored for it, and honoured for `default`.
   The real model is recorded per subagent in `<state folder>/agents.jsonl`; compare it with the route.
   A project Codex does not trust loads none of its `.codex/agents` definitions: the same `spawn_agent` then behaves as
   for `default` (arguments honoured, parent sandbox). [host: codex-cli 0.170.0 Windows `codex exec`, measured
   2026-11-19 / re-test after a Codex update]
4. A subagent inherits the orchestrator's sandbox; `sandbox_mode` in an agent definition was not applied.
   A review that must not write goes through `run.py --read-only`. [host: codex-cli 0.170.0, measured
   2026-11-19 / re-test after a Codex update]
5. When the orchestrator's turn ends, subagents still running are interrupted (in `codex exec`).
   Wait for them with `wait_agent` before ending the turn. [host: codex-cli 0.170.0 exec, measured 2026-11-19 /
   re-test after a Codex update] In interactive Codex a subagent's completion arrived in the same turn while the
   orchestrator was in `wait_agent`. [host: codex-cli 0.169.0 interactive, measured 2026-11-18 / re-test after a
   Codex update] Whether a `run.py` worker survives the end of a `codex exec` turn is unconfirmed: let it finish.
   Interactive Codex CLI, driven by a local app-server stdio client on Windows: a user message sent during
   `wait_agent` was accepted, `wait_agent` returned at once and the answer began about 2 s later (once with a long
   wait, once with a 10 s wait). A subagent still running when the turn ended kept running and completed (twice);
   `list_agents` in the next user turn listed it (once). The shell call that started `run.py` returned after about
   10 s with the run still going (once). A user message sent during that shell call was answered in about 2 s
   (once). Another run survived the end of the turn and stored its report (once). `run.py --wait <id> --secs 5` on
   a running worker returned 9 after about 5 s (once). No finishing worker started an orchestrator turn while it
   was watched: 13-15 s after the subagent completed, about 54 s after the run's completion was confirmed. Codex
   Desktop was not measured. [host: codex-cli 0.174.0 interactive (app-server) Windows, measured 2026-12-09 /
   re-test after a Codex update]
6. In a turn resumed with `codex exec resume`, `spawn_agent` works and `followup_task` reaches a subagent of an
   earlier turn by its `task_name`, but `list_agents` does not show earlier subagents. Record each `task_name` in
   status.md. [host: codex-cli 0.170.0 exec resume, measured 2026-11-19 / re-test after a Codex
   update]

   The role guard reserves `followup_task` for the orchestrator. Workers can still report with `send_message`.
7. Subagents get no SessionStart or UserPromptSubmit hook, and the task text of `spawn_agent` reaches hooks
   encrypted; the hook knows a subagent by its `agent_id`, so a subagent is always a worker. [host: codex-cli
   0.170.0 (the UserPromptSubmit part: 0.169.0), measured 2026-11-19 (2026-11-17) / re-test after a Codex update]
8. The Stop hook does not run in every turn of `codex exec`. Nothing here depends on it. [host:
   codex-cli 0.170.0 exec, measured 2026-11-19 / re-test after a Codex update]
9. Inside the sandbox, `git add`, `git commit`, `git branch`, `git worktree add` and `run.py` failed (`.git` is
   protected; the nested Claude and Codex CLIs did not start), and so did temporary-folder access for `install.py
   --check` and the tests (`WinError 5`). Run them with an escalation request and a one-line justification. In
   interactive Codex each request goes ahead after the user's approval in the prompt: one per commit, branch, worktree,
   `run.py` launch and test run. With `codex exec --approve-for-me` an automatic reviewer approves them; that is not the
   user's approval. If the commit of a verified unit is refused, report
   the unit as verified but not committed. If a worker or review launch through `run.py` is refused, the unit
   is incomplete when its tier needs that review (AGENTS.md section 4). If the user's Codex rules (`rules/*.rules`) allow `git add`
   or `git commit`, those commands run without a prompt and outside the sandbox; the protection that is left is the
   tagteam hooks and `run.py`'s `git_head_moved` check (`install.py --check --host codex` warns when a rule allows
   `git commit` or `git push`). [host: codex-cli 0.169.0 Windows interactive (the rules case: 0.170.0),
   measured 2026-11-18 / re-test after a Codex update]
10. Codex trusts each hook entry by its definition; a changed or new entry is skipped silently until it is
    trusted again in interactive Codex. After `install.py --update` or `--repair-hooks`, open Codex in the
    project and trust the hooks. Changing a hook script needs no new trust. Trusting the project (`codex exec
    --trust`, or the question in interactive Codex) and trusting the hooks (`/hooks`) are two separate steps.
    In a project Codex does not trust, the project's `.codex/hooks.json` is skipped with the start line `warning:
    Untrusted project-local configuration is disabled.`, and no role record is written;
    `--dangerously-bypass-hook-trust` skips only the hook trust and does not stand in for the project trust. `run.py`
    reports this as `hooks_not_run` (exit 11; in a linked worktree too, note 12) and `install.py --check --host codex` warns when the project is not in
    `config.toml`'s trusted projects. [host: codex-cli 0.170.0 Windows, measured 2026-11-18 / re-test after a Codex
    update]

    `--check --host codex` can run the installed managed commands with synthetic events. `--live` also checks
    whether Codex recorded the session's worker role after a no-tool prompt. Live `PreToolUse` protection is
    reported as unverified by that check.
11. On macOS, `/usr/bin/git` inside the Seatbelt sandbox prints `xcrun: couldn't create cache file ...` on stderr but
    exits 0 and its result is right: do not read it as a failure. Whether a Homebrew git avoids it is unconfirmed. [host:
    codex-cli 0.170.0 macOS `codex exec`, measured 2026-11-19 / re-test after a Codex update]
12. In a linked git worktree the project's Codex hooks run although the worktree has no `.codex/hooks.json` (git ignores
    it): a `run.py` openai worker in a worktree under the main checkout and in one outside it writes its role record in
    the main checkout's `.tagteam/sessions/`, and a `spawn_agent` call is denied by the PreToolUse hook. Codex seems to
    load the main checkout's project configuration there (unconfirmed). This holds in a
    project Codex trusts; an untrusted project's worktree is unconfirmed (it should leave no record). `run.py` therefore
    judges `hooks_not_run` (exit 11) in a worktree as in the main checkout. [host: codex-cli 0.170.0 Windows, trusted
    project, measured 2026-11-19 / re-test after a Codex update]
13. Codex reads AGENTS.md directly.

## agy notes

agy is an orchestrator in its interactive mode only, with the built-in Orchestrator model. Every worker of the
harness is a `run.py` run (for vendor google, `agy -p`; the router returns `run` for every role): one-shot, no
follow-up. That is the harness's routing policy, not an agy limit. agy's own subagents are not harness roles (note 5).

agy has two quotas: one for Google's models and one for the other companies' models it serves (Claude Opus and Sonnet,
gpt-oss-120b). The harness records them as the pools `google` and `google-partner` in `exhausted.json`. The two Claude models
are registered as stand-ins `claude-opus-5-5@agy` and `claude-sonnet-5-5@agy` (`maker` claude, `fallback_only`): the router
picks one only when the pool `google` is exhausted for a google slot, or the vendor `claude` is exhausted for a Claude slot,
and the launch is a `run.py` run through agy. A Claude author is never reviewed by `@agy` Claude (independence is by maker).
An explicit role or task pin of an `@agy` id is allowed. gpt-oss-120b is not registered (its index is too low). Whether agy
shows the `@agy` models as `Claude Opus 5.5 (High)` for the `ACTUAL_MODEL` check, and what agy says when
`google-partner` runs out, are unconfirmed; record the first real answer here (manual section 5.1, 5.3).

1. A headless `agy -p` parent waits at most three minutes for a background command, so it cannot collect a worker
   that runs for minutes; agy as the orchestrator is therefore interactive only. [host: agy 1.5.10 headless,
   Windows and Linux, measured 2026-11-18 / re-test after an agy update]
2. The built-in Orchestrator model plans (the agy TUI labels the planner "Neon", "Carbon" or "Argon"; the label is a UI
   text, not a measurement) and hands the plan to an execution model inside the same conversation. `agy models` (1.5.20)
   lists three ids, `gemini-pro-orchestrator-neon` "Orchestrator (Neon)", `gemini-pro-orchestrator` "Orchestrator
   (Carbon)" and `gemini-pro-orchestrator-argon` "Orchestrator (Argon)". In 1.5.12 the interactive `/model` list offered only Neon, and
   a session on it runs on `neon` (`agy-models.jsonl`). Pass the id of your own conversation as `--orchestrator-model`:
   read the most recent non-executor line for your `cid` (the `ANTIGRAVITY_CONVERSATION_ID` of your shell) in
   `.tagteam/agy-models.jsonl`, ignoring execution models such as `gemini-flash-worker-agy`. If it matches an
   `orchestrators` id in `models.json` (or a short planner label `neon`/`argon`/`carbon` ->
   `gemini-pro-orchestrator-neon`/`gemini-pro-orchestrator-argon`/`gemini-pro-orchestrator`), pass that built-in id with
   no `--orchestrator-effort`; if it is a registered model with a trailing `-<effort>` suffix (for example
   `gemini-4-neon-high`), split it into `--orchestrator-model gemini-4-neon --orchestrator-effort high`. Without such a
   line, ask `agy models` or the user.
   For the harness that whole conversation is one orchestrator, so the execution side does the
   orchestrator's work: routing, `run.py` launches, comparing a report with the diff, commits. The execution side
   is `gemini-flash-worker-agy`, a Flash-class model, and it alternates with `neon` every turn; whether a long or complex
   mission does the same is unconfirmed. The model takes no effort: `--effort` is refused as not adjustable and
   `/effort` says so for `neon` too (whether `--effort` is rejected for `neon` is unconfirmed), so pass no
   `--orchestrator-effort`. [host: agy 1.5.10 and 1.5.12, measured 2026-11-18 and 2026-11-19 / re-test after an agy
   update] The harness therefore adds:
   - Rule: the plan launches every implementation unit through `run.py`; the execution side edits only mission
     records (status.md) and makes no small fix itself.
   - The review brief asks the reviewer to compare the worker's `CHANGED` with `git diff`.
   - Rule: as on every host (SKILL.md section 6), a review of the orchestrator's own change (mission records) passes
     `--author-vendor google --grade <the unit's difficulty>`, never the model and effort (the effort is fixed and would
     set the grade). With the built-in Orchestrator model `--author-model <its Orchestrator id> --grade <the unit's
     difficulty>` is the same request. A worker's change is reviewed at the worker's own grade as before.
   - The role hook appends `{ts, cid, model}` to `<state folder>/agy-models.jsonl` whenever a conversation's model
     changes, so the user and the next orchestrator can see which model did what.
   - If this is not enough, the user can pick one model (for example `gemini-4-neon`) instead of the Orchestrator
     model; it is an alternative, not the default, and has its own weekly limit. The orchestrator then passes the real
     model and effort to the router (`--orchestrator-model gemini-4-neon --orchestrator-effort <effort>`) instead of
     the Orchestrator id. The "no direct fixes by the execution side" rule remains active across
     all `--host agy` sessions because even a single-model selection such as `gemini-4-neon-high` can hand execution to
     a separate model under agy's plan/execute flow.
3. `run_command` hands a command to the background after about ten seconds, and `WaitMsBeforeAsync` does not lengthen
   that. When the command ends, agy delivers its output as a completion notice. For a `run.py` worker that takes
   longer, wait for the notice, or call `run.py --wait <id>` (it returns within nine seconds; exit 9 means the run is
   still going) and repeat; `run.py --status <id>` prints the stored report at any time, also in a later session.
   [host: agy 1.5.10 headless, Windows and Linux, measured 2026-11-18 / re-test after an agy update]
4. Hooks live in `.agents/hooks.json`, in the `tagteam` key. The file is per machine because the guard path in it is
   absolute; `run.py` copies the key into a git worktree before it runs a google worker there. agy runs a hook
   command with `cmd /c` on Windows and `sh -c` on Linux, in the folder `.agents`. A PreToolUse hook that fails
   (exit code 1 or 2, invalid JSON, timeout) or prints nothing blocks the tool; a failing SessionStart or PreInvocation
   hook does not stop the session. So the guard answers `ask` (the user's permission rules decide) on an internal
   error, the hook is matched to `run_command`, the delegation tools and the edit tools (`write_file` and `edit_file`,
   argument `Path`), and a guard that cannot start (no Python, a wrong guard path) blocks exactly those tools, edits
   included: agy cannot repair its own hooks, so recover from a terminal or another editor (manual section 1.3). A
   worker's edit of the control plane is denied (in the main checkout, a linked worktree and its subfolders) [host: agy
   1.5.12 Linux headless and Windows headless, measured 2026-11-19 / re-test after an agy update]; every other edit, and the orchestrator's,
   is `ask`. With allow rules for both edit tools, `ask` adds no prompt and does not block the edit [host: agy 1.5.12
   Windows interactive, measured 2026-11-19 / re-test after an agy update]; on other platforms, and without allow rules,
   that is unconfirmed. [host: agy 1.5.10 to 1.5.12 Windows and Linux (hook behaviour), measured 2026-11-18 and 2026-11-19 /
   re-test after an agy update]
5. agy's own subagents (`invoke_subagent`) take a model tier and no effort, so they cannot meet AGENTS.md section 1
   and are not used for harness roles. A subagent that the orchestrator starts opens a new conversation whose first
   model call has no user input; the guard records that as a worker, so it can neither commit nor delegate. The
   orchestrator's own `invoke_subagent` gets `ask`. A subagent inherits `HARNESS_DELEGATE_RUN=1` from its parent's
   environment. The other delegation tool names (`define_subagent`, `run_workflow`, `swarm`) come from agy's change
   log and are unseen. In an interactive session on Linux the subagent's `run_command` waits for an approval for 60
   seconds and then times out, which ends the subagent with `REFUSED`: a user who is busy elsewhere makes the subagent
   fail [host: agy 1.5.12 Linux interactive, measured 2026-11-19 / re-test after an agy update]. On Windows interactive
   the subagent's commands ran without that timeout [host: agy 1.5.12 Windows interactive, one session, measured
   2026-11-19 / re-test after an agy update]. [host: agy 1.5.10 to 1.5.12 (the role handling), measured 2026-11-18 and
   2026-11-19 / re-test after an agy update]
6. A headless agy in `accept-edits` mode denies a shell command that no allow rule covers, whatever a hook answers, so
   `run.py` gives a google worker `--settings` with its own allow list (it replaces the user's list for that run). In
   the default mode a command runs without a rule but cannot write, and `--mode plan` runs no commands; Windows needs
   an exact allow rule (windows.md). [host: agy 1.5.10, measured 2026-11-18 / re-test after an agy update]
7. Git Bash rewrites an argument that starts with `/` (for example `agy -p /permissions`); prefix the command with
   `MSYS_NO_PATHCONV=1` (windows.md).
8. Interactive agy (observed once on Linux and once on Windows):
   - the first model call of the orchestrator's conversation carries the user's input, so the guard records the
     orchestrator as an orchestrator (role `orchestrator`, no `basis`);
   - a long `run.py` worker goes to the background after about ten seconds, and `run.py --wait <id>` and the completion
     notice both come back in the same turn without user input;
   - the planner and the execution model alternate each turn (`agy-models.jsonl`);
   - `ask` opens approval prompts, several per mission (how many: unconfirmed), and "always allow" does not stop them.
     An agy orchestrator therefore needs the user present for the whole mission to approve commands.
   [host: agy 1.5.12 Linux interactive, measured 2026-11-19 / re-test after an agy update]
   On Windows interactive, the same points held for the role of the orchestrator, the long `run.py` worker and the
   alternating models, and:
   - `run_command` runs in a sandbox by default that cannot write the work folder or `.git` (a commit fails with a
     permission error on `index.lock`). Read-only commands, `route.py` and the tests run inside it. Launch `run.py` and
     `git commit` with the tool argument `BypassSandbox: true`: a `run.py` started inside the sandbox did not get going.
     Whether Linux interactive does the same is unconfirmed (there `run.py` and commits ran without it);
   - the user recalled approval prompts on the `BypassSandbox: true` commands; whether every such call asks, how many
     a mission needs and what "always allow" covers are unconfirmed;
   - the opening screen of the interactive `/hooks` view lists a count per event type, not hook names, and SessionStart
     is not listed as a type although it runs; the detail screens were not looked at.
   [host: agy 1.5.12 Windows interactive, one session, measured 2026-11-19 / re-test after an agy update]
   On macOS interactive, inside the `run_command` sandbox `agy` CLI fails with
   `open ~/.gemini/antigravity-cli/installation_id: operation not permitted`, so `run.py` launches require
   `BypassSandbox: true` on macOS too (matching Windows).
   [host: agy 1.5.25 macOS, measured 2026-12-06 / re-test after an agy update]
   Unconfirmed; record what happens in status.md the first time it matters:
   - whether "always allow" also covers the same command with other arguments;
   - whether an interactive agy in an untrusted folder loads `.agents/hooks.json` (headless runs do) and whether it asks
     for trust first;
   - whether `ask` on the orchestrator's `invoke_subagent` opens a prompt;
   - what the edit tools (`write_file`, `edit_file`) do when no allow rule covers them (for example `toolPermission`
     `request-review` with an empty allow list): known only with allow rules for both tools (note 4), so whether the
     hook's `ask` adds a prompt or blocks the edit for such a user is unconfirmed.
9. Start an agy orchestrator in the main checkout, as with Codex note 1. The hooks file `.agents/hooks.json` is
   machine-local and git-ignored, so a linked worktree has none; `run.py` copies the `tagteam` key there before it runs a
   google worker, but an agy session started by hand in a worktree is expected to run without the tagteam hooks and
   therefore unchecked (unconfirmed for an interactive session). `install.py` has no code for a
   linked worktree: it would treat the worktree as a project and re-apply every harness file in it, so no command is
   suggested; use the main checkout. [host: agy 1.5.12 Linux headless, worktree without a hooks file, measured 2026-11-19;
   the interactive worktree case: unconfirmed / re-test after an agy update]
