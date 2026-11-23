"""Make the repo's own ``.env`` read as empty inside a test process.

``settings.Settings`` reads the repo-anchored ``settings.ENV_PATH``, and a dozen
modules (``main_orchestrator``, ``api/*``, the daemon, ``scripts/_bootstrap``)
call ``load_dotenv(ENV_PATH)``, which copies the file into ``os.environ``. A
test process started from a checkout that holds the operator's real ``.env``
therefore saw its values on the ``settings`` singleton AND on every fresh
``Settings()``. Tests must see "no ``.env``", as in a worktree that has none.

The one choke point every reader shares is python-dotenv's
``DotEnv._get_stream`` (``dotenv_values``, ``load_dotenv`` and pydantic-settings'
own file source all go through it). ``install_empty_repo_dotenv()`` wraps it so
the repo ``.env`` path yields an empty stream while every other path (a test's
own tmp ``.env``) is read normally. ``ENV_PATH`` and ``Settings.model_config``
are left untouched, because ``tests/test_env_loading.py`` and
``tests/test_runtime_flags.py`` pin them to the real repo path.

Used by the root ``conftest.py`` and by fixture scripts that run as their own
subprocess (they never load ``conftest.py``). Stdlib + python-dotenv only, so it
can run before any platform import.
See docs/known_issues/pytest_loads_live_dotenv_2026_11.md.
"""

from __future__ import annotations

import io
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

_REPO_ENV = Path(__file__).resolve().parents[1] / ".env"
_INSTALLED_FLAG = "_stockpy_empty_repo_dotenv"


def _is_repo_env(path: Any) -> bool:
    if not path:
        return False
    try:
        p = os.path.abspath(os.fspath(path))
        return p == str(_REPO_ENV) or os.path.realpath(p) == os.path.realpath(str(_REPO_ENV))
    except (OSError, TypeError, ValueError):
        return False


def install_empty_repo_dotenv() -> None:
    """Idempotently make python-dotenv read the repo ``.env`` as empty."""
    from dotenv import main as dotenv_main

    original = dotenv_main.DotEnv._get_stream
    if getattr(original, _INSTALLED_FLAG, False):
        return

    @contextmanager
    def _get_stream(self: Any) -> Iterator[Any]:
        if _is_repo_env(getattr(self, "dotenv_path", None)):
            yield io.StringIO("")
            return
        with original(self) as stream:
            yield stream

    setattr(_get_stream, _INSTALLED_FLAG, True)
    dotenv_main.DotEnv._get_stream = _get_stream  # type: ignore[method-assign]
