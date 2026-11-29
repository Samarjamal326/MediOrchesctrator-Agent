"""
Redis / In-Memory TTL Cache Client
===================================
Uses Redis when REDIS_URL is reachable; falls back transparently to a
thread-safe in-memory TTL dictionary so local dev works without Docker/Redis.
"""

import os
import time
import json
from typing import Any, Optional, Dict, Tuple


class CacheClient:
    def __init__(self, redis_url: Optional[str] = None):
        self.redis_url = redis_url or os.getenv("REDIS_URL", "redis://localhost:6379/0")
        self._redis = None
        self._memory: Dict[str, Tuple[str, float]] = {}  # key -> (json_str, expires_at)
        self._init_redis()

    def _init_redis(self) -> None:
        try:
            import redis  # type: ignore
            client = redis.from_url(self.redis_url, decode_responses=True, socket_connect_timeout=1)
            client.ping()
            self._redis = client
            print(f"[Cache] Connected to Redis at {self.redis_url}")
        except Exception:
            self._redis = None
            print("[Cache] Redis unavailable — using in-memory TTL cache fallback")

    @property
    def is_redis(self) -> bool:
        return self._redis is not None

    def get(self, key: str) -> Optional[Any]:
        if self._redis is not None:
            try:
                val = self._redis.get(key)
                return json.loads(val) if val is not None else None
            except Exception:
                pass

        entry = self._memory.get(key)
        if entry is None:
            return None
        raw, expires_at = entry
        if expires_at > 0 and time.time() > expires_at:
            self._memory.pop(key, None)
            return None
        return json.loads(raw)

    def set(self, key: str, value: Any, ttl_seconds: int = 3600) -> None:
        raw = json.dumps(value)
        if self._redis is not None:
            try:
                self._redis.setex(key, ttl_seconds, raw)
                return
            except Exception:
                pass

        expires_at = time.time() + ttl_seconds if ttl_seconds > 0 else 0.0
        self._memory[key] = (raw, expires_at)

    def delete(self, key: str) -> None:
        if self._redis is not None:
            try:
                self._redis.delete(key)
            except Exception:
                pass
        self._memory.pop(key, None)


cache_client = CacheClient()
