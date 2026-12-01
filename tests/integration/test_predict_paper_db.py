"""S7a against the real databases: the daily_predictions and paper_* tables as the app login,
and the prediction -> reasons -> outcome join the audit command makes.

Postgres work happens in ONE transaction that is rolled back, so nothing survives the test.
The MongoDB audit cannot be rolled back (it is append-only and the app login has no delete
right), so the audit part uses the SETUP login to clean up, exactly as the existing
append-only tests do. Runs in CI compose-smoke (RUN_INTEGRATION=1).
"""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from market_intel import audit as A
from market_intel import paper as PA
from market_intel import predict as P
from market_intel.config import get_settings
from market_intel.db import postgres
from market_intel.mongo import audit as mongo_audit

pytestmark = pytest.mark.integration

DAY = date(2021, 5, 3)  # before any real feature row
AT = datetime(2021, 5, 4, 3, 0, tzinfo=UTC)
AUDIT_ID = "77777777-7777-4777-8777-777777777777"


@pytest.fixture
def conn() -> Iterator[psycopg.Connection]:
    with (
        postgres.connect(get_settings().require("database")) as c,
        c.transaction(force_rollback=True),
    ):
        yield c


@pytest.fixture
def app_db() -> Iterator[object]:
    from market_intel.db import mongo

    db = get_settings().require("database")
    with mongo.client(db) as client:
        yield client[db.mongodb_db]


def make_instrument(conn, symbol: str) -> int:
    return conn.execute(
        "INSERT INTO instruments (segment, symbol, instrument_key, is_active, sector)"
        " VALUES ('EQ', %s, %s, true, 'Power') RETURNING id",
        (symbol, f"NSE_EQ|{symbol}"),
    ).fetchone()[0]


def add_candles(conn, inst: int, days: int, first: date = DAY) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO candles_daily (instrument_id, trade_date, open, high, low, close,"
            " volume, oi, price_basis, source)"
            " VALUES (%s, %s, 100, 110, 90, %s, 1000, 0, 'raw', 'upstox')",
            [(inst, first + timedelta(days=n), 100 + n) for n in range(days)],
        )


def insert_prediction(conn, inst: int, *, rank: int = 1, p_up: float = 0.7, audit_id=AUDIT_ID):
    conn.execute(
        P.INSERT,
        (inst, DAY, 21, "lgbm_21d_pooled", 2, AT, "v1", p_up, 0.015, "up", rank, False,
         "candidate", audit_id),
    )  # fmt: skip


# --- the Postgres side ----------------------------------------------------------------------


def test_the_app_login_can_store_and_read_a_prediction(conn):
    inst = make_instrument(conn, "ZZPRED1")
    insert_prediction(conn, inst)
    stored = A.find(conn, symbol="ZZPRED1", horizon=21)
    assert stored.instrument_id == inst
    assert stored.audit_id == AUDIT_ID
    assert stored.beats_baseline is False
    assert stored.marker == P.CANDIDATE_MARKER


def test_a_second_prediction_for_the_same_day_inserts_nothing(conn):
    inst = make_instrument(conn, "ZZPRED2")
    insert_prediction(conn, inst)
    again = (inst, DAY, 21, "lgbm_21d_pooled", 2, AT, "v1", 0.9, 0.02, "up", 1, False,
             "candidate", AUDIT_ID)  # fmt: skip
    assert conn.execute(P.INSERT, again).rowcount == 0
    row = conn.execute(
        "SELECT p_up FROM daily_predictions WHERE instrument_id = %s", (inst,)
    ).fetchone()
    assert float(row[0]) == pytest.approx(0.7)  # the first one is left alone


def test_a_probability_outside_zero_to_one_is_refused(conn):
    inst = make_instrument(conn, "ZZPRED3")
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute(P.INSERT, (inst, DAY, 21, "m", 1, AT, "v1", 1.4, None, "up", 1, False,
                                "candidate", AUDIT_ID))  # fmt: skip


def test_an_unknown_signal_is_refused(conn):
    inst = make_instrument(conn, "ZZPRED4")
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute(P.INSERT, (inst, DAY, 21, "m", 1, AT, "v1", 0.6, None, "sideways", 1,
                                False, "candidate", AUDIT_ID))  # fmt: skip


def test_the_existing_keys_query_finds_what_was_stored(conn):
    inst = make_instrument(conn, "ZZPRED5")
    assert P.existing_keys(conn, DAY, 21) == set()
    insert_prediction(conn, inst)
    assert (inst, "lgbm_21d_pooled") in P.existing_keys(conn, DAY, 21)


# --- the paper tables -------------------------------------------------------------------------


def paper_result(inst: int, symbol: str, closed: bool) -> PA.RunResult:
    candidate = PA.Candidate(inst, symbol, 1, 0.7, AUDIT_ID, False, None)
    trade = PA.simulate(
        candidate,
        entry_date=DAY + timedelta(days=1),
        entry_price=100.0,
        exit_date=DAY + timedelta(days=21) if closed else None,
        exit_price=110.0 if closed else None,
        amount=100_000.0,
    )
    return PA.RunResult(
        trade_date=DAY,
        horizon_days=21,
        universe="nifty50",
        capital=1_000_000.0,
        top_k=1,
        trades=[trade],
        baseline_return_pct=3.0 if closed else None,
        baseline_members=50,
        markers=[P.CANDIDATE_MARKER],
    )


