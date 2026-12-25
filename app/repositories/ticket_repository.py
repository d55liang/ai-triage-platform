from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.enums import TicketStatus
from app.models.orm import Ticket

ALLOWED_COLUMNS = ["request"]
RUN_FOREIGN_KEY = "fk_workflow_runs_ticket_id_tickets"


def save_ticket(session: Session, ticket: dict) -> Ticket:
    row = Ticket(**ticket)
    session.add(row)
    session.flush()
    return row


def fetch_all_tickets(session: Session) -> list[Ticket]:
    tickets = session.scalars(select(Ticket).order_by(Ticket.created_at)).all()
    return list(tickets)


def fetch_tickets_by_conversation(session: Session, conversation_id: UUID) -> list[Ticket]:
    statement = (
        select(Ticket)
        .where(Ticket.conversation_id == conversation_id)
        .order_by(Ticket.created_at, Ticket.ticket_id)
    )
    return list(session.scalars(statement).all())


def fetch_ticket(session: Session, ticket_id: UUID) -> Ticket:
    ticket = session.get(Ticket, ticket_id)
    if ticket is None:
        raise KeyError(ticket_id)
    return ticket


def remove_ticket(session: Session, ticket_id: UUID) -> Ticket:
    ticket = session.get(Ticket, ticket_id)
    if ticket is None:
        raise KeyError(ticket_id)
    session.delete(ticket)
    # Flushing here, not at commit, turns a Ticket with a Workflow Run into a 409 instead of a 500.
    try:
        session.flush()
    except IntegrityError as e:
        # Only this foreign key means "has a Run"; any other violation is a real error.
        if e.orig.diag.constraint_name != RUN_FOREIGN_KEY:
            raise
        raise ValueError(ticket_id) from e
    return ticket


def modify_ticket(session: Session, ticket_id: UUID, params: dict) -> Ticket:
    ticket = session.get(Ticket, ticket_id)
    if ticket is None:
        raise KeyError(ticket_id)
    columns = [column for column in params if column in ALLOWED_COLUMNS]
    for column in columns:
        setattr(ticket, column, params[column])
    return ticket


def modify_ticket_status(
    session: Session,
    ticket_id: UUID,
    expected: list[TicketStatus],
    status: TicketStatus,
    claimed_at: datetime | None = None,
) -> Ticket:
    # Compare-and-set: checking the status in the UPDATE stops a concurrent change being overwritten.
    conditions = [Ticket.ticket_id == ticket_id, Ticket.status.in_(expected)]
    if claimed_at is not None:
        # Fencing: only the worker whose claim is still current may move the Ticket on.
        conditions.append(Ticket.claimed_at == claimed_at)
    ticket = session.scalars(
        update(Ticket).where(*conditions).values(status=status).returning(Ticket)
    ).one_or_none()
    if ticket is None:
        # No row matched: fetch_ticket raises KeyError if it's missing, so past it the status is the problem.
        fetch_ticket(session, ticket_id)
        raise ValueError(ticket_id)
    return ticket


def modify_ticket_clarified(
    session: Session, ticket_id: UUID, request: str, max_attempts: int
) -> Ticket:
    """Replaces an UNMATCHED Ticket's request and queues it, unless its attempts are used up."""
    ticket = session.scalars(
        update(Ticket)
        .where(
            Ticket.ticket_id == ticket_id,
            Ticket.status == TicketStatus.UNMATCHED,
            Ticket.triage_attempts < max_attempts,
        )
        .values(request=request, status=TicketStatus.QUEUED)
        .returning(Ticket)
    ).one_or_none()
    if ticket is None:
        # As in modify_ticket_status: KeyError if it's missing, otherwise its state is the problem.
        fetch_ticket(session, ticket_id)
        raise ValueError(ticket_id)
    return ticket


def modify_ticket_claim(session: Session, ticket_id: UUID, lease: timedelta) -> datetime | None:
    """Claims a QUEUED Ticket, or a TRIAGING one whose lease has expired; returns the new claimed_at.

    Returns None instead of raising: for a worker, no match is a normal outcome (a duplicate
    delivery, or a Ticket cancelled, finished or deleted), and every case means the same: stop.
    """
    return session.scalars(
        update(Ticket)
        .where(
            Ticket.ticket_id == ticket_id,
            or_(
                Ticket.status == TicketStatus.QUEUED,
                and_(
                    Ticket.status == TicketStatus.TRIAGING,
                    Ticket.claimed_at < func.now() - lease,
                ),
            ),
        )
        .values(status=TicketStatus.TRIAGING, claimed_at=func.now())
        .returning(Ticket.claimed_at)
    ).one_or_none()


def modify_ticket_attempts(session: Session, ticket_id: UUID, claimed_at: datetime) -> int | None:
    """Counts a finished attempt, fenced by the claim; returns its number, or None if the claim
    was lost (the Ticket was cancelled, deleted or taken over by another worker)."""
    return session.scalars(
        update(Ticket)
        .where(
            Ticket.ticket_id == ticket_id,
            Ticket.status == TicketStatus.TRIAGING,
            Ticket.claimed_at == claimed_at,
        )
        .values(triage_attempts=Ticket.triage_attempts + 1)
        .returning(Ticket.triage_attempts)
    ).one_or_none()
