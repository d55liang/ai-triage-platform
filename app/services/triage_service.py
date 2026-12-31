import asyncio
from collections import defaultdict
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from app.models.enums import OutboxEventType, TicketStatus, UnmatchedReason
from app.models.orm import Ticket, TriageResult
from app.models.triage import Candidate, MatchResult
from app.providers.triage_provider import TriageProvider
from app.repositories.outbox_repository import save_outbox_event
from app.repositories.ticket_repository import (
    fetch_ticket,
    modify_ticket_attempts,
    modify_ticket_claim,
    modify_ticket_status,
)
from app.repositories.triage_result_repository import fetch_triage_results, save_triage_results
from app.repositories.workflow_definition_repository import (
    DefinitionWithVersion,
    fetch_enabled_workflow_definitions,
)
from app.services.workflow_run_service import create_workflow_run

# Longer than one attempt (providers in parallel, 20 s timeout) and shorter than the queue's 60 s
# visibility timeout, so the first redelivery after a crash can take the Ticket over.
CLAIM_LEASE = timedelta(seconds=45)
# One attempt must fit inside the lease, which must fit inside the visibility timeout:
# PROVIDER_TIMEOUT (20 s) < CLAIM_LEASE (45 s) < visibility timeout (60 s).
PROVIDER_TIMEOUT = timedelta(seconds=20)
# How many near misses the Intake Agent sees when no provider selected a definition.
MAX_NEAR_MISSES = 3


@dataclass(frozen=True)
class Claim:
    """What a worker holds between claiming a Ticket and finishing or releasing it."""

    ticket_id: UUID
    # The fencing token: finishing or releasing only matches while the Ticket still has it.
    claimed_at: datetime
    request: str
    # As they were at claim time, so a Run pins the version that was actually scored.
    candidates: list[DefinitionWithVersion]


@dataclass(frozen=True)
class ProviderScores:
    """One Triage Provider's scores for every candidate, with what's needed to store them."""

    provider: str
    model: str
    scores: list[MatchResult]


@dataclass(frozen=True)
class UnmatchedExplanation:
    """Why an UNMATCHED Ticket has no Run, and the definitions worth asking the User about."""

    reason: UnmatchedReason
    candidates: list[DefinitionWithVersion]


def claim_ticket(session: Session, ticket_id: UUID) -> Claim | None:
    """Claims a QUEUED Ticket, or one whose lease expired; None if another worker holds it or the
    Ticket has moved on (cancelled, finished or deleted)."""
    claimed_at = modify_ticket_claim(session, ticket_id, CLAIM_LEASE)
    if claimed_at is None:
        return None
    ticket = fetch_ticket(session, ticket_id)
    candidates = fetch_enabled_workflow_definitions(session)
    return Claim(ticket_id, claimed_at, ticket.request, candidates)


def release_claim(session: Session, claim: Claim) -> None:
    """Hands a failed attempt's Ticket back to QUEUED, so the redelivery can claim it at once."""
    # ValueError: the Ticket was cancelled or another worker took over the lease. KeyError: it was
    # deleted. Either way nothing of ours is left to release.
    with suppress(ValueError, KeyError):
        modify_ticket_status(
            session,
            claim.ticket_id,
            [TicketStatus.TRIAGING],
            TicketStatus.QUEUED,
            claimed_at=claim.claimed_at,
        )


def _save_finished_event(
    session: Session, event_type: OutboxEventType, ticket_id: UUID, triage_attempts: int
) -> None:
    # Same transaction as the status it announces, so the User always hears how Triage ended.
    event = {
        "event_id": uuid4(),
        "event_type": event_type,
        "payload": {"ticket_id": str(ticket_id), "triage_attempts": triage_attempts},
    }
    save_outbox_event(session, event)


def fail_ticket(session: Session, ticket_id: UUID) -> bool:
    """Moves a Ticket whose retries are used up to FAILED; False if it had already moved on."""
    # QUEUED: every attempt failed and released its claim. TRIAGING: a worker crashed on the last
    # receive. Not fenced by claimed_at: a slow worker's own fenced finish then matches nothing.
    # ValueError: the Ticket moved on (cancelled, finished). KeyError: it was deleted.
    with suppress(ValueError, KeyError):
        ticket = modify_ticket_status(
            session, ticket_id, [TicketStatus.QUEUED, TicketStatus.TRIAGING], TicketStatus.FAILED
        )
        _save_finished_event(
            session, OutboxEventType.TICKET_FAILED, ticket_id, ticket.triage_attempts
        )
        return True
    return False


async def score_ticket(
    providers: list[TriageProvider],
    request: str,
    candidates: list[DefinitionWithVersion],
    timeout: timedelta = PROVIDER_TIMEOUT,
) -> list[ProviderScores]:
    """Asks every provider to score every candidate, concurrently, within one timeout.

    The only async step in Triage; it takes no session, so no transaction is open during the LLM
    calls. Raises TimeoutError, an ExceptionGroup of provider errors, or ValueError for output that
    doesn't score each candidate exactly once.
    """
    if not providers:
        # Otherwise a misconfigured worker would quietly make every Ticket UNMATCHED.
        raise ValueError("no Triage Providers configured")
    if not candidates:
        return []
    visible = [
        Candidate(
            version_id=version.version_id,
            name=definition.name,
            description=version.description,
            sample_requests=version.sample_requests,
        )
        for definition, version in candidates
    ]
    # The timeout cancels pending calls at their await; the TaskGroup cancels the others when one
    # fails. Either way no call outlives the attempt.
    async with asyncio.timeout(timeout.total_seconds()), asyncio.TaskGroup() as group:
        tasks = [group.create_task(provider.score(request, visible)) for provider in providers]

    expected = {candidate.version_id for candidate in visible}
    results = []
    for provider, task in zip(providers, tasks, strict=True):
        scores = task.result()
        scored = [score.version_id for score in scores]
        if len(scored) != len(set(scored)) or set(scored) != expected:
            raise ValueError(f"{provider.name} did not score each candidate exactly once")
        results.append(ProviderScores(provider.name, provider.model, scores))
    return results


