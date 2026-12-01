"""The audit trail of one stock prediction (sprint S7a; decision 2026-12-01).

    uv run python -m market_intel.audit --symbol SYM [--date D] [--horizon 21]
    uv run python -m market_intel.audit --id <prediction id>

For any stored prediction this answers two questions in one place: **why was it made** - the
model, every SHAP reason in plain words, and the news items that fed the news features - and
**how did it turn out** - the realised forward return from ``labels_daily`` once the horizon
has passed, or "outcome pending" while it has not. If a paper run simulated the prediction,
its trade is shown too.

The record itself lives in the append-only MongoDB collection ``prediction_audit`` and is
written by :mod:`market_intel.mongo.audit`, the only code allowed to write it. This module
never rewrites an audit. The one thing it may add is the outcome, exactly once, through
``record_outcome``: the app login has no delete right on the collection, and a filled record
is refused a second time. ``--no-fill`` reads without even that.

Nothing here recommends anything: an audit explains a candidate model's output and reports
what actually happened, including when the model was wrong.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from datetime import date as date_type
from typing import Any
from zoneinfo import ZoneInfo

from market_intel.config import ConfigError, Settings, get_settings
from market_intel.db import mongo, postgres
from market_intel.disclaimer import DISCLAIMER
from market_intel.logging_setup import bound_context, configure_logging, get_logger, new_run_id
from market_intel.mongo import access
from market_intel.mongo import audit as mongo_audit
from market_intel.mongo.models import Outcome
from market_intel.predict import (
    CANDIDATE_BEAT_MARKER,
    CANDIDATE_MARKER,
    DEFAULT_HORIZON,
    NOT_ADVICE,
)

COMPONENT = "audit"
IST = ZoneInfo("Asia/Kolkata")
PENDING = "outcome pending: the horizon has not elapsed yet"

log = get_logger("market_intel.audit")


class AuditLookupError(Exception):
    """No stored prediction matches."""


@dataclass(frozen=True)
class StoredPrediction:
    """The Postgres side of one prediction."""

    instrument_id: int
    symbol: str
    trade_date: date_type
    horizon_days: int
    model_name: str
    model_version: int
    prediction_time: datetime
    p_up: float
    predicted_return: float | None
    signal: str
    rank: int
    beats_baseline: bool
    model_status: str
    audit_id: str

    @property
    def marker(self) -> str:
        return CANDIDATE_BEAT_MARKER if self.beats_baseline else CANDIDATE_MARKER


@dataclass(frozen=True)
class Realised:
    """What actually happened over the horizon, from ``labels_daily``."""

    fwd_return: float | None
    up: bool | None
    excluded_reason: str | None

    @property
    def measurable(self) -> bool:
        return self.fwd_return is not None and self.up is not None

    @property
    def direction(self) -> str:
        return "up" if self.up else "down"


SELECT = """
SELECT p.instrument_id, i.symbol, p.trade_date, p.horizon_days, p.model_name, p.model_version,
       p.prediction_time, p.p_up, p.predicted_return, p.signal, p.rank, p.beats_baseline,
       p.model_status, p.audit_id
