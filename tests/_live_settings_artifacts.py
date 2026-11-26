"""Live (in-memory) settings-liveness report for tests that must not trust a committed artifact.

``docs/settings_liveness.json`` is regenerated nightly on main, not by pull requests
(``docs/known_issues/generated_settings_artifacts_pr_conflicts_2026_11.md``), so a test that
*reads the committed file* on a PR sees yesterday's classification. A guardrail such as "no
``no_op`` setting is promoted to an editable tunable" must instead judge the tree the PR actually
has, so it asks the generator's own function for the report, in memory, and never touches the
file. Only the two ``TestCommittedArtifactIsFresh`` classes read the committed copy, and they
skip on PRs.

The scan walks every production ``.py`` file (about 12 s), so the result is cached for the
process: every test in a pytest worker that asks shares one scan. Modules that use it share one
``xdist_group`` so ``--dist loadgroup`` runs them on one worker and the scan happens once per run.

The census needs no equivalent: its ``hand_set_markers`` section is a function of ``settings.py``
alone, which the keysets tests already re-derive with
``measure_settings_census.collect_hand_set_markers``.
"""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

#: One ``xdist_group`` name for every module that calls :func:`live_liveness_report`.
XDIST_GROUP = "settings_liveness"


@functools.lru_cache(maxsize=1)
def live_liveness_analysis() -> Any:
    """The classifier's raw ``Analysis`` of the current tree (the ~12 s AST scan), cached."""
    from scripts import settings_liveness as sl

    return sl.analyze(str(REPO_ROOT), sl.load_model_fields())


@functools.lru_cache(maxsize=1)
def live_liveness_report() -> dict[str, Any]:
    """The report ``scripts/settings_liveness.py --write`` would write, built from the current tree.

    Shaped like the committed JSON: ``live_safe`` / ``no_op`` are collections of field names and
    ``restart_required`` maps a field name to its capture sites. Callers must not mutate it.
    """
    from scripts import settings_liveness as sl

    return sl.build_report(
        str(REPO_ROOT), sl.load_model_fields(), analysis=live_liveness_analysis()
    )
