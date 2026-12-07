import uuid
from datetime import UTC, datetime

from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


def now() -> datetime:
    return datetime.now(UTC)


class Org(Base):
    __tablename__ = "orgs"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    ai_provider: Mapped[str] = mapped_column(String(16), default="local", server_default="local")  # local|claude|openai
    # the org's own external model (Org Admin): OpenAI-compatible base URL + model, key sealed like source tokens
    ai_base_url: Mapped[str] = mapped_column(String(1000), default="", server_default="")
    ai_model: Mapped[str] = mapped_column(String(200), default="", server_default="")
    ai_key_enc: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class User(Base):
    __tablename__ = "users"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    sub: Mapped[str] = mapped_column(String(255), unique=True)  # Keycloak subject
    email: Mapped[str] = mapped_column(String(320))
    name: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("org_id", "email"),)


class Program(Base):
    __tablename__ = "programs"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("org_id", "name"),)


class ProgramMember(Base):
    __tablename__ = "program_members"
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    role: Mapped[str] = mapped_column(String(32))
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AuditLog(Base):
    """Append-only. Postgres trigger (migration 0001) rejects UPDATE/DELETE/TRUNCATE."""

    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    org_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    actor_sub: Mapped[str] = mapped_column(String(255))
    actor_email: Mapped[str] = mapped_column(String(320), default="")
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str] = mapped_column(String(64), default="")
    target_id: Mapped[str] = mapped_column(String(64), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)


class Asset(Base):
    """A physical thing under test: vehicle, motor, sensor, ground station. Shared across programs in an org."""

    __tablename__ = "assets"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(32))
    serial: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("org_id", "name"),)


class Run(Base):
    """One uploaded source file → one run. Raw file in MinIO is the source of truth; samples are derived."""

    __tablename__ = "runs"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued|parsing|ready|failed
    error: Mapped[str] = mapped_column(Text, default="")
    filename: Mapped[str] = mapped_column(String(255))
    format: Mapped[str] = mapped_column(String(16))
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    object_key: Mapped[str] = mapped_column(String(512))
    dbc_key: Mapped[str | None] = mapped_column(String(512))  # CAN decode database, also immutable
    asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("assets.id"), index=True)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    notes: Mapped[str] = mapped_column(Text, default="")
    meta: Mapped[dict | None] = mapped_column(JSON)  # vehicle/firmware info, logged events, UTC offset
    t_start_ns: Mapped[int | None] = mapped_column(BigInteger)
    t_end_ns: Mapped[int | None] = mapped_column(BigInteger)
    sample_count: Mapped[int] = mapped_column(BigInteger, default=0)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("program_id", "sha256"),)  # same file twice = same run (idempotent)


class Channel(Base):
    __tablename__ = "channels"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    unit: Mapped[str] = mapped_column(String(32), default="")
    sample_count: Mapped[int] = mapped_column(BigInteger)
    v_min: Mapped[float] = mapped_column()
    v_max: Mapped[float] = mapped_column()
    v_mean: Mapped[float | None] = mapped_column()  # per-run summary → fleet trends
    formula: Mapped[str | None] = mapped_column(Text)  # set for derived channels
    __table_args__ = (UniqueConstraint("run_id", "name"),)


# ---------- P2 Range Test: requirement → test plan → test point (+limits) → check result → finding → report ----------

class Requirement(Base):
    __tablename__ = "requirements"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    code: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(300))
    text: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(16), default="essential")  # GSQR: essential | desirable
    reference: Mapped[str] = mapped_column(String(200), default="")  # e.g. "GSQR 1023 para 4.2.1"
    target: Mapped[str] = mapped_column(String(300), default="")  # e.g. "Endurance >= 45 min at 2 km AMSL"
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("program_id", "code"),)


class TestPlan(Base):
    __tablename__ = "test_plans"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("program_id", "name"),)


