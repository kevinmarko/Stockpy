"""Once a session, ask ``claude -p`` for the agent arm's paper picks (study A1).

``python -m execution.agent_paper_launch [--check]`` -- exit 0 decided (with
``--check``: the gate is open), 3 skipped, 1 failed. ``--check-cli CLAUDE``
reports whether that executable knows every flag used here -- exit 0 yes,
4 flags missing, 5 could not check.

The model process gets one tool, WebSearch: no MCP server, no project hooks or
CLAUDE.md, no file or shell tool, an empty temporary working directory, a
whitelisted environment, and the packet on stdin. It can only return text, which
``execution.agent_paper_rules.validate_decision`` checks. Nothing here places an
order; the daemon's next cycle fills both arms from ``decision.json``.

Files under ``OUTPUT_DIR/agent_paper/<ET session>/``: ``packet.json`` (read),
``decision.json`` (write-once), ``attempt_<n>.started`` (written before the
model is launched, so an interrupted attempt still counts as a launch) and
``attempt_<n>.json`` for a failed attempt, ``attempt_<n>.answered`` as soon as the
model's answer is in, ``attempt_<n>.valid`` before a valid answer is saved, ``alert_sent`` once a push went out
for a session without a decision.

A session gets at most ``MAX_ANSWERED`` attempts in which the model returned an
answer that was then rejected, and at most ``MAX_LAUNCHES`` launches in all. An outage, a timeout or an
interrupted attempt is a launch only. A valid answer ends the session, even one
that could not be saved: asking again would replace it.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from execution.lab_files import write_once, write_once_json
from settings import settings
from shared.market_hours import et_session_date, is_nyse_trading_day, nyse_early_close

logger = logging.getLogger(__name__)

EXIT_DECIDED, EXIT_FAILED, EXIT_SKIPPED = 0, 1, 3
EXIT_CLI_FLAGS_MISSING, EXIT_CLI_UNCHECKED = 4, 5
HELP_TIMEOUT_SECONDS = 30
_monotonic = time.monotonic

#: Fixed by the study: changing the model or the prompt starts a new study.
MODEL = "opus"
PROMPT_PATH = Path(__file__).resolve().parent / "agent_paper_prompt.md"
TIMEOUT_SECONDS = 600
#: Per session: attempts that got an answer, and launches of any kind (one for every
#: timer tick of a full day, so an outage can last until the last tick).
MAX_ANSWERED = 2
MAX_LAUNCHES = 18
RAW_LIMIT = 4000

_ET = ZoneInfo("America/New_York")
WINDOW_OPEN_HM = (9, 45)
#: Early enough that an answer (TIMEOUT_SECONDS) and then a daemon cycle (up to
#: about 75 minutes apart) still come before agent_paper's entry cutoff.
WINDOW_CLOSE_HM = (14, 0)
WINDOW_CLOSE_HALF_DAY_HM = (11, 0)
#: The timer's step. The plist's ticks are :func:`tick_times` (pinned by a test).
TICK_MINUTES = 15

#: The only environment variables the model process inherits: enough to run the
#: CLI, reach the network and use its own login. No API, broker or data keys.
ENV_ALLOWLIST = frozenset({
    "HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "SHELL",
    "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE",
})


def build_argv(claude: str, system_prompt: str) -> List[str]:
    """The exact command (pinned by the tests). The packet goes on stdin."""
    return [
        claude, "-p",
        "--model", MODEL,
        "--tools", "WebSearch",
        "--allowedTools", "WebSearch",
        "--strict-mcp-config",
        "--restricted",
        "--safe-mode",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--permission-mode", "dontAsk",
        "--permission-prompts", "none",
        "--system-prompt", system_prompt,
        "--output-format", "json",
    ]


def tick_times() -> List[Tuple[int, int]]:
    """``(hour, minute)`` of every timer tick on a full day."""
    first = WINDOW_OPEN_HM[0] * 60 + WINDOW_OPEN_HM[1]
    last = WINDOW_CLOSE_HM[0] * 60 + WINDOW_CLOSE_HM[1]
    return [divmod(m, 60) for m in range(first, last + 1, TICK_MINUTES)]


def last_tick(*, half_day: bool) -> Tuple[int, int]:
    """The session's last tick inside the window: no retry comes after it."""
    close = WINDOW_CLOSE_HALF_DAY_HM if half_day else WINDOW_CLOSE_HM
    return max(t for t in tick_times() if t <= close)


