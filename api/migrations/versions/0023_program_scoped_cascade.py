"""csv_templates / calibration_certs of a deleted program are deleted with it: program_id NULL means org-wide there,
so clearing the link (the old behaviour) silently published a program's lab templates and certificates org-wide.

Revision ID: 0023
"""
from alembic import op

revision = "0023"
down_revision = "0022"


def upgrade():
    # the API only creates program templates, so an org-wide one is a deleted program's template: remove it
    op.execute("DELETE FROM csv_templates WHERE program_id IS NULL")
    for t in ("csv_templates", "calibration_certs"):
        op.drop_constraint(f"{t}_program_id_fkey", t, type_="foreignkey")
        op.create_foreign_key(f"{t}_program_id_fkey", t, "programs", ["program_id"], ["id"], ondelete="CASCADE")


def downgrade():
    for t, rule in (("csv_templates", None), ("calibration_certs", "SET NULL")):
        op.drop_constraint(f"{t}_program_id_fkey", t, type_="foreignkey")
        op.create_foreign_key(f"{t}_program_id_fkey", t, "programs", ["program_id"], ["id"], ondelete=rule)
