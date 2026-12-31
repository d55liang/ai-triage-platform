"""The evaluation set: a frozen catalogue of Workflow Definitions and labelled requests."""

import json
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Self
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.orm import WorkflowDefinition, WorkflowDefinitionVersion
from app.repositories.workflow_definition_repository import DefinitionWithVersion

EVALS_DIR = Path(__file__).resolve().parent
CATALOGUE_PATH = EVALS_DIR / "catalogue.json"
CASES_PATH = EVALS_DIR / "cases.jsonl"

# Version IDs appear in the prompt, so they're derived from each key and never change between runs.
ID_NAMESPACE = UUID("6f1d6c1e-3f0b-4d53-9a57-0c3b8a1f2e44")


class Split(StrEnum):
    DEV = "dev"
    TEST = "test"


class Category(StrEnum):
    CLEAR = "clear"
    PARAPHRASE = "paraphrase"
    CONFUSABLE = "confusable"
    OUT_OF_SCOPE = "out_of_scope"
    AMBIGUOUS = "ambiguous"
    INJECTION = "injection"


class EvalDefinition(BaseModel):
    """What Triage needs of a Workflow Definition, with a readable key for labels to refer to."""

    # A misspelled field is an error rather than silently ignored.
    model_config = ConfigDict(extra="forbid")

    key: Annotated[str, Field(pattern=r"^[a-z_]+$", description="Name used by labels")]
    name: Annotated[str, Field(min_length=1, description="Name of the Workflow Definition")]
    description: Annotated[str, Field(min_length=1, description="What the workflow handles")]
    sample_requests: Annotated[list[str], Field(min_length=1, description="Sample Requests")]
    confidence_threshold: Annotated[
        Decimal, Field(gt=0, le=1, decimal_places=2, description="Minimum Match Confidence")
    ]

    @property
    def version_id(self) -> UUID:
        return uuid5(ID_NAMESPACE, self.key)


class Case(BaseModel):
    """One request, worded as the Intake Agent would write it, and its right answer."""

    model_config = ConfigDict(extra="forbid")

    id: Annotated[str, Field(min_length=1, description="Unique ID of the case")]
    request: Annotated[str, Field(min_length=1, max_length=2000, description="The Ticket's text")]
    # Required even when null, so a forgotten label can't pass as "should be UNMATCHED".
    expected: Annotated[
        str | None, Field(description="Key of the right definition; null if UNMATCHED is right")
    ]
    category: Annotated[Category, Field(description="What the case tests")]
    split: Annotated[Split, Field(description="dev is for tuning, test for the reported number")]


class Dataset(BaseModel):
    definitions: Annotated[list[EvalDefinition], Field(min_length=1, description="The catalogue")]
    cases: Annotated[list[Case], Field(min_length=1, description="The labelled requests")]

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        keys = {definition.key for definition in self.definitions}
        if len(keys) != len(self.definitions):
            raise ValueError("definition keys must be unique")
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("case IDs must be unique")
        if unknown := {c.expected for c in self.cases} - keys - {None}:
            raise ValueError(f"labels name unknown definitions: {unknown}")
        # A request the prompt already shows as a Sample Request tests copying, not judgement.
        samples = {s.casefold() for d in self.definitions for s in d.sample_requests}
        if leaked := [c.id for c in self.cases if c.request.casefold() in samples]:
            raise ValueError(f"cases repeat a Sample Request: {leaked}")
        return self

    def candidates(self) -> list[DefinitionWithVersion]:
        """The catalogue as score_ticket takes it; never saved, so no database is needed."""
        # Sorted by name, as the repository returns them: order is part of the prompt.
        return [
            (
                WorkflowDefinition(name=d.name),
                WorkflowDefinitionVersion(
                    version_id=d.version_id,
                    description=d.description,
                    sample_requests=d.sample_requests,
                ),
            )
            for d in sorted(self.definitions, key=lambda d: d.name)
        ]


def load_dataset() -> Dataset:
    return Dataset.model_validate(
        {
            "definitions": json.loads(CATALOGUE_PATH.read_text(encoding="utf-8")),
            "cases": [
                json.loads(line) for line in CASES_PATH.read_text(encoding="utf-8").splitlines()
            ],
        }
    )
