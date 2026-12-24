import json
import os

import psycopg
import pytest

from app.config import Settings
from app.ledger import transfer_service
from tests.dbutil import query
from tests.helpers import ADMIN, idem, make_wallet, pay, top_up


def event_rows_for(transfer_id: int) -> list[tuple]:
    return query(
        "SELECT event_type, payload FROM outbox_events WHERE payload @> %s::jsonb ORDER BY id",
        json.dumps({"transfers": [{"id": transfer_id}]}),
    )


def set_fallback_check() -> None:
    with psycopg.connect(os.environ["OWNER_DATABASE_URL"], autocommit=True) as conn:
        conn.execute(
            "UPDATE risk_rules SET enabled = (code = 'LARGE_AMOUNT'), "
            "params = CASE WHEN code = 'LARGE_AMOUNT' "
            "THEN '{\"threshold_paise\": 5000000}'::jsonb ELSE params END "
            "WHERE code <> 'RISK_CHECK_FALLBACK'"
        )


@pytest.fixture
def fallback_risk_failure(monkeypatch):
    def enable() -> None:
        set_fallback_check()
        monkeypatch.setattr(
            transfer_service,
            "get_settings",
            lambda: Settings(
                risk_check_timeout_ms=1_000,
                risk_check_fallback_hold_paise=1_000,
            ),
        )

        async def fail_check(conn, payment, params):
            raise RuntimeError("simulated risk query failure")

        types, _ = transfer_service.rules.CHECKS["LARGE_AMOUNT"]
        monkeypatch.setitem(transfer_service.rules.CHECKS, "LARGE_AMOUNT", (types, fail_check))

    yield enable
    with psycopg.connect(os.environ["OWNER_DATABASE_URL"], autocommit=True) as conn:
        conn.execute("UPDATE risk_rules SET enabled = false WHERE code <> 'RISK_CHECK_FALLBACK'")


async def review(client, transfer_id: int, action: str):
    return await client.post(
        f"/admin/transfers/{transfer_id}/{action}",
        json={},
        headers=idem(ADMIN),
    )


@pytest.mark.parametrize(
    ("operation", "event_action"),
    [("topup", "topup"), ("p2p", "transfer"), ("reversal", "reversal")],
)
async def test_posted_money_movement_writes_one_outbox_event(client, operation, event_action):
    source = await make_wallet(client, funds=10_000)

    if operation == "topup":
        response = await top_up(client, source, 1_000)
        assert response.status_code == 201, response.text
        transfer_id = response.json()["id"]
    elif operation == "p2p":
        destination = await make_wallet(client)
        response = await pay(client, source, destination, 1_000)
        assert response.status_code == 201, response.text
        transfer_id = response.json()["id"]
    else:
        destination = await make_wallet(client)
        payment = await pay(client, source, destination, 1_000)
        reversed_response = await client.post(
            f"/admin/transfers/{payment.json()['id']}/reverse",
            json={},
            headers=idem(ADMIN),
        )
        assert reversed_response.status_code == 201, reversed_response.text
        transfer_id = reversed_response.json()["id"]

    rows = event_rows_for(transfer_id)
    assert len(rows) == 1
    event_type, payload = rows[0]
    assert event_type == "money_movement"
    assert payload["action"] == event_action
    assert [transfer["id"] for transfer in payload["transfers"]] == [transfer_id]


async def test_withdrawal_and_fee_share_one_outbox_event(client):
    wallet = await make_wallet(client, funds=10_000)

    response = await client.post(
        f"/wallets/{wallet.id}/withdraw",
        json={"amount_paise": 1_000},
        headers=idem(wallet.auth),
    )

    assert response.status_code == 201, response.text
    withdrawal = response.json()
    fee = withdrawal["fee"]
    withdrawal_rows = event_rows_for(withdrawal["id"])
    fee_rows = event_rows_for(fee["id"])
    assert withdrawal_rows == fee_rows
    assert len(withdrawal_rows) == 1
    assert withdrawal_rows[0][1]["action"] == "withdrawal"
    assert [transfer["id"] for transfer in withdrawal_rows[0][1]["transfers"]] == [
        withdrawal["id"],
        fee["id"],
    ]


@pytest.mark.parametrize(("action", "expected_events"), [("release", 1), ("reject", 0)])
async def test_held_withdrawal_emits_only_when_released(
    client, fallback_risk_failure, action, expected_events
):
    wallet = await make_wallet(client, funds=10_000)
    fallback_risk_failure()

    response = await client.post(
        f"/wallets/{wallet.id}/withdraw",
        json={"amount_paise": 1_000},
        headers=idem(wallet.auth),
    )

    assert response.status_code == 201, response.text
    withdrawal = response.json()
    fee = withdrawal["fee"]
    assert (withdrawal["status"], fee["status"]) == ("held", "held")
    assert event_rows_for(withdrawal["id"]) == []
    assert event_rows_for(fee["id"]) == []

    reviewed = await review(client, withdrawal["id"], action)

    assert reviewed.status_code == 200, reviewed.text
    rows = event_rows_for(withdrawal["id"])
    assert len(rows) == expected_events
    assert event_rows_for(fee["id"]) == rows
    if action == "release":
        assert rows[0][1]["action"] == "release"
        assert [transfer["id"] for transfer in rows[0][1]["transfers"]] == [
            withdrawal["id"],
            fee["id"],
        ]


async def test_failed_release_rolls_back_without_outbox_event(
    client, monkeypatch, fallback_risk_failure
):
    wallet = await make_wallet(client, funds=10_000)
    fallback_risk_failure()
    response = await client.post(
        f"/wallets/{wallet.id}/withdraw",
        json={"amount_paise": 1_000},
        headers=idem(wallet.auth),
    )
    assert response.status_code == 201, response.text
    withdrawal = response.json()
    monkeypatch.undo()

    async def fail_movement(conn, transfer):
        raise RuntimeError("simulated ledger failure")

    monkeypatch.setattr(transfer_service, "_move_money", fail_movement)

    reviewed = await review(client, withdrawal["id"], "release")

    assert reviewed.status_code == 500, reviewed.text
    assert event_rows_for(withdrawal["id"]) == []
    assert query("SELECT status::text FROM transfers WHERE id = %s", withdrawal["id"]) == [
        ("held",)
    ]
