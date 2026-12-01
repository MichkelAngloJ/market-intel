"""The audit trail of one prediction (S7a).

The audit joins three stores - the prediction in Postgres, the reasons and news in MongoDB,
and the realised label - so what is tested here is the joining and the honesty: a pending
outcome is never dressed up as a result, a wrong call says it was wrong, and the outcome is
written once (the append-only rule itself is enforced by
:mod:`market_intel.mongo.audit` and proved against the real database in the integration
tests).
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from bson import ObjectId

from market_intel import audit as A
from market_intel.disclaimer import DISCLAIMER
from market_intel.predict import CANDIDATE_BEAT_MARKER, CANDIDATE_MARKER

DAY = date(2026, 10, 1)
AT = datetime(2026, 10, 2, 3, 0, tzinfo=UTC)
AUDIT_ID = "11111111-2222-3333-4444-555555555555"


def prediction(signal: str = "up", p_up: float = 0.72, beats: bool = False) -> A.StoredPrediction:
    return A.StoredPrediction(
        instrument_id=11,
        symbol="AAA",
        trade_date=DAY,
        horizon_days=21,
        model_name="lgbm_21d_pooled",
        model_version=2,
        prediction_time=AT,
        p_up=p_up,
        predicted_return=0.015,
        signal=signal,
        rank=3,
        beats_baseline=beats,
        model_status="candidate",
        audit_id=AUDIT_ID,
    )


def document(outcome_status: str = "pending") -> dict:
    return {
        "prediction_id": AUDIT_ID,
        "outcome_status": outcome_status,
        "shap_top": [
            {"feature": "rsi14", "contribution": 0.4, "reason_text": "RSI(14) is 55 (raises it)"},
            {
                "feature": "ret_5d",
                "contribution": -0.2,
                "reason_text": "The stock fell 2% (lowers it)",
            },  # noqa: E501
        ],
        "news_events_used": [
            {
                "news_item_id": ObjectId(),
                "url": "https://example.test/a",
                "published_at": datetime(2026, 10, 1, 9, 0, tzinfo=UTC),
            }
        ],
    }


# --- the realised outcome -------------------------------------------------------------------


def test_an_unfinished_horizon_has_no_outcome():
    assert A.outcome_for(prediction(), A.Realised(None, None, None)) is None


def test_an_excluded_label_has_no_outcome_either():
    result = A.Realised(None, None, "price_event")
    assert not result.measurable
    assert A.outcome_for(prediction(), result) is None


def test_a_right_call_is_recorded_as_right():
    outcome = A.outcome_for(prediction(signal="up"), A.Realised(0.08, True, None))
    assert outcome.correct is True
    assert outcome.actual_direction == "up"
    assert outcome.actual_return_pct == pytest.approx(8.0)


def test_a_wrong_call_is_recorded_as_wrong_not_hidden():
    outcome = A.outcome_for(prediction(signal="up"), A.Realised(-0.05, False, None))
    assert outcome.correct is False
    assert outcome.actual_direction == "down"
    assert outcome.error == pytest.approx(1.5 - (-5.0))  # predicted minus actual, in percent


def test_the_error_is_absent_when_nothing_was_predicted_as_a_return():
    stored = prediction()
    stored = A.StoredPrediction(**{**stored.__dict__, "predicted_return": None})
    assert A.outcome_for(stored, A.Realised(0.08, True, None)).error is None


# --- the report ------------------------------------------------------------------------------


def test_a_pending_outcome_is_reported_as_pending():
    text = "\n".join(A.report_lines(prediction(), document(), A.Realised(None, None, None), []))
    assert A.PENDING in text
    assert "went up" not in text and "went down" not in text


def test_an_excluded_label_says_why_it_is_pending():
    text = "\n".join(
        A.report_lines(prediction(), document(), A.Realised(None, None, "price_event"), [])
    )
    assert "price_event" in text


def test_the_report_shows_the_reasons_and_the_news_it_used():
    text = "\n".join(A.report_lines(prediction(), document(), A.Realised(None, None, None), []))
    assert "RSI(14) is 55 (raises it)" in text
    assert "The stock fell 2% (lowers it)" in text
    assert "https://example.test/a" in text
    assert "News it used (1 item(s)" in text


def test_the_report_says_so_when_no_news_fed_the_prediction():
    doc = {**document(), "news_events_used": []}
    text = "\n".join(A.report_lines(prediction(), doc, A.Realised(None, None, None), []))
    assert "News it used: none" in text


def test_a_filled_outcome_says_right_or_wrong_in_plain_words():
    right = "\n".join(
        A.report_lines(
            prediction(signal="up"), document("filled"), A.Realised(0.08, True, None), []
        )
    )
    assert "it was right on the direction" in right
    wrong = "\n".join(
        A.report_lines(
            prediction(signal="up"), document("filled"), A.Realised(-0.05, False, None), []
        )
    )
    assert "it was wrong on the direction" in wrong


def test_the_report_distinguishes_a_fresh_fill_from_one_already_there():
    args = (prediction(), document("filled"), A.Realised(0.08, True, None), [])
    assert "now carries this outcome" in "\n".join(A.report_lines(*args, filled=True))
    assert "already carried this outcome" in "\n".join(A.report_lines(*args, filled=False))


def test_paper_trades_are_shown_as_a_simulation():
    trades = [(7, DAY, 100.0, date(2026, 11, 1), 110.0, 50, 450.0, 9.0, "closed")]
    text = "\n".join(A.report_lines(prediction(), document(), A.Realised(None, None, None), trades))
    assert "a simulation; no order was placed" in text
    assert "run 7" in text


def test_an_open_paper_trade_claims_no_result():
    trades = [(7, DAY, 100.0, None, None, 50, None, None, "open")]
    text = "\n".join(A.report_lines(prediction(), document(), A.Realised(None, None, None), trades))
    assert "- open" in text


def test_every_audit_carries_the_marker_and_the_disclaimer():
    for beats, marker in ((False, CANDIDATE_MARKER), (True, CANDIDATE_BEAT_MARKER)):
        text = "\n".join(
            A.report_lines(prediction(beats=beats), document(), A.Realised(None, None, None), [])
        )
        assert marker in text
        assert DISCLAIMER in text
        assert A.NOT_ADVICE in text


def test_a_missing_audit_record_is_said_plainly_not_invented():
    text = "\n".join(A.report_lines(prediction(), None, A.Realised(None, None, None), []))
    assert "no audit record found" in text
