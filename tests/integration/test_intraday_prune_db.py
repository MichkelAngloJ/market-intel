"""S6g as the app login: pruning a universe's intraday candles against the real schema, in ONE
transaction that is rolled back. The fakes join the REAL protected universe for the duration, so
the protection being tested is the one the command actually uses - not a stand-in for it.
Runs in CI compose-smoke (RUN_INTEGRATION=1)."""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from market_intel import intraday_prune as P
from market_intel.config import get_settings
from market_intel.db import postgres

pytestmark = pytest.mark.integration

UNIVERSE = "zz_prune_test"
START = datetime(2021, 6, 1, 3, 45, tzinfo=UTC)  # before any real 1-minute data


@pytest.fixture
def conn() -> Iterator[psycopg.Connection]:
    with postgres.connect(get_settings().require("database")) as c:
        with c.transaction(force_rollback=True):
            yield c


def make_instrument(conn, symbol: str, key: str) -> int:
    return conn.execute(
        "INSERT INTO instruments (segment, symbol, instrument_key, is_active)"
        " VALUES (%s, %s, %s, true) RETURNING id",
        ("INDEX" if key.startswith(P.INDEX_KEY_PREFIX) else "EQ", symbol, key),
    ).fetchone()[0]


def add_candles(conn, inst: int, bars: int) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO candles_intraday (instrument_id, interval, ts, open, high, low, close,"
            " volume, oi, price_basis, source)"
            " VALUES (%s, '1m', %s, 100, 101, 99, 100, 10, 0, 'raw', 'upstox')",
            [(inst, START + timedelta(minutes=n)) for n in range(bars)],
        )


def join(conn, universe: str, inst: int) -> None:
    conn.execute(
        "INSERT INTO universe_members (universe, instrument_id, as_of) VALUES (%s, %s, %s)",
        (universe, inst, date(2021, 6, 1)),
    )


@pytest.fixture
def fakes(conn) -> dict[str, int]:
    """Two stocks only the test universe has, one it shares with the protected universe, and
    one index instrument that belongs to no universe at all."""
    ids = {
        "own_a": make_instrument(conn, "ZZPA", "NSE_EQ|ZZPRUNEA"),
        "own_b": make_instrument(conn, "ZZPB", "NSE_EQ|ZZPRUNEB"),
        "shared": make_instrument(conn, "ZZPS", "NSE_EQ|ZZPRUNES"),
        "index": make_instrument(conn, "ZZ Prune Index", "NSE_INDEX|ZZ Prune Index"),
    }
    for inst in ids.values():
        add_candles(conn, inst, 20)
    for key in ("own_a", "own_b", "shared"):
        join(conn, UNIVERSE, ids[key])
    join(conn, P.PROTECTED_UNIVERSE, ids["shared"])
    return ids


def rows_for(conn, inst: int) -> int:
    return conn.execute(
        "SELECT count(*) FROM candles_intraday WHERE instrument_id = %s", (inst,)
    ).fetchone()[0]


def test_the_plan_takes_the_set_difference_against_the_real_protected_universe(conn, fakes):
    plan = P.build_plan(conn, UNIVERSE)
    targets = {i.id for i in plan.targets}
    assert targets == {fakes["own_a"], fakes["own_b"]}
    assert fakes["shared"] not in targets
    assert plan.rows == 40
    assert plan.intervals == ["1m"]


def test_the_real_protected_set_holds_the_nifty50_and_the_index_instruments(conn, fakes):
    protected = {i.id for i in P.protected_instruments(conn)}
    assert fakes["shared"] in protected
    assert fakes["index"] in protected
    assert fakes["own_a"] not in protected


def test_a_dry_run_against_the_real_schema_deletes_nothing(conn, fakes):
    plan = P.run_prune(conn, name=UNIVERSE, dry_run=True)
    assert plan.dry_run and plan.deleted == 0
    assert plan.delete_allowed is True  # the app login may delete; probed, then rolled back
    assert all(rows_for(conn, i) == 20 for i in fakes.values())


def test_a_real_run_removes_only_the_targets(conn, fakes):
    plan = P.run_prune(conn, name=UNIVERSE, dry_run=False)
    assert plan.deleted == 40 and plan.done == 2
    assert rows_for(conn, fakes["own_a"]) == 0
    assert rows_for(conn, fakes["own_b"]) == 0
    assert rows_for(conn, fakes["shared"]) == 20
    assert rows_for(conn, fakes["index"]) == 20


def test_the_membership_rows_survive_the_prune(conn, fakes):
    P.run_prune(conn, name=UNIVERSE, dry_run=False)
    kept = conn.execute(
        "SELECT count(*) FROM universe_members WHERE universe = %s", (UNIVERSE,)
    ).fetchone()[0]
    assert kept == 3


def test_a_second_real_run_deletes_nothing(conn, fakes):
    P.run_prune(conn, name=UNIVERSE, dry_run=False)
    again = P.run_prune(conn, name=UNIVERSE, dry_run=False)
    assert again.deleted == 0 and again.rows == 0


def test_it_refuses_to_prune_the_protected_universe(conn, fakes):
    with pytest.raises(P.PruneRefused, match="protected universe"):
        P.run_prune(conn, name=P.PROTECTED_UNIVERSE, dry_run=False)
