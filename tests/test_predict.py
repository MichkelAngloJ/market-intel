"""Daily stock predictions (S7a).

The rules that must not drift are pure and are tested directly: how a probability becomes a
direction, which model a stock gets, and that the ranking is reproducible. Storing is tested
against small in-memory stand-ins for Postgres and MongoDB, because the one thing that keeps
the audit append-only is that a day already predicted inserts nothing and writes no audit.
"""

from __future__ import annotations

import copy
from contextlib import contextmanager
from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from market_intel import predict as P
from market_intel.disclaimer import DISCLAIMER

DAY = date(2026, 11, 20)
AT = datetime(2026, 11, 23, 3, 0, tzinfo=UTC)  # 08:30 IST the next weekday

POOLED = P.Model("lgbm_21d_pooled", 2, "pooled", None, False, "candidate")
IT = P.Model(
    "lgbm_21d_information_technology", 2, "sector", "Information Technology", False, "candidate"
)
WINNER = P.Model("lgbm_21d_power", 2, "sector", "Power", True, "candidate")
MODELS = {m.name: m for m in (POOLED, IT, WINNER)}


def stock(id_: int, symbol: str, sector: str | None = None) -> P.Stock:
    return P.Stock(id_, symbol, sector, f"INE{id_:09d}")


def make(symbol: str, p_up: float, *, model: P.Model = POOLED, id_: int = 1) -> P.Prediction:
    return P.Prediction(
        stock=stock(id_, symbol, model.sector),
        trade_date=DAY,
        prediction_time=AT,
        horizon_days=21,
        model=model,
        p_up=p_up,
        predicted_return=0.012,
        features={"ret_1d": 0.01, "rsi14": 55.0},
        contributions=[("rsi14", 55.0, 0.4), ("ret_1d", 0.01, -0.2)],
        reasons=[
            "RSI(14) is 55 (raises the model's up-probability)",
            "The stock rose 1% on the last day (lowers the model's up-probability)",
        ],  # fmt: skip
    )


# --- pure rules -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("p_up", "expected"),
    [(0.9, "up"), (0.5001, "up"), (0.5, "hold"), (0.4999, "down"), (0.0, "down")],
)
def test_signal_follows_the_probability(p_up, expected):
    assert P.signal_for(p_up) == expected


def test_confidence_is_the_direction_not_the_up_probability():
    assert make("A", 0.8).confidence == pytest.approx(0.8)
    assert make("A", 0.2).confidence == pytest.approx(0.8)


def test_sector_model_is_preferred_and_pooled_is_the_fallback():
    assert P.choose_model("Information Technology", MODELS, 21) is IT
    assert P.choose_model("Power", MODELS, 21) is WINNER
    assert P.choose_model("Realty", MODELS, 21) is POOLED  # no Realty model was trained
    assert P.choose_model(None, MODELS, 21) is POOLED


def test_a_missing_pooled_model_refuses_rather_than_guesses():
    with pytest.raises(P.PredictError, match="no 21-day model"):
        P.choose_model("Realty", {IT.name: IT}, 21)


def test_ranking_is_highest_probability_first_and_reproducible():
    predictions = [make("CCC", 0.4), make("AAA", 0.9), make("BBB", 0.6)]
    ranked = P.rank_predictions(predictions)
    assert [p.stock.symbol for p in ranked] == ["AAA", "BBB", "CCC"]
    assert [p.rank for p in ranked] == [1, 2, 3]


def test_ties_are_broken_by_symbol_so_two_runs_agree():
    first = P.rank_predictions([make("ZZZ", 0.5), make("AAA", 0.5), make("MMM", 0.5)])
    second = P.rank_predictions([make("MMM", 0.5), make("ZZZ", 0.5), make("AAA", 0.5)])
    names = [p.stock.symbol for p in first]
    assert names == [p.stock.symbol for p in second] == ["AAA", "MMM", "ZZZ"]


def test_the_audit_horizon_is_named_for_the_trading_days():
    assert P.audit_horizon(21) == "1M"
    assert P.audit_horizon(63) == "3M"
    assert P.audit_horizon(126) == "6M"
    with pytest.raises(P.PredictError, match="no audit horizon"):
        P.audit_horizon(7)


def test_the_feature_cutoff_is_the_close_before_the_prediction():
    prediction = make("A", 0.6)
    assert prediction.feature_cutoff < prediction.prediction_time
    assert prediction.feature_cutoff.astimezone(P.IST).date() == DAY


# --- the honesty markers ------------------------------------------------------------------


def test_a_candidate_that_loses_to_the_baseline_says_so():
    assert "does not beat" in make("A", 0.9, model=POOLED).model.marker


def test_even_a_model_that_beat_the_baseline_is_still_only_a_candidate():
    marker = make("A", 0.9, model=WINNER).model.marker
    assert "candidate" in marker and "not active" in marker


def test_the_report_always_carries_a_marker_and_the_disclaimer():
    lines = P.report_lines(
        P.rank_predictions([make("AAA", 0.7), make("BBB", 0.3, model=WINNER, id_=2)]),
        universe="nifty50",
        day=DAY,
        horizon=21,
        inserted=2,
    )
    text = "\n".join(lines)
    assert DISCLAIMER in text
    assert P.NOT_ADVICE in text
    assert P.CANDIDATE_MARKER in text and P.CANDIDATE_BEAT_MARKER in text
    assert "AAA" in text and "BBB" in text


