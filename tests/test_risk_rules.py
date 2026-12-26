"""Milestone 5: fraud rules inside the transfer, and the admin review of held transfers."""

import asyncio
from collections import Counter

import psycopg
import pytest

from app.config import Settings
from app.ledger import transfer_service
from tests.dbutil import derived_balance, query, stored_balance
from tests.helpers import ADMIN, balance, idem, make_wallet, pay, top_up

RUPEE = 100
DEFAULTS = {
    "LARGE_AMOUNT": '{"threshold_paise": 5000000}',
    "VELOCITY": '{"max_count": 10, "window_minutes": 10}',
    "NEW_PAYEE_HIGH_VALUE": '{"threshold_paise": 1000000}',
    "KYC_DAILY_LIMIT": '{"limit_paise": 1000000}',
}


def _write(sql: str, *params) -> None:
    import os

    with psycopg.connect(os.environ["OWNER_DATABASE_URL"], autocommit=True) as conn:
        conn.execute(sql, params)


@pytest.fixture
def only_rules():
    """Switch on just the named rules, at their seeded thresholds; all off again after."""

    def enable(*codes: str) -> None:
        for code, params in DEFAULTS.items():
            _write(
                "UPDATE risk_rules SET enabled = %s, params = %s::jsonb WHERE code = %s",
                code in codes,
                params,
                code,
            )

    yield enable
    enable()


def verify_kyc(wallet) -> None:
    _write("UPDATE users SET kyc_status = 'verified' WHERE id = %s", wallet.user_id)


def flags(transfer_id: int) -> list[str]:
    return [
        r[0]
        for r in query(
            "SELECT rule_code FROM risk_flags WHERE transfer_id = %s ORDER BY rule_code",
            transfer_id,
        )
    ]


def entries(transfer_id: int) -> int:
    return query("SELECT count(*) FROM ledger_entries WHERE transfer_id = %s", transfer_id)[0][0]


def history(transfer_id: int) -> list[tuple]:
    return query(
        "SELECT to_status::text, changed_by, reason FROM transfer_status_history "
        "WHERE transfer_id = %s ORDER BY id",
        transfer_id,
    )


async def review(client, transfer_id: int, action: str, **body):
    return await client.post(
        f"/admin/transfers/{transfer_id}/{action}", json=body, headers=idem(ADMIN)
    )


async def withdraw(client, wallet, amount: int):
    return await client.post(
        f"/wallets/{wallet.id}/withdraw", json={"amount_paise": amount}, headers=idem(wallet.auth)
    )


@pytest.mark.req("R11", "M5.rules-in-tx", "M5.hold")
async def test_a_large_payment_is_held_and_moves_nothing(client, only_rules):
    a, b = await make_wallet(client, funds=6_000_000), await make_wallet(client)
    verify_kyc(a)
    only_rules("LARGE_AMOUNT")

    r = await pay(client, a, b, 5_000_001)

    assert r.status_code == 201
    held = r.json()
    assert (held["status"], held["posted_at"]) == ("held", None)
    assert flags(held["id"]) == ["LARGE_AMOUNT"]
    assert entries(held["id"]) == 0
    assert (await balance(client, a), await balance(client, b)) == (6_000_000, 0)
    assert history(held["id"]) == [("held", f"user:{a.user_id}", None)]


@pytest.mark.req("R11")
async def test_exactly_the_threshold_is_not_large(client, only_rules):
    a, b = await make_wallet(client, funds=5_000_000), await make_wallet(client)
    only_rules("LARGE_AMOUNT")

    r = await pay(client, a, b, 5_000_000)

    assert r.json()["status"] == "posted"
    assert flags(r.json()["id"]) == []


@pytest.mark.req("R11")
async def test_a_large_top_up_is_held(client, only_rules):
    a = await make_wallet(client)
    only_rules("LARGE_AMOUNT")

    r = await top_up(client, a, 6_000_000)

    assert r.json()["status"] == "held"
    assert await balance(client, a) == 0


@pytest.mark.req("R11", "M5.rules-in-tx")
async def test_the_eleventh_payment_in_ten_minutes_is_held_even_in_parallel(client, only_rules):
    a, b = await make_wallet(client, funds=1000 * RUPEE), await make_wallet(client)
    only_rules("VELOCITY")

    responses = await asyncio.gather(*(pay(client, a, b, RUPEE) for _ in range(25)))

    assert Counter(r.json()["status"] for r in responses) == {"posted": 10, "held": 15}
    assert await balance(client, a) == 990 * RUPEE


