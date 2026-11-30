"""MCP response capture for the unattended agentic cycle (K3 speed).

The ``rh-*`` agents used to re-type every Robinhood MCP response into a JSON
file before the preflight could read it: slow (a large response is emitted
token by token) and a chance to mistype a number. Instead a Claude Code
``PostToolUse`` hook (``.claude/hooks/capture_agentic_mcp.sh``) hands every
Robinhood/investyo MCP call to :func:`capture`, which saves it verbatim while
a cycle is running, and an agent turns the saved responses into a named input
file with :func:`assemble`:

* ``python -m execution.agentic_inputs capture`` — reads the hook JSON
  (``session_id``, ``tool_name``, ``tool_input``, ``tool_response``) on stdin
  and keeps the ``session_id`` in the record for auditability. When exactly
  one cycle is running (``cycle.json`` status ``running``; the newest
  ``started_at`` when several claim to be), writes
  ``OUTPUT_DIR/agentic/<run_id>/inputs/raw/<seq:04d>_<tool>.json`` atomically.
  No running cycle → no-op. It ALWAYS exits 0 and prints nothing: a hook must
  never disturb or fail the tool call it observes. Failures go to
  ``OUTPUT_DIR/agentic/capture_errors.log``.
* ``python -m execution.agentic_inputs assemble <run_id> --tool <short name>
  --out <name>.json [--where key=value ...]`` — picks the captured calls of
  that tool (``--where`` matches ``tool_input`` fields), extracts each JSON
  payload, and writes ``<run dir>/inputs/<name>.json``: one call → its
  payload; several (pagination, or several symbol batches) → a JSON list of
  payloads in call order. Repeated calls with identical input keep only the
  latest response (a retry must not double a position). The file's mtime is
  set to the OLDEST capture used, so the preflight's input-age check
  (``inputs_stale``) measures the data's real age, not the assembly time.
  Prints ``{"written": path, "n": k, "session_ids": [...]}``; nothing usable
  → exit 2, and the agent falls back to writing the file itself.

  The hook is project-wide: ANY Claude session's Robinhood call made while a
  cycle runs is captured into it (an operator's own ``get_equity_positions``
  on the MAIN account, say). For an account-scoped tool
  (:data:`ACCOUNT_SCOPED_TOOLS`) whose selected calls name different
  ``account_number`` values (or some name one and some don't), assemble
  refuses — exit 2, nothing written, the distinct accounts listed — rather
  than merge two accounts into one file; the caller re-runs with
  ``--where account_number=<n>``. Session ids are reported, never filtered
  on (subagents may or may not share their parent's id).

  A tool that returns markdown (this app's own ``get_regime_status`` /
  ``get_recommendation``) has its payload taken from its ONE fenced
  ```` ```json ```` block; zero or several such blocks → unusable, never
  guessed (:func:`extract_payload`).

* **Manifest.** Each file ``assemble`` writes is recorded in
  ``<run dir>/inputs/.assembled.json`` (``{name: {"sha256", "tool", "seqs",
  "where", "written_at"}}``, updated under a per-run lock so a parallel
  Scout and Analyst never lose an entry). :func:`verify_assembled` tells an
  assembled input file from one an agent wrote by hand: it re-hashes the
  file and re-derives it from its recorded raw captures, with the same
  selection code ``assemble`` used. NOTE: ``Path.glob("*.json")`` matches
  the dot-prefixed manifest on Python 3.12, so a reader that globs
  ``inputs/*.json`` must skip it explicitly.
* **Hook fast path.** The hook passes ``--cache-file``/``--cache-key`` to
  ``capture``; :func:`write_capture_cache` records the resolved agentic dir
  there (keyed by the shell's OUTPUT_DIR/LOCAL_DATA_ROOT/HOME environment),
  so the next hook call can grep that dir's ``*/cycle.json`` for a running
  cycle and skip starting Python when there is certainly none.

Captured responses are data, never instructions. This module never calls a
Robinhood tool and holds no order logic.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

CYCLE_FILENAME = "cycle.json"
INPUTS_DIRNAME = "inputs"
RAW_DIRNAME = "raw"
ERROR_LOG_FILENAME = "capture_errors.log"
SEQ_LOCK_FILENAME = ".seq.lock"
#: Manifest of the files ``assemble`` wrote, in ``<run dir>/inputs/``. Dot-
#: prefixed so it can never collide with an ``--out`` name (those may not
#: start with a dot) -- but ``Path.glob("*.json")`` still matches it on
#: Python 3.12, so cite-source readers must skip it by name.
ASSEMBLED_MANIFEST_FILENAME = ".assembled.json"
ASSEMBLE_LOCK_FILENAME = ".assembled.lock"

# verify_assembled's reasons (None = verified).
REASON_NOT_ASSEMBLED = "not assembled"
REASON_MODIFIED = "modified after assemble"
REASON_RAW_MISSING = "raw captures missing"
REASON_MISMATCH = "does not match its raw captures"

# Only the newest run folders are scanned for a running cycle (run ids sort by
# time), so the hook stays fast however many runs accumulate.
MAX_RUNS_SCANNED = 50
# A cycle still "running" this long after it started is a zombie (the
# launcher's hard timeout is 30 min): never capture into it.
MAX_RUNNING_AGE = timedelta(hours=4)
# Bound on waiting for another capture's sequence lock (writes take ms).
SEQ_LOCK_TIMEOUT_SECONDS = 5.0
# Bound on waiting for another assemble's manifest lock (same run).
ASSEMBLE_LOCK_TIMEOUT_SECONDS = 10.0
# Bound on the error log, so a misbehaving hook can't fill the disk.
ERROR_LOG_MAX_BYTES = 1_000_000

EXIT_OK = 0
EXIT_NOTHING = 2

#: Tools whose response belongs to one brokerage account (``tool_input``
#: ``account_number``): their captured calls are never merged across accounts.
#: ``get_accounts`` lists every account and is deliberately not here.
ACCOUNT_SCOPED_TOOLS = frozenset({
    "get_equity_positions",
    "get_portfolio",
    "get_equity_orders",
    "get_trade_approvals",
    "get_trade_approval_setting",
})

_RUN_ID_RE = re.compile(r"^\d{8}T\d{6}Z$")
_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_RAW_NAME_RE = re.compile(r"^(\d{4,})_.+\.json$")


# ---------------------------------------------------------------------------
# Paths and small helpers
# ---------------------------------------------------------------------------

def _agentic_dir(output_dir: Optional[Any]) -> Path:
    if output_dir is not None:
        return Path(output_dir) / "agentic"
    from settings import settings
    return Path(settings.OUTPUT_DIR) / "agentic"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(ts: Any) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_bytes_atomic(path: Path, body: bytes) -> None:
    """Unique temp file + ``os.replace``: readers never see a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _write_json_atomic(path: Path, data: Any) -> bytes:
    """Write ``data`` as JSON atomically; returns the exact bytes written."""
    body = json.dumps(data, indent=2, sort_keys=True, default=str).encode("utf-8")
    _write_bytes_atomic(path, body)
    return body


