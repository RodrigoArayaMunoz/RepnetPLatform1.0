import asyncio
import math
import time
import uuid

import redis.asyncio as redis


class CombinedRateLimiter:
    """Apply an endpoint budget and the shared write budget to every attempt."""

    def __init__(self, *limiters):
        self.limiters = limiters
        self.window_seconds = max(
            (float(getattr(limiter, "window_seconds", 0) or 0) for limiter in limiters),
            default=0,
        )

    async def acquire(self) -> None:
        # Reserving the endpoint first and then waiting for the global budget
        # lets queued requests leave at the (faster) global rate afterwards.
        # All Redis budgets must be reserved at the same instant.
        if self.limiters and all(
            isinstance(limiter, RedisWindowRateLimiter)
            and limiter.redis_url == self.limiters[0].redis_url
            for limiter in self.limiters
        ):
            await self.limiters[0]._acquire_together(self.limiters)
            return
        for limiter in self.limiters:
            await limiter.acquire()

    async def penalize(self, cooldown_seconds: float) -> None:
        for limiter in self.limiters:
            await limiter.penalize(cooldown_seconds)


class RedisWindowRateLimiter:
    def __init__(
        self,
        redis_url: str,
        namespace: str,
        requests_per_second: float,
        *,
        max_requests_per_window: int | None = None,
        window_seconds: int | None = None,
        cooldown_seconds: float = 0.0,
    ):
        self.redis_url = redis_url
        self.client = redis.from_url(redis_url, decode_responses=True)
        self.namespace = namespace
        self.requests_per_second = max(0.05, float(requests_per_second))
        self.min_interval = 1.0 / self.requests_per_second
        self.max_requests_per_window = (
            max(1, int(max_requests_per_window))
            if max_requests_per_window is not None
            else None
        )
        self.window_seconds = (
            max(1, int(window_seconds))
            if window_seconds is not None
            else None
        )
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._next_allowed_key = f"rate:{self.namespace}:next_allowed_at"
        self._window_key = f"rate:{self.namespace}:window"
        self._cooldown_key = f"rate:{self.namespace}:cooldown_until"

    async def acquire(self) -> None:
        await self._acquire_together((self,))

    async def _acquire_together(self, limiters) -> None:
        # Every existing worker uses the same keys. WATCH also observes
        # reservations/penalties made by standalone limiters or older workers.
        limiters = tuple(dict.fromkeys(limiters))
        watched_keys = [key for limiter in limiters for key in (
            limiter._next_allowed_key, limiter._window_key, limiter._cooldown_key,
        )]
        while True:
            now = time.time()

            try:
                async with self.client.pipeline(transaction=True) as pipe:
                    await pipe.watch(*watched_keys)
                    wait_seconds = 0.0
                    for limiter in limiters:
                        raw_value = await pipe.get(limiter._next_allowed_key)
                        next_allowed_at = float(raw_value) if raw_value else 0.0
                        raw_cooldown = await pipe.get(limiter._cooldown_key)
                        cooldown_until = float(raw_cooldown) if raw_cooldown else 0.0
                        wait_seconds = max(wait_seconds, next_allowed_at - now, cooldown_until - now)
                        if not (limiter.max_requests_per_window and limiter.window_seconds):
                            continue
                        window_start = now - limiter.window_seconds
                        current_window_count = await pipe.zcount(
                            limiter._window_key,
                            window_start,
                            "+inf",
                        )

                        if current_window_count >= limiter.max_requests_per_window:
                            oldest = await pipe.zrangebyscore(
                                limiter._window_key,
                                window_start,
                                "+inf",
                                start=0,
                                num=1,
                                withscores=True,
                            )
                            # A full local window is normal flow control. Wait
                            # only until its oldest request expires; API 429s
                            # apply their explicit cooldown through penalize().
                            wait_seconds = max(
                                wait_seconds,
                                oldest[0][1] + limiter.window_seconds - now + 0.001
                                if oldest else 0.05,
                            )
                    if wait_seconds > 0:
                        await pipe.reset()
                        await asyncio.sleep(max(0.05, wait_seconds))
                        continue

                    # Redis reads may have taken time; start the reservation
                    # when committing instead of spending part of its interval
                    # while checking the budgets. The earlier window count is
                    # conservative if entries expired during those reads.
                    now = time.time()
                    pipe.multi()
                    for limiter in limiters:
                        pipe.set(
                            limiter._next_allowed_key,
                            f"{now + limiter.min_interval:.6f}",
                            ex=max(2, math.ceil(limiter.min_interval * 4) + 2),
                        )
                        if limiter.max_requests_per_window and limiter.window_seconds:
                            member = f"{now:.6f}:{uuid.uuid4().hex}"
                            pipe.zremrangebyscore(limiter._window_key, "-inf", now - limiter.window_seconds)
                            pipe.zadd(limiter._window_key, {member: now})
                            pipe.expire(
                                limiter._window_key,
                                max(2, math.ceil(limiter.window_seconds + limiter.cooldown_seconds) + 5),
                            )

                    await pipe.execute()
                    return

            except redis.WatchError:
                await asyncio.sleep(0.05)

    async def penalize(self, cooldown_seconds: float) -> None:
        cooldown_seconds = max(0.0, float(cooldown_seconds))
        if cooldown_seconds <= 0:
            return

        while True:
            now = time.time()
            try:
                async with self.client.pipeline(transaction=True) as pipe:
                    await pipe.watch(self._next_allowed_key)
                    raw_value = await pipe.get(self._next_allowed_key)
                    next_allowed_at = float(raw_value) if raw_value else 0.0
                    penalized_until = max(
                        next_allowed_at,
                        now + cooldown_seconds,
                    )
                    pipe.multi()
                    pipe.set(
                        self._next_allowed_key,
                        f"{penalized_until:.6f}",
                        # A shorter concurrent penalty must not expire a
                        # longer Retry-After installed by another worker.
                        ex=max(2, math.ceil(penalized_until - now) + 5),
                    )
                    await pipe.execute()
                    return
            except redis.WatchError:
                await asyncio.sleep(0.05)
