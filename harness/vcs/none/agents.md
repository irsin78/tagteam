<!-- slot: isolation -->
   Without version control, run units one at a time.
<!-- slot: commit -->
This project has no version control: "commit" and "push" in these rules have no step here.
- The orchestrator records each verified unit in status.md and reports it; nothing is committed.
- Ask the user before deleting or overwriting anything outside a unit's scope: it cannot be undone.
