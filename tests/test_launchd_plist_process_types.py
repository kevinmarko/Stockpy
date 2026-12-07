"""Pin each launchd plist's ProcessType (docs/known_issues/daemon_background_qos_2026_12.md).

The always-on daemon (com.investyo.stack) runs at normal QoS: under Background
macOS moves it to the efficiency cores and coalesces its timers, which measurably
slowed every cycle. Every other job is a batch job nobody waits on and stays
Background, so it yields the CPU to the daemon and to the operator.
"""

from __future__ import annotations

import plistlib
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
PLISTS = sorted(SCRIPTS.glob("com.investyo.*.plist"))

STANDARD = {"com.investyo.stack"}


def _load(path: Path) -> dict:
    with path.open("rb") as fh:
        return plistlib.load(fh)


def test_plists_found():
    assert any(p.stem == "com.investyo.stack" for p in PLISTS)
    assert len(PLISTS) >= 2


@pytest.mark.parametrize("path", PLISTS, ids=lambda p: p.stem)
def test_process_type(path: Path):
    data = _load(path)
    expected = "Standard" if data["Label"] in STANDARD else "Background"
    assert data.get("ProcessType") == expected, (
        f"{path.name}: ProcessType {data.get('ProcessType')!r}, expected {expected!r}"
    )


def test_stack_header_explains_the_choice():
    text = (SCRIPTS / "com.investyo.stack.plist").read_text(encoding="utf-8")
    assert "PROCESS TYPE" in text and "install_stack_service.command" in text
