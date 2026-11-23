"""The test suite must never resolve the operator's live OUTPUT_DIR.

The root conftest sets OUTPUT_DIR to a temp dir before any platform import
(docs/known_issues/output_dir_test_contamination_2026_10.md). An inherited
OUTPUT_DIR is kept only when it is one of the conftest's own temp dirs
(docs/known_issues/output_dir_inherited_from_dotenv_parent_2026_11.md).
"""
import os
import subprocess
import sys
from pathlib import Path

from settings import settings

_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_output_dir_is_not_the_live_default():
    live = (Path(settings.LOCAL_DATA_ROOT) / "output").resolve()
    assert Path(settings.OUTPUT_DIR).resolve() != live


def test_default_advisory_source_write_lands_outside_live_output():
    """The exact write that emptied the live advisory.json on 2026-10-05."""
    from execution.compose import write_advisory_source

    path = write_advisory_source([])
    assert path is not None
    live = (Path(settings.LOCAL_DATA_ROOT) / "output").resolve()
    assert live not in Path(path).resolve().parents


def _conftest_output_dir(inherited: str, tmp_path: Path) -> str:
    """Run the real root conftest in a child whose environment carries
    ``inherited`` as OUTPUT_DIR (as a parent that called load_dotenv() would
    pass on) and return the OUTPUT_DIR the conftest leaves in place."""
    env = dict(os.environ)
    env["OUTPUT_DIR"] = inherited
    env["TMPDIR"] = str(tmp_path)  # any temp dir the conftest makes lands here
    code = (
        "import os, runpy; runpy.run_path('conftest.py'); "
        "print(os.environ['OUTPUT_DIR'])"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_REPO_ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip().splitlines()[-1]


def test_inherited_live_output_dir_is_replaced(tmp_path):
    """A .env-exported OUTPUT_DIR (here a stand-in for ~/.stockpy_local/output)
    must not survive into the test session: on 2026-11-23 a test's daemon.json
    replaced the running daemon's this way."""
    fake_live = tmp_path / "live_output"
    resolved = _conftest_output_dir(str(fake_live), tmp_path)
    assert Path(resolved) != fake_live
    assert Path(resolved).name.startswith("stockpy_test_output_")
    assert Path(resolved).parent == tmp_path


def test_inherited_test_output_dir_is_kept(tmp_path):
    """xdist workers inherit the controller's temp OUTPUT_DIR and must share it."""
    controller_dir = tmp_path / "stockpy_test_output_controller"
    controller_dir.mkdir()
    assert _conftest_output_dir(str(controller_dir), tmp_path) == str(controller_dir)
    # A trailing slash names the same directory and is kept too.
    assert _conftest_output_dir(str(controller_dir) + "/", tmp_path) == str(controller_dir) + "/"
