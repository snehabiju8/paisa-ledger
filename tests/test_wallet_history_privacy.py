import os

import psycopg
import pytest

from tests.helpers import ADMIN, idem, make_wallet, pay


def set_large_amount_only() -> None:
    defaults = {
        "LARGE_AMOUNT": '{"threshold_paise": 5000000}',
        "VELOCITY": '{"max_count": 10, "window_minutes": 10}',
        "NEW_PAYEE_HIGH_VALUE": '{"threshold_paise": 1000000}',
        "KYC_DAILY_LIMIT": '{"limit_paise": 1000000}',
    }
    with psycopg.connect(os.environ["OWNER_DATABASE_URL"], autocommit=True) as conn:
        for code, params in defaults.items():
            conn.execute(
                "UPDATE risk_rules SET enabled = %s, params = %s::jsonb WHERE code = %s",
                (code == "LARGE_AMOUNT", params, code),
            )


@pytest.fixture
def large_amount_only():
    yield
    with psycopg.connect(os.environ["OWNER_DATABASE_URL"], autocommit=True) as conn:
        conn.execute("UPDATE risk_rules SET enabled = false WHERE code <> 'RISK_CHECK_FALLBACK'")


@pytest.mark.req("R7.history")
async def test_recipient_cannot_see_held_or_rejected_payment(client, large_amount_only):
    source = await make_wallet(client, funds=6_000_000)
    recipient = await make_wallet(client)
    set_large_amount_only()

    held_response = await pay(client, source, recipient, 5_500_000)
    assert held_response.status_code == 201, held_response.text
    held = held_response.json()
    assert held["status"] == "held"

    sender_history = await client.get(
        f"/wallets/{source.id}/history?limit=20",
        headers=source.auth,
    )
    assert sender_history.status_code == 200
    sender_ids = {entry["transfer_id"] for entry in sender_history.json()["entries"]}
    assert held["id"] in sender_ids

    recipient_history = await client.get(
        f"/wallets/{recipient.id}/history?limit=20",
        headers=recipient.auth,
    )
    assert recipient_history.status_code == 200
    recipient_ids = {entry["transfer_id"] for entry in recipient_history.json()["entries"]}
    assert held["id"] not in recipient_ids

    rejected = await client.post(
        f"/admin/transfers/{held['id']}/reject",
        json={"reason": "not approved"},
        headers=idem(ADMIN),
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"

    sender_history = await client.get(
        f"/wallets/{source.id}/history?limit=20",
        headers=source.auth,
    )
    sender_entry = next(
        entry for entry in sender_history.json()["entries"] if entry["transfer_id"] == held["id"]
    )
    assert sender_entry["status"] == "rejected"

    recipient_history = await client.get(
        f"/wallets/{recipient.id}/history?limit=20",
        headers=recipient.auth,
    )
    assert held["id"] not in {entry["transfer_id"] for entry in recipient_history.json()["entries"]}


@pytest.mark.req("R7.history")
async def test_history_does_not_return_risk_details(client, large_amount_only):
    source = await make_wallet(client, funds=6_000_000)
    recipient = await make_wallet(client)
    set_large_amount_only()

    held = (await pay(client, source, recipient, 5_500_000)).json()
    response = await client.get(
        f"/wallets/{source.id}/history?limit=20",
        headers=source.auth,
    )

    assert response.status_code == 200
    entry = next(item for item in response.json()["entries"] if item["transfer_id"] == held["id"])
    assert "flags" not in entry
    assert "rule_code" not in entry
    assert "details" not in entry
    assert "explanation" not in entry
    assert "llm_label" not in entry


@pytest.mark.req("R7.history")
async def test_user_cannot_read_another_users_wallet(client):
    source = await make_wallet(client, funds=10_000)
    other = await make_wallet(client)

    response = await client.get(
        f"/wallets/{source.id}/history?limit=20",
        headers=other.auth,
    )

    assert response.status_code == 404
    assert response.json()["code"] == "WALLET_NOT_FOUND"


@pytest.mark.req("R7.history")
async def test_history_pagination_is_offset_based_without_overlap(client):
    source = await make_wallet(client, funds=10_000)
    recipient = await make_wallet(client)
    created = []

    for amount in (100, 200, 300):
        response = await pay(client, source, recipient, amount)
        assert response.status_code == 201, response.text
        created.append(response.json()["id"])

    first = await client.get(
        f"/wallets/{source.id}/history?limit=2&offset=0",
        headers=source.auth,
    )
    second = await client.get(
        f"/wallets/{source.id}/history?limit=2&offset=2",
        headers=source.auth,
    )

    assert first.status_code == 200
    assert second.status_code == 200
    first_body = first.json()
    second_body = second.json()

    first_ids = [entry["transfer_id"] for entry in first_body["entries"]]
    second_ids = [entry["transfer_id"] for entry in second_body["entries"]]
    assert len(first_ids) == 2
    assert set(first_ids).isdisjoint(second_ids)
    assert first_body["next_offset"] == 2
    assert set(created).issubset(set(first_ids) | set(second_ids))
