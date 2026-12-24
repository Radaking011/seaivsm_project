"""Local SQLite + artifact directory persistence for SE-AI-VSM specification projects.

Strictly isolated from ``auth.db`` and the empirical PostgreSQL database.
Stores project metadata and immutable revision snapshots with original image
integrity checking and atomic failed-save rollback protection.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from src.specification.graph_validation import ValidationResult, validate_process_graph
from src.specification.image_processing.graph_adapter import summarize_graph_review_state
from src.specification.process_models import ProcessGraph

PROJECTS_DIR_ENV_VAR = "SE_AI_VSM_PROJECTS_DIR"
_SAFE_SLUG_PATTERN = re.compile(r"[^A-Za-z0-9_.\-]+")


class ProjectPersistenceError(Exception):
    """Base exception for project persistence operations."""


class ProjectNotFoundError(ProjectPersistenceError):
    """Raised when a requested project or revision cannot be located."""


class ProjectIntegrityError(ProjectPersistenceError):
    """Raised when stored image artifacts or graph payloads fail integrity checks."""


def resolve_default_projects_dir() -> Path:
    """Resolve local project workspace directory (%LOCALAPPDATA%\\SE-AI-VSM\\projects)."""
    override = os.environ.get(PROJECTS_DIR_ENV_VAR, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "SE-AI-VSM" / "projects"
    return Path.home() / "AppData" / "Local" / "SE-AI-VSM" / "projects"


@dataclass(frozen=True)
class ProjectSummary:
    """Metadata summary for listing saved specification projects."""

    project_id: str
    name: str
    description: Optional[str]
    created_at_utc: str
    updated_at_utc: str
    created_by: Optional[str]
    original_image_filename: str
    original_image_sha256: str
    current_revision: int
    latest_is_valid: bool = False
    latest_is_confirmed: bool = False


@dataclass(frozen=True)
class ProjectRevisionRecord:
    """Metadata summary of an individual project save revision."""

    revision_id: int
    project_id: str
    revision_number: int
    saved_at_utc: str
    saved_by: Optional[str]
    change_note: str
    is_structurally_valid: bool
    is_human_confirmed: bool
    review_summary: Dict[str, Any] = field(default_factory=dict)


@dataclass
class OpenedProject:
    """Full reopened project state including verified image bytes and canonical ProcessGraph."""

    summary: ProjectSummary
    revision: ProjectRevisionRecord
    revisions: List[ProjectRevisionRecord]
    process_graph: ProcessGraph
    validation_result: ValidationResult
    extraction_metadata: Dict[str, Any]
    original_image_bytes: bytes
    original_image_path: Path
    image_integrity_ok: bool


def _atomic_write_bytes_if_missing(target_path: Path, payload: bytes) -> None:
    """Write ``payload`` atomically via temporary file without mutating an existing target."""
    if target_path.exists():
        existing_sha = hashlib.sha256(target_path.read_bytes()).hexdigest()
        incoming_sha = hashlib.sha256(payload).hexdigest()
        if existing_sha != incoming_sha:
            raise ProjectIntegrityError(
                f"Immutable artifact conflict at '{target_path}': existing SHA-256 differs from payload."
            )
        return

    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target_path.parent), prefix=".tmp_img_", suffix=".part")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


class ProjectStore:
    """SQLite-backed project and revision persistence manager isolated from auth & empirical DBs."""

    def __init__(self, root_dir: Optional[Path | str] = None) -> None:
        self.root_dir = Path(root_dir).resolve() if root_dir is not None else resolve_default_projects_dir()
        self.artifacts_dir = self.root_dir / "artifacts"
        self.db_path = self.root_dir / "projects.db"
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA journal_mode = WAL;")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS projects (
                        project_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        description TEXT,
                        created_at_utc TEXT NOT NULL,
                        updated_at_utc TEXT NOT NULL,
                        created_by TEXT,
                        original_image_filename TEXT NOT NULL,
                        original_image_relpath TEXT NOT NULL,
                        original_image_sha256 TEXT NOT NULL,
                        current_revision INTEGER NOT NULL CHECK (current_revision >= 1)
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS project_revisions (
                        revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
                        revision_number INTEGER NOT NULL CHECK (revision_number >= 1),
                        saved_at_utc TEXT NOT NULL,
                        saved_by TEXT,
                        change_note TEXT NOT NULL,
                        extraction_metadata_json TEXT NOT NULL,
                        process_graph_json TEXT NOT NULL,
                        validation_result_json TEXT NOT NULL,
                        review_summary_json TEXT NOT NULL,
                        is_structurally_valid INTEGER NOT NULL CHECK (is_structurally_valid IN (0, 1)),
                        is_human_confirmed INTEGER NOT NULL CHECK (is_human_confirmed IN (0, 1)),
                        UNIQUE (project_id, revision_number)
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_revisions_project_rev ON project_revisions(project_id, revision_number DESC);"
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def create_project(
        self,
        *,
        name: str,
        original_image_bytes: bytes,
        original_image_filename: str,
        process_graph: ProcessGraph,
        extraction_metadata: Optional[Dict[str, Any]] = None,
        description: Optional[str] = None,
        created_by: Optional[str] = None,
        change_note: str = "Initial flowchart extraction",
    ) -> OpenedProject:
        """Create a new project with revision 1 atomically preserving the original uploaded image."""
        clean_name = (name or "").strip()
        if not clean_name:
            raise ProjectPersistenceError("Project name cannot be empty.")
        if not isinstance(original_image_bytes, (bytes, bytearray)) or len(original_image_bytes) == 0:
            raise ProjectPersistenceError("Original image bytes cannot be empty.")
        img_bytes = bytes(original_image_bytes)
        clean_img_name = Path(original_image_filename or "flowchart.png").name.strip() or "flowchart.png"
        img_sha = hashlib.sha256(img_bytes).hexdigest()

        # Serialize and validate ProcessGraph before touching disk/DB
        if not isinstance(process_graph, ProcessGraph):
            raise ProjectPersistenceError("process_graph must be a ProcessGraph instance.")
        graph_json = process_graph.to_json(indent=2)
        val_res = validate_process_graph(process_graph)
        val_json = val_res.model_dump_json()
        review_summary = summarize_graph_review_state(process_graph)
        review_json = json.dumps(review_summary, sort_keys=True)
        meta_json = json.dumps(extraction_metadata or {}, default=str, sort_keys=True)

        project_id = f"proj_{uuid.uuid4().hex[:12]}"
        safe_ext = _SAFE_SLUG_PATTERN.sub("", Path(clean_img_name).suffix.lower()) or ".png"
        rel_img_path = f"{project_id}/original_{img_sha[:16]}{safe_ext}"
        abs_img_path = self.artifacts_dir / rel_img_path
        _atomic_write_bytes_if_missing(abs_img_path, img_bytes)

        now_iso = datetime.now(timezone.utc).isoformat()
        is_valid_int = 1 if val_res.is_valid else 0
        is_conf_int = 1 if bool(process_graph.metadata.get("is_human_confirmed", False)) else 0

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO projects (
                        project_id, name, description, created_at_utc, updated_at_utc,
                        created_by, original_image_filename, original_image_relpath,
                        original_image_sha256, current_revision
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1);
                    """,
                    (
                        project_id,
                        clean_name,
                        description.strip() if description and description.strip() else None,
                        now_iso,
                        now_iso,
                        created_by,
                        clean_img_name,
                        rel_img_path,
                        img_sha,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO project_revisions (
                        project_id, revision_number, saved_at_utc, saved_by, change_note,
                        extraction_metadata_json, process_graph_json, validation_result_json,
                        review_summary_json, is_structurally_valid, is_human_confirmed
                    ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        project_id,
                        now_iso,
                        created_by,
                        change_note.strip() or "Initial flowchart extraction",
                        meta_json,
                        graph_json,
                        val_json,
                        review_json,
                        is_valid_int,
                        is_conf_int,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        return self.open_project(project_id)

    def save_revision(
        self,
        project_id: str,
        *,
        process_graph: ProcessGraph,
        extraction_metadata: Optional[Dict[str, Any]] = None,
        saved_by: Optional[str] = None,
        change_note: str = "Updated process graph",
        rename_project_to: Optional[str] = None,
    ) -> OpenedProject:
        """Append an immutable new revision without modifying earlier revisions.

        If payload validation or database write fails, the prior valid revision stays untouched.
        """
        if not isinstance(process_graph, ProcessGraph):
            raise ProjectPersistenceError("process_graph must be a ProcessGraph instance.")
        # Strict validation before beginning transaction
        graph_json = process_graph.to_json(indent=2)
        ProcessGraph.from_json(graph_json)
        val_res = validate_process_graph(process_graph)
        val_json = val_res.model_dump_json()
        review_summary = summarize_graph_review_state(process_graph)
        review_json = json.dumps(review_summary, sort_keys=True)

        now_iso = datetime.now(timezone.utc).isoformat()
        is_valid_int = 1 if val_res.is_valid else 0
        is_conf_int = 1 if bool(process_graph.metadata.get("is_human_confirmed", False)) else 0

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                proj_row = conn.execute(
                    "SELECT project_id, name, current_revision FROM projects WHERE project_id = ?;",
                    (project_id,),
                ).fetchone()
                if proj_row is None:
                    raise ProjectNotFoundError(f"Project '{project_id}' was not found.")

                prev_rev = int(proj_row["current_revision"])
                next_rev = prev_rev + 1

                if extraction_metadata is None:
                    prev_rev_row = conn.execute(
                        "SELECT extraction_metadata_json FROM project_revisions WHERE project_id = ? AND revision_number = ?;",
                        (project_id, prev_rev),
                    ).fetchone()
                    meta_json = (
                        str(prev_rev_row["extraction_metadata_json"])
                        if prev_rev_row is not None
                        else "{}"
                    )
                else:
                    meta_json = json.dumps(extraction_metadata, default=str, sort_keys=True)

                new_name = (
                    rename_project_to.strip()
                    if rename_project_to and rename_project_to.strip()
                    else str(proj_row["name"])
                )

                conn.execute(
                    """
                    INSERT INTO project_revisions (
                        project_id, revision_number, saved_at_utc, saved_by, change_note,
                        extraction_metadata_json, process_graph_json, validation_result_json,
                        review_summary_json, is_structurally_valid, is_human_confirmed
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        project_id,
                        next_rev,
                        now_iso,
                        saved_by,
                        (change_note or "Updated process graph").strip() or "Updated process graph",
                        meta_json,
                        graph_json,
                        val_json,
                        review_json,
                        is_valid_int,
                        is_conf_int,
                    ),
                )
                conn.execute(
                    """
                    UPDATE projects
                    SET name = ?, updated_at_utc = ?, current_revision = ?
                    WHERE project_id = ?;
                    """,
                    (new_name, now_iso, next_rev, project_id),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        return self.open_project(project_id, revision_number=next_rev)

    def list_projects(self) -> List[ProjectSummary]:
        """List saved projects sorted by most recently updated."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    p.project_id, p.name, p.description, p.created_at_utc, p.updated_at_utc,
                    p.created_by, p.original_image_filename, p.original_image_sha256,
                    p.current_revision,
                    r.is_structurally_valid, r.is_human_confirmed
                FROM projects p
                LEFT JOIN project_revisions r
                    ON r.project_id = p.project_id AND r.revision_number = p.current_revision
                ORDER BY p.updated_at_utc DESC, p.project_id ASC;
                """
            ).fetchall()

        return [
            ProjectSummary(
                project_id=str(row["project_id"]),
                name=str(row["name"]),
                description=row["description"],
                created_at_utc=str(row["created_at_utc"]),
                updated_at_utc=str(row["updated_at_utc"]),
                created_by=row["created_by"],
                original_image_filename=str(row["original_image_filename"]),
                original_image_sha256=str(row["original_image_sha256"]),
                current_revision=int(row["current_revision"]),
                latest_is_valid=bool(row["is_structurally_valid"]),
                latest_is_confirmed=bool(row["is_human_confirmed"]),
            )
            for row in rows
        ]

    def list_revisions(self, project_id: str) -> List[ProjectRevisionRecord]:
        """Return ordered revision history (newest first) for a project."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT revision_id, project_id, revision_number, saved_at_utc, saved_by,
                       change_note, review_summary_json, is_structurally_valid, is_human_confirmed
                FROM project_revisions
                WHERE project_id = ?
                ORDER BY revision_number DESC;
                """,
                (project_id,),
            ).fetchall()
        return [
            ProjectRevisionRecord(
                revision_id=int(r["revision_id"]),
                project_id=str(r["project_id"]),
                revision_number=int(r["revision_number"]),
                saved_at_utc=str(r["saved_at_utc"]),
                saved_by=r["saved_by"],
                change_note=str(r["change_note"]),
                is_structurally_valid=bool(r["is_structurally_valid"]),
                is_human_confirmed=bool(r["is_human_confirmed"]),
                review_summary=json.loads(str(r["review_summary_json"])),
            )
            for r in rows
        ]

    def open_project(
        self,
        project_id: str,
        *,
        revision_number: Optional[int] = None,
    ) -> OpenedProject:
        """Reopen a saved project (latest or specified revision) with original image verification."""
        with self._connect() as conn:
            proj = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?;",
                (project_id,),
            ).fetchone()
            if proj is None:
                raise ProjectNotFoundError(f"Project '{project_id}' was not found.")

            target_rev = int(revision_number) if revision_number is not None else int(proj["current_revision"])
            rev = conn.execute(
                "SELECT * FROM project_revisions WHERE project_id = ? AND revision_number = ?;",
                (project_id, target_rev),
            ).fetchone()
            if rev is None:
                raise ProjectNotFoundError(
                    f"Revision {target_rev} for project '{project_id}' was not found."
                )

        revisions = self.list_revisions(project_id)
        abs_img_path = (self.artifacts_dir / str(proj["original_image_relpath"])).resolve()
        if not abs_img_path.is_file():
            raise ProjectIntegrityError(
                f"Original image artifact missing for project '{project_id}': {abs_img_path}"
            )
        img_bytes = abs_img_path.read_bytes()
        actual_sha = hashlib.sha256(img_bytes).hexdigest()
        image_ok = actual_sha == str(proj["original_image_sha256"])
        if not image_ok:
            raise ProjectIntegrityError(
                f"Original image integrity check failed for project '{project_id}'."
            )

        process_graph = ProcessGraph.from_json(str(rev["process_graph_json"]))
        validation_res = ValidationResult.model_validate_json(str(rev["validation_result_json"]))
        extraction_meta = json.loads(str(rev["extraction_metadata_json"]))
        rev_record = ProjectRevisionRecord(
            revision_id=int(rev["revision_id"]),
            project_id=str(rev["project_id"]),
            revision_number=int(rev["revision_number"]),
            saved_at_utc=str(rev["saved_at_utc"]),
            saved_by=rev["saved_by"],
            change_note=str(rev["change_note"]),
            is_structurally_valid=bool(rev["is_structurally_valid"]),
            is_human_confirmed=bool(rev["is_human_confirmed"]),
            review_summary=json.loads(str(rev["review_summary_json"])),
        )
        summary = ProjectSummary(
            project_id=str(proj["project_id"]),
            name=str(proj["name"]),
            description=proj["description"],
            created_at_utc=str(proj["created_at_utc"]),
            updated_at_utc=str(proj["updated_at_utc"]),
            created_by=proj["created_by"],
            original_image_filename=str(proj["original_image_filename"]),
            original_image_sha256=str(proj["original_image_sha256"]),
            current_revision=int(proj["current_revision"]),
            latest_is_valid=revisions[0].is_structurally_valid if revisions else False,
            latest_is_confirmed=revisions[0].is_human_confirmed if revisions else False,
        )
        return OpenedProject(
            summary=summary,
            revision=rev_record,
            revisions=revisions,
            process_graph=process_graph,
            validation_result=validation_res,
            extraction_metadata=extraction_meta,
            original_image_bytes=img_bytes,
            original_image_path=abs_img_path,
            image_integrity_ok=image_ok,
        )
