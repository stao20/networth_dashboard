"""Net-worth writes must name the signed-in user, not only a row id or account name."""

import pytest

from utils.db import SupabaseHandler


@pytest.fixture
def handler(fake_supabase, mocker):
    mocker.patch.object(SupabaseHandler, "__init__", lambda self: None)
    db = SupabaseHandler()
    db.supabase = fake_supabase
    return db


def _eq_calls(query):
    return [call for call in query.calls if call[0] == "eq"]


def test_update_account_value_scopes_name_to_user(handler, fake_supabase):
    accounts = fake_supabase.set_table("accounts", [{"id": "acc-1"}])
    values = fake_supabase.set_table("account_values", [{"account_id": "acc-1", "value": "10.00"}])

    handler.update_account_value(
        account_name="Cash",
        date="2026-01-01",
        value=10,
        user_id="user-a",
    )

    assert ("eq", ("name", "Cash"), {}) in _eq_calls(accounts)
    assert ("eq", ("user_id", "user-a"), {}) in _eq_calls(accounts)
    assert ("eq", ("account_id", "acc-1"), {}) in _eq_calls(values)
    assert ("name",) not in [call[1][:1] for call in _eq_calls(values)]


def test_update_account_value_does_not_write_another_users_name(handler, fake_supabase):
    fake_supabase.set_table("accounts", [])

    with pytest.raises(ValueError, match="access denied"):
        handler.update_account_value(
            account_name="Cash",
            date="2026-01-01",
            value=10,
            user_id="user-a",
        )

    assert "account_values" not in fake_supabase._tables


def test_category_account_and_balance_mutations_require_user(handler, fake_supabase):
    user_id = "user-a"
    categories = fake_supabase.set_table("categories", [{"id": "cat-1", "name": "Cash"}])
    accounts = fake_supabase.set_table("accounts", [{"id": "acc-1", "name": "Wallet"}])
    values = fake_supabase.set_table("account_values", [{"account_id": "acc-1"}])

    handler.update_category("cat-1", "Savings", user_id)
    handler.delete_category("cat-1", user_id)
    handler.update_account("acc-1", "Wallet", user_id)
    handler.delete_account("acc-1", user_id)
    handler.create_account(user_id, "cat-1", "Wallet")
    handler.save_account_value("acc-1", "2026-01-01", 12.5, user_id)

    for query in (categories, accounts):
        assert ("eq", ("user_id", user_id), {}) in _eq_calls(query)
    assert ("eq", ("id", "acc-1"), {}) in _eq_calls(accounts)
    assert ("upsert",) == values.calls[0][:1] or any(call[0] == "upsert" for call in values.calls)