class TestPoint(Base):
    __tablename__ = "test_points"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    plan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_plans.id", ondelete="CASCADE"), index=True)
    requirement_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("requirements.id"))
    code: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(300))
    conditions: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="open")  # open | closed
    closed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closure_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"))
    closure_note: Mapped[str] = mapped_column(Text, default="")
    # linked: judges only runs linked in test_point_runs | program: judges every run (always-on safety redlines)
    scope: Mapped[str] = mapped_column(String(16), default="linked")
    # evaluation window: limits apply only where `window_channel <window_op> window_value` (e.g. nav_state == 3)
    window_channel: Mapped[str | None] = mapped_column(String(255))
    window_op: Mapped[str | None] = mapped_column(String(2))
    window_value: Mapped[float | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("plan_id", "code"),)


class TestPointRun(Base):
    """A run executes a test point: its limits judge this run."""

    __tablename__ = "test_point_runs"
    test_point_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_points.id", ondelete="CASCADE"),
                                                     primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True,
                                              index=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Limit(Base):
    """min: v >= lo | max: v <= hi | range: lo..hi | rate: |dv/dt| <= hi per s |
    duration: v > hi, < lo, or outside lo..hi for <= window_s (data gaps end a stretch)."""

    __tablename__ = "limits"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    test_point_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_points.id", ondelete="CASCADE"), index=True)
    channel: Mapped[str] = mapped_column(String(255))
    kind: Mapped[str] = mapped_column(String(16))
    lo: Mapped[float | None] = mapped_column()
    hi: Mapped[float | None] = mapped_column()
    window_s: Mapped[float | None] = mapped_column()


class CheckResult(Base):
    __tablename__ = "check_results"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    limit_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("limits.id", ondelete="CASCADE"), index=True)
    test_point_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("test_points.id", ondelete="CASCADE"), index=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    passed: Mapped[bool | None] = mapped_column()  # None = channel not in this run
    observed: Mapped[float | None] = mapped_column()
    detail: Mapped[str] = mapped_column(Text, default="")
    t0: Mapped[float | None] = mapped_column()  # first violation window, seconds from run start
    t1: Mapped[float | None] = mapped_column()
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("limit_id", "run_id"),)


class Finding(Base):
    __tablename__ = "findings"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"))
    test_point_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("test_points.id", ondelete="SET NULL"))
    check_result_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("check_results.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(String(300))
    severity: Mapped[str] = mapped_column(String(16), default="medium")
    status: Mapped[str] = mapped_column(String(16), default="open")  # open | resolved
    body: Mapped[str] = mapped_column(Text, default="")
    t0: Mapped[float | None] = mapped_column()
    t1: Mapped[float | None] = mapped_column()
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FindingComment(Base):
    __tablename__ = "finding_comments"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    finding_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("findings.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


# ---------- derived channels + workbooks ----------

class Formula(Base):
    """Program-level derived channel: computed for every run that has its inputs, on every ingest."""

    __tablename__ = "formulas"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    unit: Mapped[str] = mapped_column(String(32), default="")
    expression: Mapped[str] = mapped_column(Text)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("program_id", "name"),)


class Workbook(Base):
    """Saved analysis template (channels by name). Applies to any run in the program that has those channels."""

    __tablename__ = "workbooks"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    spec: Mapped[dict] = mapped_column(JSON)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("program_id", "name"),)


# ---------- connections: API keys (service accounts), webhooks (outbox), data-source imports ----------

