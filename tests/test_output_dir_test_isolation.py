"""The test suite must never resolve the operator's live OUTPUT_DIR.

The root conftest sets OUTPUT_DIR to a temp dir before any platform import
(docs/known_issues/output_dir_test_contamination_2026_10.md). It always
replaces an inherited OUTPUT_DIR: that value is usually the real one, because
scripts/_bootstrap.py loads .env into os.environ before `make local-ci`
spawns pytest (2026-11-23).
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from settings import settings

_REPO = Path(__file__).resolve().parent.parent
_PROBE_ENV = "STOCKPY_OUTPUT_DIR_PROBE"


def test_output_dir_is_not_the_live_default():
    live = (Path(settings.LOCAL_DATA_ROOT) / "output").resolve()
    assert Path(settings.OUTPUT_DIR).resolve() != live


def test_output_dir_is_a_fresh_temp_dir():
    out = Path(settings.OUTPUT_DIR).resolve()
    assert out.name.startswith("stockpy_test_output_"), out
    assert Path(tempfile.gettempdir()).resolve() in out.parents, out


def test_default_advisory_source_write_lands_outside_live_output():
    """The exact write that emptied the live advisory.json on 2026-10-05."""
    from execution.compose import write_advisory_source

    path = write_advisory_source([])
    assert path is not None
    live = (Path(settings.LOCAL_DATA_ROOT) / "output").resolve()
    assert live not in Path(path).resolve().parents


@pytest.mark.skipif(os.environ.get(_PROBE_ENV) is not None, reason="inner probe run")
def test_inherited_output_dir_is_overridden(tmp_path):
    """A pytest started with OUTPUT_DIR already set must not use it."""
    fake_real = tmp_path / "live_output_must_not_be_used"
    env = {**os.environ, "OUTPUT_DIR": str(fake_real), _PROBE_ENV: str(fake_real)}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:xdist", "-p", "no:cacheprovider",
         f"{Path(__file__).name}::test_probe_sees_temp_output_dir"],
        cwd=_REPO / "tests", env=env, capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    assert not fake_real.exists()


@pytest.mark.skipif(os.environ.get(_PROBE_ENV) is None, reason="only inside the probe run")
def test_probe_sees_temp_output_dir():
    inherited = os.environ[_PROBE_ENV]
    assert os.environ["OUTPUT_DIR"] != inherited
    assert str(settings.OUTPUT_DIR) != inherited
