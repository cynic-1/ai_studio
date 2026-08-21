"""H3 Studio 3.0 project, asset, timeline, task and config tables."""
from alembic import op

revision = "0001_studio_v3"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    from backend.db import init_schema
    init_schema()


def downgrade() -> None:
    bind = op.get_bind()
    for name in (
        "studio_legacy_imports", "studio_config_profiles", "studio_task_events",
        "studio_tasks", "studio_timelines", "studio_assets", "studio_projects",
    ):
        op.execute(f"DROP TABLE IF EXISTS {name}")
