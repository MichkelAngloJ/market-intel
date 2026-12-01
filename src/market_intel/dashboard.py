"""The local dashboard (sprint S7b; decision 2026-12-01): two programs, both on 127.0.0.1.

    uv run python -m market_intel.dashboard api    # the read-only JSON backend
    uv run python -m market_intel.dashboard ui     # the Streamlit screen (start the API first)

This module holds the command line, the small HTTP client the screen uses, and the **page
builders**: pure functions that take the API's payloads and return exactly what one page
shows. The Streamlit code in :mod:`market_intel.dashboard_app` only draws what these return,
so what a page claims can be tested without starting a browser - and every builder is written
so the disclaimer, and the candidate marker where one belongs, cannot be left out.

Nothing on the screen trades. There is no button that places, schedules or approves an order,
no control that promotes a model, and the backend has no route that could do any of it. The
intraday pages say plainly that intraday was tested and shelved; the stock pages carry the
candidate marker; the mutual-fund pages show the command line's own report, so the
survivorship note, the minimum-history rule and the past-performance line come across word
for word rather than being written out a second time.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from market_intel.api import (
    DEFAULT_API_PORT,
    DEFAULT_UI_PORT,
    HOST,
    INTRADAY_NOTE,
    read_capital,
    write_capital,
)
from market_intel.config import ConfigError, Settings, get_settings
from market_intel.disclaimer import DISCLAIMER
from market_intel.logging_setup import configure_logging, get_logger
from market_intel.predict import NOT_ADVICE

COMPONENT = "dashboard"
API_URL_VAR = "MARKET_INTEL_API_URL"
TIMEOUT_S = 180.0  # a mutual-fund ranking measures every fund and can take a while
SIMULATION_NOTE = (
    "Paper trading only: a simulation on stored prices. No order was placed and none ever is."
)
FUND_NOTE = (
    "What a fund did is not what it will do. The report below is the same one the command"
    " line prints, including the survivorship note and the minimum-history rule."
)
STATUS_COLOUR = {"OK": "ok", "WARN": "warn", "FAIL": "fail", "SKIP": "skip"}

log = get_logger("market_intel.dashboard")


class DashboardError(Exception):
    """The screen cannot show a page (usually: the API is not running)."""


# --- the client -------------------------------------------------------------------------------


class Api:
    """The screen's view of the backend. Read-only by construction: it only ever GETs."""

    def __init__(self, base_url: str, *, client: Any = None, timeout: float = TIMEOUT_S) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = client
        self._timeout = timeout

    def get(self, path: str, **params: Any) -> dict[str, Any]:
        import httpx

        clean = {k: v for k, v in params.items() if v is not None}
        try:
            if self._client is not None:
                response = self._client.get(path, params=clean)
            else:
                response = httpx.get(f"{self.base_url}{path}", params=clean, timeout=self._timeout)
        except Exception as exc:  # network errors become one clear message on the page
            raise DashboardError(
                f"cannot reach the backend at {self.base_url}: start it with"
                " `uv run python -m market_intel.dashboard api`"
            ) from exc
        if response.status_code >= 400:
            detail = ""
            try:
                detail = response.json().get("detail", "")
            except Exception:  # noqa: BLE001 - a non-JSON error body is still an error
                detail = response.text[:200]
            raise DashboardError(detail or f"the backend answered {response.status_code}")
        return response.json()


# --- page builders (pure: payloads in, what the page shows out) --------------------------------


def _framed(**data: Any) -> dict[str, Any]:
    """Every page carries the disclaimer. A builder cannot return one without it."""
    return {**data, "disclaimer": DISCLAIMER}


