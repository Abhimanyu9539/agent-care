"""Plain-SQL queries for patient documents."""

from datetime import date

from sqlalchemy import text
from sqlalchemy.orm import Session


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
