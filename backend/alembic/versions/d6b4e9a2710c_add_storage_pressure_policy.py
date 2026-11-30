"""Add storage pressure cleanup policy and latest run."""

import sqlalchemy as sa
from alembic import op

revision = "d6b4e9a2710c"
down_revision = "e7a2b5c8d104"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("general_settings") as batch:
        batch.add_column(sa.Column("storage_pressure_policy", sa.JSON(), nullable=True))
        batch.add_column(
            sa.Column("storage_pressure_last_run", sa.JSON(), nullable=True)
        )


def downgrade():
    with op.batch_alter_table("general_settings") as batch:
        batch.drop_column("storage_pressure_last_run")
        batch.drop_column("storage_pressure_policy")
