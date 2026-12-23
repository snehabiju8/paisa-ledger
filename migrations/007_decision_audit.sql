-- migrate:up
-- Append-only decision and rule-change audit logs.
--
-- risk_decision_audit records one row per transfer risk evaluation or attempt:
--   - posted / held decisions are inserted inside the transfer transaction (atomic).
--   - rejected / error attempts are inserted after the transaction ends and its
--     connection and locks are released (best-effort: if that write fails, the failure
--     is logged and the original error is returned, so such a row can be lost).
--
-- risk_rule_audit_log is written only by a SECURITY DEFINER trigger on risk_rules.

CREATE TABLE risk_decision_audit (
    id              bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transfer_id     bigint      REFERENCES transfers (id),
    transfer_type   text        NOT NULL CHECK (transfer_type IN ('topup', 'p2p', 'withdrawal')),
    actor           text        NOT NULL,
    from_account_id bigint,     -- nullable, no FK: rejected probes may name unknown wallets
    to_account_id   bigint,     -- nullable, no FK: rejected probes may name unknown wallets
    amount_paise    bigint      NOT NULL,
    inputs          jsonb       NOT NULL DEFAULT '{}',
    rules_evaluated jsonb       NOT NULL DEFAULT '[]',
    rule_params     jsonb       NOT NULL DEFAULT '{}',
    rules_hit       jsonb       NOT NULL DEFAULT '[]',
    final_decision  text        NOT NULL CHECK (final_decision IN ('posted', 'held', 'rejected', 'error')),
    rejection_code  text,
    rejection_reason text,
    created_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT risk_decision_audit_transfer_id_matches_decision CHECK (
        (final_decision IN ('posted', 'held') AND transfer_id IS NOT NULL)
        OR (final_decision IN ('rejected', 'error') AND transfer_id IS NULL)
    ),
    CONSTRAINT risk_decision_audit_lists_are_arrays CHECK (
        jsonb_typeof(rules_evaluated) = 'array'
        AND jsonb_typeof(rule_params) = 'object'
        AND jsonb_typeof(rules_hit) = 'array'
        AND jsonb_typeof(inputs) = 'object'
    )
);

CREATE INDEX risk_decision_audit_transfer_idx
    ON risk_decision_audit (transfer_id) WHERE transfer_id IS NOT NULL;
CREATE INDEX risk_decision_audit_time_idx
    ON risk_decision_audit (created_at DESC, id DESC);

CREATE TRIGGER risk_decision_audit_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON risk_decision_audit
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();

CREATE TABLE risk_rule_audit_log (
    id          bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    rule_code   text        NOT NULL REFERENCES risk_rules (code),
    changed_by  text        NOT NULL,
    reason      text,
    old_enabled boolean     NOT NULL,
    new_enabled boolean     NOT NULL,
    old_params  jsonb       NOT NULL,
    new_params  jsonb       NOT NULL,
    old_action  text        NOT NULL,
    new_action  text        NOT NULL,
    changed_at  timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX risk_rule_audit_log_rule_time_idx
    ON risk_rule_audit_log (rule_code, changed_at DESC, id DESC);

CREATE TRIGGER risk_rule_audit_log_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON risk_rule_audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();

-- Falls back to current_user when app.actor is unset (e.g. ops scripts or test fixtures).
-- API edits always set app.actor explicitly inside their transaction.
CREATE FUNCTION audit_risk_rule_change() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    actor text := coalesce(nullif(current_setting('app.actor', true), ''), current_user);
BEGIN
    IF OLD.enabled IS NOT DISTINCT FROM NEW.enabled
       AND OLD.params IS NOT DISTINCT FROM NEW.params
       AND OLD.action IS NOT DISTINCT FROM NEW.action THEN
        RETURN NULL;
    END IF;
    INSERT INTO risk_rule_audit_log (
        rule_code, changed_by, reason,
        old_enabled, new_enabled,
        old_params, new_params,
        old_action, new_action
    ) VALUES (
        NEW.code, actor, nullif(current_setting('app.reason', true), ''),
        OLD.enabled, NEW.enabled,
        OLD.params, NEW.params,
        OLD.action, NEW.action
    );
    RETURN NULL;
END
$$;

CREATE TRIGGER risk_rules_audit
    AFTER UPDATE ON risk_rules
    FOR EACH ROW EXECUTE FUNCTION audit_risk_rule_change();

-- Least privilege: ledger_app may append decisions (never mutate/delete them) and
-- cannot write risk_rule_audit_log directly (only the SECURITY DEFINER trigger can).
REVOKE UPDATE, DELETE, TRUNCATE ON risk_decision_audit FROM ledger_app;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON risk_rule_audit_log FROM ledger_app;

-- migrate:down
DROP TRIGGER risk_rules_audit ON risk_rules;
DROP FUNCTION audit_risk_rule_change();
DROP TRIGGER risk_rule_audit_log_append_only ON risk_rule_audit_log;
DROP TABLE risk_rule_audit_log;
DROP TRIGGER risk_decision_audit_append_only ON risk_decision_audit;
DROP TABLE risk_decision_audit;
