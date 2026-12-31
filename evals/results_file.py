"""The format of a results file: JSON Lines, a header and then one line per provider call.

Appended to after every call, so an interrupted run loses nothing and can be resumed.
"""

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.triage import Candidate
from app.providers.gemini_provider import GEMINI_SYSTEM_PROMPT
from app.providers.triage_prompt import SYSTEM_PROMPT, build_score_schema, build_user_message
from evals.dataset import Case, Dataset, Split


class Header(BaseModel):
    split: Annotated[Split, Field(description="Which cases were run")]
    repeats: Annotated[int, Field(ge=1, description="How often each case was scored")]
    models: Annotated[dict[str, str], Field(description="Provider name to exact model ID")]
    prompt_hash: Annotated[str, Field(description="Identifies the wording of the prompt")]
    inputs_hash: Annotated[str, Field(description="Identifies the catalogue text and requests")]


class Record(BaseModel):
    """One provider's answer to one case, or the error it gave instead."""

    case_id: Annotated[str, Field(description="The case scored")]
    repeat: Annotated[int, Field(ge=1, description="Which repeat of the case")]
    provider: Annotated[str, Field(description="The Triage Provider asked")]
    scores: Annotated[
        dict[str, Decimal] | None, Field(description="Match Confidence by definition key")
    ] = None
    error: Annotated[str | None, Field(description="Why there are no scores")] = None

    @property
    def call(self) -> tuple[str, int, str]:
        return self.case_id, self.repeat, self.provider


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()[:12]


def prompt_hash() -> str:
    """Changes with the prompt or schema, not with the dataset. Model settings aren't included."""
    sample = [Candidate(version_id=UUID(int=0), name="n", description="d", sample_requests=["s"])]
    prompts = [SYSTEM_PROMPT, GEMINI_SYSTEM_PROMPT]
    return _hash([prompts, build_user_message("r", sample), build_score_schema(sample)])


def inputs_hash(dataset: Dataset, cases: list[Case]) -> str:
    """Changes when saved scores stop applying.

    Labels and thresholds are left out: no provider sees them, so they can be corrected without
    paying for new scores.
    """
    definitions = sorted(
        (d.key, d.name, d.description, d.sample_requests) for d in dataset.definitions
    )
    return _hash([definitions, sorted((case.id, case.request) for case in cases)])


def append_line(path: Path, line: Header | Record) -> None:
    with path.open("a", encoding="utf-8") as file:
        file.write(line.model_dump_json(exclude_none=True) + "\n")


def read_results(path: Path) -> tuple[Header, list[Record]]:
    """The header and one record per call; a resumed call's newest record replaces its error."""
    header, *lines = path.read_text(encoding="utf-8").splitlines()
    records = [Record.model_validate_json(line) for line in lines]
    return Header.model_validate_json(header), list({r.call: r for r in records}.values())
