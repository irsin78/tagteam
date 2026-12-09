"""The version-control wording of the real template: harness/vcs/<tool>/ fragments rendered through install.py.

Every tool renders; a git install carries no Perforce wording in the text loaded into context; a Perforce install carries
no git-only instruction; the git commit slot is the section 5 text from before the fragments existed."""
import re
import sys
import unittest
from pathlib import Path

INSTALL = Path(__file__).resolve().parent.parent / "install.py"
sys.path.insert(0, str(INSTALL.parent))
import install  # noqa: E402

SOURCE = INSTALL.parent
TEMPLATE = SOURCE / "AGENTS.md.template"
SKILLS = SOURCE / "harness/skills"
AGENT_DEFINITIONS = (SOURCE / "harness/claude/agents", SOURCE / "harness/codex/agents")

# Section 5 of AGENTS.md.template before the commit slot existed: a git install must keep it byte for byte.
BASELINE_COMMIT = """\
- Only the orchestrator commits, per verified unit, staging explicit paths, and
  reports what was committed. Where the host's sandbox protects `.git`, commit
  the way that host's notes in `hosts.md` say; if the commit is not approved, report
  the unit as verified but not committed.
- Push follows `Push mode` in Project policy:
  - `team` (default, also when the line is missing): commit only; ask the user before each push.
  - `solo`: the orchestrator pushes verified commits to the existing upstream and reports.
- Releases and tags only when the user asks.
- Ask the user before force push, history rewrite, deleting a branch or remote,
  or adding a remote. These cannot be undone from a local clone."""

PERFORCE_WORDS = re.compile(r"\b(p4|perforce|changelist)\b", re.I)
GIT_ONLY = ("git worktree", "git diff", ".git")
GIT_COMMAND = re.compile(r"\bgit\s+(status|diff|add|commit|push|worktree|log|rebase|merge|stash|branch|submodule|reset|checkout|fetch|restore|pull|clone)\b")


def rendered(vcs):
    """(AGENTS.md text, vcs.md text) of an install with this tool."""
    slots, skill = install.load_fragments(SOURCE, vcs)
    return install.render_agents(TEMPLATE.read_text(encoding="utf-8"), slots), skill.decode("utf-8")


def above_policy(text):
    return text.split(install.POLICY_MARK, 1)[0]


def flat(text):
    """Whitespace runs as one space, so that a phrase broken over two lines is still found."""
    return re.sub(r"\s+", " ", text)


class VcsTextTest(unittest.TestCase):
    def test_every_tool_renders_and_fills_every_slot(self):
        for vcs in install.VCS:
            with self.subTest(vcs=vcs):
                agents, skill = rendered(vcs)
                self.assertNotIn("{{vcs:", agents)
                self.assertNotIn("<!-- slot:", agents)
                self.assertTrue(skill.startswith("# Version control: "), skill[:40])

    def test_no_slot_is_empty(self):
        for vcs in install.VCS:
            slots, _ = install.load_fragments(SOURCE, vcs)
            for name, text in slots.items():
                with self.subTest(vcs=vcs, slot=name):
                    self.assertTrue(text.strip(), "empty slot")

    def test_perforce_and_none_installs_name_no_git_command(self):
        # The common SKILL.md keeps no git command word today (design 2.2 keeps only git nouns such as worktree, HEAD,
        # branch, git_check), so there is no allow-list; a kept one would be listed here with its design item.
        for vcs in ("perforce", "none"):
            agents, skill = rendered(vcs)
            texts = {"AGENTS.md": above_policy(agents), "cycle/vcs.md": skill,
                     "cycle/SKILL.md": (SKILLS / "cycle/SKILL.md").read_text(encoding="utf-8")}
            for name, text in texts.items():
                with self.subTest(vcs=vcs, file=name):
                    self.assertEqual([m.group(0) for m in GIT_COMMAND.finditer(text)], [])

    def test_the_placeholders_are_above_project_policy(self):
        text = TEMPLATE.read_text(encoding="utf-8")
        self.assertEqual(sorted(install.VCS_PLACEHOLDER.findall(above_policy(text))), ["commit", "isolation"])

    def test_git_commit_slot_is_the_section_5_text(self):
        slots, _ = install.load_fragments(SOURCE, "git")
        self.assertEqual(slots["commit"], BASELINE_COMMIT)
        agents, _ = rendered("git")
        self.assertIn("## 5. Commit, push, release\n\n" + BASELINE_COMMIT + "\n\n## 6. Terms\n", agents)

    def test_git_install_has_no_perforce_wording(self):
        agents, skill = rendered("git")
        texts = {"AGENTS.md": above_policy(agents), "cycle/vcs.md": skill}
        for folder in (SKILLS, *AGENT_DEFINITIONS):
            for path in sorted(folder.rglob("*")):
                if path.is_file():
                    texts[path.relative_to(SOURCE).as_posix()] = path.read_text(encoding="utf-8")
        self.assertIn("harness/skills/cycle/SKILL.md", texts)
        self.assertIn("harness/skills/tagteam-update/SKILL.md", texts)
        for name, text in texts.items():
            with self.subTest(file=name):
                self.assertEqual(PERFORCE_WORDS.findall(text), [])

    def test_perforce_install_has_no_git_only_instruction(self):
        agents, skill = rendered("perforce")
        texts = {"AGENTS.md": above_policy(agents), "cycle/vcs.md": skill,
                 "cycle/SKILL.md": (SKILLS / "cycle/SKILL.md").read_text(encoding="utf-8")}
        for name, text in texts.items():
            for phrase in GIT_ONLY:
                with self.subTest(file=name, phrase=phrase):
                    self.assertNotIn(phrase, flat(text))

    def test_the_skill_points_to_vcs_md_as_code_not_a_link(self):
        for rel in ("cycle/SKILL.md", "tagteam-update/SKILL.md"):
            with self.subTest(skill=rel):
                text = (SKILLS / rel).read_text(encoding="utf-8")
                self.assertIn("`vcs.md`", text)
                self.assertNotIn("](vcs.md)", text)


if __name__ == "__main__":
    unittest.main()