class ApiKey(Base):
    """Program-scoped machine credential. Backed by a service User that is a member of the program,
    so every existing access rule applies unchanged. Only a SHA-256 of the secret is stored."""

    __tablename__ = "api_keys"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))  # the service account
    name: Mapped[str] = mapped_column(String(100))
    prefix: Mapped[str] = mapped_column(String(16), unique=True)
    secret_hash: Mapped[str] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(32))
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Webhook(Base):
    __tablename__ = "webhooks"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    url: Mapped[str] = mapped_column(String(1000))
    secret: Mapped[str] = mapped_column(String(64))  # HMAC key, shown once at creation
    events: Mapped[list] = mapped_column(JSON)
    format: Mapped[str] = mapped_column(String(16), default="json")  # json | slack
    active: Mapped[bool] = mapped_column(default=True)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class WebhookDelivery(Base):
    """Transactional outbox row: written in the same transaction as the event, delivered by the worker."""

    __tablename__ = "webhook_deliveries"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    webhook_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("webhooks.id", ondelete="CASCADE"), index=True)
    event: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | ok | failed
    attempts: Mapped[int] = mapped_column(default=0)
    response_code: Mapped[int | None] = mapped_column()
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Import(Base):
    """A pull from an external data source (PX4 Flight Review, URL) into a program, with provenance."""

    __tablename__ = "imports"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    source: Mapped[str] = mapped_column(String(32))  # px4_review | url
    ref: Mapped[str] = mapped_column(String(1000))  # log id or URL
    name: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued | downloading | done | failed
    error: Mapped[str] = mapped_column(Text, default="")
    bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"))
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Source(Base):
    """A connected context system (chat, tickets, wiki, code, documents). Its token is AES-GCM sealed; only the
    index of what it holds (title, link, snippet) is copied, the documents stay in the source."""

    __tablename__ = "sources"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))  # mattermost | gitlab | …
    name: Mapped[str] = mapped_column(String(100))
    base_url: Mapped[str] = mapped_column(String(1000))
    token_enc: Mapped[str] = mapped_column(Text)
    scope: Mapped[str] = mapped_column(String(1000), default="")  # optional: channels / projects to index
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued | syncing | ok | failed
    error: Mapped[str] = mapped_column(Text, default="")
    items: Mapped[int] = mapped_column(default=0)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Agent(Base):
    """A saved instruction the AI runs on its own: on every new run of the program, or daily. It acts as its own
    read-only service account (like an API key), so it sees exactly this program and nothing else."""

    __tablename__ = "agents"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))  # its service account
    name: Mapped[str] = mapped_column(String(100))
    instruction: Mapped[str] = mapped_column(Text)
    trigger: Mapped[str] = mapped_column(String(16))  # run | daily
    hour_utc: Mapped[int] = mapped_column(default=6)  # daily agents
    only_flagged: Mapped[bool] = mapped_column(default=True)  # run agents: skip runs with no findings / failed checks
    notify: Mapped[bool] = mapped_column(default=True)  # post its report through the program's webhooks
    enabled: Mapped[bool] = mapped_column(default=True)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AgentRun(Base):
    __tablename__ = "agent_runs"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), index=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued | running | done | failed | skipped
    reply: Mapped[str] = mapped_column(Text, default="")
    trace: Mapped[list | None] = mapped_column(JSON)
    citations: Mapped[list | None] = mapped_column(JSON)
    evidence: Mapped[list | None] = mapped_column(JSON)
    provider: Mapped[str] = mapped_column(String(16), default="")
    model: Mapped[str] = mapped_column(String(200), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    seconds: Mapped[float | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class SourceItem(Base):
    __tablename__ = "source_items"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    ext_id: Mapped[str] = mapped_column(String(255))
    kind: Mapped[str] = mapped_column(String(32))  # message | issue | merge_request | commit | page | document
    title: Mapped[str] = mapped_column(String(500))
    url: Mapped[str] = mapped_column(String(2000))
    snippet: Mapped[str] = mapped_column(Text, default="")
    author: Mapped[str] = mapped_column(String(255), default="")
    container: Mapped[str] = mapped_column(String(255), default="")  # channel / project / space
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("source_id", "ext_id"),)


# ---------- procedures: step-by-step test execution stamped onto the run's timeline ----------

class Procedure(Base):
    """Reusable checklist, e.g. "Arm" → "Hover 30 s" → "Step input roll" → "Land". steps: [{title, expected}]."""

    __tablename__ = "procedures"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    steps: Mapped[list] = mapped_column(JSON)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("program_id", "name"),)


