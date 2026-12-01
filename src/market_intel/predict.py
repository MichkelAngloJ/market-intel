"""Daily stock predictions on the stored candidate models (sprint S7a; decision 2026-12-01).

    uv run python -m market_intel.predict daily [--date D] [--universe nifty50] [--horizon 21]

For every stock in a universe (or the watchlist) with features on the latest trading day on
or before ``D``, this scores P(up over the horizon) with the stock's sector model, falling
back to the pooled one, ranks the stocks by that probability and stores the result twice:

- in Postgres ``daily_predictions`` - the dated, ranked row the dashboard and paper trading
  read;
- in MongoDB ``prediction_audit`` - the append-only record of WHY: every feature value used,
  the SHAP contributions as plain sentences, and the news items that fed the news features.

Honesty rules that are not optional here:

- Every stored row and every printed line carries the model's ``beats_baseline`` marker,
  copied from ``model_versions`` at prediction time. For every daily model today it is false:
  they are candidates that do NOT beat an equal-weight baseline. Nothing is promoted to
  active by this module, and nothing here is a recommendation. The project disclaimer is
  printed with every table.
- The prediction time is 08:30 IST on the next weekday after the trading day (see
  :func:`market_intel.features.prediction_time`), so nothing used is newer than the close of
  the trading day itself. The audit model refuses a record that breaks that.
- Re-running the same day inserts nothing: the primary key is the dedupe rule, and the audit
  is written only for a row that was really inserted, which is what keeps it append-only.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from market_intel.config import ConfigError, Settings, get_settings
from market_intel.db import mongo, postgres
from market_intel.disclaimer import DISCLAIMER
from market_intel.explain import reasons_from_values
from market_intel.feature_spec import FEATURE_VERSION, TRAINING_FEATURES
from market_intel.features import prediction_time
from market_intel.ingestion import ingestion_run
from market_intel.logging_setup import bound_context, configure_logging, get_logger, new_run_id
from market_intel.mongo import access
from market_intel.mongo import audit as mongo_audit
from market_intel.mongo.models import InstrumentRef, ModelRef, NewsUsed, PredictionAudit, ShapItem

COMPONENT = "predict"
JOB = "predict_daily"
DEFAULT_HORIZON = 21
DEFAULT_UNIVERSE = "nifty50"
POOLED = "pooled"
TOP_K = 20
REASONS = 5
IST = ZoneInfo("Asia/Kolkata")
MARKET_CLOSE = time(15, 30)  # the feature cutoff: nothing used is newer than this

# The audit collection's horizon enum speaks in months; the daily models count trading days.
AUDIT_HORIZON: dict[int, str] = {21: "1M", 63: "3M", 126: "6M"}
NEWS_WINDOW_DAYS = 7  # the longest news feature window is 5 prediction windows
MAX_NEWS_PER_PREDICTION = 10
NEWS_KINDS = ("exchange", "company_news")

CANDIDATE_MARKER = "candidate - does not beat the equal-weight baseline"
# Even a model that beat the baseline in walk-forward is still a candidate: only the owner
# promotes one, and nothing in this project has been promoted.
CANDIDATE_BEAT_MARKER = (
    "candidate - beat the equal-weight baseline in walk-forward, but is not active"
)
NOT_ADVICE = "These are model outputs, not advice. No order is ever placed."

log = get_logger("market_intel.predict")


class PredictError(Exception):
    """Nothing could be predicted, and nothing was stored."""


# --- the pieces of one prediction -----------------------------------------------------------


@dataclass(frozen=True)
class Model:
    """One stored model version, as the registry has it."""

    name: str
    version: int
    kind: str  # sector or pooled
    sector: str | None
    beats_baseline: bool
    status: str

    @property
    def marker(self) -> str:
        return CANDIDATE_BEAT_MARKER if self.beats_baseline else CANDIDATE_MARKER

    def path(self, settings: Settings, part: str = "clf") -> Path:
        return settings.data_dir / "models" / f"{self.name}-v{self.version}-{part}.txt"


@dataclass(frozen=True)
class Stock:
    """A universe member, as instruments has it."""

    id: int
    symbol: str
    sector: str | None
    isin: str | None


@dataclass
class Prediction:
    """One stock's prediction, with everything the audit needs."""

    stock: Stock
    trade_date: date
    prediction_time: datetime
    horizon_days: int
    model: Model
    p_up: float
    predicted_return: float | None
    features: dict[str, Any]
    contributions: list[tuple[str, Any, float]]  # feature, value, SHAP contribution
    reasons: list[str]
    news: list[dict[str, Any]] = field(default_factory=list)
    rank: int = 0
    audit_id: str = ""

    @property
    def signal(self) -> str:
        return signal_for(self.p_up)

    @property
    def confidence(self) -> float:
        """How sure the model is of the DIRECTION it named (p_up is recoverable from it)."""
        return max(self.p_up, 1.0 - self.p_up)

    @property
    def feature_cutoff(self) -> datetime:
        """The close of the trading day whose features were used, in UTC."""
        return datetime.combine(self.trade_date, MARKET_CLOSE, tzinfo=IST).astimezone(UTC)

    def line(self) -> str:
        ret = "" if self.predicted_return is None else f"  {self.predicted_return * 100:+6.2f}%"
        return (
            f"{self.rank:>4}  {self.stock.symbol:<14}{self.p_up:>7.1%}  {self.signal:<5}{ret}"
            f"  {self.model.name}-v{self.model.version}"
        )