@pytest.mark.req("R11")
async def test_a_first_large_payment_to_a_payee_is_flagged_but_posted(client, only_rules):
    a, b = await make_wallet(client, funds=3_000_000), await make_wallet(client)
    only_rules("NEW_PAYEE_HIGH_VALUE")

    first = (await pay(client, a, b, 1_000_001)).json()
    second = (await pay(client, a, b, 1_000_001)).json()

    assert (first["status"], second["status"]) == ("posted", "posted")
    assert flags(first["id"]) == ["NEW_PAYEE_HIGH_VALUE"]
    assert flags(second["id"]) == []


@pytest.mark.req("R11")
async def test_unverified_kyc_has_a_daily_limit_across_wallets(client, only_rules):
    a, b = await make_wallet(client, funds=900_000), await make_wallet(client)
    r = await client.post(
        f"/users/{a.user_id}/wallets", json={"label": "second"}, headers=idem(a.auth)
    )
    second = type(a)(user_id=a.user_id, id=r.json()["id"])
    await top_up(client, second, 900_000)
    only_rules("KYC_DAILY_LIMIT")

    first_day = await asyncio.gather(pay(client, a, b, 600_000), pay(client, second, b, 600_000))

    assert Counter(r.json()["status"] for r in first_day) == {"posted": 1, "held": 1}


@pytest.mark.req("R11", "M5.risk-fallback")
async def test_total_risk_budget_cancels_queries_and_keeps_completed_hits(
    client, only_rules, monkeypatch
):
    a, b = await make_wallet(client, funds=6_000_000), await make_wallet(client)
    verify_kyc(a)
    only_rules("LARGE_AMOUNT", "NEW_PAYEE_HIGH_VALUE", "VELOCITY")
    settings = Settings(risk_check_timeout_ms=120, risk_check_fallback_hold_paise=1_000_000)
    monkeypatch.setattr(transfer_service, "get_settings", lambda: settings)

    async def slow_check(conn, payment, params):
        await conn.execute("SELECT pg_sleep(0.055)")
        return {"amount_paise": payment.amount, "threshold_paise": params.get("threshold_paise", 0)}

    async def slow_no_hit(conn, payment, params):
        await conn.execute("SELECT pg_sleep(0.055)")
        return None

    for code, check in (
        ("LARGE_AMOUNT", slow_check),
        ("NEW_PAYEE_HIGH_VALUE", slow_no_hit),
        ("VELOCITY", slow_no_hit),
    ):
        types, _ = transfer_service.rules.CHECKS[code]
        monkeypatch.setitem(transfer_service.rules.CHECKS, code, (types, check))

    r = await pay(client, a, b, 5_500_000)

    assert r.status_code == 201, r.text
    held = r.json()
    assert held["status"] == "held"
    assert flags(held["id"]) == ["LARGE_AMOUNT", "RISK_CHECK_FALLBACK"]
    [evaluated, hits, used, reason, threshold] = query(
        "SELECT rules_evaluated, rules_hit, fallback_used, fallback_reason, "
        "       fallback_threshold_paise FROM risk_decision_audit WHERE transfer_id = %s",
        held["id"],
    )[0]
    assert evaluated == ["LARGE_AMOUNT", "NEW_PAYEE_HIGH_VALUE"]
    assert [hit["code"] for hit in hits] == ["LARGE_AMOUNT", "RISK_CHECK_FALLBACK"]
    assert used is True
    assert reason.startswith("QueryCanceled:")
    assert threshold == 1_000_000
    assert (await client.get("/healthz")).status_code == 200


