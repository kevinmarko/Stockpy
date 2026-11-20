"""cli_introspect/path_tokens.py — machine-independent path defaults in the manifest.

An argparse default like ``_REPO_ROOT / "output"`` or ``settings.OUTPUT_DIR`` is
evaluated when the entry point builds its parser, so the captured value is an
absolute path on the machine that ran ``scripts/build_command_manifest.py``.
Committing that path makes ``cli_introspect/command_manifest.json`` change with
every checkout location, and serving it makes the webapp Commands form pre-fill
a directory that only exists on the build machine (it once pointed at a
deleted ``.claude/worktrees/agent-*`` directory).

The fix has two halves that share this module's token vocabulary:

  * **build** (``scripts/build_command_manifest.py``) — :func:`tokenize_manifest`
    rewrites every absolute default under a known root to a symbolic form
    (``<REPO_ROOT>/output``, ``<OUTPUT_DIR>``, ``~/...``) before the file is
    written.
  * **serve** (``pilots/commands.py``) — :func:`expand_manifest` turns the tokens
    back into this server's real paths, so ``GET /commands`` keeps returning a
    usable default. A token whose root is unknown on the server becomes
    ``None`` ("no known default") rather than a literal ``<TOKEN>`` string the
    form would pass to the script (CONSTRAINT #4: never fabricate).

Stdlib only: ``pilots/commands.py`` imports this on the Pilots API's
dependency-light path.
"""
from __future__ import annotations

import copy
import ntpath
import posixpath
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

TOKEN_OUTPUT_DIR = "<OUTPUT_DIR>"
TOKEN_LOCAL_DATA_ROOT = "<LOCAL_DATA_ROOT>"
TOKEN_REPO_ROOT = "<REPO_ROOT>"
TOKEN_HOME = "~"

#: Every token :func:`tokenize_value` can emit, for consumers and tests.
ALL_TOKENS: Tuple[str, ...] = (TOKEN_OUTPUT_DIR, TOKEN_LOCAL_DATA_ROOT, TOKEN_REPO_ROOT, TOKEN_HOME)

Roots = Iterable[Tuple[Path, str]]


def _is_absolute(value: str) -> bool:
    # Check both flavours so a manifest built on Windows is still recognised
    # (and tokenised) when the build or the check runs on POSIX, and vice versa.
    return posixpath.isabs(value) or ntpath.isabs(value)


def _relative_tail(value: str, root: str) -> Optional[str]:
    """Return ``value``'s path below ``root`` in ``/`` form, ``""`` for the root
    itself, or ``None`` when ``value`` is not inside ``root``.

    Matches on whole path components, so ``/home/u/Stockpy`` does not claim
    ``/home/u/Stockpy-live``.
    """
    root = root.rstrip("/\\")
    if not root:
        return None
    if value == root:
        return ""
    for sep in ("/", "\\"):
        if value.startswith(root + sep):
            return value[len(root) + 1:].replace("\\", "/")
    return None


def tokenize_value(value: Any, roots: Roots) -> Any:
    """Rewrite one absolute path under a known root to its symbolic form.

    ``roots`` is ``(path, token)`` pairs; the longest matching root wins, so a
    nested root (``OUTPUT_DIR`` inside ``LOCAL_DATA_ROOT``, either inside
    ``$HOME``) is named by its most specific token whatever order it is given
    in. Non-strings, relative paths and paths under no root pass through
    unchanged.
    """
    if not isinstance(value, str) or not _is_absolute(value):
        return value
    candidates = sorted(((str(p), t) for p, t in roots), key=lambda pt: len(pt[0]), reverse=True)
    for root, token in candidates:
        tail = _relative_tail(value, root)
        if tail is None:
            continue
        return f"{token}/{tail}" if tail else token
    return value


def expand_value(value: Any, roots: Mapping[str, Optional[Path]]) -> Any:
    """Inverse of :func:`tokenize_value` against this machine's roots.

    ``roots`` maps token -> real path (or ``None`` when unknown here). A value
    with no token passes through unchanged; a value whose token is unknown
    becomes ``None``.
    """
    if not isinstance(value, str):
        return value
    for token in ALL_TOKENS:
        if value == token or value.startswith(token + "/"):
            base = roots.get(token)
            if base is None:
                return None
            tail = value[len(token) + 1:]
            return str(Path(base) / tail) if tail else str(base)
    return value


def _map_specs(command: Dict[str, Any], fn) -> None:
    """Apply ``fn`` to every ``default``, in place, through options, positionals
    and nested subcommands. (``choices`` are fixed literals, never paths.)"""
    for key in ("options", "positionals"):
        for spec in command.get(key) or []:
            if isinstance(spec, dict) and "default" in spec:
                spec["default"] = fn(spec["default"])
    for sub in command.get("subcommands") or []:
        if isinstance(sub, dict):
            _map_specs(sub, fn)


def tokenize_manifest(commands: List[Dict[str, Any]], roots: Roots) -> List[Dict[str, Any]]:
    """Return a deep copy of ``commands`` with every path default tokenised."""
    roots = list(roots)
    out = copy.deepcopy(commands)
    for command in out:
        if isinstance(command, dict):
            _map_specs(command, lambda v: tokenize_value(v, roots))
    return out


def expand_manifest(commands: List[Dict[str, Any]], roots: Mapping[str, Optional[Path]]) -> List[Dict[str, Any]]:
    """Return a deep copy of ``commands`` with every token expanded for this machine."""
    out = copy.deepcopy(commands)
    for command in out:
        if isinstance(command, dict):
            _map_specs(command, lambda v: expand_value(v, roots))
    return out