class Execution(Base):
    """One procedure run against one run (live or recorded). steps: [{title, expected, t_start_ns, t_end_ns,
    result: pass|fail|skip|None, note, by}] — the step windows are on the run's own time base."""

    __tablename__ = "executions"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    procedure_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("procedures.id"), index=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="running")  # running | done | aborted
    steps: Mapped[list] = mapped_column(JSON)
    started_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CsvTemplate(Base):
    """Mapping Wizard result saved per lab/program: a CSV layout signature → how to read it (csvmap.CsvMapping)."""

    __tablename__ = "csv_templates"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    # NULL = org-wide; a program's own templates go with the program (never become org-wide)
    program_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("programs.id", ondelete="CASCADE"), index=True,
                                                          nullable=True)
    name: Mapped[str] = mapped_column(String(200))
    signature: Mapped[str] = mapped_column(String(64), index=True)
    mapping: Mapped[dict] = mapped_column(JSON)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("program_id", "name"),)


class Icd(Base):
    """Interface Control Document for avionics buses: 1553 (RT/SA/word/bits) and ARINC 429 (label/SDI/bits) →
    engineering values. rows: [icd.IcdRow]. Every Chapter 10 file in the program is decoded with its ICDs."""

    __tablename__ = "icds"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    rows: Mapped[list] = mapped_column(JSON)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("program_id", "name"),)


class Share(Base):
    """Share Portal grant: one run (or part of it) to someone outside the program — a person (email) or a whole
    external org — limited to listed channels and a time window, until it expires or is revoked."""

    __tablename__ = "shares"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)  # owner org
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"), index=True)
    grantee_email: Mapped[str | None] = mapped_column(String(320), index=True, nullable=True)
    grantee_org: Mapped[str | None] = mapped_column(String(100), index=True, nullable=True)
    channels: Mapped[list] = mapped_column(JSON)  # channel names; never empty
    t0_s: Mapped[float | None] = mapped_column(nullable=True)  # window, s from run start
    t1_s: Mapped[float | None] = mapped_column(nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    access_count: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Milestone(Base):
    """Program Tracker milestone, e.g. "CDR", "First flight", "DGQA trials". Optionally gated on a test plan: done
    when every test point in it is closed."""

    __tablename__ = "milestones"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    due: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    plan_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("test_plans.id", ondelete="SET NULL"), nullable=True)
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Risk(Base):
    """Program risk on a 5 × 5 likelihood × impact matrix, with mitigation and owner."""

    __tablename__ = "risks"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    likelihood: Mapped[int] = mapped_column(Integer)
    impact: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="open")  # open | mitigating | closed
    mitigation: Mapped[str] = mapped_column(Text, default="")
    owner: Mapped[str] = mapped_column(String(320), default="")
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Device(Base):
    """Edge agent at a range / on a vehicle: identified by its Ed25519 public key (device_id = first 16 hex of
    SHA-256(public key)); every request it makes is signed. Registered into one program by a person, revocable."""

    __tablename__ = "devices"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    device_id: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    public_key: Mapped[str] = mapped_column(String(64))  # hex, 32 bytes
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ChunkedUpload(Base):
    """Resumable upload from an edge agent: chunks (each SHA-256 checked) land in staging; on completion the
    whole file's SHA-256 is verified and it enters the normal ingest path as an immutable raw upload."""

    __tablename__ = "chunked_uploads"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    device_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("devices.id"), index=True)  # edge agent, or
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), index=True)  # a person's browser
    opts: Mapped[dict | None] = mapped_column(JSON)  # browser: name, mapping, test_points, last_modified
    filename: Mapped[str] = mapped_column(String(255))
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64), index=True)  # browser: set from the assembled file
    chunk_size: Mapped[int] = mapped_column(Integer)
    received: Mapped[list] = mapped_column(JSON)  # chunk indexes stored so far
    status: Mapped[str] = mapped_column(String(16), default="open")  # open | complete | abandoned
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AnalystSession(Base):
    """Multi-turn persistent AI Analyst session, strictly scoped to (org_id, user_id)."""

    __tablename__ = "analyst_sessions"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    program_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("programs.id", ondelete="SET NULL"), nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AnalystMessage(Base):
    __tablename__ = "analyst_messages"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("analyst_sessions.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))  # user | assistant
    content: Mapped[str] = mapped_column(Text)
    tool_calls: Mapped[list] = mapped_column(JSON, default=list)
    citations: Mapped[list] = mapped_column(JSON, default=list)
    grounding: Mapped[dict] = mapped_column(JSON, default=dict)
    evidence: Mapped[list | None] = mapped_column(JSON)  # charts behind the answer: run, channel, window, limits
    seconds: Mapped[float | None] = mapped_column()  # how long the answer took ("worked for 14 s")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


# ---------- Defense Apps: Flight Test Cards, FRACAS, Calibration Manager, HIL Bench Manager ----------


class FlightTestCard(Base):
    """Printable / tablet sortie card per flight or test run: preflight items, test points, limits, abort rules."""

    __tablename__ = "flight_test_cards"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    card_number: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(300))
    asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"), nullable=True)
    plan_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("test_plans.id", ondelete="SET NULL"), nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"), nullable=True)
    pilot: Mapped[str] = mapped_column(String(200), default="")
    conductor: Mapped[str] = mapped_column(String(200), default="")
    weather_limits: Mapped[str] = mapped_column(Text, default="")
    abort_criteria: Mapped[str] = mapped_column(Text, default="")
    preflight_items: Mapped[list] = mapped_column(JSON, default=list)  # [{item, checked}]
    points: Mapped[list] = mapped_column(
        JSON, default=list
    )  # [{code, condition, target, limit_text, abort_rule, status}]
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft|briefed|active|debriefed|closed
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("program_id", "card_number"),)


