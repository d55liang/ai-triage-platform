from functools import lru_cache
from typing import Annotated

from anthropic import Anthropic
from fastapi import Depends
from sqlalchemy.orm import Session

from app.database import SessionLocal, Transaction, get_session

# scope="function" commits before the response is sent; the default "request"
# scope would commit after, so a failed commit could follow a success response.
SessionDep = Annotated[Session, Depends(get_session, scope="function")]


def get_transaction() -> Transaction:
    """For a handler that needs several transactions, with none open while it waits on a model."""
    return SessionLocal.begin


TransactionDep = Annotated[Transaction, Depends(get_transaction)]


@lru_cache
def get_anthropic_client() -> Anthropic:
    """One client per process, built on first use, so the other endpoints need no API key.

    Retries off and a 20 s timeout (the defaults are 2 and 10 minutes) keep a Turn inside its lease.
    """
    return Anthropic(timeout=20.0, max_retries=0)


AnthropicDep = Annotated[Anthropic, Depends(get_anthropic_client)]
