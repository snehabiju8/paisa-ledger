"""Wallet reads and the two single-wallet money movements."""

import base64
from datetime import datetime

from fastapi import APIRouter, Depends, Query

from app.api.schemas import (
    AmountRequest,
    BalanceOut,
    PathId,
    StatementOut,
    TransferHistoryLine,
    TransferHistoryOut,
    TransferOut,
    WithdrawalOut,
)
from app.auth import MAX_ID, current_user
from app.config import get_settings
from app.db import get_pool
from app.errors import DomainError
from app.idempotency import IdempotentRequest, require_idempotency_key, run_once
from app.ledger import transfer_service

router = APIRouter(prefix="/wallets", tags=["wallets"])

# Newest first, served by ledger_entries(account_id, created_at DESC, id DESC).
_PAGE = (
    "SELECT e.id AS entry_id, e.transfer_id, t.type, t.status, e.direction, "
    "       e.amount AS amount_paise, "
    "       CASE WHEN e.direction = 'debit' THEN t.to_account_id "
    "            ELSE t.from_account_id END AS counterparty_wallet_id, "
    "       t.note, e.created_at "
    "  FROM ledger_entries e JOIN transfers t ON t.id = e.transfer_id "
    " WHERE e.account_id = %s "
)
_ORDER = " ORDER BY e.created_at DESC, e.id DESC "
# OFFSET reads and throws away every row before the page.
PAGE_BY_OFFSET = _PAGE + _ORDER + " LIMIT %s OFFSET %s"
# A cursor starts the index scan right after the last row already seen.
PAGE_BY_CURSOR = _PAGE + " AND (e.created_at, e.id) < (%s, %s) " + _ORDER + " LIMIT %s"


def encode_cursor(created_at: datetime, entry_id: int) -> str:
    return base64.urlsafe_b64encode(f"{created_at.isoformat()}|{entry_id}".encode()).decode()


def decode_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        stamp, entry_id = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
        created_at, last_id = datetime.fromisoformat(stamp), int(entry_id)
        if created_at.tzinfo is None or not 0 < last_id <= MAX_ID:
            raise ValueError
    except ValueError as exc:  # also covers bad base64 and bad UTF-8
        raise DomainError("INVALID_CURSOR", "cursor is not one this API issued", 400) from exc
    return created_at, last_id


async def _own_wallet(conn, wallet_id: int, user_id: int) -> dict:
    cur = await conn.execute(
        "SELECT id, currency, balance FROM accounts "
        " WHERE id = %s AND user_id = %s AND kind = 'user_wallet'",
        (wallet_id, user_id),
    )
    wallet = await cur.fetchone()
    if wallet is None:
        raise DomainError("WALLET_NOT_FOUND", "wallet not found", 404)
    return wallet


@router.post("/{wallet_id}/topup", status_code=201, response_model=TransferOut)
async def top_up(
    wallet_id: PathId,
    body: AmountRequest,
    caller: int = Depends(current_user),
    idem: IdempotentRequest = Depends(require_idempotency_key),
):
    async def operation(conn):
        transfer = await transfer_service.top_up(
            conn, user_id=caller, wallet_id=wallet_id, amount=body.amount_paise, note=body.note
        )
        return TransferOut.from_row(transfer), transfer["id"]

    return await run_once(idem, caller=caller, body=body, operation=operation)


@router.post("/{wallet_id}/withdraw", status_code=201, response_model=WithdrawalOut)
async def withdraw(
    wallet_id: PathId,
    body: AmountRequest,
    caller: int = Depends(current_user),
    idem: IdempotentRequest = Depends(require_idempotency_key),
):
    async def operation(conn):
        withdrawal, fee = await transfer_service.withdraw(
            conn,
            user_id=caller,
            wallet_id=wallet_id,
            amount=body.amount_paise,
            fee=get_settings().withdrawal_fee_paise,
            note=body.note,
        )
        result = WithdrawalOut(
            **TransferOut.from_row(withdrawal).model_dump(),
            fee=TransferOut.from_row(fee) if fee else None,
        )
        return result, withdrawal["id"]

    return await run_once(idem, caller=caller, body=body, operation=operation)


@router.get("/{wallet_id}/balance", response_model=BalanceOut)
async def balance(wallet_id: PathId, caller: int = Depends(current_user)):
    async with get_pool().connection() as conn:
        wallet = await _own_wallet(conn, wallet_id, caller)
    return BalanceOut(
        wallet_id=wallet_id, currency=wallet["currency"], balance_paise=wallet["balance"]
    )


@router.get("/{wallet_id}/statement", response_model=StatementOut)
async def statement(
    wallet_id: PathId,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=MAX_ID),
    cursor: str | None = Query(None, max_length=200),
    caller: int = Depends(current_user),
):
    """Newest first. Page with `offset`, or pass back `next_cursor`, which stays fast at
    any depth and does not shift when new entries arrive."""
    if cursor is not None and offset:
        raise DomainError("VALIDATION_ERROR", "use either cursor or offset, not both", 400)
    after = decode_cursor(cursor) if cursor is not None else None
    async with get_pool().connection() as conn:
        await _own_wallet(conn, wallet_id, caller)
        # one extra row tells us whether there is a next page
        if after:
            cur = await conn.execute(PAGE_BY_CURSOR, (wallet_id, *after, limit + 1))
        else:
            cur = await conn.execute(PAGE_BY_OFFSET, (wallet_id, limit + 1, offset))
        rows = await cur.fetchall()
    page, more = rows[:limit], len(rows) > limit
    return StatementOut(
        wallet_id=wallet_id,
        limit=limit,
        offset=offset,
        entries=page,
        next_offset=offset + limit if more and not after else None,
        next_cursor=encode_cursor(page[-1]["created_at"], page[-1]["entry_id"]) if more else None,
    )


@router.get("/{wallet_id}/history", response_model=TransferHistoryOut)
async def transfer_history(
    wallet_id: PathId,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=MAX_ID),
    caller: int = Depends(current_user),
):
    """Read owned wallet history. Held/rejected rows remain visible to the sender, not recipient."""
    async with get_pool().connection() as conn:
        await _own_wallet(conn, wallet_id, caller)
        cur = await conn.execute(
            "SELECT id, type, status, amount, from_account_id, to_account_id, note, "
            "       created_at "
            "  FROM transfers "
            " WHERE from_account_id = %s "
            "    OR (to_account_id = %s AND status IN ('posted', 'reversed')) "
            " ORDER BY created_at DESC, id DESC "
            " LIMIT %s OFFSET %s",
            (wallet_id, wallet_id, limit + 1, offset),
        )
        rows = await cur.fetchall()

    page = rows[:limit]
    entries = [
        TransferHistoryLine(
            entry_id=row["id"],
            transfer_id=row["id"],
            type=row["type"],
            status=row["status"],
            direction="debit" if row["from_account_id"] == wallet_id else "credit",
            amount_paise=row["amount"],
            counterparty_wallet_id=(
                row["to_account_id"]
                if row["from_account_id"] == wallet_id
                else row["from_account_id"]
            ),
            note=row["note"],
            created_at=row["created_at"],
        )
        for row in page
    ]
    return TransferHistoryOut(
        wallet_id=wallet_id,
        limit=limit,
        offset=offset,
        entries=entries,
        next_offset=offset + limit if len(rows) > limit else None,
    )
