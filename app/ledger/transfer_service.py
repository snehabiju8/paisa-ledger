"""THE money path. Every query, transaction boundary and row lock is written out here.

Isolation is READ COMMITTED plus SELECT ... FOR UPDATE:

1. BEGIN.
2. Lock every account the transfer touches, in ascending id order, so that two
   transfers can never wait on each other in a cycle.
3. Check the balance that the lock returned. It is the latest committed one: after
   waiting for a lock, READ COMMITTED re-reads the row.
4. Run the fraud rules (app/risk/rules.py) under those locks. A "hold" rule makes the
   transfer 'held': it is recorded, but writes no entries and moves no money until an admin
   releases it. A held transfer does not reserve funds.
5. Insert the transfer and, unless held, its two ledger entries, and update both balances.
6. COMMIT. The deferred trigger proves the entries balance; the CHECK on
   accounts.balance is the backstop against an overdraft.

Each public function opens its transaction with conn.transaction(). If the caller
already has one open, psycopg makes it a SAVEPOINT instead. That is the case for API
requests: app/idempotency.py owns the outer transaction and its COMMIT.
"""

from dataclasses import dataclass

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from app.config import get_settings
from app.errors import DomainError
from app.risk import audit, rules

LOCK_TIMEOUT = "5s"


@dataclass(frozen=True)
class Account:
    id: int
    kind: str
    user_id: int | None
    status: str
    balance: int


async def _set_context(conn: AsyncConnection, actor: str, reason: str = "") -> None:
    # set_config(..., true) is SET LOCAL with a bind parameter: it ends with the transaction.
    # The audit trigger refuses any status change that has no app.actor.
    await conn.execute(
        "SELECT set_config('app.actor', %s, true), set_config('app.reason', %s, true), "
        "       set_config('lock_timeout', %s, true)",
        (actor, reason, LOCK_TIMEOUT),
    )


async def _lock_accounts(conn: AsyncConnection, ids: list[int]) -> dict[int, Account]:
    cur = await conn.execute(
        "SELECT id, kind, user_id, status, balance FROM accounts "
        " WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
        (ids,),
    )
    return {row["id"]: Account(**row) for row in await cur.fetchall()}


async def _system_account_id(conn: AsyncConnection, code: str) -> int:
    cur = await conn.execute("SELECT id FROM accounts WHERE system_code = %s", (code,))
    return (await cur.fetchone())["id"]


def _require_own_wallet(account: Account | None, user_id: int) -> None:
    # "Not yours" and "does not exist" look the same, so wallet ids cannot be probed.
    if account is None or account.kind != "user_wallet" or account.user_id != user_id:
        raise DomainError("WALLET_NOT_FOUND", "wallet not found", 404)


def _require_active(account: Account) -> None:
    if account.status != "active":
        raise DomainError("WALLET_NOT_ACTIVE", f"wallet {account.id} is {account.status}")


def _require_funds(account: Account, amount: int) -> None:
    if account.kind == "user_wallet" and account.balance < amount:
        raise DomainError("INSUFFICIENT_FUNDS", "wallet balance is too low")


# A constant: the f-strings that splice it in carry no user input (hence the noqa: S608).
_TRANSFER_COLUMNS = (
    "id, type, status, amount, from_account_id, to_account_id, note, "
    "parent_transfer_id, reverses_transfer_id, created_at, posted_at"
)


