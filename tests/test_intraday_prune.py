"""Pruning a concluded universe's intraday candles (S6g).

The set difference and the three refusals are pure, so they are tested directly. The rest runs
against a small in-memory stand-in for the three tables involved, which is enough to show the
two things that matter: a dry run deletes nothing, and a second real run deletes nothing either
because the first one already did the work.
"""

from __future__ import annotations

import copy
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from market_intel import intraday_prune as P

IST_EPOCH = datetime(2022, 1, 3, 3, 45, tzinfo=UTC)


class FakeConn:
    """instruments, universe_members and candles_intraday, in dictionaries.

    Answers only the statements :mod:`market_intel.intraday_prune` actually sends, by looking
    for a distinctive fragment of each. ``transaction()`` snapshots the candles and puts them
    back if the block raises, so a rolled-back probe really does leave no mark.
    """

    def __init__(self, instruments, members, candles):
        self.instruments = dict(instruments)  # id -> (symbol, instrument_key)
        self.members = {u: set(ids) for u, ids in members.items()}
        self.candles = {i: list(rows) for i, rows in candles.items()}  # id -> [(interval, ts)]
        self.deletes = 0

    # -- the query interface -------------------------------------------------------------
    def execute(self, sql, params=None):
        self._rows, self._rowcount = [], -1
        if "DELETE FROM candles_intraday" in sql:
            if "WHERE false" in sql:
                self.deletes += 1
                self._rowcount = 0
            else:
                inst = params[0]
                self._rowcount = len(self.candles.get(inst, []))
                self.candles.pop(inst, None)
                self.deletes += 1
        elif "SELECT DISTINCT i.id" in sql:
            universe, prefix = params[0], params[1].rstrip("%")
            keep = {
                i
                for i, (_, key) in self.instruments.items()
                if i in self.members.get(universe, set()) or key.startswith(prefix)
            }
            self._rows = sorted(((i, self.instruments[i][0]) for i in keep), key=lambda r: r[1])
        elif "JOIN universe_members" in sql:
            ids = self.members.get(params[0], set())
            self._rows = sorted(
                ((i, self.instruments[i][0]) for i in ids if i in self.instruments),
                key=lambda r: r[1],
            )
        elif "count(*), min(ts), max(ts)" in sql:
            stamps = [ts for i in params[0] for _, ts in self.candles.get(i, [])]
            self._rows = [(len(stamps), min(stamps, default=None), max(stamps, default=None))]
        elif "SELECT DISTINCT interval" in sql:
            found = {iv for i in params[0] for iv, _ in self.candles.get(i, [])}
            self._rows = [(iv,) for iv in sorted(found)]
        else:  # pragma: no cover - a statement the module does not send
            raise AssertionError(f"unexpected SQL: {sql}")
        return self

    @property
    def rowcount(self):
        return self._rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    @contextmanager
    def transaction(self):
        saved = copy.deepcopy(self.candles)
        try:
            yield self
        except Exception:
            self.candles = saved
            raise


def conn_with(*, extra_members=(), candles_for=None):
    """Three Nifty 50 stocks, four movers100 stocks (one shared), and two index instruments."""
    instruments = {
        1: ("AAA", "NSE_EQ|AAA"),
        2: ("BBB", "NSE_EQ|BBB"),
        3: ("CCC", "NSE_EQ|CCC"),
        10: ("MMA", "NSE_EQ|MMA"),
        11: ("MMB", "NSE_EQ|MMB"),
        12: ("MMC", "NSE_EQ|MMC"),
        90: ("Nifty 50", "NSE_INDEX|Nifty 50"),
        91: ("India VIX", "NSE_INDEX|India VIX"),
    }
    members = {
        "nifty50": {1, 2, 3},
        "movers100": {3, 10, 11, 12, *extra_members},  # 3 is in both
    }
    ids = candles_for if candles_for is not None else list(instruments)
    candles = {
        i: [("1m", IST_EPOCH + timedelta(minutes=n)) for n in range(5)]
        for i in ids
        if i in instruments
    }
    return FakeConn(instruments, members, candles)


# --- the set difference (pure) ------------------------------------------------------------


def test_set_difference_is_the_members_minus_everything_protected():
    assert P.set_difference([3, 10, 11, 12], [1, 2, 3, 90, 91]) == {10, 11, 12}


def test_set_difference_of_a_fully_shared_universe_is_empty():
    assert P.set_difference([1, 2], [1, 2, 3]) == set()


