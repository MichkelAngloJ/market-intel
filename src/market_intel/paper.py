"""Paper trading: a SIMULATION of the stored daily predictions (sprint S7a; decision
2026-12-01).

    uv run python -m market_intel.paper run [--date D] [--capital N] [--top K]

Nothing here is an order. The project never places one, has no broker connection and never
will from this module: a paper run reads the predictions `predict daily` stored, pretends to
buy the top-ranked stocks with the owner's capital, and reports what that would have done
after every charge, next to the equal-weight baseline over the same window.

The timing is the one the labels and the backtests already use, and it is the only honest
one: the prediction is made at 08:30 IST on the day AFTER the trading day whose features it
used, so the earliest price it can touch is the **next day's open**. A trade therefore enters
at open(t+1) and exits at close(t+h), exactly as ``labels_daily`` measures the outcome - so
the simulated trade and the realised label in the audit are the same window, and the trade
never buys at a price that was already history when the prediction was made.

Costs are the delivery cost model (:class:`market_intel.costs.CostModel`): brokerage, STT,
exchange and SEBI charges, stamp duty, GST, the DP charge on the sell, and slippage from the
stock's own 20-day traded value. They are charged on both legs. A result before costs is not
reported on its own, because it flatters the strategy.

A trade whose horizon has not elapsed yet is stored `open`: no exit price, no profit, and it
is left out of the run's return.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from market_intel.config import ConfigError, Settings, get_settings
from market_intel.costs import DEFAULT_COSTS, CostModel
from market_intel.db import postgres
from market_intel.disclaimer import DISCLAIMER
from market_intel.ingestion import ingestion_run
from market_intel.logging_setup import bound_context, configure_logging, get_logger, new_run_id
from market_intel.predict import CANDIDATE_BEAT_MARKER, CANDIDATE_MARKER, DEFAULT_HORIZON
from market_intel.sizing import shares_for_amount

COMPONENT = "paper"
JOB = "paper_run"
DEFAULT_CAPITAL = 1_000_000.0
DEFAULT_TOP_K = 10
SIMULATION_NOTE = (
    "Paper trading only: a simulation on stored prices. No order was placed and none ever is."
)

log = get_logger("market_intel.paper")


class PaperError(Exception):
    """Nothing could be simulated, and nothing was stored."""


@dataclass(frozen=True)
class Candidate:
    """A stored prediction, ready to be simulated."""

    instrument_id: int
    symbol: str
    rank: int
    p_up: float
    audit_id: str
    beats_baseline: bool
    log_traded_value_20d: float | None


@dataclass
class Trade:
    """One simulated position, after every charge. ``closed`` is False while it is open."""

    instrument_id: int
    symbol: str
    rank: int
    p_up: float
    audit_id: str
    entry_date: date
    entry_price: float
    quantity: int
    allocated: float
    slippage_bps: float
    exit_date: date | None = None
    exit_price: float | None = None
    gross_profit: float | None = None
    costs: float | None = None
    net_profit: float | None = None
    net_return_pct: float | None = None
    baseline_return_pct: float | None = None

    @property
    def closed(self) -> bool:
        return self.exit_date is not None

    @property
    def status(self) -> str:
        return "closed" if self.closed else "open"

    @property
    def value(self) -> float:
        return self.entry_price * self.quantity

    def line(self) -> str:
        head = f"{self.rank:>4}  {self.symbol:<14}{self.p_up:>7.1%} x{self.quantity:<6}"
        if not self.closed:
            return f"{head} open (the {self.entry_date} horizon has not elapsed)"
        return (
            f"{head} {self.entry_price:>9.2f} -> {self.exit_price:<9.2f}"
            f" net Rs {self.net_profit:>+10,.0f}  {self.net_return_pct:>+6.2f}%"
        )


@dataclass
class RunResult:
    """What a whole paper run did. Every rupee figure is after costs unless it says gross."""

    trade_date: date
    horizon_days: int
    universe: str
    capital: float
    top_k: int
    trades: list[Trade]
    baseline_return_pct: float | None
    baseline_members: int
    markers: list[str]

    @property
    def closed(self) -> list[Trade]:
        return [t for t in self.trades if t.closed]

    @property
    def open_trades(self) -> int:
        return len(self.trades) - len(self.closed)

    @property
    def deployed(self) -> float:
        return sum(t.value for t in self.closed)

    @property
    def gross_profit(self) -> float:
        return sum(t.gross_profit or 0.0 for t in self.closed)

    @property
    def costs_paid(self) -> float:
        return sum(t.costs or 0.0 for t in self.closed)

    @property
    def net_profit(self) -> float:
        return sum(t.net_profit or 0.0 for t in self.closed)

    @property
    def net_return_pct(self) -> float:
        return 100 * self.net_profit / self.deployed if self.deployed else 0.0

    @property
    def gross_return_pct(self) -> float:
        return 100 * self.gross_profit / self.deployed if self.deployed else 0.0

    @property
    def cost_rate_pct(self) -> float:
        """What the charges and slippage took, as a share of the money deployed."""
        return 100 * self.costs_paid / self.deployed if self.deployed else 0.0

    @property
    def baseline_after_costs_pct(self) -> float | None:
        """The baseline charged the same cost rate, so the two sides are compared fairly."""
        if self.baseline_return_pct is None:
            return None
        return self.baseline_return_pct - self.cost_rate_pct


# --- the simulation (pure) ----------------------------------------------------------------


def allocate(capital: float, k: int) -> float:
    """Equal slices of the capital, one per position."""
    if capital <= 0:
        raise PaperError("capital must be positive")
    if k < 1:
        raise PaperError("there must be at least one position")
    return capital / k


def simulate(
    candidate: Candidate,
    *,
    entry_date: date,
    entry_price: float,
    exit_date: date | None,
    exit_price: float | None,
    amount: float,
    costs: CostModel = DEFAULT_COSTS,
    baseline_return_pct: float | None = None,
) -> Trade | None:
    """One position: whole shares for the amount, then both legs' charges and slippage.

    Returns None when the amount cannot buy a single share - a position that does not exist
    is not a trade, and pretending otherwise would invent a result.
    """
    quantity = shares_for_amount(amount, entry_price)
    if quantity < 1:
        return None
    slippage = costs.slippage_for(candidate.log_traded_value_20d)
    trade = Trade(
        instrument_id=candidate.instrument_id,
        symbol=candidate.symbol,
        rank=candidate.rank,
        p_up=candidate.p_up,
        audit_id=candidate.audit_id,
        entry_date=entry_date,
        entry_price=entry_price,
        quantity=quantity,
        allocated=amount,
        slippage_bps=slippage,
        baseline_return_pct=baseline_return_pct,
    )
    if exit_date is None or exit_price is None:
        return trade  # still open: no exit price, so no profit is claimed
    entry_value = entry_price * quantity
    exit_value = exit_price * quantity
    trade.exit_date = exit_date
    trade.exit_price = exit_price
    trade.gross_profit = exit_value - entry_value
    trade.costs = costs.buy_cost(entry_value, slippage) + costs.sell_cost(exit_value, slippage)
    trade.net_profit = trade.gross_profit - trade.costs
    trade.net_return_pct = 100 * trade.net_profit / entry_value
    return trade


def equal_weight_return(returns: Sequence[float]) -> float | None:
    """The equal-weight baseline: hold every member of the universe over the same window.

    This is a GROSS return - the baseline pays no charges here - so the comparison is
    deliberately in the baseline's favour. :attr:`RunResult.baseline_after_costs_pct` charges
    it the same cost rate for the symmetric reading.
    """
    values = [r for r in returns if r is not None]
    return sum(values) / len(values) if values else None


def exit_index(calendar: Sequence[date], entry: date, horizon: int) -> int | None:
    """Where the horizon ends: ``horizon`` trading days after the day BEFORE the entry, which
    is the convention ``labels_daily`` uses (enter at open(t+1), exit at close(t+h))."""
    try:
        start = calendar.index(entry)
    except ValueError:
        return None
    end = start + horizon - 1
    return end if end < len(calendar) else None


# --- reading what is stored ----------------------------------------------------------------


def candidates_for(conn: Any, day: date, horizon: int, top: int) -> list[Candidate]:
    """The top-ranked stored predictions for a day, with the liquidity their slippage uses."""
    rows = conn.execute(
        "SELECT p.instrument_id, i.symbol, p.rank, p.p_up, p.audit_id, p.beats_baseline,"
        " f.log_traded_value_20d"
        " FROM daily_predictions p JOIN instruments i ON i.id = p.instrument_id"
        " LEFT JOIN features_daily f ON f.instrument_id = p.instrument_id"
        " AND f.trade_date = p.trade_date AND f.feature_version = p.feature_version"
        " WHERE p.trade_date = %s AND p.horizon_days = %s ORDER BY p.rank LIMIT %s",
        (day, horizon, top),
    ).fetchall()
    return [Candidate(*r) for r in rows]


def latest_prediction_date(conn: Any, horizon: int, on_or_before: date | None) -> date | None:
    sql = "SELECT max(trade_date) FROM daily_predictions WHERE horizon_days = %s"
    params: list[Any] = [horizon]
    if on_or_before is not None:
        sql += " AND trade_date <= %s"
        params.append(on_or_before)
    return conn.execute(sql, tuple(params)).fetchone()[0]


# The labels are built over the nifty500 definition of a special session, so the simulation
# uses that one too whatever universe the baseline is drawn from: otherwise a Muhurat session
# could put the simulated exit a day away from the label the audit reports.
CALENDAR_UNIVERSE = "nifty500"


def trading_calendar(conn: Any, after: date, needed: int) -> list[date]:
    """The regular trading days from ``after`` onwards, from the calendar index, leaving out
    the special sessions the labels also leave out."""
    from market_intel.candles import special_sessions
    from market_intel.features import NIFTY_KEY

    special = set(special_sessions(conn, universe=CALENDAR_UNIVERSE, calendar_key=NIFTY_KEY))
    rows = conn.execute(
        "SELECT c.trade_date FROM candles_daily c JOIN instruments i ON i.id = c.instrument_id"
        " WHERE i.instrument_key = %s AND c.trade_date > %s ORDER BY c.trade_date LIMIT %s",
        (NIFTY_KEY, after, needed + len(special) + 1),
    ).fetchall()
    return [r[0] for r in rows if r[0] not in special][: needed + 1]


def prices_on(conn: Any, ids: Sequence[int], days: Sequence[date]) -> dict[tuple[int, date], dict]:
    """open and close per stock and day."""
    if not ids or not days:
        return {}
    rows = conn.execute(
        "SELECT instrument_id, trade_date, open::float8, close::float8 FROM candles_daily"
        " WHERE instrument_id = ANY(%s) AND trade_date = ANY(%s)",
        (list(ids), list(days)),
    ).fetchall()
    return {(r[0], r[1]): {"open": r[2], "close": r[3]} for r in rows}


def universe_ids(conn: Any, universe: str) -> list[int]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT i.id FROM instruments i JOIN universe_members u"
            " ON u.instrument_id = i.id AND u.universe = %s WHERE i.is_active ORDER BY i.id",
            (universe,),
        ).fetchall()
    ]


# --- the run ---------------------------------------------------------------------------------


def run_paper(
    conn: Any,
    *,
    universe: str,
    on: date | None,
    horizon: int = DEFAULT_HORIZON,
    capital: float = DEFAULT_CAPITAL,
    top: int = DEFAULT_TOP_K,
    costs: CostModel = DEFAULT_COSTS,
) -> RunResult:
    """Simulate the top-``top`` predictions of one day. Nothing is ordered; nothing is live."""
    day = latest_prediction_date(conn, horizon, on)
    if day is None:
        raise PaperError(
            f"no stored {horizon}-day prediction"
            + (f" on or before {on}" if on else "")
            + ": run `python -m market_intel.predict daily` first"
        )
    picks = candidates_for(conn, day, horizon, top)
    if not picks:
        raise PaperError(f"no prediction stored for {day} at horizon {horizon}")
    calendar = trading_calendar(conn, day, horizon)
    if not calendar:
        raise PaperError(f"no trading day after {day} in candles_daily: nothing to enter on")
    entry_date = calendar[0]
    end = exit_index(calendar, entry_date, horizon)
    exit_date = calendar[end] if end is not None else None
    members = universe_ids(conn, universe)
    days = [d for d in (entry_date, exit_date) if d is not None]
    prices = prices_on(conn, sorted({*members, *(c.instrument_id for c in picks)}), days)

    baseline = None
    if exit_date is not None:
        returns = []
        for instrument_id in members:
            start = prices.get((instrument_id, entry_date))
            finish = prices.get((instrument_id, exit_date))
            if start and finish and start["open"]:
                returns.append(100 * (finish["close"] / start["open"] - 1))
        baseline = equal_weight_return(returns)
        baseline_members = len(returns)
    else:
        baseline_members = 0

    amount = allocate(capital, len(picks))
    trades: list[Trade] = []
    for pick in picks:
        start = prices.get((pick.instrument_id, entry_date))
        if not start or not start["open"]:
            continue  # no price to enter at: the stock did not trade that day
        finish = prices.get((pick.instrument_id, exit_date)) if exit_date else None
        trade = simulate(
            pick,
            entry_date=entry_date,
            entry_price=start["open"],
            exit_date=exit_date if finish else None,
            exit_price=finish["close"] if finish else None,
            amount=amount,
            costs=costs,
            baseline_return_pct=baseline,
        )
        if trade is not None:
            trades.append(trade)
    if not trades:
        raise PaperError(
            f"no position could be opened on {entry_date}: the capital buys no whole share,"
            " or the stocks have no candle that day"
        )
    markers = sorted(
        {CANDIDATE_BEAT_MARKER if p.beats_baseline else CANDIDATE_MARKER for p in picks}
    )
    return RunResult(
        trade_date=day,
        horizon_days=horizon,
        universe=universe,
        capital=capital,
        top_k=top,
        trades=trades,
        baseline_return_pct=baseline,
        baseline_members=baseline_members,
        markers=markers,
    )


RUN_INSERT = """
INSERT INTO paper_runs (trade_date, horizon_days, universe, capital, top_k, trades,
    open_trades, gross_profit, costs_paid, net_profit, net_return_pct, baseline_return_pct,
    params)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb) RETURNING id
