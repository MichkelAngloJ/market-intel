"""The dashboard's page builders and command line (S7b).

The builders are pure - API payloads in, what the page shows out - so a page's honesty can be
tested without a browser: every builder must return the disclaimer, and the stock and
intraday ones must return a marker as well. The Streamlit module is imported too, which proves
it draws nothing on import and that its six pages exist.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from market_intel import dashboard as D
from market_intel.api import INTRADAY_NOTE
from market_intel.disclaimer import DISCLAIMER
from market_intel.predict import CANDIDATE_BEAT_MARKER, CANDIDATE_MARKER

STATUS = {
    "profile": "full",
    "pages": ["home", "intraday", "funds", "stocks", "audit", "health"],
    "daily_models": 13,
    "latest_prediction_date": "2026-11-23",
    "paper_runs": 1,
    "active_models": 0,
    "capital": 500_000.0,
    "intraday_note": INTRADAY_NOTE,
}
HEALTH = {
    "overall": "WARN",
    "counts": {"OK": 12, "WARN": 1, "FAIL": 0, "SKIP": 1},
    "checks": [
        {"name": "databases", "status": "OK", "message": "postgres ok", "details": {}},
        {"name": "backup_age", "status": "OK", "message": "newest backup 2 h old", "details": {}},
        {"name": "sources", "status": "OK", "message": "15 sources", "details": {}},
        {"name": "llm_spend", "status": "OK", "message": "Rs 0.00", "details": {}},
        {"name": "data_freshness", "status": "OK", "message": "last run paper_run", "details": {}},
        {"name": "upstox_token", "status": "WARN", "message": "expired", "details": {}},
    ],
}
UPSTOX = {
    "configured": True,
    "valid": False,
    "state": "expired",
    "hours_left": 0.0,
    "summary": "Upstox token: expired",
    "how_to_log_in": "Run the login command.",
}
REPORT = {
    "lines": ["kind name"],
    "rows": [
        {"kind": "strategy", "name": "orb_15", "return_pct": -1.2},
        {"kind": "baseline", "name": "no_trading", "return_pct": 0.0},
    ],
    "note": INTRADAY_NOTE,
}
STEP = {
    "clock": "09:30", "symbol": "AAA", "side": "short", "taken": True, "reason": None,
    "entry": 842.0, "target": 837.2, "stop": 844.4, "quantity": 118, "max_loss": 464.6,
    "probability": 0.5, "assumed_probability": True, "expected_gain": -40.7, "costs": 120.0,
    "value": 99_356.0, "exit_reason": "time_limit", "exit_price": 840.0, "bars_held": 30,
    "gross_profit": 236.0, "net_profit": 116.0, "realised_after": -500.0,
}  # fmt: skip
REPLAY = {
    "day": "2026-11-23", "strategy": "orb_15", "description": "opening range",
    "capital": 100_000.0, "slippage_bps": 5.0, "note": None, "loss_limit": 2_000.0,
    "loss_limit_used": 0.25, "realised": -500.0, "max_trades_per_day": 5,
    "steps": [STEP], "lines": ["replay"], "intraday_note": INTRADAY_NOTE,
}  # fmt: skip
PREDICTIONS = {
    "trade_date": "2026-11-23",
    "horizon_days": 21,
    "universe": "nifty50",
    "universe_size": 50,
    "predictions": [
        {"symbol": "AAA", "rank": 1, "p_up": 0.7, "marker": CANDIDATE_MARKER},
        {"symbol": "BBB", "rank": 2, "p_up": 0.4, "marker": CANDIDATE_BEAT_MARKER},
    ],
    "markers": [CANDIDATE_BEAT_MARKER, CANDIDATE_MARKER],
}
PRICES = {
    "symbol": "AAA",
    "candles": [
        {"trade_date": "2026-11-20", "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5},
        {"trade_date": "2026-11-23", "open": 1.5, "high": 2.5, "low": 1.0, "close": 2.0},
    ],
    "paper_markers": [
        {"entry_date": "2026-11-20", "entry_price": 1.0, "exit_date": "2026-11-23",
         "exit_price": 2.0, "status": "closed"}
    ],
}  # fmt: skip
AUDIT = {
    "symbol": "AAA", "trade_date": "2026-09-15", "horizon_days": 21,
    "model": "lgbm_21d_pooled-v2", "model_status": "candidate", "p_up": 0.7, "signal": "up",
    "rank": 1, "audit_id": "x", "marker": CANDIDATE_MARKER,
    "reasons": ["RSI(14) is 55 (raises the model's up-probability)"],
    "news": [{"url": "https://example.test/a", "published_at": "2026-09-14T09:00:00+00:00"}],
    "outcome_pending": False,
    "outcome": {"fwd_return_pct": 7.7, "direction": "up", "correct": True},
    "excluded_reason": None, "paper_trades": [], "lines": ["Audit - AAA"],
}  # fmt: skip
PAPER = {"runs": [{"id": 1, "net_return_pct": 3.37}], "marker": CANDIDATE_MARKER}


def every_view() -> dict[str, dict[str, Any]]:
    """One built view per page, which is what the six pages actually show."""
    return {
        "home": D.home_view(STATUS, HEALTH, UPSTOX),
        "intraday": D.intraday_view(REPORT, REPLAY),
        "funds": D.funds_view("lumpsum", {"inputs": {}, "lines": ["Survivorship bias: ..."]}),
        "stocks": D.stocks_view(PREDICTIONS, PRICES),
        "audit": D.audit_view(AUDIT),
        "health": D.health_view(HEALTH, UPSTOX, PAPER),
    }


# --- the disclaimer is not optional on any page ------------------------------------------------


@pytest.mark.parametrize("page", sorted(every_view()))
def test_every_page_carries_the_disclaimer(page):
    assert every_view()[page]["disclaimer"] == DISCLAIMER


def test_there_is_a_builder_for_every_page():
    assert set(D.BUILDERS) == set(every_view())


def test_an_empty_page_still_carries_the_disclaimer():
    """A page with nothing to show must not drop the caveat with the content."""
    assert D.funds_view("lumpsum", None)["disclaimer"] == DISCLAIMER
    assert D.audit_view(None)["disclaimer"] == DISCLAIMER
    assert D.intraday_view({"rows": [], "lines": []}, None)["disclaimer"] == DISCLAIMER
    assert D.stocks_view({"predictions": []})["disclaimer"] == DISCLAIMER


def test_a_failing_page_carries_the_disclaimer_with_its_error():
    view = D.audit_view(None, error="the backend is not running")
    assert view["disclaimer"] == DISCLAIMER
    assert view["error"] == "the backend is not running"
    assert not view["found"]


# --- the markers ---------------------------------------------------------------------------------


def test_the_stocks_page_shows_a_marker_for_every_model_it_used():
    view = D.stocks_view(PREDICTIONS, PRICES)
    assert CANDIDATE_MARKER in view["markers"]
    assert CANDIDATE_BEAT_MARKER in view["markers"]
    assert view["not_advice"]


def test_the_markers_are_derived_when_the_payload_omits_them():
    payload = {**PREDICTIONS}
    del payload["markers"]
    assert set(D.stocks_view(payload)["markers"]) == {CANDIDATE_MARKER, CANDIDATE_BEAT_MARKER}


def test_the_intraday_page_says_it_was_tested_and_shelved():
    view = D.intraday_view(REPORT, REPLAY)
    assert view["note"] == INTRADAY_NOTE
    assert "shelved" in view["note"]


def test_the_audit_page_carries_the_marker():
    assert D.audit_view(AUDIT)["marker"] == CANDIDATE_MARKER


def test_the_home_page_reports_that_nothing_is_active():
    view = D.home_view(STATUS, HEALTH, UPSTOX)
    assert view["active_models"] == 0
    assert "promotion is the owner" in view["active_note"]


# --- what each page assembles ---------------------------------------------------------------


def test_home_shows_the_shared_capital_and_the_health_badge():
    view = D.home_view(STATUS, HEALTH, UPSTOX)
    assert view["capital"] == 500_000.0
    assert view["health_status"] == "WARN"
    assert "12 OK" in view["health_summary"]
    assert view["upstox"]["valid"] is False
    assert "login" in view["upstox"]["how_to_log_in"].lower()


def test_intraday_turns_each_step_into_a_card():
    card = D.intraday_view(REPORT, REPLAY)["cards"][0]
    assert card["headline"] == "AAA short x118"
    assert card["no_trade_reason"] is None
    assert card["max_loss"] == 464.6


def test_a_refused_plan_is_shown_as_no_trade_not_hidden():
    refused = {**STEP, "taken": False, "reason": "expected gain after costs is not positive"}
    card = D.intraday_view(REPORT, {**REPLAY, "steps": [refused]})["cards"][0]
    assert card["headline"] == "AAA: NO TRADE"
    assert "not positive" in card["no_trade_reason"]


def test_the_loss_limit_meter_comes_straight_from_the_replay():
    view = D.intraday_view(REPORT, REPLAY)
    assert view["loss_limit"] == 2_000.0
    assert view["loss_limit_used"] == 0.25
    assert view["realised"] == -500.0


def test_the_best_stored_return_is_the_gap_to_doing_nothing():
    assert D.intraday_view(REPORT, None)["best_vs_nothing"] == 0.0  # no_trading wins
    assert D.intraday_view({"rows": [], "lines": []}, None)["best_vs_nothing"] is None


def test_a_replay_that_cannot_run_says_so_on_the_page():
    view = D.intraday_view(REPORT, None, replay_error="no built features for that day")
    assert view["replay_error"] == "no built features for that day"
    assert view["cards"] == []


def test_a_day_with_no_signal_says_no_trade():
    view = D.intraday_view(REPORT, {**REPLAY, "steps": [], "note": "no signals on this day"})
    assert view["replay_note"] == "no signals on this day"


def test_the_funds_page_keeps_the_command_lines_and_the_warning():
    view = D.funds_view("lumpsum", {"inputs": {"amount": 1}, "lines": ["Survivorship bias: x"]})
    assert "Survivorship bias: x" in view["lines"]
    assert "not what it will do" in view["note"]


def test_the_audit_page_reads_a_right_call_and_a_wrong_one_plainly():
    right = D.audit_view(AUDIT)
    assert "it was right on the direction" in right["outcome_text"]
    assert not right["pending"]
    wrong = D.audit_view(
        {**AUDIT, "outcome": {"fwd_return_pct": -5.5, "direction": "down", "correct": False}}
    )
    assert "it was wrong on the direction" in wrong["outcome_text"]


def test_a_pending_outcome_is_never_dressed_up_as_a_result():
    view = D.audit_view({**AUDIT, "outcome_pending": True, "outcome": None,
                         "excluded_reason": "beyond_data"})  # fmt: skip
    assert view["pending"]
    assert "pending" in view["outcome_text"] and "beyond_data" in view["outcome_text"]


def test_the_health_page_picks_out_what_needs_attention():
    view = D.health_view(HEALTH, UPSTOX, PAPER)
    assert view["overall"] == "WARN"
    assert [c["name"] for c in view["failing"]] == ["upstox_token"]
    assert view["backup"].startswith("newest backup")
    assert view["paper_runs"] == PAPER["runs"]


# --- the client ------------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code = status
        self._body = body
        self.text = str(body)

    def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeClient:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.calls: list[tuple[str, dict]] = []

    def get(self, path: str, params: dict) -> Any:
        self.calls.append((path, params))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def test_the_client_drops_empty_parameters():
    fake = FakeClient(FakeResponse(200, {"ok": True}))
    D.Api("http://127.0.0.1:8787", client=fake).get("/x", a=1, b=None)
    assert fake.calls == [("/x", {"a": 1})]


def test_a_backend_that_is_not_running_is_one_clear_message():
    fake = FakeClient(ConnectionError("refused"))
    with pytest.raises(D.DashboardError, match="start it with"):
        D.Api("http://127.0.0.1:8787", client=fake).get("/")


def test_a_404_is_shown_with_the_backends_own_reason():
    fake = FakeClient(FakeResponse(404, {"detail": "no prediction stored yet"}))
    with pytest.raises(D.DashboardError, match="no prediction stored yet"):
        D.Api("http://127.0.0.1:8787", client=fake).get("/")


# --- the commands and the Streamlit module -----------------------------------------------------


def test_the_streamlit_module_imports_without_drawing_anything():
    from market_intel import dashboard_app

    assert [title for title, _, _ in dashboard_app.PAGES] == [
        "Home", "Intraday", "Mutual funds", "Stocks", "Audit", "Data health",
    ]  # fmt: skip
    assert dashboard_app.TITLE == "market-intel"


def test_every_page_function_exists_and_is_callable():
    from market_intel import dashboard_app

    for _title, function, _icon in dashboard_app.PAGES:
        assert callable(function)


def test_the_price_figure_marks_the_paper_entries_and_exits():
    from market_intel import dashboard_app

    figure = dashboard_app.price_figure(D.stocks_view(PREDICTIONS, PRICES))
    names = [trace.name for trace in figure.data]
    assert names == ["close", "paper entry", "paper exit"]


def test_the_streamlit_script_is_a_separate_file_from_the_command_line():
    assert D.app_script().name == "dashboard_app.py"
    assert D.app_script().exists()


def test_the_ui_command_binds_to_localhost_only(monkeypatch, tmp_path):
    seen: dict[str, Any] = {}

    def runner(command: list[str], api_port: int) -> int:
        seen["command"] = command
        seen["api_port"] = api_port
        return 0

    monkeypatch.setattr(D, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(D, "configure_logging", lambda *a, **k: None)
    assert D.main(["ui", "--port", "8599"], runner=runner) == 0
    command = seen["command"]
    assert "--server.address" in command
    assert command[command.index("--server.address") + 1] == "127.0.0.1"
    assert "0.0.0.0" not in command


def test_the_api_command_starts_the_backend_on_localhost(monkeypatch, tmp_path):
    seen: dict[str, Any] = {}

    def serve(port: int, *, settings: Any) -> None:
        seen["port"] = port

    monkeypatch.setattr(D, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(D, "configure_logging", lambda *a, **k: None)
    assert D.main(["api", "--port", "8788"], serve=serve) == 0
    assert seen["port"] == 8788
    assert D.HOST == "127.0.0.1"


def test_the_capital_command_shows_and_sets_the_shared_amount(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(D, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(D, "configure_logging", lambda *a, **k: None)
    assert D.main(["capital", "--set", "250000"]) == 0
    assert "250,000" in capsys.readouterr().out
    assert D.main(["capital"]) == 0
    assert "250,000" in capsys.readouterr().out


def test_a_capital_that_is_not_positive_is_refused_by_the_command(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(D, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(D, "configure_logging", lambda *a, **k: None)
    assert D.main(["capital", "--set", "-1"]) == 1
    assert "positive" in capsys.readouterr().err