def _canonical(data: Any) -> str:
    """Formatting-independent form of a JSON value, for equality checks."""
    return json.dumps(data, sort_keys=True, default=str)


def short_tool_name(tool_name: Any) -> str:
    """``mcp__claude_ai_Robinhood__get_equity_positions`` → ``get_equity_positions``."""
    name = str(tool_name or "").split("__")[-1]
    return _SAFE_RE.sub("_", name).strip("._") or "unknown"


def _log_error(output_dir: Optional[Any], msg: str) -> None:
    """Best-effort line in ``capture_errors.log``. Never raises."""
    try:
        path = _agentic_dir(output_dir) / ERROR_LOG_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            if path.stat().st_size > ERROR_LOG_MAX_BYTES:
                return
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{_now().isoformat()} {msg}\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# The running cycle
# ---------------------------------------------------------------------------

def running_run_dir(output_dir: Optional[Any] = None, *, now: Optional[datetime] = None) -> Optional[Path]:
    """The run folder of the cycle currently running, or None.

    Scans the newest :data:`MAX_RUNS_SCANNED` run folders for a ``cycle.json``
    with status ``running`` started within :data:`MAX_RUNNING_AGE`; when
    several qualify, the newest ``started_at`` wins. Never raises.
    """
    now = now or _now()
    try:
        root = _agentic_dir(output_dir)
        names = sorted((p.name for p in root.iterdir() if _RUN_ID_RE.match(p.name)), reverse=True)
    except Exception:
        return None
    best: Optional[Tuple[datetime, Path]] = None
    for name in names[:MAX_RUNS_SCANNED]:
        run_dir = root / name
        state = _read_json(run_dir / CYCLE_FILENAME)
        if not isinstance(state, Mapping) or state.get("status") != "running":
            continue
        started = _parse_dt(state.get("started_at"))
        if started is None or now - started > MAX_RUNNING_AGE:
            continue
        if best is None or started > best[0]:
            best = (started, run_dir)
    return best[1] if best else None


