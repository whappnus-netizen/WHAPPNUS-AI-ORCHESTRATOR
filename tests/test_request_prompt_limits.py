import pytest
from pydantic import ValidationError

from app.api.schemas.requests import ChatRequest


def test_chat_request_accepts_full_whappnus_tenant_prompt():
    request = ChatRequest(
        organization_id="org-test",
        messages=[{"role": "user", "content": "Olá"}],
        system_instructions="x" * 45_000,
    )

    assert len(request.system_instructions) == 45_000


def test_chat_request_accepts_prompt_at_configured_limit():
    request = ChatRequest(
        organization_id="org-test",
        messages=[{"role": "user", "content": "Olá"}],
        system_instructions="x" * 60_000,
    )

    assert len(request.system_instructions) == 60_000


def test_chat_request_rejects_prompt_above_configured_limit():
    with pytest.raises(ValidationError):
        ChatRequest(
            organization_id="org-test",
            messages=[{"role": "user", "content": "Olá"}],
            system_instructions="x" * 60_001,
        )
