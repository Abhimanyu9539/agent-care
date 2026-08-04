"""A patient uploading a file to one of their requests, through the API.

Needs the database running with the tables created (see README). The `app` fixture in conftest.py deletes
the test patients afterwards, with their requests and documents. Files are saved under pytest's tmp_path,
never into the real uploads/.
"""

import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import text

PDF = b"%PDF-1.7\nA test lab report\n"


@pytest.fixture
def upload_dir(app: FastAPI, tmp_path: Path) -> Path:
    """Where the app saves uploaded files during the test."""
    app.state.settings.upload_dir = tmp_path
    return tmp_path


def _new_patient(app: FastAPI) -> TestClient:
    """A client signed in as a newly registered test patient."""
    client = TestClient(app)
    client.post(
        "/api/auth/register",
        json={
            "full_name": "Test Patient",
            "email": f"test-{uuid.uuid4().hex[:12]}@example.com",
            "password": "password123",
            "date_of_birth": "1990-05-01",
            "phone": "+91 90000 99999",
        },
    )
    return client


def _new_request(client: TestClient) -> int:
    return client.post("/api/patient/requests", json={"request_text": "Book a cardiology visit."}).json()["id"]


def _upload(client: TestClient, run_id: int, content: bytes = PDF, filename: str = "lipid-profile.pdf") -> Response:
    return client.post(
        f"/api/patient/requests/{run_id}/documents", files={"file": (filename, content, "application/pdf")}
    )


def _documents(app: FastAPI, run_id: int) -> list[tuple]:
    """The documents saved with this request, as (id, original_filename, status), oldest first."""
    with app.state.engine.connect() as connection:
        return connection.execute(
            text(
                "SELECT id, original_filename, status FROM patient_documents "
                "WHERE workflow_run_id = :run_id ORDER BY id"
            ),
            {"run_id": run_id},
        ).all()


def test_a_new_file_is_received_and_linked_to_the_request(app: FastAPI, upload_dir: Path) -> None:
    client = _new_patient(app)
    run_id = _new_request(client)

    response = _upload(client, run_id)

    assert response.status_code == 201
    document_id = response.json()["id"]
    assert response.json() == {"id": document_id, "status": "RECEIVED"}
    assert _documents(app, run_id) == [(document_id, "lipid-profile.pdf", "RECEIVED")]
    assert [file.read_bytes() for file in upload_dir.iterdir()] == [PDF]


def test_the_same_file_again_is_a_duplicate(app: FastAPI, upload_dir: Path) -> None:
    client = _new_patient(app)
    run_id = _new_request(client)
    first = _upload(client, run_id).json()

    response = _upload(client, run_id)

    assert response.status_code == 201
    assert response.json() == {"id": response.json()["id"], "status": "DUPLICATE"}
    assert response.json()["id"] != first["id"]
    assert len(list(upload_dir.iterdir())) == 1


def test_another_patients_request_gets_404(app: FastAPI, upload_dir: Path) -> None:
    run_id = _new_request(_new_patient(app))

    response = _upload(_new_patient(app), run_id)

    assert response.status_code == 404
    assert _documents(app, run_id) == []
    assert list(upload_dir.iterdir()) == []


def test_a_file_that_is_not_pdf_png_or_jpeg_gets_400(app: FastAPI, upload_dir: Path) -> None:
    client = _new_patient(app)
    run_id = _new_request(client)

    # Named .pdf and sent as a PDF, but it is text: only its first bytes count.
    response = _upload(client, run_id, content=b"Lipid profile: all normal\n")

    assert response.status_code == 400
    assert response.json()["detail"]
    assert _documents(app, run_id) == []
    assert list(upload_dir.iterdir()) == []


def test_a_file_over_the_limit_gets_413(app: FastAPI, upload_dir: Path) -> None:
    client = _new_patient(app)
    run_id = _new_request(client)
    limit = app.state.settings.max_upload_mb * 1024 * 1024

    response = _upload(client, run_id, content=b"%PDF-" + b"0" * (limit - 4))

    assert response.status_code == 413
    assert response.json()["detail"]
    assert _documents(app, run_id) == []
    assert list(upload_dir.iterdir()) == []


def test_the_request_shows_the_files_sent_with_it(app: FastAPI, upload_dir: Path) -> None:
    client = _new_patient(app)
    run_id = _new_request(client)
    assert client.get(f"/api/patient/requests/{run_id}").json()["documents"] == []

    document_id = _upload(client, run_id).json()["id"]

    [document] = client.get(f"/api/patient/requests/{run_id}").json()["documents"]
    assert document.pop("created_at")
    assert document == {"id": document_id, "filename": "lipid-profile.pdf", "status": "RECEIVED"}


def test_a_file_sent_with_another_request_is_not_shown(app: FastAPI, upload_dir: Path) -> None:
    client = _new_patient(app)
    run_id = _new_request(client)
    other_run_id = _new_request(client)

    _upload(client, other_run_id)

    assert client.get(f"/api/patient/requests/{run_id}").json()["documents"] == []
