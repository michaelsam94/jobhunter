from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

from sqlalchemy import DateTime, Integer, String, Text, Boolean, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from .config import get_settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class JobStatus:
    NEW = "new"                    # stored, not evaluated yet
    FILTERED = "filtered"          # dropped by keyword/company rules
    SCORED = "scored"              # LLM score below threshold
    TAILORED = "tailored"          # CV generated
    NOTIFIED = "notified"          # sent to Telegram
    APPLY_QUEUED = "apply_queued"  # you tapped Apply (or auto-apply threshold met)
    APPLYING = "applying"
    APPLIED = "applied"            # submitted by the service, or marked applied by you
    NEEDS_MANUAL = "needs_manual"  # unsupported site, unanswerable question, captcha...
    APPLY_FAILED = "apply_failed"
    SKIPPED = "skipped"            # you dismissed it
    ERROR = "error"


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    dedupe_key: Mapped[str] = mapped_column(String(40), index=True)
    source: Mapped[str] = mapped_column(String(32), index=True)
    search_term: Mapped[str] = mapped_column(String(200), default="")
    title: Mapped[str] = mapped_column(String(300))
    company: Mapped[str] = mapped_column(String(300), default="")
    location: Mapped[str] = mapped_column(String(300), default="")
    url: Mapped[str] = mapped_column(Text)
    apply_url: Mapped[str] = mapped_column(Text, default="")
    description: Mapped[str] = mapped_column(Text, default="")
    salary: Mapped[str] = mapped_column(String(200), default="")
    is_remote: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    posted_at: Mapped[str] = mapped_column(String(40), default="")
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)

    status: Mapped[str] = mapped_column(String(20), default=JobStatus.NEW, index=True)
    score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    score_reason: Mapped[str] = mapped_column(Text, default="")
    cv_md_path: Mapped[str] = mapped_column(Text, default="")
    cv_pdf_path: Mapped[str] = mapped_column(Text, default="")
    cover_letter_path: Mapped[str] = mapped_column(Text, default="")
    tailor_notes: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")

    # auto-apply
    tg_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    apply_result: Mapped[str] = mapped_column(Text, default="")
    apply_screenshot: Mapped[str] = mapped_column(Text, default="")


class BoardState(Base):
    """Per-board health: used for cooldown after blocks and for alert throttling."""
    __tablename__ = "board_state"

    board: Mapped[str] = mapped_column(String(32), primary_key=True)
    blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consecutive_blocks: Mapped[int] = mapped_column(Integer, default=0)
    last_ok: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_alert: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


_engine = None
SessionLocal: sessionmaker | None = None


def init_db():
    global _engine, SessionLocal
    if _engine is None:
        _engine = create_engine(get_settings().db_url, connect_args={"check_same_thread": False})
        Base.metadata.create_all(_engine)
        _add_missing_columns(_engine)
        SessionLocal = sessionmaker(_engine, expire_on_commit=False)
    return SessionLocal


def session():
    return init_db()()


def _add_missing_columns(engine):
    """create_all() never alters existing tables: add columns introduced by newer versions."""
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            have = {r[1] for r in conn.exec_driver_sql(f"PRAGMA table_info({table.name})")}
            for col in table.columns:
                if col.name not in have:
                    ddl = col.type.compile(engine.dialect)
                    default = col.default.arg if col.default is not None and not callable(col.default.arg) else None
                    extra = f" DEFAULT '{default}'" if isinstance(default, str) else ""
                    conn.exec_driver_sql(f"ALTER TABLE {table.name} ADD COLUMN {col.name} {ddl}{extra}")


_norm = re.compile(r"[^a-z0-9]+")


def _h(s: str) -> str:
    return hashlib.sha1(s.encode()).hexdigest()


def job_id(source: str, url: str, external_id: str = "") -> str:
    key = external_id or re.sub(r"[?#].*$", "", url.strip().lower())
    return _h(f"{source}|{key}")


def dedupe_key(title: str, company: str) -> str:
    """Same role on several boards collapses to one key, so it is scored/tailored once."""
    t = _norm.sub(" ", title.lower()).strip()
    c = _norm.sub(" ", (company or "").lower()).strip()
    c = re.sub(r"\b(inc|llc|ltd|gmbh|corp|corporation|co|limited|plc|s a|sa)\b", "", c).strip()
    return _h(f"{t}|{c}")


def known_urls(source: str) -> set[str]:
    with session() as s:
        return set(s.scalars(select(Job.url).where(Job.source == source)))
