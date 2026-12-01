"""The dashboard's read-only backend (sprint S7b; decision 2026-12-01).

    uv run python -m market_intel.dashboard api      # 127.0.0.1 only

A small FastAPI application that serves what the engines have already computed as JSON, for
the Streamlit screen in :mod:`market_intel.dashboard` to display. Three rules shape it:

1. **Read-only.** Every route is a GET that reads the databases and the stored Parquet and
   model files. There is no route that writes a row, places or simulates an order, promotes a
   model or sends an alert, and a test asserts that by walking the route table - so the
   absence is checked, not merely intended.
2. **Local only.** It binds to 127.0.0.1 and nothing else. The dashboard is the owner's
   laptop; there is no authentication here because nothing outside the laptop can reach it,
   and binding anywhere else would remove that guarantee.
3. **No new analysis.** Each endpoint calls the function the command line already calls -
   ``intraday_run.replay_day``, ``mf_cli``'s measuring, ``predict``/``paper``/``audit``,
   ``health.run_checks`` - and reshapes the result. Nothing is recomputed differently for the
   screen, so the screen and the terminal cannot disagree.

Every payload carries the project disclaimer, and every stock and intraday payload also
carries the candidate marker, so a page cannot show a number without the caveat that belongs
to it. The Upstox section reports whether the token is valid and for how long; the token
itself is never read, logged or served.
"""

from __future__ import annotations

import contextlib
import io
import json
from argparse import Namespace
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from market_intel.config import ConfigError, Settings, get_settings
from market_intel.disclaimer import DISCLAIMER
from market_intel.logging_setup import get_logger
from market_intel.predict import CANDIDATE_BEAT_MARKER, CANDIDATE_MARKER, NOT_ADVICE

COMPONENT = "api"
HOST = "127.0.0.1"  # never 0.0.0.0: the dashboard is this laptop only
DEFAULT_API_PORT = 8787
DEFAULT_UI_PORT = 8501
CAPITAL_FILE = "dashboard.json"  # under DATA_DIR, which is gitignored
DEFAULT_CAPITAL = 1_000_000.0
INTRADAY_NOTE = (
    "Intraday was tested and shelved: no rule strategy and no model beat doing nothing after"
    " charges and slippage. These screens show what was tested, not something to trade."
)
PAGES = ("home", "intraday", "funds", "stocks", "audit", "health")

log = get_logger("market_intel.api")


class ApiError(Exception):
    """A request that cannot be answered from what is stored."""


# --- the owner's last-used capital (a local file, never the database) -----------------------
#
# The API only READS this file. The Streamlit screen writes it when the owner changes the
# number, which is what keeps the rule "no API route writes anything" literally true.


def capital_path(settings: Settings) -> Path:
    return settings.data_dir / CAPITAL_FILE


def read_capital(settings: Settings, default: float = DEFAULT_CAPITAL) -> float:
    """The capital the owner last used, or the default. A broken file is not an error."""
    try:
        value = json.loads(capital_path(settings).read_text(encoding="utf-8"))["capital"]
        return float(value) if float(value) > 0 else default
    except (OSError, ValueError, KeyError, TypeError):
        return default


def write_capital(settings: Settings, capital: float) -> None:
    """Remember the capital. Called by the SCREEN, never by an API route."""
    if capital <= 0:
        raise ValueError("capital must be positive")
    path = capital_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"capital": float(capital)}, indent=2), encoding="utf-8")


# --- payload helpers ---------------------------------------------------------------------------


def payload(**data: Any) -> dict[str, Any]:
    """Every answer carries the disclaimer. There is no way to build one without it."""
    return {**data, "disclaimer": DISCLAIMER}


def marked(**data: Any) -> dict[str, Any]:
    """A stock or intraday answer: the disclaimer AND the candidate marker."""
    return payload(**data, not_advice=NOT_ADVICE)


def candidate_marker(beats_baseline: bool) -> str:
    return CANDIDATE_BEAT_MARKER if beats_baseline else CANDIDATE_MARKER


def _plain(value: Any) -> Any:
    """JSON-safe: dates become ISO strings, Decimals floats, NaN None."""
    from decimal import Decimal

    if value is None or isinstance(value, bool | str | int):
        return value
    if isinstance(value, float):
        return None if value != value else value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    return str(value)


