"""Drop redundant inbox indexes and align PostgreSQL alert FK constraint names.

Revision ID: 20261227_0013
Revises: 20261219_0012
"""

import sqlalchemy as sa

from alembic import op

revision: str = "20261227_0013"
down_revision: str | None = "20261219_0012"
branch_labels: str | None = None
depends_on: str | None = None

_PG_FK_UPGRADE_STATEMENTS = (
    "DO $$ BEGIN "
    "IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'alert_instances_rule_id_fkey') THEN "
    "ALTER TABLE alert_instances RENAME CONSTRAINT alert_instances_rule_id_fkey "
    "TO fk_alert_instances_rule_id_alert_rules; "
    "END IF; END $$;",
    "DO $$ BEGIN "
    "IF EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname = 'alert_deliveries_instance_id_fkey') THEN "
    "ALTER TABLE alert_deliveries RENAME CONSTRAINT alert_deliveries_instance_id_fkey "
    "TO fk_alert_deliveries_instance_id_alert_instances; "
    "END IF; END $$;",
)
_PG_FK_DOWNGRADE_STATEMENTS = (
    "DO $$ BEGIN "
    "IF EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname = 'fk_alert_deliveries_instance_id_alert_instances') THEN "
    "ALTER TABLE alert_deliveries RENAME CONSTRAINT "
    "fk_alert_deliveries_instance_id_alert_instances "
    "TO alert_deliveries_instance_id_fkey; "
    "END IF; END $$;",
    "DO $$ BEGIN "
    "IF EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname = 'fk_alert_instances_rule_id_alert_rules') THEN "
    "ALTER TABLE alert_instances RENAME CONSTRAINT fk_alert_instances_rule_id_alert_rules "
    "TO alert_instances_rule_id_fkey; "
    "END IF; END $$;",
)


def upgrade() -> None:
    """Remove four superseded inbox B-tree indexes and align PG FK names from 0008."""
    # ix_inbox_retention is superseded by partial index ix_inbox_retention_finalized (0012);
    # ix_inbox_query_release and ix_inbox_incident_fingerprint are superseded by the
    # time-ordered composites ix_inbox_release_time and ix_inbox_fingerprint_time (0004);
    # ix_inbox_tenant_received has no callers anywhere in the query or maintenance planes.
    op.drop_index("ix_inbox_incident_fingerprint", table_name="inbox_events")
    op.drop_index("ix_inbox_query_release", table_name="inbox_events")
    op.drop_index("ix_inbox_tenant_received", table_name="inbox_events")
    op.drop_index("ix_inbox_retention", table_name="inbox_events")

    if op.get_bind().dialect.name == "postgresql":
        # Revision 0008 created these two FKs without explicit op.f(...) names; renaming
        # them in place aligns PostgreSQL metadata with Base.metadata for `alembic check`.
        for statement in _PG_FK_UPGRADE_STATEMENTS:
            op.execute(sa.text(statement))


def downgrade() -> None:
    """Restore the dropped indexes and legacy PostgreSQL FK constraint names."""
    if op.get_bind().dialect.name == "postgresql":
        for statement in _PG_FK_DOWNGRADE_STATEMENTS:
            op.execute(sa.text(statement))

    op.create_index(
        "ix_inbox_retention",
        "inbox_events",
        ["status", "raw_pruned_at", "finalized_at"],
    )
    op.create_index(
        "ix_inbox_tenant_received",
        "inbox_events",
        ["tenant_id", "received_at"],
    )
    op.create_index(
        "ix_inbox_query_release",
        "inbox_events",
        ["tenant_id", "app_id", "environment", "app_version", "release_identity_quality"],
    )
    op.create_index(
        "ix_inbox_incident_fingerprint",
        "inbox_events",
        ["tenant_id", "incident_fingerprint"],
    )