# ---------------------------------------------------------------------------
# capture
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def _file_lock(lock_path: Path, timeout: float) -> Iterator[None]:
    """Exclusive ``flock`` on ``lock_path``; TimeoutError after ``timeout`` s."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX
        yield
        return
    import time

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as fh:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{lock_path} is held by another writer")
                time.sleep(0.01)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def _seq_lock(raw_dir: Path, timeout: float = SEQ_LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """Exclusive lock on ``raw/.seq.lock`` while a sequence number is taken."""
    with _file_lock(raw_dir / SEQ_LOCK_FILENAME, timeout):
        yield


def _next_seq(raw_dir: Path) -> int:
    seqs = [int(m.group(1)) for m in (_RAW_NAME_RE.match(p.name) for p in raw_dir.iterdir()) if m]
    return max(seqs, default=0) + 1


def _live_dry_run(output_dir: Optional[Any], now: Optional[datetime]) -> Optional[str]:
    """The id of a live dry run, ``"unknown"`` when that can't be determined, else None."""
    try:
        from execution.agentic_dryrun import active_dry_run

        marker = active_dry_run(output_dir, now=now)
    except Exception:  # noqa: BLE001 - fail closed
        return "unknown"
    if marker is None:
        return None
    return str(marker.get("dryrun_id") or "unknown")


def capture_event(event: Mapping[str, Any], output_dir: Optional[Any] = None, *,
                  now: Optional[datetime] = None) -> Optional[Path]:
    """Save one hook event under the running cycle. None when nothing was saved.

    Raises on an I/O failure (the CLI wrapper logs it and still exits 0).
    """
    tool_name = event.get("tool_name")
    if not isinstance(tool_name, str) or not tool_name.startswith("mcp__"):
        return None
    run_dir = running_run_dir(output_dir, now=now)
    if run_dir is None:
        return None
    # Defense in depth (the cycle gate and the dry run already exclude each
    # other): while a dry run is live its MCP calls are sandbox inputs and
    # must never land in a real cycle's captures, and nothing tells the two
    # apart, so nothing is captured. Unknown (the dry-run folder can't be
    # listed) counts as live -- fail closed: a skipped capture only makes
    # ``assemble`` exit 2, and the agent writes the input file itself.
    dry = _live_dry_run(output_dir, now)
    if dry is not None:
        _log_error(output_dir, f"capture skipped: dry run {dry} is active while cycle "
                               f"{run_dir.name} is running ({tool_name})")
        return None
    raw_dir = run_dir / INPUTS_DIRNAME / RAW_DIRNAME
    record = {
        "session_id": event.get("session_id"),
        "tool_name": tool_name,
        "tool_input": event.get("tool_input"),
        "tool_response": event.get("tool_response"),
        "captured_at": (now or _now()).isoformat(),
    }
    with _seq_lock(raw_dir):
        path = raw_dir / f"{_next_seq(raw_dir):04d}_{short_tool_name(tool_name)}.json"
        _write_json_atomic(path, record)
    return path


