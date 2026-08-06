"""Plain-SQL queries for a patient's requests. Each request is one row in workflow_runs."""

from sqlalchemy import RowMapping, text
from sqlalchemy.orm import Session

from app.services import audit
from app.services.workflow import STUCK


def create_request(db: Session, user_id: int, request_text: str) -> int:
    """Save a request from this patient user, with its audit event. Returns the run id.

    The run starts as RUNNING (the column default).
    """
    run_id = db.execute(
        text(
            "INSERT INTO workflow_runs (patient_id, created_by, request_text) "
            "SELECT id, :user_id, :request_text FROM patient_profiles WHERE user_id = :user_id "
            "RETURNING id"
        ),
        {"user_id": user_id, "request_text": request_text},
    ).scalar_one()
    audit.record(
        db,
        actor_user_id=user_id,
        action="request.create",
        entity_type="workflow_run",
        entity_id=run_id,
        workflow_run_id=run_id,
    )
    db.commit()
    return run_id


def get_request(db: Session, run_id: int, user_id: int) -> RowMapping | None:
    """The request, or None when it does not exist or belongs to another patient.

    `safety` is what the safety step found (EMERGENCY, CLINICAL_ADVICE or ADMIN), or None before it has run.
    When the request was routed: `department` (its name), `visit_type`, and `changed_to_new` when the
    patient asked for a follow-up but had never visited that department. `stuck` when it has been
    RUNNING with no progress for 10 minutes.
    When times were offered: `offered_slot_ids` (best first), `asked_from` and `asked_to` (the days the
    patient asked for, or None) and `exact_match` (False when the times are on other days).
    `no_slots` when no free time was found.
    `missing_documents`: the documents the visit still needs ({"document_type", "max_age_days"}), or None
    when the plan didn't check them.
    For an answered status question: `status_visit_ids` and `status_request_ids` (what to show), and
    `nothing_matched` when the question matched none of them. All three are None otherwise.
    """
    return db.execute(
        text(
            f"SELECT r.id, r.request_text, r.status, r.created_at, {STUCK} AS stuck, r.snapshot->>'safety' AS safety, "
            "       r.snapshot->>'department' AS department, r.snapshot->>'visit_type' AS visit_type, "
            "       (r.snapshot->>'changed_to_new')::boolean AS changed_to_new, "
            "       r.snapshot->'offered_slot_ids' AS offered_slot_ids, "
            "       r.snapshot->>'asked_from' AS asked_from, r.snapshot->>'asked_to' AS asked_to, "
            "       (r.snapshot->>'exact_match')::boolean AS exact_match, "
            "       (r.snapshot->>'no_slots')::boolean AS no_slots, "
            "       r.snapshot->'missing_documents' AS missing_documents, "
            "       r.snapshot->'status_visit_ids' AS status_visit_ids, "
            "       r.snapshot->'status_request_ids' AS status_request_ids, "
            "       (r.snapshot->>'nothing_matched')::boolean AS nothing_matched "
            "FROM workflow_runs r JOIN patient_profiles p ON p.id = r.patient_id "
            "WHERE r.id = :run_id AND p.user_id = :user_id"
        ),
        {"run_id": run_id, "user_id": user_id},
    ).mappings().one_or_none()
