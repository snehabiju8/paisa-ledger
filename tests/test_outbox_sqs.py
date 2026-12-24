import asyncio
import json
import os
import uuid

import psycopg
import pytest

from app import outbox
from tests.dbutil import query
from tests.helpers import make_wallet, pay, top_up


@pytest.fixture(autouse=True)
def isolate_outbox_sqs():
    with psycopg.connect(os.environ["OWNER_DATABASE_URL"], autocommit=True) as conn:
        conn.execute("DELETE FROM notifications")
        conn.execute("DELETE FROM notification_receipts")
        conn.execute("DELETE FROM outbox_events")

    sqs = outbox.sqs_client()
    queue_url, dlq_url = outbox.ensure_queues(sqs)
    sqs.set_queue_attributes(
        QueueUrl=queue_url,
        Attributes={"VisibilityTimeout": "0"},
    )
    try:
        for queue in (queue_url, dlq_url):
            while True:
                messages = sqs.receive_message(
                    QueueUrl=queue,
                    MaxNumberOfMessages=10,
                    WaitTimeSeconds=1,
                ).get("Messages", [])
                if not messages:
                    break
                for message in messages:
                    sqs.delete_message(
                        QueueUrl=queue,
                        ReceiptHandle=message["ReceiptHandle"],
                    )
        sqs.set_queue_attributes(
            QueueUrl=queue_url,
            Attributes={"VisibilityTimeout": "30"},
        )
        yield
    finally:
        sqs.set_queue_attributes(
            QueueUrl=queue_url,
            Attributes={"VisibilityTimeout": "30"},
        )


async def test_transfer_is_published_consumed_and_notified(client):
    source = await make_wallet(client)
    destination = await make_wallet(client)
    funded = await top_up(client, source, 5_000)
    assert funded.status_code == 201, funded.text
    payment = await pay(client, source, destination, 1_000)
    assert payment.status_code == 201, payment.text
    transfer_id = payment.json()["id"]
    event_id = query(
        "SELECT event_id FROM outbox_events WHERE payload @> %s::jsonb",
        json.dumps({"transfers": [{"id": transfer_id}]}),
    )[0][0]

    sqs = outbox.sqs_client()
    queue_url, _ = outbox.ensure_queues(sqs)

    for _ in range(100):
        await outbox.publish_pending(sqs)
        status = query("SELECT status FROM outbox_events WHERE event_id = %s", event_id)[0][0]
        if status == "published":
            break
    else:
        raise AssertionError(f"outbox event {event_id} was not published")

    for _ in range(100):
        result = await outbox.consume_once(sqs)
        receipt = query("SELECT count(*) FROM notification_receipts WHERE event_id = %s", event_id)[
            0
        ][0]
        if receipt:
            break
        if result is None:
            await asyncio.sleep(0.1)
    else:
        raise AssertionError(f"outbox event {event_id} was not consumed")

    [notification] = query(
        "SELECT event_type, payload FROM notifications WHERE event_id = %s", event_id
    )
    assert notification[0] == "money_movement"
    assert [row["id"] for row in notification[1]["transfers"]] == [transfer_id]

    event = query("SELECT event_type, payload FROM outbox_events WHERE event_id = %s", event_id)[0]
    duplicate_body = json.dumps(
        {
            "event_id": str(event_id),
            "event_type": event[0],
            "payload": event[1],
        },
        separators=(",", ":"),
    )
    sqs.send_message(QueueUrl=queue_url, MessageBody=duplicate_body)
    duplicate = await outbox.consume_once(sqs)

    assert duplicate == {"status": "duplicate", "event_id": str(event_id)}
    assert query("SELECT count(*) FROM notifications WHERE event_id = %s", event_id)[0][0] == 1


async def test_repeated_consumer_failure_moves_message_to_dlq():
    sqs = outbox.sqs_client()
    queue_url, dlq_url = outbox.ensure_queues(sqs)
    sqs.set_queue_attributes(
        QueueUrl=queue_url,
        Attributes={"VisibilityTimeout": "0"},
    )
    poison_body = json.dumps(
        {
            "event_id": str(uuid.uuid4()),
            "event_type": "not-a-money-event",
            "payload": {},
        }
    )
    sqs.send_message(QueueUrl=queue_url, MessageBody=poison_body)

    for _ in range(8):
        result = await outbox.consume_once(sqs)
        if result and result["status"] == "failed":
            sqs.change_message_visibility(
                QueueUrl=queue_url,
                ReceiptHandle=result["receipt_handle"],
                VisibilityTimeout=0,
            )
        dead_letter = sqs.receive_message(
            QueueUrl=dlq_url,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=1,
        ).get("Messages", [])
        if dead_letter:
            break
    else:
        raise AssertionError("consumer failure did not reach the SQS dead-letter queue")

    assert dead_letter[0]["Body"] == poison_body
    sqs.delete_message(QueueUrl=dlq_url, ReceiptHandle=dead_letter[0]["ReceiptHandle"])
    sqs.set_queue_attributes(
        QueueUrl=queue_url,
        Attributes={"VisibilityTimeout": "30"},
    )
