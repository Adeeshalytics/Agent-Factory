"""The trail from raw files to the table of payments."""

from context_store.load import _trail


def test_history_and_live_payments_are_loaded_by_different_jobs() -> None:
    history, history_from, made = _trail("transactions/history/20260101T000000.jsonl")
    live, live_from, made_too = _trail("transactions/live/000000000000-000000000001-ab.jsonl")

    assert (history, live) == ("check_transactions_history", "check_transactions_live")
    assert history_from == {
        "raw/transactions/history": "transactions/history/20260101T000000.jsonl"
    }
    assert list(live_from) == ["raw/transactions/live"]
    assert made == made_too