# --- pure rules -------------------------------------------------------------------------------


def signal_for(p_up: float) -> str:
    """The direction the probability names. Exactly 0.5 is no direction at all."""
    if p_up > 0.5:
        return "up"
    return "down" if p_up < 0.5 else "hold"


def choose_model(sector: str | None, models: dict[str, Model], horizon: int) -> Model:
    """The stock's sector model if one was trained, else the pooled model."""
    from market_intel.models import model_name

    if sector:
        sector_model = models.get(model_name(horizon, sector))
        if sector_model is not None:
            return sector_model
    pooled = models.get(model_name(horizon, None))
    if pooled is None:
        raise PredictError(
            f"no {horizon}-day model in model_versions: train one with"
            f" `python -m market_intel.models train --horizon {horizon}` first"
        )
    return pooled


def rank_predictions(predictions: Sequence[Prediction]) -> list[Prediction]:
    """Highest P(up) first, ties broken by symbol so the ranking is reproducible."""
    ordered = sorted(predictions, key=lambda p: (-p.p_up, p.stock.symbol))
    for n, prediction in enumerate(ordered, start=1):
        prediction.rank = n
    return ordered


def audit_horizon(horizon_days: int) -> str:
    """The audit collection's horizon name for a number of trading days."""
    name = AUDIT_HORIZON.get(horizon_days)
    if name is None:
        known = ", ".join(f"{k} ({v})" for k, v in sorted(AUDIT_HORIZON.items()))
        raise PredictError(f"no audit horizon for {horizon_days} trading days; known: {known}")
    return name


def audit_record(prediction: Prediction) -> PredictionAudit:
    """The append-only audit record for one prediction (the model applies the leakage guard)."""
    return PredictionAudit(
        prediction_id=prediction.audit_id or str(uuid.uuid4()),
        created_at=prediction.prediction_time,
        instrument=InstrumentRef(
            symbol=prediction.stock.symbol,
            isin=prediction.stock.isin,
            instrument_id=prediction.stock.id,
        ),
        model=ModelRef(name=prediction.model.name, version=str(prediction.model.version)),
        horizon=audit_horizon(prediction.horizon_days),
        data_source="upstox",
        features=prediction.features,
        feature_cutoff=prediction.feature_cutoff,
        shap_top=[
            ShapItem(
                feature=feature,
                value=value,
                contribution=contribution,
                reason_text=reason,
            )
            for (feature, value, contribution), reason in zip(
                prediction.contributions, prediction.reasons, strict=True
            )
        ],
        news_events_used=[
            NewsUsed(
                news_item_id=item["news_item_id"],
                url=item["url"],
                published_at=item["published_at"],
            )
            for item in prediction.news
        ],
        signal=prediction.signal,
        predicted_return_pct=(
            None if prediction.predicted_return is None else prediction.predicted_return * 100
        ),
        confidence=prediction.confidence,
    )


