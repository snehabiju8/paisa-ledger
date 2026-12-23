"""Decision and rule-change append-only audit logs."""

import asyncio
import logging
import os
from collections import Counter

import psycopg
import pytest
from psycopg import errors
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

import app.db
from app.ledger import transfer_service
from app.risk import audit
from tests.dbutil import query
from tests.helpers import ADMIN, idem, make_wallet, pay

DEFAULTS = {
    "LARGE_AMOUNT": '{"threshold_paise": 5000000}',
    "VELOCITY": '{"max_count": 10, "window_minutes": 10}',
    "NEW_PAYEE_HIGH_VALUE": '{"threshold_paise": 1000000}',
    "KYC_DAILY_LIMIT": '{"limit_paise": 1000000}',
}


def _owner_exec(sql: str, *params) -> None:
    with psycopg.connect(os.environ["OWNER_DATABASE_URL"], autocommit=True) as conn:
        conn.execute(sql, params)


def _audit_rows(sql: str, *params) -> list[dict]:
    with psycopg.connect(
        os.environ["OWNER_DATABASE_URL"], autocommit=True, row_factory=dict_row
    ) as conn:
        return conn.execute(sql, params).fetchall()


@pytest.fixture
def only_rules():
    def enable(*codes: str) -> None:
        for code, params in DEFAULTS.items():
            _owner_exec(
                "UPDATE risk_rules SET enabled = %s, params = %s::jsonb WHERE code = %s",
                code in codes,
                params,
                code,
            )

    yield enable
    enable()


def _verify_kyc(wallet) -> None:
    _owner_exec("UPDATE users SET kyc_status = 'verified' WHERE id = %s", wallet.user_id)


async def test_clean_posted_transfer_records_full_decision_with_no_flags(client, only_rules):
    a, b = await make_wallet(client, funds=50_000), await make_wallet(client)
    _verify_kyc(a)
    only_rules("LARGE_AMOUNT", "NEW_PAYEE_HIGH_VALUE", "VELOCITY")

    r = await pay(client, a, b, 25_000)

    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    [row] = _audit_rows("SELECT * FROM risk_decision_audit WHERE transfer_id = %s", tid)
    assert row["transfer_type"] == "p2p"
    assert row["actor"] == f"user:{a.user_id}"
    assert (row["from_account_id"], row["to_account_id"]) == (a.id, b.id)
    assert row["amount_paise"] == 25_000
    assert row["inputs"]["amount_paise"] == 25_000
    assert row["inputs"]["source_id"] == a.id
    assert row["inputs"]["destination_id"] == b.id
    assert row["rules_evaluated"] == ["LARGE_AMOUNT", "NEW_PAYEE_HIGH_VALUE", "VELOCITY"]
    assert row["rule_params"]["LARGE_AMOUNT"] == {
        "action": "hold",
        "params": {"threshold_paise": 5_000_000},
    }
    assert row["rules_hit"] == []
    assert row["final_decision"] == "posted"
    assert row["rejection_code"] is None
    assert row["created_at"] is not None


async def test_flagged_and_held_transfers_record_hits_and_params(client, only_rules):
    a, b = await make_wallet(client, funds=10_000_000), await make_wallet(client)
    _verify_kyc(a)
    only_rules("LARGE_AMOUNT", "NEW_PAYEE_HIGH_VALUE")

    flagged = (await pay(client, a, b, 1_500_000)).json()
    held = (await pay(client, a, b, 6_000_000)).json()

    [f_row] = _audit_rows("SELECT * FROM risk_decision_audit WHERE transfer_id = %s", flagged["id"])
    assert f_row["final_decision"] == "posted"
    assert [h["code"] for h in f_row["rules_hit"]] == ["NEW_PAYEE_HIGH_VALUE"]
    assert f_row["rules_hit"][0]["action"] == "flag"
    assert f_row["rules_hit"][0]["details"]["threshold_paise"] == 1_000_000

    [h_row] = _audit_rows("SELECT * FROM risk_decision_audit WHERE transfer_id = %s", held["id"])
    assert h_row["final_decision"] == "held"
    assert [h["code"] for h in h_row["rules_hit"]] == ["LARGE_AMOUNT"]
    assert h_row["rules_hit"][0]["action"] == "hold"
    assert h_row["rule_params"]["LARGE_AMOUNT"]["params"]["threshold_paise"] == 5_000_000


