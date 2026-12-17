"""Closing-85: a refused reservation release is asked again for a bounded time. No network, kubectl or cluster."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from evaluation.harness import real

APPLICATION = "cfff3d901ffb1049c669eb055e0495c8b332b7ea9087ddd371eb71b51098d294"
REFUSED_OUT = 'EVALRUN_RESULT {"error": "RuntimeError"}\n'
REFUSED_ERR = ("WARNING:app.evaluation_application:evaluation_application_settlement_unavailable "
               f"application={APPLICATION} exception=OperationalError\n")


class Runner(real.CodexInClusterRunner):
    def __init__(self, codes):
        self.timeout_s, self.reservation_id = 600, "owner-1"
        self.codes, self.calls = list(codes), []

    def _exec(self, *argv, timeout=None):
        self.calls.append((argv, timeout))
        code = self.codes.pop(0) if self.codes else 1
        if code == "timeout":
            raise real.subprocess.TimeoutExpired("kubectl", timeout)
        return SimpleNamespace(returncode=code, stdout=REFUSED_OUT if code else "", stderr=REFUSED_ERR if code else "")


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 1000.0, "sleeps": []}

    def sleep(seconds):
        state["sleeps"].append(seconds)
        state["now"] += seconds

    monkeypatch.setattr(real.time, "monotonic", lambda: state["now"])
    monkeypatch.setattr(real.time, "sleep", sleep)
    return state


def test_an_accepted_release_is_asked_once_and_logs_nothing(clock, capsys):
    runner = Runner([0])
    runner.release()
    assert runner.reservation_id is None and clock["sleeps"] == []
    assert runner.calls == [(("release", "--owner", "owner-1"), 60)]
    assert capsys.readouterr().err == ""


def test_a_refused_release_is_asked_again_until_the_product_accepts(clock, capsys):
    runner = Runner([1, 1, 0])
    runner.release()
    assert runner.reservation_id is None and len(runner.calls) == 3
    assert clock["sleeps"] == [real.RELEASE_RETRY_S] * 2
    # The log keeps the product's answer (error class, last log line with the long id masked) and the time to accept.
    answer = ('result EVALRUN_RESULT {"error": "RuntimeError"}; stderr WARNING:app.evaluation_application:'
              "evaluation_application_settlement_unavailable application=*** exception=OperationalError")
    assert capsys.readouterr().err.splitlines() == [
        f"evaluation release refused (1, after 0 s): {answer}",
        f"evaluation release refused (2, after 10 s): {answer}",
        "evaluation release accepted after 2 refusal(s) in 20 s"]


def test_a_release_that_stays_refused_fails_after_the_wait_and_keeps_the_reservation(clock, capsys):
    runner = Runner([])
    with pytest.raises(RuntimeError, match="^could not release evaluation reservation$"):
        runner.release()
    assert runner.reservation_id == "owner-1"
    # Asked at the start and after every pause, the last time once the wait is over.
    assert sum(clock["sleeps"]) == real.RELEASE_WAIT_S
    assert len(runner.calls) == real.RELEASE_WAIT_S // real.RELEASE_RETRY_S + 1
    assert "accepted" not in capsys.readouterr().err


def test_a_call_that_times_out_ends_the_release_as_before(clock):
    runner = Runner([1, "timeout", 0])
    with pytest.raises(real.subprocess.TimeoutExpired):
        runner.release()
    assert runner.reservation_id == "owner-1" and len(runner.calls) == 2


def test_no_reservation_asks_nothing(clock):
    runner = Runner([0])
    runner.reservation_id = None
    runner.release()
    assert runner.calls == []


def test_the_logged_line_is_short_printable_and_masked():
    assert real._last_line("a\n\n  b \x1b[0m\n") == "b [0m"
    assert real._last_line("") == real._last_line(None) == "none"
    assert len(real._last_line("x y " * 200)) == 200
    assert real._last_line("could not connect to postgresql://user:secret@db:5432/core") == (
        "could not connect to postgresql://***@db:5432/core")
    assert real._last_line("token " + "A1b2_-" * 6) == "token ***"
    # A long name without a digit is an event name of the product, not a token: it stays readable.
    assert real._last_line("WARNING:app:" + "evaluation_application_settlement_unavailable") == (
        "WARNING:app:evaluation_application_settlement_unavailable")
    assert (real.RELEASE_WAIT_S, real.RELEASE_RETRY_S) == (300, 10)
