"""Redis-backed distributed locking with safe local fallback for single-process tests."""
import logging
import threading
import time
import uuid
from contextlib import contextmanager

logger = logging.getLogger(__name__)

_RELEASE_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""

_EXTEND_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("pexpire", KEYS[1], ARGV[2])
else
    return 0
end
"""


class LockUnavailableError(RuntimeError):
    """Raised when the distributed lock backend is configured but unreachable."""


def create_redis_client(redis_url: str, *, socket_timeout: float = 2.0):
    """Create a Redis client from URL when redis-py is installed and URL is configured."""
    if not redis_url:
        return None
    try:
        import redis
    except ImportError:
        logger.warning("REDIS_URL is configured but the 'redis' package is not installed.")
        return None
    return redis.Redis.from_url(
        redis_url,
        decode_responses=True,
        socket_timeout=socket_timeout,
        socket_connect_timeout=socket_timeout,
        retry_on_timeout=False,
    )


class LockLease:
    """Represents an acquired (or unacquired) distributed lock lease."""

    def __init__(self, manager, key: str, token: str, ttl_seconds: int, acquired: bool):
        self._manager = manager
        self.key = key
        self.token = token
        self.ttl_seconds = ttl_seconds
        self.acquired = acquired
        self._released = False

    def extend(self, ttl_seconds: int | None = None) -> bool:
        if not self.acquired or self._released:
            return False
        ttl = ttl_seconds or self.ttl_seconds
        return self._manager._extend(self.key, self.token, ttl)

    def release(self) -> bool:
        if not self.acquired or self._released:
            return False
        self._released = True
        return self._manager._release(self.key, self.token)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


class DistributedLockManager:
    """Coordinates exclusive execution of scheduled/deduplicated jobs across workers."""

    def __init__(self, redis_client=None, *, prefix: str = "netops360:lock:",
                 require_redis: bool = False):
        self._redis = redis_client
        self._prefix = prefix
        self._require_redis = require_redis
        self._local_lock = threading.Lock()
        self._local_leases: dict[str, tuple[str, float]] = {}

    def set_redis_client(self, client):
        self._redis = client

    def _full_key(self, name: str) -> str:
        return f"{self._prefix}{name}"

    def acquire(self, name: str, ttl_seconds: int = 120, owner: str | None = None) -> LockLease:
        key = self._full_key(name)
        token = owner or uuid.uuid4().hex
        ttl_ms = max(1000, int(ttl_seconds * 1000))

        if self._redis is not None:
            try:
                ok = self._redis.set(key, token, nx=True, px=ttl_ms)
                return LockLease(self, key, token, ttl_seconds, bool(ok))
            except Exception as exc:
                logger.error("Redis lock acquire failed for %s (%s)", name, type(exc).__name__)
                raise LockUnavailableError(f"Redis lock unavailable: {type(exc).__name__}") from exc

        if self._require_redis:
            raise LockUnavailableError("Redis lock backend is required but not connected.")

        now = time.monotonic()
        with self._local_lock:
            existing = self._local_leases.get(key)
            if existing is not None and existing[1] > now:
                return LockLease(self, key, token, ttl_seconds, False)
            self._local_leases[key] = (token, now + max(1, ttl_seconds))
            return LockLease(self, key, token, ttl_seconds, True)

    def _extend(self, key: str, token: str, ttl_seconds: int) -> bool:
        ttl_ms = max(1000, int(ttl_seconds * 1000))
        if self._redis is not None:
            try:
                if hasattr(self._redis, "eval"):
                    return bool(self._redis.eval(_EXTEND_LUA, 1, key, token, str(ttl_ms)))
                if self._redis.get(key) == token:
                    return bool(self._redis.pexpire(key, ttl_ms))
                return False
            except Exception as exc:
                logger.warning("Redis lock extend failed (%s)", type(exc).__name__)
                return False
        now = time.monotonic()
        with self._local_lock:
            existing = self._local_leases.get(key)
            if existing and existing[0] == token and existing[1] > now:
                self._local_leases[key] = (token, now + max(1, ttl_seconds))
                return True
            return False

    def _release(self, key: str, token: str) -> bool:
        if self._redis is not None:
            try:
                if hasattr(self._redis, "eval"):
                    return bool(self._redis.eval(_RELEASE_LUA, 1, key, token))
                if self._redis.get(key) == token:
                    return bool(self._redis.delete(key))
                return False
            except Exception as exc:
                logger.warning("Redis lock release failed (%s)", type(exc).__name__)
                return False
        with self._local_lock:
            existing = self._local_leases.get(key)
            if existing and existing[0] == token:
                del self._local_leases[key]
                return True
            return False

    @contextmanager
    def hold(self, name: str, ttl_seconds: int = 120, owner: str | None = None):
        lease = self.acquire(name, ttl_seconds=ttl_seconds, owner=owner)
        try:
            yield lease
        finally:
            lease.release()

    def health(self) -> dict:
        if self._redis is None:
            return {
                "mode": "local",
                "configured": self._require_redis,
                "status": "unavailable" if self._require_redis else "not_configured",
            }
        try:
            self._redis.ping()
            return {"mode": "redis", "configured": True, "status": "ok"}
        except Exception as exc:
            return {
                "mode": "redis",
                "configured": True,
                "status": "unavailable",
                "error": type(exc).__name__,
            }
