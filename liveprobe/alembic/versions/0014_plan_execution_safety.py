"""Fence legacy remediation plans and persist execution ownership."""

from alembic import op
import sqlalchemy as sa

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

EVAL = "fingerprint ~ '^eval/[^/]+/[^/]+/[^/]+$'"


def _precondition(connection):
    # Freeze the legacy writers while checking and reclassifying their rows.
    connection.execute(sa.text(
        "LOCK TABLE settings, incidents, remediation_plans, operator_commands, workflow_runs, "
        "operator_questions, run_events IN SHARE ROW EXCLUSIVE MODE"
    ))
    blocked = connection.scalar(sa.text(f"""
        SELECT EXISTS (SELECT 1 FROM settings WHERE key = 'evaluation_lock'
                       AND NULLIF(value->>'owner', '') IS NOT NULL)
          OR EXISTS (SELECT 1 FROM remediation_plans p JOIN incidents i ON i.id = p.incident_id
                     WHERE {EVAL} AND p.status IN ('approved','executing','verifying'))
          OR EXISTS (SELECT 1 FROM operator_commands c JOIN incidents i ON i.id = c.incident_id
                     WHERE {EVAL} AND c.status IN ('executing','rolling_back'))
          OR EXISTS (SELECT 1 FROM workflow_runs w JOIN incidents i ON i.id = w.incident_id
                     WHERE {EVAL} AND w.status = 'running')
    """))
    if blocked:
        raise RuntimeError("0014 requires the evaluation lock to be cleared and legacy evaluation work to be settled")


def _open_policy_change_questions(connection, question_text):
    # Keep one active operator path per incident. A competing interruption still needs reconciliation.
    candidates = connection.execute(sa.text("""
        SELECT i.id, MAX(p.id) AS plan_id
        FROM remediation_plans p JOIN incidents i ON i.id = p.incident_id
        WHERE p.status = 'superseded' AND p.reason = 'policy_changed'
          AND i.evaluation_run_id IS NULL AND i.hidden_at IS NULL
          AND i.status IN ('open','analyzing','acting','action_pending','awaiting_operator')
          AND NOT EXISTS (SELECT 1 FROM operator_questions q WHERE q.incident_id = i.id AND q.status = 'open')
          AND NOT EXISTS (
              SELECT 1 FROM remediation_plans x WHERE x.incident_id = i.id AND (
                  x.status IN ('planning','preparing','awaiting_approval','approved','executing','verifying')
                  OR (x.status = 'interrupted' AND x.reason = 'upgrade_reconciliation')))
        GROUP BY i.id
    """)).all()
    for iid, pid in candidates:
        params = {"iid": iid, "pid": pid, "question": question_text}
        qid = connection.scalar(sa.text("""
            INSERT INTO operator_questions (incident_id, plan_id, reason_code, question_ko, status, created_at)
            VALUES (:iid, :pid, 'policy_changed', :question, 'open', CURRENT_TIMESTAMP) RETURNING id
        """), params)
        connection.execute(sa.text("""
            UPDATE incidents SET status = 'awaiting_operator', status_reason = :question,
                updated_at = CURRENT_TIMESTAMP WHERE id = :iid
        """), params)
        connection.execute(sa.text("""
            UPDATE workflow_runs SET status = 'succeeded', phase = 'awaiting_operator', reason = :question
            WHERE id = (SELECT MAX(id) FROM workflow_runs WHERE incident_id = :iid AND status = 'running')
        """), params)
        connection.execute(sa.text("""
            INSERT INTO run_events (incident_id, seq, kind, actor, summary, detail, created_at)
            SELECT :iid, COALESCE(MAX(seq), 0) + 1, 'operator_question', 'liveprobe',
                   :question, :detail, CURRENT_TIMESTAMP
            FROM run_events WHERE incident_id = :iid
        """).bindparams(sa.bindparam("detail", type_=sa.JSON)),
            {**params, "detail": {"question_id": qid, "reason_code": "policy_changed"}})


