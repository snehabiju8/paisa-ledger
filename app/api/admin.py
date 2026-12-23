import logging
from typing import Literal

from fastapi import APIRouter, Depends, Query
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from app.api.schemas import (
    HeldTransferOut,
    HeldTransfersOut,
    PathId,
    ReasonRequest,
    ReconRunOut,
    RuleOut,
    RuleUpdate,
    TransferOut,
)
from app.auth import require_admin
from app.db import get_pool
from app.errors import DomainError
from app.idempotency import IdempotentRequest, require_idempotency_key, run_once
from app.ledger import transfer_service
from app.recon import runner
from app.risk.params import PARAMS

log = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])


@router.post("/transfers/{transfer_id}/reverse", status_code=201, response_model=TransferOut)
async def reverse_transfer(
    transfer_id: PathId,
    body: ReasonRequest | None = None,
    actor: str = Depends(require_admin),
    idem: IdempotentRequest = Depends(require_idempotency_key),
):
    request = body or ReasonRequest()  # no body and {} are the same request

    async def operation(conn):
        reversal = await transfer_service.reverse(
            conn, transfer_id=transfer_id, actor=actor, reason=request.reason
        )
        return TransferOut.from_row(reversal), reversal["id"]

    return await run_once(idem, caller="admin", body=request, operation=operation)


async def _review(action, transfer_id: int, body, actor: str, idem: IdempotentRequest):
    request = body or ReasonRequest()

    async def operation(conn):
        transfer = await action(conn, transfer_id=transfer_id, actor=actor, reason=request.reason)
        return TransferOut.from_row(transfer), transfer["id"]

    return await run_once(
        idem, caller="admin", body=request, operation=operation, success_status=200
    )


@router.post("/transfers/{transfer_id}/release", response_model=TransferOut)
async def release_transfer(
    transfer_id: PathId,
    body: ReasonRequest | None = None,
    actor: str = Depends(require_admin),
    idem: IdempotentRequest = Depends(require_idempotency_key),
):
    """Post a held transfer. If the wallet can no longer cover it, the answer has
    `status: "rejected"` and nothing moved."""
    return await _review(transfer_service.release, transfer_id, body, actor, idem)


@router.post("/transfers/{transfer_id}/reject", response_model=TransferOut)
async def reject_transfer(
    transfer_id: PathId,
    body: ReasonRequest | None = None,
    actor: str = Depends(require_admin),
    idem: IdempotentRequest = Depends(require_idempotency_key),
):
    return await _review(transfer_service.reject, transfer_id, body, actor, idem)


@router.get("/transfers", response_model=HeldTransfersOut, dependencies=[Depends(require_admin)])
async def review_queue(status: Literal["held"] = "held", limit: int = Query(50, ge=1, le=200)):
    """Held transfers, oldest first, with what each rule saw. A withdrawal's fee is not
    listed: it follows its withdrawal."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT t.id, t.type, t.status, t.amount, t.from_account_id, t.to_account_id, "
            "       t.note, t.parent_transfer_id, t.reverses_transfer_id, t.created_at, "
            "       t.posted_at, "
            "       coalesce((SELECT jsonb_agg(jsonb_build_object("
            "             'rule_code', f.rule_code, 'action', f.action, 'details', f.details, "
            "             'explanation', f.explanation, 'llm_label', f.llm_label) "
            "             ORDER BY f.rule_code) "
            "           FROM risk_flags f WHERE f.transfer_id = t.id), '[]') AS flags "
            "  FROM transfers t "
            " WHERE t.status = 'held' AND t.type <> 'fee' "
            " ORDER BY t.created_at, t.id LIMIT %s",
            (limit,),
        )
        rows = await cur.fetchall()
    return HeldTransfersOut(
        transfers=[
            HeldTransferOut(**TransferOut.from_row(row).model_dump(), flags=row["flags"])
            for row in rows
        ]
    )


@router.patch("/risk-rules/{code}", response_model=RuleOut)
async def update_risk_rule(
    code: str,
    body: RuleUpdate,
    actor: str = Depends(require_admin),
):
    """Turn a rule on or off, or replace its thresholds. It applies to the next transfer."""
    if code not in PARAMS:
        raise DomainError("RULE_NOT_FOUND", "no such risk rule", 404)
    if body.enabled is None and body.params is None:
        raise DomainError("VALIDATION_ERROR", "give enabled, params or both", 400)
    params = None
    if body.params is not None:
        try:
            params = Jsonb(PARAMS[code].model_validate(body.params).model_dump())
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(p) for p in ("params", *first["loc"]))
            raise DomainError("VALIDATION_ERROR", f"{where}: {first['msg']}", 400) from exc
    async with get_pool().connection() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.actor', %s, true)", (actor,))
        cur = await conn.execute(
            "UPDATE risk_rules SET enabled = coalesce(%s, enabled), "
            "       params = coalesce(%s, params), updated_at = now() "
            " WHERE code = %s "
            "RETURNING code, description, action, enabled, params, updated_at",
            (body.enabled, params, code),
        )
        rule = await cur.fetchone()
    log.info("risk rule %s set to enabled=%s params=%s", code, rule["enabled"], rule["params"])
    return rule


@router.post("/reconciliation/run", status_code=201, response_model=ReconRunOut)
async def run_reconciliation(
    actor: str = Depends(require_admin),
    idem: IdempotentRequest = Depends(require_idempotency_key),
):
    """Reconcile now. The job commits in its own REPEATABLE READ transaction, apart from
    the key's: it moves no money, so running it again after a lost response is harmless."""

    async def operation(conn):
        try:
            run_id = await runner.reconcile(actor)
        except runner.AlreadyRunning as exc:
            raise DomainError(
                "RECON_ALREADY_RUNNING",
                "a reconciliation is already running, retry shortly",
                409,
                headers={"Retry-After": "5"},
                retryable=True,
            ) from exc
        return ReconRunOut(**await runner.load_run(conn, run_id)), None

    return await run_once(idem, caller="admin", body=None, operation=operation)


@router.get(
    "/reconciliation/runs/{run_id}",
    response_model=ReconRunOut,
    dependencies=[Depends(require_admin)],
)
async def get_reconciliation_run(run_id: PathId):
    async with get_pool().connection() as conn:
        run = await runner.load_run(conn, run_id)
    if run is None:
        raise DomainError("RECON_RUN_NOT_FOUND", "reconciliation run not found", 404)
    return run