async def _insert_transfer(
    conn: AsyncConnection,
    *,
    type_: str,
    status: str,
    amount: int,
    source_id: int,
    destination_id: int,
    initiated_by: str,
    note: str | None = None,
    parent_transfer_id: int | None = None,
    reverses_transfer_id: int | None = None,
) -> dict:
    cur = await conn.execute(
        "INSERT INTO transfers (type, status, amount, from_account_id, to_account_id, note, "  # noqa: S608
        "    initiated_by, parent_transfer_id, reverses_transfer_id, posted_at) "
        "VALUES (%(type)s, %(status)s::transfer_status, %(amount)s, %(src)s, %(dst)s, "
        "    %(note)s, %(by)s, %(parent)s, %(reverses)s, "
        "    CASE WHEN %(status)s::transfer_status = 'posted' THEN now() END) "
        f"RETURNING {_TRANSFER_COLUMNS}",
        {
            "type": type_,
            "status": status,
            "amount": amount,
            "src": source_id,
            "dst": destination_id,
            "note": note,
            "by": initiated_by,
            "parent": parent_transfer_id,
            "reverses": reverses_transfer_id,
        },
    )
    return await cur.fetchone()


async def _move_money(conn: AsyncConnection, transfer: dict) -> None:
    """Write a posted transfer's two entries and both balances. Accounts must be locked."""
    source_id, destination_id = transfer["from_account_id"], transfer["to_account_id"]
    amount = transfer["amount"]
    # clock_timestamp(), not now(): now() is when the transaction began, which may be before
    # it waited for the lock. Taken under the lock, entry times follow each account's history.
    await conn.execute(
        "INSERT INTO ledger_entries (transfer_id, account_id, direction, amount, created_at) "
        "VALUES (%(tid)s, %(src)s, 'debit',  %(amount)s, clock_timestamp()), "
        "       (%(tid)s, %(dst)s, 'credit', %(amount)s, clock_timestamp())",
        {"tid": transfer["id"], "src": source_id, "dst": destination_id, "amount": amount},
    )
    await conn.execute(
        "UPDATE accounts SET balance = balance - %s WHERE id = %s", (amount, source_id)
    )
    await conn.execute(
        "UPDATE accounts SET balance = balance + %s WHERE id = %s", (amount, destination_id)
    )


async def _record_money_movement(conn: AsyncConnection, action: str, transfers: list[dict]) -> None:
    await conn.execute(
        "INSERT INTO outbox_events (event_type, payload) VALUES (%s, %s)",
        (
            "money_movement",
            Jsonb(
                {
                    "action": action,
                    "transfers": [
                        {
                            "id": transfer["id"],
                            "type": transfer["type"],
                            "amount_paise": transfer["amount"],
                            "from_account_id": transfer["from_account_id"],
                            "to_account_id": transfer["to_account_id"],
                        }
                        for transfer in transfers
                    ],
                }
            ),
        ),
    )


async def _flag(conn: AsyncConnection, transfer_id: int, hits: list[rules.Hit]) -> None:
    for hit in hits:
        await conn.execute(
            "INSERT INTO risk_flags (transfer_id, rule_code, action, details) "
            "VALUES (%s, %s, %s, %s)",
            (transfer_id, hit.code, hit.action, Jsonb(hit.details)),
        )


async def _read_kyc_status(conn: AsyncConnection, user_id: int) -> str:
    cur = await conn.execute(
        "SELECT kyc_status FROM users WHERE id = %s FOR NO KEY UPDATE", (user_id,)
    )
    user = await cur.fetchone()
    if user is None:
        raise DomainError("USER_NOT_FOUND", "user not found", 404)
    return user["kyc_status"]


async def _evaluate_risk(
    conn: AsyncConnection, payment: rules.Payment, kyc_status: str | None = None
) -> rules.DecisionTrace:
    settings = get_settings()
    trace = rules.DecisionTrace()
    try:
        await rules.evaluate_with_trace(
            conn,
            payment,
            draft=trace,
            timeout_ms=settings.risk_check_timeout_ms,
        )
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"[:500]
        threshold = settings.risk_check_fallback_hold_paise
        trace.fallback_used = True
        trace.fallback_reason = reason
        trace.fallback_threshold_paise = threshold
        kyc_hold = payment.type in rules.OUTGOING and kyc_status != "verified"
        if payment.amount >= threshold or kyc_hold:
            details = {
                "reason": type(exc).__name__,
                "amount_paise": payment.amount,
                "threshold_paise": threshold,
            }
            if kyc_hold:
                details["kyc_status"] = kyc_status
            trace.hits.append(rules.Hit(rules.FALLBACK_RULE_CODE, "hold", details))
    return trace


