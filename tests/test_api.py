"""The dashboard's read-only backend (S7b).

Two things matter most and are tested hardest: that no payload can leave without the
disclaimer (and the candidate marker, where one belongs), and that the application has no
route that could write, trade, promote or alert. The second is checked by walking the real
route table rather than by reading the source, so adding such a route later fails this test.

The backend is replaced wholesale with a fake, so these tests touch no database.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from market_intel import api as A
from market_intel.disclaimer import DISCLAIMER
from market_intel.predict import CANDIDATE_BEAT_MARKER, CANDIDATE_MARKER

DAY = date(2026, 9, 15)

# Every route the application serves, with arguments that make it answer.
ENDPOINTS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("/", {}),
    ("/health", {}),
    ("/upstox", {}),
    ("/capital", {}),
    ("/intraday/report", {}),
    ("/intraday/replay", {}),
    ("/funds/lumpsum", {"amount": 100000}),
    ("/funds/sip", {"amount": 5000, "years": 10}),
    ("/funds/keep-or-exit", {"fund": 100033, "invested": 100000}),
    ("/stocks/predictions", {}),
    ("/stocks/prices", {"symbol": "AAA"}),
    ("/stocks/audit", {"symbol": "AAA"}),
    ("/paper/runs", {}),
)
# Payloads that present a model's output: they carry the candidate framing as well.
MARKED = ("/intraday/report", "/intraday/replay", "/stocks/predictions",
          "/stocks/audit", "/paper/runs")  # fmt: skip
# A price series is data, not a model output: it carries the not-advice line only.
PLAIN = ("/stocks/prices",)


class FakeBackend:
    """Answers exactly what the real backend answers, without a database."""

    def __init__(self, tmp_path: Path) -> None:
        self.settings = SimpleNamespace(data_dir=tmp_path, app_profile="full")
        self.calls: list[str] = []

    def _note(self, name: str) -> None:
        self.calls.append(name)

    def status(self) -> dict[str, Any]:
        self._note("status")
        return {
            "profile": "full",
            "pages": list(A.PAGES),
            "daily_models": 13,
            "latest_prediction_date": "2026-11-23",
            "paper_runs": 1,
            "active_models": 0,
            "capital": 1_000_000.0,
            "intraday_note": A.INTRADAY_NOTE,
        }

    def health(self) -> dict[str, Any]:
        self._note("health")
        return {
            "overall": "WARN",
            "counts": {"OK": 12, "WARN": 1, "FAIL": 0, "SKIP": 1},
            "checks": [
                {"name": "databases", "status": "OK", "message": "postgres ok", "details": {}},
                {"name": "upstox_token", "status": "WARN", "message": "expired", "details": {}},
            ],
            "checked_at": "2026-12-01T00:00:00+00:00",
        }

    def upstox(self) -> dict[str, Any]:
        self._note("upstox")
        return {
            "configured": True,
            "valid": False,
            "state": "expired",
            "hours_left": 0.0,
            "summary": "Upstox token: expired",
            "how_to_log_in": "Run the login command in a terminal.",
        }

    def intraday_report(self, limit: int) -> dict[str, Any]:
        self._note("intraday_report")
        return {
            "lines": ["kind name ...", "strategy orb_15 ..."],
            "rows": [{"kind": "strategy", "name": "orb_15", "return_pct": -1.2}],
            "note": A.INTRADAY_NOTE,
        }

    def intraday_replay(self, day, capital, strategy) -> dict[str, Any]:
        self._note("intraday_replay")
        return {
            "day": "2026-11-23",
            "strategy": strategy,
            "description": "opening range",
            "capital": capital,
            "slippage_bps": 5.0,
            "note": None,
            "loss_limit": 2_000.0,
            "loss_limit_used": 0.25,
            "realised": -500.0,
            "max_trades_per_day": 5,
            "steps": [_step()],
            "lines": ["replay 2026-11-23 - orb_15"],
            "intraday_note": A.INTRADAY_NOTE,
        }

    def funds(self, command: str, args) -> dict[str, Any]:
        self._note(f"funds:{command}")
        return {
            "command": command,
            "inputs": dict(vars(args)),
            "lines": ["LUMPSUM Rs 1,00,000", "Survivorship bias: ...", DISCLAIMER],
        }

    def predictions(self, universe, on, horizon, top) -> dict[str, Any]:
        self._note("predictions")
        items = [
            {"symbol": "AAA", "rank": 1, "p_up": 0.7, "beats_baseline": False,
             "marker": CANDIDATE_MARKER, "audit_id": "x"},
            {"symbol": "BBB", "rank": 2, "p_up": 0.4, "beats_baseline": True,
             "marker": CANDIDATE_BEAT_MARKER, "audit_id": "y"},
        ]  # fmt: skip
        return {
            "trade_date": str(on or DAY),
            "horizon_days": horizon,
            "universe": universe,
            "universe_size": 50,
            "predictions": items[:top],
            "markers": sorted({i["marker"] for i in items[:top]}),
        }

    def audit(self, symbol, on, horizon, fill) -> dict[str, Any]:
        self._note("audit")
        return {
            "symbol": symbol,
            "trade_date": str(on or DAY),
            "horizon_days": horizon,
            "model": "lgbm_21d_pooled-v2",
            "model_status": "candidate",
            "p_up": 0.7,
            "signal": "up",
            "rank": 1,
            "audit_id": "x",
            "marker": CANDIDATE_MARKER,
            "reasons": ["RSI(14) is 55 (raises the model's up-probability)"],
            "news": [],
            "outcome_pending": False,
            "outcome": {"fwd_return_pct": 7.7, "direction": "up", "correct": True},
            "excluded_reason": None,
            "paper_trades": [],
            "lines": ["Audit - AAA"],
        }

    def prices(self, symbol, days) -> dict[str, Any]:
        self._note("prices")
        return {
            "symbol": symbol.upper(),
            "candles": [{"trade_date": "2026-09-15", "open": 1.0, "high": 2.0, "low": 0.5,
                         "close": 1.5}],
            "paper_markers": [],
        }  # fmt: skip

    def paper_runs(self, limit) -> dict[str, Any]:
        self._note("paper_runs")
        return {
            "runs": [{"id": 1, "net_return_pct": 3.37}],
            "simulation_note": "a simulation",
            "marker": CANDIDATE_MARKER,
        }


@pytest.fixture
def client(tmp_path):
    from fastapi.testclient import TestClient

    backend = FakeBackend(tmp_path)
    app = A.create_app(backend=backend)
    with TestClient(app) as c:
        c.backend = backend
        yield c


# --- the read-only guarantee ------------------------------------------------------------------


def test_no_write_trade_promote_or_alert_route_exists():
    """Walked from the real route table: a POST added later fails here, not in review."""
    app = A.create_app(backend=FakeBackend(Path(".")))
    for route in app.routes:
        methods = getattr(route, "methods", set())
        assert methods <= A.READ_ONLY_METHODS, f"{route.path} serves {methods}"


def test_no_route_is_named_after_a_writing_action():
    app = A.create_app(backend=FakeBackend(Path(".")))
    paths = " ".join(getattr(r, "path", "") for r in app.routes)
    for word in ("order", "trade/new", "promote", "alert", "write", "delete", "login"):
        assert word not in paths


def test_the_openapi_schema_builds_and_every_parameter_keeps_its_type(tmp_path):
    """A route whose type hint cannot be resolved silently loses its parameter."""
    app = A.create_app(backend=FakeBackend(tmp_path))
    spec = app.openapi()
    for path, operations in spec["paths"].items():
        for operation in operations.values():
            for parameter in operation.get("parameters", []):
                schema = parameter["schema"]
                assert schema.get("type") or schema.get("anyOf"), (path, parameter["name"])


def test_the_date_parameter_really_reaches_the_backend(client):
    body = client.get("/stocks/audit", params={"symbol": "AAA", "on": "2026-09-15"}).json()
    assert body["trade_date"] == "2026-09-15"
    predictions = client.get("/stocks/predictions", params={"on": "2026-09-15"}).json()
    assert predictions["trade_date"] == "2026-09-15"


# --- the disclaimer and the markers --------------------------------------------------------------


@pytest.mark.parametrize(("path", "params"), ENDPOINTS)
def test_every_payload_carries_the_disclaimer(client, path, params):
    response = client.get(path, params=params)
    assert response.status_code == 200, response.text
    assert response.json()["disclaimer"] == DISCLAIMER


@pytest.mark.parametrize("path", MARKED)
def test_stock_and_intraday_payloads_carry_the_candidate_framing(client, path):
    params = {"symbol": "AAA"} if path.startswith("/stocks/") else {}
    body = client.get(path, params=params).json()
    text = str(body)
    assert body["not_advice"]
    assert "candidate" in text or A.INTRADAY_NOTE in text


@pytest.mark.parametrize("path", PLAIN)
def test_a_price_series_still_says_it_is_not_advice(client, path):
    body = client.get(path, params={"symbol": "AAA"}).json()
    assert body["not_advice"]


def test_the_marker_on_each_prediction_follows_its_own_model(client):
    body = client.get("/stocks/predictions").json()
    markers = {p["symbol"]: p["marker"] for p in body["predictions"]}
    assert markers["AAA"] == CANDIDATE_MARKER
    assert markers["BBB"] == CANDIDATE_BEAT_MARKER


def test_the_intraday_payloads_say_it_was_shelved(client):
    for path in ("/intraday/report", "/intraday/replay"):
        assert A.INTRADAY_NOTE in str(client.get(path).json())


def test_the_home_payload_reports_that_nothing_is_active(client):
    assert client.get("/").json()["active_models"] == 0


# --- shapes the screen depends on ------------------------------------------------------------


def test_the_replay_payload_has_everything_a_trade_card_needs(client):
    step = client.get("/intraday/replay").json()["steps"][0]
    for field in (
        "entry",
        "target",
        "stop",
        "quantity",
        "max_loss",
        "probability",
        "expected_gain",
        "costs",
        "taken",
        "clock",
        "symbol",
    ):
        assert field in step, field  # fmt: skip


def test_the_fund_payload_keeps_the_command_lines_word_for_word(client):
    body = client.get("/funds/lumpsum", params={"amount": 100000}).json()
    assert any("Survivorship bias" in line for line in body["lines"])
    assert body["inputs"]["amount"] == 100000


def test_the_health_payload_carries_the_checks_and_the_counts(client):
    body = client.get("/health").json()
    assert body["overall"] == "WARN"
    assert {c["name"] for c in body["checks"]} == {"databases", "upstox_token"}


def test_the_upstox_payload_never_contains_a_token(client):
    body = client.get("/upstox").json()
    assert set(body) >= {"valid", "state", "hours_left", "how_to_log_in"}
    for key in body:
        assert "token" not in key or key == "state"
    assert "access_token" not in str(body)


# --- errors --------------------------------------------------------------------------------------


def test_a_missing_prediction_is_a_404_with_a_readable_reason(client, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise A.ApiError("no stock prediction stored yet")

    monkeypatch.setattr(client.backend, "predictions", refuse)
    response = client.get("/stocks/predictions")
    assert response.status_code == 404
    assert "no stock prediction stored yet" in response.json()["detail"]


def test_a_bad_capital_is_refused_before_anything_runs(client):
    assert client.get("/intraday/replay", params={"capital": -5}).status_code == 422


# --- the capital file -----------------------------------------------------------------------------


def test_the_capital_file_round_trips(tmp_path):
    settings = SimpleNamespace(data_dir=tmp_path)
    assert A.read_capital(settings) == A.DEFAULT_CAPITAL
    A.write_capital(settings, 250_000.0)
    assert A.read_capital(settings) == 250_000.0


def test_a_broken_capital_file_falls_back_rather_than_failing(tmp_path):
    settings = SimpleNamespace(data_dir=tmp_path)
    (tmp_path / A.CAPITAL_FILE).write_text("not json", encoding="utf-8")
    assert A.read_capital(settings) == A.DEFAULT_CAPITAL


def test_a_capital_that_is_not_positive_is_refused(tmp_path):
    settings = SimpleNamespace(data_dir=tmp_path)
    with pytest.raises(ValueError, match="positive"):
        A.write_capital(settings, 0.0)


def test_the_api_binds_to_localhost_only():
    assert A.HOST == "127.0.0.1"


def _step() -> dict[str, Any]:
    return {
        "clock": "09:30",
        "symbol": "AAA",
        "side": "short",
        "taken": True,
        "reason": None,
        "entry": 842.0,
        "target": 837.21,
        "stop": 844.39,
        "quantity": 118,
        "max_loss": 464.6,
        "probability": 0.5,
        "assumed_probability": True,
        "expected_gain": -40.69,
        "costs": 120.0,
        "value": 99_356.0,
        "exit_reason": "time_limit",
        "exit_price": 840.0,
        "bars_held": 30,
        "gross_profit": 236.0,
        "net_profit": 116.0,
        "realised_after": -500.0,
    }
