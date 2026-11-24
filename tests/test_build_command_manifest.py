"""Tests for scripts/build_command_manifest.py's registry-fetch helpers.

_fetch_strategy_registry fetches ``sorted(STRATEGY_REGISTRY.keys())`` from
scripts.refresh_validations via an isolated subprocess, mirroring cli_introspect/capture.py's
isolation philosophy (refresh_validations heavy-imports pandas/numpy/the
quant engines). It must never raise -- any failure (timeout, non-zero exit,
unparseable/wrong-shaped output) degrades to ``[]`` (CONSTRAINT #6:
dead-letter, don't crash).
"""
from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path
from unittest import mock

from cli_introspect.targets import Target
from scripts import build_command_manifest
from scripts.build_command_manifest import _fetch_strategy_registry


# --------------------------------------------------------------------------- #
# Real invocation -- light smoke test
# --------------------------------------------------------------------------- #
def test_fetch_strategy_registry_real_invocation_returns_nonempty_list_of_strings(monkeypatch):
    """Real (non-mocked) subprocess invocation -- confirms the isolation path
    in scripts/build_command_manifest.py actually works end-to-end against
    the live scripts.refresh_validations.STRATEGY_REGISTRY.

    Retries a bounded number of times on an empty result before failing.
    scripts.refresh_validations heavy-imports pandas/numpy/lightgbm/the quant
    engines in a fresh subprocess, and on the shared GitHub Actions runner
    under `-n auto` parallel-worker load this has, on rare occasions,
    aborted with a native "terminate called without an active exception"
    (SIGABRT) during that import -- never reproduced locally, and not
    correlated with any particular code change (confirmed by re-running this
    same invocation, unchanged, across multiple CI runs where it alternated
    pass/fail). _fetch_strategy_registry dead-letters ANY subprocess failure
    to [] by design (CONSTRAINT #6: don't crash the manifest build), so a
    transient resource-contention abort and a genuine regression (e.g. a
    broken import in STRATEGY_REGISTRY's own construction) are both observed
    here as a single empty result -- and a genuine regression fails the same
    way on every attempt, so retrying only filters the transient case rather
    than masking a real one.
    """
    # The child imports scripts.refresh_validations, whose import-time
    # ``_load_wide_universe`` scrapes Wikipedia (a live call this smoke test does
    # not need: the strategy NAMES do not depend on the roster). The child
    # inherits the environment, so point its proxy at a closed local port: the
    # scrape is refused at once and the module takes its documented 30-name
    # fallback, exactly as on a machine with no network.
    for _var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(_var, "http://127.0.0.1:9")
    for _var in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(_var, raising=False)
    names: list[str] = []
    for _ in range(3):
        names = _fetch_strategy_registry(timeout=120)
        if names:
            break
    assert isinstance(names, list)
    assert len(names) > 0
    assert all(isinstance(n, str) for n in names)
    # Sorted, per the child process's own sorted(STRATEGY_REGISTRY.keys()).
    assert names == sorted(names)


# --------------------------------------------------------------------------- #
# Deterministic failure modes -- subprocess.run mocked
# --------------------------------------------------------------------------- #
def _result(returncode: int = 0, stdout: str = "", stderr: str = ""):
    result = mock.MagicMock()
    result.returncode = returncode
    result.stdout = stdout
    result.stderr = stderr
    return result


def test_fetch_strategy_registry_timeout_returns_empty_list():
    with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("cmd", 60)):
        names = _fetch_strategy_registry()
    assert names == []


def test_fetch_strategy_registry_nonzero_exit_returns_empty_list():
    with mock.patch("subprocess.run", return_value=_result(returncode=1, stderr="Traceback...\nImportError: boom")):
        names = _fetch_strategy_registry()
    assert names == []


def test_fetch_strategy_registry_empty_stdout_returns_empty_list():
    with mock.patch("subprocess.run", return_value=_result(returncode=0, stdout="")):
        names = _fetch_strategy_registry()
    assert names == []


def test_fetch_strategy_registry_unparseable_stdout_returns_empty_list():
    with mock.patch("subprocess.run", return_value=_result(returncode=0, stdout="not json{{{")):
        names = _fetch_strategy_registry()
    assert names == []


def test_fetch_strategy_registry_wrong_shape_list_of_ints_returns_empty_list():
    with mock.patch("subprocess.run", return_value=_result(returncode=0, stdout=json.dumps([1, 2, 3]))):
        names = _fetch_strategy_registry()
    assert names == []