def _select_version(
    scores: Sequence[MatchResult | TriageResult], thresholds: dict[UUID, Decimal]
) -> UUID | None:
    """One provider's choice: its highest score that meets that version's threshold, if unique."""
    qualifying = [s for s in scores if s.match_confidence >= thresholds[s.version_id]]
    if not qualifying:
        return None
    top = max(s.match_confidence for s in qualifying)
    best = [s.version_id for s in qualifying if s.match_confidence == top]
    # A tie is ambiguity, which is what UNMATCHED is for.
    return best[0] if len(best) == 1 else None


def decide(scores: list[ProviderScores], thresholds: dict[UUID, Decimal]) -> UUID | None:
    """The version every provider chose, or None for UNMATCHED.

    Pure, so the evaluation in evals/ measures this rule and not a copy of it.
    """
    selections = {_select_version(p.scores, thresholds) for p in scores}
    # No scores at all (no enabled definitions) leaves the set empty: UNMATCHED too.
    return selections.pop() if len(selections) == 1 else None


def finish_triage(
    session: Session, claim: Claim, scores: list[ProviderScores]
) -> TicketStatus | None:
    """Stores every score, creates the Run if every provider chose the same version, and announces
    the outcome.

    Returns None if the claim was lost (cancelled or taken over): stop. Raises ValueError if the
    chosen definition was disabled during scoring: release the claim and retry.
    """
    # First, so a lost claim is found before anything is written. The update also holds the
    # Ticket's row lock until commit, so create_workflow_run's own fenced check can't fail on
    # ownership: its ValueError can only mean a disabled definition.
    attempt = modify_ticket_attempts(session, claim.ticket_id, claim.claimed_at)
    if attempt is None:
        return None
    save_triage_results(
        session,
        [
            {
                "result_id": uuid4(),
                "ticket_id": claim.ticket_id,
                "attempt": attempt,
                "provider": provider_scores.provider,
                "model": provider_scores.model,
                "version_id": score.version_id,
                "match_confidence": score.match_confidence,
            }
            for provider_scores in scores
            for score in provider_scores.scores
        ],
    )
    # Thresholds as they were at claim time, the same versions the providers scored.
    thresholds = {
        version.version_id: version.confidence_threshold for _, version in claim.candidates
    }
    selected = decide(scores, thresholds)
    if selected is not None:
        create_workflow_run(session, claim.ticket_id, selected, claim.claimed_at)
        _save_finished_event(session, OutboxEventType.TICKET_TRIAGED, claim.ticket_id, attempt)
        return TicketStatus.TRIAGED
    modify_ticket_status(
        session,
        claim.ticket_id,
        [TicketStatus.TRIAGING],
        TicketStatus.UNMATCHED,
        claimed_at=claim.claimed_at,
    )
    _save_finished_event(session, OutboxEventType.TICKET_UNMATCHED, claim.ticket_id, attempt)
    return TicketStatus.UNMATCHED


def explain_unmatched(session: Session, ticket: Ticket) -> UnmatchedExplanation:
    """How the providers failed to agree in the Ticket's latest attempt."""
    rows = fetch_triage_results(session, ticket.ticket_id, ticket.triage_attempts)
    definitions = {version.version_id: (definition, version) for _, definition, version in rows}
    thresholds = {
        version_id: version.confidence_threshold for version_id, (_, version) in definitions.items()
    }
    by_provider: defaultdict[str, list[TriageResult]] = defaultdict(list)
    lowest: dict[UUID, Decimal] = {}
    for result, _, _ in rows:
        by_provider[result.provider].append(result)
        score = result.match_confidence
        lowest[result.version_id] = min(score, lowest.get(result.version_id, score))
    # The same rule finish_triage used, so this explains the decision that was made.
    selections = {_select_version(scores, thresholds) for scores in by_provider.values()} - {None}

    # Highest first, by the lowest score any provider gave: a near miss is one they all found
    # plausible. The name makes ties stable.
    ranked = sorted(definitions, key=lambda v: (-lowest[v], definitions[v][0].name))
    # A definition disabled since then can't be selected again, so it isn't worth asking about.
    # Dropped only here, after the reason is known.
    enabled = [version_id for version_id in ranked if definitions[version_id][0].is_enabled]
    if selections:
        reason = UnmatchedReason.SPLIT if len(selections) > 1 else UnmatchedReason.ONE_SIDED
        shown = [version_id for version_id in enabled if version_id in selections]
    else:
        reason = UnmatchedReason.NONE
        shown = enabled[:MAX_NEAR_MISSES]
    return UnmatchedExplanation(reason, [definitions[version_id] for version_id in shown])
