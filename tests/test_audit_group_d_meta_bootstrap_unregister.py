"""Audit group D (w150): ``bootstrap_meta_registry`` revokes what it manages.

``global_meta_registry`` is a process-global singleton and the daemon is warm;
the old bootstrap only ever called ``register()``, so a labeler that became
non-deployable (or the feature being switched off) kept gating sizing until a
restart.
"""
import pytest

import ml.meta_bootstrap as mb
import ml.meta_labeling as ml_mod
from ml.meta_labeling import global_meta_registry
from settings import settings


class _FakeLabeler:
    def __init__(self, signal_id):
        self.signal_id = signal_id
        self._n_train_samples = 1


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    saved = dict(global_meta_registry._labelers)
    global_meta_registry._labelers.clear()
    monkeypatch.setattr(settings, "META_LABELING_ENABLED", True)
    monkeypatch.setattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", False)
    monkeypatch.setattr("ml.registry_io.load_registry", lambda *a, **k: {})
    monkeypatch.setattr(ml_mod.MetaLabeler, "load_latest",
                        classmethod(lambda cls, sid, **k: _FakeLabeler(sid)))
    yield
    global_meta_registry._labelers.clear()
    global_meta_registry._labelers.update(saved)


def _deployable(monkeypatch, value):
    monkeypatch.setattr(mb, "_is_deployable", lambda *a, **k: (value, 0.99, 0.1))


def test_non_deployable_after_registration_is_unregistered(monkeypatch):
    sid = mb.META_LABELED_SIGNAL_IDS[0]
    _deployable(monkeypatch, True)
    assert sid in mb.bootstrap_meta_registry()
    assert global_meta_registry.has(sid)

    _deployable(monkeypatch, False)          # the model is revoked
    assert mb.bootstrap_meta_registry() == []
    assert not global_meta_registry.has(sid)


def test_model_removed_from_disk_is_unregistered(monkeypatch):
    sid = mb.META_LABELED_SIGNAL_IDS[0]
    _deployable(monkeypatch, True)
    mb.bootstrap_meta_registry()
    monkeypatch.setattr(ml_mod.MetaLabeler, "load_latest", classmethod(lambda cls, s, **k: None))
    mb.bootstrap_meta_registry()
    assert not global_meta_registry.has(sid)


def test_disabled_flag_clears_managed_ids(monkeypatch):
    sid = mb.META_LABELED_SIGNAL_IDS[0]
    _deployable(monkeypatch, True)
    mb.bootstrap_meta_registry()
    monkeypatch.setattr(settings, "META_LABELING_ENABLED", False)
    assert mb.bootstrap_meta_registry() == []
    assert not global_meta_registry.has(sid)


def test_unmanaged_ids_are_never_touched(monkeypatch):
    global_meta_registry.register(_FakeLabeler("someone_elses_signal"))
    _deployable(monkeypatch, False)
    mb.bootstrap_meta_registry()
    monkeypatch.setattr(settings, "META_LABELING_ENABLED", False)
    mb.bootstrap_meta_registry()
    assert global_meta_registry.has("someone_elses_signal")


def test_still_deployable_stays_registered(monkeypatch):
    sid = mb.META_LABELED_SIGNAL_IDS[0]
    _deployable(monkeypatch, True)
    mb.bootstrap_meta_registry()
    assert sid in mb.bootstrap_meta_registry()
    assert global_meta_registry.has(sid)
