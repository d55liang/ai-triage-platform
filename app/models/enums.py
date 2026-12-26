from enum import StrEnum


class TicketStatus(StrEnum):
    QUEUED = "QUEUED"
    TRIAGING = "TRIAGING"
    TRIAGED = "TRIAGED"
    UNMATCHED = "UNMATCHED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class UnmatchedReason(StrEnum):
    SPLIT = "SPLIT"
    ONE_SIDED = "ONE_SIDED"
    NONE = "NONE"


class WorkflowRunStatus(StrEnum):
    AWAITING_INPUTS = "AWAITING_INPUTS"
    READY = "READY"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class OutboxEventType(StrEnum):
    TICKET_QUEUED = "ticket.queued"
    TICKET_TRIAGED = "ticket.triaged"
    TICKET_UNMATCHED = "ticket.unmatched"
    TICKET_FAILED = "ticket.failed"


class MessageAuthor(StrEnum):
    USER = "USER"
    INTAKE_AGENT = "INTAKE_AGENT"


class RequiredInputType(StrEnum):
    # Lowercase to match JSON Schema, so a Required Input maps straight into a tool schema.
    STRING = "string"
    NUMBER = "number"
    BOOLEAN = "boolean"
    DATE = "date"