async def test_rejected_before_rules_records_empty_rules_and_null_transfer_id(client, only_rules):
    a, b = await make_wallet(client, funds=100), await make_wallet(client)
    only_rules("LARGE_AMOUNT", "VELOCITY")

    insufficient = await pay(client, a, b, 500)
    same_wallet = await pay(client, a, a, 10)
    bogus_wallet = await client.post(
        f"/wallets/{10**15}/topup", json={"amount_paise": 50}, headers=idem(a.auth)
    )
    withdraw = await client.post(
        f"/wallets/{a.id}/withdraw", json={"amount_paise": 100}, headers=idem(a.auth)
    )

    assert (insufficient.status_code, insufficient.json()["code"]) == (422, "INSUFFICIENT_FUNDS")
    assert (same_wallet.status_code, same_wallet.json()["code"]) == (422, "SAME_WALLET")
    assert (bogus_wallet.status_code, bogus_wallet.json()["code"]) == (404, "WALLET_NOT_FOUND")
    assert (withdraw.status_code, withdraw.json()["code"]) == (422, "INSUFFICIENT_FUNDS")

    rows = _audit_rows(
        "SELECT * FROM risk_decision_audit WHERE actor = %s AND final_decision = 'rejected' "
        "ORDER BY id",
        f"user:{a.user_id}",
    )
    assert [r["rejection_code"] for r in rows] == [
        "INSUFFICIENT_FUNDS",
        "SAME_WALLET",
        "WALLET_NOT_FOUND",
        "INSUFFICIENT_FUNDS",
    ]
    for row in rows:
        assert row["transfer_id"] is None
        assert row["rules_evaluated"] == []
        assert row["rule_params"] == {}
        assert row["rules_hit"] == []
    assert rows[-1]["transfer_type"] == "withdrawal"
    assert rows[-1]["inputs"]["fee_paise"] == 500


async def test_error_after_rules_run_preserves_evaluated_trace(client, only_rules, monkeypatch):
    a, b = await make_wallet(client, funds=10_000), await make_wallet(client)
    only_rules("LARGE_AMOUNT")
    real_move = transfer_service._move_money

    async def boom(*args, **kwargs):
        await real_move(*args, **kwargs)
        raise RuntimeError("boom before commit")

    with monkeypatch.context() as patch:
        patch.setattr(transfer_service, "_move_money", boom)
        r = await pay(client, a, b, 500)

    assert r.status_code == 500
    [row] = _audit_rows(
        "SELECT * FROM risk_decision_audit WHERE actor = %s AND final_decision = 'error'",
        f"user:{a.user_id}",
    )
    assert row["transfer_id"] is None
    assert row["rejection_code"] == "RuntimeError"
    assert row["rules_evaluated"] == ["LARGE_AMOUNT"]
    assert row["rule_params"]["LARGE_AMOUNT"]["params"]["threshold_paise"] == 5_000_000
    assert row["rules_hit"] == []


async def test_failed_post_rollback_audit_logs_and_returns_original_error(
    client, monkeypatch, caplog
):
    a, b = await make_wallet(client, funds=100), await make_wallet(client)

    async def fail_insert(conn, entry):
        raise RuntimeError("audit write failed")

    with (
        caplog.at_level(logging.ERROR, logger="paisa.audit"),
        monkeypatch.context() as patch,
    ):
        patch.setattr(audit, "record", fail_insert)
        r = await pay(client, a, b, 500)

    assert (r.status_code, r.json()["code"]) == (422, "INSUFFICIENT_FUNDS")
    assert any("failed to persist decision audit row" in rec.message for rec in caplog.records)


async def test_idempotency_replay_does_not_duplicate_audit_row(client, only_rules):
    a, b = await make_wallet(client, funds=10_000), await make_wallet(client)
    only_rules("LARGE_AMOUNT")
    headers = idem(a.auth)
    body = {"from_wallet_id": a.id, "to_wallet_id": b.id, "amount_paise": 500}

    first = await client.post("/transfers", json=body, headers=headers)
    again = await client.post("/transfers", json=body, headers=headers)

    assert first.status_code == 201
    assert again.content == first.content
    assert query(
        "SELECT count(*) FROM risk_decision_audit WHERE transfer_id = %s", first.json()["id"]
    ) == [(1,)]


async def test_admin_rule_change_is_audited_with_old_and_new_values(client, only_rules):
    only_rules("LARGE_AMOUNT")
    before_id = query("SELECT coalesce(max(id), 0) FROM risk_rule_audit_log")[0][0]

    changed = await client.patch(
        "/admin/risk-rules/LARGE_AMOUNT",
        json={"enabled": False, "params": {"threshold_paise": 123_456}},
        headers=ADMIN,
    )
    noop = await client.patch(
        "/admin/risk-rules/LARGE_AMOUNT",
        json={"enabled": False, "params": {"threshold_paise": 123_456}},
        headers=ADMIN,
    )
    invalid = await client.patch(
        "/admin/risk-rules/LARGE_AMOUNT",
        json={"params": {"threshold_paise": "bad"}},
        headers=ADMIN,
    )

    assert changed.status_code == 200, changed.text
    assert noop.status_code == 200
    assert invalid.status_code == 400
    rows = _audit_rows("SELECT * FROM risk_rule_audit_log WHERE id > %s ORDER BY id", before_id)
    assert len(rows) == 1
    row = rows[0]
    assert row["rule_code"] == "LARGE_AMOUNT"
    assert row["changed_by"] == "admin"
    assert (row["old_enabled"], row["new_enabled"]) == (True, False)
    assert row["old_params"] == {"threshold_paise": 5_000_000}
    assert row["new_params"] == {"threshold_paise": 123_456}
    assert row["old_action"] == row["new_action"] == "hold"
    assert row["changed_at"] is not None


