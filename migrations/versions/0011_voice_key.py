"""One revocable Siri and MCP key per account."""
import sqlalchemy as sa
from alembic import op

revision = "0011_voice_key"
down_revision = "0010_food_macro_floats_unit_grams"
branch_labels = None
depends_on = None


def upgrade():
    # App startup may already have created new tables via db.create_all().
    if not sa.inspect(op.get_bind()).has_table("voice_key"):
        op.create_table(
            "voice_key",
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id"), primary_key=True),
            sa.Column("digest", sa.String(64), nullable=False, unique=True),
        )


def downgrade():
    op.drop_table("voice_key")
