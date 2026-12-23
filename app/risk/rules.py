"""The fraud rules. They decide; the LLM only explains afterwards.

`evaluate` runs inside the transfer's transaction, after the wallet rows are locked, so two
payments from one wallet cannot both slip under a limit. Each rule is one read, and its
thresholds come from `risk_rules.params`.

A held transfer counts towards the velocity and daily limits; a rejected one does not.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from psycopg import AsyncConnection

# "Today" for the daily limit.
BUSINESS_TZ = "Asia/Kolkata"

# Money a user sends out. Fees and reversals are not the user's own decision.
OUTGOING = ("p2p", "withdrawal")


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


@dataclass(frozen=True)
class DecisionTrace:
    """Everything needed to audit a risk-rule evaluation, even when no rules fired."""

    rules_evaluated: list[str]
    rule_params: dict[str, dict]
    hits: list[Hit]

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


async def evaluate_with_trace(conn: AsyncConnection, payment: Payment) -> DecisionTrace:
    """Every enabled rule matching this payment type, its params snapshot, and its hits."""
    cur = await conn.execute(
        "SELECT code, action, params FROM risk_rules WHERE enabled ORDER BY code"
    )
    rules_evaluated: list[str] = []
    rule_params: dict[str, dict] = {}
    hits: list[Hit] = []
    for rule in await cur.fetchall():
        code = rule["code"]
        types, check = CHECKS[code]
        if payment.type not in types:
            continue
        rules_evaluated.append(code)
        rule_params[code] = {"action": rule["action"], "params": rule["params"]}
        details = await check(conn, payment, rule["params"])
        if details is not None:
            hits.append(Hit(code, rule["action"], details))
    return DecisionTrace(rules_evaluated=rules_evaluated, rule_params=rule_params, hits=hits)


async def evaluate(conn: AsyncConnection, payment: Payment) -> list[Hit]:
    """Every enabled rule that this payment trips."""
    return (await evaluate_with_trace(conn, payment)).hits
