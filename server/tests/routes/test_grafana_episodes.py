"""Episode identity and optional real-Postgres Grafana webhook regressions.

Set GRAFANA_TEST_DSN to an isolated PostgreSQL database for the transaction/RLS
tests. Each test creates and removes its own schema; no LLM or Celery runs.
"""

import ast
import importlib.util
import json
import os
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

from connectors.grafana_connector.episodes import episode_identity

START = "2026-11-30T10:00:00Z"
LATER = "2026-11-30T11:00:00Z"
SERVER = Path(__file__).parents[2]


def test_identity_is_stable_across_timezone_and_fraction_formats():
    assert episode_identity("fp-a", START) == episode_identity("fp-a", "2026-11-30T15:30:00.000000+05:30")
    assert episode_identity("fp-a", START)[0] != episode_identity("fp-a", LATER)[0]
    assert episode_identity("fp-a", START)[0] != episode_identity("fp-b", START)[0]
    source_id, _, _ = episode_identity("fp-a", START)
    assert 2**32 <= source_id < 2**52
    assert int(float(source_id)) == source_id


@pytest.mark.parametrize("fingerprint,start", [(None, START), ("", START), ("fp", None), ("fp", "bad"), ("fp", "2026-11-30T10:00:00"), ("fp", "0001-01-01T00:00:00Z")])
def test_unusable_identity_does_not_depend_on_delivery_time(fingerprint, start):
    assert episode_identity(fingerprint, start) is None


def payload(start=START, status="firing", fingerprint="fp-a"):
    return {
        "title": "RabbitMQ error queue", "state": "alerting" if status == "firing" else "ok",
        "status": status, "commonLabels": {"environment": "production"},
        "alerts": [{"fingerprint": fingerprint, "startsAt": start, "status": status,
                    "labels": {"alertname": "RabbitMQ error queue", "service": "rabbitmq", "severity": "high"},
                    "values": {"A": 1}}],
    }


@pytest.fixture
def db():
    dsn = os.getenv("GRAFANA_TEST_DSN")
    if not dsn:
        pytest.skip("Set GRAFANA_TEST_DSN for real PostgreSQL episode tests")
    import psycopg2
    from psycopg2 import sql

    schema = "grafana_episode_test_" + uuid.uuid4().hex
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'episode_worker') THEN CREATE ROLE episode_worker; END IF; END $$")
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        cur.execute("""
            CREATE TABLE grafana_alerts (
                id SERIAL PRIMARY KEY, user_id TEXT, org_id TEXT, alert_uid TEXT, alert_title TEXT,
                alert_state TEXT, rule_name TEXT, rule_url TEXT, dashboard_url TEXT, panel_url TEXT,
                payload JSONB, received_at TIMESTAMP
            );
            CREATE TABLE incidents (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(), user_id TEXT NOT NULL, org_id TEXT NOT NULL,
                source_type TEXT, source_alert_id INTEGER NOT NULL, alert_title TEXT, alert_service TEXT,
                severity TEXT, status TEXT, started_at TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                alert_metadata JSONB, alert_fired_at TIMESTAMP, affected_services TEXT[], rca_celery_task_id TEXT,
                UNIQUE(org_id, source_type, source_alert_id, user_id)
            );
            CREATE TABLE incident_alerts (
                id UUID DEFAULT gen_random_uuid(), user_id TEXT, org_id TEXT, incident_id UUID REFERENCES incidents(id),
                source_type TEXT, source_alert_id INTEGER NOT NULL, alert_title TEXT, alert_service TEXT,
                alert_severity TEXT, correlation_strategy TEXT, correlation_score FLOAT, alert_metadata JSONB,
                received_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE incident_lifecycle_events (
                incident_id UUID, user_id TEXT, org_id TEXT, event_type TEXT, new_value TEXT
            );
        """)
        # Exercise the actual startup migration, including its already-migrated path.
        tree = ast.parse((SERVER / "utils/db/db_utils.py").read_text())
        migration = next(node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)
                         and isinstance(node.value, str) and "ALTER COLUMN source_alert_id TYPE BIGINT" in node.value)
        cur.execute("""INSERT INTO incidents(user_id, org_id, source_type, source_alert_id)
                       VALUES ('migration-user', 'migration-org', 'grafana', -2147483648)
                       RETURNING id""")
        legacy_incident = cur.fetchone()[0]
        cur.execute("""INSERT INTO incident_alerts(incident_id, source_alert_id)
                       VALUES (%s, 2147483647)""", (legacy_incident,))
        cur.execute(migration)
        cur.execute(migration)
        cur.execute("SELECT source_alert_id FROM incidents WHERE id = %s", (legacy_incident,))
        assert cur.fetchone() == (-2147483648,)
        cur.execute("SELECT source_alert_id FROM incident_alerts WHERE incident_id = %s", (legacy_incident,))
        assert cur.fetchone() == (2147483647,)
        cur.execute("DELETE FROM incident_alerts WHERE incident_id = %s", (legacy_incident,))
        cur.execute("DELETE FROM incidents WHERE id = %s", (legacy_incident,))
        for table in ("grafana_alerts", "incidents", "incident_alerts", "incident_lifecycle_events"):
            cur.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(sql.Identifier(table)))
            cur.execute(sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(sql.Identifier(table)))
            cur.execute(sql.SQL("CREATE POLICY org_scope ON {} USING (org_id = current_setting('myapp.current_org_id', true)) WITH CHECK (org_id = current_setting('myapp.current_org_id', true))").format(sql.Identifier(table)))
        cur.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO episode_worker").format(sql.Identifier(schema)))
        cur.execute("GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA " + schema + " TO episode_worker")
        cur.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA " + schema + " TO episode_worker")

    @contextmanager
    def connect():
        conn = psycopg2.connect(dsn)
        try:
            with conn.cursor() as cur:
                cur.execute("SET ROLE episode_worker")
                cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            yield conn
        finally:
            conn.close()

    yield SimpleNamespace(admin=admin, connect=connect)
    with admin.cursor() as cur:
        cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
    admin.close()