def launcher_flags() -> List[str]:
    """Every option :func:`build_argv` passes."""
    return [a for a in build_argv("claude", "") if a.startswith("-")]


def missing_cli_flags(claude: str) -> Optional[List[str]]:
    """The launcher's flags ``claude --help`` does not list; None if it can't be told."""
    try:
        with tempfile.TemporaryDirectory(prefix="agent_paper_help_") as cwd:
            res = subprocess.run(
                [os.path.abspath(claude), "--help"], cwd=cwd, env=child_env(), capture_output=True,
                text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=HELP_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("agent_paper_launch: claude --help failed (%s)", type(exc).__name__)
        return None
    known: set = set()
    for line in (res.stdout or "").splitlines():
        # Option lines only: a flag named in a description is indented further.
        if re.match(r" {1,4}-", line):
            spec = re.split(r" {2,}", line.strip())[0]
            known.update(re.findall(r"(?<![\w-])--?[A-Za-z][\w-]*", spec))
    if res.returncode != 0 or not known:
        return None
    return [f for f in launcher_flags() if f not in known]


def child_env() -> Dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in ENV_ALLOWLIST}


def find_claude() -> Optional[str]:
    from scripts.agentic_timers import find_claude as _find

    found = _find(Path.home(), os.environ.get("PATH"))
    return str(found) if found else None


@contextlib.contextmanager
def _stop_signals() -> Iterator[Callable[[], None]]:
    """Turn SIGTERM/SIGHUP into ``SystemExit`` so the caller's cleanup runs.

    launchd sends SIGTERM on unload and logout; the default action would end
    Python at once and leave ``claude`` (its own session) running with no
    timeout. Yields ``arm()``: a signal that arrived earlier is raised there,
    where the child is already covered. Main thread only; the previous handlers
    are restored on exit.
    """
    if threading.current_thread() is not threading.main_thread():
        yield lambda: None
        return
    state: Dict[str, Any] = {"armed": False, "signum": None, "raised": False}

    def stop() -> None:
        state["armed"], state["raised"] = False, True  # never interrupt the cleanup
        raise SystemExit(128 + state["signum"])

    def handler(signum: int, _frame: Any) -> None:
        state["signum"] = signum
        if state["armed"]:
            stop()

    def arm() -> None:
        state["armed"] = True
        if state["signum"] is not None:
            stop()

    signals = [getattr(signal, n) for n in ("SIGTERM", "SIGHUP") if hasattr(signal, n)]
    previous = {s: signal.getsignal(s) for s in signals}
    try:
        for s in signals:
            signal.signal(s, handler)
        yield arm
    finally:
        state["armed"] = False
        for s, old in previous.items():
            signal.signal(s, signal.SIG_DFL if old is None else old)
        if state["signum"] is not None and not state["raised"]:
            raise SystemExit(128 + state["signum"])