# --- reading what is stored --------------------------------------------------------------------


def latest_models(conn: Any, horizon: int) -> dict[str, Model]:
    """The newest non-retired version of every daily model for this horizon, by name."""
    rows = conn.execute(
        "SELECT DISTINCT ON (name) name, version, kind, sector, beats_baseline, status"
        " FROM model_versions WHERE horizon = %s AND kind IN ('sector', 'pooled')"
        " AND status <> 'retired' ORDER BY name, version DESC",
        (horizon,),
    ).fetchall()
    return {r[0]: Model(r[0], r[1], r[2], r[3], bool(r[4]), r[5]) for r in rows}


def universe_stocks(conn: Any, universe: str | None) -> list[Stock]:
    """Active stocks of a universe, or of the owner's watchlist when ``universe`` is None."""
    if universe is None:
        sql = (
            "SELECT i.id, i.symbol, i.sector, i.isin FROM instruments i"
            " JOIN watchlist w ON w.instrument_id = i.id WHERE i.is_active ORDER BY i.symbol"
        )
        rows = conn.execute(sql).fetchall()
    else:
        sql = (
            "SELECT i.id, i.symbol, i.sector, i.isin FROM instruments i"
            " JOIN universe_members u ON u.instrument_id = i.id AND u.universe = %s"
            " WHERE i.is_active ORDER BY i.symbol"
        )
        rows = conn.execute(sql, (universe,)).fetchall()
    return [Stock(*r) for r in rows]


def latest_feature_date(
    conn: Any, ids: Sequence[int], on_or_before: date | None, version: str
) -> date | None:
    """The most recent trading day with features for these stocks, at or before a date."""
    if not ids:
        return None
    sql = "SELECT max(trade_date) FROM features_daily WHERE instrument_id = ANY(%s)"
    params: list[Any] = [list(ids)]
    if version:
        sql += " AND feature_version = %s"
        params.append(version)
    if on_or_before is not None:
        sql += " AND trade_date <= %s"
        params.append(on_or_before)
    return conn.execute(sql, tuple(params)).fetchone()[0]


def feature_frame(conn: Any, ids: Sequence[int], day: date, version: str) -> pd.DataFrame:
    """One row of features per stock for one trading day, indexed by instrument_id."""
    columns = ["instrument_id", *TRAINING_FEATURES]
    rows = conn.execute(
        f"SELECT {', '.join(columns)} FROM features_daily"
        " WHERE instrument_id = ANY(%s) AND trade_date = %s AND feature_version = %s",
        (list(ids), day, version),
    ).fetchall()
    frame = pd.DataFrame(rows, columns=columns)
    return frame.set_index("instrument_id").astype("float64")


def existing_keys(conn: Any, day: date, horizon: int) -> set[tuple[int, str]]:
    """(instrument_id, model name) already predicted for this day and horizon."""
    rows = conn.execute(
        "SELECT instrument_id, model_name FROM daily_predictions"
        " WHERE trade_date = %s AND horizon_days = %s",
        (day, horizon),
    ).fetchall()
    return {(r[0], r[1]) for r in rows}


