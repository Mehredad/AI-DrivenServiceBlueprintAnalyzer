"""016 — code-to-blueprint: code_sources + code_map_jobs

Revision ID: 016
Revises: 015
Create Date: 2026-12-08
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID, JSONB

revision = "016"
down_revision = "015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "code_sources",
        sa.Column("id",          UUID(as_uuid=False), primary_key=True),
        sa.Column("board_id",    UUID(as_uuid=False), sa.ForeignKey("boards.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id",     UUID(as_uuid=False), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("provider",    sa.String(20), nullable=False, server_default="github"),
        sa.Column("repo",        sa.String(300), nullable=False),
        sa.Column("ref",         sa.String(200)),
        sa.Column("commit_sha",  sa.String(64)),
        sa.Column("label",       sa.String(100)),
        sa.Column("status",      sa.String(20), nullable=False, server_default="indexing"),
        sa.Column("queue",       JSONB, server_default=sa.text("'[]'::jsonb")),
        sa.Column("total_files", sa.Integer(), server_default="0"),
        sa.Column("index",       JSONB, server_default=sa.text("'{}'::jsonb")),
        sa.Column("error",       sa.Text()),
        sa.Column("created_at",  sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
        sa.Column("updated_at",  sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
    )
    op.create_index("ix_code_sources_board", "code_sources", ["board_id"])
    op.create_table(
        "code_map_jobs",
        sa.Column("id",          UUID(as_uuid=False), primary_key=True),
        sa.Column("board_id",    UUID(as_uuid=False), sa.ForeignKey("boards.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id",     UUID(as_uuid=False), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("journey",     sa.Text(), nullable=False),
        sa.Column("detail",      sa.String(20), nullable=False, server_default="medium"),
        sa.Column("status",      sa.String(20), nullable=False, server_default="processing"),
        sa.Column("result",      JSONB),
        sa.Column("error",       sa.Text()),
        sa.Column("token_count", sa.Integer()),
        sa.Column("created_at",  sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
    )
    op.create_index("ix_code_map_jobs_board", "code_map_jobs", ["board_id"])


def downgrade() -> None:
    op.drop_index("ix_code_map_jobs_board", "code_map_jobs")
    op.drop_table("code_map_jobs")
    op.drop_index("ix_code_sources_board", "code_sources")
    op.drop_table("code_sources")
