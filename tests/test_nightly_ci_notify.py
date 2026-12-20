"""scripts/nightly_ci_notify.py: the ntfy push sent at the end of each nightly run.

Offline: ``alerting.notify`` is replaced; nothing is sent.
"""
from __future__ import annotations

import alerting
import pytest

from scripts import nightly_ci_notify as ncn

HEAD = "nightly local CI: start 2026-12-19 20:30:07 EST\nhead: 346977b2f (main)\n"


def _red_log(n_tests: int) -> str:
    fails = "".join(f"FAILED tests/test_m{i}.py::test_x - AssertionError: boom\n" for i in range(n_tests))
    return (HEAD + "== [1/1] nightly: full suite\n" + fails
            + f"{n_tests} failed, 27011 passed, 39 skipped, 1027 warnings in 3699.00s (1:01:38)\n"
            + "   nightly  FAIL      3706.5s  exit 1\n== FAILED: nightly\n")


class TestSummarize:
    def test_green_names_the_head_and_the_counts(self):
        title, msg = ncn.summarize(HEAD + "26937 passed, 30 skipped, 434 warnings in 1120.63s (0:18:40)\n", "green")
        assert title == "Nightly CI: green"
        assert "346977b2f" in msg and "26937 passed" in msg

    def test_red_lists_the_failing_tests_and_steps(self):
        title, msg = ncn.summarize(_red_log(1), "red")
        assert title == "Nightly CI: RED (1 test)"
        assert "- tests/test_m0.py::test_x" in msg
        assert "Steps: nightly" in msg
        assert "1 failed, 27011 passed" in msg

    def test_red_caps_the_list_and_says_how_many_more(self):
        title, msg = ncn.summarize(_red_log(8), "red")
        assert title == "Nightly CI: RED (8 tests)"
        assert msg.count("- tests/") == ncn.MAX_LISTED
        assert "(+3 more)" in msg

    def test_red_without_a_failing_test_says_so_rather_than_inventing_one(self):
        _, msg = ncn.summarize(HEAD + "   webapp-build  FAIL  27.1s\n", "red")
        assert "Steps: webapp-build" in msg
        assert "No failing test named in the log" in msg

    def test_red_names_a_timed_out_or_errored_step(self):
        # local_ci.py's BAD_STATUSES are FAIL, ERROR and TIMEOUT: a timed-out
        # suite must be named, not reported as "no failing test" (batch review 31).
        log = HEAD + "   nightly       TIMEOUT  3600.0s\n   bandit        ERROR    1.0s\n"
        _, msg = ncn.summarize(log, "red")
        assert "nightly" in msg and "bandit" in msg

    def test_deferred_gives_the_precheck_reason(self):
        log = HEAD + "== deferred, nothing ran: only 4.2 GiB available, need 5.0\n"
        title, msg = ncn.summarize(log, "deferred")
        assert title == "Nightly CI: deferred (nothing ran)"
        assert "only 4.2 GiB available, need 5.0" in msg

    def test_an_unreadable_log_is_reported_not_guessed(self):
        title, msg = ncn.summarize(None, "red")
        assert title == "Nightly CI: RED"
        assert "unreadable" in msg and "tests/" not in msg


class TestMain:
    @pytest.fixture
    def sent(self, monkeypatch):
        calls = []
        monkeypatch.setattr(alerting, "notify", lambda **kw: calls.append(kw) or True)
        return calls

    @pytest.mark.parametrize("result,priority", [("green", "low"), ("red", "high"), ("deferred", "default")])
    def test_one_push_with_the_matching_priority(self, tmp_path, sent, result, priority):
        log = tmp_path / "run.log"
        log.write_text(_red_log(1))
        assert ncn.main(["--log", str(log), "--result", result]) == 0
        assert len(sent) == 1 and sent[0]["priority"] == priority

    def test_a_failing_notify_never_fails_the_nightly(self, tmp_path, monkeypatch, capsys):
        def boom(**_kw):
            raise RuntimeError("ntfy down")

        monkeypatch.setattr(alerting, "notify", boom)
        log = tmp_path / "run.log"
        log.write_text(HEAD)
        assert ncn.main(["--log", str(log), "--result", "green"]) == 0
        assert "not sent (RuntimeError: ntfy down)" in capsys.readouterr().out

    def test_a_missing_log_still_sends_an_honest_push(self, tmp_path, sent):
        assert ncn.main(["--log", str(tmp_path / "missing.log"), "--result", "red"]) == 0
        assert "unreadable" in sent[0]["message"]

    def test_no_topic_is_reported_as_not_sent(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(alerting, "notify", lambda **_kw: False)
        log = tmp_path / "run.log"
        log.write_text(HEAD)
        assert ncn.main(["--log", str(log), "--result", "green"]) == 0
        assert "not sent (no ALERT_NTFY_TOPIC" in capsys.readouterr().out
