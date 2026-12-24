import os

import psycopg
import pytest

from app.config import Settings
from app.ledger import transfer_service
from tests.dbutil import derived_balance, query, stored_balance
from tests.helpers import ADMIN, idem, make_wallet

FEE = 500


@pytest.fixture
def withdrawal_fallback_rule():
    def enable() -> None:
        with psycopg.connect(os.environ["OWNER_DATABASE_URL"], autocommit=True) as conn:
            conn.execute(
                "UPDATE risk_rules SET enabled = %s, params = %s::jsonb "
                "WHERE code = %s",
                (True, '{"threshold_paise": 5000000}', "LARGE_AMOUNT"),
            )
            conn.execute(
                "UPDATE risk_rules SET enabled = false WHERE code <> 'LARGE_AMOUNT'"
            )

    enable()
    yield
    with psycopg.connect(os.environ["OWNER_DATABASE_URL"], autocommit=True) as conn:
        conn.execute(
            "UPDATE risk_rules SET enabled = false WHERE code <> 'RISK_CHECK_FALLBACK'"
        )


async def withdraw(client, wallet, amount: int):
    return await client.post(
        f"/wallets/{wallet.id}/withdraw",
        json={"amount_paise": amount},
        headers=idem(wallet.auth),
    )


async def review(client, transfer_id: int, action: str):
    return await client.post(
        f"/admin/transfers/{transfer_id}/{action}",
        json={},
        headers=idem(ADMIN),
    )


@pytest.mark.parametrize(
    ("action", "final_status", "wallet_balance"),
    [
        ("release", "posted", 0),
        ("reject", "rejected", 6_000),
    ],
)
async def test_fallback_withdrawal_and_fee_are_reviewed_together(
    client,
    withdrawal_fallback_rule,
    monkeypatch,
    action,
    final_status,
    wallet_balance,
):
    w = await make_wallet(client, funds=6_000)
    settings = Settings(
        risk_check_timeout_ms=1_000,
        risk_check_fallback_hold_paise=1_000,
    )
    monkeypatch.setattr(transfer_service, "get_settings", lambda: settings)

    async def fail_check(conn, payment, params):
        raise RuntimeError("simulated risk query failure")

    types, _ = transfer_service.rules.CHECKS["LARGE_AMOUNT"]
    monkeypatch.setitem(
        transfer_service.rules.CHECKS,
        "LARGE_AMOUNT",
        (types, fail_check),
    )

    response = await withdraw(client, w, 5_500)

    assert response.status_code == 201, response.text
    withdrawal = response.json()
    fee = withdrawal["fee"]
    assert (withdrawal["status"], fee["status"]) == ("held", "held")
    assert fee["parent_transfer_id"] == withdrawal["id"]
    assert query(
        "SELECT rule_code FROM risk_flags WHERE transfer_id = %s",
        withdrawal["id"],
    ) == [("RISK_CHECK_FALLBACK",)]
    assert stored_balance(w.id) == derived_balance(w.id) == 6_000

    reviewed = await review(client, withdrawal["id"], action)

    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["status"] == final_status
    assert query(
        "SELECT status::text FROM transfers WHERE id = %s",
        fee["id"],
    ) == [(final_status,)]
    assert stored_balance(w.id) == derived_balance(w.id) == wallet_balance

    expected_entries = 2 if action == "release" else 0
    assert query(
        "SELECT count(*) FROM ledger_entries WHERE transfer_id = %s",
        withdrawal["id"],
    ) == [(expected_entries,)]
    assert query(
        "SELECT count(*) FROM ledger_entries WHERE transfer_id = %s",
        fee["id"],
    ) == [(expected_entries,)]