@pytest.fixture
def app(db, monkeypatch):
    celery = ModuleType("celery_config")
    celery.celery_app = SimpleNamespace(task=lambda **kwargs: lambda fn: fn)
    prompt = ModuleType("chat.background.rca_prompt_builder")
    prompt.build_rca_prompt = lambda *args, **kwargs: ("Investigate", "Investigate")
    correlation = ModuleType("services.correlation")
    correlation.apply_correlation_outcome = MagicMock(return_value=False)
    correlator_module = ModuleType("services.correlation.alert_correlator")
    correlator = SimpleNamespace(correlate=MagicMock(return_value=SimpleNamespace(is_correlated=False)))
    correlator_module.AlertCorrelator = lambda: correlator
    summary = ModuleType("chat.background.summarization")
    summary.generate_incident_summary = SimpleNamespace(delay=MagicMock())
    background = ModuleType("chat.background.task")
    background.is_background_chat_allowed = lambda _: True
    background.create_background_chat_session = MagicMock(side_effect=lambda **kwargs: str(uuid.uuid4()))
    background.run_background_chat = SimpleNamespace(delay=MagicMock(return_value=SimpleNamespace(id="rca-task")))
    sse = ModuleType("routes.incidents_sse")
    sse.broadcast_incident_update_to_user_connections = MagicMock()
    for module in (celery, prompt, correlation, correlator_module, summary, background, sse):
        monkeypatch.setitem(sys.modules, module.__name__, module)

    from utils.db import connection_pool
    from utils.auth import stateless_auth
    monkeypatch.setattr(connection_pool, "db_pool", SimpleNamespace(get_admin_connection=db.connect))

    def set_scope(cur, conn, user, **kwargs):
        org = "org-b" if user == "user-b" else "org-a"
        cur.execute("SELECT set_config('myapp.current_org_id', %s, false)", (org,))
        return org
    monkeypatch.setattr(stateless_auth, "set_rls_context", set_scope)
    spec = importlib.util.spec_from_file_location("grafana_episode_tasks", SERVER / "routes/grafana/tasks.py")
    tasks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tasks)

    def deliver(body, user="user-a"):
        tasks.process_grafana_alert(None, body, user_id=user)
    return SimpleNamespace(deliver=deliver, tasks=tasks, correlator=correlator, correlation=correlation,
                           summary=summary.generate_incident_summary.delay, rca=background.run_background_chat.delay)


def rows(db, query, params=()):
    with db.admin.cursor() as cur:
        cur.execute(query, params)
        return cur.fetchall() if cur.description else []


def test_repeat_after_analysis_only_refreshes_evidence(app, db):
    body = payload()
    app.deliver(body)
    rows(db, "UPDATE incidents SET status = 'analyzed'")
    body["alerts"][0]["values"] = {"A": 42}
    app.deliver(body)
    assert app.rca.call_count == app.summary.call_count == 1
    assert rows(db, "SELECT count(*) FROM grafana_alerts")[0][0] == 2
    assert rows(db, "SELECT count(*) FROM incident_alerts")[0][0] == 1
    status, metadata = rows(db, "SELECT status, alert_metadata FROM incidents")[0]
    assert status == "analyzed" and metadata["values"] == {"A": 42}
    assert metadata["grafanaAlertId"] == 2


def test_recovery_refire_and_late_old_recovery_are_separate(app, db):
    app.deliver(payload())
    first = rows(db, "SELECT id FROM incidents")[0][0]
    app.deliver(payload(status="resolved"))
    app.deliver(payload(start=LATER))
    assert app.rca.call_count == app.summary.call_count == 2
    assert rows(db, "SELECT count(*) FROM incidents")[0][0] == 2
    app.deliver(payload(status="resolved"))
    assert {row[0] for row in rows(db, "SELECT incident_id FROM incident_alerts WHERE correlation_strategy='resolved_webhook'")} == {first}
    app.deliver(payload(start=LATER))
    assert app.rca.call_count == 2


