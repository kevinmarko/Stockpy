"""Scope a fake ``tensorflow`` to the one test module that needs it.

TensorFlow is optional (``requirements-optional.txt``), so the CNN-LSTM tests
replace it with ``types.ModuleType`` stubs. Those stubs used to be written into
``sys.modules`` (and onto ``forecasting_engine`` / ``cnn_lstm_worker``) at
module level, which never undoes them. pytest imports every test module at
collection time, before any test runs, so the fake stayed in place for every
later test in the same worker:

* ``importlib.util.find_spec("tensorflow")`` returned the stub's spec and said
  TensorFlow was installed (``tests/test_tensorflow_lazy_import.py`` failed in
  the slow step because of it);
* ``forecasting_engine.TENSORFLOW_AVAILABLE`` stayed ``True`` and
  ``cnn_lstm_worker``'s layer names stayed ``MagicMock`` objects.

See ``docs/known_issues/tensorflow_test_stub_leak_2026_11.md``.

Use it from a module-scoped autouse fixture, after importing the module under
test normally, so its import-time state is the real environment's::

    import cnn_lstm_worker

    @pytest.fixture(scope="module", autouse=True)
    def _tensorflow_stub_for_this_module():
        with scoped_tensorflow_stub(_TF_STUBS, cnn_lstm_worker, _BINDINGS):
            yield

pytest tears a module-scoped fixture down before it runs a test from another
module, so the stub is present only while this module's own tests run, also
under xdist, where tests from different modules interleave on one worker.
``tests/test_tensorflow_stub_scoping.py`` checks that nothing is left behind
and that no test module writes ``sys.modules`` at module level.
"""
from __future__ import annotations

import contextlib
import importlib.machinery
import sys
import types
from typing import Iterator, Mapping, Optional

import pytest


def stub_module(name: str) -> types.ModuleType:
    """An empty module with a real ``ModuleSpec``.

    The spec matters while the stub is installed: a spec-less module in
    ``sys.modules`` makes ``importlib.util.find_spec`` raise ``ValueError``
    (``docs/known_issues/pytorch_lightgbm_libomp_collision.md``).
    """
    module = types.ModuleType(name)
    module.__spec__ = importlib.machinery.ModuleSpec(name, None)
    return module


@contextlib.contextmanager
def scoped_tensorflow_stub(
    stubs: Mapping[str, types.ModuleType],
    target: Optional[types.ModuleType] = None,
    bindings: Optional[Mapping[str, object]] = None,
) -> Iterator[None]:
    """Install ``stubs`` in ``sys.modules`` and ``bindings`` on ``target``.

    Everything is put back on exit: a key that was absent is removed again and
    an attribute ``target`` did not have is deleted again (``raising=False``),
    because ``cnn_lstm_worker`` defines no layer names when TensorFlow is
    missing.
    """
    with pytest.MonkeyPatch.context() as mp:
        for name, module in stubs.items():
            mp.setitem(sys.modules, name, module)
        if bindings:
            if target is None:
                raise ValueError("bindings need a target module")
            for attr, value in bindings.items():
                mp.setattr(target, attr, value, raising=False)
        yield
