from __future__ import annotations

import json
import os

import psycopg


OWNER_URL = os.environ.get(
    "LOAD_OWNER_DATABASE_URL",
    "postgresql://ledger_owner:owner@localhost:5544/paisa_load",
)


def fetch_one(conn: psycopg.Connection, sql: str, params: tuple = ()) -> dict:
    cur = conn.execute(sql, params)
    row = cur.fetchone()
    columns = [description.name for description in cur.description]
    return dict(zip(columns, row))


def main() -> None:
    with psycopg.connect(OWNER_URL) as conn:
        stored_negative = conn.execute(
            "SELECT count(*) AS count FROM accounts "
            "WHERE kind = 'user_wallet' AND balance < 0"
        ).fetchone()[0]
        ledger_negative = conn.execute(
            "SELECT count(*) AS count FROM ("
            "  SELECT a.id, coalesce(sum(CASE direction WHEN 'credit' THEN amount "
            "                             ELSE -amount END), 0) AS balance "
            "  FROM accounts a LEFT JOIN ledger_entries e ON e.account_id = a.id "
            "  WHERE a.kind = 'user_wallet' GROUP BY a.id"
            ") x WHERE balance < 0"
        ).fetchone()[0]
        debits = conn.execute(
            "SELECT coalesce(sum(amount), 0)::bigint FROM ledger_entries "
            "WHERE direction = 'debit'"
        ).fetchone()[0]
        credits = conn.execute(
            "SELECT coalesce(sum(amount), 0)::bigint FROM ledger_entries "
            "WHERE direction = 'credit'"
        ).fetchone()[0]
        p2p_counts = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT status, count(*) FROM transfers WHERE type = 'p2p' GROUP BY status"
            ).fetchall()
        }
        keys_applied_twice = conn.execute(
            "SELECT count(*) FROM ("
            "  SELECT scope, key "
            "  FROM idempotency_keys "
            "  WHERE transfer_id IS NOT NULL "
            "  GROUP BY scope, key, transfer_id "
            "  HAVING count(*) > 1"
            ") x"
        ).fetchone()[0]
        one_key_multiple_transfers = conn.execute(
            "SELECT count(*) FROM ("
            "  SELECT scope, key "
            "  FROM idempotency_keys "
            "  WHERE transfer_id IS NOT NULL "
            "  GROUP BY scope, key HAVING count(DISTINCT transfer_id) > 1"
            ") x"
        ).fetchone()[0]
        replay_keys = conn.execute(
            "SELECT count(*) FROM idempotency_keys "
            "WHERE status = 'completed' AND response_code = 201"
        ).fetchone()[0]
        outbox_events = conn.execute(
            "SELECT count(*) FROM outbox_events"
        ).fetchone()[0]

    result = {
        "database": "paisa_load",
        "negative_user_wallet_stored": stored_negative,
        "negative_user_wallet_ledger": ledger_negative,
        "debits_paise": debits,
        "credits_paise": credits,
        "p2p_posted": p2p_counts.get("posted", 0),
        "p2p_held": p2p_counts.get("held", 0),
        "idempotency_keys_completed": replay_keys,
        "idempotency_keys_applied_twice": keys_applied_twice,
        "one_idempotency_key_multiple_transfers": one_key_multiple_transfers,
        "outbox_events": outbox_events,
    }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