def _status_for(hits: list[rules.Hit]) -> str:
    return "held" if any(hit.action == "hold" for hit in hits) else "posted"


def _decision_record(
    *,
    transfer_id: int | None,
    transfer_type: str,
    actor: str,
    from_account_id: int | None,
    to_account_id: int | None,
    amount_paise: int,
    inputs: dict,
    trace: rules.DecisionTrace | None,
    final_decision: str,
    rejection_code: str | None = None,
    rejection_reason: str | None = None,
) -> audit.DecisionRecord:
    return audit.DecisionRecord(
        transfer_id=transfer_id,
        transfer_type=transfer_type,
        actor=actor,
        from_account_id=from_account_id,
        to_account_id=to_account_id,
        amount_paise=amount_paise,
        inputs=inputs,
        rules_evaluated=list(trace.rules_evaluated) if trace else [],
        rule_params=dict(trace.rule_params) if trace else {},
        rules_hit=trace.hit_dicts() if trace else [],
        final_decision=final_decision,
        rejection_code=rejection_code,
        rejection_reason=rejection_reason,
        fallback_used=trace.fallback_used if trace else False,
        fallback_reason=trace.fallback_reason if trace else None,
        fallback_threshold_paise=trace.fallback_threshold_paise if trace else None,
    )


async def _record_failure(
    conn: AsyncConnection,
    *,
    exc: Exception,
    transfer_type: str,
    actor: str,
    from_account_id: int | None,
    to_account_id: int | None,
    amount_paise: int,
    inputs: dict,
    trace: rules.DecisionTrace | None,
) -> None:
    if isinstance(exc, DomainError):
        final_decision, code, reason = "rejected", exc.code, exc.message
    else:
        final_decision, code, reason = "error", type(exc).__name__, str(exc)[:500]
    await audit.defer_or_record_idle(
        conn,
        _decision_record(
            transfer_id=None,
            transfer_type=transfer_type,
            actor=actor,
            from_account_id=from_account_id,
            to_account_id=to_account_id,
            amount_paise=amount_paise,
            inputs=inputs,
            trace=trace,
            final_decision=final_decision,
            rejection_code=code,
            rejection_reason=reason,
        ),
    )


async def top_up(
    conn: AsyncConnection, *, user_id: int, wallet_id: int, amount: int, note: str | None = None
) -> dict:
    """Money enters from the outside world: cash_in -> wallet."""
    actor = f"user:{user_id}"
    cash_in: int | None = None
    trace: rules.DecisionTrace | None = None
    inputs: dict = {
        "transfer_type": "topup",
        "source_id": None,
        "source_user_id": None,
        "destination_id": wallet_id,
        "amount_paise": amount,
    }
    try:
        async with conn.transaction():
            await _set_context(conn, actor)
            cash_in = await _system_account_id(conn, "cash_in")
            inputs["source_id"] = cash_in
            accounts = await _lock_accounts(conn, [cash_in, wallet_id])

            wallet = accounts.get(wallet_id)
            _require_own_wallet(wallet, user_id)
            _require_active(wallet)

            trace = await _evaluate_risk(
                conn, rules.Payment("topup", cash_in, None, wallet_id, amount)
            )
            transfer = await _insert_transfer(
                conn,
                type_="topup",
                status=_status_for(trace.hits),
                amount=amount,
                source_id=cash_in,
                destination_id=wallet_id,
                initiated_by=actor,
                note=note,
            )
            if transfer["status"] == "posted":
                await _move_money(conn, transfer)
                await _record_money_movement(conn, "topup", [transfer])
            await _flag(conn, transfer["id"], trace.hits)
            await audit.record(
                conn,
                _decision_record(
                    transfer_id=transfer["id"],
                    transfer_type="topup",
                    actor=actor,
                    from_account_id=cash_in,
                    to_account_id=wallet_id,
                    amount_paise=amount,
                    inputs=inputs,
                    trace=trace,
                    final_decision=transfer["status"],
                ),
            )
            return transfer
    except Exception as exc:
        await _record_failure(
            conn,
            exc=exc,
            transfer_type="topup",
            actor=actor,
            from_account_id=cash_in,
            to_account_id=wallet_id,
            amount_paise=amount,
            inputs=inputs,
            trace=trace,
        )
        raise