def test_direct_rule_update_without_actor_falls_back_to_current_user():
    before_id = query("SELECT coalesce(max(id), 0) FROM risk_rule_audit_log")[0][0]
    with psycopg.connect(os.environ["OWNER_DATABASE_URL"], autocommit=True) as conn:
        conn.execute("UPDATE risk_rules SET enabled = NOT enabled WHERE code = 'VELOCITY'")
        conn.execute("UPDATE risk_rules SET enabled = NOT enabled WHERE code = 'VELOCITY'")

    rows = _audit_rows(
        "SELECT changed_by, old_enabled, new_enabled FROM risk_rule_audit_log "
        "WHERE id > %s ORDER BY id",
        before_id,
    )
    assert len(rows) == 2
    assert all(r["changed_by"] == "ledger_owner" for r in rows)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE risk_decision_audit SET final_decision = 'posted'",
        "DELETE FROM risk_decision_audit",
        "TRUNCATE risk_decision_audit",
        "UPDATE risk_rule_audit_log SET changed_by = 'forger'",
        "DELETE FROM risk_rule_audit_log",
        "TRUNCATE risk_rule_audit_log",
        "INSERT INTO risk_rule_audit_log (rule_code, changed_by, old_enabled, new_enabled, "
        "old_params, new_params, old_action, new_action) "
        "VALUES ('VELOCITY', 'forger', true, false, '{}', '{}', 'hold', 'hold')",
    ],
)
def test_app_role_cannot_mutate_or_delete_audit_rows(sql):
    with (
        psycopg.connect(os.environ["DATABASE_URL"]) as conn,
        pytest.raises(errors.InsufficientPrivilege),
    ):
        conn.execute(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE risk_decision_audit SET final_decision = 'posted'",
        "DELETE FROM risk_decision_audit",
        "TRUNCATE risk_decision_audit",
        "UPDATE risk_rule_audit_log SET changed_by = 'forger'",
        "DELETE FROM risk_rule_audit_log",
        "TRUNCATE risk_rule_audit_log",
    ],
)
def test_even_owner_cannot_mutate_or_delete_audit_rows(sql):
    with (
        psycopg.connect(os.environ["OWNER_DATABASE_URL"]) as conn,
        pytest.raises(errors.RestrictViolation, match="append-only"),
    ):
        conn.execute(sql)


def test_rejected_row_with_transfer_id_is_refused_by_db():
    with (
        psycopg.connect(os.environ["OWNER_DATABASE_URL"]) as conn,
        pytest.raises(errors.CheckViolation),
    ):
        conn.execute(
            "INSERT INTO risk_decision_audit ("
            "    transfer_id, transfer_type, actor, amount_paise, final_decision"
            ") VALUES (1, 'p2p', 'test', 100, 'rejected')"
        )


async def test_small_pool_handles_many_concurrent_rejected_transfers(client, monkeypatch):
    a, b = await make_wallet(client, funds=100), await make_wallet(client)
    original_pool = app.db._pool
    tiny_pool = AsyncConnectionPool(
        conninfo=os.environ["DATABASE_URL"],
        min_size=1,
        max_size=2,
        kwargs={"row_factory": dict_row, "autocommit": True},
        open=False,
    )
    await tiny_pool.open(wait=True, timeout=10)
    monkeypatch.setattr(app.db, "_pool", tiny_pool)
    try:
        responses = await asyncio.wait_for(
            asyncio.gather(*(pay(client, a, b, 500) for _ in range(20))),
            timeout=15,
        )
    finally:
        monkeypatch.setattr(app.db, "_pool", original_pool)
        await tiny_pool.close()

    assert Counter(r.status_code for r in responses) == {422: 20}
    assert {r.json()["code"] for r in responses} == {"INSUFFICIENT_FUNDS"}
    rows = _audit_rows(
        "SELECT transfer_id, final_decision, rejection_code, rules_evaluated, "
        "       rule_params, rules_hit "
        "FROM risk_decision_audit "
        "WHERE actor = %s AND final_decision = 'rejected' ORDER BY id",
        f"user:{a.user_id}",
    )
    assert len(rows) == 20
    for row in rows:
        assert row["transfer_id"] is None
        assert row["final_decision"] == "rejected"
        assert row["rejection_code"] == "INSUFFICIENT_FUNDS"
        assert row["rules_evaluated"] == []
        assert row["rule_params"] == {}
        assert row["rules_hit"] == []