def _run_cli(argv: Sequence[str], stdin: str, *, cwd: str, env: Dict[str, str],
             timeout: float) -> Tuple[int, str, str]:
    """Run the CLI in its own process group, so a timeout or a stop signal also
    kills it and its children."""
    with _stop_signals() as arm:
        proc = subprocess.Popen(
            list(argv), cwd=cwd, env=env, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            arm()
            out, err = proc.communicate(stdin, timeout=timeout)
        except BaseException:
            with contextlib.suppress(Exception):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(Exception):
                proc.communicate(timeout=10)
            raise
    return proc.returncode, out, err


def _rules() -> Any:
    from execution import agent_paper_rules

    return agent_paper_rules


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def root_dir() -> Path:
    return Path(settings.OUTPUT_DIR) / "agent_paper"


def session_dir(session: date) -> Path:
    return root_dir() / session.isoformat()


def attempts_used(directory: Path) -> int:
    """The highest attempt number with a start marker or a result file."""
    numbers = [0]
    if directory.is_dir():
        for p in directory.iterdir():
            m = re.fullmatch(r"attempt_(\d+)\.(started|json)", p.name)
            if m:
                numbers.append(int(m.group(1)))
    return max(numbers)


def answered_attempts(directory: Path) -> int:
    """Attempts counting towards ``MAX_ANSWERED``: an ``.answered`` marker, or a
    failure record. Fail closed: only a record that says ``"answered": false`` is
    left out, so an unreadable one counts. A start marker alone (interrupted)
    does not."""
    numbers = set()
    if directory.is_dir():
        for p in directory.iterdir():
            m = re.fullmatch(r"attempt_(\d+)\.(answered|json)", p.name)
            if not m:
                continue
            if m.group(2) == "answered":
                numbers.add(int(m.group(1)))
                continue
            try:
                record = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError):
                record = None
            if not (isinstance(record, dict) and record.get("answered") is False):
                numbers.add(int(m.group(1)))
    return len(numbers)


def limit_reached(directory: Path) -> Optional[str]:
    """Why no further attempt is possible this session (alert text), or None."""
    if directory.is_dir() and any(directory.glob("attempt_*.valid")):
        return "A valid answer could not be saved, and it is not asked for again"
    if answered_attempts(directory) >= MAX_ANSWERED:
        return f"No attempt is left: {MAX_ANSWERED} answered attempts failed"
    if attempts_used(directory) >= MAX_LAUNCHES:
        return f"No attempt is left: all {MAX_LAUNCHES} launches are used"
    return None


@contextlib.contextmanager
def launch_lock(*, create: bool = True) -> Iterator[bool]:
    """Non-blocking single-flight lock. False when held or unavailable.

    ``create=False`` (``--check``) writes nothing: no lock file yet means no
    launcher holds it."""
    try:
        import fcntl

        path = root_dir() / "launch.lock"
        if not create and not path.exists():
            fh = None
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = path.open("a+" if create else "r")
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("agent_paper_launch: cannot open the lock file (%s)", exc)
        yield False
        return
    if fh is None:
        yield True
        return
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    finally:
        fh.close()  # releases the flock