def home_view(status: dict, health: dict, upstox: dict) -> dict[str, Any]:
    """Home: the shared capital, today's status, a health badge and the login hint."""
    counts = health.get("counts", {})
    return _framed(
        capital=float(status.get("capital", 0.0)),
        cards=[
            ("Capital in use", f"Rs {float(status.get('capital', 0)):,.0f}"),
            ("Daily models", str(status.get("daily_models", 0))),
            ("Latest prediction", str(status.get("latest_prediction_date") or "none yet")),
            ("Paper runs", str(status.get("paper_runs", 0))),
        ],
        health_status=health.get("overall", "SKIP"),
        health_summary=", ".join(f"{n} {s}" for s, n in sorted(counts.items()) if n),
        upstox=upstox,
        active_models=int(status.get("active_models", 0)),
        active_note=(
            "No model is active: everything here is a candidate, and promotion is the owner's"
            " decision alone."
        ),
        intraday_note=status.get("intraday_note", INTRADAY_NOTE),
        not_advice=NOT_ADVICE,
    )


def intraday_view(report: dict, replay: dict | None, replay_error: str | None = None) -> dict:
    """Intraday: the strategy table, the trade-plan cards and the loss-limit meter."""
    rows = list(report.get("rows", []))
    cards: list[dict[str, Any]] = []
    for step in (replay or {}).get("steps", []):
        cards.append(
            {
                **step,
                "headline": (
                    f"{step['symbol']} {step['side']} x{step['quantity']}"
                    if step.get("taken")
                    else f"{step['symbol']}: NO TRADE"
                ),
                "no_trade_reason": None if step.get("taken") else step.get("reason"),
            }
        )
    return _framed(
        note=INTRADAY_NOTE,
        rows=rows,
        report_lines=report.get("lines", []),
        best_vs_nothing=_best_vs_nothing(rows),
        replay=replay,
        replay_error=replay_error,
        cards=cards,
        loss_limit=(replay or {}).get("loss_limit", 0.0),
        loss_limit_used=(replay or {}).get("loss_limit_used", 0.0),
        realised=(replay or {}).get("realised", 0.0),
        replay_note=(replay or {}).get("note"),
        not_advice=NOT_ADVICE,
    )


def _best_vs_nothing(rows: Sequence[dict]) -> float | None:
    """The best stored return, which is the gap to doing nothing (0% by definition)."""
    returns = [r["return_pct"] for r in rows if r.get("return_pct") is not None]
    return max(returns) if returns else None


def funds_view(command: str, result: dict | None, error: str | None = None) -> dict[str, Any]:
    """Mutual funds: the command line's own report, shown as it is printed."""
    return _framed(
        command=command,
        inputs=(result or {}).get("inputs", {}),
        lines=(result or {}).get("lines", []),
        error=error,
        note=FUND_NOTE,
    )


def stocks_view(predictions: dict, prices: dict | None = None) -> dict[str, Any]:
    """Stocks: the ranked candidates, their badge, and the price chart's series."""
    items = list(predictions.get("predictions", []))
    markers = predictions.get("markers") or sorted({i["marker"] for i in items if i.get("marker")})
    return _framed(
        trade_date=predictions.get("trade_date"),
        universe=predictions.get("universe"),
        horizon_days=predictions.get("horizon_days"),
        rows=items,
        markers=list(markers),
        candles=(prices or {}).get("candles", []),
        paper_markers=(prices or {}).get("paper_markers", []),
        symbol=(prices or {}).get("symbol"),
        not_advice=NOT_ADVICE,
        simulation_note=SIMULATION_NOTE,
    )


def audit_view(audit: dict | None, error: str | None = None) -> dict[str, Any]:
    """Audit: why a prediction was made, and how it turned out (or that it is pending)."""
    audit = audit or {}
    outcome = audit.get("outcome")
    if not audit:
        outcome_text = ""
    elif audit.get("outcome_pending"):
        reason = audit.get("excluded_reason")
        outcome_text = "Outcome pending: the horizon has not elapsed yet" + (
            f" ({reason})." if reason else "."
        )
    else:
        verdict = "right" if outcome["correct"] else "wrong"
        outcome_text = (
            f"The stock went {outcome['direction']} {outcome['fwd_return_pct']:+.2f}%."
            f" The model said {audit['signal']}: it was {verdict} on the direction."
        )
    return _framed(
        found=bool(audit),
        error=error,
        audit=audit,
        reasons=audit.get("reasons", []),
        news=audit.get("news", []),
        outcome_text=outcome_text,
        pending=bool(audit.get("outcome_pending", True)),
        marker=audit.get("marker", ""),
        paper_trades=audit.get("paper_trades", []),
        not_advice=NOT_ADVICE,
    )


