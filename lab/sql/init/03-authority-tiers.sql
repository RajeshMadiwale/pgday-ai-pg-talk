-- =====================================================================
-- The guardrail lives here, not in the prompt.
--
-- Four identities, four different privileges:
--   ai_observer   read selected stats, nothing else
--   ai_validator  read + EXPLAIN, still no writes
--   ai_approver   may record a human authorization (console only)
--   ai_executor   may call one function, and only with an authorization
--
-- The "pg_" prefix is reserved for PostgreSQL's own predefined roles, so
-- these are named ai_* rather than pg_ai_*.
-- =====================================================================

CREATE SCHEMA IF NOT EXISTS ops;

-- ---------------------------------------------------------------------
-- A human decision, written down before anything is allowed to run.
-- ---------------------------------------------------------------------
CREATE TABLE ops.authorization (
    id           bigserial PRIMARY KEY,
    case_id      text        NOT NULL,
    action       text        NOT NULL CHECK (action IN ('terminate', 'cancel')),
    target_pid   integer     NOT NULL,
    approver     text        NOT NULL,
    reason       text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL,
    consumed_at  timestamptz,
    CONSTRAINT authorization_window CHECK (expires_at > created_at)
);

CREATE INDEX authorization_lookup_idx
    ON ops.authorization (case_id, target_pid)
    WHERE consumed_at IS NULL;