@pytest.mark.req("M5.risk-fallback", "M5.hold")
@pytest.mark.parametrize(("action", "status"), [("release", "posted"), ("reject", "rejected")])
async def test_unverified_small_transfer_fallback_hold_is_reviewable(
    client, only_rules, clear_held_transfers, monkeypatch, action, status
):
    a, b = await make_wallet(client, funds=1_000), await make_wallet(client)
    only_rules("LARGE_AMOUNT")
    settings = Settings(risk_check_timeout_ms=1_000, risk_check_fallback_hold_paise=1_000_000)
    monkeypatch.setattr(transfer_service, "get_settings", lambda: settings)

    async def fail_check(conn, payment, params):
        raise RuntimeError("simulated risk query failure")

    types, _ = transfer_service.rules.CHECKS["LARGE_AMOUNT"]
    monkeypatch.setitem(transfer_service.rules.CHECKS, "LARGE_AMOUNT", (types, fail_check))

    r = await pay(client, a, b, 100)

    assert r.status_code == 201, r.text
    held = r.json()
    assert held["status"] == "held"
    [fallback] = [flag for flag in flags(held["id"]) if flag == "RISK_CHECK_FALLBACK"]
    queue = await client.get("/admin/transfers?status=held&limit=200", headers=ADMIN)
    [queued] = [item for item in queue.json()["transfers"] if item["id"] == held["id"]]
    assert queued["flags"][0]["rule_code"] == fallback
    assert queued["flags"][0]["details"]["kyc_status"] == "pending"

    reviewed = await review(client, held["id"], action)

    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["status"] == status
    assert stored_balance(a.id) == (900 if action == "release" else 1_000)
    assert stored_balance(b.id) == (100 if action == "release" else 0)


@pytest.mark.req("M5.risk-fallback")
async def test_unreadable_kyc_status_prevents_posting(client, monkeypatch):
    a, b = await make_wallet(client, funds=1_000), await make_wallet(client)

    async def unreadable(conn, user_id):
        raise RuntimeError("KYC unavailable")

    monkeypatch.setattr(transfer_service, "_read_kyc_status", unreadable)

    r = await pay(client, a, b, 100)

    assert r.status_code == 500
    assert stored_balance(a.id) == 1_000
    assert stored_balance(b.id) == 0
    assert query(
        "SELECT count(*) FROM transfers WHERE type = 'p2p' AND from_account_id = %s", a.id
    ) == [(0,)]


@pytest.mark.req("R11")
async def test_verified_users_have_no_daily_limit(client, only_rules):
    a, b = await make_wallet(client, funds=3_000_000), await make_wallet(client)
    verify_kyc(a)
    only_rules("KYC_DAILY_LIMIT")

    r = await pay(client, a, b, 2_000_000)

    assert r.json()["status"] == "posted"


@pytest.mark.req("M5.hold")
async def test_release_posts_the_held_transfer(client, only_rules):
    a, b = await make_wallet(client, funds=6_000_000), await make_wallet(client)
    only_rules("LARGE_AMOUNT")
    held = (await pay(client, a, b, 5_500_000)).json()

    r = await review(client, held["id"], "release", reason="called the customer")

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "posted"
    assert r.json()["posted_at"] is not None
    assert (stored_balance(a.id), stored_balance(b.id)) == (500_000, 5_500_000)
    assert derived_balance(b.id) == 5_500_000
    assert history(held["id"])[-1] == ("posted", "admin", "called the customer")


@pytest.mark.req("M5.hold")
async def test_release_rejects_when_the_money_is_gone(client, only_rules):
    a, b = await make_wallet(client, funds=6_000_000), await make_wallet(client)
    only_rules("LARGE_AMOUNT")
    held = (await pay(client, a, b, 5_500_000)).json()
    await pay(client, a, b, 1_000_000)  # holds reserve nothing

    r = await review(client, held["id"], "release")

    assert r.json()["status"] == "rejected"
    assert entries(held["id"]) == 0
    assert stored_balance(a.id) == derived_balance(a.id) == 5_000_000
    assert history(held["id"])[-1] == ("rejected", "admin", "INSUFFICIENT_FUNDS")


@pytest.mark.req("M5.hold")
async def test_reject_leaves_the_money_where_it_was(client, only_rules):
    a, b = await make_wallet(client, funds=6_000_000), await make_wallet(client)
    only_rules("LARGE_AMOUNT")
    held = (await pay(client, a, b, 5_500_000)).json()

    r = await review(client, held["id"], "reject", reason="not them")
    again = await review(client, held["id"], "release")

    assert r.json()["status"] == "rejected"
    assert (again.status_code, again.json()["code"]) == (409, "NOT_HELD")
    assert stored_balance(a.id) == 6_000_000


