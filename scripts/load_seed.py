from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import httpx


API = os.environ.get("LOAD_API_URL", "http://localhost:18000")
OUT = Path(os.environ.get("LOAD_WALLETS_FILE", "docs/load-results/wallets.json"))
ADMIN = {"X-Admin-Token": "dev-admin-token"}
WALLET_COUNT = 200
FUNDS_PAise = 1_000_000
PAYMENT_PAise = 100


def idem(headers: dict | None = None) -> dict:
    return {**(headers or {}), "Idempotency-Key": str(uuid.uuid4())}


def post(client: httpx.Client, path: str, **kwargs) -> dict:
    response = client.post(path, **kwargs)
    response.raise_for_status()
    return response.json()


def main() -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(base_url=API, timeout=30.0) as client:
        health = client.get("/healthz")
        health.raise_for_status()

        rules = {
            "LARGE_AMOUNT": {"threshold_paise": 1_000_000_000_000},
            "VELOCITY": {"max_count": 100_000, "window_minutes": 10_080},
            "NEW_PAYEE_HIGH_VALUE": {"threshold_paise": 1_000_000_000_000},
            "KYC_DAILY_LIMIT": {"limit_paise": 1_000_000_000_000},
        }
        for code, params in rules.items():
            response = client.patch(
                f"/admin/risk-rules/{code}",
                json={"enabled": True, "params": params},
                headers=idem(ADMIN),
            )
            response.raise_for_status()

        wallets: list[dict[str, int]] = []
        for index in range(WALLET_COUNT):
            tag = uuid.uuid4()
            user = post(
                client,
                "/users",
                json={
                    "name": f"Load {index + 1}",
                    "email": f"{tag.hex}@load.example",
                    "phone": f"+91{tag.int % 10**12:012d}",
                },
                headers=idem(),
            )
            user_id = user["id"]
            wallet = post(
                client,
                f"/users/{user_id}/wallets",
                json={"label": f"load-{index + 1}"},
                headers=idem({"X-User-Id": str(user_id)}),
            )
            wallet_id = wallet["id"]
            post(
                client,
                f"/wallets/{wallet_id}/topup",
                json={"amount_paise": FUNDS_PAise},
                headers=idem({"X-User-Id": str(user_id)}),
            )
            wallets.append({"user_id": user_id, "wallet_id": wallet_id})

    OUT.write_text(json.dumps({"payment_paise": PAYMENT_PAise, "wallets": wallets}, indent=2))
    print(json.dumps({"wallet_count": len(wallets), "funded_paise_each": FUNDS_PAise}))


if __name__ == "__main__":
    main()