def test_the_report_claims_nothing_when_there_is_nothing_to_report():
    assert P.report_lines([], universe="nifty50", day=DAY, horizon=21, inserted=0) == [
        "No stock had features for this day: nothing was predicted."
    ]


def test_the_report_never_promises_a_profit():
    text = "\n".join(
        P.report_lines(
            P.rank_predictions([make("AAA", 0.95)]),
            universe="nifty50",
            day=DAY,
            horizon=21,
            inserted=1,
        )
    ).lower()
    # "recommendation" is deliberately left out: the disclaimer says it is NOT one.
    for word in ("profit", "guaranteed", "will rise", "sure thing", "target price"):
        assert word not in text


# --- the audit record ----------------------------------------------------------------------


def test_the_audit_record_carries_the_reasons_and_the_model():
    prediction = make("AAA", 0.7, model=IT)
    prediction.audit_id = "11111111-2222-3333-4444-555555555555"
    record = P.audit_record(prediction)
    assert record.prediction_id == prediction.audit_id
    assert record.model.name == IT.name and record.model.version == "2"
    assert record.horizon == "1M"
    assert [item.feature for item in record.shap_top] == ["rsi14", "ret_1d"]
    assert record.shap_top[0].reason_text.startswith("RSI(14) is 55")
    assert record.outcome is None and record.outcome_status == "pending"
    assert record.confidence == pytest.approx(0.7)


def test_news_published_after_the_prediction_is_refused_by_the_audit_guard():
    from bson import ObjectId

    prediction = make("AAA", 0.7)
    prediction.news = [
        {
            "news_item_id": ObjectId(),
            "url": "https://example.test/a",
            "published_at": AT.replace(hour=12),  # after the prediction time
        }
    ]
    # Pydantic wraps the model validator's LeakageError, so the guard shows up as a
    # ValidationError that names the leak. Either way nothing can be stored.
    with pytest.raises(ValidationError, match="leakage"):
        P.audit_record(prediction)


# --- storing ----------------------------------------------------------------------------------


class FakeConn:
    """daily_predictions in a dictionary, with the primary key as the dedupe rule."""

    def __init__(self) -> None:
        self.rows: dict[tuple, tuple] = {}
        self._rowcount = -1

    def execute(self, sql, params=None):
        if "INSERT INTO daily_predictions" in sql:
            key = (params[0], params[1], params[2], params[3])
            self._rowcount = 0 if key in self.rows else 1
            self.rows.setdefault(key, tuple(params))
        elif "SELECT instrument_id, model_name FROM daily_predictions" in sql:
            self._result = [(k[0], k[3]) for k in self.rows if k[1] == params[0]]
            self._rowcount = -1
        else:  # pragma: no cover - a statement the module does not send
            raise AssertionError(f"unexpected SQL: {sql}")
        return self

    @property
    def rowcount(self):
        return self._rowcount

    def fetchall(self):
        return list(self._result)

    @contextmanager
    def transaction(self):
        before = copy.deepcopy(self.rows)
        try:
            yield self
        except Exception:
            self.rows = before
            raise


class FakeAuditDb:
    """Just enough MongoDB for market_intel.mongo.audit.record_prediction."""

    def __init__(self) -> None:
        self.documents: list[dict] = []

    def __getitem__(self, name):
        assert name == "prediction_audit"
        return self

    def insert_one(self, document):
        ids = {d["prediction_id"] for d in self.documents}
        if document["prediction_id"] in ids:  # the unique index
            raise AssertionError("duplicate prediction_id")
        self.documents.append(document)


def test_storing_writes_one_audit_per_inserted_row():
    conn, audit_db = FakeConn(), FakeAuditDb()
    predictions = P.rank_predictions([make("AAA", 0.7, id_=1), make("BBB", 0.4, id_=2)])
    assert P.store(conn, audit_db, predictions) == 2
    assert len(conn.rows) == 2
    assert len(audit_db.documents) == 2
    assert {d["instrument"]["symbol"] for d in audit_db.documents} == {"AAA", "BBB"}


def test_rerunning_a_day_inserts_nothing_and_writes_no_second_audit():
    conn, audit_db = FakeConn(), FakeAuditDb()
    predictions = P.rank_predictions([make("AAA", 0.7, id_=1), make("BBB", 0.4, id_=2)])
    P.store(conn, audit_db, predictions)
    again = P.rank_predictions([make("AAA", 0.7, id_=1), make("BBB", 0.4, id_=2)])
    assert P.store(conn, audit_db, again) == 0
    assert len(conn.rows) == 2 and len(audit_db.documents) == 2


def test_every_stored_row_carries_the_beats_baseline_marker():
    conn, audit_db = FakeConn(), FakeAuditDb()
    ranked = P.rank_predictions([make("AAA", 0.7, model=WINNER, id_=1), make("BBB", 0.4, id_=2)])
    P.store(conn, audit_db, ranked)
    beats = {row[11] for row in conn.rows.values()}
    assert beats == {True, False}  # copied from the registry, never assumed


def test_an_audit_that_cannot_be_written_stores_no_prediction():
    class Refusing(FakeAuditDb):
        def insert_one(self, document):
            raise RuntimeError("MongoDB is down")

    conn = FakeConn()
    with pytest.raises(RuntimeError):
        P.store(conn, Refusing(), P.rank_predictions([make("AAA", 0.7)]))
    assert conn.rows == {}