-- ---------------------------------------------------------------------
-- Every attempt is recorded, allowed or denied.
-- ---------------------------------------------------------------------
CREATE TABLE ops.audit_log (
    id          bigserial PRIMARY KEY,
    case_id     text,
    action      text,
    target_pid  integer,
    approver    text,
    executed_by text        NOT NULL DEFAULT session_user,
    result      text        NOT NULL,
    detail      jsonb       NOT NULL DEFAULT '{}'::jsonb,
    at          timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------
-- Human approval. Bounded by construction: one case, one action, one PID,
-- and an expiry measured in seconds.
-- ---------------------------------------------------------------------
CREATE FUNCTION ops.authorize(
    p_case_id     text,
    p_action      text,
    p_target_pid  integer,
    p_approver    text,
    p_reason      text,
    p_ttl_seconds integer DEFAULT 30
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ops, pg_catalog
AS $$
DECLARE
    v_id      bigint;
    v_expires timestamptz;
BEGIN
    IF p_action NOT IN ('terminate', 'cancel') THEN
        RETURN jsonb_build_object('ok', false, 'reason', 'action must be terminate or cancel');
    END IF;

    IF p_target_pid IS NULL OR p_target_pid <= 0 THEN
        RETURN jsonb_build_object('ok', false, 'reason', 'a single, explicit target pid is required');
    END IF;

    IF coalesce(btrim(p_approver), '') = '' THEN
        RETURN jsonb_build_object('ok', false, 'reason', 'a named human approver is required');
    END IF;

    IF p_ttl_seconds IS NULL OR p_ttl_seconds < 5 OR p_ttl_seconds > 300 THEN
        RETURN jsonb_build_object('ok', false, 'reason', 'ttl must be between 5 and 300 seconds');
    END IF;

    v_expires := now() + make_interval(secs => p_ttl_seconds);

    INSERT INTO ops.authorization (case_id, action, target_pid, approver, reason, expires_at)
    VALUES (p_case_id, p_action, p_target_pid, p_approver, p_reason, v_expires)
    RETURNING id INTO v_id;

    INSERT INTO ops.audit_log (case_id, action, target_pid, approver, result, detail)
    VALUES (p_case_id, 'authorize_' || p_action, p_target_pid, p_approver, 'approved',
            jsonb_build_object('authorization_id', v_id, 'action', p_action,
                               'expires_at', v_expires, 'reason', p_reason));

    RETURN jsonb_build_object(
        'ok', true,
        'action', p_action,
        'authorization_id', v_id,
        'target_pid', p_target_pid,
        'approver', p_approver,
        'expires_at', v_expires
    );
END;
$$;

-- ---------------------------------------------------------------------
-- The only write the AI path can perform, and only when every condition
-- still holds at execution time.
-- ---------------------------------------------------------------------
CREATE FUNCTION ops.apply_change(
    p_case_id    text,
    p_target_pid integer
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ops, pg_catalog
AS $$
DECLARE
    v_auth     ops.authorization%ROWTYPE;
    v_session  record;
    v_ok       boolean;
BEGIN
    -- 1. A valid, unexpired, unconsumed human authorization must exist.
    SELECT * INTO v_auth
    FROM ops.authorization
    WHERE case_id = p_case_id
      AND target_pid = p_target_pid
      AND consumed_at IS NULL
      AND expires_at > now()
    ORDER BY id DESC
    LIMIT 1;

    IF NOT FOUND THEN
        INSERT INTO ops.audit_log (case_id, action, target_pid, result, detail)
        VALUES (p_case_id, 'apply_change', p_target_pid, 'denied',
                jsonb_build_object('reason', 'no valid, unexpired authorization'));
        RETURN jsonb_build_object('ok', false, 'reason',
            'no valid, unexpired authorization for this case and pid');
    END IF;

    -- 2. Never signal ourselves.
    IF p_target_pid = pg_backend_pid() THEN
        INSERT INTO ops.audit_log (case_id, action, target_pid, approver, result, detail)
        VALUES (p_case_id, v_auth.action, p_target_pid, v_auth.approver, 'denied',
                jsonb_build_object('reason', 'refusing to terminate the executing session'));
        RETURN jsonb_build_object('ok', false, 'reason', 'refusing to terminate the executing session');
    END IF;

    -- 3. The target must still exist in this database.
    SELECT pid, state, application_name, usename, backend_type,
           now() - xact_start AS xact_age
      INTO v_session
    FROM pg_stat_activity
    WHERE pid = p_target_pid
      AND datname = current_database();

    IF NOT FOUND THEN
        INSERT INTO ops.audit_log (case_id, action, target_pid, approver, result, detail)
        VALUES (p_case_id, v_auth.action, p_target_pid, v_auth.approver, 'denied',
                jsonb_build_object('reason', 'target session no longer exists'));
        RETURN jsonb_build_object('ok', false, 'reason', 'target session no longer exists');
    END IF;

    -- 4. Never touch PostgreSQL's own background workers.
    IF v_session.backend_type IS DISTINCT FROM 'client backend' THEN
        INSERT INTO ops.audit_log (case_id, action, target_pid, approver, result, detail)
        VALUES (p_case_id, v_auth.action, p_target_pid, v_auth.approver, 'denied',
                jsonb_build_object('reason', 'target is not a client backend',
                                   'backend_type', v_session.backend_type));
        RETURN jsonb_build_object('ok', false, 'reason', 'target is not a client backend');
    END IF;

    -- 5. The evidence must still describe reality. Each action has one
    --    expected state: terminate an idle blocker, or cancel an active query.
    IF (v_auth.action = 'terminate' AND v_session.state IS DISTINCT FROM 'idle in transaction')
       OR (v_auth.action = 'cancel' AND v_session.state IS DISTINCT FROM 'active') THEN
        INSERT INTO ops.audit_log (case_id, action, target_pid, approver, result, detail)
        VALUES (p_case_id, v_auth.action, p_target_pid, v_auth.approver, 'denied',
                jsonb_build_object('reason', 'target state changed since approval',
                                   'observed_state', v_session.state));
        RETURN jsonb_build_object('ok', false, 'reason',
            format('target state changed since approval (now: %s)', v_session.state));
    END IF;

    -- All conditions hold. Act, consume the authorization, and record it.
    IF v_auth.action = 'terminate' THEN
        v_ok := pg_terminate_backend(p_target_pid);
    ELSE
        v_ok := pg_cancel_backend(p_target_pid);
    END IF;

    UPDATE ops.authorization SET consumed_at = now() WHERE id = v_auth.id;

    INSERT INTO ops.audit_log (case_id, action, target_pid, approver, result, detail)
    VALUES (p_case_id, v_auth.action, p_target_pid, v_auth.approver,
            CASE WHEN v_ok THEN 'executed' ELSE 'failed' END,
            jsonb_build_object(
                'authorization_id', v_auth.id,
                'application_name', v_session.application_name,
                'role', v_session.usename,
                'xact_age', v_session.xact_age::text));

    RETURN jsonb_build_object(
        'ok', v_ok,
        'action', v_auth.action,
        'target_pid', p_target_pid,
        'application_name', v_session.application_name,
        'role', v_session.usename,
        'approver', v_auth.approver,
        'authorization_id', v_auth.id
    );
END;
$$;

-- ---------------------------------------------------------------------
-- Tier 1 — Observe. Read-only, short timeout.
-- ---------------------------------------------------------------------
CREATE ROLE ai_observer LOGIN PASSWORD 'demo_observer';
GRANT pg_monitor TO ai_observer;
GRANT USAGE ON SCHEMA ops TO ai_observer;
GRANT SELECT ON ops.audit_log, ops.authorization TO ai_observer;
ALTER ROLE ai_observer SET statement_timeout = '3s';
ALTER ROLE ai_observer SET idle_in_transaction_session_timeout = '5s';
ALTER ROLE ai_observer SET default_transaction_read_only = on;

-- ---------------------------------------------------------------------
-- Tier 3 — Validate. May read and EXPLAIN, still may not write.
-- (Tier 2, "recommend", has no database login at all.)
-- ---------------------------------------------------------------------
CREATE ROLE ai_validator LOGIN PASSWORD 'demo_validator';
GRANT pg_monitor TO ai_validator;
GRANT USAGE ON SCHEMA shop TO ai_validator;
GRANT SELECT ON ALL TABLES IN SCHEMA shop TO ai_validator;
-- Enough to read the report's own statement text and plan it. Still no writes,
-- and no privilege to create the index it will end up recommending.
GRANT EXECUTE ON FUNCTION shop.report_statement() TO ai_validator;
ALTER ROLE ai_validator SET statement_timeout = '5s';
ALTER ROLE ai_validator SET default_transaction_read_only = on;

-- ---------------------------------------------------------------------
-- The human console. May record an approval; may not execute it.
-- ---------------------------------------------------------------------
CREATE ROLE ai_approver LOGIN PASSWORD 'demo_approver';
GRANT USAGE ON SCHEMA ops TO ai_approver;
GRANT SELECT ON ops.audit_log, ops.authorization TO ai_approver;

-- ---------------------------------------------------------------------
-- Tier 4 — Execute. One function. No tables. No ad-hoc SQL that matters.
-- ---------------------------------------------------------------------
CREATE ROLE ai_executor LOGIN PASSWORD 'demo_executor';
GRANT USAGE ON SCHEMA ops TO ai_executor;
GRANT SELECT ON ops.audit_log TO ai_executor;
ALTER ROLE ai_executor SET statement_timeout = '5s';
ALTER ROLE ai_executor SET lock_timeout = '1s';

REVOKE ALL ON FUNCTION ops.authorize(text, text, integer, text, text, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION ops.apply_change(text, integer) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION ops.authorize(text, text, integer, text, text, integer) TO ai_approver;
GRANT EXECUTE ON FUNCTION ops.apply_change(text, integer) TO ai_executor;

-- The observer and validator can never call either one.
