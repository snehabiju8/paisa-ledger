"""Exactly-once writes: every POST carries an Idempotency-Key, and runs like this.

1. BEGIN.
2. INSERT the key, ON CONFLICT DO NOTHING. This is the first write of the transaction.
   - A row was inserted: we own this request.
   - No row: another request already used the key. Had it still been running, this INSERT
     would have waited on its unique index entry until it committed or rolled back. So the
     saved response is there to replay, unless the body differs, which is refused.
3. SAVEPOINT, run the operation, RELEASE. A business error (DomainError) rolls back to the
   savepoint, so nothing moved, and becomes the saved response.
4. Save the response on the key.
5. COMMIT. The key, the money and the saved response become visible together.

Any other error rolls back the whole transaction, key included, so the client can retry
with the same key. A committed key is therefore always 'completed'. The nightly job
deletes keys older than KEY_TTL.
"""

import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Header, Request
from fastapi.responses import JSONResponse
from psycopg import AsyncConnection, errors
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from app.db import get_pool
from app.errors import DomainError, error_body
from app.risk import audit

# How long a duplicate waits for the request that holds the key before giving up.
KEY_WAIT_TIMEOUT = "5s"
# How long a key is remembered. A retry after this runs as a new request.
KEY_TTL = "24 hours"

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)

# An operation returns its response and, if it created one, the transfer's id.
Operation = Callable[[AsyncConnection], Awaitable[tuple[BaseModel, int | None]]]


@dataclass(frozen=True)
class IdempotentRequest:
    key: UUID
    method: str
    path: str

    def fingerprint(self, body: BaseModel | None) -> str:
        """SHA-256 of method, path and the validated body as canonical JSON.

        Hashing the validated model, not the raw bytes, means that key order, whitespace
        and an omitted optional field do not turn a retry into a "different" request.
        """
        payload = body.model_dump(mode="json") if body else None
        canonical = json.dumps(
            [self.method, self.path, payload], sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(canonical.encode()).hexdigest()


async def require_idempotency_key(
    request: Request, idempotency_key: Annotated[str | None, Header()] = None
) -> IdempotentRequest:
    if idempotency_key is None:
        raise DomainError(
            "IDEMPOTENCY_KEY_REQUIRED", "Idempotency-Key header with a UUID is required", 400
        )
    if not _UUID.fullmatch(idempotency_key):
        raise DomainError("IDEMPOTENCY_KEY_INVALID", "Idempotency-Key must be a UUID", 400)
    return IdempotentRequest(UUID(idempotency_key), request.method, request.url.path)


def _in_progress() -> DomainError:
    return DomainError(
        "IDEMPOTENCY_KEY_IN_PROGRESS",
        "a request with this Idempotency-Key is still running, retry shortly",
        409,
        headers={"Retry-After": "1"},
    )


def _scope(caller: int | Literal["admin", "public"]) -> str:
    return f"user:{caller}" if isinstance(caller, int) else caller


async def saved_response(
    request: IdempotentRequest, *, caller: int | Literal["admin", "public"], body: BaseModel | None
) -> JSONResponse | None:
    """The stored answer if this key has already completed, else None.

    For an endpoint that does something slow before `run_once` (calling the LLM), so that a
    retry does not repeat it. Nothing is claimed: `run_once` still decides.
    """
    scope = _scope(caller)
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT 1 FROM idempotency_keys WHERE scope = %s AND key = %s", (scope, request.key)
        )
        if await cur.fetchone() is None:
            return None
        return await _replay(conn, scope, request.key, request.fingerprint(body))


async def run_once(
    request: IdempotentRequest,
    *,
    caller: int | Literal["admin", "public"],
    body: BaseModel | None,
    operation: Operation,
    success_status: int = 201,
) -> JSONResponse:
    """Run `operation` once per (caller, key) and answer every retry with its response."""
    user_id = caller if isinstance(caller, int) else None
    scope = _scope(caller)
    request_hash = request.fingerprint(body)

    pending: list[audit.DecisionRecord] = []
    token = audit.pending_var.set(pending)
    try:
        async with get_pool().connection() as conn, conn.transaction():
            await conn.execute("SELECT set_config('lock_timeout', %s, true)", (KEY_WAIT_TIMEOUT,))
            try:
                cur = await conn.execute(
                    "INSERT INTO idempotency_keys "
                    "    (user_id, scope, key, method, path, request_hash) "
                    "VALUES (%s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (scope, key) DO NOTHING RETURNING id",
                    (user_id, scope, request.key, request.method, request.path, request_hash),
                )
            except errors.LockNotAvailable as exc:
                raise _in_progress() from exc
            except errors.ForeignKeyViolation as exc:
                raise DomainError("USER_NOT_FOUND", "user not found", 404) from exc
            claimed = await cur.fetchone()
            if claimed is None:
                return await _replay(conn, scope, request.key, request_hash)

            try:
                async with conn.transaction():  # SAVEPOINT: undoes the work, keeps the key
                    result, transfer_id = await operation(conn)
                status_code, response = success_status, result.model_dump(mode="json")
            except DomainError as exc:
                if exc.retryable:
                    raise  # the whole transaction rolls back, so the key stays free
                status_code, response = exc.status_code, error_body(exc.code, exc.message)
                transfer_id = None

            cur = await conn.execute(
                "UPDATE idempotency_keys SET status = 'completed', response_code = %s, "
                "       response_body = %s, transfer_id = %s "
                " WHERE id = %s RETURNING response_body",
                (status_code, Jsonb(response), transfer_id, claimed["id"]),
            )
            # Answer with what was stored, not with `response`: jsonb reorders object keys,
            # and a replay should be byte for byte the same as the first answer.
            stored = (await cur.fetchone())["response_body"]

        # Outside the block: the client hears nothing until COMMIT has succeeded.
        return JSONResponse(stored, status_code=status_code)
    finally:
        audit.pending_var.reset(token)
        # Transaction has ended and `conn` has been returned to the pool.
        for entry in pending:
            await audit.record_after_release(entry)


async def delete_expired(conn: AsyncConnection) -> int:
    """Forget keys older than the retry window. Returns how many were deleted."""
    cur = await conn.execute(
        "DELETE FROM idempotency_keys WHERE created_at < now() - %s::interval", (KEY_TTL,)
    )
    return cur.rowcount


async def _replay(conn: AsyncConnection, scope: str, key: UUID, request_hash: str) -> JSONResponse:
    cur = await conn.execute(
        "SELECT request_hash, status, response_code, response_body "
        "  FROM idempotency_keys WHERE scope = %s AND key = %s",
        (scope, key),
    )
    saved = await cur.fetchone()
    # A missing row means it was cleaned up between the two statements.
    if saved is None or saved["status"] != "completed":
        raise _in_progress()
    if saved["request_hash"] != request_hash:
        raise DomainError(
            "IDEMPOTENCY_KEY_REUSED", "this Idempotency-Key was used for a different request"
        )
    return JSONResponse(saved["response_body"], status_code=saved["response_code"])
