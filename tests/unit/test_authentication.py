import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.core.access_token import issue_tokens, verify_token
from app.models import User
from app.repositories.base_repo import BaseGeneric
from app.schemas.user import User as Registration


@pytest.mark.parametrize(
    "bad",
    [{"role": "manager"}, {"full_name": "  "}, {"email": "bad"}, {"password": "short"}],
)
def test_reject_invalid_registration(bad):
    with pytest.raises(ValidationError):
        Registration.model_validate(
            {
                "full_name": "Test User",
                "email": "user@example.com",
                "password": "Test password",
                **bad,
            }
        )


def test_token_contract():
    user, session = uuid4(), uuid4()
    now = datetime.now(UTC)
    tokens, _ = issue_tokens(user, session, now)
    assert verify_token(tokens.access_token, "access") == (user, session)
    assert verify_token(tokens.refresh_token, "refresh") == (user, session)
    expired, _ = issue_tokens(user, session, now - timedelta(days=3))
    for token, purpose in [
        (tokens.access_token, "refresh"),
        (tokens.refresh_token, "access"),
        ("malformed", "access"),
        (expired.access_token, "access"),
        (expired.refresh_token, "refresh"),
    ]:
        with pytest.raises(HTTPException) as error:
            verify_token(token, purpose)
        assert error.value.status_code == 401


def test_bulk_delete_requires_scope():
    with pytest.raises(ValueError):
        asyncio.run(BaseGeneric(User, None).bulk_delete(filters=[]))
