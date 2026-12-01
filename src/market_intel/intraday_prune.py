"""Pruning the intraday candles of a concluded universe (sprint S6g; decision 2026-12-01).

Intraday cash equity was tested out on the 107-stock ``movers100`` universe and the answer was
no. The 1-minute candles behind that answer are the single largest thing in Postgres, and they
can be downloaded again from Upstox in about an hour and a half. The evidence cannot:
``backtest_runs``, ``backtest_trades``, ``model_versions``, MLflow, the Parquet files and the
decision log all stay exactly where they are. So the candles are what goes.

``candles_intraday`` is keyed by ``(instrument_id, interval, ts)`` and has no universe column,
so "the movers100 candles" has to be computed: the instruments that the named universe has and
the protected one does not. Two universes share members (one movers100 stock is also in the
Nifty 50), and the index, VIX and sector instruments belong to no universe at all but are used
by every intraday feature build, so both groups are collected into one protected set and the
delete refuses outright if the target set so much as touches it.

The delete is hard to undo, so the command is dry-run unless ``--yes`` is passed, it reports
what it would remove before removing anything, and it works instrument by instrument in its own
explicit transaction (this project's connections are autocommit, so transactions are managed
here). That also makes it resumable: interrupt it and run it again, and it picks up whatever is
left, because the work left to do is simply the rows that are still there.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from market_intel.logging_setup import get_logger

# The universe whose members must survive, whatever else is asked for.
PROTECTED_UNIVERSE = "nifty50"
# Index, VIX and sector instruments: no universe lists them, every intraday feature build needs
# them. Upstox keys them with this prefix, which is what the instrument refresh stores.
INDEX_KEY_PREFIX = "NSE_INDEX|"
UNIVERSE_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")

log = get_logger("market_intel.intraday_prune")


class PruneRefused(Exception):
    """The prune would not be safe, so nothing was done."""


@dataclass(frozen=True)
class Instrument:
    id: int
    symbol: str


# --- the choice (pure) -------------------------------------------------------------------


def set_difference(universe: Iterable[int], protected: Iterable[int]) -> set[int]:
    """The instruments only the named universe uses: its members minus every protected one."""
    return set(universe) - set(protected)


def check_safe(name: str, targets: Iterable[int], protected: Iterable[int]) -> None:
    """Raise :class:`PruneRefused` unless deleting ``targets`` is safe.

    Three ways to be wrong, all of them checked after the set difference rather than instead of
    it: asking for the protected universe by name, computing an empty set (which usually means
    the universe name is a typo, not that there is nothing to do), and a target that is also
    protected (which would mean the difference itself is broken).
    """
    if not UNIVERSE_NAME.fullmatch(name):
        raise PruneRefused(f"{name!r} is not a universe name")
    if name == PROTECTED_UNIVERSE:
        raise PruneRefused(
            f"refusing to prune {PROTECTED_UNIVERSE}: it is the protected universe, and its"
            " candles are what every other intraday result is measured against"
        )
    targets = set(targets)
    if not targets:
        raise PruneRefused(
            f"no instrument belongs to {name!r} and not to {PROTECTED_UNIVERSE}: either the"
            " name is wrong or there is nothing of its own to remove"
        )
    overlap = sorted(targets & set(protected))
    if overlap:
        raise PruneRefused(
            f"refusing to prune: {len(overlap)} target instrument(s) are protected"
            f" ({PROTECTED_UNIVERSE} members or index/VIX/sector instruments):"
            f" ids {overlap[:10]}{' ...' if len(overlap) > 10 else ''}"
        )


# --- the plan ----------------------------------------------------------------------------


@dataclass
class PrunePlan:
    """What a prune would remove, and (after a real run) what it did."""

    name: str
    targets: list[Instrument]
    protected: list[Instrument]
    rows: int
    first: datetime | None
    last: datetime | None
    intervals: list[str] = field(default_factory=list)
    dry_run: bool = True
    delete_allowed: bool | None = None
    deleted: int = 0
    done: int = 0

    def lines(self) -> list[str]:
        prefix = "DRY RUN (nothing deleted): " if self.dry_run else ""
        kept = ", ".join(sorted(i.symbol for i in self.protected)[:6])
        out = [
            f"{prefix}prune {self.name}: {len(self.targets)} instrument(s) belong to it and not"
            f" to {PROTECTED_UNIVERSE}",
            f"  candles_intraday rows to remove: {self.rows:,}"
            f" (interval{'s' if len(self.intervals) != 1 else ''}"
            f" {', '.join(self.intervals) or 'none'})",
            f"  date range: {_day(self.first)} to {_day(self.last)}",
            f"  protected and untouched: {len(self.protected)} instrument(s)"
            f" - {PROTECTED_UNIVERSE} members and index/VIX/sector instruments"
            + (f" ({kept} ...)" if kept else ""),
            "  untouched: universe_members, backtest_runs, backtest_trades, model_versions,"
            " MLflow and the Parquet files",
        ]
        if self.dry_run:
            if self.delete_allowed is not None:
                allowed = "yes" if self.delete_allowed else "NO - this login may not delete"
                out.append(f"  delete permission, tested and rolled back: {allowed}")
            out.append("  nothing was deleted: pass --yes to do it")
        else:
            out.append(
                f"  deleted {self.deleted:,} row(s) from {self.done} instrument(s)."
                " Run VACUUM FULL candles_intraday to give the space back."
            )
        return out


def _day(value: datetime | None) -> str:
    return "-" if value is None else value.date().isoformat()


# --- the database ------------------------------------------------------------------------


def protected_instruments(conn: Any) -> list[Instrument]:
    """Everything the prune must leave alone: the protected universe plus the index group."""
    rows = conn.execute(
        "SELECT DISTINCT i.id, i.symbol FROM instruments i"
        " LEFT JOIN universe_members u"
        "        ON u.instrument_id = i.id AND u.universe = %s"
        " WHERE u.instrument_id IS NOT NULL OR i.instrument_key LIKE %s"
        " ORDER BY 2",
        (PROTECTED_UNIVERSE, INDEX_KEY_PREFIX + "%"),
    ).fetchall()
    return [Instrument(int(r[0]), str(r[1])) for r in rows]


def universe_instruments(conn: Any, name: str) -> list[Instrument]:
    rows = conn.execute(
        "SELECT i.id, i.symbol FROM instruments i"
        " JOIN universe_members u ON u.instrument_id = i.id AND u.universe = %s"
        " ORDER BY i.symbol",
        (name,),
    ).fetchall()
    return [Instrument(int(r[0]), str(r[1])) for r in rows]


def candle_summary(conn: Any, ids: list[int]) -> tuple[int, datetime | None, datetime | None]:
    if not ids:
        return 0, None, None
    row = conn.execute(
        "SELECT count(*), min(ts), max(ts) FROM candles_intraday WHERE instrument_id = ANY(%s)",
        (ids,),
    ).fetchone()
    return int(row[0]), row[1], row[2]


def candle_intervals(conn: Any, ids: list[int]) -> list[str]:
    if not ids:
        return []
    rows = conn.execute(
        "SELECT DISTINCT interval FROM candles_intraday WHERE instrument_id = ANY(%s) ORDER BY 1",
        (ids,),
    ).fetchall()
    return [str(r[0]) for r in rows]


class _Rollback(Exception):
    """Carries a probe transaction back out again; never leaves this module."""


def delete_allowed(conn: Any) -> bool:
    """Does this login may delete from candles_intraday? Tried, not read off the role.

    The probe deletes nothing (``WHERE false``) and is rolled back regardless, so the answer
    costs no rows either way.
    """
    try:
        with conn.transaction():
            conn.execute("DELETE FROM candles_intraday WHERE false")
            raise _Rollback
    except _Rollback:
        return True
    except Exception as exc:  # pragma: no cover - depends on the grant under test
        log.info("prune_delete_probe_failed", error=type(exc).__name__)
        return False


def build_plan(conn: Any, name: str, *, dry_run: bool = True) -> PrunePlan:
    """Work out what would go. Raises :class:`PruneRefused` rather than returning an unsafe plan."""
    protected = protected_instruments(conn)
    members = universe_instruments(conn, name)
    keep = {i.id for i in protected}
    target_ids = set_difference((i.id for i in members), keep)
    check_safe(name, target_ids, keep)
    targets = [i for i in members if i.id in target_ids]
    ids = [i.id for i in targets]
    rows, first, last = candle_summary(conn, ids)
    return PrunePlan(
        name=name,
        targets=targets,
        protected=protected,
        rows=rows,
        first=first,
        last=last,
        intervals=candle_intervals(conn, ids),
        dry_run=dry_run,
    )


def run_prune(
    conn: Any,
    *,
    name: str,
    dry_run: bool = True,
    progress: Callable[[str], None] | None = None,
) -> PrunePlan:
    """Plan the prune and, unless ``dry_run``, carry it out one instrument at a time.

    Each instrument is its own transaction, so an interruption leaves whole instruments done
    and whole instruments untouched - never half a day of one. Re-running then deletes only
    what is still there, which on a finished prune is nothing.
    """
    plan = build_plan(conn, name, dry_run=dry_run)
    if dry_run:
        plan.delete_allowed = delete_allowed(conn)
        return plan
    log.info("prune_started", universe=name, instruments=len(plan.targets), rows=plan.rows)
    for n, target in enumerate(plan.targets, start=1):
        with conn.transaction():
            gone = conn.execute(
                "DELETE FROM candles_intraday WHERE instrument_id = %s", (target.id,)
            ).rowcount
        plan.deleted += max(gone, 0)
        plan.done = n
        if progress is not None:
            progress(
                f"{n}/{len(plan.targets)} {target.symbol}: {max(gone, 0):,} row(s),"
                f" {plan.deleted:,} so far"
            )
    log.info("prune_finished", universe=name, instruments=plan.done, rows=plan.deleted)
    return plan