"""

TRADE_INSERT = """
INSERT INTO paper_trades (run_id, instrument_id, trade_date, side, rank, p_up, entry_date,
    entry_price, exit_date, exit_price, quantity, allocated, slippage_bps, gross_profit,
    costs, net_profit, net_return_pct, baseline_return_pct, status, audit_id)
VALUES (%s, %s, %s, 'long', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


def store(conn: Any, result: RunResult) -> int:
    """Store the run and its trades in one transaction. Returns the paper_runs id."""
    with conn.transaction():
        run_id = conn.execute(
            RUN_INSERT,
            (
                result.trade_date,
                result.horizon_days,
                result.universe,
                result.capital,
                result.top_k,
                len(result.trades),
                result.open_trades,
                round(result.gross_profit, 2),
                round(result.costs_paid, 2),
                round(result.net_profit, 2),
                result.net_return_pct,
                result.baseline_return_pct,
                json.dumps(
                    {
                        "entry": "open(t+1)",
                        "exit": "close(t+horizon)",
                        "baseline": "equal weight over the universe, gross",
                        "baseline_members": result.baseline_members,
                        "cost_model": "delivery",
                    }
                ),
            ),
        ).fetchone()[0]
        for trade in result.trades:
            conn.execute(
                TRADE_INSERT,
                (
                    run_id,
                    trade.instrument_id,
                    result.trade_date,
                    trade.rank,
                    trade.p_up,
                    trade.entry_date,
                    round(trade.entry_price, 4),
                    trade.exit_date,
                    None if trade.exit_price is None else round(trade.exit_price, 4),
                    trade.quantity,
                    round(trade.allocated, 2),
                    trade.slippage_bps,
                    None if trade.gross_profit is None else round(trade.gross_profit, 2),
                    None if trade.costs is None else round(trade.costs, 2),
                    None if trade.net_profit is None else round(trade.net_profit, 2),
                    trade.net_return_pct,
                    trade.baseline_return_pct,
                    trade.status,
                    trade.audit_id,
                ),
            )
    return run_id


def report_lines(result: RunResult, run_id: int | None = None) -> list[str]:
    """The run summary against the baseline, with the candidate marker and the disclaimer."""
    lines = [
        f"Paper run - {result.universe}, predictions of {result.trade_date},"
        f" {result.horizon_days} trading days",
        f"  capital Rs {result.capital:,.0f} over {result.top_k} position(s);"
        f" entered at the open of {result.trades[0].entry_date}"
        + (f"; run id {run_id}" if run_id is not None else ""),
        "",
        "  rank  symbol          P(up) qty      entry -> exit            net        return",
    ]
    lines += [t.line() for t in result.trades]
    lines += ["", f"  {len(result.closed)} closed, {result.open_trades} still open"]
    if not result.closed:
        lines += [
            "  Nothing has been held to the end of its horizon yet, so there is no result"
            " to report.",
            "",
            *[f"Model status: {m}." for m in result.markers],
            SIMULATION_NOTE,
            DISCLAIMER,
        ]
        return lines
    lines += [
        f"  deployed Rs {result.deployed:,.0f}; gross Rs {result.gross_profit:+,.0f}"
        f" ({result.gross_return_pct:+.2f}%)",
        f"  charges and slippage Rs {result.costs_paid:,.0f} ({result.cost_rate_pct:.2f}%"
        " of the money deployed)",
        f"  AFTER COSTS Rs {result.net_profit:+,.0f} ({result.net_return_pct:+.2f}%)",
    ]
    if result.baseline_return_pct is None:
        lines.append("  equal-weight baseline: not measurable over this window")
    else:
        after = result.baseline_after_costs_pct
        verdict = "ahead of" if result.net_return_pct > (after or 0) else "behind"
        lines += [
            f"  equal-weight baseline ({result.baseline_members} stocks, same window,"
            f" before costs): {result.baseline_return_pct:+.2f}%",
            f"  the same baseline charged this run's cost rate: {after:+.2f}%",
            f"  this run is {verdict} the baseline on one window - one window proves nothing"
            " about the next.",
        ]
    lines += ["", *[f"Model status: {m}." for m in result.markers], SIMULATION_NOTE, DISCLAIMER]
    return lines


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m market_intel.paper``."""
    parser = argparse.ArgumentParser(prog="python -m market_intel.paper")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="simulate the stored predictions of one day")
    run.add_argument("--date", dest="on", type=date.fromisoformat)
    run.add_argument("--capital", type=float, default=DEFAULT_CAPITAL)
    run.add_argument("--top", type=int, default=DEFAULT_TOP_K)
    run.add_argument("--horizon", type=int, default=DEFAULT_HORIZON)
    run.add_argument("--universe", default="nifty50", help="the baseline's universe")
    run.add_argument("--dry-run", action="store_true", help="print the run, store nothing")
    args = parser.parse_args(argv)
    try:
        settings: Settings = get_settings()
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 1
    configure_logging(settings, COMPONENT)
    with bound_context(run_id=new_run_id(), component=COMPONENT):
        try:
            with postgres.connect(settings.require("database")) as conn:
                params = {
                    "universe": args.universe,
                    "date": args.on and args.on.isoformat(),
                    "horizon": args.horizon,
                    "top": args.top,
                    "dry_run": args.dry_run,
                }
                with ingestion_run(
                    settings, JOB, source="daily_predictions", params=params
                ) as ingest:
                    result = run_paper(
                        conn,
                        universe=args.universe,
                        on=args.on,
                        horizon=args.horizon,
                        capital=args.capital,
                        top=args.top,
                    )
                    run_id = None if args.dry_run else store(conn, result)
                    ingest.add_rows(0 if args.dry_run else len(result.trades))
                log.info(
                    "paper_run",
                    trade_date=str(result.trade_date),
                    trades=len(result.trades),
                    open_trades=result.open_trades,
                    stored=not args.dry_run,
                )
                print("\n".join(report_lines(result, run_id)))
        except (ConfigError, PaperError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
