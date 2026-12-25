from decimal import Decimal
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints, field_validator

from app.models.enums import RequiredInputType


class CreateConversationRequest(BaseModel):
    user_id: Annotated[
        str, Field(min_length=1, description="ID of the User who owns the conversation")
    ]


class CreateMessageRequest(BaseModel):
    content: Annotated[
        str,
        # Stripped first, so a blank Message is rejected too: the model API refuses blank text.
        StringConstraints(strip_whitespace=True, min_length=1, max_length=4000),
        Field(description="What the User says"),
    ]


class CreateTicketRequest(BaseModel):
    conversation_id: Annotated[UUID, Field(description="Conversation the ticket belongs to")]
    request: Annotated[str, Field(description="One request, as a standalone statement")]


class UpdateTicketRequest(BaseModel):
    request: Annotated[str, Field(description="One request, as a standalone statement")] = None


class StepRequest(BaseModel):
    name: Annotated[str, Field(min_length=1, max_length=100, description="Short name of the step")]
    instructions: Annotated[
        str, Field(min_length=1, max_length=2000, description="What to do in this step")
    ]


class RequiredInputRequest(BaseModel):
    key: Annotated[
        str,
        Field(
            pattern=r"^[a-z][a-z0-9_]{0,49}$",
            description="snake_case name of the input, unique within the version",
        ),
    ]
    description: Annotated[
        str, Field(min_length=1, max_length=500, description="What the input means")
    ]
    type: Annotated[RequiredInputType, Field(description="Type of the input's value")]


class WorkflowDefinitionContentRequest(BaseModel):
    """Content of a Workflow Definition Version, shared by create and publish."""

    description: Annotated[
        str,
        Field(
            min_length=1, max_length=2000, description="What the workflow is for, read by Triage"
        ),
    ]
    confidence_threshold: Annotated[
        Decimal,
        Field(
            gt=0,
            le=1,
            max_digits=3,
            decimal_places=2,
            description="Minimum Match Confidence for Triage to select this definition",
        ),
    ]
    steps: Annotated[
        list[StepRequest], Field(min_length=1, max_length=20, description="Ordered steps")
    ]
    required_inputs: Annotated[
        list[RequiredInputRequest],
        Field(max_length=20, description="Values a Workflow Run needs before it can start"),
    ]
    sample_requests: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=500)]],
        Field(
            min_length=1,
            max_length=5,
            description="Examples of how a User might phrase this request, read by Triage",
        ),
    ]

    @field_validator("required_inputs")
    @classmethod
    def keys_are_unique(
        cls, required_inputs: list[RequiredInputRequest]
    ) -> list[RequiredInputRequest]:
        keys = [required_input.key for required_input in required_inputs]
        if len(keys) != len(set(keys)):
            raise ValueError("Required Input keys must be unique")
        return required_inputs


class CreateWorkflowDefinitionRequest(WorkflowDefinitionContentRequest):
    name: Annotated[
        str, Field(min_length=1, max_length=100, description="Unique name of the definition")
    ]


class CreateWorkflowDefinitionVersionRequest(WorkflowDefinitionContentRequest):
    base_version: Annotated[
        int,
        Field(ge=1, description="Version the Admin edited; must still be the current version"),
    ]


class UpdateWorkflowDefinitionRequest(BaseModel):
    name: Annotated[
        str, Field(min_length=1, max_length=100, description="Unique name of the definition")
    ] = None


class SubmitWorkflowRunInputsRequest(BaseModel):
    # Values are checked by the service, against the Required Inputs of the Run's version.
    inputs: Annotated[
        dict[str, object],
        Field(min_length=1, description="Required Input values by key; may be a partial set"),
    ]
