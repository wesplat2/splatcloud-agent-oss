"""Admission checks for every outbound Gemini request, including tool follow-ups."""

import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar

from uploads import env_int


class GeminiLimited(Exception):
    pass


class GeminiLimits:
    def __init__(self, per_user=12, global_limit=30, clock=time.monotonic):
        self.per_user = per_user
        self.global_limit = global_limit
        self.clock = clock
        self.requests = deque()
        self.context = ContextVar('gemini_request_permission', default=None)
        self.retry_at = 0.0

    @classmethod
    def from_env(cls, env):
        per_user = env_int(env, 'SPLATCLOUD_GEMINI_PER_USER_RPM', 12, 1, 600)
        global_limit = env_int(env, 'SPLATCLOUD_GEMINI_GLOBAL_RPM', 30, 1, 600)
        if per_user > global_limit:
            raise ValueError('The per-user Gemini limit must not exceed the global limit.')
        return cls(per_user, global_limit)

    @contextmanager
    def turn(self, user, guard=lambda: None, *, per_user_limit=None):
        token = self.context.set((user, guard, per_user_limit or self.per_user))
        try:
            yield
        finally:
            self.context.reset(token)

    async def before_request(self, request):
        context = self.context.get()
        if context is None:
            raise GeminiLimited('This Gemini request has no authorized context.')
        user, guard, per_user_limit = context
        guard()
        now = self.clock()
        while self.requests and self.requests[0][0] <= now - 60:
            self.requests.popleft()
        if now < self.retry_at or len(self.requests) >= self.global_limit or (
            user is not None and sum(actor == user for _, actor in self.requests) >= per_user_limit
        ):
            raise GeminiLimited('Gemini is rate limited. Try again in a minute.')
        self.requests.append((now, user))

    async def observe_response(self, response):
        if response.status_code == 429:
            value = response.headers.get('Retry-After', '').strip()
            delay = min(3_600, max(60, int(value))) if value.isascii() and value.isdecimal() and len(value) <= 9 else 60
            self.retry_at = max(self.retry_at, self.clock() + delay)
