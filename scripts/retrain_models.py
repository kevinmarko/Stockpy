"""
InvestYo Quant Platform - Automated Walk-Forward Retraining Orchestrator
========================================================================
THE single, standalone, scheduled entry point that retrains every production ML
model and refreshes ``ml/registry.yaml`` — the job the registry header long
*claimed* existed ("Updated automatically by the monthly retraining job ...")
but which was never actually written until now.

What it does
------------
1. Retrains the LGBM cross-sectional ranker via
   ``scripts.train_lgbm.run_training(...)``.
2. For each signal in ``ml.meta_bootstrap.META_LABELED_SIGNAL_IDS``, retrains
   its MetaLabeler via ``scripts.train_meta_labelers.train_signal(...)``.
3. Reads back ``ml.registry_io.load_registry()`` and prints a concise per-model
   summary (trained_date, cpcv_dsr, pbo, deployable).

Honest gating (do NOT re-implement here)
----------------------------------------
The ``deployable`` flag is re-derived inside ``update_model_metrics`` (called by
each trainer) from the run's real CPCV DSR/PBO via ``compute_deployable`` — the
single deployability gate (DSR > 0.95 AND PBO < 0.5). This orchestrator NEVER
sets, overrides, or loosens that gate. A model that honestly fails its gate is
reported ``deployable: false`` and is NOT treated as an error.

Dead-letter resilience (CONSTRAINT #6)
--------------------------------------
Each model's retraining is wrapped in its own try/except: one model raising an
exception is logged, recorded, and does NOT abort the others — every remaining
model is still retrained.

Exit code
---------
- ``0`` on completion, **even if some models are non-deployable** (failing a
  validation gate is an expected, honest outcome — not an error).
- Non-zero **only when a model's retraining raised a hard exception** (e.g. a
  training crash). Non-deployability alone never produces a non-zero exit.

Where it runs
-------------
This is an EXPENSIVE, standalone, scheduled job. It must NEVER run inside
``main_orchestrator.py`` / daemon pipeline cycles. It is scheduled monthly
via the launchd plist ``scripts/com.investyo.monthly-retrain.plist``
(``python -m scripts.retrain_models``).

CLI
---
    python -m scripts.retrain_models [--offline --registry-path P --save-dir D]
                                     [--tickers T,T,...] [--signals S,S,...]
                                     [--log-level LEVEL]
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

# Repo-root import shim so `python scripts/retrain_models.py` works from anywhere.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Venv re-exec + .env loading -- must run before any third-party/project
# import below (see scripts/_bootstrap.py's module docstring for why).
from scripts._bootstrap import bootstrap  # noqa: E402
bootstrap()

from ml.meta_bootstrap import META_LABELED_SIGNAL_IDS  # noqa: E402
from ml.model_promotion import CHALLENGER_DIRNAME  # noqa: E402
from ml.registry_io import load_registry  # noqa: E402
from scripts.train_lgbm import _DEFAULT_TICKERS, run_training  # noqa: E402
from scripts.train_meta_labelers import train_signal  # noqa: E402

logger = logging.getLogger("ML.RetrainModels")

_LGBM_MODEL_KEY = "lgbm_ranker"


@dataclass
class ModelResult:
    """Per-model outcome of a retraining attempt (bookkeeping only).

    ``ok`` is ``False`` ONLY when the trainer raised a hard exception — NOT when
    a model merely failed its (honest) deployability gate.
    """

    model_key: str
    ok: bool
    error: Optional[str] = None
    # Champion/challenger outcome (ml/model_promotion.py): True when the new
    # model went live, False when the current one was kept, None when no new
    # model was produced (skipped run or crash).
    promoted: Optional[bool] = None


@dataclass
class RetrainReport:
    results: List[ModelResult] = field(default_factory=list)

    @property
    def crashed(self) -> List[ModelResult]:
        return [r for r in self.results if not r.ok]

    @property
    def any_crash(self) -> bool:
        return len(self.crashed) > 0


def retrain_all(
    *,
    tickers: Optional[List[str]] = None,
    signals: Optional[List[str]] = None,
    offline: bool = False,
    registry_path: Optional[Path] = None,
    save_dir: Optional[Path] = None,
) -> RetrainReport:
    """Retrain the LGBM ranker + every configured meta-labeler.

    Each model is trained inside its own try/except so one crash never aborts
    the rest (dead-letter resilience). Returns a :class:`RetrainReport` whose
    ``any_crash`` flag drives the process exit code. This function itself never
    raises for a per-model failure — it records it and continues.

    ``offline`` trains on synthetic data, which must never reach the shared
    model dir/registry (audit w137, 2026-11-30): ``confirm_shared_write`` is
    passed only on non-offline runs, and both trainers refuse a synthetic
    run that has no isolated ``registry_path`` and ``save_dir`` (each such
    refusal is recorded as that model's crash).
    """
    # Staleness sweep: warn (once per model, deduped) about any model that was
    # already past its retrain window BEFORE this run started. Lazy-imported
    # (pilots.models pulls in shared.help_content's own import chain) and
    # wrapped so a staleness-check failure can never block the actual
    # retraining below (CONSTRAINT #6).
    try:
        from pilots.models import model_registry_rows
        import alerting

        for row in model_registry_rows():
            if row.get("needs_retrain") is True:
                alerting.send_model_staleness_alert(row["name"], row["age_days"])
    except Exception as exc:  # noqa: BLE001 - a staleness check must never block retraining
        logger.warning("Model staleness sweep failed: %s", exc)

    report = RetrainReport()

    lgbm_tickers = tickers if tickers else list(_DEFAULT_TICKERS)
    signal_ids = signals if signals else list(META_LABELED_SIGNAL_IDS)
    save_dir = Path(save_dir) if save_dir is not None else None
    lgbm_save_path = (
        save_dir / f"lgbm_{datetime.now(timezone.utc):%Y%m%d}.pkl"
        if save_dir is not None else None
    )

    # ---- 1. LGBM cross-sectional ranker -------------------------------------
    logger.info("Retraining LGBM ranker (%d tickers, offline=%s) ...",
                len(lgbm_tickers), offline)
    try:
        summary = run_training(
            lgbm_tickers,
            offline=offline,
            save_path=lgbm_save_path,
            registry_path=registry_path,
            # A real-data scheduled retrain is a genuine, intentional
            # production training run -- confirm_shared_write=True is the
            # deliberate opt-in run_training() requires whenever
            # save_path/registry_path are left unset. Never for --offline:
            # synthetic-data models must not reach the shared registry.
            confirm_shared_write=not offline,
            # FMP PR 4: bars come from an admitted FMP bar store job. The
            # monthly launchd run starts at 04:00 local, at the edge of the
            # daytime window, so it is forced (the ledger still checks the
            # budget; force lifts only the bulk-hours rule).
            force_admission=True,
        )
        logger.info(
            "LGBM ranker retrained: dsr=%s pbo=%s n_train=%s deployable=%s",
            summary.get("dsr"), summary.get("pbo"),
            summary.get("n_train"), summary.get("deployable"),
        )
        # None when no model was produced (nothing to promote or keep).
        promoted = summary.get("promoted") if summary.get("model_path") else None
        if promoted is False:
            logger.warning(
                "LGBM ranker: the current model stays live (%s).",
                (summary.get("promotion") or {}).get("reason"),
            )
        report.results.append(ModelResult(
            _LGBM_MODEL_KEY, ok=True,
            promoted=promoted,
        ))
    except Exception as exc:  # noqa: BLE001 — dead-letter: record + continue
        logger.error("LGBM ranker retraining CRASHED (%s) — continuing.", exc,
                     exc_info=True)
        report.results.append(ModelResult(_LGBM_MODEL_KEY, ok=False, error=str(exc)))

    # ---- 2. Meta-labelers, one per configured signal ------------------------
    for signal_id in signal_ids:
        model_key = f"meta_labeler_{signal_id}"
        logger.info("Retraining meta-labeler %r ...", signal_id)
        try:
            # train_signal is itself dead-letter safe (returns None on skip),
            # but we still guard against a hard raise here.
            path = train_signal(
                signal_id,
                force_synthetic=offline,
                update_registry=True,
                registry_path=registry_path,
                models_dir=save_dir,
                force_admission=True,  # FMP PR 4: see the LGBM call above
            )
            promoted: Optional[bool] = None
            if path is None:
                logger.warning(
                    "Meta-labeler %r not retrained (insufficient data / skipped) "
                    "— not an error.", signal_id,
                )
            elif Path(path).parent.name == CHALLENGER_DIRNAME:
                promoted = False
                logger.warning(
                    "Meta-labeler %r: the current model stays live; the new one "
                    "is at %s.", signal_id, path,
                )
            else:
                promoted = True
                logger.info("Meta-labeler %r retrained → %s", signal_id, path)
            report.results.append(ModelResult(model_key, ok=True, promoted=promoted))
        except Exception as exc:  # noqa: BLE001 — dead-letter: record + continue
            logger.error("Meta-labeler %r retraining CRASHED (%s) — continuing.",
                         signal_id, exc, exc_info=True)
            report.results.append(ModelResult(model_key, ok=False, error=str(exc)))

    return report


def _print_summary(report: RetrainReport, registry_path: Optional[Path] = None) -> None:
    """Print a concise per-model summary read back from the registry."""
    registry = load_registry(registry_path)
    models = registry.get("models", {}) if isinstance(registry, dict) else {}

    print("\n=== Retraining Summary ===")
    for res in report.results:
        entry = models.get(res.model_key, {})
        if res.ok:
            outcome = {
                True: "new model promoted",
                False: "kept the current model (new one in challengers/)",
                None: "no new model",
            }[res.promoted]
            print(
                f"  {res.model_key}: {outcome}; live row: "
                f"trained_date={entry.get('trained_date')} "
                f"dsr={entry.get('cpcv_dsr')} "
                f"pbo={entry.get('pbo')} "
                f"deployable={entry.get('deployable')}"
            )
        else:
            print(f"  {res.model_key}: CRASHED ({res.error})")

    n_ok = sum(1 for r in report.results if r.ok)
    n_crash = len(report.crashed)
    n_deployable = sum(
        1 for r in report.results
        if r.ok and models.get(r.model_key, {}).get("deployable") is True
    )
    print(
        f"\n  {n_ok}/{len(report.results)} model(s) retrained without crashing; "
        f"{n_deployable} deployable; {n_crash} crashed."
    )
    if n_crash:
        print("  Exit code will be non-zero because at least one model crashed.")


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Retrain all InvestYo ML models and refresh ml/registry.yaml.",
    )
    p.add_argument(
        "--offline", action="store_true",
        help="Use synthetic / deterministic panels (no network) — for CI.",
    )
    p.add_argument(
        "--tickers", type=str, default=None,
        help="Comma-separated ticker universe for the LGBM ranker "
             "(default: scripts.train_lgbm._DEFAULT_TICKERS).",
    )
    p.add_argument(
        "--signals", type=str, default=None,
        help="Comma-separated subset of meta-labeled signal_ids to retrain "
             "(default: all in META_LABELED_SIGNAL_IDS).",
    )
    p.add_argument(
        "--registry-path", type=str, default=None,
        help="Override registry.yaml path (for tests).",
    )
    p.add_argument(
        "--save-dir", type=str, default=None,
        help="Write model artifacts to this directory instead of the shared "
             "model dir. --offline (synthetic data) requires it and "
             "--registry-path.",
    )
    p.add_argument("--log-level", type=str, default="INFO")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    tickers = (
        [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
        if args.tickers else None
    )
    signals = (
        [s.strip() for s in args.signals.split(",") if s.strip()]
        if args.signals else None
    )
    registry_path = Path(args.registry_path) if args.registry_path else None
    save_dir = Path(args.save_dir) if args.save_dir else None

    report = retrain_all(
        tickers=tickers,
        signals=signals,
        offline=args.offline,
        registry_path=registry_path,
        save_dir=save_dir,
    )
    _print_summary(report, registry_path)

    # Exit non-zero ONLY on a hard crash — a non-deployable model is expected.
    return 1 if report.any_crash else 0


if __name__ == "__main__":
    raise SystemExit(main())