class FracasReport(Base):
    """Failure Reporting, Analysis, and Corrective Action System: failure -> root cause -> fix -> retest -> closed."""

    __tablename__ = "fracas_reports"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    code: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(300))
    severity: Mapped[str] = mapped_column(String(16), default="major")  # critical|major|minor
    status: Mapped[str] = mapped_column(String(24), default="open")  # open|root_cause|corrective_action|retest|closed
    asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"), nullable=True)
    failure_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"), nullable=True)
    retest_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"), nullable=True)
    finding_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("findings.id", ondelete="SET NULL"), nullable=True)
    test_point_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("test_points.id", ondelete="SET NULL"), nullable=True
    )
    t0_s: Mapped[float | None] = mapped_column(nullable=True)
    t1_s: Mapped[float | None] = mapped_column(nullable=True)
    failure_mode: Mapped[str] = mapped_column(Text, default="")
    root_cause: Mapped[str] = mapped_column(Text, default="")
    corrective_action: Mapped[str] = mapped_column(Text, default="")
    waiver_reason: Mapped[str] = mapped_column(Text, default="")
    owner: Mapped[str] = mapped_column(String(320), default="")
    closed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("program_id", "code"),)


class CalibrationCert(Base):
    """Sensor calibration certificate + expiry; blocks procedure execution on expired calibrations unless overridden."""

    __tablename__ = "calibration_certs"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID | None] = mapped_column(  # NULL = org-wide; a program's own certs go with it
        ForeignKey("programs.id", ondelete="CASCADE"), index=True, nullable=True
    )
    asset_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("assets.id", ondelete="SET NULL"), index=True, nullable=True
    )
    sensor_name: Mapped[str] = mapped_column(String(200))
    serial_number: Mapped[str] = mapped_column(String(100), default="")
    channel_pattern: Mapped[str] = mapped_column(String(255))
    cert_number: Mapped[str] = mapped_column(String(100))
    lab_name: Mapped[str] = mapped_column(String(200), default="")
    uncertainty: Mapped[str] = mapped_column(String(100), default="")
    calibrated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="active")  # active|revoked
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class HilBench(Base):
    """Hardware-in-the-loop test bench inventory."""

    __tablename__ = "hil_benches"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    location: Mapped[str] = mapped_column(String(200), default="")
    hardware_stack: Mapped[str] = mapped_column(Text, default="")
    icd_summary: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="available")  # available|maintenance|offline
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("org_id", "name"),)


