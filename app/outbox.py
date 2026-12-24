"""Publish committed outbox events and consume them into durable notifications."""

import argparse
import asyncio
import json
import logging
import sys
import uuid

import boto3
from botocore.exceptions import ClientError
from psycopg.types.json import Jsonb

from app.config import get_settings
from app.db import close_pool, get_pool, open_pool

log = logging.getLogger("paisa.outbox")

QUEUE_NAME = "paisa-events"
DLQ_NAME = "paisa-events-dlq"
DLQ_MAX_RECEIVES = 3
CLAIM_SECONDS = 60
MAX_RETRY_SECONDS = 300
BATCH_SIZE = 20
PERMANENT_SQS_ERRORS = {"InvalidMessageContents", "InvalidParameterValue"}
_queue_urls: tuple[str, str] | None = None


def sqs_client():
    settings = get_settings()
    return boto3.client(
        "sqs",
        endpoint_url=settings.sqs_endpoint_url,
        region_name="us-east-1",
    )


def ensure_queues(client) -> tuple[str, str]:
    global _queue_urls
    if _queue_urls is not None:
        return _queue_urls
    dead_letter = client.create_queue(QueueName=DLQ_NAME)["QueueUrl"]
    dlq_arn = client.get_queue_attributes(QueueUrl=dead_letter, AttributeNames=["QueueArn"])[
        "Attributes"
    ]["QueueArn"]
    queue = client.create_queue(
        QueueName=QUEUE_NAME,
        Attributes={
            "VisibilityTimeout": "30",
            "RedrivePolicy": json.dumps(
                {
                    "deadLetterTargetArn": dlq_arn,
                    "maxReceiveCount": str(DLQ_MAX_RECEIVES),
                }
            ),
        },
    )["QueueUrl"]
    _queue_urls = (queue, dead_letter)
    return _queue_urls


async def _claim_events() -> list[dict]:
    claimed = []
    async with get_pool().connection() as conn, conn.transaction():
        cursor = await conn.execute(
            "SELECT id, event_id, event_type, payload, attempt_count "
            "FROM outbox_events WHERE status = 'pending' "
            "AND available_at <= clock_timestamp() "
            "AND (locked_until IS NULL OR locked_until <= clock_timestamp()) "
            "ORDER BY id FOR UPDATE SKIP LOCKED LIMIT %s",
            (BATCH_SIZE,),
        )
        for row in await cursor.fetchall():
            token = uuid.uuid4()
            await conn.execute(
                "UPDATE outbox_events SET locked_until = "
                "clock_timestamp() + make_interval(secs => %s), "
                "claim_token = %s, attempt_count = attempt_count + 1 "
                "WHERE id = %s",
                (CLAIM_SECONDS, token, row["id"]),
            )
            claimed.append({**row, "claim_token": token, "attempt_count": row["attempt_count"] + 1})
    return claimed


async def _mark_published(event: dict) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE outbox_events SET status = 'published', published_at = clock_timestamp(), "
            "locked_until = NULL, claim_token = NULL, last_error = NULL "
            "WHERE id = %s AND claim_token = %s",
            (event["id"], event["claim_token"]),
        )


async def _retry_or_dead(event: dict, error: Exception, *, permanent: bool) -> None:
    status = "dead" if permanent else "pending"
    retry_seconds = min(2 ** min(event["attempt_count"] - 1, 30), MAX_RETRY_SECONDS)
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE outbox_events SET status = %s, "
            "available_at = CASE WHEN %s = 'pending' "
            "THEN clock_timestamp() + make_interval(secs => %s) ELSE available_at END, "
            "locked_until = NULL, claim_token = NULL, last_error = %s "
            "WHERE id = %s AND claim_token = %s",
            (
                status,
                status,
                retry_seconds,
                f"{type(error).__name__}: {error}"[:1000],
                event["id"],
                event["claim_token"],
            ),
        )


def _permanent_send_error(error: Exception) -> bool:
    return isinstance(error, ClientError) and (
        error.response.get("Error", {}).get("Code") in PERMANENT_SQS_ERRORS
    )


