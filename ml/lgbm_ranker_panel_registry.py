"""
ml/lgbm_ranker_panel_registry.py
================================
The ML model registry records of paper-lab study L2's model, registered as
``lgbm_ranker_panel`` (``docs/experiments/l2_ml_ranker.md``, amendment of
2026-11-30, item 4). The model itself is fitted in
``validation/lab_ml_ranker.py``; this module only records the fits.

Two layers, both following the registry's own conventions:

* **One write-once record per fit**, under
  ``LOCAL_DATA_ROOT/ml_models/lgbm_ranker_panel/<retrain_day>_<source>_<sha16>.json``:
  the LightGBM model string, its SHA-256, the training window (first and last
  panel month, last label end ``t1``), row and month counts, gain importances,
  the LightGBM version, the seed, the parameters, the source (the frozen read or
  a live retrain) and the bars' end. A file is never rewritten. A second fit for
  the same retrain day with a different hash is written beside the first and
  reported as drift.
* **The ``lgbm_ranker_panel`` entry of the registry YAML**, set to the latest
  fit through ``ml/registry_io.py::update_model_metrics`` on the
  machine-global copy (``LOCAL_DATA_ROOT/ml_models/registry.yaml``; its repo
  mirror ``ml/registry.yaml`` holds the entry's static fields and is never
  written by a nightly lab run, so the operator's checkout stays clean).
  ``pbo`` is null (one configuration), so the entry is never deployable.

Isolation: every default path is under ``settings.LOCAL_DATA_ROOT``, which the
root ``conftest.py`` points at a temporary directory for the whole test session
before any import; tests pass their own directories too. The module is reached
only from the lab's own runner and sleeve builder, never from the pipeline.

Pure Python plus the registry helper: no network, no database.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger("ML.LGBMRankerPanelRegistry")

MODEL_KEY = "lgbm_ranker_panel"
RECORD_VERSION = 1


class RegistryWriteError(RuntimeError):
    """A fit record or the registry entry could not be written (fail closed)."""


def default_paths() -> Tuple[Path, Path]:
    """``(records_dir, registry_yaml)`` under ``settings.LOCAL_DATA_ROOT``."""
    from settings import settings

    root = Path(settings.LOCAL_DATA_ROOT) / "ml_models"
    return root / MODEL_KEY, root / "registry.yaml"


def model_sha256(model_string: str) -> str:
    return hashlib.sha256(model_string.encode("utf-8")).hexdigest()


def record_name(retrain_day: str, sha: str, source: str) -> str:
    """One file per (retrain day, source, model hash): the read's and a live
    retrain's record of the same day sit side by side (the fidelity check)."""
    return f"{retrain_day}_{source}_{sha[:16]}.json"


def _write_once(path: Path, text: str) -> bool:
    """Create ``path`` atomically; False (nothing written) if it exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return False
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def fit_record(fit: Mapping[str, Any], model_string: str, *, params: Mapping[str, Any],
               features: Sequence[str], source: str, bars_end: Optional[str],
               recorded_at: str) -> Dict[str, Any]:
    """The record of one fit (``fit`` is a ``lab_ml_ranker.walk_forward`` fit
    entry). The hash is recomputed from the model string, never trusted."""
    sha = model_sha256(model_string)
    if fit.get("model_sha256") and fit["model_sha256"] != sha:
        raise RegistryWriteError(f"fit {fit.get('retrain_day')}: its hash does not match its model string")
    return {
        "model_key": MODEL_KEY,
        "record_version": RECORD_VERSION,
        "retrain_day": fit["retrain_day"],
        "model_sha256": sha,
        "train_window": {"first_month": fit.get("first_month"), "last_month": fit.get("last_month"),
                         "last_t1": fit.get("max_t1")},
        "train_rows": fit.get("train_rows"),
        "train_months": fit.get("train_months"),
        "importance_gain": fit.get("importance_gain"),
        "pred_sd": fit.get("pred_sd"),
        "lightgbm_version": fit.get("lightgbm_version"),
        "seed": fit.get("seed"),
        "params": dict(params),
        "features": list(features),
        "source": source,
        "bars_end": bars_end,
        "recorded_at": recorded_at,
        "model_string": model_string,
    }


def read_records(records_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Every record on disk, oldest retrain day first (an unreadable file is
    logged and left out, never guessed)."""
    records_dir = Path(records_dir or default_paths()[0])
    out: List[Dict[str, Any]] = []
    if not records_dir.is_dir():
        return out
    for p in sorted(records_dir.glob("*.json")):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
            rec["_file"] = p.name
            out.append(rec)
        except Exception as exc:  # noqa: BLE001
            logger.warning("lgbm_ranker_panel record %s unreadable: %s", p, exc)
    return sorted(out, key=lambda r: (str(r.get("retrain_day")), str(r.get("_file"))))


def _ensure_entry(registry_path: Path) -> None:
    """Make sure the machine-global registry file holds the entry: when it is
    missing or lacks the key, seed it from ``load_registry()`` (the merged view
    of the repo file and the machine-global copy, the registry's own
    convention)."""
    from ml import registry_io

    have = registry_io._load_yaml_file(registry_path) if registry_path.exists() else {}
    if MODEL_KEY in ((have or {}).get("models") or {}):
        return
    merged = registry_io.load_registry()
    if MODEL_KEY not in ((merged or {}).get("models") or {}):
        raise RegistryWriteError(f"the registry has no {MODEL_KEY!r} entry to update")
    if have:
        merged = {**have, "models": {**(have.get("models") or {}), MODEL_KEY: merged["models"][MODEL_KEY]}}
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    registry_io._dump_registry(merged, registry_path)


