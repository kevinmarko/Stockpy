"""
Parity guard for skills intentionally duplicated across `.agents/skills/`
(Antigravity) and `.claude/skills/` (Claude Code).

Why this exists: PR #970 added a new `.agents/skills/stockpy-quant-integrity/
SKILL.md` explicitly described in its own implementation plan as "Mirrored
from `.claude/skills/stockpy-quant-integrity/SKILL.md`", but the copy was
stale -- it reproduced a superseded claim about `STRATEGY_REGISTRY` status
that the `.claude` copy had already corrected. The sibling `stockpy-master-
prompt` skill added in the SAME commit then contradicted that stale copy on
the exact same fact (whether `zero_dte_engine`'s 15:45 ET exit gate is wired
into the daemon -- it is). Nothing caught either divergence before merge; the
PR's own "verification" ran two unrelated test files and checked that the
new SKILL.md files parsed, not that they said the same, correct thing.

See docs/known_issues/skill_directory_manual_copy_drift.md for the full
incident write-up.

This repo has no mechanism (unlike `.claude/hooks/sync_agent_docs.sh` for
CLAUDE.md/AGENTS.md) that keeps `.agents/skills/<name>/SKILL.md` and
`.claude/skills/<name>/SKILL.md` in sync for a skill that exists in both
trees under the same name.

Scope: EVERY skill present in both trees is checked. The `.agents/` copies of
many skills carry a deliberate port header -- one HTML comment block ("Ported
from this repo's Claude Code sibling skill ... no restructuring was required")
-- which is stripped (with its trailing blank line) before comparing. Anything
else that differs is real drift and fails the test. (An earlier version
enforced only two skills and let `agentic-discovery` silently miss its
"Never run inside the unattended /rh-agentic-cycle" block.)
"""

from __future__ import annotations

import difflib
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS_SKILLS_DIR = REPO_ROOT / ".agents" / "skills"
CLAUDE_SKILLS_DIR = REPO_ROOT / ".claude" / "skills"

# A port header is exactly one HTML comment block, placed after the frontmatter,
# followed by one blank line. Only the first such block is stripped.
_PORT_HEADER_RE = re.compile(r"<!--.*?-->[ \t]*\n(?:[ \t]*\n)?", re.DOTALL)


def _normalize(text: str) -> str:
    """Drop the `.agents/` port header (first HTML comment block) if present."""
    return _PORT_HEADER_RE.sub("", text, count=1)


def _skill_names(skills_dir: Path) -> set[str]:
    if not skills_dir.is_dir():
        return set()
    return {
        entry.name
        for entry in skills_dir.iterdir()
        if entry.is_dir() and (entry / "SKILL.md").is_file()
    }


def _mirrored_skill_names() -> list[str]:
    return sorted(_skill_names(AGENTS_SKILLS_DIR) & _skill_names(CLAUDE_SKILLS_DIR))


class TestSkillDirectoryParity:
    """Every skill present in both `.agents/skills/` and `.claude/skills/` must
    have the same SKILL.md once the `.agents/` port header is stripped."""

    @pytest.mark.parametrize("skill_name", _mirrored_skill_names())
    def test_skill_md_matches_across_trees(self, skill_name: str) -> None:
        agents_path = AGENTS_SKILLS_DIR / skill_name / "SKILL.md"
        claude_path = CLAUDE_SKILLS_DIR / skill_name / "SKILL.md"

        agents_content = _normalize(agents_path.read_text(encoding="utf-8"))
        claude_content = _normalize(claude_path.read_text(encoding="utf-8"))

        if agents_content == claude_content:
            return

        diff_lines = list(
            difflib.unified_diff(
                agents_content.splitlines(),
                claude_content.splitlines(),
                fromfile=f".agents/skills/{skill_name}/SKILL.md",
                tofile=f".claude/skills/{skill_name}/SKILL.md",
                lineterm="",
            )
        )

        pytest.fail(
            f"'{skill_name}' has drifted between .agents/skills/ and "
            f".claude/skills/ (port header already ignored).\n"
            + "\n".join(diff_lines)
            + "\nSync the two copies so they match."
        )

    def test_mirrored_skill_set_is_non_empty(self) -> None:
        """Guard against the parametrize list silently going empty (e.g. a
        directory move), which would make the parity test vacuous."""
        assert len(_mirrored_skill_names()) >= 2, (
            "Expected several skills present in both .agents/skills/ and "
            ".claude/skills/; did a skills directory move?"
        )