def news_used(
    settings: Settings, symbols: Iterable[str], cutoff: datetime
) -> dict[str, list[dict[str, Any]]]:
    """The news items that fed the news features, per symbol: the ones that became available
    in the window ending at the prediction time. Never anything published after it."""
    wanted = sorted(set(symbols))
    out: dict[str, list[dict[str, Any]]] = {}
    if not wanted:
        return out
    db = settings.require("database")
    since = cutoff - timedelta(days=NEWS_WINDOW_DAYS)
    with mongo.client(db) as client:
        coll = access.collection(client[db.mongodb_db], "news_items")
        cursor = coll.find(
            {
                "kind": {"$in": list(NEWS_KINDS)},
                "symbols": {"$in": wanted},
                "available_at": {"$gt": since, "$lte": cutoff},
            },
            {"symbols": 1, "url": 1, "published_at": 1, "title": 1, "available_at": 1},
        ).sort("available_at", -1)
        for doc in cursor:
            published = doc["published_at"]
            published = published if published.tzinfo else published.replace(tzinfo=UTC)
            if published > cutoff:  # the audit's leakage guard would refuse it anyway
                continue
            for symbol in doc.get("symbols") or []:
                if symbol in wanted and len(out.setdefault(symbol, [])) < MAX_NEWS_PER_PREDICTION:
                    out[symbol].append(
                        {
                            "news_item_id": doc["_id"],
                            "url": doc["url"],
                            "published_at": published,
                            "title": doc.get("title", ""),
                        }
                    )
    return out


# --- scoring ---------------------------------------------------------------------------------


def load_booster(settings: Settings, model: Model, part: str = "clf") -> Any:
    """The stored LightGBM booster for one model version (saved by ``models train``)."""
    import lightgbm as lgb

    path = model.path(settings, part)
    if not path.exists():
        raise PredictError(
            f"model file missing for {model.name}-v{model.version} ({part}): retrain with"
            " `python -m market_intel.models train` or restore DATA_DIR/models"
        )
    return lgb.Booster(model_file=str(path))


def model_matrix(frame: pd.DataFrame, model: Model, sectors: Sequence[str | None]) -> pd.DataFrame:
    """The input columns the model was trained on: the numeric features, plus the sector as a
    category for the pooled model (the booster keeps its own category order)."""
    X = frame[list(TRAINING_FEATURES)].astype("float64")
    if model.kind == POOLED:
        X = X.assign(sector=pd.Categorical([s or "unknown" for s in sectors]))
    return X


def score(booster: Any, X: pd.DataFrame) -> np.ndarray:
    """P(up) per row."""
    return np.asarray(booster.predict(X), dtype="float64").reshape(len(X))


def contributions(booster: Any, X: pd.DataFrame) -> np.ndarray:
    """SHAP contributions per row and feature (LightGBM's own TreeSHAP; the last column it
    returns is the base value and is dropped)."""
    raw = np.asarray(booster.predict(X, pred_contrib=True), dtype="float64")
    return raw.reshape(len(X), -1)[:, :-1]


def predict_rows(
    settings: Settings,
    stocks: Sequence[Stock],
    frame: pd.DataFrame,
    models: dict[str, Model],
    *,
    day: date,
    horizon: int,
    at: datetime,
    reasons: int = REASONS,
    load: Any = None,
) -> list[Prediction]:
    """Score every stock that has features, one model at a time."""
    load = load or load_booster
    by_id = {s.id: s for s in stocks}
    chosen = {s.id: choose_model(s.sector, models, horizon) for s in stocks if s.id in frame.index}
    out: list[Prediction] = []
    for name in sorted({m.name for m in chosen.values()}):
        model = next(m for m in chosen.values() if m.name == name)
        ids = [i for i, m in chosen.items() if m.name == name]
        rows = frame.loc[ids]
        X = model_matrix(rows, model, [by_id[i].sector for i in ids])
        clf = load(settings, model, "clf")
        probabilities = score(clf, X)
        shap = contributions(clf, X)
        returns: np.ndarray | None = None
        if model.path(settings, "reg").exists():
            returns = score(load(settings, model, "reg"), X)
        for n, instrument_id in enumerate(ids):
            row = X.iloc[n]
            order = np.argsort(-np.abs(shap[n]))[:reasons]
            out.append(
                Prediction(
                    stock=by_id[instrument_id],
                    trade_date=day,
                    prediction_time=at,
                    horizon_days=horizon,
                    model=model,
                    p_up=float(probabilities[n]),
                    predicted_return=None if returns is None else float(returns[n]),
                    features={k: _plain(v) for k, v in rows.loc[instrument_id].items()},
                    contributions=[
                        (str(row.index[i]), _plain(row.iloc[i]), float(shap[n][i])) for i in order
                    ],
                    reasons=reasons_from_values(row, shap[n], reasons),
                )
            )
    return out