def test_shared_members_are_never_targets():
    plan = P.build_plan(conn_with(), "movers100")
    assert sorted(i.id for i in plan.targets) == [10, 11, 12]
    assert 3 not in {i.id for i in plan.targets}


def test_index_and_vix_instruments_are_protected_without_belonging_to_a_universe():
    plan = P.build_plan(conn_with(), "movers100")
    protected = {i.id for i in plan.protected}
    assert {90, 91} <= protected
    assert {1, 2, 3} <= protected


# --- the refusals ---------------------------------------------------------------------------


def test_refuses_the_protected_universe_by_name():
    with pytest.raises(P.PruneRefused, match="protected universe"):
        P.check_safe("nifty50", {10}, {1})


def test_refuses_an_empty_target_set():
    with pytest.raises(P.PruneRefused, match="nothing of its own"):
        P.check_safe("movers100", set(), {1, 2})


def test_refuses_when_a_target_is_also_protected():
    with pytest.raises(P.PruneRefused, match="are protected"):
        P.check_safe("movers100", {10, 3}, {1, 2, 3})


def test_refuses_a_name_that_is_not_a_universe_name():
    with pytest.raises(P.PruneRefused, match="not a universe name"):
        P.check_safe("movers100; DROP TABLE", {10}, {1})


def test_refuses_a_universe_nobody_has_heard_of():
    with pytest.raises(P.PruneRefused, match="nothing of its own"):
        P.build_plan(conn_with(), "typo100")


def test_refuses_the_protected_universe_end_to_end():
    with pytest.raises(P.PruneRefused):
        P.run_prune(conn_with(), name="nifty50", dry_run=False)


# --- the plan it reports ----------------------------------------------------------------------


def test_the_plan_counts_only_the_target_rows():
    plan = P.build_plan(conn_with(), "movers100")
    assert plan.rows == 15  # three target instruments, five bars each
    assert plan.intervals == ["1m"]
    assert plan.first == IST_EPOCH
    assert len(plan.protected) == 5  # three nifty50 stocks plus the index and VIX


def test_the_dry_run_report_says_what_stays():
    text = "\n".join(P.run_prune(conn_with(), name="movers100").lines())
    assert "DRY RUN (nothing deleted)" in text
    assert "backtest_runs" in text and "model_versions" in text
    assert "pass --yes" in text


# --- deleting -----------------------------------------------------------------------------


def test_a_dry_run_deletes_nothing():
    conn = conn_with()
    before = copy.deepcopy(conn.candles)
    plan = P.run_prune(conn, name="movers100", dry_run=True)
    assert plan.dry_run and plan.deleted == 0
    assert conn.candles == before
    assert plan.delete_allowed is True  # probed, and rolled back


def test_a_real_run_removes_the_targets_and_leaves_the_protected_alone():
    conn = conn_with()
    plan = P.run_prune(conn, name="movers100", dry_run=False)
    assert plan.deleted == 15 and plan.done == 3
    assert set(conn.candles) == {1, 2, 3, 90, 91}


def test_rerunning_a_finished_prune_deletes_nothing():
    conn = conn_with()
    P.run_prune(conn, name="movers100", dry_run=False)
    again = P.run_prune(conn, name="movers100", dry_run=False)
    assert again.deleted == 0
    assert again.rows == 0
    assert set(conn.candles) == {1, 2, 3, 90, 91}


def test_an_interrupted_prune_resumes_from_what_is_left():
    conn = conn_with()
    seen: list[str] = []

    def stop_after_one(message: str) -> None:
        seen.append(message)
        if len(seen) == 1:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        P.run_prune(conn, name="movers100", dry_run=False, progress=stop_after_one)
    left = set(conn.candles)
    assert len(left) == 7  # one target instrument gone, nothing else touched
    rest = P.run_prune(conn, name="movers100", dry_run=False)
    assert rest.deleted == 10
    assert set(conn.candles) == {1, 2, 3, 90, 91}


def test_the_progress_line_names_the_instrument_and_the_running_total():
    conn = conn_with()
    seen: list[str] = []
    P.run_prune(conn, name="movers100", dry_run=False, progress=seen.append)
    assert len(seen) == 3
    assert seen[0].startswith("1/3 MMA:")
    assert "15 so far" in seen[-1]


def test_a_universe_with_no_stored_candles_still_plans_cleanly():
    conn = conn_with(candles_for=[1, 2, 3, 90, 91])
    plan = P.run_prune(conn, name="movers100", dry_run=False)
    assert plan.rows == 0 and plan.deleted == 0 and plan.done == 3
    assert set(conn.candles) == {1, 2, 3, 90, 91}