async def publish_pending(client=None) -> int:
    client = client or sqs_client()
    queue_url, _ = await asyncio.to_thread(ensure_queues, client)
    events = await _claim_events()
    for event in events:
        try:
            body = json.dumps(
                {
                    "event_id": str(event["event_id"]),
                    "event_type": event["event_type"],
                    "payload": event["payload"],
                },
                separators=(",", ":"),
            )
            await asyncio.to_thread(client.send_message, QueueUrl=queue_url, MessageBody=body)
        except Exception as error:
            permanent = _permanent_send_error(error) or isinstance(error, (TypeError, ValueError))
            await _retry_or_dead(event, error, permanent=permanent)
            if permanent:
                log.error("outbox event %s cannot be sent: %s", event["event_id"], error)
            else:
                log.warning("SQS send failed for outbox event %s: %s", event["event_id"], error)
        else:
            await _mark_published(event)
    return len(events)


def _validate_message(message: dict) -> tuple[uuid.UUID, str, dict]:
    try:
        body = json.loads(message["Body"])
        event_id = uuid.UUID(body["event_id"])
        event_type = body["event_type"]
        payload = body["payload"]
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise ValueError(f"invalid outbox message: {error}") from error
    if (
        event_type != "money_movement"
        or not isinstance(payload, dict)
        or payload.get("action") not in {"topup", "transfer", "withdrawal", "reversal", "release"}
        or not isinstance(payload.get("transfers"), list)
        or not payload["transfers"]
    ):
        raise ValueError("invalid money-movement event payload")
    return event_id, event_type, payload


async def _save_notification(event_id: uuid.UUID, event_type: str, payload: dict) -> bool:
    async with get_pool().connection() as conn, conn.transaction():
        cursor = await conn.execute(
            "INSERT INTO notification_receipts (event_id) VALUES (%s) "
            "ON CONFLICT DO NOTHING RETURNING event_id",
            (event_id,),
        )
        if await cursor.fetchone() is None:
            return False
        await conn.execute(
            "INSERT INTO notifications (event_id, event_type, payload) VALUES (%s, %s, %s)",
            (event_id, event_type, Jsonb(payload)),
        )
    return True


async def consume_once(client=None) -> dict | None:
    client = client or sqs_client()
    queue_url, _ = await asyncio.to_thread(ensure_queues, client)
    response = await asyncio.to_thread(
        client.receive_message,
        QueueUrl=queue_url,
        MaxNumberOfMessages=1,
        WaitTimeSeconds=1,
        AttributeNames=["ApproximateReceiveCount"],
    )
    messages = response.get("Messages", [])
    if not messages:
        return None

    message = messages[0]
    try:
        event_id, event_type, payload = _validate_message(message)
        inserted = await _save_notification(event_id, event_type, payload)
    except Exception:
        log.exception(
            "outbox message processing failed (receive count %s)",
            message.get("Attributes", {}).get("ApproximateReceiveCount"),
        )
        return {"status": "failed", "receipt_handle": message["ReceiptHandle"]}

    await asyncio.to_thread(
        client.delete_message,
        QueueUrl=queue_url,
        ReceiptHandle=message["ReceiptHandle"],
    )
    return {
        "status": "processed" if inserted else "duplicate",
        "event_id": str(event_id),
    }


async def publisher_loop() -> None:
    while True:
        try:
            await publish_pending()
        except Exception:
            log.exception("outbox publisher iteration failed")
        await asyncio.sleep(1)


async def consumer_loop() -> None:
    while True:
        try:
            await consume_once()
        except Exception:
            log.exception("outbox consumer iteration failed")


async def replay_dead_event(event_id: uuid.UUID) -> bool:
    async with get_pool().connection() as conn:
        cursor = await conn.execute(
            "UPDATE outbox_events SET status = 'pending', available_at = clock_timestamp(), "
            "last_error = NULL, locked_until = NULL, claim_token = NULL "
            "WHERE event_id = %s AND status = 'dead' RETURNING event_id",
            (event_id,),
        )
        return await cursor.fetchone() is not None


async def _cli() -> int:
    parser = argparse.ArgumentParser(description="Manage transactional outbox events")
    subparsers = parser.add_subparsers(dest="command", required=True)
    replay_parser = subparsers.add_parser("replay", help="requeue a permanently unsendable event")
    replay_parser.add_argument("event_id", type=uuid.UUID)
    args = parser.parse_args()

    await open_pool()
    try:
        if not await replay_dead_event(args.event_id):
            print(f"No dead outbox event found for {args.event_id}", file=sys.stderr)
            return 1
        print(f"Requeued outbox event {args.event_id}")
        return 0
    finally:
        await close_pool()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_cli()))
