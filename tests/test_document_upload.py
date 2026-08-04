"""Checking and saving an uploaded file (app/services/document.py).

The type and size checks need no database. Saving needs the database running: each test adds its own patient
and request in one session that is rolled back afterwards, and files are written under pytest's tmp_path,
never into the real uploads/.
"""

import hashlib
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.document import FileTooLarge, UnsupportedFileType, check_file, save_upload

TEN_MB = 10 * 1024 * 1024
PDF = b"%PDF-1.7\nA test lab report\n"


@pytest.mark.parametrize(
    ("content", "mime_type"),
    [
        (b"%PDF-1.7\n...", "application/pdf"),
        (b"\x89PNG\r\n\x1a\n...", "image/png"),
        (b"\xff\xd8\xff\xe0...", "image/jpeg"),
    ],
)
def test_accepts_pdf_png_and_jpeg(content: bytes, mime_type: str) -> None:
    assert check_file(content, max_upload_mb=10) == mime_type


def test_rejects_a_text_file_renamed_pdf() -> None:
    with pytest.raises(UnsupportedFileType):
        check_file(b"Lipid profile: all normal\n", max_upload_mb=10)


def test_accepts_a_file_of_exactly_the_limit() -> None:
    assert check_file(b"%PDF-" + b"0" * (TEN_MB - 5), max_upload_mb=10) == "application/pdf"


def test_rejects_a_file_one_byte_over_the_limit() -> None:
    with pytest.raises(FileTooLarge):
        check_file(b"%PDF-" + b"0" * (TEN_MB - 4), max_upload_mb=10)


@pytest.fixture
def db(app: FastAPI) -> Iterator[Session]:
    """A session whose changes are all rolled back after the test."""
    session = app.state.session_factory()
    yield session
    session.rollback()
    session.close()


def _request(db: Session) -> tuple[int, int, int]:
    """A new patient with one request. Returns (run_id, user_id, patient_id)."""
    user_id = db.execute(
        text(
            "INSERT INTO users (email, full_name, password_hash, role) "
            "VALUES (:email, 'Test Patient', 'not-a-hash', 'PATIENT') RETURNING id"
        ),
        {"email": f"test-{uuid.uuid4().hex[:12]}@example.com"},
    ).scalar_one()
    patient_id = db.execute(
        text(
            "INSERT INTO patient_profiles (user_id, full_name, date_of_birth, phone) "
            "VALUES (:user_id, 'Test Patient', '1990-05-01', '+91 90000 99999') RETURNING id"
        ),
        {"user_id": user_id},
    ).scalar_one()
    run_id = db.execute(
        text(
            "INSERT INTO workflow_runs (patient_id, created_by, request_text) "
            "VALUES (:patient_id, :user_id, 'Test request') RETURNING id"
        ),
        {"patient_id": patient_id, "user_id": user_id},
    ).scalar_one()
    return run_id, user_id, patient_id


def _upload(db: Session, run_id: int, user_id: int, upload_dir: Path) -> dict:
    return save_upload(
        db,
        run_id=run_id,
        user_id=user_id,
        filename="lipid-profile.pdf",
        content=PDF,
        mime_type="application/pdf",
        upload_dir=upload_dir,
    )


def test_saves_the_document_as_received(db: Session, tmp_path: Path) -> None:
    run_id, user_id, patient_id = _request(db)

    document_id = _upload(db, run_id, user_id, tmp_path)["id"]

    row = db.execute(
        text(
            "SELECT patient_id, uploaded_by, workflow_run_id, original_filename, mime_type, size_bytes, "
            "       checksum_sha256, status "
            "FROM patient_documents WHERE id = :id"
        ),
        {"id": document_id},
    ).mappings().one()
    assert dict(row) == {
        "patient_id": patient_id,
        "uploaded_by": user_id,
        "workflow_run_id": run_id,
        "original_filename": "lipid-profile.pdf",
        "mime_type": "application/pdf",
        "size_bytes": len(PDF),
        "checksum_sha256": hashlib.sha256(PDF).hexdigest(),
        "status": "RECEIVED",
    }


def test_writes_the_file_under_a_random_name(db: Session, tmp_path: Path) -> None:
    run_id, user_id, _ = _request(db)
    upload_dir = tmp_path / "uploads"  # not there yet: saving makes it

    document_id = _upload(db, run_id, user_id, upload_dir)["id"]

    storage_key = db.execute(
        text("SELECT storage_key FROM patient_documents WHERE id = :id"), {"id": document_id}
    ).scalar_one()
    uuid.UUID(storage_key)  # a random uuid, never the patient's filename
    assert [file.name for file in upload_dir.iterdir()] == [storage_key]
    assert (upload_dir / storage_key).read_bytes() == PDF


def test_records_an_audit_event_without_the_filename(db: Session, tmp_path: Path) -> None:
    run_id, user_id, _ = _request(db)

    document_id = _upload(db, run_id, user_id, tmp_path)["id"]

    event = db.execute(
        text(
            "SELECT actor_user_id, actor_agent, entity_type, workflow_run_id, metadata "
            "FROM audit_events WHERE action = 'document.upload' AND entity_id = :id"
        ),
        {"id": document_id},
    ).mappings().one()
    assert dict(event) == {
        "actor_user_id": user_id,
        "actor_agent": None,
        "entity_type": "document",
        "workflow_run_id": run_id,
        "metadata": {"checksum_prefix": hashlib.sha256(PDF).hexdigest()[:8]},
    }


def test_the_same_file_twice_is_a_duplicate_of_the_first(db: Session, tmp_path: Path) -> None:
    run_id, user_id, _ = _request(db)

    first = _upload(db, run_id, user_id, tmp_path)
    second = _upload(db, run_id, user_id, tmp_path)

    assert first["status"] == "RECEIVED"
    assert second["status"] == "DUPLICATE"
    row = db.execute(
        text("SELECT status, duplicate_of_id, storage_key FROM patient_documents WHERE id = :id"),
        {"id": second["id"]},
    ).mappings().one()
    assert dict(row) == {"status": "DUPLICATE", "duplicate_of_id": first["id"], "storage_key": None}
    assert len(list(tmp_path.iterdir())) == 1  # the second copy is not written


def test_a_duplicate_is_audited(db: Session, tmp_path: Path) -> None:
    run_id, user_id, _ = _request(db)
    first = _upload(db, run_id, user_id, tmp_path)

    second = _upload(db, run_id, user_id, tmp_path)

    event = db.execute(
        text(
            "SELECT actor_user_id, entity_type, workflow_run_id, metadata "
            "FROM audit_events WHERE action = 'document.duplicate' AND entity_id = :id"
        ),
        {"id": second["id"]},
    ).mappings().one()
    assert dict(event) == {
        "actor_user_id": user_id,
        "entity_type": "document",
        "workflow_run_id": run_id,
        "metadata": {"checksum_prefix": hashlib.sha256(PDF).hexdigest()[:8], "duplicate_of_id": first["id"]},
    }


def test_the_same_file_from_another_patient_is_not_a_duplicate(db: Session, tmp_path: Path) -> None:
    run_id, user_id, _ = _request(db)
    their_run_id, their_user_id, _ = _request(db)

    mine = _upload(db, run_id, user_id, tmp_path)
    theirs = _upload(db, their_run_id, their_user_id, tmp_path)

    assert (mine["status"], theirs["status"]) == ("RECEIVED", "RECEIVED")
    assert len(list(tmp_path.iterdir())) == 2