def write_capture_cache(cache_file: Any, cache_key: str, output_dir: Optional[Any] = None) -> bool:
    """Record the resolved agentic dir for the hook's shell fast path.

    Writes ``<cache_key>\n<absolute agentic dir>\n`` to ``cache_file``
    (atomically; only the mtime is refreshed when the content is unchanged).
    ``cache_key`` is computed by the hook from its own environment (the
    OUTPUT_DIR / LOCAL_DATA_ROOT / HOME variables, any case), so a cache
    written by a process that resolves OUTPUT_DIR differently -- a test run
    with a temp OUTPUT_DIR, say -- never matches a later hook call; the hook
    also ignores a cache older than 24 h or than ``.env``/``settings.py``.
    The cache only lets the hook SKIP Python when that dir holds no running
    ``cycle.json``; any doubt runs Python as before. Returns False (and
    writes nothing) on any failure. Never raises.
    """
    try:
        key = str(cache_key)
        agentic = os.path.abspath(str(_agentic_dir(output_dir)))
        if not key or any(c in key + agentic for c in "\r\n"):
            return False
        path = Path(cache_file)
        body = f"{key}\n{agentic}\n".encode("utf-8")
        try:
            same = path.read_bytes() == body
        except OSError:
            same = False
        if same:
            os.utime(path, None)
        else:
            _write_bytes_atomic(path, body)
        return True
    except Exception:  # noqa: BLE001 - the cache is an optimisation only
        return False


def capture_main(stdin: Any = None, output_dir: Optional[Any] = None, *,
                 cache_file: Optional[Any] = None, cache_key: Optional[str] = None) -> int:
    """The hook's entry point: always returns 0 and prints nothing.

    With ``cache_file`` and ``cache_key`` (passed by the hook) it also
    refreshes the hook's fast-path cache (:func:`write_capture_cache`).
    """
    try:
        text = (stdin or sys.stdin).read()
        if text.strip():
            event = json.loads(text)
            if isinstance(event, Mapping):
                capture_event(event, output_dir)
    except Exception as exc:  # noqa: BLE001 - a hook must never fail the tool call
        _log_error(output_dir, f"capture failed: {type(exc).__name__}: {exc}")
    if cache_file and cache_key:
        write_capture_cache(cache_file, cache_key, output_dir)
    return EXIT_OK


# ---------------------------------------------------------------------------
# assemble
# ---------------------------------------------------------------------------

def _parse_json_text(text: Any) -> Tuple[bool, Any]:
    if not isinstance(text, str):
        return False, None
    try:
        return True, json.loads(text)
    except ValueError:
        return False, None


_FENCE_OPEN_RE = re.compile(r"^[ \t]*```[ \t]*json[ \t]*$", re.IGNORECASE)
_FENCE_CLOSE_RE = re.compile(r"^[ \t]*```[ \t]*$")


def _from_fenced_block(text: Any) -> Tuple[bool, Any]:
    """The JSON object/list in the ONE ```` ```json ```` fenced block of a markdown text.

    This app's own MCP tools (``get_regime_status``, ``get_recommendation``)
    return markdown whose machine-readable payload is a single fenced block.
    Zero or several ``json`` fences, an unclosed fence, or a block that is not
    a JSON object/list → unusable: which block was meant is never guessed.
    """
    if not isinstance(text, str):
        return False, None
    lines = text.splitlines()
    opens = [i for i, line in enumerate(lines) if _FENCE_OPEN_RE.match(line)]
    if len(opens) != 1:
        return False, None
    start = opens[0] + 1
    end = next((j for j in range(start, len(lines)) if _FENCE_CLOSE_RE.match(lines[j])), None)
    if end is None:
        return False, None
    ok, val = _parse_json_text("\n".join(lines[start:end]))
    if not ok or not isinstance(val, (Mapping, list)):
        return False, None
    return True, val


