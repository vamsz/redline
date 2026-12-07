"""orgs: the org's own external AI model (OpenAI-compatible URL + model, or Claude) with an AES-GCM sealed API key

Revision ID: 0021
"""
import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"


def upgrade():
    op.add_column("orgs", sa.Column("ai_base_url", sa.String(1000), nullable=False, server_default=""))
    op.add_column("orgs", sa.Column("ai_model", sa.String(200), nullable=False, server_default=""))
    op.add_column("orgs", sa.Column("ai_key_enc", sa.Text(), nullable=False, server_default=""))


def downgrade():
    op.execute("UPDATE orgs SET ai_provider = 'local' WHERE ai_provider = 'openai'")
    op.drop_column("orgs", "ai_key_enc")
    op.drop_column("orgs", "ai_model")
    op.drop_column("orgs", "ai_base_url")