def record_fits(fits: Sequence[Mapping[str, Any]], model_strings: Mapping[str, str], *,
                params: Mapping[str, Any], features: Sequence[str], source: str, bars_end: Optional[str],
                recorded_at: str, cv_dsr: Optional[float] = None, records_dir: Optional[Path] = None,
                registry_path: Optional[Path] = None) -> Dict[str, Any]:
    """Write every fit's record once and point the registry entry at the
    latest fit. Returns ``{"written", "existing", "drift", "entry"}``. Raises
    :class:`RegistryWriteError` when a fit has no model string or a write
    fails (the caller fails closed)."""
    d_records, d_registry = default_paths() if (records_dir is None or registry_path is None) else (None, None)
    records_dir = Path(records_dir or d_records)
    registry_path = Path(registry_path or d_registry)
    written: List[str] = []
    existing: List[str] = []
    drift: List[Dict[str, Any]] = []
    on_disk = {(r.get("retrain_day"), r.get("model_sha256")) for r in read_records(records_dir)}
    days_on_disk: Dict[str, set] = {}
    for day, sha in on_disk:
        days_on_disk.setdefault(str(day), set()).add(str(sha))
    for fit in fits:
        day = str(fit["retrain_day"])
        text = model_strings.get(day)
        if not text:
            raise RegistryWriteError(f"fit {day} has no model string to record")
        rec = fit_record(fit, text, params=params, features=features, source=source, bars_end=bars_end,
                         recorded_at=recorded_at)
        path = records_dir / record_name(day, rec["model_sha256"], source)
        try:
            new = _write_once(path, json.dumps(rec, indent=1, sort_keys=True))
        except OSError as exc:
            raise RegistryWriteError(f"record {path} not written: {exc}") from exc
        (written if new else existing).append(path.name)
        others = days_on_disk.get(day, set()) - {rec["model_sha256"]}
        if others:
            drift.append({"retrain_day": day, "model_sha256": rec["model_sha256"], "other_sha256": sorted(others)})
    entry = None
    if fits:
        latest = max(fits, key=lambda f: str(f["retrain_day"]))
        entry = update_entry(latest, model_strings[str(latest["retrain_day"])], params=params, features=features,
                             cv_dsr=cv_dsr, registry_path=registry_path, source=source)
    return {"written": written, "existing": existing, "drift": drift, "entry": entry,
            "records_dir": str(records_dir), "registry_path": str(registry_path)}


def update_entry(fit: Mapping[str, Any], model_string: str, *, params: Mapping[str, Any],
                 features: Sequence[str], cv_dsr: Optional[float], registry_path: Path,
                 source: str) -> Optional[Dict[str, Any]]:
    """Point the registry entry at ``fit`` unless it already holds a later
    retrain day. ``pbo`` is null, so ``deployable`` is derived false."""
    from ml import registry_io

    try:
        _ensure_entry(registry_path)
        current = ((registry_io._load_yaml_file(registry_path).get("models") or {}).get(MODEL_KEY) or {})
        have = current.get("trained_date")
        if have is not None and str(have) > str(fit["retrain_day"]):
            return dict(current)
        sha = model_sha256(model_string)
        return registry_io.update_model_metrics(
            MODEL_KEY, trained_date=str(fit["retrain_day"]), cpcv_dsr=cv_dsr, pbo=None,
            n_train=fit.get("train_rows"), path=registry_path,
            artifact_file=f"{MODEL_KEY}/{record_name(str(fit['retrain_day']), sha, source)}",
            hyperparameters={**dict(params), "lightgbm_version": fit.get("lightgbm_version"),
                             "seed": fit.get("seed")},
            train_window={"start": fit.get("first_month"), "end": fit.get("last_month"),
                          "n_dates": fit.get("train_months"), "last_t1": fit.get("max_t1"),
                          "model_sha256": sha},
            features=list(features),
        )
    except RegistryWriteError:
        raise
    except Exception as exc:  # noqa: BLE001 -- a registry problem fails the caller closed
        raise RegistryWriteError(f"the {MODEL_KEY} registry entry was not updated: {exc}") from exc


def compare_overlap(records: Sequence[Mapping[str, Any]], retrain_day: str) -> Dict[str, Any]:
    """The fidelity read's check (amendment item 4): the frozen read's record
    and the live record(s) for one overlapping retrain day. ``same_model`` is
    True only when both exist and every hash matches; otherwise the windows,
    rows and importances are returned side by side. Never a verdict."""
    day = [r for r in records if str(r.get("retrain_day")) == str(retrain_day)]
    read = [r for r in day if r.get("source") == "read"]
    live = [r for r in day if r.get("source") == "live"]
    out: Dict[str, Any] = {"retrain_day": retrain_day, "read": len(read), "live": len(live)}
    if not read or not live:
        out["same_model"] = None
        out["reason"] = "needs both a read record and a live record for this retrain day"
        return out
    shas = {r.get("model_sha256") for r in read + live}
    out["same_model"] = len(shas) == 1
    if not out["same_model"]:
        keys = ("model_sha256", "train_window", "train_rows", "train_months", "importance_gain", "lightgbm_version")
        out["side_by_side"] = [{"source": r.get("source"), **{k: r.get(k) for k in keys}} for r in read + live]
    return out