def test_simultaneous_deliveries_schedule_one_investigation(app, db):
    barrier = threading.Barrier(2)
    def correlate(**kwargs):
        barrier.wait(timeout=10)
        return SimpleNamespace(is_correlated=False)
    app.correlator.correlate.side_effect = correlate
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(app.deliver, [payload(), payload()]))
    assert rows(db, "SELECT count(*) FROM incidents")[0][0] == 1
    assert app.rca.call_count == app.summary.call_count == 1
    assert rows(db, "SELECT count(*) FROM incident_lifecycle_events")[0][0] == 1


def test_grouped_fingerprints_and_tenants_do_not_deduplicate_each_other(app, db):
    body = payload()
    body["alerts"].append(payload(fingerprint="fp-b")["alerts"][0])
    app.deliver(body)
    app.deliver(body)
    app.deliver(payload(), user="user-b")
    assert app.rca.call_count == app.summary.call_count == 3
    assert rows(db, "SELECT count(*) FROM incidents")[0][0] == 3


def test_live_recurrence_cannot_bypass_episode_dedup(app):
    app.correlator.correlate.return_value = SimpleNamespace(is_correlated=True, incident_id="unused")
    app.deliver(payload())
    app.deliver(payload())
    assert app.correlation.apply_correlation_outcome.call_count == 1
    assert app.rca.call_count == 1


def test_legacy_episode_is_adopted_without_another_investigation(app, db):
    import zlib
    legacy_id = zlib.crc32(b"fp-a")
    if legacy_id >= 2**31:
        legacy_id -= 2**32
    rows(db, """INSERT INTO incidents(user_id,org_id,source_type,source_alert_id,status,started_at,alert_fired_at,alert_metadata)
        VALUES('user-a','org-a','grafana',%s,'analyzed',now(),%s,%s::jsonb)""", (legacy_id, START, json.dumps({"fingerprint": "fp-a"})))
    app.deliver(payload())
    app.rca.assert_not_called()
    app.summary.assert_not_called()
    app.deliver(payload(start=LATER))
    assert app.rca.call_count == 1


def test_missing_episode_identity_is_stored_without_automatic_spend(app, db):
    app.deliver(payload(start=None))
    app.deliver(payload(fingerprint=None))
    assert rows(db, "SELECT count(*) FROM grafana_alerts")[0][0] == 2
    app.rca.assert_not_called()
    app.summary.assert_not_called()


@pytest.mark.parametrize("fingerprint,start", [("collision", START), ("fp-a", LATER)])
def test_hash_collision_never_updates_an_unrelated_episode(app, db, monkeypatch, fingerprint, start):
    app.deliver(payload())
    original = app.tasks.episode_identity
    source_id = original("fp-a", START)[0]
    monkeypatch.setattr(app.tasks, "episode_identity", lambda fp, start: (source_id, *original(fp, start)[1:]))
    app.deliver(payload(fingerprint=fingerprint, start=start))
    assert app.rca.call_count == 1
    assert rows(db, "SELECT alert_metadata->>'fingerprint' FROM incidents") == [("fp-a",)]
    assert rows(db, "SELECT alert_metadata->>'episodeStartedAt' FROM incidents") == [(original("fp-a", START)[1],)]


def test_correlated_secondary_repeat_preserves_primary_evidence(app, db):
    app.deliver(payload())
    incident_id = rows(db, "SELECT id FROM incidents")[0][0]
    app.correlator.correlate.return_value = SimpleNamespace(is_correlated=True, incident_id=incident_id)

    def attach_secondary(**kwargs):
        kwargs["cursor"].execute("""INSERT INTO incident_alerts
            (incident_id, user_id, org_id, source_type, source_alert_id, correlation_strategy, alert_metadata)
            VALUES (%s, %s, %s, 'grafana', %s, 'time_window', %s::jsonb)""",
            (incident_id, kwargs["user_id"], kwargs["org_id"], kwargs["source_alert_id"], json.dumps(kwargs["alert_metadata"])))
        return True

    app.correlation.apply_correlation_outcome.side_effect = attach_secondary
    body = payload(fingerprint="fp-secondary")
    app.deliver(body)
    body["alerts"][0]["values"] = {"A": 99}
    app.deliver(body)
    app.deliver(payload(fingerprint="fp-secondary", status="resolved"))
    assert app.rca.call_count == app.summary.call_count == 1
    assert app.correlation.apply_correlation_outcome.call_count == 1
    assert rows(db, "SELECT alert_metadata->>'fingerprint', alert_metadata->'values' FROM incidents") == [("fp-a", {"A": 1})]
    assert rows(db, "SELECT alert_metadata->'values' FROM incident_alerts WHERE correlation_strategy='time_window'") == [({"A": 99},)]
    assert rows(db, "SELECT incident_id FROM incident_alerts WHERE correlation_strategy='resolved_webhook'") == [(incident_id,)]
