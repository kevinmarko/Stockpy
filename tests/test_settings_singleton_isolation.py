"""Root conftest's ``_restore_live_settings_fields_after_each_test``.

Applying a runtime-flags store (``runtime_flags.apply_overrides``) writes onto
the process-wide ``settings`` singleton without monkeypatch. Before the
fixture existed, ``tests/test_daemon_runtime.py`` left ``KELLY_FRACTION=0.6``
behind and a later Kelly test on the same xdist worker failed
(``docs/known_issues/local_ci_red_on_main_test_clock_and_tf_stub_2026_11.md``).

The two tests run in file order and share an ``xdist_group``, so under
``--dist loadgroup`` they run on the same worker, one after the other.
"""
from __future__ import annotations

import json

import pytest

import runtime_flags
from settings import settings

pytestmark = pytest.mark.xdist_group("settings_singleton_isolation")

_OVERRIDE = 0.61803  # a value no default or test baseline uses
_AT_IMPORT = settings.KELLY_FRACTION


def test_a_store_override_lands_on_the_live_singleton(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_flags, "real_environment_keys", lambda: frozenset())
    store = tmp_path / "runtime_flags.json"
    store.write_text(json.dumps({
        "version": 1,
        "flags": {"KELLY_FRACTION": {"value": _OVERRIDE,
                                     "updated_at": "2026-01-01T00:00:00+00:00",
                                     "updated_by": "test"}},
    }), encoding="utf-8")
    runtime_flags.apply_overrides(settings, path=store)
    # The bare write the fixture must undo (no monkeypatch involved).
    assert settings.KELLY_FRACTION == _OVERRIDE


def test_b_the_next_test_sees_the_value_from_before():
    assert settings.KELLY_FRACTION != _OVERRIDE
    assert settings.KELLY_FRACTION == _AT_IMPORT
