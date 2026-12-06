"""A day that cannot hang (tradewind.live.daily: meta, providers, pwb_worker, session), without
the network.

What is checked: the worker timeout and the session's deadline are options of the
meta-portfolio and of the command line (45 and 180 minutes by default); a worker past its time
is stopped, its sleeve is in error and its log stays on disk; a worker's output goes to
``logs/workers/TAG/SLUG.log`` and the end of it is in the error; past the deadline the sleeves
are in error without running and the session says so in its report; the worker dumps its
stacks when ``--faulthandler-after`` is up; a SIGTERM marks the session ``failed``, the sleeves
without a book interrupted, writes the report and puts the previous handler back.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from tradewind.live.daily import MetaPortfolio, PwbProvider, SimAccount, Sleeve
from tradewind.live.daily.__main__ import OVERRIDES
from tradewind.live.daily.session import (
    EXIT_FAILED,
    EXIT_STALE,
    AlertConfig,
    DailySession,
    _Lock,
    parser,
)

QUIET = AlertConfig(max_gap=1.0, max_gap_day=1.0, max_loss=1.0)
SESSION = "2026-12-04"
NOW = _dt.datetime(2026, 12, 4, 22, 40, tzinfo=_dt.timezone.utc)


def fake_python(tmp_path, body: str) -> str:
    """An executable that stands for the worker's Python: it ignores its arguments."""
    path = tmp_path / "fakepy"
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return str(path)


def two_sleeves(tmp_path, **kw) -> MetaPortfolio:
    for name in ("one", "two"):
        (tmp_path / f"{name}.py").write_text("")
    return MetaPortfolio([Sleeve("one", 0.6, path=str(tmp_path / "one.py")),
                          Sleeve("two", 0.4, path=str(tmp_path / "two.py"))], **kw)


# -- the options ------------------------------------------------------------------------------------------
def test_the_timeouts_are_options_of_the_meta_portfolio_and_the_command_line(tmp_path):
    meta = two_sleeves(tmp_path)
    assert meta.worker_timeout_minutes == 45.0 and meta.session_deadline_minutes == 180.0
    with pytest.raises(ValueError, match="worker_timeout_minutes"):
        two_sleeves(tmp_path, worker_timeout_minutes=0)
    with pytest.raises(ValueError, match="session_deadline_minutes"):
        two_sleeves(tmp_path, session_deadline_minutes=-1)
    assert two_sleeves(tmp_path, session_deadline_minutes=None).session_deadline_minutes == 0.0

    args = parser().parse_args(["--meta", "m.yaml", "--dir", "d", "--worker-timeout", "10",
                                "--session-deadline", "90"])
    overrides = {k: getattr(args, k) for k in OVERRIDES}
    assert overrides["worker_timeout_minutes"] == 10.0 and overrides["session_deadline_minutes"] == 90.0
    meta_file = tmp_path / "meta.json"
    meta_file.write_text(json.dumps({"sleeves": [{"slug": "one", "weight": 1.0}], "worker_timeout_minutes": 30}))
    assert MetaPortfolio.load(str(meta_file)).worker_timeout_minutes == 30.0
    assert MetaPortfolio.load(str(meta_file), worker_timeout_minutes=10.0).worker_timeout_minutes == 10.0

    provider = PwbProvider(meta, str(tmp_path / "books"), log=lambda *a: None)
    assert provider.timeout == 45 * 60 and provider.remaining() is not None
    assert 179 * 60 < provider.remaining() <= 180 * 60
    none = PwbProvider(two_sleeves(tmp_path, session_deadline_minutes=0), str(tmp_path / "b2"), log=lambda *a: None)
    assert none.deadline is None and none.remaining() is None


# -- the provider -----------------------------------------------------------------------------------------
def test_a_worker_past_its_time_is_stopped_and_its_log_kept(tmp_path):
    python = fake_python(tmp_path, 'echo "worker started: $*" >&2\nsleep 30')
    provider = PwbProvider(two_sleeves(tmp_path), str(tmp_path / "run" / "books"), python=python, timeout=1.0,
                           log=lambda *a: None)
    t0 = time.monotonic()
    out = provider.books(SESSION, 2)
    assert time.monotonic() - t0 < 20                 # two workers of 1 s, not two of 30 s
    assert out == {} and provider.timed_out == ["one", "two"] and not provider.done
    assert "stopped after 0.0 min (worker timeout" in provider.errors["one"]
    log = provider.worker_logs["one"]
    assert log == str(tmp_path / "run" / "logs" / "workers" / SESSION / "one.log")
    with open(log) as fh:
        text = fh.read()
    assert "worker started:" in text and "--faulthandler-after 1" in text   # the stacks: a second in


def test_a_worker_that_fails_leaves_the_end_of_its_log_in_the_error(tmp_path):
    python = fake_python(tmp_path, 'echo "Traceback ..."\necho "KeyError: close" >&2\nexit 1')
    provider = PwbProvider(two_sleeves(tmp_path), str(tmp_path / "books"), python=python, log=lambda *a: None)
    with pytest.raises(RuntimeError, match="(?s)wrote no book .exit 1.*Traceback.*KeyError: close"):
        provider.run_one("one", str(tmp_path / "one.py"), str(tmp_path / "one.json"), since=SESSION, last_n=2,
                         until=SESSION)
    assert os.path.exists(provider.worker_logs["one"])