def _plain(value: Any) -> Any:
    """A JSON- and BSON-safe copy of a feature value (NaN becomes None)."""
    if value is None:
        return None
    if isinstance(value, float | np.floating):
        number = float(value)
        return None if number != number else number
    if isinstance(value, int | np.integer):
        return int(value)
    if isinstance(value, bool | np.bool_):
        return bool(value)
    return str(value)


# --- storing ------------------------------------------------------------------------------------


INSERT = """
INSERT INTO daily_predictions (instrument_id, trade_date, horizon_days, model_name,
    model_version, prediction_time, feature_version, p_up, predicted_return, signal, rank,
    beats_baseline, model_status, audit_id)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (instrument_id, trade_date, horizon_days, model_name) DO NOTHING
"""


def store(
    conn: Any,
    audit_db: Any,
    predictions: Sequence[Prediction],
    *,
    version: str = FEATURE_VERSION,
) -> int:
    """Insert the predictions and their audits. A row that is already there is left alone and
    writes no audit, so re-running a day changes nothing. Returns the rows inserted."""
    inserted = 0
    for prediction in predictions:
        prediction.audit_id = prediction.audit_id or str(uuid.uuid4())
        record = audit_record(prediction)  # applies the leakage guard before anything is stored
        with conn.transaction():
            rows = conn.execute(
                INSERT,
                (
                    prediction.stock.id,
                    prediction.trade_date,
                    prediction.horizon_days,
                    prediction.model.name,
                    prediction.model.version,
                    prediction.prediction_time,
                    version,
                    prediction.p_up,
                    prediction.predicted_return,
                    prediction.signal,
                    prediction.rank,
                    prediction.model.beats_baseline,
                    prediction.model.status,
                    prediction.audit_id,
                ),
            ).rowcount
            if rows:
                mongo_audit.record_prediction(audit_db, record)
                inserted += 1
    return inserted


# --- output ---------------------------------------------------------------------------------


def report_lines(
    predictions: Sequence[Prediction],
    *,
    universe: str,
    day: date,
    horizon: int,
    inserted: int,
    top: int = TOP_K,
    reasons_for: int = 3,
) -> list[str]:
    """The ranked table, the candidate marker and the disclaimer. Never a profit claim."""
    if not predictions:
        return ["No stock had features for this day: nothing was predicted."]
    at = predictions[0].prediction_time.astimezone(IST)
    markers = sorted({p.model.marker for p in predictions})
    lines = [
        f"Daily predictions - {universe}, features of {day}, {horizon} trading days ahead",
        f"  prediction time {at:%Y-%m-%d %H:%M} IST; {len(predictions)} stock(s) scored;"
        f" {inserted} stored (a day already predicted is left unchanged)",
        "",
        "  rank  symbol          P(up)  dir   fwd ret  model",
    ]
    lines += [p.line() for p in predictions[:top]]
    if len(predictions) > top:
        lines.append(f"  ... {len(predictions) - top} more")
    lines += ["", "Why the top of the list (the model's reasons, not facts about the market):"]
    for prediction in predictions[:reasons_for]:
        lines.append(f"  {prediction.stock.symbol}:")
        lines += [f"    - {reason}" for reason in prediction.reasons]
        if prediction.news:
            lines.append(f"    news it used: {len(prediction.news)} item(s) in the last week")
    lines += ["", *[f"Model status: {marker}." for marker in markers], NOT_ADVICE, DISCLAIMER]
    return lines


# --- command ----------------------------------------------------------------------------------


