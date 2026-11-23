"""The test suite must never resolve the operator's live OUTPUT_DIR.

The root conftest always sets OUTPUT_DIR to a fresh temp dir before any
platform import, even when the environment already names one
(docs/known_issues/output_dir_test_contamination_2026_10.md).
"""
import os
import subprocess
import sys
from pathlib import Path

from settings import settings

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOME_LIVE_OUTPUT = (Path.home() / ".stockpy_local" / "output").resolve()


def test_output_dir_is_not_the_live_default():
    live = (Path(settings.LOCAL_DATA_ROOT) / "output").resolve()
    out = Path(settings.OUTPUT_DIR).resolve()
    assert out != live
    # LOCAL_DATA_ROOT is itself a temp dir under pytest, so the check above
    # alone passed while OUTPUT_DIR was the operator's real folder (2026-11-23).
    assert out != _HOME_LIVE_OUTPUT


def test_output_dir_is_a_conftest_temp_dir():
    """Run in-process AND by the child pytest below with OUTPUT_DIR preset."""
    assert Path(settings.OUTPUT_DIR).name.startswith("stockpy_test_output_")


def test_default_advisory_source_write_lands_outside_live_output():
    """The exact write that emptied the live advisory.json on 2026-10-05."""
    from execution.compose import write_advisory_source

    path = write_advisory_source([])
    assert path is not None
    live = (Path(settings.LOCAL_DATA_ROOT) / "output").resolve()
    assert live not in Path(path).resolve().parents
    assert _HOME_LIVE_OUTPUT not in Path(path).resolve().parents


def test_inherited_output_dir_is_not_honored(tmp_path):
    """`make local-ci` loads .env into its environment (scripts/_bootstrap.py)
    and pytest inherits it. A child pytest started with OUTPUT_DIR pointing at
    a sentinel folder must still write nothing there (2026-11-23: a test paper
    account's $100,000 start_of_day_equity.json reached the live folder)."""
    sentinel = tmp_path / "pretend_live_output"
    sentinel.mkdir()
    env = dict(os.environ)
    env["OUTPUT_DIR"] = str(sentinel)
    this = "tests/test_output_dir_test_isolation.py"
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-p", "no:xdist",
            "-p", "no:cacheprovider",
            f"{this}::test_output_dir_is_a_conftest_temp_dir",
            f"{this}::test_default_advisory_source_write_lands_outside_live_output",
        ],
        cwd=_REPO_ROOT, env=env, capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-2000:]
    assert list(sentinel.iterdir()) == []
