from alembic import op

revision = "015"
down_revision = "014"
branch_labels = None
depends_on = None

_CONSTRAINT_NAME = "users_role_check"


def upgrade() -> None:
    op.execute(f"ALTER TABLE users DROP CONSTRAINT IF EXISTS {_CONSTRAINT_NAME}")
    op.create_check_constraint(
        _CONSTRAINT_NAME,
        "users",
        "role IN ('EMPLOYEE', 'SUPERVISOR', 'MANAGER', 'MAINTAINER')",
    )


def downgrade() -> None:
    op.execute(f"ALTER TABLE users DROP CONSTRAINT IF EXISTS {_CONSTRAINT_NAME}")
    op.create_check_constraint(
        _CONSTRAINT_NAME,
        "users",
        "role IN ('EMPLOYEE', 'MANAGER', 'MAINTAINER')",
    )
