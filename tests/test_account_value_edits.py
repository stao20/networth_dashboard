"""Account value table edits must save without a second script rerun."""

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from utils.db import SupabaseHandler
from utils.tracker_balances import (
    account_value_rows_match,
    apply_account_value_edits,
    reuse_account_value_editor_snapshot,
)

TRACKER = Path(__file__).resolve().parents[1] / "src" / "pages" / "networth_tracker.py"


def _source_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "date": date(2026, 12, 15),
                "value": 1100.00,
                "account_name": "Wallet",
                "category_name": "Cash",
            },
            {
                "date": date(2026, 12, 15),
                "value": 5200.00,
                "account_name": "ISA",
                "category_name": "Investments",
            },
        ]
    )


def test_apply_account_value_edits_writes_changed_cells_by_row_position():
    db = MagicMock()
    source = _source_frame()

    updated = apply_account_value_edits(
        source,
        {"0": {"value": 1234.56}, "1": {"value": "9999"}},
        user_id="user-a",
        db_handler=db,
    )

    assert updated == 2
    db.update_account_value.assert_any_call(
        account_name="Wallet",
        date="2026-12-15",
        value=1234.56,
        user_id="user-a",
    )
    db.update_account_value.assert_any_call(
        account_name="ISA",
        date="2026-12-15",
        value=9999.0,
        user_id="user-a",
    )


def test_apply_account_value_edits_skips_unchanged_and_non_value_cells():
    db = MagicMock()
    source = _source_frame()

    updated = apply_account_value_edits(
        source,
        {
            0: {"value": 1100.00},
            1: {"account_name": "ISA"},
        },
        user_id="user-a",
        db_handler=db,
    )

    assert updated == 0
    db.update_account_value.assert_not_called()


def test_apply_account_value_edits_uses_row_position_when_index_has_gaps():
    db = MagicMock()
    source = _source_frame()
    source.index = [2, 5]

    updated = apply_account_value_edits(
        source,
        {1: {"value": 5300}},
        user_id="user-a",
        db_handler=db,
    )

    assert updated == 1
    db.update_account_value.assert_called_once_with(
        account_name="ISA",
        date="2026-12-15",
        value=5300.0,
        user_id="user-a",
    )


def test_apply_account_value_edits_rejects_invalid_value():
    db = MagicMock()
    with pytest.raises(ValueError, match="Invalid account value"):
        apply_account_value_edits(
            _source_frame(),
            {0: {"value": "not-a-number"}},
            user_id="user-a",
            db_handler=db,
        )
    db.update_account_value.assert_not_called()


def test_account_value_rows_match_ignores_balance_changes_and_row_order():
    original = _source_frame()
    updated = original.copy()
    updated.loc[0, "value"] = 1234.56
    reordered = original.iloc[::-1].reset_index(drop=True)

    assert account_value_rows_match(original, updated)
    assert account_value_rows_match(original, reordered)
    assert not account_value_rows_match(original, original.iloc[:1])


def test_editor_snapshot_refreshes_from_database_after_unmount():
    base = _source_frame()
    saved = base.copy()
    saved.loc[0, "value"] = 1234.56
    fresh = saved.copy()

    assert reuse_account_value_editor_snapshot(
        base, saved, fresh, editor_mounted=True
    )
    assert not reuse_account_value_editor_snapshot(
        base, saved, fresh, editor_mounted=False
    )


def test_load_account_data_sorts_same_date_rows(fake_supabase, mocker):
    mocker.patch.object(SupabaseHandler, "__init__", lambda self: None)
    handler = SupabaseHandler()
    handler.supabase = fake_supabase
    fake_supabase.set_table(
        "account_values",
        [
            {
                "account_id": "acc-wallet",
                "date": "2026-12-15",
                "value": 1100,
                "accounts": {
                    "id": "acc-wallet",
                    "name": "Wallet",
                    "categories": {"id": "cat-cash", "name": "Cash"},
                },
            },
            {
                "account_id": "acc-isa",
                "date": "2026-12-15",
                "value": 5200,
                "accounts": {
                    "id": "acc-isa",
                    "name": "ISA",
                    "categories": {"id": "cat-invest", "name": "Investments"},
                },
            },
        ],
    )

    loaded = handler.load_account_data("user-a")

    assert list(loaded["account_name"]) == ["ISA", "Wallet"]
    assert list(loaded["date"].astype(str)) == ["2026-12-15", "2026-12-15"]


def test_account_values_editor_saves_in_callback_without_extra_rerun():
    source = TRACKER.read_text()
    start = source.index('st.subheader("Account Value Records")')
    end = source.index("# Analytics Tab")
    block = source[start:end]

    assert "account_values_editor_" in block
    assert "on_change=" in block
    assert "st.rerun()" not in block
    assert "edited_df.equals(account_data)" not in block
    assert "account_values_editor_base" in block
