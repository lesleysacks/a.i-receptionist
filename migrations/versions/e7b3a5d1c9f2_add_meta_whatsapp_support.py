"""Add Meta Cloud API routing id and widen webhook idempotency ids.

Meta message ids (``wamid.…``) can exceed 64 characters, and each business needs
a ``meta_phone_number_id`` so inbound Meta webhooks resolve to exactly one tenant.

Revision ID: e7b3a5d1c9f2
Revises: c4a1e9d2b7f0
Create Date: 2026-12-09
"""

from alembic import op
import sqlalchemy as sa

revision = "e7b3a5d1c9f2"
down_revision = "c4a1e9d2b7f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("businesses") as batch_op:
        batch_op.add_column(sa.Column("meta_phone_number_id", sa.String(length=64), nullable=True))
        batch_op.create_index("ix_businesses_meta_phone_number_id", ["meta_phone_number_id"], unique=True)
    with op.batch_alter_table("processed_webhooks") as batch_op:
        batch_op.alter_column(
            "provider_message_id",
            existing_type=sa.String(length=64),
            type_=sa.String(length=128),
            existing_nullable=False,
        )


def downgrade() -> None:
    # Meta ids longer than 64 characters cannot be kept; drop those rows before narrowing.
    op.execute("DELETE FROM processed_webhooks WHERE provider = 'meta'")
    with op.batch_alter_table("processed_webhooks") as batch_op:
        batch_op.alter_column(
            "provider_message_id",
            existing_type=sa.String(length=128),
            type_=sa.String(length=64),
            existing_nullable=False,
        )
    with op.batch_alter_table("businesses") as batch_op:
        batch_op.drop_index("ix_businesses_meta_phone_number_id")
        batch_op.drop_column("meta_phone_number_id")
