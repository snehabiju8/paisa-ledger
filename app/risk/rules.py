"""The fraud rules. They decide; the LLM only explains afterwards.

`evaluate` runs inside the transfer's transaction, after the wallet rows are locked, so two
payments from one wallet cannot both slip under a limit. Each rule is one read, and its
thresholds come from `risk_rules.params`.

A held transfer counts towards the velocity and daily limits; a rejected one does not.
"""

import math
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field

from psycopg import AsyncConnection

# "Today" for the daily limit.
BUSINESS_TZ = "Asia/Kolkata"

# Money a user sends out. Fees and reversals are not the user's own decision.
OUTGOING = ("p2p", "withdrawal")

# Sentinel flag code stored in risk_rules/risk_flags for fallback holds; never executed.
FALLBACK_RULE_CODE = "RISK_CHECK_FALLBACK"

# Active (monotonic deadline seconds, total budget ms) during evaluate_with_trace().
_budget_var: ContextVar[tuple[float, int] | None] = ContextVar("risk_budget", default=None)


class RiskCheckTimeout(Exception):
    """The overall time budget for risk-rule evaluation was exhausted."""


async def _enforce_budget(conn: AsyncConnection) -> None:
    budget = _budget_var.get()
    if budget is None:
        return
    deadline_s, total_ms = budget
    remaining_ms = math.ceil((deadline_s - time.monotonic()) * 1000)
    if remaining_ms <= 0:
        raise RiskCheckTimeout(f"risk check budget of {total_ms}ms exceeded")
    await conn.execute("SELECT set_config('statement_timeout', %s, true)", (f"{remaining_ms}ms",))


@dataclass(frozen=True)
class Payment:
    type: str
    source_id: int
    source_user_id: int | None  # None for a top-up, whose source is cash_in
    destination_id: int
    amount: int


@dataclass(frozen=True)
class Hit:
    code: str
    action: str  # "hold" or "flag"
    details: dict


@dataclass
class DecisionTrace:
    """Everything needed to audit a risk-rule evaluation, even when no rules fired."""

    rules_evaluated: list[str] = field(default_factory=list)
    rule_params: dict[str, dict] = field(default_factory=dict)
    hits: list[Hit] = field(default_factory=list)
    fallback_used: bool = False
    fallback_reason: str | None = None
    fallback_threshold_paise: int | None = None

    def hit_dicts(self) -> list[dict]:
        return [{"code": h.code, "action": h.action, "details": h.details} for h in self.hits]


async def _large_amount(conn: AsyncConnection, p: Payment, params: dict) -> dict | None:
    if p.amount <= params["threshold_paise"]:
        return None
    return {"amount_paise": p.amount, "threshold_paise": params["threshold_paise"]}


async def _velocity(conn: AsyncConnection, p: Payment, params: dict) -> dict | None:
    # transfers(from_account_id, created_at)
    cur = await conn.execute(
        "SELECT count(*) AS n FROM transfers "
        " WHERE from_account_id = %s AND created_at > now() - make_interval(mins => %s) "
        "   AND type IN ('p2p', 'withdrawal') AND status <> 'rejected'",
        (p.source_id, params["window_minutes"]),
    )
    count = (await cur.fetchone())["n"] + 1  # including this one
    if count <= params["max_count"]:
        return None
    return {"count": count, **params}


async def _new_payee_high_value(conn: AsyncConnection, p: Payment, params: dict) -> dict | None:
    if p.amount <= params["threshold_paise"]:
        return None
    # transfers(from_account_id, created_at) INCLUDE (amount, to_account_id)
    await _enforce_budget(conn)
    cur = await conn.execute(
        "SELECT EXISTS (SELECT 1 FROM transfers "
        "  WHERE from_account_id = %s AND to_account_id = %s "
        "    AND status IN ('posted', 'reversed')) AS paid_before",
        (p.source_id, p.destination_id),
    )
    if (await cur.fetchone())["paid_before"]:
        return None
    return {"amount_paise": p.amount, "threshold_paise": params["threshold_paise"]}


