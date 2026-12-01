"""Paper trading (S7a): the P&L after costs, the baseline comparison and the sizing.

The whole simulation is pure, so the numbers are checked against a worked example rather than
against the code that produced them: a Rs 1,00,000 slice, 1,000 shares at Rs 100, sold at
Rs 110, with the worst-liquidity slippage. Every charge is the delivery cost model's.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from market_intel import paper as PA
from market_intel.disclaimer import DISCLAIMER
from market_intel.predict import CANDIDATE_BEAT_MARKER, CANDIDATE_MARKER

ENTRY_DATE, EXIT_DATE = date(2026, 11, 23), date(2026, 12, 21)
# The worked example, computed by hand from CostModel's published rates (40 bps slippage,
# the bucket an unknown traded value falls into):
#   buy  on Rs 1,00,000: 20 + 100 + 3.07 + 0.10 + 15 + 4.1526 + 400 slippage  = 542.3226
#   sell on Rs 1,10,000: 20 + 110 + 3.377 + 0.11 + 20 + 7.80786 + 440         = 601.29486
EXPECTED_COSTS = 542.3226 + 601.29486
EXPECTED_NET = 10_000.0 - EXPECTED_COSTS


def candidate(rank: int = 1, symbol: str = "AAA", liquidity: float | None = None) -> PA.Candidate:
    return PA.Candidate(
        instrument_id=rank,
        symbol=symbol,
        rank=rank,
        p_up=0.7,
        audit_id=f"00000000-0000-0000-0000-{rank:012d}",
        beats_baseline=False,
        log_traded_value_20d=liquidity,
    )


def closed_trade(**kwargs) -> PA.Trade:
    defaults = dict(
        entry_date=ENTRY_DATE,
        entry_price=100.0,
        exit_date=EXIT_DATE,
        exit_price=110.0,
        amount=100_000.0,
    )
    return PA.simulate(candidate(), **{**defaults, **kwargs})


# --- sizing against the capital -------------------------------------------------------------


def test_the_capital_is_split_evenly_across_the_positions():
    assert PA.allocate(1_000_000.0, 10) == pytest.approx(100_000.0)
    assert PA.allocate(50_000.0, 4) == pytest.approx(12_500.0)


@pytest.mark.parametrize(("capital", "k"), [(0.0, 5), (-1.0, 5), (100.0, 0)])
def test_an_impossible_allocation_is_refused(capital, k):
    with pytest.raises(PA.PaperError):
        PA.allocate(capital, k)


def test_the_slice_buys_whole_shares_only():
    trade = closed_trade(entry_price=333.0, amount=1_000.0)
    assert trade.quantity == 3  # 1000 / 333, rounded down


def test_a_slice_too_small_for_one_share_is_not_a_trade():
    assert (
        PA.simulate(
            candidate(),
            entry_date=ENTRY_DATE,
            entry_price=5_000.0,
            exit_date=EXIT_DATE,
            exit_price=5_500.0,
            amount=1_000.0,
        )
        is None
    )


# --- the P&L after costs -----------------------------------------------------------------------


def test_the_worked_example_pays_every_charge():
    trade = closed_trade()
    assert trade.quantity == 1_000
    assert trade.slippage_bps == 40.0  # unknown traded value: the worst bucket
    assert trade.gross_profit == pytest.approx(10_000.0)
    assert trade.costs == pytest.approx(EXPECTED_COSTS, abs=0.01)
    assert trade.net_profit == pytest.approx(EXPECTED_NET, abs=0.01)
    assert trade.net_return_pct == pytest.approx(100 * EXPECTED_NET / 100_000.0, abs=0.001)


def test_the_net_result_is_always_worse_than_the_gross_one():
    for exit_price in (80.0, 100.0, 110.0, 140.0):
        trade = closed_trade(exit_price=exit_price)
        assert trade.net_profit < trade.gross_profit


def test_a_small_move_is_eaten_by_the_costs():
    trade = closed_trade(exit_price=100.5)  # +0.5% gross
    assert trade.gross_profit > 0
    assert trade.net_profit < 0  # the charges and slippage are more than the move


def test_a_liquid_stock_pays_less_slippage_than_an_illiquid_one():
    import math

    liquid = closed_trade()  # unknown -> 40 bps
    traded = math.log1p(200 * 10_000_000.0)  # Rs 200 crore a day
    trade = PA.simulate(
        candidate(liquidity=traded),
        entry_date=ENTRY_DATE,
        entry_price=100.0,
        exit_date=EXIT_DATE,
        exit_price=110.0,
        amount=100_000.0,
    )
    assert trade.slippage_bps == 10.0
    assert trade.costs < liquid.costs


def test_an_unfinished_horizon_is_an_open_trade_with_no_profit():
    trade = PA.simulate(
        candidate(),
        entry_date=ENTRY_DATE,
        entry_price=100.0,
        exit_date=None,
        exit_price=None,
        amount=100_000.0,
    )
    assert not trade.closed and trade.status == "open"
    assert trade.net_profit is None and trade.gross_profit is None and trade.exit_price is None


# --- the baseline ---------------------------------------------------------------------------


def test_the_baseline_is_the_equal_weight_mean():
    assert PA.equal_weight_return([1.0, 3.0, 5.0]) == pytest.approx(3.0)
    assert PA.equal_weight_return([]) is None


def test_the_baseline_is_charged_the_same_cost_rate_for_the_fair_reading():
    result = PA.RunResult(
        trade_date=date(2026, 11, 20),
        horizon_days=21,
        universe="nifty50",
        capital=1_000_000.0,
        top_k=1,
        trades=[closed_trade()],
        baseline_return_pct=4.0,
        baseline_members=50,
        markers=[CANDIDATE_MARKER],
    )
    assert result.cost_rate_pct == pytest.approx(100 * EXPECTED_COSTS / 100_000.0, abs=0.001)
    assert result.baseline_after_costs_pct == pytest.approx(4.0 - result.cost_rate_pct, abs=0.001)
    assert result.net_return_pct < result.gross_return_pct


def test_the_exit_is_the_horizons_last_trading_day():
    calendar = [date(2026, 11, 23) + timedelta(days=n) for n in range(10)]
    assert PA.exit_index(calendar, calendar[0], 5) == 4  # open(t+1) .. close(t+5)
    assert PA.exit_index(calendar, calendar[0], 20) is None  # the horizon has not elapsed
    assert PA.exit_index(calendar, date(2020, 1, 1), 5) is None


# --- the report ------------------------------------------------------------------------------


def run_result(trades, baseline=4.0, markers=(CANDIDATE_MARKER,)) -> PA.RunResult:
    return PA.RunResult(
        trade_date=date(2026, 11, 20),
        horizon_days=21,
        universe="nifty50",
        capital=1_000_000.0,
        top_k=len(trades),
        trades=list(trades),
        baseline_return_pct=baseline,
        baseline_members=50,
        markers=list(markers),
    )


def test_the_report_shows_the_baseline_the_costs_and_the_disclaimer():
    text = "\n".join(PA.report_lines(run_result([closed_trade()]), run_id=7))
    assert DISCLAIMER in text
    assert PA.SIMULATION_NOTE in text
    assert CANDIDATE_MARKER in text
    assert "AFTER COSTS" in text
    assert "equal-weight baseline" in text
    assert "charges and slippage" in text
    assert "one window proves nothing" in text


def test_a_run_with_nothing_closed_yet_reports_no_result():
    open_trade = PA.simulate(
        candidate(),
        entry_date=ENTRY_DATE,
        entry_price=100.0,
        exit_date=None,
        exit_price=None,
        amount=100_000.0,
    )
    result = run_result([open_trade], baseline=None)
    text = "\n".join(PA.report_lines(result))
    assert "still open" in text
    assert "no result" in text
    assert DISCLAIMER in text and PA.SIMULATION_NOTE in text


def test_the_marker_is_never_absent_whichever_model_was_used():
    for marker in (CANDIDATE_MARKER, CANDIDATE_BEAT_MARKER):
        text = "\n".join(PA.report_lines(run_result([closed_trade()], markers=(marker,))))
        assert marker in text


def test_the_report_never_calls_a_simulation_an_order():
    text = "\n".join(PA.report_lines(run_result([closed_trade()]))).lower()
    assert "no order was placed" in text
    for word in ("order placed", "executed on the exchange", "broker"):
        assert word not in text.replace("no order was placed", "")