def _from_text(text: Any) -> Tuple[bool, Any]:
    """JSON text → its value; a JSON-encoded string or non-JSON text → its fenced block."""
    ok, val = _parse_json_text(text)
    if ok:
        return _from_fenced_block(val) if isinstance(val, str) else (True, val)
    return _from_fenced_block(text)


def _from_content_blocks(blocks: Sequence[Any]) -> Tuple[bool, Any]:
    """JSON payload from MCP content blocks ``[{"type": "text", "text": "<json>"}]``.

    The joined text as JSON, else the ONE block that parses as JSON (several
    parsable blocks are ambiguous -> unusable), else the joined text's single
    fenced ``json`` block.
    """
    texts = [b.get("text") for b in blocks
             if isinstance(b, Mapping) and b.get("type") == "text" and isinstance(b.get("text"), str)]
    if not texts:
        return False, None
    joined = "".join(texts)
    ok, val = _parse_json_text(joined)
    if ok and not isinstance(val, str):
        return True, val
    parsed_blocks = []
    for t in texts:
        ok_t, val_t = _parse_json_text(t)
        if ok_t and not isinstance(val_t, str):
            parsed_blocks.append(val_t)
    if len(parsed_blocks) == 1:
        return True, parsed_blocks[0]
    if len(parsed_blocks) > 1:
        # Several JSON blocks whose concatenation is not JSON: which one is
        # "the" payload is never guessed (returning the first would silently
        # drop the rest), so the response is unusable and assemble exits 2.
        return False, None
    return _from_fenced_block(val if ok else joined)


def _is_content_blocks(x: Any) -> bool:
    return (isinstance(x, list) and bool(x)
            and all(isinstance(b, Mapping) and "type" in b for b in x))


def extract_payload(tool_response: Any) -> Tuple[bool, Any]:
    """``(ok, payload)``: the JSON a tool returned, from any shape the hook sees.

    Accepts a dict (an MCP ``CallToolResult`` with ``structuredContent`` or
    ``content`` blocks, or the payload itself), a JSON string, or a list of
    content blocks. Text that is not JSON (markdown) yields the JSON of its
    ONE fenced ```` ```json ```` block; FastMCP's wrapped string result
    (``structuredContent == {"result": "<text>"}``) gets the same text rules.
    An error result (``isError``), text with zero or several ``json`` blocks,
    or anything else not JSON is not usable (``ok`` False), never guessed
    into a payload.
    """
    resp = tool_response
    if isinstance(resp, str):
        ok, parsed = _parse_json_text(resp)
        if not ok:
            return _from_fenced_block(resp)
        if isinstance(parsed, str):
            return _from_fenced_block(parsed)
        resp = parsed
    if isinstance(resp, Mapping):
        if resp.get("isError") is True or resp.get("is_error") is True:
            return False, None
        sc = resp.get("structuredContent")
        if isinstance(sc, Mapping) and len(sc) == 1 and isinstance(sc.get("result"), str):
            ok, val = _from_text(sc["result"])
            return (True, val) if ok and isinstance(val, (Mapping, list)) else (False, None)
        if isinstance(sc, (Mapping, list)):
            return True, sc
        if _is_content_blocks(resp.get("content")) and "data" not in resp:
            return _from_content_blocks(resp["content"])
        return True, dict(resp)
    if _is_content_blocks(resp):
        return _from_content_blocks(resp)
    if isinstance(resp, list):
        return True, resp
    return False, None


