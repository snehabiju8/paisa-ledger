-- migrate:up
-- Events are committed atomically with the ledger movement that produced them.

CREATE TABLE outbox_events (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id       uuid        NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    event_type     text        NOT NULL,
    payload        jsonb       NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    status         text        NOT NULL DEFAULT 'pending'
                               CHECK (status IN ('pending', 'published', 'dead')),
    attempt_count  integer     NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    available_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
    locked_until   timestamptz,
    last_error     text,
    created_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
    published_at   timestamptz,
    CONSTRAINT outbox_published_at_matches_status CHECK (
        (status = 'published') = (published_at IS NOT NULL)
    )
);

CREATE INDEX outbox_events_pending_idx
    ON outbox_events (available_at, id) WHERE status = 'pending';

-- migrate:down
DROP TABLE outbox_events;