async def pay(
    conn: AsyncConnection,
    *,
    user_id: int,
    from_wallet_id: int,
    to_wallet_id: int,
    amount: int,
    note: str | None = None,
) -> dict:
    """Wallet to wallet (p2p)."""
    actor = f"user:{user_id}"
    trace: rules.DecisionTrace | None = None
    inputs: dict = {
        "transfer_type": "p2p",
        "source_id": from_wallet_id,
        "source_user_id": user_id,
        "destination_id": to_wallet_id,
        "amount_paise": amount,
    }
    try:
        if from_wallet_id == to_wallet_id:
            raise DomainError("SAME_WALLET", "source and destination wallets must differ")

        async with conn.transaction():
            await _set_context(conn, actor)
            accounts = await _lock_accounts(conn, [from_wallet_id, to_wallet_id])

            source = accounts.get(from_wallet_id)
            _require_own_wallet(source, user_id)
            destination = accounts.get(to_wallet_id)
            if destination is None or destination.kind != "user_wallet":
                raise DomainError("PAYEE_NOT_FOUND", "destination wallet not found", 404)
            _require_active(source)
            _require_active(destination)
            _require_funds(source, amount)

            kyc_status = await _read_kyc_status(conn, source.user_id)
            trace = await _evaluate_risk(
                conn,
                rules.Payment("p2p", from_wallet_id, user_id, to_wallet_id, amount),
                kyc_status,
            )
            transfer = await _insert_transfer(
                conn,
                type_="p2p",
                status=_status_for(trace.hits),
                amount=amount,
                source_id=from_wallet_id,
                destination_id=to_wallet_id,
                initiated_by=actor,
                note=note,
            )
            if transfer["status"] == "posted":
                await _move_money(conn, transfer)
                await _record_money_movement(conn, "transfer", [transfer])
            await _flag(conn, transfer["id"], trace.hits)
            await audit.record(
                conn,
                _decision_record(
                    transfer_id=transfer["id"],
                    transfer_type="p2p",
                    actor=actor,
                    from_account_id=from_wallet_id,
                    to_account_id=to_wallet_id,
                    amount_paise=amount,
                    inputs=inputs,
                    trace=trace,
                    final_decision=transfer["status"],
                ),
            )
            return transfer
    except Exception as exc:
        await _record_failure(
            conn,
            exc=exc,
            transfer_type="p2p",
            actor=actor,
            from_account_id=from_wallet_id,
            to_account_id=to_wallet_id,
            amount_paise=amount,
            inputs=inputs,
            trace=trace,
        )
        raise