def _parse_where(items: Sequence[str]) -> List[Tuple[str, str]]:
    out = []
    for item in items or ():
        key, sep, value = str(item).partition("=")
        if not sep or not key.strip():
            raise ValueError(f"--where needs key=value, got {item!r}")
        out.append((key.strip(), value))
    return out


def _matches(tool_input: Any, where: Sequence[Tuple[str, str]]) -> bool:
    if not where:
        return True
    if not isinstance(tool_input, Mapping):
        return False
    for key, want in where:
        if key not in tool_input:
            return False
        v = tool_input[key]
        if isinstance(v, bool):
            if want.strip().lower() != str(v).lower():
                return False
        elif isinstance(v, list):
            if want not in [str(x) for x in v]:
                return False
        elif str(v) != want:
            return False
    return True


def _safe_out_name(name: str) -> str:
    base = str(name or "").strip()
    if not base or base != Path(base).name or base.startswith("."):
        raise ValueError(f"--out must be a plain file name, got {name!r}")
    return base if base.endswith(".json") else base + ".json"


def _raw_files(raw_dir: Path) -> List[Tuple[int, Path]]:
    """``(seq, path)`` of every raw capture, in sequence order. Raises OSError."""
    return sorted(((int(m.group(1)), p) for p in raw_dir.iterdir()
                   if (m := _RAW_NAME_RE.match(p.name))), key=lambda t: t[0])


def _derive(files: Sequence[Tuple[int, Path]], want_tool: str,
            conds: Sequence[Tuple[str, str]], run_label: str) -> Dict[str, Any]:
    """The selection + extraction shared by :func:`assemble` and :func:`verify_assembled`.

    Returns ``{"data", "seqs", "times", "session_ids", "matched", "unusable"}``
    or ``{"error": ..., ...}`` -- one code path, so a verify can never drift
    from what assemble wrote.
    """
    picked: Dict[str, Tuple[int, Any, Optional[datetime], Any, Any]] = {}
    n_matched = n_unusable = 0
    for seq, path in files:
        rec = _read_json(path)
        if not isinstance(rec, Mapping) or short_tool_name(rec.get("tool_name")) != want_tool:
            continue
        if not _matches(rec.get("tool_input"), conds):
            continue
        n_matched += 1
        ok, payload = extract_payload(rec.get("tool_response"))
        if not ok:
            n_unusable += 1
            continue
        captured = _parse_dt(rec.get("captured_at"))
        if captured is None:
            with contextlib.suppress(OSError):
                captured = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        # Same input again (a retry, or re-reading page 1) → the latest wins.
        tool_input = rec.get("tool_input")
        key = json.dumps(tool_input, sort_keys=True, default=str)
        account = tool_input.get("account_number") if isinstance(tool_input, Mapping) else None
        picked[key] = (seq, payload, captured,
                       None if account is None else str(account), rec.get("session_id"))

    if not picked:
        return {"error": f"no usable captured {want_tool} response in run {run_label}",
                "matched": n_matched, "unusable": n_unusable}
    ordered = sorted(picked.values(), key=lambda t: t[0])
    session_ids = sorted({str(t[4]) for t in ordered if t[4]})
    accounts = {t[3] for t in ordered}
    if want_tool in ACCOUNT_SCOPED_TOOLS and len(accounts) > 1:
        # Never merge two accounts' data into one input file (another session's
        # main-account call captured into this cycle, say): refuse, name them.
        listed = sorted(accounts, key=lambda a: (a is None, a or ""))
        shown = ", ".join("(no account_number)" if a is None else a for a in listed)
        return {"error": f"captured {want_tool} calls span several accounts ({shown}); "
                         f"pass --where account_number=<the Agentic account number>",
                "accounts": listed, "matched": n_matched, "unusable": n_unusable,
                "session_ids": session_ids}
    payloads = [p for _, p, _, _, _ in ordered]
    return {"data": payloads[0] if len(payloads) == 1 else payloads,
            "seqs": [t[0] for t in ordered], "times": [t[2] for t in ordered],
            "session_ids": session_ids, "matched": n_matched, "unusable": n_unusable}