def health_view(health: dict, upstox: dict, paper: dict) -> dict[str, Any]:
    """Data health: the checks, the backups, the sources and the LLM spend."""
    checks = list(health.get("checks", []))
    by_name = {c["name"]: c for c in checks}
    return _framed(
        overall=health.get("overall", "SKIP"),
        counts=health.get("counts", {}),
        checks=checks,
        failing=[c for c in checks if c["status"] in ("FAIL", "WARN")],
        backup=by_name.get("backup_age", {}).get("message", "unknown"),
        sources=by_name.get("sources", {}).get("message", "unknown"),
        llm_spend=by_name.get("llm_spend", {}).get("message", "unknown"),
        freshness=by_name.get("data_freshness", {}).get("message", "unknown"),
        upstox=upstox,
        paper_runs=paper.get("runs", []),
        simulation_note=SIMULATION_NOTE,
    )


BUILDERS = {
    "home": home_view,
    "intraday": intraday_view,
    "funds": funds_view,
    "stocks": stocks_view,
    "audit": audit_view,
    "health": health_view,
}


# --- the commands -------------------------------------------------------------------------------


def app_script() -> Path:
    """The Streamlit script. It is a separate module so importing it runs no page code."""
    return Path(__file__).with_name("dashboard_app.py")


def start_ui(port: int, api_port: int, *, runner: Any = None) -> int:
    """Start Streamlit on 127.0.0.1 only."""
    command = [
        sys.executable, "-m", "streamlit", "run", str(app_script()),
        "--server.address", HOST,        # never 0.0.0.0
        "--server.port", str(port),
        "--server.headless", "true",
        "--browser.gatherUsageStats", "false",
    ]  # fmt: skip
    env_note = f"{API_URL_VAR}=http://{HOST}:{api_port}"
    print(f"Streamlit on http://{HOST}:{port} (backend {env_note}).")
    print("Start the backend first if it is not running:")
    print("  uv run python -m market_intel.dashboard api")
    run = runner or _run
    return run(command, api_port)


def _run(command: list[str], api_port: int) -> int:
    import os

    env = {**os.environ, API_URL_VAR: f"http://{HOST}:{api_port}"}
    return subprocess.call(command, env=env)


def main(argv: list[str] | None = None, *, serve: Any = None, runner: Any = None) -> int:
    """Entry point for ``python -m market_intel.dashboard``."""
    parser = argparse.ArgumentParser(
        prog="python -m market_intel.dashboard",
        description="the local dashboard: a read-only API and a Streamlit screen, 127.0.0.1 only",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    api = sub.add_parser("api", help="start the read-only JSON backend on 127.0.0.1")
    api.add_argument("--port", type=int, default=DEFAULT_API_PORT)
    ui = sub.add_parser("ui", help="start the Streamlit screen on 127.0.0.1")
    ui.add_argument("--port", type=int, default=DEFAULT_UI_PORT)
    ui.add_argument("--api-port", type=int, default=DEFAULT_API_PORT)
    capital = sub.add_parser("capital", help="show or set the capital the screen starts from")
    capital.add_argument("--set", dest="amount", type=float)
    args = parser.parse_args(argv)
    try:
        settings: Settings = get_settings()
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 1
    configure_logging(settings, COMPONENT)
    if args.command == "api":
        from market_intel import api as api_module

        print(f"Read-only API on http://{HOST}:{args.port} (docs at /docs). Ctrl-C to stop.")
        (serve or api_module.serve)(args.port, settings=settings)
        return 0
    if args.command == "capital":
        if args.amount is not None:
            try:
                write_capital(settings, args.amount)
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
        print(f"capital: Rs {read_capital(settings):,.0f}")
        return 0
    return start_ui(args.port, args.api_port, runner=runner)


if __name__ == "__main__":
    sys.exit(main())
