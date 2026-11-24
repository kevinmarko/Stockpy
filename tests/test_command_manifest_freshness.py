"""Freshness gate: the committed manifest's strategy_registry must match the
live STRATEGY_REGISTRY exactly.

cli_introspect/command_manifest.json is a committed, offline-built artifact
(scripts/build_command_manifest.py). Its ``strategy_registry`` field is the
single source of truth the webapp Commands screen's --strategy/--strategies
pickers read (see pilots/commands.py). If a strategy is added to or removed
from the live registry without regenerating the manifest, the webapp silently
drifts out of sync -- this test catches it.

The ``options_strategy_registry`` / ``paper_broker_options_strategy_registry``
keys were dropped with the options desk (2026-09, step 4a); a test below pins
their absence.

The file must also be machine-independent: path defaults are stored as tokens
(``<REPO_ROOT>/output``), never the build machine's absolute path -- see the
tests at the bottom.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from cli_introspect.path_tokens import ALL_TOKENS
from scripts.build_command_manifest import SENTINEL_DIR_PREFIX
from tests._offline_network_guard import blocked_external_network

# Importing scripts.refresh_validations builds its universe lists at import time
# (``_load_wide_universe`` -> universe_engine -> a live Wikipedia scrape). This
# runs at COLLECTION, once per xdist worker. The registry's strategy names do not
# depend on the roster, so fail the scrape the way a blocked network does (the
# module then uses its documented 30-name fallback) instead of hitting Wikipedia.
with blocked_external_network():
    from scripts.refresh_validations import STRATEGY_REGISTRY

_MANIFEST_PATH = Path(__file__).resolve().parent.parent / "cli_introspect" / "command_manifest.json"


def test_manifest_strategy_registry_matches_live_registry_exactly():
    data = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
    manifest_strategies = set(data.get("strategy_registry", []))
    live_strategies = set(STRATEGY_REGISTRY.keys())

    missing_from_manifest = live_strategies - manifest_strategies
    stale_in_manifest = manifest_strategies - live_strategies

    assert not missing_from_manifest and not stale_in_manifest, (
        "cli_introspect/command_manifest.json's strategy_registry has drifted from "
        "scripts.refresh_validations.STRATEGY_REGISTRY -- regenerate it with "
        "`python scripts/build_command_manifest.py`.\n"
        f"Missing from manifest (in STRATEGY_REGISTRY but not the file): {sorted(missing_from_manifest)}\n"
        f"Stale in manifest (in the file but not STRATEGY_REGISTRY): {sorted(stale_in_manifest)}"
    )


def test_manifest_has_no_options_registries():
    data = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert "options_strategy_registry" not in data
    assert "paper_broker_options_strategy_registry" not in data


def test_manifest_commands_match_targets():
    from cli_introspect.targets import TARGETS
    data = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
    manifest_commands = {cmd["name"] for cmd in data.get("commands", [])}
    # dead_letters is a plain list[str] of TARGETS names (build_command_manifest.py's
    # own type annotation), not a list of dicts -- unlike `commands`.
    manifest_dead_letters = set(data.get("dead_letters", []))
    all_manifest_names = manifest_commands | manifest_dead_letters
    
    target_names = {t.name for t in TARGETS}
    
    missing_from_manifest = target_names - all_manifest_names
    stale_in_manifest = all_manifest_names - target_names
    
    assert not missing_from_manifest and not stale_in_manifest, (
        "cli_introspect/command_manifest.json commands/dead_letters has drifted "
        "from cli_introspect.targets.TARGETS -- regenerate it with "
        "`python3 scripts/build_command_manifest.py`.\n"
        f"Missing from manifest (in TARGETS but not the file): {sorted(missing_from_manifest)}\n"
        f"Stale in manifest (in the file but not TARGETS): {sorted(stale_in_manifest)}"
    )


# --------------------------------------------------------------------------- #
# Machine independence: no build-machine path may be committed.
# --------------------------------------------------------------------------- #
# A default captured from ``_REPO_ROOT / "output"`` or ``settings.OUTPUT_DIR`` is
# an absolute path on whichever machine built the manifest; the builder rewrites
# it to a token (cli_introspect/path_tokens.py). These tests fail if one slips
# through -- e.g. a new root the tokenizer does not know about. The committed
# file once held a deleted ``/Users/.../.claude/worktrees/agent-*/output``.
# /Users/<name> (macOS), /home/<name> (Linux), /root (Linux root's home, e.g. a
# cloud container), and a Windows drive letter ("C:\..." or "C:/...").
_HOME_PATH_RE = re.compile(r"^(?:/Users/|/home/|/root(?:/|$)|[A-Za-z]:[\\/])")


def _iter_defaults(command: dict, trail: str = ""):
    here = f"{trail}{command.get('name', '?')}"
    for key in ("options", "positionals"):
        for spec in command.get(key) or []:
            yield f"{here} {spec.get('name', '?')}", spec.get("default")
    for sub in command.get("subcommands") or []:
        yield from _iter_defaults(sub, trail=f"{here} > ")


def _all_defaults() -> list[tuple[str, object]]:
    data = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
    return [pair for cmd in data.get("commands", []) for pair in _iter_defaults(cmd)]


def test_manifest_defaults_hold_no_absolute_home_paths():
    offenders = [
        (where, value)
        for where, value in _all_defaults()
        if isinstance(value, str) and _HOME_PATH_RE.match(value)
    ]
    assert not offenders, (
        "cli_introspect/command_manifest.json records machine-specific absolute "
        "paths as argparse defaults. Regenerate with "
        "`python scripts/build_command_manifest.py`; if these persist, teach "
        "scripts/build_command_manifest.py::_path_roots the root they live under.\n"
        + "\n".join(f"  {w}: {v!r}" for w, v in offenders)
    )


# A machine-specific path anywhere in the file's text, not only as a whole JSON
# string: a help description like "Default: /home/u/Stockpy/output" embeds one
# mid-string. The second alternative catches the build's own sentinel temp dir
# (``/tmp/command_manifest_x1y2/output``, ``/private/var/.../command_manifest_*``
# on macOS): it is random per build, so a help string that f-strings
# ``settings.OUTPUT_DIR`` would make the file differ on every run.
_MACHINE_PATH_IN_TEXT_RE = re.compile(
    r"(?:(?<![\w.~<>-])(?:/Users/|/home/|/root/|[A-Za-z]:\\\\)[^\"\s]*)"
    rf"|(?:[^\"\s]*{re.escape(SENTINEL_DIR_PREFIX)}[^\"\s]*)"
)


def _machine_paths_in(text: str) -> list[str]:
    return _MACHINE_PATH_IN_TEXT_RE.findall(text)


def test_manifest_text_has_no_home_directory_paths_anywhere():
    """Belt-and-braces over the whole file (descriptions included), not just
    ``default`` fields: a help string built with an f-string path would leak
    the build machine's home -- or the build's random sentinel dir -- the same
    way."""
    text = _MANIFEST_PATH.read_text(encoding="utf-8")
    hits = _machine_paths_in(text)
    assert not hits, f"machine-specific paths in the committed manifest: {hits}"


def test_machine_path_scan_catches_planted_paths():
    """The whole-file scan above must actually see each leak shape, including a
    path in the middle of a description and the sentinel temp dir."""
    planted = {
        "home default": '"default": "/home/u/Stockpy/output"',
        "mac home mid-string": '"description": "Default: /Users/k/Stockpy/output."',
        "root": '"description": "see /root/.stockpy_local"',
        "windows (JSON-escaped)": '"default": "C:\\\\Users\\\\k\\\\out"',
        "linux sentinel": '"description": "Default: /tmp/command_manifest_ab12cd/output"',
        "macOS sentinel": '"default": "/private/var/folders/x/T/command_manifest_9z/LOCAL_DATA_ROOT"',
    }
    for label, snippet in planted.items():
        assert _machine_paths_in(snippet), f"scan missed the {label} leak: {snippet}"


def test_machine_path_scan_ignores_tokens_and_relative_paths():
    clean = (
        '"default": "<REPO_ROOT>/output", "default": "<OUTPUT_DIR>/models", '
        '"default": "~/notes", "description": "Default: ./output or reports/", '
        '"name": "build_command_manifest.py"'
    )
    assert _machine_paths_in(clean) == []


def test_manifest_path_tokens_are_ones_the_reader_can_expand():
    """Every tokenised default must use a token pilots/commands.py expands --
    otherwise GET /commands would hand the webapp form a literal ``<TOKEN>``."""
    tokenised = [
        (where, value)
        for where, value in _all_defaults()
        if isinstance(value, str) and (value.startswith("<") or value.startswith("~"))
    ]
    bad = [
        (where, value)
        for where, value in tokenised
        if not any(value == t or value.startswith(t + "/") for t in ALL_TOKENS)
    ]
    assert not bad, f"unknown path tokens in the manifest: {bad}"
    # The two --output-dir defaults that motivated this check are tokenised.
    # Both scripts default to settings.OUTPUT_DIR (#1240), so they record
    # <OUTPUT_DIR>, not the old <REPO_ROOT>/output.
    assert ("daily_briefing.py --output-dir", "<OUTPUT_DIR>") in tokenised
    assert ("track_record_status.py --output-dir", "<OUTPUT_DIR>") in tokenised