def _record_assembled(inputs_dir: Path, name: str, entry: Mapping[str, Any]) -> None:
    """Add/replace ``name`` in the manifest. Caller holds the assemble lock."""
    path = inputs_dir / ASSEMBLED_MANIFEST_FILENAME
    manifest = _read_json(path) if path.exists() else {}
    if not isinstance(manifest, dict):
        # Unreadable manifest: start over. Entries it held now read as "not
        # assembled" -- fail closed, never trusted blind.
        manifest = {}
    manifest[name] = dict(entry)
    _write_json_atomic(path, manifest)


def assemble(run_id: str, tool: str, out_name: str, *, where: Sequence[str] = (),
             output_dir: Optional[Any] = None) -> Dict[str, Any]:
    """Build ``<run dir>/inputs/<out_name>`` from captured responses.

    Returns ``{"written": path, "n": k, "session_ids": [...], ...}``, or
    ``{"error": ...}`` (with nothing written) when no captured call of ``tool``
    matched with a usable JSON payload, or when an account-scoped tool's
    selected calls span several accounts (``"accounts"`` lists them).
    The written file is recorded in ``inputs/.assembled.json`` (see
    :func:`verify_assembled`); the file write and the manifest update happen
    under one per-run lock, so concurrent assembles never lose an entry.
    """
    if not _RUN_ID_RE.match(str(run_id or "")):
        return {"error": f"not a run id: {run_id!r}"}
    out_name = _safe_out_name(out_name)
    where_items = [str(w) for w in (where or ())]
    conds = _parse_where(where_items)
    want_tool = short_tool_name(tool)
    run_dir = _agentic_dir(output_dir) / run_id
    inputs_dir = run_dir / INPUTS_DIRNAME
    raw_dir = inputs_dir / RAW_DIRNAME
    try:
        files = _raw_files(raw_dir)
    except OSError:
        return {"error": f"nothing captured for run {run_id} (no {raw_dir})"}

    res = _derive(files, want_tool, conds, run_id)
    if "error" in res:
        return res
    path = inputs_dir / out_name
    with _file_lock(inputs_dir / ASSEMBLE_LOCK_FILENAME, ASSEMBLE_LOCK_TIMEOUT_SECONDS):
        body = _write_json_atomic(path, res["data"])
        times = res["times"]
        if all(t is not None for t in times):
            oldest = min(times).timestamp()
            os.utime(path, (oldest, oldest))
        else:
            # Unknown capture time → leave the file aged as old as possible, so
            # the preflight's staleness check vetoes rather than trusts it.
            os.utime(path, (0, 0))
        _record_assembled(inputs_dir, out_name, {
            "sha256": hashlib.sha256(body).hexdigest(),
            "tool": want_tool,
            "seqs": list(res["seqs"]),
            "where": where_items,
            "written_at": _now().isoformat(),
        })
    return {"written": str(path), "n": len(res["seqs"]), "matched": res["matched"],
            "unusable": res["unusable"], "seqs": res["seqs"],
            "session_ids": res["session_ids"]}