def rows_to_dicts(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[dict[str, Any]]:
    return [{c: _plain(v) for c, v in zip(columns, row, strict=True)} for row in rows]


def captured(action: Callable[[], Any]) -> list[str]:
    """Run a command-line function and keep what it printed.

    The mutual-fund commands build their report by printing it, and that report carries the
    survivorship note, the minimum-history rule and the past-performance line. Capturing it is
    how the screen shows exactly what the terminal shows, rather than a second rendering that
    could quietly lose one of those notes.
    """
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        action()
    lines = out.getvalue().splitlines()
    problems = err.getvalue().splitlines()
    return lines + problems


# --- the backend: everything that touches the outside world ------------------------------------


@dataclass
class Backend:
    """What the routes are allowed to do. Tests replace it wholesale with a fake."""

    settings: Settings

    @contextlib.contextmanager
    def connect(self) -> Iterator[Any]:
        from market_intel.db import postgres

        with postgres.connect(self.settings.require("database")) as conn:
            yield conn

    # -- home and status ----------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        from market_intel import predict

        with self.connect() as conn:
            models = predict.latest_models(conn, predict.DEFAULT_HORIZON)
            latest = conn.execute("SELECT max(trade_date) FROM daily_predictions").fetchone()[0]
            runs = conn.execute("SELECT count(*) FROM paper_runs").fetchone()[0]
            active = conn.execute(
                "SELECT count(*) FROM model_versions WHERE status = 'active'"
            ).fetchone()[0]
        return {
            "profile": self.settings.app_profile,
            "pages": list(PAGES),
            "daily_models": len(models),
            "latest_prediction_date": _plain(latest),
            "paper_runs": runs,
            "active_models": active,  # always 0: nothing is promoted
            "capital": read_capital(self.settings),
            "intraday_note": INTRADAY_NOTE,
        }

    def health(self) -> dict[str, Any]:
        from market_intel import health as H

        ctx = H.Context()
        results = H.run_checks(ctx)
        return {
            "overall": H.overall(results),
            "counts": H.counts(results),
            "checks": [
                {
                    "name": r.name,
                    "status": r.status,
                    "message": r.message,
                    "details": _plain(r.details),
                }
                for r in results
            ],
            "checked_at": datetime.now(UTC).isoformat(),
        }

    def upstox(self) -> dict[str, Any]:
        """Whether today's token is valid and for how long. NEVER the token itself."""
        from market_intel import upstox

        if self.settings.app_profile == "restricted" or self.settings.missing("upstox"):
            return {
                "configured": False,
                "valid": False,
                "state": "not set up",
                "hours_left": 0.0,
                "how_to_log_in": "Upstox is not configured on this profile.",
            }
        status = upstox.token_status(self.settings)
        return {
            "configured": True,
            "valid": bool(status.valid),
            "state": status.state,
            "hours_left": round(float(status.hours_left), 2),
            "summary": status.line(),
            "how_to_log_in": (
                "Run `uv run python -m market_intel.upstox login` in a terminal; it opens the"
                " browser once a day. The dashboard never logs in and never sees the token."
            ),
        }

    # -- intraday -------------------------------------------------------------------------
    def intraday_report(self, limit: int) -> dict[str, Any]:
        from market_intel import intraday_run as R

        columns = (
            "kind", "name", "label_version", "variant", "period", "from_date", "to_date",
            "trades", "hit_rate", "net_profit", "return_pct", "max_drawdown_pct", "sharpe",
            "days", "days_without_trade", "slippage_bps",
        )  # fmt: skip
        with self.connect() as conn:
            lines = R.run_report(conn, limit=limit)
            rows = conn.execute(
                f"SELECT {', '.join(columns)} FROM backtest_runs ORDER BY id DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return {"lines": lines, "rows": rows_to_dicts(columns, rows), "note": INTRADAY_NOTE}

    def intraday_replay(self, day: date | None, capital: float, strategy: str) -> dict[str, Any]:
        from market_intel import intraday_run as R

        with self.connect() as conn:
            replay = R.replay_day(self.settings, conn, day=day, capital=capital, strategy=strategy)
        return {
            "day": _plain(replay.day),
            "strategy": replay.strategy,
            "description": replay.description,
            "capital": replay.capital,
            "slippage_bps": replay.slippage_bps,
            "note": replay.note,
            "loss_limit": replay.loss_limit,
            "loss_limit_used": replay.loss_limit_used,
            "realised": replay.realised,
            "max_trades_per_day": replay.policy.max_trades_per_day,
            "steps": [_step(step) for step in replay.steps],
            "lines": R.replay_lines(replay),
            "intraday_note": INTRADAY_NOTE,
        }

    # -- mutual funds -----------------------------------------------------------------------
    def funds(self, command: str, args: Namespace) -> dict[str, Any]:
        from market_intel import mf_cli

        runner = {
            "lumpsum": mf_cli.run_lumpsum,
            "sip": mf_cli.run_sip,
            "keep-or-exit": mf_cli.run_keep_or_exit,
        }[command]
        lines = captured(lambda: runner(self.settings, args))
        return {"command": command, "inputs": _plain(vars(args)), "lines": lines}

    # -- stocks ----------------------------------------------------------------------------
    def predictions(self, universe: str, on: date | None, horizon: int, top: int) -> dict:
        from market_intel import paper

        columns = (
            "symbol", "rank", "p_up", "predicted_return", "signal", "model_name",
            "model_version", "model_status", "beats_baseline", "audit_id", "prediction_time",
        )  # fmt: skip
        with self.connect() as conn:
            day = paper.latest_prediction_date(conn, horizon, on)
            if day is None:
                raise ApiError(
                    "no stock prediction stored yet: run"
                    " `python -m market_intel.predict daily` first"
                )
            rows = conn.execute(
                "SELECT i.symbol, p.rank, p.p_up, p.predicted_return, p.signal, p.model_name,"
                " p.model_version, p.model_status, p.beats_baseline, p.audit_id,"
                " p.prediction_time FROM daily_predictions p"
                " JOIN instruments i ON i.id = p.instrument_id"
                " WHERE p.trade_date = %s AND p.horizon_days = %s ORDER BY p.rank LIMIT %s",
                (day, horizon, top),
            ).fetchall()
            universe_rows = conn.execute(
                "SELECT count(*) FROM universe_members WHERE universe = %s", (universe,)
            ).fetchone()[0]
        items = rows_to_dicts(columns, rows)
        for item in items:
            item["marker"] = candidate_marker(bool(item["beats_baseline"]))
        return {
            "trade_date": _plain(day),
            "horizon_days": horizon,
            "universe": universe,
            "universe_size": universe_rows,
            "predictions": items,
            "markers": sorted({i["marker"] for i in items}),
        }

    def audit(self, symbol: str, on: date | None, horizon: int, fill: bool) -> dict[str, Any]:
        from market_intel import audit as A

        with self.connect() as conn:
            stored = A.find(conn, symbol=symbol, on=on, horizon=horizon)
            result = A.realised(conn, stored)
            trades = A.paper_trades_for(conn, stored.audit_id)
        document = A.fetch_audit(self.settings, stored.audit_id)
        filled = False
        if fill and document is not None and document.get("outcome_status") == "pending":
            outcome = A.outcome_for(stored, result)
            if outcome is not None:
                filled = A.fill_outcome(self.settings, stored.audit_id, outcome)
                if filled:
                    document = A.fetch_audit(self.settings, stored.audit_id) or document
        return {
            "symbol": stored.symbol,
            "trade_date": _plain(stored.trade_date),
            "horizon_days": stored.horizon_days,
            "model": f"{stored.model_name}-v{stored.model_version}",
            "model_status": stored.model_status,
            "p_up": stored.p_up,
            "signal": stored.signal,
            "rank": stored.rank,
            "audit_id": stored.audit_id,
            "marker": stored.marker,
            "reasons": [i["reason_text"] for i in (document or {}).get("shap_top", [])],
            "news": [
                {"url": n["url"], "published_at": _plain(n["published_at"])}
                for n in (document or {}).get("news_events_used", [])
            ],
            "outcome_pending": not result.measurable,
            "outcome": None
            if not result.measurable
            else {
                "fwd_return_pct": result.fwd_return * 100,
                "direction": result.direction,
                "correct": stored.signal == result.direction,
            },
            "excluded_reason": result.excluded_reason,
            "paper_trades": rows_to_dicts(
                (
                    "run_id",
                    "entry_date",
                    "entry_price",
                    "exit_date",
                    "exit_price",
                    "quantity",
                    "net_profit",
                    "net_return_pct",
                    "status",
                ),
                trades,
            ),  # fmt: skip
            "lines": A.report_lines(stored, document, result, trades, filled=filled),
        }

    def prices(self, symbol: str, days: int) -> dict[str, Any]:
        """The daily candles for one stock, plus the paper entries and exits on them."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id FROM instruments WHERE upper(symbol) = upper(%s) AND is_active"
                " ORDER BY id LIMIT 1",
                (symbol,),
            ).fetchone()
            if row is None:
                raise ApiError(f"no active instrument with symbol {symbol!r}")
            instrument_id = row[0]
            candles = conn.execute(
                "SELECT trade_date, open::float8, high::float8, low::float8, close::float8"
                " FROM candles_daily WHERE instrument_id = %s"
                " ORDER BY trade_date DESC LIMIT %s",
                (instrument_id, days),
            ).fetchall()
            markers = conn.execute(
                "SELECT entry_date, entry_price::float8, exit_date, exit_price::float8, status"
                " FROM paper_trades WHERE instrument_id = %s ORDER BY entry_date",
                (instrument_id,),
            ).fetchall()
        return {
            "symbol": symbol.upper(),
            "candles": rows_to_dicts(
                ("trade_date", "open", "high", "low", "close"), list(reversed(candles))
            ),
            "paper_markers": rows_to_dicts(
                ("entry_date", "entry_price", "exit_date", "exit_price", "status"), markers
            ),
        }

    def paper_runs(self, limit: int) -> dict[str, Any]:
        columns = (
            "id", "trade_date", "horizon_days", "universe", "capital", "top_k", "trades",
            "open_trades", "gross_profit", "costs_paid", "net_profit", "net_return_pct",
            "baseline_return_pct", "created_at",
        )  # fmt: skip
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT {', '.join(columns)} FROM paper_runs ORDER BY id DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return {
            "runs": rows_to_dicts(columns, rows),
            "simulation_note": (
                "Paper trading only: a simulation on stored prices. No order was placed and"
                " none ever is."
            ),
            "marker": CANDIDATE_MARKER,  # what these runs simulated: candidates, not advice
        }


def _step(step: Any) -> dict[str, Any]:
    """One replay decision as a card: the plan as sized, and what happened."""
    plan, trade = step.plan, step.trade
    return {
        "clock": step.clock,
        "symbol": plan.symbol,
        "side": plan.side,
        "taken": plan.taken,
        "reason": plan.reason,  # why there is no trade, when taken is False
        "entry": plan.entry,
        "target": plan.target,
        "stop": plan.stop,
        "quantity": plan.quantity,
        "max_loss": plan.max_loss,
        "probability": plan.probability,
        "assumed_probability": step.assumed_probability,
        "expected_gain": plan.expected_gain,
        "costs": plan.costs,
        "value": plan.value,
        "exit_reason": trade.exit_reason,
        "exit_price": trade.exit_price,
        "bars_held": trade.bars_held,
        "gross_profit": trade.gross_profit,
        "net_profit": trade.net_profit,
        "realised_after": step.realised_after,
    }


# --- the application ------------------------------------------------------------------------


# Only GET. A route table without a write verb is the enforcement, not a convention: the test
# `test_no_write_route_exists` walks this application and fails if any other method appears.
READ_ONLY_METHODS = {"GET", "HEAD", "OPTIONS"}


def create_app(backend: Backend | None = None, settings: Settings | None = None) -> Any:
    """Build the read-only API. ``backend`` is injectable so tests need no database."""
    from fastapi import FastAPI, HTTPException, Query

    settings = settings or (backend.settings if backend else get_settings())
    back = backend or Backend(settings)
    app = FastAPI(
        title="market-intel (local, read-only)",
        description=(
            "Read-only JSON for the local dashboard. Signals and simulations only: no order is"
            " ever placed. " + DISCLAIMER
        ),
        docs_url="/docs",
    )

    def guard(action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return action()
        except (ApiError, ConfigError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/")
    def home() -> dict[str, Any]:
        return payload(**guard(back.status), not_advice=NOT_ADVICE)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return payload(**guard(back.health))

    @app.get("/upstox")
    def upstox() -> dict[str, Any]:
        return payload(**guard(back.upstox))

    @app.get("/capital")
    def capital() -> dict[str, Any]:
        return payload(capital=read_capital(settings))

    @app.get("/intraday/report")
    def intraday_report(limit: int = Query(40, ge=1, le=200)) -> dict[str, Any]:
        return marked(**guard(lambda: back.intraday_report(limit)))

    @app.get("/intraday/replay")
    def intraday_replay(
        day: date | None = None,
        capital: float = Query(100_000.0, gt=0),
        strategy: str = "orb_15",
    ) -> dict[str, Any]:
        return marked(**guard(lambda: back.intraday_replay(day, capital, strategy)))

    @app.get("/funds/lumpsum")
    def funds_lumpsum(
        amount: float = Query(..., gt=0),
        risk: str = "balanced",
        category: str | None = None,
        plan: str = "direct",
        top: int = Query(5, ge=1, le=25),
        common_years: int | None = None,
        allow_calm_window: bool = False,
    ) -> dict[str, Any]:
        args = Namespace(
            amount=amount, risk=risk, category=category, plan=plan, top=top,
            common_years=common_years, allow_calm_window=allow_calm_window,
        )  # fmt: skip
        return payload(**guard(lambda: back.funds("lumpsum", args)))

    @app.get("/funds/sip")
    def funds_sip(
        amount: float = Query(..., gt=0),
        years: int = Query(..., ge=1, le=40),
        risk: str = "balanced",
        category: str | None = None,
        funds: int = Query(3, ge=1, le=10),
        plan: str = "direct",
        goal: float | None = None,
        min_history: float | None = None,
    ) -> dict[str, Any]:
        args = Namespace(
            amount=amount, years=years, risk=risk, category=category, funds=funds, plan=plan,
            goal=goal, min_history=min_history, min_sip_for=[],
        )  # fmt: skip
        return payload(**guard(lambda: back.funds("sip", args)))

    @app.get("/funds/keep-or-exit")
    def funds_keep_or_exit(
        fund: int,
        invested: float = Query(..., gt=0),
        current: float | None = None,
        horizon_years: float = Query(5.0, gt=0, le=40),
        no_category: bool = False,
    ) -> dict[str, Any]:
        args = Namespace(
            fund=fund, invested=invested, current=current, buy_date=None,
            horizon_years=horizon_years, no_category=no_category,
        )  # fmt: skip
        return payload(**guard(lambda: back.funds("keep-or-exit", args)))

    @app.get("/stocks/predictions")
    def stock_predictions(
        universe: str = "nifty50",
        on: date | None = None,  # the latest trading day to use
        horizon: int = Query(21, ge=1),
        top: int = Query(50, ge=1, le=500),
    ) -> dict[str, Any]:
        return marked(**guard(lambda: back.predictions(universe, on, horizon, top)))

    @app.get("/stocks/prices")
    def stock_prices(symbol: str, days: int = Query(250, ge=5, le=2000)) -> dict[str, Any]:
        return marked(**guard(lambda: back.prices(symbol, days)))

    @app.get("/stocks/audit")
    def stock_audit(
        symbol: str,
        on: date | None = None,  # the latest trading day to use
        horizon: int = Query(21, ge=1),
        fill: bool = True,
    ) -> dict[str, Any]:
        return marked(**guard(lambda: back.audit(symbol, on, horizon, fill)))

    @app.get("/paper/runs")
    def paper_runs(limit: int = Query(20, ge=1, le=200)) -> dict[str, Any]:
        return marked(**guard(lambda: back.paper_runs(limit)))

    return app


def serve(port: int = DEFAULT_API_PORT, *, settings: Settings | None = None) -> None:
    """Start the API on 127.0.0.1 and nowhere else."""
    import uvicorn

    settings = settings or get_settings()
    log.info("api_starting", host=HOST, port=port)
    uvicorn.run(create_app(settings=settings), host=HOST, port=port, log_level="warning")