def test_a_closed_paper_run_is_stored_with_its_trade(conn):
    inst = make_instrument(conn, "ZZPAPER1")
    run_id = PA.store(conn, paper_result(inst, "ZZPAPER1", closed=True))
    row = conn.execute(
        "SELECT trades, open_trades, net_profit, baseline_return_pct FROM paper_runs WHERE id = %s",
        (run_id,),
    ).fetchone()
    assert row[0] == 1 and row[1] == 0
    assert float(row[2]) < 10_000  # the gross move, minus every charge
    assert float(row[3]) == pytest.approx(3.0)
    trade = conn.execute(
        "SELECT status, quantity, audit_id FROM paper_trades WHERE run_id = %s", (run_id,)
    ).fetchone()
    assert trade == ("closed", 1000, AUDIT_ID)


def test_an_open_paper_trade_is_stored_without_an_exit(conn):
    inst = make_instrument(conn, "ZZPAPER2")
    run_id = PA.store(conn, paper_result(inst, "ZZPAPER2", closed=False))
    row = conn.execute(
        "SELECT status, exit_date, exit_price, net_profit FROM paper_trades WHERE run_id = %s",
        (run_id,),
    ).fetchone()
    assert row == ("open", None, None, None)
    assert (
        conn.execute("SELECT open_trades FROM paper_runs WHERE id = %s", (run_id,)).fetchone()[0]
        == 1
    )


def test_an_open_trade_with_an_exit_price_is_refused_by_the_database(conn):
    """The check constraint, not the code, is what makes 'open means no result' true."""
    inst = make_instrument(conn, "ZZPAPER3")
    run_id = PA.store(conn, paper_result(inst, "ZZPAPER3", closed=False))
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute("UPDATE paper_trades SET exit_price = 110 WHERE run_id = %s", (run_id,))


def test_the_same_stock_cannot_be_held_twice_in_one_run(conn):
    inst = make_instrument(conn, "ZZPAPER4")
    result = paper_result(inst, "ZZPAPER4", closed=True)
    result.trades = [result.trades[0], result.trades[0]]
    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        PA.store(conn, result)


def test_deleting_a_run_takes_its_trades_with_it(conn):
    inst = make_instrument(conn, "ZZPAPER5")
    run_id = PA.store(conn, paper_result(inst, "ZZPAPER5", closed=True))
    conn.execute("DELETE FROM paper_runs WHERE id = %s", (run_id,))
    assert (
        conn.execute("SELECT count(*) FROM paper_trades WHERE run_id = %s", (run_id,)).fetchone()[0]
        == 0
    )


# --- the whole trail: prediction -> reasons -> outcome ----------------------------------------


def test_the_audit_joins_the_prediction_its_reasons_and_its_outcome(conn, app_db, setup_db):
    """The end-to-end join the `audit` command makes, against both real databases."""
    inst = make_instrument(conn, "ZZAUDIT1")
    audit_id = "88888888-8888-4888-8888-888888888888"
    insert_prediction(conn, inst, audit_id=audit_id)
    conn.execute(
        "INSERT INTO labels_daily (instrument_id, trade_date, horizon_days, fwd_return, up)"
        " VALUES (%s, %s, 21, 0.08, true)",
        (inst, DAY),
    )
    prediction = P.Prediction(
        stock=P.Stock(inst, "ZZAUDIT1", "Power", None),
        trade_date=DAY,
        prediction_time=AT,
        horizon_days=21,
        model=P.Model("lgbm_21d_pooled", 2, "pooled", None, False, "candidate"),
        p_up=0.7,
        predicted_return=0.015,
        features={"rsi14": 55.0},
        contributions=[("rsi14", 55.0, 0.4)],
        reasons=["RSI(14) is 55 (raises the model's up-probability)"],
        audit_id=audit_id,
    )
    try:
        mongo_audit.record_prediction(app_db, P.audit_record(prediction))
        stored = A.find(conn, symbol="ZZAUDIT1", horizon=21)
        result = A.realised(conn, stored)
        assert result.measurable and result.direction == "up"
        outcome = A.outcome_for(stored, result)
        assert outcome.correct is True
        mongo_audit.record_outcome(app_db, audit_id, outcome)
        document = app_db.prediction_audit.find_one({"prediction_id": audit_id})
        assert document["outcome_status"] == "filled"
        assert document["outcome"]["actual_return_pct"] == pytest.approx(8.0)
        text = "\n".join(A.report_lines(stored, document, result, [], filled=True))
        assert "RSI(14) is 55" in text
        assert "it was right on the direction" in text
        assert P.CANDIDATE_MARKER in text
        # Append-only: a second outcome is refused, and the first one stands.
        with pytest.raises(mongo_audit.AuditError):
            mongo_audit.record_outcome(app_db, audit_id, outcome)
    finally:
        setup_db.prediction_audit.delete_one({"prediction_id": audit_id})
