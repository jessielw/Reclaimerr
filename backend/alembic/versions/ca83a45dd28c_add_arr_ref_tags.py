"""Store tag labels on the ARR instance that supplied them."""

import sqlalchemy as sa
from alembic import op

revision = "ca83a45dd28c"
down_revision = "b51937c75ab0"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("movie_arr_refs", sa.Column("arr_tags", sa.JSON()))
    op.add_column("series_arr_refs", sa.Column("arr_tags", sa.JSON()))


def downgrade():
    op.drop_column("series_arr_refs", "arr_tags")
    op.drop_column("movie_arr_refs", "arr_tags")
