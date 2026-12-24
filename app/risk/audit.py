"""Append-only recording for transfer risk decisions.

Committed decisions (`posted` / `held`) are written inside the transfer transaction so
they commit atomically with the transfer.

Rejected and error attempts (`rejected` / `error`) always have `transfer_id = NULL` and
are recorded *after* the transaction has ended and its connection and locks are released,
so a request never acquires a second pool connection while still holding one. Writing
that post-rollback row is best-effort: if it fails, the failure is logged and the
original response or error is still returned, meaning such an audit row can be lost.
"""

import logging
from contextvars import ContextVar
from dataclasses import dataclass, field

from psycopg import AsyncConnection
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from app.db import get_pool

log = logging.getLogger("paisa.audit")


@dataclass(frozen=True)
class DecisionRecord:
    transfer_id: int | None
    transfer_type: str
    actor: str
    from_account_id: int | None
    to_account_id: int | None
    amount_paise: int
    inputs: dict
    rules_evaluated: list[str] = field(default_factory=list)
    rule_params: dict[str, dict] = field(default_factory=dict)
    rules_hit: list[dict] = field(default_factory=list)
    final_decision: str = "rejected"
    rejection_code: str | None = None
    rejection_reason: str | None = None
    fallback_used: bool = False
    fallback_reason: str | None = None
    fallback_threshold_paise: int | None = None


pending_var: ContextVar[list[DecisionRecord] | None] = ContextVar(
    "pending_decision_audits", default=None
)

_INSERT_SQL = (
    "INSERT INTO risk_decision_audit ("
    "    transfer_id, transfer_type, actor, from_account_id, to_account_id, "
    "    amount_paise, inputs, rules_evaluated, rule_params, rules_hit, "
    "    final_decision, rejection_code, rejection_reason, "
    "    fallback_used, fallback_reason, fallback_threshold_paise"
    ") VALUES ("
    "    %s, %s, %s, %s, %s, "
    "    %s, %s, %s, %s, %s, "
    "    %s, %s, %s, "
    "    %s, %s, %s"
    ")"
)


async def record(conn: AsyncConnection, entry: DecisionRecord) -> None:
    """Insert one audit row using `conn`."""
    await conn.execute(
        _INSERT_SQL,
        (
            entry.transfer_id,
            entry.transfer_type,
            entry.actor,
            entry.from_account_id,
            entry.to_account_id,
            entry.amount_paise,
            Jsonb(entry.inputs),
            Jsonb(entry.rules_evaluated),
            Jsonb(entry.rule_params),
            Jsonb(entry.rules_hit),
            entry.final_decision,
            entry.rejection_code,
            entry.rejection_reason,
            entry.fallback_used,
            entry.fallback_reason,
            entry.fallback_threshold_paise,
        ),
    )


async def record_after_release(entry: DecisionRecord) -> None:
    """Best-effort insert after the caller's transaction and pool connection are released.

    If writing fails, the error is logged and swallowed so the original error or response
    is preserved (meaning this audit row can be lost).
    """
    try:
        async with get_pool().connection() as conn:
            await record(conn, entry)
    except Exception:
        log.exception(
            "failed to persist decision audit row (row lost): "
            "type=%s decision=%s code=%s actor=%s from=%s to=%s amount_paise=%s",
            entry.transfer_type,
            entry.final_decision,
            entry.rejection_code,
            entry.actor,
            entry.from_account_id,
            entry.to_account_id,
            entry.amount_paise,
        )


async def defer_or_record_idle(conn: AsyncConnection, entry: DecisionRecord) -> None:
    """Queue a rejected/error row until the connection is released, or write if `conn` is idle.

    Never acquires a second pool connection while `conn` is in use.
    """
    pending = pending_var.get()
    if pending is not None:
        pending.append(entry)
        return
    if conn.info.transaction_status == TransactionStatus.IDLE:
        try:
            await record(conn, entry)
        except Exception:
            log.exception(
                "failed to persist decision audit row (row lost): "
                "type=%s decision=%s code=%s actor=%s from=%s to=%s amount_paise=%s",
                entry.transfer_type,
                entry.final_decision,
                entry.rejection_code,
                entry.actor,
                entry.from_account_id,
                entry.to_account_id,
                entry.amount_paise,
            )
        return
    log.warning(
        "skipped rejected/error decision audit row while caller still holds a transaction: "
        "type=%s decision=%s code=%s actor=%s from=%s to=%s amount_paise=%s",
        entry.transfer_type,
        entry.final_decision,
        entry.rejection_code,
        entry.actor,
        entry.from_account_id,
        entry.to_account_id,
        entry.amount_paise,
    )
