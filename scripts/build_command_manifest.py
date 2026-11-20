"""scripts/build_command_manifest.py — regenerate cli_introspect/command_manifest.json.

Offline build step (run manually, like ``scripts/build_ticker_sector_map.py``).
Introspects every entry point in ``cli_introspect.targets.TARGETS`` — each in an
isolated subprocess so their heavy imports never touch this process — and writes
the flat JSON manifest that shell completion and the Pilots PWA consume.

Dead-letter, don't crash: an entry point that fails to introspect (import error,
timeout, exits before parse_args) is logged and listed under ``dead_letters`` in
the manifest, never aborting the whole build.

    python scripts/build_command_manifest.py
    python scripts/build_command_manifest.py --json   # print the manifest too
"""
from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Venv re-exec + .env loading -- must run before any third-party/project
# import below (see scripts/_bootstrap.py's module docstring for why).
from scripts._bootstrap import bootstrap  # noqa: E402
bootstrap()

from cli_introspect.capture import capture_command
from cli_introspect.path_tokens import (
    TOKEN_HOME,
    TOKEN_LOCAL_DATA_ROOT,
    TOKEN_OUTPUT_DIR,
    TOKEN_REPO_ROOT,
    tokenize_manifest,
)
from cli_introspect.targets import TARGETS

logger = logging.getLogger("build_command_manifest")

MANIFEST_PATH = _REPO_ROOT / "cli_introspect" / "command_manifest.json"

_STRATEGY_REGISTRY_TIMEOUT = 60


def _fetch_registry_via_subprocess(*, label: str, child_code: str, timeout: int) -> list[str]:
    """Run ``child_code`` in an isolated subprocess and parse its stdout as a
    JSON list of strings. Used by ``_fetch_strategy_registry`` -- see its
    docstring for the isolation rationale. Degrades to ``[]`` (never raises -- dead-letter, don't
    crash) on ANY failure: timeout, non-zero exit, or unparseable/wrong-shaped
    output.
    """
    try:
        proc = subprocess.run(
            [sys.executable, "-c", child_code],
            capture_output=True,
            text=True,
            cwd=str(_REPO_ROOT),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        logger.warning("%s: fetch timed out after %ss -- degraded to []", label, timeout)
        return []

    if proc.returncode != 0 or not proc.stdout.strip():
        detail = (proc.stderr or "").strip().splitlines()
        logger.warning(
            "%s: fetch failed (exit %s)%s -- degraded to []",
            label,
            proc.returncode,
            f": {detail[-1]}" if detail else "",
        )
        return []

    try:
        names = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        logger.warning("%s: unparseable output: %s -- degraded to []", label, exc)
        return []

    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        logger.warning("%s: unexpected shape %r -- degraded to []", label, type(names).__name__)
        return []
    return names


def _fetch_strategy_registry(*, timeout: int = _STRATEGY_REGISTRY_TIMEOUT) -> list[str]:
    """Fetch ``sorted(STRATEGY_REGISTRY.keys())`` via an isolated subprocess.

    This is the single source of truth the webapp Commands screen's
    ``--strategy``/``--strategies`` pickers read (`pilots/commands.py` passes
    the resulting ``strategy_registry`` manifest field straight through to
    ``GET /commands``) instead of a hand-maintained TS constant that can (and
    did) silently drift.

    Mirrors ``cli_introspect/capture.py``'s isolation philosophy rather than a
    plain top-level/in-process import: ``scripts.refresh_validations``
    heavy-imports pandas/numpy/the quant engines, and a bare try/except around
    an in-process import only catches a clean exception -- not a hang or a
    native crash, exactly the failure mode ``capture_command``'s
    subprocess+timeout was built to contain for every other introspection
    target. Degrades to ``[]`` (never raises -- dead-letter, don't crash) on
    ANY failure: timeout, non-zero exit, or unparseable/wrong-shaped output.
    """
    child_code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(_REPO_ROOT)!r})\n"
        "from scripts.refresh_validations import STRATEGY_REGISTRY\n"
        "print(json.dumps(sorted(STRATEGY_REGISTRY.keys())))\n"
    )
    return _fetch_registry_via_subprocess(label="strategy_registry", child_code=child_code, timeout=timeout)


