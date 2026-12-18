import pytest
from fastapi import HTTPException

from app.security.rate_limiter import OrganizationRateLimiter


@pytest.mark.asyncio
async def test_development_limiter_is_scoped_per_organization():
    limiter = OrganizationRateLimiter("", 1, 60, "development")
    await limiter.enforce("org-a")
    await limiter.enforce("org-b")
    with pytest.raises(HTTPException) as error:
        await limiter.enforce("org-a")
    assert error.value.status_code == 429
    assert error.value.headers["Retry-After"]


@pytest.mark.asyncio
async def test_production_requires_shared_redis():
    limiter = OrganizationRateLimiter("", 5, 60, "production")
    with pytest.raises(HTTPException) as error:
        await limiter.enforce("org-a")
    assert error.value.status_code == 503
    assert await limiter.health_check() is False


@pytest.mark.asyncio
async def test_development_can_use_local_limiter_without_redis():
    limiter = OrganizationRateLimiter("", 5, 60, "development")
    assert await limiter.health_check() is True


@pytest.mark.asyncio
async def test_provider_capacity_is_shared_but_tenant_share_isolated():
    limiter = OrganizationRateLimiter("", 60, 60, "development")
    limits = {
        "global_requests_limit": 2,
        "global_tokens_limit": 100,
        "organization_requests_limit": 1,
        "organization_tokens_limit": 80,
        "window_seconds": 60,
    }
    assert await limiter.reserve_provider_capacity("gemini", "org-a", 40, **limits) is None
    # The same tenant cannot monopolize the provider window.
    assert await limiter.reserve_provider_capacity("gemini", "org-a", 10, **limits) is not None
    # A second tenant still receives its own fair-share slot.
    assert await limiter.reserve_provider_capacity("gemini", "org-b", 40, **limits) is None
    # The shared provider request ceiling now protects all tenants.
    assert await limiter.reserve_provider_capacity("gemini", "org-c", 10, **limits) is not None


@pytest.mark.asyncio
async def test_provider_token_budget_is_shared_across_tenants():
    limiter = OrganizationRateLimiter("", 60, 60, "development")
    limits = {
        "global_requests_limit": 10,
        "global_tokens_limit": 50,
        "organization_requests_limit": 10,
        "organization_tokens_limit": 50,
        "window_seconds": 60,
    }
    assert await limiter.reserve_provider_capacity("gemini", "org-a", 30, **limits) is None
    assert await limiter.reserve_provider_capacity("gemini", "org-b", 25, **limits) is not None


@pytest.mark.asyncio
async def test_provider_token_budget_is_limited_per_organization():
    limiter = OrganizationRateLimiter("", 60, 60, "development")
    limits = {
        "global_requests_limit": 10,
        "global_tokens_limit": 100,
        "organization_requests_limit": 10,
        "organization_tokens_limit": 40,
        "window_seconds": 60,
    }
    assert await limiter.reserve_provider_capacity("gemini", "org-a", 30, **limits) is None
    assert await limiter.reserve_provider_capacity("gemini", "org-a", 15, **limits) is not None
    # Another organization has its own independent token allowance.
    assert await limiter.reserve_provider_capacity("gemini", "org-b", 30, **limits) is None