@pytest.mark.req("M5.hold")
async def test_release_and_reject_at_once_act_once(client, only_rules):
    a, b = await make_wallet(client, funds=6_000_000), await make_wallet(client)
    only_rules("LARGE_AMOUNT")
    held = (await pay(client, a, b, 5_500_000)).json()

    responses = await asyncio.gather(
        review(client, held["id"], "release"), review(client, held["id"], "reject")
    )

    assert sorted(r.status_code for r in responses) == [200, 409]
    assert stored_balance(a.id) == derived_balance(a.id)
    assert stored_balance(b.id) == derived_balance(b.id)


@pytest.mark.req("M5.hold")
async def test_a_held_withdrawal_takes_its_fee_with_it(client, only_rules):
    w = await make_wallet(client, funds=6_000_000)
    only_rules("LARGE_AMOUNT")
    r = await withdraw(client, w, 5_500_000)
    held, fee = r.json(), r.json()["fee"]
    assert (held["status"], fee["status"]) == ("held", "held")
    assert stored_balance(w.id) == 6_000_000

    alone = await review(client, fee["id"], "release")
    released = await review(client, held["id"], "release")

    assert alone.json()["code"] == "NOT_REVIEWABLE"
    assert released.json()["status"] == "posted"
    assert stored_balance(w.id) == derived_balance(w.id) == 6_000_000 - 5_500_000 - 500
    assert entries(fee["id"]) == 2


@pytest.mark.req("M5.hold")
async def test_the_review_queue_lists_held_transfers_with_their_flags(
    client, only_rules, clear_held_transfers
):
    a, b = await make_wallet(client, funds=6_000_000), await make_wallet(client)
    only_rules("LARGE_AMOUNT", "NEW_PAYEE_HIGH_VALUE")
    held = (await pay(client, a, b, 5_500_000)).json()

    r = await client.get("/admin/transfers?status=held&limit=200", headers=ADMIN)

    [mine] = [t for t in r.json()["transfers"] if t["id"] == held["id"]]
    assert [f["rule_code"] for f in mine["flags"]] == ["LARGE_AMOUNT", "NEW_PAYEE_HIGH_VALUE"]
    assert mine["flags"][0]["llm_label"] is None
    assert (await client.get("/admin/transfers")).status_code == 401


@pytest.mark.req("M5.rules-table", "R11")
async def test_an_admin_can_change_a_threshold(client, only_rules):
    a, b = await make_wallet(client, funds=10_000), await make_wallet(client)
    only_rules("LARGE_AMOUNT")

    r = await client.patch(
        "/admin/risk-rules/LARGE_AMOUNT", json={"params": {"threshold_paise": 100}}, headers=ADMIN
    )

    assert r.status_code == 200, r.text
    assert r.json()["params"] == {"threshold_paise": 100}
    assert (await pay(client, a, b, 101)).json()["status"] == "held"


@pytest.mark.req("M5.rules-table")
@pytest.mark.parametrize(
    ("code", "body", "status"),
    [
        ("NO_SUCH_RULE", {"enabled": False}, 404),
        ("RISK_CHECK_FALLBACK", {"enabled": True}, 404),
        ("VELOCITY", {}, 400),
        ("VELOCITY", {"params": {"max_count": 0, "window_minutes": 10}}, 400),
        ("VELOCITY", {"params": {"max_count": 5}}, 400),
        ("LARGE_AMOUNT", {"params": {"threshold_paise": "100"}}, 400),
        ("LARGE_AMOUNT", {"action": "flag"}, 400),
    ],
)
async def test_bad_rule_changes_are_refused(client, code, body, status):
    r = await client.patch(f"/admin/risk-rules/{code}", json=body, headers=ADMIN)

    assert r.status_code == status, r.text


@pytest.mark.req("M5.hold")
async def test_recon_accepts_held_and_rejected_transfers(client, only_rules):
    from app.db import get_pool
    from app.recon.runner import run_checks

    a, b = await make_wallet(client, funds=6_000_000), await make_wallet(client)
    only_rules("LARGE_AMOUNT")
    held = (await pay(client, a, b, 5_500_000)).json()
    other = (await pay(client, a, b, 5_400_000)).json()
    await review(client, other["id"], "reject")

    async with get_pool().connection() as conn:
        findings = await run_checks(conn)

    mine = {held["id"], other["id"]}
    assert not [f for f in findings if f.entity_type == "transfer" and f.entity_id in mine]