#: Name prefix of the per-build temp directory holding the sentinel roots. It is
#: random per build, so any trace of it in the written manifest would break the
#: "byte-identical on every machine" property; tests/test_command_manifest_freshness.py
#: scans the committed file for it.
SENTINEL_DIR_PREFIX = "command_manifest_"


def _sentinel_data_roots(base: Path) -> tuple[Path, Path]:
    """``(LOCAL_DATA_ROOT, OUTPUT_DIR)`` sentinel directories under ``base``.

    Every introspection child runs with these two settings pointed here (real
    shell env beats ``.env`` and the runtime-flags store, so they always win).
    A parser default derived from ``settings.OUTPUT_DIR``/``LOCAL_DATA_ROOT``
    then lands under a directory that cannot also be the repo or ``$HOME``, so
    it is tokenised as ``<OUTPUT_DIR>``/``<LOCAL_DATA_ROOT>`` on every machine --
    including one whose real ``OUTPUT_DIR`` happens to be ``<repo>/output``,
    where a by-value match against the real setting would be ambiguous. It
    also keeps the children's import-time directory creation out of the
    operator's real data root. ``OUTPUT_DIR`` mirrors the settings default
    layout (``<LOCAL_DATA_ROOT>/output``).
    """
    local_data_root = base.resolve() / "LOCAL_DATA_ROOT"
    return local_data_root, local_data_root / "output"


def _path_roots(local_data_root: Path, output_dir: Path) -> list[tuple[Path, str]]:
    """``(path, token)`` pairs for :func:`tokenize_manifest`. Both the raw and the
    symlink-resolved form of each machine root are listed (macOS ``/var`` vs
    ``/private/var``, a symlinked home); longest match wins inside the tokenizer."""
    roots: list[tuple[Path, str]] = []
    for path, token in (
        (output_dir, TOKEN_OUTPUT_DIR),
        (local_data_root, TOKEN_LOCAL_DATA_ROOT),
        (_REPO_ROOT, TOKEN_REPO_ROOT),
        (Path.home(), TOKEN_HOME),
    ):
        for variant in {path, path.resolve()}:
            roots.append((variant, token))
    return roots


def build_manifest() -> dict:
    commands: list[dict] = []
    dead_letters: list[str] = []
    with tempfile.TemporaryDirectory(prefix=SENTINEL_DIR_PREFIX) as tmp:
        local_data_root, output_dir = _sentinel_data_roots(Path(tmp))
        child_env = {"LOCAL_DATA_ROOT": str(local_data_root), "OUTPUT_DIR": str(output_dir)}
        for t in TARGETS:
            spec = capture_command(t.kind, t.target, t.name, t.invocation, env_overrides=child_env)
            if spec is None:
                dead_letters.append(t.name)
            else:
                commands.append(spec)
                logger.info("introspected %s (%d option(s))", t.name, len(spec.get("options", [])))
        # Machine-independent manifest: no absolute build-machine path is
        # committed (see cli_introspect/path_tokens.py; pilots/commands.py
        # expands the tokens back for GET /commands).
        commands = tokenize_manifest(commands, _path_roots(local_data_root, output_dir))
    strategy_registry = _fetch_strategy_registry()
    logger.info("strategy_registry: %d strategy name(s)", len(strategy_registry))
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "command_count": len(commands),
        "dead_letters": dead_letters,
        "commands": commands,
        "strategy_registry": strategy_registry,
        # The options_strategy_registry / paper_broker_options_strategy_registry
        # keys were dropped with the options desk (2026-09, step 4a).
    }


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Regenerate the CLI command manifest.")
    parser.add_argument("--json", action="store_true", help="also print the manifest to stdout")
    parser.add_argument(
        "--output",
        default=str(MANIFEST_PATH),
        help=f"manifest output path (default: {MANIFEST_PATH})",
    )
    args = parser.parse_args()

    manifest = build_manifest()
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    logger.info(
        "wrote %s — %d command(s), %d dead-letter(s)%s",
        out_path,
        manifest["command_count"],
        len(manifest["dead_letters"]),
        f": {', '.join(manifest['dead_letters'])}" if manifest["dead_letters"] else "",
    )
    if args.json:
        print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
