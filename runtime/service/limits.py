"""A token bucket for each client. It holds one period's worth and fills up steadily."""

import logging
import math
from typing import Protocol

import redis

from runtime.service.problems import Refused

log = logging.getLogger(__name__)

PERIODS = {"second": 1, "minute": 60, "hour": 3600}

# Runs in Redis as one piece, so several routers can share a bucket. Its clock is the only one.
TAKE = """
local size, period = tonumber(ARGV[1]), tonumber(ARGV[2])
local time = redis.call('TIME')
local now = tonumber(time[1]) + tonumber(time[2]) / 1000000
local saved = redis.call('HMGET', KEYS[1], 'left', 'at')
local since = math.max(0, now - (tonumber(saved[2]) or now))
local left = math.min(size, (tonumber(saved[1]) or size) + since * size / period)
local wait = 0
if left >= 1 then left = left - 1 else wait = (1 - left) * period / size end
redis.call('HSET', KEYS[1], 'left', left, 'at', now)
redis.call('EXPIRE', KEYS[1], period + 1)
return tostring(wait)
"""


class Limiter(Protocol):
    def take(self, client: str, limit: str) -> None: ...


class RedisLimiter:
    def __init__(self, url: str, agent: str) -> None:
        self._redis = redis.Redis.from_url(
            url, socket_timeout=1, socket_connect_timeout=1, decode_responses=True
        )
        self._script = self._redis.register_script(TAKE)
        self._agent = agent

    def take(self, client: str, limit: str) -> None:
        """Count one request, or refuse it. The limit is written like 60/minute."""
        size, period = limit.split("/")
        try:
            key = f"rate:{self._agent}:{client}"
            wait = float(self._script(keys=[key], args=[size, PERIODS[period]]))
        except redis.RedisError:
            # The limit keeps the service healthy. It must not be what stops it.
            log.exception("requests are not counted, because Redis does not answer")
            return
        if wait > 0:
            raise Refused(429, f"more than {limit}", retry_after=math.ceil(wait))