async def withdraw(
    conn: AsyncConnection,
    *,
    user_id: int,
    wallet_id: int,
    amount: int,
    fee: int,
    note: str | None = None,
) -> tuple[dict, dict | None]:
    """Money leaves: wallet -> cash_out, plus a linked wallet -> fee_revenue transfer.

    Both are written in one transaction, so there is never a withdrawal without its fee.
    The rules judge the withdrawn amount, not the fee.
    """
    actor = f"user:{user_id}"
    cash_out: int | None = None
    trace: rules.DecisionTrace | None = None
    inputs: dict = {
        "transfer_type": "withdrawal",
        "source_id": wallet_id,
        "source_user_id": user_id,
        "destination_id": None,
        "amount_paise": amount,
        "fee_paise": fee,
    }
    try:
        async with conn.transaction():
            await _set_context(conn, actor)
            cash_out = await _system_account_id(conn, "cash_out")
            inputs["destination_id"] = cash_out
            fee_revenue = await _system_account_id(conn, "fee_revenue")
            ids = [wallet_id, cash_out] + ([fee_revenue] if fee else [])
            accounts = await _lock_accounts(conn, ids)

            wallet = accounts.get(wallet_id)
            _require_own_wallet(wallet, user_id)
            _require_active(wallet)
            _require_funds(wallet, amount + fee)

            kyc_status = await _read_kyc_status(conn, wallet.user_id)
            trace = await _evaluate_risk(
                conn,
                rules.Payment("withdrawal", wallet_id, user_id, cash_out, amount),
                kyc_status,
            )
            status = _status_for(trace.hits)  # the fee is held and released with its withdrawal
            withdrawal = await _insert_transfer(
                conn,
                type_="withdrawal",
                status=status,
                amount=amount,
                source_id=wallet_id,
                destination_id=cash_out,
                initiated_by=actor,
                note=note,
            )
            if status == "posted":
                await _move_money(conn, withdrawal)
            fee_transfer = None
            if fee:
                fee_transfer = await _insert_transfer(
                    conn,
                    type_="fee",
                    status=status,
                    amount=fee,
                    source_id=wallet_id,
                    destination_id=fee_revenue,
                    initiated_by=actor,
                    parent_transfer_id=withdrawal["id"],
                )
                if status == "posted":
                    await _move_money(conn, fee_transfer)
            if status == "posted":
                await _record_money_movement(
                    conn, "withdrawal", [withdrawal, *([fee_transfer] if fee_transfer else [])]
                )
            await _flag(conn, withdrawal["id"], trace.hits)
            await audit.record(
                conn,
                _decision_record(
                    transfer_id=withdrawal["id"],
                    transfer_type="withdrawal",
                    actor=actor,
                    from_account_id=wallet_id,
                    to_account_id=cash_out,
                    amount_paise=amount,
                    inputs=inputs,
                    trace=trace,
                    final_decision=withdrawal["status"],
                ),
            )
            return withdrawal, fee_transfer
    except Exception as exc:
        await _record_failure(
            conn,
            exc=exc,
            transfer_type="withdrawal",
            actor=actor,
            from_account_id=wallet_id,
            to_account_id=cash_out,
            amount_paise=amount,
            inputs=inputs,
            trace=trace,
        )
        raise


async def reverse(
    conn: AsyncConnection, *, transfer_id: int, actor: str, reason: str | None = None
) -> dict:
    """Undo a posted transfer with a new transfer in the opposite direction.

    History is never edited: the original keeps its entries and is marked 'reversed'.
    Lock order is the original transfer row first, then the accounts by id. Only this
    function locks transfer rows, so it cannot deadlock against the payments above.
    """
    async with conn.transaction():
        await _set_context(conn, actor, reason or "")
        cur = await conn.execute(
            "SELECT id, type, status, amount, from_account_id, to_account_id "
            "  FROM transfers WHERE id = %s FOR UPDATE",
            (transfer_id,),
        )
        original = await cur.fetchone()
        if original is None:
            raise DomainError("TRANSFER_NOT_FOUND", "transfer not found", 404)
        if original["status"] == "reversed":
            raise DomainError("ALREADY_REVERSED", "transfer is already reversed", 409)
        if original["status"] != "posted" or original["type"] == "reversal":
            raise DomainError(
                "NOT_REVERSIBLE", "only a posted, non-reversal transfer can be undone"
            )

        source_id = original["to_account_id"]
        destination_id = original["from_account_id"]
        accounts = await _lock_accounts(conn, [source_id, destination_id])
        # A correction is allowed on a frozen wallet, but it still cannot overdraw one.
        _require_funds(accounts[source_id], original["amount"])

        reversal = await _insert_transfer(
            conn,
            type_="reversal",
            status="posted",
            amount=original["amount"],
            source_id=source_id,
            destination_id=destination_id,
            initiated_by=actor,
            note=reason,
            reverses_transfer_id=transfer_id,
        )
        await _move_money(conn, reversal)
        await conn.execute("UPDATE transfers SET status = 'reversed' WHERE id = %s", (transfer_id,))
        await _record_money_movement(conn, "reversal", [reversal])
        return reversal


