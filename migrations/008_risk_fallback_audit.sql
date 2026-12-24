-- migrate:up
-- Risk-check timeout/failure fallback audit fields and immutable RISK_CHECK_FALLBACK flag rule.

ALTER TABLE risk_decision_audit
    ADD COLUMN fallback_used boolean NOT NULL DEFAULT false,
    ADD COLUMN fallback_reason text,
    ADD COLUMN fallback_threshold_paise bigint,
    ADD CONSTRAINT risk_decision_audit_fallback_fields CHECK (
        fallback_used OR (fallback_reason IS NULL AND fallback_threshold_paise IS NULL)
    );

CREATE INDEX risk_decision_audit_fallback_idx
    ON risk_decision_audit (created_at DESC, id DESC) WHERE fallback_used;

-- Register RISK_CHECK_FALLBACK so held transfers appear with a visible flag in
-- GET /admin/transfers?status=held. It can never be enabled, altered, or run as a rule.
ALTER TABLE risk_rules DROP CONSTRAINT risk_rules_code_check;
ALTER TABLE risk_rules ADD CONSTRAINT risk_rules_code_check CHECK (
    code IN (
        'LARGE_AMOUNT', 'VELOCITY', 'NEW_PAYEE_HIGH_VALUE', 'KYC_DAILY_LIMIT',
        'RISK_CHECK_FALLBACK'
    )
);

INSERT INTO risk_rules (code, description, action, enabled, params) VALUES (
    'RISK_CHECK_FALLBACK',
    'Fallback hold when risk-rule evaluation times out or fails',
    'hold',
    false,
    '{}'
);

ALTER TABLE risk_rules ADD CONSTRAINT risk_rules_fallback_immutable CHECK (
    code <> 'RISK_CHECK_FALLBACK'
    OR (enabled = false AND action = 'hold' AND params = '{}'::jsonb)
);

-- migrate:down
DELETE FROM risk_flags WHERE rule_code = 'RISK_CHECK_FALLBACK';
DELETE FROM risk_rules WHERE code = 'RISK_CHECK_FALLBACK';
ALTER TABLE risk_rules DROP CONSTRAINT risk_rules_fallback_immutable;
ALTER TABLE risk_rules DROP CONSTRAINT risk_rules_code_check;
ALTER TABLE risk_rules ADD CONSTRAINT risk_rules_code_check CHECK (
    code IN ('LARGE_AMOUNT', 'VELOCITY', 'NEW_PAYEE_HIGH_VALUE', 'KYC_DAILY_LIMIT')
);

DROP INDEX risk_decision_audit_fallback_idx;
ALTER TABLE risk_decision_audit
    DROP CONSTRAINT risk_decision_audit_fallback_fields,
    DROP COLUMN fallback_threshold_paise,
    DROP COLUMN fallback_reason,
    DROP COLUMN fallback_used;
