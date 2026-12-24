-- migrate:up
-- Claim tokens fence stale publishers; consumer receipts and notifications commit together.

ALTER TABLE outbox_events
    ADD COLUMN claim_token uuid;

CREATE TABLE notification_receipts (
    event_id    uuid        PRIMARY KEY REFERENCES outbox_events (event_id),
    received_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE notifications (
    event_id    uuid        PRIMARY KEY REFERENCES notification_receipts (event_id),
    event_type  text        NOT NULL,
    payload     jsonb       NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at  timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- migrate:down
DROP TABLE notifications;
DROP TABLE notification_receipts;
ALTER TABLE outbox_events DROP COLUMN claim_token;