def test_fetch_strategy_registry_wrong_shape_dict_returns_empty_list():
    with mock.patch("subprocess.run", return_value=_result(returncode=0, stdout=json.dumps({"a": "b"}))):
        names = _fetch_strategy_registry()
    assert names == []


# --------------------------------------------------------------------------- #
# The options registries were dropped with the options desk (2026-09, 4a).
# --------------------------------------------------------------------------- #
def test_options_registry_fetchers_removed():
    assert not hasattr(build_command_manifest, "_fetch_options_strategy_registry")
    assert not hasattr(build_command_manifest, "_fetch_paper_broker_options_strategy_registry")


# --------------------------------------------------------------------------- #
# Machine-independent path defaults (cli_introspect/path_tokens.py)
# --------------------------------------------------------------------------- #

def _toy_cli(tmp_path: Path) -> Path:
    """An entry point with the two default shapes that leak machine paths: one
    anchored to the repo root, one read from ``settings.OUTPUT_DIR``."""
    script = tmp_path / "toy_paths_cli.py"
    repo_root = str(build_command_manifest._REPO_ROOT)
    script.write_text(
        textwrap.dedent(
            f"""
            import argparse
            from pathlib import Path
            from settings import settings
            p = argparse.ArgumentParser(description="toy")
            p.add_argument("--repo-out", default=str(Path({repo_root!r}) / "output"))
            p.add_argument("--settings-out", default=str(settings.OUTPUT_DIR))
            p.add_argument("--data", default=str(settings.LOCAL_DATA_ROOT / "models"))
            p.add_argument("--rel", default="reports")
            p.parse_args()
            raise SystemExit("body must not run")
            """
        ),
        encoding="utf-8",
    )
    return script


def test_build_manifest_tokenises_repo_and_settings_path_defaults(tmp_path, monkeypatch):
    """End to end through the real subprocess capture: every absolute default is
    written as a token, and a settings-derived default is named by its setting
    (the child runs against sentinel OUTPUT_DIR/LOCAL_DATA_ROOT directories)."""
    script = _toy_cli(tmp_path)
    monkeypatch.setattr(build_command_manifest, "TARGETS", [Target("path", str(script), "toy", "python toy")])
    monkeypatch.setattr(build_command_manifest, "_fetch_strategy_registry", lambda **_: [])

    manifest = build_command_manifest.build_manifest()

    assert manifest["dead_letters"] == []
    defaults = {o["name"]: o["default"] for o in manifest["commands"][0]["options"]}
    assert defaults == {
        "--repo-out": "<REPO_ROOT>/output",
        "--settings-out": "<OUTPUT_DIR>",
        "--data": "<LOCAL_DATA_ROOT>/models",
        "--rel": "reports",
    }


def test_settings_default_is_tokenised_even_when_output_dir_is_inside_the_repo(tmp_path, monkeypatch):
    """The ambiguous configuration: a machine whose real OUTPUT_DIR is
    ``<repo>/output``. A by-value match against the real setting could not tell
    a repo-anchored default from a settings-derived one; the sentinel child env
    keeps both stable."""
    script = _toy_cli(tmp_path)
    monkeypatch.setenv("OUTPUT_DIR", str(build_command_manifest._REPO_ROOT / "output"))
    monkeypatch.setattr(build_command_manifest, "TARGETS", [Target("path", str(script), "toy", "python toy")])
    monkeypatch.setattr(build_command_manifest, "_fetch_strategy_registry", lambda **_: [])

    defaults = {o["name"]: o["default"] for o in build_command_manifest.build_manifest()["commands"][0]["options"]}

    assert defaults["--repo-out"] == "<REPO_ROOT>/output"
    assert defaults["--settings-out"] == "<OUTPUT_DIR>"


def test_path_roots_include_resolved_variants(tmp_path):
    link = tmp_path / "link"
    real = tmp_path / "real"
    real.mkdir()
    link.symlink_to(real)
    roots = build_command_manifest._path_roots(link, link / "output")
    tokens_by_path = {str(p): t for p, t in roots}
    assert tokens_by_path[str(link)] == "<LOCAL_DATA_ROOT>"
    assert tokens_by_path[str(real)] == "<LOCAL_DATA_ROOT>"
    assert tokens_by_path[str(build_command_manifest._REPO_ROOT)] == "<REPO_ROOT>"
