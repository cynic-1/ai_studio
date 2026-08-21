from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Float, ForeignKey, Integer, String, Table, Text, create_engine, event, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column


ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
DB_PATH = Path(os.environ.get("H3_DB_PATH", DATA_DIR / "studio.sqlite3"))
PROJECT_MEDIA_DIR = Path(os.environ.get("H3_PROJECT_MEDIA_DIR", ROOT / "v3_projects"))


class Base(DeclarativeBase):
    pass


def now() -> float:
    return time.time()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class StudioProject(Base):
    __tablename__ = "studio_projects"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    owner_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="draft", index=True)
    cover_asset_id: Mapped[str | None] = mapped_column(String)
    legacy_type: Mapped[str | None] = mapped_column(String)
    legacy_id: Mapped[str | None] = mapped_column(String, unique=True)
    config_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    document_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=now)
    deleted_at: Mapped[float | None] = mapped_column(Float)


class StudioAsset(Base):
    __tablename__ = "studio_assets"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(String, ForeignKey("studio_projects.id", ondelete="CASCADE"), index=True)
    owner_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True)
    kind: Mapped[str] = mapped_column(String, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    file_uri: Mapped[str] = mapped_column(Text, nullable=False)
    mime_type: Mapped[str] = mapped_column(String, nullable=False, default="application/octet-stream")
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    provenance_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now)


class StudioTimeline(Base):
    __tablename__ = "studio_timelines"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(String, ForeignKey("studio_projects.id", ondelete="CASCADE"), unique=True, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    timeline_json: Mapped[str] = mapped_column(Text, nullable=False, default='{"clips":[],"subtitle":{},"export":{}}')
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=now)


class StudioTask(Base):
    __tablename__ = "studio_tasks"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(String, ForeignKey("studio_projects.id", ondelete="CASCADE"), index=True)
    owner_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True)
    operation: Mapped[str] = mapped_column(String, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="queued", index=True)
    stage: Mapped[str] = mapped_column(String, nullable=False, default="queued")
    message: Mapped[str] = mapped_column(Text, nullable=False, default="任务已进入队列")
    progress_current: Mapped[int | None] = mapped_column(Integer)
    progress_total: Mapped[int | None] = mapped_column(Integer)
    input_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    config_snapshot_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    result_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    error_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    external_id: Mapped[str | None] = mapped_column(String, index=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_owner: Mapped[str | None] = mapped_column(String)
    lease_expires_at: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=now)
    started_at: Mapped[float | None] = mapped_column(Float)
    finished_at: Mapped[float | None] = mapped_column(Float)


class StudioTaskEvent(Base):
    __tablename__ = "studio_task_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String, ForeignKey("studio_tasks.id", ondelete="CASCADE"), index=True)
    owner_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now)


class StudioConfigProfile(Base):
    __tablename__ = "studio_config_profiles"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    owner_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    scope: Mapped[str] = mapped_column(String, nullable=False, index=True)
    project_id: Mapped[str | None] = mapped_column(String, ForeignKey("studio_projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    config_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=now)


class LegacyImport(Base):
    __tablename__ = "studio_legacy_imports"

    source_type: Mapped[str] = mapped_column(String, primary_key=True)
    source_id: Mapped[str] = mapped_column(String, primary_key=True)
    target_type: Mapped[str] = mapped_column(String, nullable=False)
    target_id: Mapped[str] = mapped_column(String, nullable=False)
    imported_at: Mapped[float] = mapped_column(Float, nullable=False, default=now)


def _sqlite_url(path: Path) -> str:
    return f"sqlite:///{path}"


engine = create_engine(_sqlite_url(DB_PATH), future=True, connect_args={"check_same_thread": False, "timeout": 30})


@event.listens_for(engine, "connect")
def _configure_sqlite(dbapi_connection, _connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.close()


def configure_database(path: str | Path) -> None:
    """Rebind the engine for tests and migration verification."""
    global DB_PATH, engine
    DB_PATH = Path(path)
    engine.dispose()
    engine = create_engine(_sqlite_url(DB_PATH), future=True, connect_args={"check_same_thread": False, "timeout": 30})
    event.listen(engine, "connect", _configure_sqlite)


def init_schema() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PROJECT_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    # The account table remains owned by the proven legacy auth module. Reflect
    # it so SQLAlchemy can resolve v3 foreign keys without attempting to replace
    # or reinterpret password/session data.
    if "users" not in Base.metadata.tables:
        Table("users", Base.metadata, autoload_with=engine)
    Base.metadata.create_all(engine)


@contextmanager
def session_scope():
    with Session(engine, expire_on_commit=False) as session:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def loads(value: str | None, default=None):
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return {} if default is None else default


def visible_project(session: Session, project_id: str, user: dict) -> StudioProject | None:
    project = session.get(StudioProject, project_id)
    if not project or project.deleted_at is not None:
        return None
    if user.get("id") is not None and (user.get("role") == "admin" or project.owner_id == user.get("id")):
        return project
    return None


def ensure_library(session: Session, owner_id: int | None) -> StudioProject:
    project = session.scalar(select(StudioProject).where(
        StudioProject.owner_id == owner_id,
        StudioProject.kind == "library",
        StudioProject.deleted_at.is_(None),
    ))
    if project:
        return project
    project = StudioProject(
        id=new_id("project"), owner_id=owner_id, name="历史素材库", kind="library",
        status="ready", config_json="{}", document_json='{"imported":true}',
    )
    session.add(project)
    session.flush()
    session.add(StudioTimeline(id=new_id("timeline"), project_id=project.id))
    return project
