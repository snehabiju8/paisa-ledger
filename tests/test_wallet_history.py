import pytest

from tests.helpers import make_wallet, pay


@pytest.mark.req("R7.history")
async def test_wallet_history_lists_owned_transfer_and_requires_owner(client):
    source = await make_wallet(client, funds=10_000)
    destination = await make_wallet(client)
    transfer = await pay(client, source, destination, 500)
    assert transfer.status_code == 201, transfer.text
    transfer_id = transfer.json()["id"]

    response = await client.get(
        f"/wallets/{source.id}/history?limit=20",
        headers=source.auth,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["wallet_id"] == source.id
    assert len(body["entries"]) >= 1
    entry = next(item for item in body["entries"] if item["transfer_id"] == transfer_id)
    assert entry["status"] == "posted"
    assert entry["direction"] == "debit"
    assert entry["amount_paise"] == 500
    assert entry["counterparty_wallet_id"] == destination.id

    assert (
        await client.get(
            f"/wallets/{source.id}/history",
            headers=destination.auth,
        )
    ).status_code == 404