def run_daily(
    settings: Settings,
    conn: Any,
    *,
    universe: str | None,
    on: date | None,
    horizon: int,
    version: str = FEATURE_VERSION,
    with_news: bool = True,
) -> tuple[list[Prediction], int, date]:
    """Score, rank and store one day of predictions. Returns (ranked, inserted, trade_date)."""
    stocks = universe_stocks(conn, universe)
    if not stocks:
        where = "the watchlist" if universe is None else f"universe {universe!r}"
        raise PredictError(f"no active stock in {where}")
    models = latest_models(conn, horizon)
    if not models:
        raise PredictError(
            f"no {horizon}-day model in model_versions: train one with"
            f" `python -m market_intel.models train --horizon {horizon}` first"
        )
    ids = [s.id for s in stocks]
    day = latest_feature_date(conn, ids, on, version)
    if day is None:
        raise PredictError(
            "no features for these stocks"
            + (f" on or before {on}" if on else "")
            + f" at version {version}: run `python -m market_intel.features build` first"
        )
    frame = feature_frame(conn, ids, day, version)
    if frame.empty:
        raise PredictError(f"no feature rows for {day}")
    at = prediction_time(day)
    predictions = predict_rows(settings, stocks, frame, models, day=day, horizon=horizon, at=at)
    ranked = rank_predictions(predictions)
    if with_news:
        by_symbol = news_used(settings, (p.stock.symbol for p in ranked), at)
        for prediction in ranked:
            prediction.news = by_symbol.get(prediction.stock.symbol, [])
    already = existing_keys(conn, day, horizon)
    fresh = [p for p in ranked if (p.stock.id, p.model.name) not in already]
    db = settings.require("database")
    inserted = 0
    if fresh:
        with mongo.client(db) as client:
            inserted = store(conn, client[db.mongodb_db], fresh, version=version)
    log.info(
        "predicted",
        universe=universe or "watchlist",
        trade_date=str(day),
        horizon=horizon,
        scored=len(ranked),
        stored=inserted,
        beats_baseline=any(p.model.beats_baseline for p in ranked),
    )
    return ranked, inserted, day


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m market_intel.predict``."""
    parser = argparse.ArgumentParser(prog="python -m market_intel.predict")
    sub = parser.add_subparsers(dest="command", required=True)
    daily = sub.add_parser("daily", help="score and store one day of stock predictions")
    daily.add_argument(
        "--date", dest="on", type=date.fromisoformat, help="the latest trading day to use"
    )
    group = daily.add_mutually_exclusive_group()
    group.add_argument("--universe", default=DEFAULT_UNIVERSE)
    group.add_argument(
        "--watchlist", action="store_true", help="predict the owner's watchlist instead"
    )
    daily.add_argument("--horizon", type=int, default=DEFAULT_HORIZON)
    daily.add_argument("--version", default=FEATURE_VERSION)
    daily.add_argument("--top", type=int, default=TOP_K, help="rows to print (all are stored)")
    daily.add_argument("--no-news", action="store_true", help="skip the news lookup in MongoDB")
    args = parser.parse_args(argv)
    try:
        settings = get_settings()
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 1
    configure_logging(settings, COMPONENT)
    universe = None if args.watchlist else args.universe
    with bound_context(run_id=new_run_id(), component=COMPONENT):
        try:
            with postgres.connect(settings.require("database")) as conn:
                params = {
                    "universe": universe or "watchlist",
                    "date": args.on and args.on.isoformat(),
                    "horizon": args.horizon,
                }
                with ingestion_run(settings, JOB, source="features_daily", params=params) as run:
                    ranked, inserted, day = run_daily(
                        settings,
                        conn,
                        universe=universe,
                        on=args.on,
                        horizon=args.horizon,
                        version=args.version,
                        with_news=not args.no_news,
                    )
                    run.add_rows(inserted)
                print(
                    "\n".join(
                        report_lines(
                            ranked,
                            universe=universe or "watchlist",
                            day=day,
                            horizon=args.horizon,
                            inserted=inserted,
                            top=args.top,
                        )
                    )
                )
        except (ConfigError, PredictError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
