"""Backfill terminal timestamps and index the retention and maintenance scans.

Revision ID: 20261219_0012
Revises: 20261126_0011
"""

import sqlalchemy as sa

from alembic import op

revision: str = "20261219_0012"
down_revision: str | None = "20261126_0011"
branch_labels: str | None = None
depends_on: str | None = None

# Frozen copies of the durable inbox statuses; migrations must not follow later
# constant changes.
TERMINAL_ROWS = "raw_pruned_at IS NULL AND status IN ('delivered', 'dead_letter')"


def upgrade() -> None:
    """Let the retention prune walk an index instead of every retained row."""
    # Rows finalized before revision 0005 have no finalized_at; every writer since sets
    # it. The backfill reproduces the former COALESCE(finalized_at, delivered_at,
    # next_attempt_at) fallback once so the prune predicate can use the column directly.
    op.execute(
        sa.text(
            "UPDATE inbox_events SET finalized_at = COALESCE(delivered_at, next_attempt_at) "
            "WHERE finalized_at IS NULL AND status IN ('delivered', 'dead_letter')"
        )
    )
    op.create_index(
        "ix_inbox_retention_finalized",
        "inbox_events",
        ["finalized_at", "id"],
        unique=False,
        postgresql_where=sa.text(TERMINAL_ROWS),
        sqlite_where=sa.text(TERMINAL_ROWS),
    )
    op.create_index("ix_alert_instance_resolved", "alert_instances", ["resolved_at", "id"])
    op.create_index("ix_audit_created", "audit_logs", ["created_at", "id"])


def downgrade() -> None:
    """Remove the advisory performance indexes; the backfill is harmless to keep."""
    op.drop_index("ix_audit_created", table_name="audit_logs")
    op.drop_index("ix_alert_instance_resolved", table_name="alert_instances")
    op.drop_index("ix_inbox_retention_finalized", table_name="inbox_events")