class HilBooking(Base):
    """Scheduled or completed HIL bench session; links HIL run + flight run for HIL-vs-flight comparison."""

    __tablename__ = "hil_bookings"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    bench_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("hil_benches.id", ondelete="CASCADE"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    firmware_version: Mapped[str] = mapped_column(String(200), default="")
    setup_notes: Mapped[str] = mapped_column(Text, default="")
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"), nullable=True)
    flight_compare_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("runs.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), default="scheduled")  # scheduled|active|completed|cancelled
    booked_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


# ---------- P10 Autonomy Data: Label Schemas, Time-Series Segments, Curated Datasets with SHA-256 Lineage ----------


class LabelSchema(Base):
    """Program label taxonomy for autonomy / ML data curation."""

    __tablename__ = "label_schemas"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    labels: Mapped[list] = mapped_column(JSON, default=list)  # [{name, color, description}]
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("program_id", "name"),)


class DataSegment(Base):
    """Labeled time slice [t0_s, t1_s] of a real run, human-annotated or auto-proposed from telemetry."""

    __tablename__ = "data_segments"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(100))
    split: Mapped[str] = mapped_column(String(16), default="train")  # train|val|test
    t0_s: Mapped[float] = mapped_column()
    t1_s: Mapped[float] = mapped_column()
    source: Mapped[str] = mapped_column(String(16), default="human")  # human|auto_rule|ai_watch
    review_status: Mapped[str] = mapped_column(String(16), default="draft")  # draft|approved|rejected
    notes: Mapped[str] = mapped_column(Text, default="")
    channels: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AutonomyDataset(Base):
    """Immutable curated dataset version locking approved DataSegments and per-segment raw SHA-256 lineage."""

    __tablename__ = "autonomy_datasets"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    version: Mapped[str] = mapped_column(String(40), default="v1")
    segment_ids: Mapped[list] = mapped_column(JSON, default=list)
    channels: Mapped[list] = mapped_column(JSON, default=list)
    sample_rate_hz: Mapped[float | None] = mapped_column(nullable=True)
    manifest: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("program_id", "name", "version"),)


# ---------- maritime suite: vessel records, logs, sea-trial certification ----------

class VesselProfile(Base):
    """1-to-1 extension for maritime Assets (vessel, uuv, usv, auv): identifiers, limits, maintenance schedule."""

    __tablename__ = "vessel_profiles"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), unique=True, index=True)
    imo: Mapped[str] = mapped_column(String(32), default="")
    mmsi: Mapped[str] = mapped_column(String(32), default="")
    callsign: Mapped[str] = mapped_column(String(32), default="")
    hull_class: Mapped[str] = mapped_column(String(100), default="")
    max_depth_m: Mapped[float | None] = mapped_column(nullable=True)
    baseline_hours: Mapped[float] = mapped_column(default=0.0)
    service_interval_hours: Mapped[float] = mapped_column(default=250.0)
    last_service_hours: Mapped[float] = mapped_column(default=0.0)
    last_service_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    config_summary: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(24), default="active")  # active | maintenance | drydock | decommissioned
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class VesselLog(Base):
    """Per-vessel living record: faults, maintenance, inspections, modifications, sea trials."""

    __tablename__ = "vessel_logs"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(24))  # fault | maintenance | inspection | modification | sea_trial
    severity: Mapped[str] = mapped_column(String(16), default="medium")  # low | medium | high | critical
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[str] = mapped_column(Text, default="")
    hours_at_event: Mapped[float | None] = mapped_column(nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"),
                                                     nullable=True, index=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class SeaTrialReport(Base):
    """Persisted sea-trial validation & certification summary per run."""

    __tablename__ = "sea_trial_reports"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), unique=True, index=True)
    vessel_asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"),
                                                               nullable=True, index=True)
    verdict: Mapped[str] = mapped_column(String(24))  # pass | fail | conditional
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    weather: Mapped[dict] = mapped_column(JSON, default=dict)
    certified_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    certified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