async def _kyc_daily_limit(conn: AsyncConnection, p: Payment, params: dict) -> dict | None:
    # The limit is per user, across wallets, and only one of them is locked. So an
    # unverified user's row is locked too, which queues that user's payments. NO KEY UPDATE
    # does not block the foreign key checks of other writers. Every account lock is already
    # held by now, so whoever holds this row never waits for a wallet: no deadlock.
    cur = await conn.execute(
        "SELECT kyc_status FROM users WHERE id = %s AND kyc_status <> 'verified' FOR NO KEY UPDATE",
        (p.source_user_id,),
    )
    user = await cur.fetchone()
    if user is None:
        return None
    # transfers(from_account_id, created_at) INCLUDE (amount, to_account_id)
    await _enforce_budget(conn)
    cur = await conn.execute(
        "SELECT coalesce(sum(amount), 0)::bigint AS sent FROM transfers "
        " WHERE from_account_id IN (SELECT id FROM accounts WHERE user_id = %(user)s) "
        "   AND created_at >= date_trunc('day', now(), %(tz)s) "
        "   AND type IN ('p2p', 'withdrawal') AND status <> 'rejected'",
        {"user": p.source_user_id, "tz": BUSINESS_TZ},
    )
    total = (await cur.fetchone())["sent"] + p.amount
    if total <= params["limit_paise"]:
        return None
    return {
        "today_paise": total,
        "limit_paise": params["limit_paise"],
        "kyc_status": user["kyc_status"],
    }


Check = Callable[[AsyncConnection, Payment, dict], Awaitable[dict | None]]

# code -> (the transfer types it applies to, the check)
CHECKS: dict[str, tuple[tuple[str, ...], Check]] = {
    "LARGE_AMOUNT": (("topup", *OUTGOING), _large_amount),
    "VELOCITY": (OUTGOING, _velocity),
    "NEW_PAYEE_HIGH_VALUE": (("p2p",), _new_payee_high_value),
    "KYC_DAILY_LIMIT": (OUTGOING, _kyc_daily_limit),
}


async def evaluate_with_trace(
    conn: AsyncConnection,
    payment: Payment,
    *,
    draft: DecisionTrace | None = None,
    timeout_ms: int | None = None,
) -> DecisionTrace:
    """Every enabled rule matching this payment type, its params snapshot, and its hits.

    When `draft` is supplied, each rule and any hit are recorded immediately after that
    rule completes, so partial progress survives if a later rule times out or fails.
    When `timeout_ms` is supplied, each SQL statement tightens `statement_timeout` to
    the remaining overall monotonic budget.
    """
    trace = draft if draft is not None else DecisionTrace()
    token = (
        _budget_var.set((time.monotonic() + timeout_ms / 1000.0, timeout_ms))
        if timeout_ms is not None
        else None
    )
    try:
        if timeout_ms is None:
            await _evaluate_rules(conn, payment, trace)
        else:
            # A statement timeout aborts the current transaction. Isolate rule reads so
            # rolling back the savepoint restores both the transaction and SET LOCAL state.
            async with conn.transaction():
                cur = await conn.execute("SELECT current_setting('statement_timeout') AS timeout")
                previous_timeout = (await cur.fetchone())["timeout"]
                await _evaluate_rules(conn, payment, trace)
                await _enforce_budget(conn)
                await conn.execute(
                    "SELECT set_config('statement_timeout', %s, true)", (previous_timeout,)
                )
        return trace
    finally:
        if token is not None:
            _budget_var.reset(token)


async def _evaluate_rules(conn: AsyncConnection, payment: Payment, trace: DecisionTrace) -> None:
    await _enforce_budget(conn)
    cur = await conn.execute(
        "SELECT code, action, params FROM risk_rules  WHERE enabled AND code <> %s ORDER BY code",
        (FALLBACK_RULE_CODE,),
    )
    for rule in await cur.fetchall():
        code = rule["code"]
        if code not in CHECKS:
            continue
        types, check = CHECKS[code]
        if payment.type not in types:
            continue
        await _enforce_budget(conn)
        details = await check(conn, payment, rule["params"])
        trace.rules_evaluated.append(code)
        trace.rule_params[code] = {"action": rule["action"], "params": rule["params"]}
        if details is not None:
            trace.hits.append(Hit(code, rule["action"], details))


async def evaluate(conn: AsyncConnection, payment: Payment) -> list[Hit]:
    """Every enabled rule that this payment trips."""
    return (await evaluate_with_trace(conn, payment)).hits