def upgrade():
    connection = op.get_bind()
    _precondition(connection)
    op.add_column("incidents", sa.Column("evaluation_run_id", sa.String(255)))
    op.add_column("incidents", sa.Column("evaluation_deadline", sa.DateTime(timezone=True)))
    op.add_column("remediation_plans", sa.Column("claimed_by", sa.String(320)))
    op.add_column("remediation_plans", sa.Column("claimed_until", sa.DateTime(timezone=True)))
    op.add_column("operator_questions", sa.Column("retry_at", sa.DateTime(timezone=True)))
    op.add_column("operator_questions", sa.Column("retry_state", sa.String(16)))
    op.add_column("operator_questions", sa.Column("retry_run_id", sa.BigInteger))
    op.add_column("operator_questions", sa.Column("request_id", sa.String(128)))
    op.create_index("ix_settings_quarantine_key_prefix", "settings", ["key"],
                    postgresql_ops={"key": "varchar_pattern_ops"},
                    postgresql_where=sa.text("key LIKE 'evalq:%' OR key LIKE 'evaluation-quarantine:%'"))

    connection.execute(sa.text(f"UPDATE incidents SET evaluation_run_id = 'legacy' WHERE {EVAL}"))
    connection.execute(sa.text("""
        UPDATE remediation_plans p SET status = CASE WHEN p.status = 'question' THEN 'withdrawn' ELSE 'interrupted' END,
            reason = 'legacy_evaluation_no_driver'
        FROM incidents i WHERE p.incident_id = i.id AND i.evaluation_run_id = 'legacy'
            AND p.status IN ('question','planning','preparing','awaiting_approval')
    """))
    connection.execute(sa.text("""
        UPDATE operator_commands c SET status = 'cancelled', error = 'legacy_evaluation_no_driver'
        FROM incidents i WHERE c.incident_id = i.id AND i.evaluation_run_id = 'legacy'
            AND c.status IN ('planning','awaiting_confirmation')
    """))
    connection.execute(sa.text("""
        UPDATE operator_questions q SET status = 'withdrawn', reason_code = 'legacy_evaluation_no_driver'
        FROM incidents i WHERE q.incident_id = i.id AND i.evaluation_run_id = 'legacy' AND q.status = 'open'
    """))
    connection.execute(sa.text("""
        UPDATE incidents SET status = 'closed', closed_at = COALESCE(closed_at, now()),
            status_reason = '평가 종료: 이전 실행을 이어갈 작업자가 없습니다.'
        WHERE evaluation_run_id = 'legacy'
          AND (status IN ('open','analyzing','action_pending','acting','awaiting_operator')
              OR EXISTS (SELECT 1 FROM remediation_plans p WHERE p.incident_id = incidents.id
                         AND p.reason = 'legacy_evaluation_no_driver')
              OR EXISTS (SELECT 1 FROM operator_questions q WHERE q.incident_id = incidents.id
                         AND q.reason_code = 'legacy_evaluation_no_driver'))
    """))

    connection.execute(sa.text("""
        UPDATE remediation_plans p SET status = 'interrupted', reason = 'upgrade_reconciliation'
        WHERE EXISTS (SELECT 1 FROM incidents i WHERE i.id = p.incident_id AND i.evaluation_run_id IS NULL)
          AND (p.status IN ('approved','executing','verifying')
              OR (p.status IN ('planning','preparing','awaiting_approval') AND (
                  p.approved_at IS NOT NULL OR p.approved_by IS NOT NULL OR p.auto_approved
                  OR NULLIF(p.result->'execution', 'null'::jsonb) IS NOT NULL
                  OR EXISTS (SELECT 1 FROM operator_commands c WHERE c.id = p.command_id
                      AND (c.status NOT IN ('planning','awaiting_confirmation')
                           OR NULLIF(c.result, 'null'::jsonb) IS NOT NULL
                           OR c.rollback->>'claimed' = 'true'
                           OR EXISTS (SELECT 1 FROM run_events e WHERE e.incident_id = c.incident_id
                               AND e.kind = 'command_confirmed' AND e.detail->>'command_id' = CAST(c.id AS text)))))))
    """))
    connection.execute(sa.text("""
        UPDATE remediation_plans p SET status = 'superseded', reason = 'policy_changed'
        WHERE p.status IN ('planning','preparing','awaiting_approval')
          AND EXISTS (SELECT 1 FROM incidents i WHERE i.id = p.incident_id AND i.evaluation_run_id IS NULL)
          AND (COALESCE(NULLIF(p.steps->'dependency', 'null'::jsonb), '[]'::jsonb) <> '[]'::jsonb
               OR COALESCE(NULLIF(p.steps->'private', 'null'::jsonb), '[]'::jsonb) <> '[]'::jsonb)
    """))
    connection.execute(sa.text("""
        UPDATE operator_commands c SET status = 'cancelled', error = 'policy_changed'
        FROM remediation_plans p WHERE p.command_id = c.id AND p.status = 'superseded' AND p.reason = 'policy_changed'
            AND c.status IN ('planning','awaiting_confirmation') AND NULLIF(c.result, 'null'::jsonb) IS NULL
    """))

    # Rewrite directly in PostgreSQL so file bodies never enter application or migration logs.
    for key in ("dependency", "private"):
        connection.execute(sa.text("""
            UPDATE remediation_plans p
            SET steps = jsonb_set(steps, ARRAY[CAST(:key AS text)], (
                SELECT jsonb_agg(CASE WHEN item->>'type' = 'hba_rule' THEN
                    jsonb_strip_nulls(jsonb_build_object(
                        'type', item->'type', 'service', item->'service',
                        'path', COALESCE(item#>'{identity,path}', item->'path'),
                        'pod', COALESCE(item#>'{identity,pod}', item->'pod', item->'pod_name'),
                        'pod_uid', COALESCE(item#>'{identity,uid}', item->'pod_uid', item->'uid'),
                        'namespace', COALESCE(item#>'{identity,namespace}', item->'namespace'),
                        'container', COALESCE(item#>'{identity,container}', item->'container'),
                        'before_sha256', COALESCE(item->'before_sha256', item#>'{rollback,content_sha256}',
                            item#>'{identity,sha256}', item#>'{dry_run,before_sha256}',
                            to_jsonb(encode(sha256(convert_to(item->>'_before', 'UTF8')), 'hex'))),
                        'after_sha256', COALESCE(item->'after_sha256',
                            to_jsonb(encode(sha256(convert_to(item->>'_after', 'UTF8')), 'hex')))
                    )) ELSE item END ORDER BY ordinal)
                FROM jsonb_array_elements(steps->CAST(:key AS text)) WITH ORDINALITY AS entries(item, ordinal)
            ))
            WHERE jsonb_typeof(steps->CAST(:key AS text)) = 'array'
                AND jsonb_path_exists(steps->CAST(:key AS text), '$[*] ? (@.type == "hba_rule")')
        """), {"key": key})

    from app.remediation_plans import server_question_text

    _open_policy_change_questions(connection, server_question_text("policy_changed", {"known_ko": [], "missing_ko": []}))

    for q in connection.execute(sa.text("""
        SELECT DISTINCT ON (q.incident_id) q.incident_id, q.reason_code, q.known_ko, q.missing_ko
        FROM operator_questions q JOIN incidents i ON i.id = q.incident_id
        WHERE q.status = 'open' AND i.evaluation_run_id IS NULL
        ORDER BY q.incident_id, q.id DESC
    """)).mappings():
        facts = {"known_ko": q["known_ko"] or [], "missing_ko": q["missing_ko"] or []}
        connection.execute(sa.text("UPDATE incidents SET status_reason = :reason WHERE id = :iid"),
                           {"iid": q["incident_id"], "reason": server_question_text(q["reason_code"], facts)})


def downgrade():
    raise RuntimeError("0014 reclassifies legacy execution and removes stored file bodies")
