"""Batch review 14, br007: ``scripts/replay_limit_entries.py --no-offline`` says
it is a one-shot that stores nothing (no write was added to the read-only tool).

Doc: ``docs/known_issues/batch_review_14_fixes_2026_12.md``.
"""

from __future__ import annotations

import re

import pytest

from scripts import replay_limit_entries as rle


def test_help_and_docstring_disclose_the_one_shot(capsys):
    with pytest.raises(SystemExit):
        rle.main(["--help"])
    help_text = re.sub(r"\s+", " ", capsys.readouterr().out)
    assert "one-shot" in help_text and "downloads them again" in help_text
    doc = re.sub(r"\s+", " ", rle.fetch_missing_bars.__doc__)
    assert "one-shot" in doc and "Never writes a store" in doc
