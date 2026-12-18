import asyncio
import hashlib
import time
from collections import defaultdict, deque

from fastapi import HTTPException


class OrganizationRateLimiter:
    """Atomic Redis quotas and one-time tenant nonces; local fallback is development-only."""

    _SCRIPT = """
    local current = redis.call('INCR', KEYS[1])
    if current == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
    local ttl = redis.call('TTL', KEYS[1])
    return {current, ttl}
    """

    _PROVIDER_SCRIPT = """
    local global_requests = tonumber(redis.call('GET', KEYS[1]) or '0')
    local global_tokens = tonumber(redis.call('GET', KEYS[2]) or '0')
    local tenant_requests = tonumber(redis.call('GET', KEYS[3]) or '0')
    local tenant_tokens = tonumber(redis.call('GET', KEYS[4]) or '0')
    local global_request_limit = tonumber(ARGV[1])
    local global_token_limit = tonumber(ARGV[2])
    local tenant_request_limit = tonumber(ARGV[3])
    local tenant_token_limit = tonumber(ARGV[4])
    local token_cost = tonumber(ARGV[5])
    local window = tonumber(ARGV[6])
    local now = tonumber(ARGV[7])
    local retry_after = window - (now % window)
    if global_requests + 1 > global_request_limit then
      return {0, retry_after, 'PROVIDER_GLOBAL_REQUEST_LIMIT'}
    end
    if global_tokens + token_cost > global_token_limit then
      return {0, retry_after, 'PROVIDER_GLOBAL_TOKEN_LIMIT'}
    end
    if tenant_requests + 1 > tenant_request_limit then
      return {0, retry_after, 'ORGANIZATION_PROVIDER_REQUEST_LIMIT'}
    end
    if tenant_tokens + token_cost > tenant_token_limit then
      return {0, retry_after, 'ORGANIZATION_PROVIDER_TOKEN_LIMIT'}
    end
    local request_count = redis.call('INCR', KEYS[1])
    if request_count == 1 then redis.call('EXPIRE', KEYS[1], window * 2) end
    local token_count = redis.call('INCRBY', KEYS[2], token_cost)
    if token_count == token_cost then redis.call('EXPIRE', KEYS[2], window * 2) end
    local tenant_count = redis.call('INCR', KEYS[3])
    if tenant_count == 1 then redis.call('EXPIRE', KEYS[3], window * 2) end
    local tenant_token_count = redis.call('INCRBY', KEYS[4], token_cost)
    if tenant_token_count == token_cost then redis.call('EXPIRE', KEYS[4], window * 2) end
    return {1, 0, 'OK'}
    """

    def __init__(self, redis_url: str, limit: int, window_seconds: int, environment: str):
        self.redis_url = redis_url
        self.limit = limit
        self.window_seconds = window_seconds
        self.environment = environment
        self._redis = None
        self._local = defaultdict(deque)
        self._provider_local = {}
        self._nonces = {}
        self._lock = asyncio.Lock()

    async def _client(self):
        if self._redis is None:
            from redis.asyncio import Redis
            self._redis = Redis.from_url(
                self.redis_url,
                decode_responses=True,
                socket_connect_timeout=3,
                socket_timeout=3,
            )
        return self._redis

    async def health_check(self) -> bool:
        if not self.redis_url:
            return self.environment.lower() not in {"production", "prod"}
        try:
            return bool(await (await self._client()).ping())
        except Exception:
            return False

    async def consume_nonce(self, organization_id: str, nonce: str) -> None:
        digest = hashlib.sha256(organization_id.encode()).hexdigest()
        if self.redis_url:
            try:
                accepted = await (await self._client()).set(
                    f"whappnus:orchestrator:nonce:{digest}:{nonce}",
                    "1",
                    ex=300,
                    nx=True,
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=503,
                    detail={"code": "TENANT_REPLAY_STORE_UNAVAILABLE"},
                ) from exc
            if not accepted:
                raise HTTPException(status_code=401, detail={"code": "TENANT_REQUEST_REPLAYED"})
            return

        if self.environment.lower() in {"production", "prod"}:
            raise HTTPException(
                status_code=503,
                detail={"code": "DISTRIBUTED_REPLAY_PROTECTION_NOT_CONFIGURED"},
            )
        now = time.monotonic()
        async with self._lock:
            self._nonces = {key: expiry for key, expiry in self._nonces.items() if expiry > now}
            key = f"{digest}:{nonce}"
            if key in self._nonces:
                raise HTTPException(status_code=401, detail={"code": "TENANT_REQUEST_REPLAYED"})
            self._nonces[key] = now + 300

    async def check(self, organization_id: str) -> tuple[int, int]:
        digest = hashlib.sha256(organization_id.encode()).hexdigest()
        if self.redis_url:
            try:
                count, ttl = await (await self._client()).eval(
                    self._SCRIPT,
                    1,
                    f"whappnus:orchestrator:rate:{digest}",
                    self.window_seconds,
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=503,
                    detail={"code": "RATE_LIMIT_STORE_UNAVAILABLE"},
                ) from exc
            return int(count), max(1, int(ttl))

        if self.environment.lower() in {"production", "prod"}:
            raise HTTPException(
                status_code=503,
                detail={"code": "DISTRIBUTED_RATE_LIMIT_NOT_CONFIGURED"},
            )
        now = time.monotonic()
        async with self._lock:
            bucket = self._local[digest]
            while bucket and now - bucket[0] >= self.window_seconds:
                bucket.popleft()
            bucket.append(now)
            return len(bucket), max(1, self.window_seconds - int(now - bucket[0]))

    async def enforce(self, organization_id: str) -> None:
        count, retry_after = await self.check(organization_id)
        if count > self.limit:
            raise HTTPException(
                status_code=429,
                headers={"Retry-After": str(retry_after)},
                detail={
                    "code": "ORGANIZATION_RATE_LIMIT_EXCEEDED",
                    "retry_after": retry_after,
                },
            )

    async def reserve_provider_capacity(
        self,
        provider: str,
        organization_id: str,
        estimated_tokens: int,
        *,
        global_requests_limit: int,
        global_tokens_limit: int,
        organization_requests_limit: int,
        organization_tokens_limit: int,
        window_seconds: int,
    ) -> int | None:
        """Reserve shared provider RPM/TPM and per-tenant RPM/TPM shares atomically.

        Returns None when capacity is reserved, otherwise the seconds until the
        current quota window resets. Production fails closed if Redis is unavailable.
        """
        provider_key = hashlib.sha256(provider.lower().encode()).hexdigest()[:16]
        organization_key = hashlib.sha256(organization_id.encode()).hexdigest()
        token_cost = max(1, int(estimated_tokens))
        now = int(time.time())
        window_id = now // window_seconds
        window_end = (window_id + 1) * window_seconds
        retry_after = max(1, window_end - now)

        if self.redis_url:
            keys = [
                f"whappnus:orchestrator:provider:{provider_key}:rpm:{window_id}",
                f"whappnus:orchestrator:provider:{provider_key}:tpm:{window_id}",
                f"whappnus:orchestrator:provider:{provider_key}:org:{organization_key}:rpm:{window_id}",
                f"whappnus:orchestrator:provider:{provider_key}:org:{organization_key}:tpm:{window_id}",
            ]
            try:
                allowed, wait, _reason = await (await self._client()).eval(
                    self._PROVIDER_SCRIPT,
                    4,
                    *keys,
                    global_requests_limit,
                    global_tokens_limit,
                    organization_requests_limit,
                    organization_tokens_limit,
                    token_cost,
                    window_seconds,
                    now,
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=503,
                    detail={"code": "PROVIDER_QUOTA_STORE_UNAVAILABLE"},
                ) from exc
            return None if int(allowed) == 1 else max(1, int(wait))

        if self.environment.lower() in {"production", "prod"}:
            raise HTTPException(
                status_code=503,
                detail={"code": "DISTRIBUTED_PROVIDER_QUOTA_NOT_CONFIGURED"},
            )

        async with self._lock:
            key = (provider_key, window_id)
            global_state = self._provider_local.get(key, [0, 0])
            tenant_key = (provider_key, window_id, organization_key)
            tenant_state = self._provider_local.get(tenant_key, [0, 0])
            tenant_count, tenant_tokens = tenant_state
            if global_state[0] + 1 > global_requests_limit:
                return retry_after
            if global_state[1] + token_cost > global_tokens_limit:
                return retry_after
            if tenant_count + 1 > organization_requests_limit:
                return retry_after
            if tenant_tokens + token_cost > organization_tokens_limit:
                return retry_after
            global_state[0] += 1
            global_state[1] += token_cost
            self._provider_local[key] = global_state
            self._provider_local[tenant_key] = [tenant_count + 1, tenant_tokens + token_cost]
            expired = [entry for entry in self._provider_local if entry[1] < window_id - 1]
            for entry in expired:
                self._provider_local.pop(entry, None)
        return None
