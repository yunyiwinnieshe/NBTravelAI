"""Enforce local demo limits before requests reach external providers."""

import os
import sqlite3
from collections import OrderedDict, deque
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from math import ceil
from pathlib import Path
from threading import Lock
from time import monotonic


class UsageLimitExceeded(RuntimeError):
    def __init__(self, code: str, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def read_limit(name: str) -> int | None:
    value = os.getenv(name)
    if value is None:
        return None
    try:
        limit = int(value)
    except ValueError:
        limit = 0
    if limit < 1:
        raise ValueError(f"{name} must be a positive integer")
    return limit


class RequestRateLimit:
    """Rolling write-request limits per client, kept in bounded process memory."""

    _MAX_CLIENTS = 4096
    _WINDOW_SECONDS = 60

    def __init__(self, limit: int) -> None:
        self._limit = limit
        # Ordered by the most recent accepted request in each bucket.
        self._clients: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = Lock()

    def reserve(self, client: str) -> None:
        with self._lock:
            now = monotonic()
            cutoff = now - self._WINDOW_SECONDS
            while self._clients:
                oldest = next(iter(self._clients.values()))
                if oldest[-1] > cutoff:
                    break
                self._clients.popitem(last=False)

            timestamps = self._clients.get(client)
            if timestamps is None:
                if len(self._clients) >= self._MAX_CLIENTS:
                    # Keep active limits intact instead of evicting a client's bucket.
                    oldest = next(iter(self._clients.values()))
                    raise self._limited(oldest[-1], now)
                timestamps = self._clients[client] = deque()
            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()
            if len(timestamps) >= self._limit:
                raise self._limited(timestamps[0], now)
            timestamps.append(now)
            self._clients.move_to_end(client)

    def _limited(self, timestamp: float, now: float) -> UsageLimitExceeded:
        return UsageLimitExceeded(
            "request_rate_limit",
            "Too many trip requests. Wait a moment.",
            ceil(self._WINDOW_SECONDS - (now - timestamp)),
        )


class ProviderCallBudget:
    """Store UTC daily call counts so restarts and retries share the same cap."""

    def __init__(self, path: Path, provider: str, limit: int) -> None:
        self._path = path
        self._provider = provider
        self._limit = limit
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS provider_daily_calls (
                    provider TEXT PRIMARY KEY,
                    utc_day TEXT NOT NULL,
                    calls INTEGER NOT NULL
                )
                """
            )

    @classmethod
    def from_environment(
        cls, provider: str, *, cost_per_call: Decimal | None = None
    ) -> "ProviderCallBudget | None":
        limit = read_limit(f"{provider}_DAILY_CALL_LIMIT")
        budget_name = f"{provider}_DAILY_BUDGET_USD"
        budget = os.getenv(budget_name)
        if budget is not None:
            if cost_per_call is None:
                raise ValueError(f"{budget_name} requires a supported provider model")
            try:
                dollars = Decimal(budget)
                if not dollars.is_finite() or dollars < cost_per_call:
                    raise ValueError
                budget_limit = int(dollars // cost_per_call)
            except (InvalidOperation, ValueError):
                raise ValueError(
                    f"{budget_name} must cover at least one call ({cost_per_call} USD)"
                ) from None
            limit = min(limit, budget_limit) if limit is not None else budget_limit
        if limit is None:
            return None
        path = os.getenv("PROVIDER_BUDGET_DB_PATH")
        if not path or path == ":memory:":
            raise ValueError("PROVIDER_BUDGET_DB_PATH must name a durable SQLite file")
        return cls(Path(path), provider, limit)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=1)

    def reserve(self) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC)
            day = now.date().isoformat()
            cursor = connection.execute(
                """
                INSERT INTO provider_daily_calls VALUES (?, ?, 1)
                ON CONFLICT (provider) DO UPDATE SET
                    utc_day = excluded.utc_day,
                    calls = CASE
                        WHEN utc_day = excluded.utc_day THEN calls + 1
                        ELSE 1
                    END
                WHERE utc_day != excluded.utc_day OR calls < ?
                """,
                (self._provider, day, self._limit),
            )
            if cursor.rowcount == 0:
                midnight = (now + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                raise UsageLimitExceeded(
                    "provider_usage_limit",
                    f"The daily {self._provider} call limit has been reached.",
                    ceil((midnight - now).total_seconds()),
                )
