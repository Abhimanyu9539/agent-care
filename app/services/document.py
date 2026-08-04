"""Plain-SQL queries for patient documents."""

import hashlib
import uuid
from datetime import date
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services import audit

# The first bytes of each kind of file a patient can upload, and its MIME type.
FILE_SIGNATURES = {
    b"%PDF-": "application/pdf",
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
}


class UnsupportedFileType(Exception):
    """The file is not a PDF, PNG or JPEG."""


class FileTooLarge(Exception):
    """The file is bigger than the upload limit."""


def check_file(content: bytes, *, max_upload_mb: int) -> str:
    """The file's MIME type, read from its first bytes (never from its name or the type the browser sent).

    Raises FileTooLarge when it is over max_upload_mb, and UnsupportedFileType when it is not a PDF, PNG or JPEG.
    """
    if len(content) > max_upload_mb * 1024 * 1024:
        raise FileTooLarge
    for signature, mime_type in FILE_SIGNATURES.items():
        if content.startswith(signature):
            return mime_type
    raise UnsupportedFileType


def save_upload(
    db: Session, *, run_id: int, user_id: int, filename: str, content: bytes, mime_type: str, upload_dir: Path
) -> dict:
    """Save a file this user sent with request `run_id`, for that request's patient. Returns {"id", "status"}.

    A new file is RECEIVED and written to upload_dir under a random uuid name. When the patient already sent
    the same bytes, the row is a DUPLICATE pointing at that first copy (duplicate_of_id) and no file is written.
    The audit event (document.upload or document.duplicate) holds ids and the first 8 characters of the
    checksum, never the filename. Does not commit.
    """
    checksum = hashlib.sha256(content).hexdigest()
    # The patient's copy of the same file. There is at most one that isn't a DUPLICATE (index no_duplicate_file).
    original_id = db.execute(
        text(
            "SELECT d.id FROM patient_documents d JOIN workflow_runs r ON r.patient_id = d.patient_id "
            "WHERE r.id = :run_id AND d.checksum_sha256 = :checksum AND d.status <> 'DUPLICATE'"
        ),
        {"run_id": run_id, "checksum": checksum},
    ).scalar_one_or_none()
    duplicate = original_id is not None
    status = "DUPLICATE" if duplicate else "RECEIVED"
    storage_key = None if duplicate else str(uuid.uuid4())
    document_id = db.execute(
        text(
            "INSERT INTO patient_documents "
            "  (patient_id, uploaded_by, original_filename, storage_key, mime_type, size_bytes, checksum_sha256, "
            "   status, duplicate_of_id, workflow_run_id) "
            "SELECT patient_id, :user_id, :filename, :storage_key, :mime_type, :size_bytes, :checksum, "
            "       :status, :duplicate_of_id, id "
            "FROM workflow_runs WHERE id = :run_id "
            "RETURNING id"
        ),
        {
            "user_id": user_id,
            "filename": filename,
            "storage_key": storage_key,
            "mime_type": mime_type,
            "size_bytes": len(content),
            "checksum": checksum,
            "status": status,
            "duplicate_of_id": original_id,
            "run_id": run_id,
        },
    ).scalar_one()
    metadata = {"checksum_prefix": checksum[:8]}
    if duplicate:
        metadata["duplicate_of_id"] = original_id
    else:
        upload_dir.mkdir(parents=True, exist_ok=True)
        (upload_dir / storage_key).write_bytes(content)
    audit.record(
        db,
        actor_user_id=user_id,
        action="document.duplicate" if duplicate else "document.upload",
        entity_type="document",
        entity_id=document_id,
        workflow_run_id=run_id,
        metadata=metadata,
    )
    return {"id": document_id, "status": status}


def list_request_documents(db: Session, run_id: int) -> list[dict]:
    """The files sent with this request, oldest first: id, filename, status and created_at (when it was sent)."""
    rows = db.execute(
        text(
            "SELECT id, original_filename AS filename, status, created_at FROM patient_documents "
            "WHERE workflow_run_id = :run_id ORDER BY id"
        ),
        {"run_id": run_id},
    ).mappings().all()
    return [dict(row) for row in rows]


def list_missing_documents(
    db: Session, *, patient_id: int, department_id: int, visit_type: str, on_date: date
) -> list[dict]:
    """The mandatory documents this department needs for this visit type that the patient has no usable copy of.

    A copy is usable when it is CLASSIFIED or ATTACHED and, if the requirement has an age limit, dated
    no more than `max_age_days` before `on_date` (an undated copy doesn't meet an age limit).
    Each item is {"document_type", "max_age_days"}, in the order the requirements were added.
    """
    rows = db.execute(
        text(
            "SELECT r.document_type, r.max_age_days "
            "FROM department_document_requirements r "
            "WHERE r.department_id = :department_id AND r.visit_type = :visit_type AND r.mandatory "
            "  AND NOT EXISTS ( "
            "    SELECT 1 FROM patient_documents d "
            "    WHERE d.patient_id = :patient_id AND d.document_type = r.document_type "
            "      AND d.status IN ('CLASSIFIED', 'ATTACHED') "
            "      AND (r.max_age_days IS NULL OR d.document_date >= CAST(:on_date AS date) - r.max_age_days) "
            "  ) "
            "ORDER BY r.id"
        ),
        {"department_id": department_id, "visit_type": visit_type, "patient_id": patient_id, "on_date": on_date},
    ).mappings().all()
    return [dict(row) for row in rows]
