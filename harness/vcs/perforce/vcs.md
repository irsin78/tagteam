# Version control: Perforce

"Commit" in the skills means a submitted changelist, and there is no separate push; the rules are in AGENTS.md
section 5. The git-only entries of hosts.md (git commands, worktrees, a sandbox that protects the repository folder)
do not apply here. Whether a host's sandbox lets `p4` reach the server is unmeasured: a `p4` command may need an
approval or an escalation request. The commands below follow the p4 command reference and have not been run against a
real server by this harness; when one behaves differently, stop and tell the user.

- Parallel writers (cycle 3): writers share the main workspace only when their files do not overlap and their checks
  do not read each other's half-done files; otherwise run the units one at a time. No separate workspace or stream
  is made for a writer. In status.md leave worktree/branch empty and put the changelist number under last commit.
- Brief (cycle 4): tell the worker to open the files of its scope with `p4 edit` (new files: `p4 add`) before
  writing, to leave them open in the default changelist, and to open nothing outside the scope.
- Checking a return (cycle 5, 6): `p4 opened` (what is open), `p4 diff -du` (content; a file opened for add has no
  diff: read it) and `p4 reconcile -n` (files added, deleted or changed without being opened). The diff command for a
  review brief: `p4 diff -du` with `p4 reconcile -n`, plus the added files themselves. "A moved HEAD" is a changelist
  submitted during the unit: compare `p4 changes -s submitted -m 5 -c <workspace>` with its output before the unit.
- `run` workers (cycle 6): `run.py` detects written files and a moved HEAD through git only, so `git_check` is never
  `ok` here: compare the files yourself after every `run` worker, and rerun a review that ended `hooks_not_run`.
- Commit (cycle 7): nothing to merge. Create a numbered changelist with `p4 change` and empty its Files: field (it is
  prefilled from the default changelist), then `p4 reopen -c <n> <files>` exactly the verified unit's files; check that
  `p4 opened -c <n>` names that set and nothing else, then `p4 submit -c <n>` as Push mode allows.
- Resume (cycle 10): `p4 opened`, `p4 changes -s pending -c <workspace>` and `p4 changes -m 10 -c <workspace>`.
- Skill `tagteam-update`: its checkout commands stay git. In `<project>`, the harness paths are `.claude/...`,
  `.codex/...`, `.agents/...`, `AGENTS.md`, `CLAUDE.md` and `.p4ignore`; "the installer's list" is the paths step 6
  printed as `created`, `updated` or `removed`, without the machine-local files `.p4ignore` lists and without backups.
  - Step 3: `p4 opened` and `p4 reconcile -n` on the harness paths print nothing.
  - Before step 6, unless the workspace is allwrite: `p4 edit` the harness paths and note which files this opened.
  - Undo in step 6: show the user the current diff of the files this update opened and, only if the user agrees,
    `p4 revert` those files. A file that was open before the update is never reverted.
  - Step 7: `p4 diff -du` and `p4 reconcile -n` on the installer's list; read the new files (they have no diff).
  - Step 8: `p4 reconcile` only the installer's list (a removed path must end up open for delete); `p4 revert -a` the other files this update opened. Create a
    numbered changelist described `tagteam: update to <describe>` with an empty Files: field, `p4 reopen -c <n>` the
    installer's list, and compare `p4 opened -c <n>` with that list: stop on any other file. Then submit as Push mode
    allows.
