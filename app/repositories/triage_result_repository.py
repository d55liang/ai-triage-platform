from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.orm import TriageResult, WorkflowDefinition, WorkflowDefinitionVersion

ResultWithDefinition = tuple[TriageResult, WorkflowDefinition, WorkflowDefinitionVersion]


def save_triage_results(session: Session, results: list[dict]) -> None:
    session.add_all([TriageResult(**result) for result in results])
    session.flush()


def fetch_triage_results(
    session: Session, ticket_id: UUID, attempt: int
) -> list[ResultWithDefinition]:
    """One attempt's scores, each with the definition and version it scored."""
    statement = (
        select(TriageResult, WorkflowDefinition, WorkflowDefinitionVersion)
        .join(
            WorkflowDefinitionVersion,
            WorkflowDefinitionVersion.version_id == TriageResult.version_id,
        )
        .join(
            WorkflowDefinition,
            WorkflowDefinition.definition_id == WorkflowDefinitionVersion.definition_id,
        )
        .where(TriageResult.ticket_id == ticket_id, TriageResult.attempt == attempt)
    )
    return list(session.execute(statement))
