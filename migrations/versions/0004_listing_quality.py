"""full locations, feed metadata and per-source health

Revision ID: 0004_listing_quality
Revises: 0003_require_location
Create Date: 2026-12-21

  * jobs.location becomes TEXT: a posting can list 40 cities, and Postgres
    rejects anything over the old 255 characters.
  * jobs.source_meta keeps the feed's category, degrees and full term list.
  * source_health remembers when each source last succeeded, across restarts.

Same idempotency caveat as 0002: 0001_initial uses metadata.create_all, so a
fresh database already has all of this while an older one does not.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_listing_quality"
down_revision = "0003_require_location"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return column in {col["name"] for col in inspector.get_columns(table)}


def upgrade() -> None:
    # SQLite does not enforce VARCHAR lengths, so only Postgres needs this.
    if op.get_bind().dialect.name == "postgresql":
        op.alter_column("jobs", "location", type_=sa.Text(), existing_nullable=True)
    if not _has_column("jobs", "source_meta"):
        op.add_column("jobs", sa.Column("source_meta", sa.JSON(), nullable=True))
    if not sa.inspect(op.get_bind()).has_table("source_health"):
        op.create_table(
            "source_health",
            sa.Column("name", sa.String(64), primary_key=True),
            sa.Column("ok", sa.Boolean(), nullable=False),
            sa.Column("last_success_at", sa.DateTime(timezone=True)),
            sa.Column("last_error_at", sa.DateTime(timezone=True)),
            sa.Column("last_error", sa.Text()),
        )


def downgrade() -> None:
    # jobs.location stays TEXT: narrowing it would fail on, or cut, long values.
    op.drop_table("source_health")
    op.drop_column("jobs", "source_meta")
