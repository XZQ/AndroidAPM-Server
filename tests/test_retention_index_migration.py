"""Verify revision 0012 backfills terminal timestamps and adds the maintenance indexes."""

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import MetaData, Table, create_engine, inspect, select

from androidapm_server.db.models import Tenant


def test_terminal_backfill_and_maintenance_indexes_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "retention-index.db"
    env = os.environ | {
        "APM_DATABASE_URL": f"sqlite+aiosqlite:///{path.as_posix()}",
        "APM_ENVIRONMENT": "test",
    }

    def migrate(*args: str) -> None:
        result = subprocess.run(  # noqa: S603 - fixed command against a fresh isolated database.
            [sys.executable, "-m", "alembic", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr

    migrate("upgrade", "20261126_0011")
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    legacy_finalized = datetime(2026, 8, 1, tzinfo=UTC).replace(tzinfo=None)
    try:
        with engine.begin() as connection:
            inbox = Table("inbox_events", MetaData(), autoload_with=connection)
            connection.execute(Tenant.__table__.insert().values(id="migration", name="Synthetic"))
            common = {
                "tenant_id": "migration",
                "app_id": "app",
                "environment": "test",
                "schema_version": "1",
                "sdk_version": "test",
                "protocol": "protobuf",
                "scope_identity_quality": "AUTHENTICATED",
                "release_identity_quality": "ABSENT",
                "installation_identity_quality": "ABSENT",
                "session_identity_quality": "ABSENT",
                "event_timestamp_ms": 1,
                "occurrence_timestamp_ms": 1,
                "timestamp_quality": "EVENT_DECLARED",
                "payload_json": "{}",
                "payload_sha256": "a" * 64,
                "normalized_json": "{}",
                "native_identity_json": "[]",
                "export_signal_states_json": "{}",
                "request_id": "migration",
                "received_at": legacy_finalized,
                "status": "delivered",
                "attempt_count": 1,
                "next_attempt_at": legacy_finalized - timedelta(days=1),
                "delivered_at": legacy_finalized,
            }
            connection.execute(inbox.insert().values(event_id="legacy", **common))
            connection.execute(
                inbox.insert().values(
                    **{
                        **common,
                        "event_id": "pending",
                        "status": "pending",
                        "delivered_at": None,
                    }
                )
            )
        migrate("upgrade", "head")
        migrate("check")
        with engine.begin() as connection:
            inbox = Table("inbox_events", MetaData(), autoload_with=connection)
            rows = {
                row.event_id: row.finalized_at
                for row in connection.execute(select(inbox.c.event_id, inbox.c.finalized_at))
            }
            # Legacy terminal rows adopt their delivered time; non-terminal rows stay open.
            assert rows == {"legacy": legacy_finalized, "pending": None}
            retention_index = next(
                item
                for item in inspect(connection).get_indexes("inbox_events")
                if item["name"] == "ix_inbox_retention_finalized"
            )
            assert retention_index["column_names"] == ["finalized_at", "id"]
            assert "sqlite_where" in retention_index["dialect_options"]
            assert {"ix_alert_instance_resolved"} <= {
                item["name"] for item in inspect(connection).get_indexes("alert_instances")
            }
            assert {"ix_audit_created"} <= {
                item["name"] for item in inspect(connection).get_indexes("audit_logs")
            }
            # Revision 0013 drops the four superseded inbox B-tree indexes.
            inbox_indexes = {
                item["name"] for item in inspect(connection).get_indexes("inbox_events")
            }
            dropped_by_0013 = {
                "ix_inbox_retention",
                "ix_inbox_tenant_received",
                "ix_inbox_query_release",
                "ix_inbox_incident_fingerprint",
            }
            assert inbox_indexes.isdisjoint(dropped_by_0013)
        migrate("downgrade", "-1")
        with engine.begin() as connection:
            restored = {
                item["name"] for item in inspect(connection).get_indexes("inbox_events")
            }
            assert dropped_by_0013 <= restored
        migrate("upgrade", "head")
        migrate("downgrade", "base")
    finally:
        engine.dispose()