def _alert_once(directory: Path, session: date, why: str) -> None:
    """One push per session without a decision. Never raises."""
    try:
        if not write_once(directory / "alert_sent", "1\n"):
            return
        from alerting import notify

        notify(
            "Agent paper test: no decision today",
            f"{why} for {session.isoformat()}; neither arm enters this session.",
            priority="high",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_paper_launch: could not send the failure alert (%s)", exc)


def _alert_if_lost(now: datetime, reason: str) -> None:
    """Alert when no timer tick is left to get this session's decision: on the
    last tick, or after the window (a Mac that woke late). A reached attempt
    limit is named instead of the tick. Never raises."""
    try:
        if not getattr(settings, "AGENT_PAPER_ENABLED", True):
            return
        session = et_session_date(now)
        if is_nyse_trading_day(session) is not True:
            return
        early = nyse_early_close(session)
        if early is None:
            return
        et = _to_et(now)
        if (et.hour, et.minute) < last_tick(half_day=early):
            return
        from execution.agent_paper import START_DATE

        directory = session_dir(session)
        if session < START_DATE or (directory / "decision.json").exists() or _kill_switch_active():
            return
        _alert_once(directory, session,
                    limit_reached(directory) or f"No timer tick is left ({reason})")
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_paper_launch: could not check for a lost session (%s)", exc)


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------

@dataclass
class Gate:
    reason: Optional[str]                 # None = open
    session: Optional[date] = None
    packet: Optional[Dict[str, Any]] = None
    packet_text: str = ""


def _kill_switch_active() -> bool:
    try:
        from execution.kill_switch import GlobalKillSwitch

        return bool(GlobalKillSwitch().is_active())
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("agent_paper_launch: kill switch unreadable (%s)", exc)
        return True


def _to_et(now: datetime) -> datetime:
    return (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(_ET)


def evaluate_gate(now: datetime) -> Gate:
    """Every reason not to launch, except the lock (the caller holds it). Read-only."""
    if not getattr(settings, "AGENT_PAPER_ENABLED", True):
        return Gate("disabled")
    session = et_session_date(now)
    if is_nyse_trading_day(session) is not True:
        return Gate("not_a_session", session)
    early = nyse_early_close(session)
    if early is None:
        return Gate("not_a_session", session)
    et = _to_et(now)
    close = WINDOW_CLOSE_HALF_DAY_HM if early else WINDOW_CLOSE_HM
    if not WINDOW_OPEN_HM <= (et.hour, et.minute) <= close:
        return Gate("outside_window", session)

    directory = session_dir(session)
    if (directory / "decision.json").exists():
        return Gate("decision_exists", session)
    if limit_reached(directory):
        return Gate("attempts_exhausted", session)
    try:
        text = (directory / "packet.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        return Gate("packet_missing", session)
    except (OSError, UnicodeDecodeError):
        return Gate("packet_invalid", session)
    try:
        packet = json.loads(text)
        if not isinstance(packet, dict) or _rules().verify_packet(packet) is not True:
            return Gate("packet_invalid", session)
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("agent_paper_launch: packet could not be verified (%s)", exc)
        return Gate("packet_invalid", session)
    if str(packet.get("session")) != session.isoformat():
        return Gate("packet_wrong_session", session)
    if _kill_switch_active():
        return Gate("kill_switch", session)
    return Gate(None, session, packet, text)


# ---------------------------------------------------------------------------
# One attempt
# ---------------------------------------------------------------------------

class AttemptFailed(Exception):
    def __init__(self, code: str, detail: str, raw: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail, self.raw = code, detail, raw
        self.answered = False  # set by run(), from what the attempt reached


def parse_cli_result(stdout: str) -> Tuple[str, str, str]:
    """``(answer text, model, model_source)`` from ``--output-format json``."""
    try:
        data = json.loads(stdout)
        if isinstance(data, list):
            data = [e for e in data if isinstance(e, dict) and e.get("type") == "result"][-1]
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except (ValueError, IndexError) as exc:
        raise AttemptFailed("cli_bad_output", "stdout is not the CLI's JSON result", stdout) from exc
    answer = data.get("result")
    if data.get("is_error") or data.get("subtype") not in (None, "success"):
        raise AttemptFailed("cli_error", str(data.get("subtype") or "is_error"), str(answer or stdout))
    if not isinstance(answer, str) or not answer.strip():
        raise AttemptFailed("cli_bad_output", "the CLI result has no answer text", stdout)
    used = data.get("modelUsage")
    if isinstance(used, dict) and used:
        return answer, ",".join(sorted(str(k) for k in used)), "cli_result"
    return answer, MODEL, "requested_alias"


def _attempt(gate: Gate, number: int, progress: Dict[str, bool]) -> Dict[str, Any]:
    """Launch once and return the decision record, or raise :class:`AttemptFailed`.

    Once the model's answer text has been parsed, sets ``progress["answered"]`` and
    writes the ``.answered`` marker (before validation, so no later failure hides it)."""
    prompt = PROMPT_PATH.read_text(encoding="utf-8")
    claude = find_claude()
    if not claude:
        raise AttemptFailed("cli_missing", "no claude executable found")
    with tempfile.TemporaryDirectory(prefix="agent_paper_") as cwd:
        try:
            code, out, err = _run_cli(build_argv(claude, prompt), gate.packet_text,
                                      cwd=cwd, env=child_env(), timeout=TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as exc:
            raise AttemptFailed("timeout", f"no answer within {TIMEOUT_SECONDS} s") from exc
        except FileNotFoundError as exc:
            raise AttemptFailed("cli_missing", "the claude executable could not be started") from exc
    if code != 0:
        raise AttemptFailed("cli_nonzero", f"exit code {code}", (err or "") + (out or ""))
    answer, model, source = parse_cli_result(out)
    progress["answered"] = True
    write_once(session_dir(gate.session) / f"attempt_{number}.answered", "")
    rules = _rules()
    verdict = rules.validate_decision(answer, gate.packet)
    if isinstance(verdict, rules.Rejection):
        raise AttemptFailed(str(verdict.code), str(verdict.detail), answer)
    return {
        "session": gate.session.isoformat(),
        "decided_at": datetime.now(timezone.utc).isoformat(),
        "model": model,
        "model_source": source,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "packet_hash": gate.packet.get("packet_hash"),
        "decision": verdict.to_dict(),
        "attempt": number,
    }


def run(*, check: bool = False, now: Optional[datetime] = None) -> Tuple[int, str]:
    """``(exit code, one-line reason)``."""
    now = now or datetime.now(timezone.utc)
    started = _monotonic()
    with launch_lock(create=not check) as held:
        if not held:
            return EXIT_SKIPPED, "lock_held"
        gate = evaluate_gate(now)
        if check:
            return (EXIT_DECIDED, "gate_open") if gate.reason is None else (EXIT_SKIPPED, gate.reason)
        if gate.reason is not None:
            if gate.reason == "attempts_exhausted":
                # Covers a last attempt that was interrupted and so never alerted.
                directory = session_dir(gate.session)
                if not _kill_switch_active():
                    _alert_once(directory, gate.session,
                                limit_reached(directory) or "No attempt is left")
            else:
                _alert_if_lost(now, gate.reason)
            return EXIT_SKIPPED, gate.reason

        directory = session_dir(gate.session)
        number = attempts_used(directory) + 1
        if not write_once(directory / f"attempt_{number}.started",
                          datetime.now(timezone.utc).isoformat() + "\n"):
            return EXIT_SKIPPED, "attempt_already_started"
        progress = {"answered": False}
        try:
            record = _attempt(gate, number, progress)
            write_once(directory / f"attempt_{number}.valid", "")
            if not write_once_json(directory / "decision.json", record):
                return EXIT_SKIPPED, "decision_exists"
        except Exception as exc:  # noqa: BLE001 - every failure is recorded
            failure = exc if isinstance(exc, AttemptFailed) else AttemptFailed(
                "internal_error", f"{type(exc).__name__}: {exc}")
            failure.answered = progress["answered"]
            logger.warning("agent_paper_launch: attempt %d failed: %s", number, failure)
            try:
                write_once_json(directory / f"attempt_{number}.json", {
                    "session": gate.session.isoformat(), "attempt": number,
                    "answered": failure.answered,
                    "code": failure.code, "detail": failure.detail[:RAW_LIMIT],
                    "raw_output": failure.raw[:RAW_LIMIT],
                })
            except Exception as write_exc:  # noqa: BLE001
                logger.error("agent_paper_launch: could not record the failure (%s)", write_exc)
            why = limit_reached(directory)
            if why:
                if not _kill_switch_active():
                    _alert_once(directory, gate.session, why)
            else:
                # The attempt may have run past the last tick.
                _alert_if_lost(now + timedelta(seconds=_monotonic() - started), failure.code)
            return EXIT_FAILED, failure.code
        return EXIT_DECIDED, "decided"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Ask the agent for today's paper picks.")
    ap.add_argument("--check", action="store_true", help="evaluate the gate only; launch nothing")
    ap.add_argument("--check-cli", metavar="CLAUDE",
                    help="report whether this claude knows every flag the launcher passes")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.check_cli:
        missing = missing_cli_flags(args.check_cli)
        if missing is None:
            print(f"could not check which flags {args.check_cli} supports (--help failed)")
            return EXIT_CLI_UNCHECKED
        if missing:
            print(f"{args.check_cli} is missing flags the launcher needs: {', '.join(missing)}. "
                  "Update Claude Code.")
            return EXIT_CLI_FLAGS_MISSING
        print(f"{args.check_cli} supports every flag the launcher passes")
        return EXIT_DECIDED
    code, reason = run(check=args.check)
    print(f"{datetime.now(timezone.utc).isoformat()} agent_paper_launch: {reason}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
