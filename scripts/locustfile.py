from __future__ import annotations

import json
import os
import random
import threading
import uuid
from pathlib import Path

from locust import HttpUser, between, events, task


WALLETS_FILE = Path("/load/results/wallets.json")
DATA = json.loads(WALLETS_FILE.read_text())
WALLETS = DATA["wallets"]
AMOUNT = DATA["payment_paise"]
REPLAY_PROBABILITY = 0.10

_seen: dict[str, bool] = {}
_seen_lock = threading.Lock()
_counters = {
    "posted": 0,
    "held": 0,
    "failed": 0,
    "wallet_busy": 0,
    "idempotency_replay": 0,
    "idempotency_in_progress": 0,
}
_counter_lock = threading.Lock()


def increment(name: str) -> None:
    with _counter_lock:
        _counters[name] += 1


@events.test_stop.add_listener
def save_counters(environment, **kwargs) -> None:
    label = os.environ.get("LOCUST_RUN_LABEL", "unknown")
    out = Path("/load/results") / f"{label}-counters.json"
    out.write_text(json.dumps(_counters, indent=2))


class TransferUser(HttpUser):
    wait_time = between(0.05, 0.15)

    def on_start(self) -> None:
        self.replays = [
            self._new_replay()
            for _ in range(20)
        ]

    def _new_replay(self) -> dict:
        source = random.choice(WALLETS)
        destination = random.choice(WALLETS)
        while destination["wallet_id"] == source["wallet_id"]:
            destination = random.choice(WALLETS)
        return {
            "key": str(uuid.uuid4()),
            "source": source,
            "destination": destination,
        }

    @task
    def payment(self) -> None:
        replay = random.random() < REPLAY_PROBABILITY
        if replay:
            fixed = random.choice(self.replays)
            source = fixed["source"]
            destination = fixed["destination"]
            key = fixed["key"]
            with _seen_lock:
                already_seen = _seen.get(key, False)
                _seen[key] = True
        else:
            source = random.choice(WALLETS)
            destination = random.choice(WALLETS)
            while destination["wallet_id"] == source["wallet_id"]:
                destination = random.choice(WALLETS)
            key = str(uuid.uuid4())
            already_seen = False

        body = {
            "from_wallet_id": source["wallet_id"],
            "to_wallet_id": destination["wallet_id"],
            "amount_paise": AMOUNT,
        }
        headers = {
            "X-User-Id": str(source["user_id"]),
            "Idempotency-Key": key,
        }
        with self.client.post(
            "/transfers",
            json=body,
            headers=headers,
            name="POST /transfers [idempotency replay]" if replay else "POST /transfers",
            catch_response=True,
        ) as response:
            try:
                payload = response.json()
                code = payload.get("code") if isinstance(payload, dict) else None
            except Exception:
                payload, code = {}, None

            if response.status_code == 201:
                if payload.get("status") == "posted":
                    increment("posted")
                elif payload.get("status") == "held":
                    increment("held")
                if replay and already_seen:
                    increment("idempotency_replay")
                    return
                response.success()
            elif response.status_code == 409 and code == "WALLET_BUSY":
                increment("wallet_busy")
                response.failure("WALLET_BUSY")
            elif replay and response.status_code == 409 and code == "IDEMPOTENCY_KEY_IN_PROGRESS":
                increment("idempotency_in_progress")
                response.success()
            else:
                increment("failed")
                response.failure(f"{response.status_code}: {code or response.text[:120]}")