async def _lock_held(conn: AsyncConnection, transfer_id: int) -> list[dict]:
    """The held transfer and, for a withdrawal, its held fee: locked, parent first.

    Only admin actions lock transfer rows, and always before account rows, so a release
    cannot deadlock against a payment, and two admins cannot act on one transfer at once.
    """
    cur = await conn.execute(
        f"SELECT {_TRANSFER_COLUMNS} FROM transfers WHERE id = %s FOR UPDATE",  # noqa: S608
        (transfer_id,),
    )
    transfer = await cur.fetchone()
    if transfer is None:
        raise DomainError("TRANSFER_NOT_FOUND", "transfer not found", 404)
    if transfer["type"] == "fee":
        raise DomainError("NOT_REVIEWABLE", "a fee is released or rejected with its withdrawal")
    if transfer["status"] != "held":
        raise DomainError("NOT_HELD", f"transfer is {transfer['status']}, not held", 409)
    cur = await conn.execute(
        f"SELECT {_TRANSFER_COLUMNS} FROM transfers "  # noqa: S608
        " WHERE parent_transfer_id = %s AND status = 'held' ORDER BY id FOR UPDATE",
        (transfer_id,),
    )
    return [transfer, *await cur.fetchall()]


async def _set_status(conn: AsyncConnection, transfer_id: int, status: str) -> dict:
    cur = await conn.execute(
        "UPDATE transfers SET status = %(status)s::transfer_status, "  # noqa: S608
        "       posted_at = CASE WHEN %(status)s::transfer_status = 'posted' THEN now() END "
        f" WHERE id = %(id)s RETURNING {_TRANSFER_COLUMNS}",
        {"status": status, "id": transfer_id},
    )
    return await cur.fetchone()


async def release(
    conn: AsyncConnection, *, transfer_id: int, actor: str, reason: str | None = None
) -> dict:
    """Post a held transfer: lock, check the balance again, then move the money.

    The rules are not run again: releasing is the admin's decision to override them. If the
    money has been spent in the meantime, the transfer is rejected instead.
    """
    async with conn.transaction():
        await _set_context(conn, actor, reason or "")
        held = await _lock_held(conn, transfer_id)
        ids = {t[side] for t in held for side in ("from_account_id", "to_account_id")}
        accounts = await _lock_accounts(conn, sorted(ids))
        for account in accounts.values():
            _require_active(account)

        source = accounts[held[0]["from_account_id"]]
        total = sum(t["amount"] for t in held)
        if source.kind == "user_wallet" and source.balance < total:
            await _set_context(conn, actor, "INSUFFICIENT_FUNDS")
            rejected = [await _set_status(conn, t["id"], "rejected") for t in held]
            return rejected[0]

        posted = []
        for t in held:
            row = await _set_status(conn, t["id"], "posted")
            await _move_money(conn, row)
            posted.append(row)
        await _record_money_movement(conn, "release", posted)
        return posted[0]


async def reject(
    conn: AsyncConnection, *, transfer_id: int, actor: str, reason: str | None = None
) -> dict:
    """Refuse a held transfer. No money ever moved, so there is nothing to undo."""
    async with conn.transaction():
        await _set_context(conn, actor, reason or "")
        held = await _lock_held(conn, transfer_id)
        rejected = [await _set_status(conn, t["id"], "rejected") for t in held]
        return rejected[0]
