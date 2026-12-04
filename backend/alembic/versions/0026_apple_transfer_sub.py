"""앱을 다른 Apple 개발자 팀으로 옮길 때 쓰는 이전용 식별자(users.apple_transfer_sub)."""

import sqlalchemy as sa
from alembic import op

revision = "0026_apple_transfer_sub"
down_revision = "0025_symptom_notes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("apple_transfer_sub", sa.String(255), nullable=True))
        batch.create_index("ix_users_apple_transfer_sub", ["apple_transfer_sub"], unique=True)


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup instead of a destructive downgrade")
