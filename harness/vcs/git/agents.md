<!-- slot: isolation -->
   Writers share the main checkout; a writer gets its own git worktree only when
   needed: files might overlap, checks would read another writer's half-done files,
   a read-only review runs alongside, or the work goes to its own branch.
<!-- slot: commit -->
- Only the orchestrator commits, per verified unit, staging explicit paths, and
  reports what was committed. Where the host's sandbox protects `.git`, commit
  the way that host's notes in `hosts.md` say; if the commit is not approved, report
  the unit as verified but not committed.
- Push follows `Push mode` in Project policy:
  - `team` (default, also when the line is missing): commit only; ask the user before each push.
  - `solo`: the orchestrator pushes verified commits to the existing upstream and reports.
- Releases and tags only when the user asks.
- Ask the user before force push, history rewrite, deleting a branch or remote,
  or adding a remote. These cannot be undone from a local clone.
