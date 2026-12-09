# Version control: none

No commits and no diffs here; the rules are in AGENTS.md section 5. The git-only entries of hosts.md do not apply.

- Parallel writers (cycle 3): run units one at a time.
- Checking a return (cycle 5, 6): there is no diff command. Before a unit, record the size and sha256 of every file in
  its scope with one command (for example a short `python3 -c` line with `hashlib`), kept outside the project or in the
  state folder; on return record them again and compare, so a change the report does not name is seen. Read the files
  the report names; a review brief names them and the comparison instead of a diff command.
- `run` workers (cycle 6): `git_check` is never `ok` here; rerun a review that ended `hooks_not_run`.
- Commit (cycle 7): no step. Record the unit as verified in status.md.
- Resume (cycle 10): compare status.md with the files.
- Skill `tagteam-update`: steps 3 and 8 have nothing to run in `<project>`; the installer's backups are the only undo.