def test_past_the_deadline_the_sleeves_are_in_error_without_running(tmp_path):
    marker = tmp_path / "ran"
    python = fake_python(tmp_path, f'touch "{marker}"\nexit 1')
    provider = PwbProvider(two_sleeves(tmp_path), str(tmp_path / "books"), python=python, log=lambda *a: None)
    provider.deadline = time.monotonic() - 1.0
    assert provider.books(SESSION, 2) == {}
    assert provider.not_run == ["one", "two"] and not marker.exists()
    assert provider.errors["two"] == "two: not run, the session's deadline has passed"

    # a worker still running at the deadline is stopped then, not at its own timeout
    slow = PwbProvider(two_sleeves(tmp_path), str(tmp_path / "books2"), python=fake_python(tmp_path, "sleep 30"),
                       log=lambda *a: None)
    slow.deadline = time.monotonic() + 1.0
    slow.books(SESSION, 2)
    assert slow.timed_out == ["one"] and slow.not_run == ["two"]
    assert "(the session's deadline)" in slow.errors["one"]


def test_the_worker_dumps_its_stacks_when_its_time_is_nearly_up():
    code = ("from tradewind.live.daily.pwb_worker import arm_faulthandler\n"
            "import time\nassert arm_faulthandler(0.3)\ntime.sleep(2)\n")
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0
    assert "Thread" in proc.stderr and "File " in proc.stderr and "<module>" in proc.stderr


# -- the session ------------------------------------------------------------------------------------------
def day(tmp_path, meta, provider):
    directory = str(tmp_path / "day")
    account = (lambda send: SimAccount(os.path.join(directory, "sim_account.json"), cash=110_000.0))
    return directory, DailySession(meta, directory, provider_factory=lambda: provider, account_factory=account,
                                   session=SESSION, now=NOW, alerts=QUIET, log=lambda *a: None)


def test_the_session_reports_the_deadline_and_the_sleeves_not_run(tmp_path):
    meta = two_sleeves(tmp_path, session_deadline_minutes=60)
    provider = PwbProvider(meta, str(tmp_path / "books"), python=fake_python(tmp_path, "exit 1"),
                           log=lambda *a: None)
    provider.deadline = time.monotonic() - 1.0
    directory, session = day(tmp_path, meta, provider)
    out = session.run()
    assert out.code == EXIT_STALE                      # 100 % of the weights in error: nothing proposed
    codes = [a["code"] for a in out.report["alerts"]]
    assert "session_deadline" in codes
    alert = next(a for a in out.report["alerts"] if a["code"] == "session_deadline")
    assert alert["message"] == "the session's deadline (60 min) passed: 2 sleeve(s) not run: one, two"
    assert os.path.exists(out.report_md)
    with open(os.path.join(directory, "sessions", SESSION + ".json")) as fh:
        assert json.load(fh)["phase"] == "failed"


class Killed:
    """A provider whose first sleeve has its book and which receives SIGTERM on the second."""

    def __init__(self):
        self.errors: dict = {}
        self.stale: dict = {}
        self.done: list = []

    def books(self, as_of=None, last_n=2):
        self.done.append("one")
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)                                  # the handler raises before this ends
        raise AssertionError("SIGTERM did not stop the run")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigterm_marks_the_session_failed_and_writes_the_report(tmp_path):
    meta = two_sleeves(tmp_path)
    before = signal.getsignal(signal.SIGTERM)
    directory, session = day(tmp_path, meta, Killed())
    out = session.run()
    assert signal.getsignal(signal.SIGTERM) is before
    assert out.code == EXIT_FAILED and out.status == "failed"
    assert [a["code"] for a in out.report["alerts"]] == ["terminated"]
    assert out.report["alerts"][0]["message"].startswith("the run was stopped by SIGTERM; 1 of 2 sleeve(s)")
    assert list(out.report["sleeves_in_error"]) == ["two"]
    assert "interrupted (SIGTERM)" in out.report["sleeves_in_error"]["two"]
    with open(os.path.join(directory, "sessions", SESSION + ".json")) as fh:
        marker = json.load(fh)
    assert marker["phase"] == "failed" and marker["code"] == EXIT_FAILED
    assert os.path.exists(os.path.join(directory, "reports", SESSION + ".md"))
    lock = _Lock(os.path.join(directory, "daily.lock"))   # released: the next run is not busy
    assert lock.acquire()
    lock.release()


@pytest.mark.parametrize("phase", ["sending", "sent"])
def test_sigterm_after_a_send_started_lists_the_orders_and_keeps_the_phase(tmp_path, phase):
    from tradewind.live.daily.session import Terminated

    meta = two_sleeves(tmp_path)
    provider = Killed()
    provider.done = ["one", "two"]
    directory, session = day(tmp_path, meta, provider)
    rows = [{"symbol": "SPY", "quantity": 5.0, "status": "acknowledged"},
            {"symbol": "AUDUSD", "quantity": -1200.0, "status": "filled"}]
    session._session, session._provider = SESSION, provider
    session._mark(SESSION, phase=phase, **({"sent": rows} if phase == "sent" else
                                           {"sending_orders": [{"symbol": r["symbol"], "quantity": r["quantity"]}
                                                               for r in rows]}))
    out = session._terminated(Terminated(signal.SIGTERM))
    message = out.report["alerts"][0]["message"]
    assert "nothing more was proposed or sent" not in message
    assert "SPY +5" in message and "AUDUSD -1200" in message
    assert ("did not finish" in message) == (phase == "sending")
    with open(os.path.join(directory, "sessions", SESSION + ".json")) as fh:
        marker = json.load(fh)
    assert marker["phase"] == phase                    # a send that went out is never sent twice
    assert [r["symbol"] for r in marker["orders_sent_before_stop"]] == ["SPY", "AUDUSD"]
