<!-- slot: isolation -->
   Writers share the main workspace only when their files do not overlap and their
   checks do not read each other's half-done files; otherwise run the units one at a time.
<!-- slot: commit -->
This project uses Perforce. In these rules and in the skills "commit" means a submitted
changelist (`p4 submit`) and "commit message" its description; there is no separate push.
- Only the orchestrator submits, per verified unit, from a numbered changelist that holds
  exactly that unit's files, and reports the changelist number. If the submit is not
  approved or fails, report the unit as verified but not submitted.
- `Push mode` in Project policy: `team` (default, also when the line is missing): ask the
  user before each submit; `solo`: the orchestrator submits verified changes and reports.
- Workers open files with `p4 edit` or `p4 add` only inside their assigned scope and leave
  them open; they revert only files they opened themselves, and never run `p4 submit`,
  `p4 shelve` or `p4 obliterate` (hooks block these).
- Labels and releases only when the user asks.
- Ask the user before deleting or changing another user's changelist or shelf, `p4 obliterate`,
  deleting a stream or branch, or deleting a workspace. These cannot be undone locally.
