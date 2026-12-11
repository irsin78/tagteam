---
name: cycle
description: "Orchestrator procedure for a multi-unit mission - mission folder, spec gate, session pool, briefs, checking returns, batched verification, commits, failure handling and resuming after compaction. Load it in the orchestrator when a mission has more than one unit or needs a design step. Do not load it in a worker, for a single small fix, or for questions and reading; there, act directly. Every delegated unit costs tokens (a brief, a worker re-reading code, a check of its result), so delegate only when that is cheaper than doing the work."
---

# The orchestrator cycle

Terms are defined only in AGENTS.md (section 6). The user's instructions override this skill.
How to open, follow up, watch and stop workers on each host: [hosts.md](hosts.md) (same folder).
Read `vcs.md` (same folder) at mission start; on isolation, return checks, commits or approvals it wins over this file.

## 0. Host check (mission start)

- Name the host (`claude-desktop`, `claude`, `codex` or `agy`) and pass it to the router as `--host`.
- Run `install.py <project> --check --host <host>` (the installer knows `claude`, `codex` and `agy`: on `claude-desktop`
  pass `--host claude` to it, and `claude-desktop` to the router) from the tagteam checkout (an installed project has no
  `install.py`). The checkout is the `checkout` in `.claude/tagteam/install.local.json` (a relative path is from the
  project; a linked worktree has no such file, so read the main work tree's). If the file is missing or the path has
  no `install.py`, ask the user once; if they do not know it, skip the check, say so and record it in status.md.
  Parts it could not check are reported as unverified; say so to the user instead of assuming they work. If
  `.claude/tagteam/install.json` is older than the checkout (the check says so, or the session-start line does),
  suggest the skill `tagteam-update` to the user; do not run it unasked.
- Codex: tell the user in one line that commits, branches, worktrees and `run.py` workers (other vendors,
  reviews) each ask for approval of an escalated command, and roughly how many the mission needs
  (hosts.md, Codex notes 9). A commit refused after verification leaves the unit verified but not
  committed. A refused worker or review launch leaves the unit incomplete when its tier needs that
  review (AGENTS.md section 4).
- agy: use it as the orchestrator only interactively, with the Orchestrator model. It has more than one id
  (`gemini-pro-orchestrator-neon`, `gemini-pro-orchestrator`, `gemini-pro-orchestrator-argon`): pass the id of your own conversation, and no
  effort. In `.tagteam/agy-models.jsonl` read the most recent non-executor line for your `cid` (the
  `ANTIGRAVITY_CONVERSATION_ID` of your shell), ignoring execution models such as `gemini-flash-worker-agy`: if it matches
  an `orchestrators` id in `models.json` (or short planner label `neon`/`argon`/`carbon` ->
  `gemini-pro-orchestrator-neon`/`-argon`/`gemini-pro-orchestrator`), pass that built-in id with no `--orchestrator-effort`;
  if it is a registered model with a trailing `-<effort>` suffix (e.g. `gemini-4-neon-high`), split it into
  `--orchestrator-model gemini-4-neon --orchestrator-effort high`. Without such a line, ask `agy models` or the user. If the user chose a single model such as `gemini-4-neon` instead, pass that model and its effort:
  `--orchestrator-model gemini-4-neon --orchestrator-effort <effort>`. Its commands may each ask the user for
  approval, so the user has to be present for the whole mission; say in one line roughly how many to expect
  (route, `run.py` launches, tests, commits; hosts.md, agy notes 8). On Windows and macOS interactive, `run.py` launches
  and commits need `BypassSandbox: true` when the sandbox blocks them; whether every such call
  asks, how many a mission needs and the reach of "always allow" are unconfirmed. The execution side of that model may be a weaker
  model: follow hosts.md agy notes 2.
- Record the host in status.md.

## 1. Mission folder

- `docs/missions/<purpose>/intent.md`: problem, goal, scope, non-goals.
- `docs/missions/<purpose>/spec.md`: observable behavior, units, acceptance criteria, verification.
- `docs/missions/<purpose>/status.md`: written only by the orchestrator, updated on every state change. A new
  orchestrator reads it whole, so it has two parts, in this order:
  - **Current state**: the host; one row per open unit (unit, worker session, model/effort, worktree/branch, state
    (queued, running, returned, verified, committed, blocked), reviews, last commit); what runs now, with its ids; open
    decisions; the next step.
  - **Summary of earlier work**: per finished phase or topic a few lines: what was done and the result, decisions with
    their reason, accepted limits, what is still unverified, the last commit, and where the detail is. It must be enough to
    continue without the detail.
  Rewrite both parts in place; do not append a log. When a phase ends, or the file passes about 400 lines or 40 KB (a
  judgement: the point to tidy up, not a cap), first write the summary, then move the finished entries unchanged to
  `status-history-<YYYY-MM>.md` in the same folder. Never drop an open item, a user decision, an accepted limit or an
  unverified result from status.md, even when it stays longer than that. The history file is only added to, and read
  only where the summary points to it.
- Design documents from the design session also go in this folder.
- Small, low-impact changes may proceed on a spec confirmed in conversation, without files.

## 2. Spec confirmation gate

- Show the user the spec (or its changed part) and wait for confirmation before any
  implementation. Record the confirmation date at the top of spec.md.
- After confirmation, continue unit by unit to acceptance without asking again.
- A change to scope or acceptance criteria needs a new confirmation.

## 3. Open the session pool (at the start of a phase)

Open everything the phase needs on the user turn that starts it. If a new worker is needed
later, try to open it; if the host refuses, reuse a pool worker by a follow-up, or ask on the
next user turn. Try once per phase and note a refusal in status.md. The limits per
host are in hosts.md. [host: Claude Code desktop 2.1 refuses start_session in turns started by
a worker's report, measured 2026-11-17 / re-test after a host update]
- One worker per role needed now: usually one design worker and one or two implementation
  workers. A small mission with little design: the orchestrator designs, no design worker.
- Open each worker the way the router's `launch.kind` says (`session`, `subagent` or `run`;
  hosts.md). On Claude Code desktop, `also` may offer a subagent: a mechanical edit, or a task
  that will clearly end soon, may go there; its progress is not visible until it returns. When
  you cannot tell how long a unit will take, use a session, which the user can watch and steer.
  Reuse a pool worker with the right model before opening a new one; do not open one per task.
- Each worker gets a fixed `model` and `effort` from the router (AGENTS.md section 1) and
  keeps them for the whole mission; switching models discards the prompt cache.
- The first prompt of every session contains the line `HARNESS ROLE: DELEGATE`. It cannot
  be added later by message. A Codex subagent is a worker by its `agent_id`; put the line in
  its brief anyway, and spawn it with `fork_turns: "none"` so it does not inherit the
  orchestrator's conversation.
- Waiting depends on the host. Codex: a finishing worker started no orchestrator turn while it was watched
  (hosts.md Codex notes 5), so keep waiting in the turn. For subagents use `wait_agent`; a user message is served
  during it: answer it, then go on waiting. For a `run` worker use `run.py --wait <id>`, which returns within its
  bounded wait (9 while running): repeat it, and a user message is taken up between calls at the latest. Only in
  the interactive Codex CLI (measured on Windows, hosts.md Codex notes 5) may the turn end with workers still
  running: first record them in status.md (`task_name`s, run ids), then tell the user in one line that they keep
  running and that a message from the user is needed to continue; on the next user turn check once with
  `list_agents` and `run.py --status <id>`. On Codex Desktop or any other client, and in `codex exec`, wait before
  ending the turn (in `codex exec` running subagents are interrupted when the turn ends, and whether a `run`
  worker survives is unconfirmed).
  agy: never end the turn without the result (the last bullet of this section).
  Claude Code: a worker's report or completion notice also arrives after the turn has ended and starts a
  new turn (hosts.md Claude notes 5), so do not hold the turn open to wait (AGENTS.md section 3). The same
  holds for every command started in the background, such as a build or a test run. Claude notes 5 names the
  client and the kinds of launch the notice was measured for; for any other, end the turn all the same and tell
  the user in one line that a message from them continues the work:
  - Open so the call returns at once: a `run` worker as a background command of the shell tool, a subagent
    in the background where the tool offers that; any other command expected to take longer than about a
    minute (a build, a test run) as a background command too. A shorter one may run in the foreground; if
    it comes back still running, do not wait for it either.
  - While workers or background commands run, do what does not depend on them: another unit with no shared files, checking a
    returned unit, a review.
  - When only waiting is left, record in status.md what is running (the worker; for a `run` worker its run
    id from the first output line, `RUN <id> started run_dir=...`; for another background command its task
    id and output file), tell the user in one line what is
    running and what happens when it returns, and end the turn. No tool call and no script blocks on
    what runs, even if the same call also does other work: no sleep loop (also inside one script), no
    repeated reading of a log or output file, no polling of the worker list, no repeated `run.py --wait` /
    `--status`, no awaiting a long command in the foreground, even if the host's own tool guidance recommends
    waiting inside a script. Ending the turn here is not stopping the work: the completion notice resumes it.
  - On a user turn that arrives while workers run, answer the user first, then check once, not in a loop:
    each run id recorded in status.md with `run.py --status <id>` (it prints the report, or `running`),
    and the host's worker list for subagents; a background build or test run by one read of its output file.
  - A run is kept in the state folder of its `--cwd` (else of the folder it was launched from), and
    `run.py --status` looks in the state folder of the folder it is called from: call it from the same
    repository (a linked worktree shares the main checkout's state folder; `run_dir` shows the place).
- Writers that run at the same time: AGENTS.md section 3, item 4; the tool's details are in `vcs.md`.
- Record each worker in status.md (Codex: its `task_name`, which a resumed turn needs).
- Later units reuse the pool by a follow-up (`SendMessage`, Codex `followup_task`; hosts.md).
  This applies to sessions and subagents only. A `run` worker is one-shot: for a later unit,
  launch it again with a fresh brief that carries the context it needs. If the pool runs short, tell the user in one line which worker is needed and why, and
  continue independent work.
- Leave `run.py --timeout` at its default. A shorter limit can end the worker in the middle of its work (the run
  ends as `timeout`, with no report from the worker); when a unit must be bounded, say the limit in the brief so the worker can plan for it.
- For sessions and subagents, prefer a follow-up when the worker already has useful context, above all for findings
  on its own change: reuse can save the file reads. Consider a fresh worker when a short brief would be cheaper than
  carrying a long, mostly unrelated history: after a long idle time a cache miss can make a large history more
  expensive to process, and compaction can omit details the next unit needs. The launch and refusal rules above
  apply to that new worker.
- On agy a `run` worker may outlast the shell's wait. agy hands a command to the background after about ten seconds and
  delivers its output as a completion notice when it ends; wait for that notice, or call `run.py --wait <id>`
  (within nine seconds; exit 9 means still running) and repeat. Never end the turn without the result.
  [host: agy 1.5.10, measured 2026-11-18 / re-test after an agy update]

## 4. Brief format

Every brief (first prompt or follow-up message) contains:
1. Goal: the unit and why, with a pointer to intent.md / spec.md / the design document.
2. Output format: CHANGED / VERIFY / NOTES, or NEEDS_INPUT / REFUSED (AGENTS.md section 2).
   A design session reports the design document path instead of CHANGED.
3. Tools and materials: files to read first, interfaces to keep, work folder.
4. Scope boundary: files the worker owns; everything else is read-only.
5. Verification: exact commands to run before reporting.

Keep briefs short; point to files instead of pasting them. New instructions go in the
latest message, not in edits to earlier context.

## 5. Handle a return

- The report is a claim. Compare CHANGED with the actual diff (commands: `vcs.md`) and VERIFY with what you can rerun
  cheaply. [fix: Fable's change summaries omitted small edits / remove when reports match diffs across a mission without misses]
- Unexpected files, control-plane edits or a moved HEAD: stop that unit and inspect history
  before any recovery. Never reset blindly or revert unrelated work.
- A subagent or session worker gets no control-plane check from the launcher (a `run` worker does). Run
  `run.py --control-mark` while no such worker is out, then open them, and run `run.py --control-check` on each
  return: exit 14 lists what changed since the mark, machine-local hook and setting files included. Treat it as a
  control-plane edit (above) by one of the workers out since the mark, unless the change is your own or the
  host's (an "always allow" approval). There is one mark per state folder: never mark again while a worker is
  still out (the new mark would hide its edits); mark again only when all have returned. A WARNING line or exit
  2 means the check is incomplete: look at those paths yourself. The mark covers one checkout: give both
  commands the same `--cwd`, and check a worker in another worktree by its own diff instead.
- The model a worker really ran on: `run.py` prints `ACTUAL_MODEL`; a Codex subagent's is in
  `<state folder>/agents.jsonl`. If it differs from the route, redo the unit through `run`.
- A `run` worker's report can be fetched again: the id is in the first line, `RUN <id> started`; `run.py --status
  <id>` prints the stored report and the launcher's exit code. A `run` worker started in the background is read
  that way, not from the text of its completion notice.
- Small finishing touches the orchestrator may do itself (AGENTS.md section 2 exception);
  anything larger goes back to the same worker with the delta only.
- Update status.md.

## 6. Verification and review (AGENTS.md section 4)

- Tier 0: no model review; the affected checks and the comparison of section 5, and one line in status.md saying why the
  unit is Tier 0. When unsure, the higher tier.
- Tier 1 and 2: a review by another maker at the author's grade (router `--role review` with that grade; never a higher one up front).
  The orchestrator's own change (a direct fix, mission records) is reviewed at that change's difficulty, the grade a worker
  would have been routed at: pass `--author-vendor <the maker of your model> --grade <grade>`, not your own model and effort, on every host.
  Tier 1: one review when the unit returns. Tier 2: before
  anything builds on the unit; after a review with a blocker, fixes and another review, until a review has none.
- Record every review in status.md: run id, reviewer model, blockers and should-fixes, how many were applied.
- Cut points: before the next unit builds on a result, and before merging a branch. At
  a cut point run the full test suite once. Name the units a review covers so a failure can be traced.
- Give the reviewer: the acceptance question, the changed hunks, needed interfaces and
  the spec; not whole trees or logs.
- On an agy host the comparison of section 5 may have been made by a weaker model: add to every review brief
  "compare the worker's CHANGED with the actual diff", naming the diff command of `vcs.md`.
  The review starts from the author's grade, as on every host (the agy orchestrator's own change: hosts.md, agy notes 2).
- A review run that ends `hooks_not_run` means no role record appeared, so the role guard may not have run. Use its
  findings only if the run completed, `result.json` has `"model_match": true` and `"git_check": "ok"` (not `partial`, `unavailable` or
  `skipped`), the report shows no `wrote_files`, `git_head_moved` or control-plane diagnostic, and it contains the
  review itself, not a first line `REFUSED:`; then record the
  unit as reviewed without the guard in status.md. Otherwise ask the user to trust the project and its hooks in
  Codex and rerun the review before marking the unit reviewed.
- Keep the next unit running while a review or the full suite runs, when they share no files. Mission records may be
  updated while a read-only `run` worker runs in the same checkout: the report names them in a `WARNING` (the first five;
  all of them: `mission_records_changed` in `result.json`), and you check that the edits are yours or your design worker's. Do not edit a document that is itself under review, and nothing else
  in that checkout (`wrote_files`).
- Send the findings back to the worker that wrote the change (it already has the context);
  the orchestrator then checks the new diff (Tier 2: the next review does). A blocker still open after the fixes:
  section 8, Failure. A finding you accept as a limit: record the decision (code comment or
  document, and status.md); it no longer counts as a blocker.

## 7. Merge and commit

- Commit per verified unit or batch, explicit paths only (merging and commands: `vcs.md`). Workers never commit.
- Push according to Push mode in Project policy; report what was committed and pushed.

## 8. NEEDS_INPUT, failure, exhaustion

- NEEDS_INPUT: answer from the spec and design if they settle it. Otherwise ask the user and
  keep independent units running.
- Failure: send the cause and the failing check back once. When the same cause fails twice, raise one step (a higher
  effort, or the next grade; AGENTS.md section 4, the user's consent first for grade S) and try once more; if that fails
  too, report the unit as blocked with evidence. Never raise a grade or effort before a run at the routed grade failed.
- Exhaustion: the router records it and substitutes the same grade on another vendor;
  say so in the notice line. If no reviewer of another maker is left, report the review as incomplete (Tier 1 and Tier 2 alike).
- When the router's notice says "Not the host vendor (<vendor>): <cause>.", tell the user that cause before opening
  the worker.

## 9. When to ask the user

Ask only for: a spec or scope change, an irreversible or external action not already
authorized, no independent reviewer available, a design session model more capable or
expensive than the orchestrator's, or a NEEDS_INPUT the spec cannot answer. Otherwise decide
reversible details yourself and continue. Waiting is not consent.

## 10. Resume after compaction or a new orchestrator session

1. Re-read intent.md, spec.md, status.md and the latest design document. A status.md too long to read at
   once (written before the two-part form of section 1): start from its headings and latest entries. Before you rewrite
   it into that form, read all of it in parts (a reader worker may collect, with line numbers, every open item, user
   decision, accepted limit and unverified result), and keep the old file whole as the history file.
2. Compare status.md with the version-control state (`vcs.md`) and with the
   workers the host lists (hosts.md). In a turn resumed with `codex exec resume`, `list_agents`
   shows no earlier subagents; use the recorded `task_name`s. [host: codex-cli 0.170.0 exec resume,
   measured 2026-11-19 / re-test after a Codex update] Interactive Codex: a later user turn of the same
   session listed a subagent of an earlier turn (hosts.md Codex notes 5); after a resume or in a new
   session, unconfirmed.
3. For each running or returned unit, check the actual files before trusting the record. A `run` worker that
   was still running, or whose completion notice never arrived: `run.py --running`, then `run.py --status <id>`
   (the id is in status.md or in the folder names under `<state folder>/runs/`).
4. Correct status.md, then continue with the next unit. Compact or replace the
   orchestrator session only when its context is stale or full, not at every phase.

## 11. Finish

When the acceptance criteria hold: run the full test suite and any review still due, commit, update status.md to done,
and report to the user what was delivered, what was verified, and what is incomplete.