FROM daily_predictions p JOIN instruments i ON i.id = p.instrument_id
"""


def find(
    conn: Any,
    *,
    symbol: str | None = None,
    on: date_type | None = None,
    horizon: int = DEFAULT_HORIZON,
    prediction_id: str | None = None,
) -> StoredPrediction:
    """The prediction for a symbol (the latest on or before a date) or for an audit id."""
    if prediction_id:
        rows = conn.execute(SELECT + " WHERE p.audit_id = %s", (prediction_id,)).fetchall()
        if not rows:
            raise AuditLookupError(f"no stored prediction with audit id {prediction_id}")
        return StoredPrediction(*rows[0])
    if not symbol:
        raise AuditLookupError("give --symbol or --id")
    sql = SELECT + " WHERE upper(i.symbol) = upper(%s) AND p.horizon_days = %s"
    params: list[Any] = [symbol, horizon]
    if on is not None:
        sql += " AND p.trade_date <= %s"
        params.append(on)
    sql += " ORDER BY p.trade_date DESC LIMIT 1"
    rows = conn.execute(sql, tuple(params)).fetchall()
    if not rows:
        where = f" on or before {on}" if on else ""
        raise AuditLookupError(
            f"no stored {horizon}-day prediction for {symbol}{where}:"
            " run `python -m market_intel.predict daily` first"
        )
    return StoredPrediction(*rows[0])


def realised(conn: Any, prediction: StoredPrediction) -> Realised:
    """The stored forward outcome for the predicted window, if the labels have one."""
    row = conn.execute(
        "SELECT fwd_return, up, excluded_reason FROM labels_daily"
        " WHERE instrument_id = %s AND trade_date = %s AND horizon_days = %s",
        (prediction.instrument_id, prediction.trade_date, prediction.horizon_days),
    ).fetchone()
    return Realised(*row) if row else Realised(None, None, None)


def paper_trades_for(conn: Any, audit_id: str) -> list[tuple]:
    """Any simulated trades this prediction produced (there may be none)."""
    return conn.execute(
        "SELECT r.id, t.entry_date, t.entry_price::float8, t.exit_date, t.exit_price::float8,"
        " t.quantity, t.net_profit::float8, t.net_return_pct, t.status"
        " FROM paper_trades t JOIN paper_runs r ON r.id = t.run_id"
        " WHERE t.audit_id = %s ORDER BY r.created_at",
        (audit_id,),
    ).fetchall()


def outcome_for(prediction: StoredPrediction, result: Realised) -> Outcome | None:
    """The append-only outcome record, or None while the horizon has not elapsed."""
    if not result.measurable:
        return None
    actual_pct = result.fwd_return * 100
    predicted_pct = (
        None if prediction.predicted_return is None else prediction.predicted_return * 100
    )
    return Outcome(
        filled_at=datetime.now(UTC),
        actual_return_pct=actual_pct,
        actual_direction=result.direction,
        error=None if predicted_pct is None else predicted_pct - actual_pct,
        correct=prediction.signal == result.direction,
    )


def fetch_audit(settings: Settings, prediction_id: str) -> dict[str, Any] | None:
    db = settings.require("database")
    with mongo.client(db) as client:
        coll = access.collection(client[db.mongodb_db], "prediction_audit")
        return coll.find_one({"prediction_id": prediction_id})


def fill_outcome(settings: Settings, prediction_id: str, outcome: Outcome) -> bool:
    """Add the outcome once. False when it was already filled (never an overwrite)."""
    db = settings.require("database")
    with mongo.client(db) as client:
        try:
            mongo_audit.record_outcome(client[db.mongodb_db], prediction_id, outcome)
        except mongo_audit.AuditError:
            return False
    return True


def report_lines(
    prediction: StoredPrediction,
    document: dict[str, Any] | None,
    result: Realised,
    trades: list[tuple],
    *,
    filled: bool = False,
) -> list[str]:
    """The whole trail: the prediction, its reasons, the news it used and the outcome."""
    at = prediction.prediction_time.astimezone(IST)
    lines = [
        f"Audit - {prediction.symbol}, features of {prediction.trade_date},"
        f" {prediction.horizon_days} trading days ahead",
        f"  prediction made at {at:%Y-%m-%d %H:%M} IST by"
        f" {prediction.model_name}-v{prediction.model_version}"
        f" ({prediction.model_status})",
        f"  P(up) {prediction.p_up:.1%}, direction {prediction.signal}, rank"
        f" {prediction.rank} that day"
        + (
            ""
            if prediction.predicted_return is None
            else f", forward return {prediction.predicted_return * 100:+.2f}%"
        ),
        f"  audit id {prediction.audit_id}",
    ]
    if document is None:
        lines.append("  (no audit record found in prediction_audit for this id)")
    else:
        lines += ["", "Why (the model's reasons, not facts about the market):"]
        lines += [f"  - {item['reason_text']}" for item in document.get("shap_top", [])]
        news = document.get("news_events_used") or []
        lines.append("")
        if news:
            lines.append(f"News it used ({len(news)} item(s) available before the prediction):")
            for item in news:
                when = item["published_at"]
                when = when if when.tzinfo else when.replace(tzinfo=UTC)
                lines.append(f"  - {when.astimezone(IST):%Y-%m-%d %H:%M} IST  {item['url']}")
        else:
            lines.append("News it used: none in the week before the prediction.")
    lines.append("")
    if not result.measurable:
        reason = f" ({result.excluded_reason})" if result.excluded_reason else ""
        lines.append(f"Outcome: {PENDING}{reason}.")
    else:
        verdict = "right" if prediction.signal == result.direction else "wrong"
        lines += [
            f"Outcome: the stock went {result.direction}"
            f" {result.fwd_return * 100:+.2f}% over the {prediction.horizon_days} trading days"
            f" (open of the next day to the close of the last).",
            f"  the model said {prediction.signal}: it was {verdict} on the direction.",
        ]
        if document is not None:
            lines.append(
                "  the audit record now carries this outcome."
                if filled
                else "  the audit record already carried this outcome (it is written once)."
            )
    if trades:
        lines += ["", "Paper trades from this prediction (a simulation; no order was placed):"]
        for run_id, entry_date, entry, exit_date, exit_price, qty, net, pct, status in trades:
            if status == "open":
                lines.append(f"  run {run_id}: x{qty} from {entry_date} at {entry:.2f} - open")
            else:
                lines.append(
                    f"  run {run_id}: x{qty} {entry_date} {entry:.2f} ->"
                    f" {exit_date} {exit_price:.2f}, net Rs {net:+,.0f} ({pct:+.2f}%)"
                )
    lines += ["", f"Model status: {prediction.marker}.", NOT_ADVICE, DISCLAIMER]
    return lines


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m market_intel.audit``."""
    parser = argparse.ArgumentParser(
        prog="python -m market_intel.audit",
        description="why a stored stock prediction was made, and how it turned out",
    )
    parser.add_argument("--symbol")
    parser.add_argument("--date", dest="on", type=date_type.fromisoformat)
    parser.add_argument("--horizon", type=int, default=DEFAULT_HORIZON)
    parser.add_argument("--id", dest="prediction_id", help="the audit id of one prediction")
    parser.add_argument(
        "--no-fill", action="store_true", help="read only: do not add the outcome to the audit"
    )
    args = parser.parse_args(argv)
    if not args.symbol and not args.prediction_id:
        parser.error("give --symbol or --id")
    try:
        settings = get_settings()
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 1
    configure_logging(settings, COMPONENT)
    with bound_context(run_id=new_run_id(), component=COMPONENT):
        try:
            with postgres.connect(settings.require("database")) as conn:
                prediction = find(
                    conn,
                    symbol=args.symbol,
                    on=args.on,
                    horizon=args.horizon,
                    prediction_id=args.prediction_id,
                )
                result = realised(conn, prediction)
                trades = paper_trades_for(conn, prediction.audit_id)
            document = fetch_audit(settings, prediction.audit_id)
            filled = False
            if not args.no_fill and document is not None:
                outcome = outcome_for(prediction, result)
                if outcome is not None and document.get("outcome_status") == "pending":
                    filled = fill_outcome(settings, prediction.audit_id, outcome)
                    if filled:
                        document = fetch_audit(settings, prediction.audit_id) or document
            log.info(
                "audit_shown",
                symbol=prediction.symbol,
                trade_date=str(prediction.trade_date),
                outcome_filled=filled,
                measurable=result.measurable,
            )
            print("\n".join(report_lines(prediction, document, result, trades, filled=filled)))
        except (ConfigError, AuditLookupError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
