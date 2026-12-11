# Version control: git

- Parallel writers (cycle 3; when: AGENTS.md section 3, item 4): a worktree gets its own branch (worktrees cost
  setup, submodule init and a merge). A new worktree does not initialize git submodules; for a unit that edits one,
  the brief tells the worker to run `git submodule update --init <path>` first.
- Checking a return (cycle 5, 6): `git status`, `git diff` in that worker's worktree; untracked files included.
- Commit (cycle 7): merge worktree branches and resolve conflicts. Stage explicit paths. On Codex, git writes need an
  escalation request (hosts.md Codex notes 9). Remove a worktree only after its branch is merged and the user's data
  is safe.
- While a `run` worker runs in a checkout (`run.py --running`), do not commit, merge or switch branches there, mission
  records included: the run ends `git_head_moved`. Commit before the launch or after the report.
- Resume (cycle 10): `git log`, HEAD, open worktrees and branches.
