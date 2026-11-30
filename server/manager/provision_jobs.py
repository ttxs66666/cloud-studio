"""Persist reviewed instance creation jobs and reserve their resource identities."""

from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
import json
from pathlib import Path
import re
import secrets
import sqlite3
import unicodedata
import uuid

from creation_plan import CreationPlan


class ProvisionState(str, Enum):
    PENDING_CONFIRMATION = "pending_confirmation"
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DESTROYED = "destroyed"


class ProvisionConflict(ValueError):
    """A request conflicts with a reservation or the recorded job state."""


class ProvisionJobNotFound(LookupError):
    """The operation is unavailable to the supplied owner."""


@dataclass(frozen=True)
class ProvisionJob:
    operation_id: str
    slug: str
    owner_id: str
    plan: CreationPlan
    state: ProvisionState
    created_at: str
    queued_at: str | None
    started_at: str | None
    finished_at: str | None
    failure_code: str | None

    @property
    def instance_id(self) -> str:
        return f"{self.slug}-{self.plan.kind}"


@dataclass(frozen=True)
class ExecutionClaim:
    """Internal worker record. Only ProvisionJob belongs in user-facing responses."""

    job: ProvisionJob
    executor_id: str
    claim_id: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).strip().casefold()


def _job(row: sqlite3.Row) -> ProvisionJob:
    fields = json.loads(row["plan_json"])
    fields["shared_agent_ids"] = tuple(fields["shared_agent_ids"])
    return ProvisionJob(
        operation_id=row["operation_id"],
        slug=row["slug"],
        owner_id=row["owner_id"],
        plan=CreationPlan(**fields),
        state=ProvisionState(row["state"]),
        created_at=row["created_at"],
        queued_at=row["queued_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        failure_code=row["failure_code"],
    )


class ProvisionJobStore:
    def __init__(
        self,
        database_path: str | Path,
        *,
        existing_slugs: Iterable[str] = (),
        existing_names: Iterable[str] = (),
        tenant_limit: int | None = None,
    ) -> None:
        self.database_path = Path(database_path)
        self.tenant_limit = tenant_limit
        with self._write() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS provision_jobs (
                    operation_id TEXT PRIMARY KEY NOT NULL,
                    slug TEXT NOT NULL UNIQUE,
                    owner_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    name_key TEXT NOT NULL UNIQUE,
                    plan_json TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN (
                        'pending_confirmation', 'queued', 'running', 'succeeded', 'failed', 'destroyed'
                    )),
                    created_at TEXT NOT NULL,
                    queued_at TEXT,
                    started_at TEXT,
                    finished_at TEXT,
                    executor_id TEXT,
                    claim_id TEXT,
                    failure_code TEXT,
                    UNIQUE (owner_id, idempotency_key)
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS provision_existing_slugs (slug TEXT PRIMARY KEY NOT NULL)
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS provision_existing_names (name_key TEXT PRIMARY KEY NOT NULL)
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS local_verifiers (operation TEXT PRIMARY KEY, verifier TEXT NOT NULL)
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS provision_queue ON provision_jobs (state, queued_at)
            """)
            self._register_existing(connection, existing_slugs, existing_names)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def register_existing(self, *, slugs: Iterable[str], names: Iterable[str]) -> None:
        """Add reservations from the trusted instance catalog before accepting jobs."""
        with self._write() as connection:
            self._register_existing(connection, slugs, names)

    @staticmethod
    def _register_existing(
        connection: sqlite3.Connection, slugs: Iterable[str], names: Iterable[str]
    ) -> None:
        connection.executemany(
            "INSERT OR IGNORE INTO provision_existing_slugs VALUES (?)",
            ((slug,) for slug in slugs),
        )
        connection.executemany(
            "INSERT OR IGNORE INTO provision_existing_names VALUES (?)",
            ((_name_key(name),) for name in names),
        )

    @staticmethod
    def _request(plan: CreationPlan, owner_id: str, idempotency_key: str) -> tuple[str, str]:
        if not isinstance(plan, CreationPlan):
            raise TypeError("Expected a validated CreationPlan")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("An owner ID is required")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 128:
            raise ValueError("An idempotency key of 1 to 128 characters is required")

        return json.dumps(asdict(plan), ensure_ascii=False, sort_keys=True), _name_key(plan.name)

    def create_job(self, plan: CreationPlan, owner_id: str, idempotency_key: str) -> ProvisionJob:
        """Create a reservation and job together, or return the owner's exact prior request."""
        plan_json, name_key = self._request(plan, owner_id, idempotency_key)
        with self._write() as connection:
            return self._reserve(connection, plan_json, name_key, owner_id, idempotency_key)

    def _reserve(self, connection, plan_json, name_key, owner_id, idempotency_key):
        previous = connection.execute(
            "SELECT * FROM provision_jobs WHERE owner_id = ? AND idempotency_key = ?",
            (owner_id, idempotency_key),
        ).fetchone()
        if previous:
            if previous["plan_json"] != plan_json:
                raise ProvisionConflict("此请求编号已用于另一份创建计划。")
            return _job(previous)

        name_reserved = connection.execute("""
            SELECT 1 FROM provision_jobs WHERE name_key = ? AND state != 'destroyed'
            UNION ALL SELECT 1 FROM provision_existing_names WHERE name_key = ?
        """, (name_key, name_key)).fetchone()
        if name_reserved:
            raise ProvisionConflict("此实例名称已被使用或预留。")
        self._require_capacity(connection)

        for _attempt in range(16):
            slug = f"i-{secrets.token_hex(12)}"
            operation_id = uuid.uuid4().hex
            collision = connection.execute("""
                SELECT 1 FROM provision_jobs WHERE slug = ? OR operation_id = ?
                UNION ALL SELECT 1 FROM provision_existing_slugs WHERE slug = ?
            """, (slug, operation_id, slug)).fetchone()
            if collision is None:
                break
        else:
            raise RuntimeError("Could not reserve a unique instance and operation ID")

        connection.execute("""
            INSERT INTO provision_jobs (
                operation_id, slug, owner_id, idempotency_key, name_key, plan_json, state, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (operation_id, slug, owner_id, idempotency_key, name_key, plan_json,
              ProvisionState.PENDING_CONFIRMATION, _now()))
        return _job(self._owned_row(connection, operation_id, owner_id))

    def submission_verifier(self, owner_id, request_id):
        with closing(self._connect()) as connection:
            row = connection.execute("""
                SELECT verifier FROM local_verifiers INNER JOIN provision_jobs ON operation = operation_id
                WHERE owner_id = ? AND idempotency_key = ?
            """, (owner_id, request_id)).fetchone()
            return row[0] if row else None

    def submission_kind(self, owner_id, request_id):
        """A retry of a request from an older workbench keeps its original template."""
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT plan_json FROM provision_jobs WHERE owner_id=? AND idempotency_key=?",
                (owner_id, request_id),
            ).fetchone()
            return json.loads(row[0])["kind"] if row else None

    def _require_capacity(self, connection, slug=None):
        if self.tenant_limit is None:
            return
        count = connection.execute("""
            SELECT count(*) FROM (
                SELECT slug FROM provision_jobs WHERE state NOT IN ('failed', 'destroyed')
                UNION SELECT slug FROM provision_existing_slugs
            ) WHERE slug IS NOT ?
        """, (slug,)).fetchone()[0]
        if count >= self.tenant_limit:
            raise ProvisionConflict("已达到本机账号服务支持的实例数量。")

    def submit_job(self, plan, owner_id, request_id, proposed_verifier, *, existing_slugs, existing_names):
        """Commit the reservation, first verifier and queue admission together."""
        plan_json, name_key = self._request(plan, owner_id, request_id)
        with self._write() as connection:
            self._register_existing(connection, existing_slugs, existing_names)
            job = self._reserve(connection, plan_json, name_key, owner_id, request_id)
            saved = connection.execute("SELECT verifier FROM local_verifiers WHERE operation = ?", (job.operation_id,)).fetchone()
            if saved is not None and saved[0] != proposed_verifier:
                return job, saved[0]
            if saved is None:
                if job.state != ProvisionState.PENDING_CONFIRMATION:
                    raise ProvisionConflict("此作业的密码记录不可用。")
                connection.execute("INSERT INTO local_verifiers VALUES (?, ?)", (job.operation_id, proposed_verifier))
            if job.state == ProvisionState.PENDING_CONFIRMATION:
                connection.execute("UPDATE provision_jobs SET state = ?, queued_at = ? WHERE operation_id = ?",
                                   (ProvisionState.QUEUED, _now(), job.operation_id))
                job = _job(self._owned_row(connection, job.operation_id, owner_id))
            return job, proposed_verifier

    @staticmethod
    def _owned_row(connection: sqlite3.Connection, operation_id: str, owner_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM provision_jobs WHERE operation_id = ? AND owner_id = ?",
            (operation_id, owner_id),
        ).fetchone()
        if row is None:
            raise ProvisionJobNotFound("找不到此创建作业。")
        return row

    def get_job(self, operation_id: str, *, owner_id: str) -> ProvisionJob:
        with closing(self._connect()) as connection:
            return _job(self._owned_row(connection, operation_id, owner_id))

    def get_maintenance_job(self, operation_id):
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT * FROM provision_jobs WHERE operation_id = ?", (operation_id,)).fetchone()
            if row is None:
                raise ProvisionJobNotFound("找不到此创建作业。")
            return _job(row)

    def retry_failed_job(self, operation_id, *, owner_id, existing_slugs, existing_names):
        with self._write() as connection:
            row = self._owned_row(connection, operation_id, owner_id)
            if row["state"] != ProvisionState.FAILED:
                raise ProvisionConflict("只能重试失败的作业。")
            if connection.execute("SELECT 1 FROM local_verifiers WHERE operation = ?", (operation_id,)).fetchone() is None:
                raise ProvisionConflict("此作业的密码记录不可用。")
            self._register_existing(connection, existing_slugs, existing_names)
            self._require_capacity(connection, row["slug"])
            connection.execute("""
                UPDATE provision_jobs SET state = ?, queued_at = ?, started_at = NULL, finished_at = NULL,
                    executor_id = NULL, claim_id = NULL, failure_code = NULL WHERE operation_id = ?
            """, (ProvisionState.QUEUED, _now(), operation_id))
            return _job(self._owned_row(connection, operation_id, owner_id))

    def confirm_job(
        self,
        operation_id: str,
        *,
        owner_id: str,
        expected_state: ProvisionState = ProvisionState.PENDING_CONFIRMATION,
    ) -> ProvisionJob:
        with self._write() as connection:
            row = self._owned_row(connection, operation_id, owner_id)
            if expected_state != ProvisionState.PENDING_CONFIRMATION or row["state"] != expected_state:
                raise ProvisionConflict("作业状态已变化，请查看当前进度。")
            connection.execute("""
                UPDATE provision_jobs SET state = ?, queued_at = ? WHERE operation_id = ?
            """, (ProvisionState.QUEUED, _now(), operation_id))
            return _job(self._owned_row(connection, operation_id, owner_id))

    def claim_next_job(self, *, executor_id: str) -> ExecutionClaim | None:
        if not isinstance(executor_id, str) or not executor_id.strip():
            raise ValueError("An executor ID is required")
        with self._write() as connection:
            row = connection.execute("""
                SELECT * FROM provision_jobs WHERE state = ? ORDER BY queued_at, rowid LIMIT 1
            """, (ProvisionState.QUEUED,)).fetchone()
            if row is None:
                return None
            claim_id = uuid.uuid4().hex
            connection.execute("""
                UPDATE provision_jobs SET state = ?, started_at = ?, executor_id = ?, claim_id = ?
                WHERE operation_id = ?
            """, (ProvisionState.RUNNING, _now(), executor_id, claim_id, row["operation_id"]))
            updated = self._owned_row(connection, row["operation_id"], row["owner_id"])
            return ExecutionClaim(_job(updated), executor_id, claim_id)

    def list_running_claims(self, *, executor_id: str) -> tuple[ExecutionClaim, ...]:
        """Recover a stable executor's records for reconciliation after a restart."""
        with closing(self._connect()) as connection:
            rows = connection.execute("""
                SELECT * FROM provision_jobs WHERE state = ? AND executor_id = ? ORDER BY started_at, rowid
            """, (ProvisionState.RUNNING, executor_id))
            return tuple(ExecutionClaim(_job(row), executor_id, row["claim_id"]) for row in rows)

    def mark_destroyed(self, slug: str, *, name: str = "") -> None:
        """Release capacity and display name reservations after a managed studio is destroyed."""
        with self._write() as connection:
            connection.execute(
                "UPDATE provision_jobs SET state = ?, finished_at = ?, name_key = name_key || '#' || operation_id "
                "WHERE slug = ? AND state != 'destroyed'",
                (ProvisionState.DESTROYED, _now(), slug),
            )
            connection.execute("DELETE FROM provision_existing_slugs WHERE slug = ?", (slug,))
            if name:
                connection.execute("DELETE FROM provision_existing_names WHERE name_key = ?", (_name_key(name),))

    def finish_job(
        self,
        claim: ExecutionClaim,
        outcome: ProvisionState,
        *,
        expected_state: ProvisionState = ProvisionState.RUNNING,
        failure_code: str | None = None,
    ) -> ProvisionJob:
        """Record the executor's observed result and retain all reservations on failure."""
        if outcome not in (ProvisionState.SUCCEEDED, ProvisionState.FAILED):
            raise ValueError("Only success and failure are final outcomes")
        if outcome == ProvisionState.FAILED:
            if not isinstance(failure_code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", failure_code):
                raise ValueError("A failure code is required for a failed job")
        elif failure_code is not None:
            raise ValueError("A succeeded job cannot have a failure code")

        operation_id, owner_id = claim.job.operation_id, claim.job.owner_id
        with self._write() as connection:
            row = self._owned_row(connection, operation_id, owner_id)
            if (expected_state != ProvisionState.RUNNING or row["state"] != expected_state
                    or row["executor_id"] != claim.executor_id or row["claim_id"] != claim.claim_id):
                raise ProvisionConflict("作业进度或执行记录已变化。")
            connection.execute("""
                UPDATE provision_jobs SET state = ?, finished_at = ?, failure_code = ? WHERE operation_id = ?
            """, (outcome, _now(), failure_code, operation_id))
            return _job(self._owned_row(connection, operation_id, owner_id))