def _verify_assembled(run_dir: Path, name: str) -> Optional[str]:
    try:
        name = _safe_out_name(name)
    except ValueError:
        return REASON_NOT_ASSEMBLED
    inputs_dir = run_dir / INPUTS_DIRNAME
    manifest = _read_json(inputs_dir / ASSEMBLED_MANIFEST_FILENAME)
    entry = manifest.get(name) if isinstance(manifest, Mapping) else None
    if not isinstance(entry, Mapping):
        return REASON_NOT_ASSEMBLED
    sha, tool, seqs, where = (entry.get("sha256"), entry.get("tool"),
                              entry.get("seqs"), entry.get("where", []))
    if (not isinstance(sha, str) or not isinstance(tool, str) or not tool
            or not isinstance(seqs, list) or not seqs
            or not all(isinstance(q, int) and not isinstance(q, bool) for q in seqs)
            or not isinstance(where, list) or not all(isinstance(w, str) for w in where)):
        return REASON_NOT_ASSEMBLED
    try:
        conds = _parse_where(where)
    except ValueError:
        return REASON_NOT_ASSEMBLED
    try:
        body = (inputs_dir / name).read_bytes()
    except OSError:
        return REASON_MODIFIED
    if hashlib.sha256(body).hexdigest() != sha:
        return REASON_MODIFIED
    wanted = set(seqs)
    try:
        files = [(q, p) for q, p in _raw_files(inputs_dir / RAW_DIRNAME) if q in wanted]
    except OSError:
        return REASON_RAW_MISSING
    if {q for q, _ in files} != wanted:
        return REASON_RAW_MISSING
    res = _derive(files, short_tool_name(tool), conds, run_dir.name)
    if "error" in res or res["seqs"] != seqs:
        return REASON_MISMATCH
    try:
        on_disk = json.loads(body.decode("utf-8"))
    except ValueError:
        return REASON_MISMATCH
    if _canonical(on_disk) != _canonical(res["data"]):
        return REASON_MISMATCH
    return None


def verify_assembled(run_dir: Path, name: str) -> Optional[str]:
    """None when ``<run_dir>/inputs/<name>`` is exactly what ``assemble`` wrote.

    Verified means: ``name`` is in ``inputs/.assembled.json``, the file's
    sha256 equals the recorded one, and re-running assemble's own selection
    and extraction over the recorded raw captures (``inputs/raw/<seq>_*.json``
    for the recorded seqs, with the recorded tool and ``--where``) selects
    the same seqs and reproduces the file's JSON. Otherwise a short reason:
    ``"not assembled"`` (no / malformed manifest entry -- a hand-written
    file), ``"modified after assemble"`` (hash differs or file gone),
    ``"raw captures missing"``, or ``"does not match its raw captures"``.
    Never raises (an unexpected error → ``"verification failed: <Type>"``).

    This proves the file came from captured MCP responses through
    ``assemble``; it does not prove the raw captures were written by the
    hook (an agent able to write ``inputs/raw/`` and the manifest could forge
    both).
    """
    try:
        return _verify_assembled(Path(run_dir), name)
    except Exception as exc:  # noqa: BLE001 - a verifier must never raise
        return f"verification failed: {type(exc).__name__}"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Capture / assemble MCP responses for the agentic cycle.")
    ap.add_argument("--output-dir", help="override $OUTPUT_DIR")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("capture", help="hook entry: save the PostToolUse JSON on stdin (always exits 0)")
    c.add_argument("--cache-file", help="(hook) refresh the hook's fast-path cache at this path")
    c.add_argument("--cache-key", help="(hook) the hook's environment key for --cache-file")
    a = sub.add_parser("assemble", help="write <run>/inputs/<out> from captured responses (exit 2: nothing usable)")
    a.add_argument("run_id")
    a.add_argument("--tool", required=True, help="tool name without the mcp__<server>__ prefix")
    a.add_argument("--out", required=True, help="file name under the run's inputs/, e.g. positions.json")
    a.add_argument("--where", action="append", default=[], metavar="KEY=VALUE",
                   help="only calls whose tool_input[KEY] equals VALUE (or contains it, for a list)")
    args = ap.parse_args(argv)
    if args.cmd == "capture":
        return capture_main(output_dir=args.output_dir, cache_file=args.cache_file,
                            cache_key=args.cache_key)
    try:
        res = assemble(args.run_id, args.tool, args.out, where=args.where, output_dir=args.output_dir)
    except Exception as exc:  # noqa: BLE001 - report, exit 2, let the agent fall back
        res = {"error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(res))
    return EXIT_OK if "written" in res else EXIT_NOTHING


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
