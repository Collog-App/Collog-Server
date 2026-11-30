"""가족이 직접 남기는 건강 메모(symptom_notes).

0023 은 다른 브랜치가 예약해 두었다(0024_billing 설명 참고).
"""

import sqlalchemy as sa
from alembic import op

revision = "0025_symptom_notes"
down_revision = "0024_billing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "symptom_notes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("parent_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("author_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("observed_on", sa.Date(), nullable=False),
        sa.Column("category", sa.String(16), nullable=False),
        sa.Column("text", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_symptom_notes_parent_id_observed_on", "symptom_notes", ["parent_id", "observed_on"]
    )
    op.create_index("ix_symptom_notes_author_id", "symptom_notes", ["author_id"])


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup instead of a destructive downgrade")
