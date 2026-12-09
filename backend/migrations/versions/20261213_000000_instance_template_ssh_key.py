"""Per-template SSH key pair (#147).

A template with a key puts its public key on new instances instead of the
event key, so only admins (who can download the template's private key)
can log in. The private key is stored field-encrypted.

instances.ssh_key_fingerprint records which infrastructure key went onto
each instance, so redirector management picks the matching private key.

Revision ID: 20261213_000000
Revises: 20261212_000000
Create Date: 2026-12-13 00:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = "20261213_000000"
down_revision = "20261212_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("instance_templates", sa.Column("ssh_public_key", sa.Text(), nullable=True))
    op.add_column("instance_templates", sa.Column("ssh_private_key", sa.Text(), nullable=True))
    op.add_column("instances", sa.Column("ssh_key_fingerprint", sa.String(100), nullable=True))


def downgrade() -> None:
    op.drop_column("instances", "ssh_key_fingerprint")
    op.drop_column("instance_templates", "ssh_private_key")
    op.drop_column("instance_templates", "ssh_public_key")
