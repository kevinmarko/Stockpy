"""Guard CLAUDE.md / AGENTS.md rule 6: no generic, unscoped artifact names at the
top level of ``.claude/`` (a concurrent agent can collide with them). Older
artifacts live in ``.claude/archive/``."""
from __future__ import annotations

from pathlib import Path

import pytest

_CLAUDE_DIR = Path(__file__).resolve().parent.parent / ".claude"

_GENERIC_STEMS = {
    "plan", "task", "tasks", "walkthrough", "implementation_plan", "implementation-plan",
    "tracker", "notes", "note", "todo", "brief", "summary", "report", "draft", "scratch",
    "pr_body", "pr_comment", "pr_description", "pr", "comment", "review", "findings",
}


def _is_generic(name: str) -> bool:
    stem = Path(name).stem.lower().replace(" ", "_")
    return stem in _GENERIC_STEMS


def test_generic_names_are_detected():
    for bad in ("pr_body.md", "pr_comment.md", "plan.md", "task.md", "walkthrough.md",
                "notes.md", "implementation_plan.md", "Plan.md"):
        assert _is_generic(bad), bad
    for good in ("fmp_pipeline_optimization_task.md", "abc_rule_testing_walkthrough.md"):
        assert not _is_generic(good), good


@pytest.mark.repo_guard
def test_no_generic_artifact_names_at_top_level_of_dot_claude():
    offenders = sorted(
        p.name for p in _CLAUDE_DIR.iterdir() if p.is_file() and _is_generic(p.name)
    )
    assert not offenders, (
        f"Generic artifact file name(s) in .claude/: {offenders}. Prefix with the "
        "task/feature slug (CLAUDE.md rule 6), or put one-offs in .claude/archive/."
    )


@pytest.mark.repo_guard
def test_top_level_markdown_is_slug_scoped_or_known_doc():
    # Every top-level *.md must carry a multi-word slug (contain _ or -), so a bare
    # one-word name such as "ideas.md" is also rejected.
    bare = sorted(
        p.name for p in _CLAUDE_DIR.glob("*.md") if "_" not in p.stem and "-" not in p.stem
    )
    assert not bare, f"Unscoped one-word file name(s) in .claude/: {bare}"
