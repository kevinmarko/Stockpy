"""
tests/test_settings_keysets.py
==============================
Structural tests for ``settings_keysets.py`` — the committed ``BOOTSTRAP_KEYS``
/ ``DANGEROUS_KEYS`` constants for the runtime settings store.

These deliberately do NOT test "the set contains what I typed". Each class
pins a property that would be violated by a *real* change somewhere else in
the tree:

``TestNamesAreRealFields``
    Every name resolves to a live ``Settings.model_fields`` entry. A typo, or
    a field renamed/removed in ``settings.py``, fails here instead of silently
    classifying nothing.

``TestModuleIsADependencyFreeLeaf``
    AST-asserts the module imports nothing but ``__future__``. This is the
    load-bearing constraint: a later ``runtime_flags.py`` will be a stdlib-only
    leaf imported BY ``settings.py`` and will import ``BOOTSTRAP_KEYS`` from
    here, so a single ``from settings import settings`` added to
    ``settings_keysets.py`` would create an import cycle at that point. Cheap
    to assert now, expensive to discover later.

``TestSetRelationships``
    The partition properties — including the two overlaps that are EXPECTED,
    pinned to their exact contents so a new one cannot appear by accident.

``TestExistingEditorsAreNotBootstrap``
    None of the 133 keys the five shipped ``api/pilots_api.py`` editors expose
    is bootstrap-only. True today; pinned going forward.

``TestLivenessCrossReference``
    Cross-checks every ``BOOTSTRAP_KEYS`` field against the liveness report
    computed LIVE from the current tree (not the committed
    ``docs/settings_liveness.json``, which only the nightly job refreshes).
    Two fields disagree, knowingly — the
    expectation is per-key and explicit, so the disagreement is asserted
    rather than suppressed, and a CHANGE in either direction fails.

``TestHandSetMarkerDrift``
    Re-derives the "never GUI-writable / hand-set in .env only" marker set
    from the CURRENT ``settings.py`` and asserts it equals
    ``HAND_SET_ONLY_KEYS``. It never reads the committed census artifact
    (refreshed nightly, so a PR would see a day-old copy; the artifact's own
    freshness guard is
    ``tests/test_measure_settings_census.py::TestCommittedArtifactIsFresh``).
    This is the test that fires when someone
    adds a hand-set-only field to ``settings.py`` and forgets this module.

``TestDangerousKeysAlreadyExposedByShippedEditors``
    Pins the exact set of ``DANGEROUS_KEYS`` that ALREADY have a live,
    shipped, un-confirmed write path. Not a bug to fix here — a finding to
    keep visible until the confirmation UI lands.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import settings_keysets as ks
from settings import Settings
import shared.env_io as env_io
import api.pilots_api as pilots_api
from tests import _live_settings_artifacts as live_artifacts

# Keep all tests in this file on a single xdist worker so the class-scoped
# fixtures (which import api.pilots_api and settings at class scope) are built
# once, not once per worker that gets a split share of the file.
# TestLivenessCrossReference needs the (~12 s, process-cached) live liveness scan, so this module
# shares the group of the other users of that scan: it runs on one worker and scans once.
pytestmark = pytest.mark.xdist_group(live_artifacts.XDIST_GROUP)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "settings_keysets.py"

MODEL_FIELDS = set(Settings.model_fields)

# The four independently-shipped scoped settings editors in api/pilots_api.py.
# Each already has its own GET/PUT pair and its own write-permission gate.
EDITOR_INDEXES = {
    "_TUNABLE_INDEX": pilots_api._TUNABLE_INDEX,
    "_SENTIMENT_INDEX": pilots_api._SENTIMENT_INDEX,
    "_SECTOR_SELECTION_INDEX": pilots_api._SECTOR_SELECTION_INDEX,
    "_FMP_INDEX": pilots_api._FMP_INDEX,
}
ALL_EDITOR_KEYS = set().union(*(set(idx) for idx in EDITOR_INDEXES.values()))


def _liveness_status(payload: dict, key: str) -> str:
    """Return ``"live_safe"`` / ``"restart_required"`` / ``"no_op"`` / ``"absent"``.

    ``docs/settings_liveness.json`` stores ``live_safe``/``no_op`` as lists and
    ``restart_required`` as a dict keyed by field name (its value is the list
    of capture sites), so membership has to be tested per-shape.
    """
    if key in payload["restart_required"]:
        return "restart_required"
    if key in payload["live_safe"]:
        return "live_safe"
    if key in payload["no_op"]:
        return "no_op"
    return "absent"


class TestNamesAreRealFields:
    """Every classified name must be a live ``Settings`` field."""

    @pytest.mark.parametrize(
        "set_name",
        ["BOOTSTRAP_KEYS", "DANGEROUS_KEYS", "HAND_SET_ONLY_KEYS", "SAFETY_CRITICAL_KEYS"],
    )
    def test_all_names_are_settings_fields(self, set_name):
        keys = getattr(ks, set_name)
        unknown = sorted(keys - MODEL_FIELDS)
        assert not unknown, (
            f"{set_name} names {len(unknown)} field(s) that do not exist in "
            f"Settings.model_fields: {unknown}. Either a typo, or settings.py "
            f"renamed/removed the field and settings_keysets.py was not updated "
            f"— a stale entry classifies nothing and fails silently in production."
        )

    def test_sets_are_frozensets(self):
        # HAND_SET_ONLY_KEYS is deliberately excluded from the non-empty
        # check: as of 2026-08-08 all 12 fields it used to hold were
        # reclassified into ALLOWED_KEYS + SAFETY_CRITICAL_KEY_REASONS by
        # explicit operator decision (PR #630 audit) -- see that module's own
        # comment. An empty frozenset is the correct, honest current state,
        # not a bug; DANGEROUS_KEYS/SAFETY_CRITICAL_KEYS are still checked
        # non-empty since they carry live classifications.
        for name in ("BOOTSTRAP_KEYS", "DANGEROUS_KEYS", "HAND_SET_ONLY_KEYS", "SAFETY_CRITICAL_KEYS"):
            value = getattr(ks, name)
            assert isinstance(value, frozenset), f"{name} must be a frozenset, got {type(value)}"
        for name in ("BOOTSTRAP_KEYS", "DANGEROUS_KEYS", "SAFETY_CRITICAL_KEYS"):
            assert getattr(ks, name), f"{name} is empty"

    def test_dangerous_keys_is_exactly_the_union_of_its_two_sources(self):
        assert ks.DANGEROUS_KEYS == ks.HAND_SET_ONLY_KEYS | ks.SAFETY_CRITICAL_KEYS

    def test_every_classified_key_carries_a_written_reason(self):
        """The reason strings are not decoration — the confirmation UI will
        show them, and requiring one per key is what stops a key being added
        to either set without anyone stating why."""
        assert set(ks.BOOTSTRAP_KEY_REASONS) == ks.BOOTSTRAP_KEYS
        assert set(ks.SAFETY_CRITICAL_KEY_REASONS) == ks.SAFETY_CRITICAL_KEYS
        for key, reason in {**ks.BOOTSTRAP_KEY_REASONS, **ks.SAFETY_CRITICAL_KEY_REASONS}.items():
            assert isinstance(reason, str) and len(reason) > 60, (
                f"{key}'s reason is missing or too short to be an explanation: {reason!r}"
            )


class TestModuleIsADependencyFreeLeaf:
    """``settings_keysets.py`` must stay importable from inside ``settings.py``'s
    own import, because ``runtime_flags.py`` (imported BY ``settings.py``) will
    import ``BOOTSTRAP_KEYS`` from it."""

    def test_module_imports_nothing_but_future(self):
        tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
        offending = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.module != "__future__":
                    offending.append(f"line {node.lineno}: from {node.module} import ...")
            elif isinstance(node, ast.Import):
                offending.append(
                    f"line {node.lineno}: import {', '.join(a.name for a in node.names)}"
                )
        assert not offending, (
            "settings_keysets.py must import nothing but __future__ — it is a leaf "
            "that runtime_flags.py (itself imported by settings.py) will import, so "
            "any import of settings/shared.env_io/third-party here becomes an import "
            f"cycle or a hard dependency at settings-import time. Found: {offending}"
        )


class TestSetRelationships:
    """Partition properties, including the overlaps that are deliberate."""

    def test_bootstrap_and_dangerous_are_disjoint(self):
        """Orthogonal classifications that happen to be disjoint today.

        Nothing forbids a field being both (bootstrap-only AND requiring
        confirmation would just mean "the store refuses it, and any .env
        editor that offers it should confirm"). Pinned so that if the two ever
        do overlap, it is a decision someone made and documented here, not a
        collision nobody noticed.
        """
        overlap = sorted(ks.BOOTSTRAP_KEYS & ks.DANGEROUS_KEYS)
        assert not overlap, (
            f"BOOTSTRAP_KEYS and DANGEROUS_KEYS now overlap on {overlap}. That may "
            f"be correct — but decide it deliberately and update this test's "
            f"docstring with the reasoning before changing the assertion."
        )

    def test_secret_keys_and_dangerous_are_disjoint(self):
        """Deliberate: secrets are handled by a strictly stricter mechanism.

        ``SECRET_KEYS`` fields are masked on read and raise ``SecretWriteError``
        on write — they are not editable at all. Marking one DANGEROUS ("you
        may do this, but confirm it") would advertise a confirmable path to a
        value the write layer is going to refuse anyway. That is why the 8
        marker-carrying fields that are ALSO secrets are excluded from
        ``HAND_SET_ONLY_KEYS``.
        """
        overlap = sorted(set(env_io.SECRET_KEYS) & ks.DANGEROUS_KEYS)
        assert not overlap, (
            f"DANGEROUS_KEYS now includes credential(s) already covered by "
            f"SECRET_KEYS: {overlap}. Secrets are never editable, so a "
            f"confirmation gate on them is the wrong shape of protection."
        )

    def test_bootstrap_secret_overlap_is_exactly_the_db_dsns(self):
        """BOOTSTRAP_KEYS ∩ SECRET_KEYS is NOT empty, and should not be.

        The two classifications answer different questions about different
        mechanisms: ``SECRET_KEYS`` governs the ``.env`` writer, ``BOOTSTRAP_KEYS``
        governs the runtime store. Every DB DSN may embed credentials (secret)
        AND would split the process across two databases if overridden live
        (bootstrap). Pinned exactly so another overlap has to be justified.
        The third, PAPER_LAB_DATABASE_URL (2026-11-25), is the separate
        paper-lab ledger's database (execution/paper_lab_ledger.py): the same
        kind of DSN with the same split-brain risk. The fourth,
        PAPER_SLEEVES_DATABASE_URL (2026-12-01), is the paper-sleeves ledger's
        (execution/paper_sleeves_ledger.py), for the same reason. The fifth,
        PAPER_AGENT_DATABASE_URL, is the agent paper test's
        (execution/paper_agent_ledger.py), likewise.
        """
        assert sorted(ks.BOOTSTRAP_KEYS & set(env_io.SECRET_KEYS)) == [
            "DATABASE_URL",
            "MCP_DATABASE_URL_RO",
            "PAPER_AGENT_DATABASE_URL",
            "PAPER_LAB_DATABASE_URL",
            "PAPER_SLEEVES_DATABASE_URL",
        ]

    def test_hand_set_only_keys_are_absent_from_both_env_io_write_lists(self):
        """Source (a)'s whole premise: these fields are hand-set in .env only.

        If one shows up in ALLOWED_KEYS, the marker comment in settings.py has
        gone stale and the census's ``comment_claim_holds`` would be False —
        this catches that from the other direction.
        """
        allowed = set(env_io.ALLOWED_KEYS)
        secret = set(env_io.SECRET_KEYS)
        assert not (ks.HAND_SET_ONLY_KEYS & allowed), sorted(ks.HAND_SET_ONLY_KEYS & allowed)
        assert not (ks.HAND_SET_ONLY_KEYS & secret), sorted(ks.HAND_SET_ONLY_KEYS & secret)


class TestExistingEditorsAreNotBootstrap:
    """No shipped editor exposes a bootstrap-only field."""

    def test_editor_indexes_have_the_expected_sizes(self):
        """Guard the guard: if an index were renamed or emptied, the real
        invariant below would pass vacuously."""
        assert {name: len(idx) for name, idx in EDITOR_INDEXES.items()} == {
            # 46 -> 49: the "RLHF Calibration" _TUNABLE_GROUPS entry added
            # RLHF_CALIBRATION_AUTO_APPROVE_ENABLED/_CONFIDENCE_THRESHOLD/
            # _AUTO_EXPORT_SFT_ENABLED.
            # 49 -> 53: the "Symbol Rating" _TUNABLE_GROUPS entry added
            # SYMBOL_RATING_ENABLED/_BAD_SCORE_THRESHOLD/_AUTO_DROP_ENABLED/
            # _DROP_THRESHOLD_CYCLES.
            # 53 -> 52: PILOTS_API_ENABLED was moved to FEATURE_FLAG_KEYS.
            # 24 -> 25: FMP_UNIVERSE_ENABLED added (S&P 500 constituent-changes
            # feed, universe_engine.py's FMP-primary/Wikipedia-fallback fix).
            # 52 -> 53: ORCHESTRATOR_EXTENDED_HOURS_ONLY added (the pipeline
            # market-hours gate -- see CLAUDE.md's "Extended hours gate" bullet).
            # 53 -> 86: 29 existing-but-unwired settings.py boolean flags (+4
            # companion tunables) surfaced into the Pilots PWA settings editors
            # -- "Position Sizing" gained USE_DUAL_MOMENTUM_OVERLAY/
            # DUAL_MOMENTUM_SAFE_ASSET/DUAL_MOMENTUM_RISKY_ASSETS; "Risk Gate"
            # gained EXECUTION_PRIORITY_QUEUE_ENABLED/
            # EXECUTION_QUEUE_LEAK_RATE_PER_SEC/FLATTEN_ON_KILL; "Forecasting"
            # gained the 5 BERT_LLA_* keys (retired in forecasting rebuild F4
            # part 1), the 3 CNN_LSTM_* subprocess-isolation
            # keys, FORECAST_CNN_LSTM_WALKFORWARD_SCALING, and
            # LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED; "Market Data" gained
            # MARKET_DATA_WS_ENABLED (retired 2026-09-30)/HISTORICAL_STORE_ENABLED; "Runtime & Ops"
            # gained ROBINHOOD_AUTO_REFRESH_ENABLED/RUNTIME_FLAGS_REFRESH_ENABLED/
            # RUNTIME_FLAGS_REFRESH_INTERVAL_SECONDS; "Advanced / Config" gained
            # GRAVITY_REQUIRE_NATIVE (also fixed to read via settings.X instead
            # of a raw os.environ.get in "Gravity AI Review Suite.py"); and
            # three brand-new groups were added -- "Options & Pairs Snapshots"
            # (OPTIONS_MATRIX_ENABLED/OPTIONS_TRUE_IVR_ENABLED/
            # PAIRS_SNAPSHOT_ENABLED), "ML, Data Capture & Audit"
            # (META_LABELING_ENABLED/NEWS_HISTORY_CAPTURE_ENABLED/
            # PIT_CAPTURE_ENABLED/SENTIMENT_AUDIT_ENABLED/
            # SENTIMENT_DESENTENCIZE_ENABLED/EXCURSION_INTRADAY_ENABLED), and
            # "Validation Gates" (VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED/
            # VALIDATION_HARNESS_OOS_GATE_ENABLED). 33 keys total.
            # 25 -> 31: "Diagnostic & Supplement Feeds" gained FMP_NEWS_ENABLED/
            # FMP_NEWS_PAGE_LIMIT/FMP_NEWS_MAX_PAGES/FMP_OPTIONS_HEALTH_ENABLED/
            # FMP_OPTIONS_CONTEXT_ENABLED/FMP_PEERS_ENABLED (6 keys).
            # 31 -> 32: PR #737 added FMP_ECON_CALENDAR_ENABLED (the new
            # economics-calendar diagnostic feed) to _FMP_GROUPS.
            # 86 -> 89: new "Regime Model" _TUNABLE_GROUPS entry added
            # HMM_N_STATES/HMM_RETRAIN_FREQ_DAYS/OPTIONS_VRP_THRESHOLD (3 keys);
            # HMM_RISK_OFF_BLOCK_THRESHOLD moved into it from "Risk Gate" (no
            # net change to the total).
            # 89 -> 114 (2026-09, Settings Reference universal-toggle fix):
            # two brand-new _TUNABLE_GROUPS entries -- "Options Desk
            # Automation" (13 keys: PAPER_OPTIONS_AUTO_EXECUTE_ENABLED,
            # OPTIONS_AUTO_EXIT_ENABLED, OPTIONS_PROFIT_TARGET_PCT,
            # OPTIONS_STOP_LOSS_MULTIPLE, OPTIONS_MANAGE_DTE_THRESHOLD,
            # OPTIONS_DELTA_HEDGE_ENABLED, OPTIONS_DELTA_HEDGE_BAND_SPY_SHARES,
            # OPTIONS_0DTE_ENABLED, OPTIONS_0DTE_PROFIT_TARGET_PCT,
            # OPTIONS_0DTE_STOP_LOSS_PCT, OPTIONS_0DTE_HARD_EXIT_TIME,
            # MAX_OPTION_NOTIONAL_PER_TRADE, MAX_CONCURRENT_OPTION_POSITIONS
            # -- deliberately excluding the no_op OPTIONS_EARNINGS_CRUSH_ENABLED)
            # and "Circuit Breaker" (6 keys) -- plus 6 fields folded into
            # existing groups (MULTIFACTOR_MICROCAP_THRESHOLD,
            # CORRELATION_CLUSTER_LOOKBACK_DAYS, CORRELATION_CLUSTER_THRESHOLD,
            # FEATURE_DRIFT_PSI_ENABLED, DAEMON_SHUTDOWN_TIMEOUT_SECONDS,
            # PIPELINE_STALL_ALERT_SECONDS). 13+6+6 = 25 keys total.
            # 114 -> 108 (2026-09, step 3b): the "Circuit Breaker" group was
            # removed when the dynamic circuit breaker was unwired.
            # 108 -> 92 (2026-09, step 4f settings trim): the 13-key "Options
            # Desk Automation" group, OPTIONS_VRP_THRESHOLD ("Regime Model"),
            # and OPTIONS_MATRIX_ENABLED/OPTIONS_TRUE_IVR_ENABLED ("Options &
            # Pairs Snapshots", renamed "Pairs Snapshot") were retired.
            # 92 -> 91 (2026-09-30 Alpaca removal): MARKET_DATA_WS_ENABLED
            # ("Market Data") retired with the Alpaca WebSocket streamer.
            # 91 -> 90 (2026-10 dead-tab cleanup): PAIRS_SNAPSHOT_ENABLED
            # ("Pairs Snapshot") retired with the Pairs radar screen.
            # 90 -> 83 (2026-10, forecasting rebuild F4 part 1): the 5
            # BERT_LLA_* keys ("Forecasting") and SECTOR_FORECAST_CONFIG_PATH/
            # SECTOR_FORECAST_CONFIGS ("Advanced / Config") retired.
            # 83 -> 82 (step 5.6): ORCHESTRATOR_DAEMON_ENABLED ("Advanced /
            # Config") retired; the daemon is the only runtime.
            # 82 -> 81: DASHBOARD_REFRESH_SECONDS ("Runtime & Ops") retired;
            # nothing read it once the Streamlit dashboard was deleted.
            # 81 -> 80: PROGRESS_POLL_SECONDS ("Runtime & Ops") retired with
            # compute_run_progress (the Streamlit Launcher's progress bar).
            # 80 -> 83: HMM_CALIBRATION_TEMPERATURE, HMM_CALIBRATION_SMOOTHING_SESSIONS
            # and HMM_SIDEWAYS_RISK_WEIGHT added to "Regime Model" (calibrated
            # regime, #1236; trade-quality controls panel).
            # 83 -> 84: HMM_CALIBRATION_TRANSITION_FLOOR ("Regime Model",
            # the calibrated filter's transition floor, 2026-11-23).
            # 84 -> 85: HMM_CREDIT_SPREAD_SERIES ("Regime Model", 2026-11-23).
            # 85 -> 86: RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION ("Risk Gate",
            # unpriced paper marks written down to $0, 2026-11-30).
            # 86 -> 82 (2026-12, CNN-LSTM archive): the 4 CNN-LSTM "Forecasting"
            # keys (3 CNN_LSTM_* subprocess-isolation keys and
            # FORECAST_CNN_LSTM_WALKFORWARD_SCALING) retired with the forecaster.
            "_TUNABLE_INDEX": 82,
            # 33 -> 31 (2026-09 vendor removal): REDDIT_BACKFILL_MAX_PAGES and
            # FINNHUB_RATE_LIMIT_PER_MIN retired with Reddit/Finnhub.
            "_SENTIMENT_INDEX": 31,
            "_SECTOR_SELECTION_INDEX": 11,
            # 32 -> 30 (step 4f): FMP_OPTIONS_HEALTH_ENABLED /
            # FMP_OPTIONS_CONTEXT_ENABLED retired (read only by archived code).
            "_FMP_INDEX": 30,
        }
        # 203 -> 184 (2026-09, step 4d): the 19-key /settings/etf-transmission
        # editor was removed when ETF volatility transmission was archived.
        # 184 -> 166 (step 4f): the 16 tunables + 2 FMP keys above.
        # 166 -> 164 (2026-09 vendor removal): the 2 sentiment keys above.
        # 164 -> 163 (2026-09-30 Alpaca removal): MARKET_DATA_WS_ENABLED.
        # 163 -> 162 (2026-10 dead-tab cleanup): PAIRS_SNAPSHOT_ENABLED.
        # 162 -> 155 (forecasting rebuild F4 part 1): the 7 tunables above.
        # 155 -> 154 (step 5.6): ORCHESTRATOR_DAEMON_ENABLED.
        # 154 -> 153: DASHBOARD_REFRESH_SECONDS.
        # 153 -> 152: PROGRESS_POLL_SECONDS.
        # 152 -> 155: the three HMM calibration tunables (Regime Model).
        # 155 -> 156: HMM_CALIBRATION_TRANSITION_FLOOR (Regime Model).
        # 156 -> 157: HMM_CREDIT_SPREAD_SERIES (Regime Model).
        # 157 -> 158: RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION (Risk Gate, 2026-11-30).
        # 158 -> 154 (2026-12, CNN-LSTM archive): the 4 CNN-LSTM tunables above.
        assert len(ALL_EDITOR_KEYS) == 154

    def test_no_editor_exposes_a_bootstrap_key(self):
        offenders = {
            name: sorted(set(idx) & ks.BOOTSTRAP_KEYS)
            for name, idx in EDITOR_INDEXES.items()
            if set(idx) & ks.BOOTSTRAP_KEYS
        }
        assert not offenders, (
            f"A shipped pilots_api editor now exposes a bootstrap-only field: "
            f"{offenders}. Either the field does not belong in BOOTSTRAP_KEYS, or "
            f"the editor should not be serving it — resolve, do not relax."
        )


class TestLivenessCrossReference:
    """Cross-check against the liveness report computed LIVE from this tree.

    Not the committed ``docs/settings_liveness.json``: PRs no longer regenerate
    it (the nightly job does), and its freshness test skips on PRs, so reading
    it here would judge a PR against a day-old classification. The live report
    comes from ``scripts/settings_liveness.py::build_report`` in memory
    (``tests/_live_settings_artifacts.py``; the scan is cached per process).
    """

    # Expected liveness status per BOOTSTRAP key. The default is
    # "restart_required"; the two exceptions are stated with their reason
    # rather than skipped, because a bootstrap key flipping status in EITHER
    # direction is information someone should look at.
    EXPECTED = {
        "OUTPUT_DIR": "restart_required",
        "LOCAL_DATA_ROOT": "restart_required",
        "DATABASE_URL": "restart_required",
        "MCP_DATABASE_URL_RO": "restart_required",
        "DB_POOL_SIZE": "restart_required",
        "DB_MAX_OVERFLOW": "restart_required",
        # --- knowing disagreement, investigated, NOT a bug in either analysis ---
        # scripts/settings_liveness.py classifies a read by whether a LATER
        # read would observe a setattr. Both port reads in
        # desktop/orchestrator_daemon.py sit in an ordinary function body, so
        # the classifier's answer ("a fresh read happens") is correct on its
        # own terms. What it does not model — and does not claim to; its own
        # caveat list is explicit that it analyses read SITES — is that the
        # value's CONSUMPTION is a one-shot irreversible side effect: uvicorn
        # binds the socket once and never re-reads. Meanwhile
        # shared/daemon_client._base_url() genuinely does re-read the port on
        # every call, and api/pilots_api.py drives that client. So a live
        # override does not merely fail to take effect; it desynchronises the
        # server, the client, and output/daemon.json inside one process.
        # Neither analysis is buggy — BOOTSTRAP_KEYS is answering a question
        # the liveness classifier does not ask.
        "ORCHESTRATOR_API_PORT": "live_safe",
        "PILOTS_API_PORT": "live_safe",
        # Same knowing disagreement as the ports (2026-11-25): the read in
        # db_config.resolve_paper_lab_database_url is a fresh read per call
        # (live_safe to the classifier), but each lab store/broker binds its
        # engine when it is built, so a live change splits one ledger across
        # two databases. (Each resolver reads its DSN by literal name and
        # passes the value into db_config._ledger_candidate_url: a
        # getattr(settings, <variable>) there would be unattributable and
        # classified restart_required for the wrong reason.)
        "PAPER_LAB_DATABASE_URL": "live_safe",
        # 2026-12-01, the paper-sleeves ledger's DSN (execution/paper_sleeves_ledger.py):
        # the same disagreement, for the same reason.
        "PAPER_SLEEVES_DATABASE_URL": "live_safe",
        # The agent paper test's DSN (execution/paper_agent_ledger.py): the same.
        "PAPER_AGENT_DATABASE_URL": "live_safe",
        # The switch date is read fresh on every guard check (live_safe to the
        # classifier); it is bootstrap because a mid-session change would split
        # one session's sleeve routing across two ledgers.
        "PAPER_SLEEVES_LEDGER_SWITCH_DATE": "live_safe",
    }

    # Keys added after the committed docs/settings_liveness.json was generated.
    # PRs do not regenerate that file (scripts/regenerate_settings_artifacts.py
    # does, nightly on main), so until then it reports them "absent". Remove a
    # key from here once the nightly run has added it.
    PENDING_NIGHTLY_REGEN = frozenset({
        "PAPER_AGENT_DATABASE_URL",
        "PAPER_LAB_DATABASE_URL",
        "PAPER_SLEEVES_DATABASE_URL",
        "PAPER_SLEEVES_LEDGER_SWITCH_DATE",
    })

    @staticmethod
    @pytest.fixture(scope="class")
    def liveness():
        return live_artifacts.live_liveness_report()

    def test_expectation_table_covers_every_bootstrap_key(self):
        assert set(self.EXPECTED) == ks.BOOTSTRAP_KEYS, (
            "Every BOOTSTRAP_KEYS field needs an explicit expected liveness "
            "status here — that is what makes the two known live_safe entries a "
            "recorded decision rather than a silently-relaxed assertion."
        )

    def test_bootstrap_keys_have_the_expected_liveness_status(self, liveness):
        actual = {k: _liveness_status(liveness, k) for k in sorted(ks.BOOTSTRAP_KEYS)}
        for k in self.PENDING_NIGHTLY_REGEN:
            if actual.get(k) == "absent":
                actual[k] = self.EXPECTED[k]
        assert actual == self.EXPECTED, (
            "A BOOTSTRAP_KEYS field changed liveness classification. Investigate "
            "before updating this table: a field moving restart_required -> "
            "live_safe means a capture site was removed, and a field moving "
            "live_safe -> restart_required may mean the port reasoning above no "
            "longer needs to be spelled out by hand."
        )

    def test_no_bootstrap_key_is_classified_dead(self, liveness):
        """A bootstrap key classified ``no_op`` ("nothing reads it") would mean
        the reasoning above rests on a read site that no longer exists."""
        dead = sorted(k for k in ks.BOOTSTRAP_KEYS if _liveness_status(liveness, k) == "no_op")
        assert not dead, f"BOOTSTRAP_KEYS fields with no reader at all: {dead}"


class TestHandSetMarkerDrift:
    """Source (a) must track ``settings.py``'s marker comments exactly.

    The authoritative check re-derives the markers from the CURRENT
    ``settings.py`` using the census script's own detector, rather than
    trusting the committed ``docs/settings_field_census.json`` outright.
    The committed artifact is refreshed nightly, not by PRs, so no test here
    reads it (see ``TestLivenessCrossReference`` above for the same rule
    applied to ``docs/settings_liveness.json``). Its ``hand_set_markers``
    section is a function of ``settings.py`` alone, which is exactly what the
    live scan below recomputes, so a separate comparison against the file
    would only add a day-old copy of the same answer.
    """

    @staticmethod
    @pytest.fixture(scope="class")
    def live_markers():
        from scripts import measure_settings_census as census

        model_fields = Settings.model_fields
        parsed = census.parse_settings_source(model_fields)
        return census.collect_hand_set_markers(model_fields, env_io, parsed)

    def test_hand_set_only_keys_match_a_live_scan_of_settings_py(self, live_markers):
        derived = {
            row["field"]
            for row in live_markers["marked_fields"]
            if row["comment_claim_holds"] and not row["currently_in_secret_keys"]
        }
        assert derived == ks.HAND_SET_ONLY_KEYS, (
            "settings.py's 'never GUI-writable / hand-set in .env only' markers no "
            "longer match HAND_SET_ONLY_KEYS.\n"
            f"  in settings.py but not classified: {sorted(derived - ks.HAND_SET_ONLY_KEYS)}\n"
            f"  classified but no longer marked:   {sorted(ks.HAND_SET_ONLY_KEYS - derived)}\n"
            "A newly marked field means the platform author declared 'a GUI bug must "
            "never flip this on' — add it to HAND_SET_ONLY_KEYS."
        )

    def test_no_marker_contradictions_in_settings_py(self, live_markers):
        """A contradiction = a field claiming 'never GUI-writable' while sitting
        in ALLOWED_KEYS. Zero today; source (a) is only trustworthy while that
        holds."""
        assert live_markers["contradictions"] == [], live_markers["contradictions"]


class TestDangerousKeysAlreadyExposedByShippedEditors:
    """THE FINDING this module exists to make visible.

    Five ``DANGEROUS_KEYS`` fields already have a live, shipped write path with
    no confirmation step. Wiring confirmation into those already-live editors
    is a separate task; this test's job is to keep the exact list honest and
    to fail loudly if a SIXTH is added before that lands.
    """

    ALREADY_EXPOSED = {
        "_TUNABLE_INDEX": ["ADVISORY_ONLY", "CORS_ALLOWED_ORIGINS", "DRY_RUN"],
        "_FMP_INDEX": ["FMP_BARS_ADJUSTMENT", "FMP_BARS_ENABLED"],
    }

    def test_exact_set_of_already_exposed_dangerous_keys(self):
        actual = {
            name: sorted(set(idx) & ks.DANGEROUS_KEYS)
            for name, idx in EDITOR_INDEXES.items()
            if set(idx) & ks.DANGEROUS_KEYS
        }
        assert actual == self.ALREADY_EXPOSED, (
            "The set of DANGEROUS_KEYS reachable through an ALREADY-SHIPPED, "
            "un-confirmed editor write path changed.\n"
            f"  expected: {self.ALREADY_EXPOSED}\n"
            f"  actual:   {actual}\n"
            "Growing this set means adding an un-gated live write path to a "
            "safety-critical field. Shrinking it means confirmation-gating landed "
            "— update this table and say so."
        )

    def test_hand_set_only_keys_are_exposed_by_no_editor(self):
        """Source (a) is the half of DANGEROUS_KEYS with no current exposure —
        the confirmation classification is pre-positioned for a future editor.
        If one of these ever appears in an editor, that is a much bigger
        finding than the five above (those are ALLOWED_KEYS tunables; these are
        fields settings.py says must never be GUI-writable at all)."""
        exposed = sorted(ks.HAND_SET_ONLY_KEYS & ALL_EDITOR_KEYS)
        assert not exposed, (
            f"A pilots_api editor now exposes hand-set-only field(s) {exposed}, "
            f"which settings.py explicitly marks as never GUI-writable. This "
            f"contradicts shared/env_io.py's EXCLUDED_FROM_GUI classification — treat "
            f"as a security regression, not a test to update."
        )


def test_paper_pipeline_probe_weight_needs_typed_confirmation():
    """It starts automated paper orders whose closed trades feed production
    Kelly via the bridge -- same blast radius as the bridge flag itself."""
    from settings_keysets import DANGEROUS_KEYS
    assert "PAPER_PIPELINE_PROBE_WEIGHT" in DANGEROUS_KEYS
    assert "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED" in DANGEROUS_KEYS


def test_paper_posture_and_real_money_cap_need_typed_confirmation():
    """sw001 (docs/known_issues/sweep_safety_gate_fixes_2026_11.md): the
    paper/live posture and the real-money per-order cap sit beside
    ADVISORY_ONLY/DRY_RUN and ROBINHOOD_MIN_NOTIONAL_PER_ORDER, which were
    already typed-confirmation keys; both were missing."""
    from settings_keysets import DANGEROUS_KEYS, SAFETY_CRITICAL_KEY_REASONS
    from pilots.settings_meta import is_dangerous

    for key in ("PAPER_TRADING", "ROBINHOOD_MAX_NOTIONAL_PER_ORDER"):
        assert key in DANGEROUS_KEYS
        assert SAFETY_CRITICAL_KEY_REASONS[key].strip()
        assert is_dangerous(key)


def test_feature_flags_screen_serves_the_new_keys_with_their_real_kinds():
    """Joining DANGEROUS_KEYS exposes a key on the Feature Flags screen
    (pilots/feature_flags.py inherits the set). The cap is a number, never
    an on/off switch; the posture is a bool."""
    import api.pilots_api as pilots_api

    assert pilots_api._FEATURE_FLAGS_INDEX["PAPER_TRADING"][0] == "bool"
    kind, extras = pilots_api._FEATURE_FLAGS_INDEX["ROBINHOOD_MAX_NOTIONAL_PER_ORDER"]
    assert kind == "float"
