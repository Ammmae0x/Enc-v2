"""
Temporary Media Gateway Token Store.

Manages cryptographically secure tokens mapping to validated output media files,
tracking token lifetime, active streaming readers, and registered remote consumers.
"""

import asyncio
import hashlib
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

from bot import LOGS


@dataclass
class MediaToken:
    token: str
    job_id: str
    filepath: str
    filename: str
    created_at: float
    expires_at: float
    state: str = "ACTIVE"  # "ACTIVE", "REVOKED", "EXPIRED"
    active_readers: int = 0
    consumers: Set[str] = field(default_factory=set)

    @property
    def is_valid(self) -> bool:
        if self.state != "ACTIVE":
            return False
        if time.time() >= self.expires_at:
            self.state = "EXPIRED"
            return False
        return True

    @property
    def token_hash(self) -> str:
        """Returns a short SHA-256 hash prefix for safe diagnostics without logging raw tokens."""
        return hashlib.sha256(self.token.encode("utf-8")).hexdigest()[:12]


class MediaTokenStore:
    def __init__(self, max_entries: int = 500):
        self._tokens: Dict[str, MediaToken] = {}
        self._lock = asyncio.Lock()
        self._max_entries = max_entries

    async def create_token(
        self,
        job_id: str,
        filepath: str,
        consumers: Optional[Set[str]] = None,
        ttl_seconds: int = 3600,
        filename: Optional[str] = None,
    ) -> MediaToken:
        """
        Create and register a secure temporary media token for a validated file.
        """
        if not filepath or not os.path.isfile(filepath):
            raise ValueError(f"Target file does not exist or is invalid: {filepath}")

        # Cryptographically secure random token (URL-safe, 32 bytes = 43 chars base64)
        token = secrets.token_urlsafe(32)
        now = time.time()
        safe_filename = filename or os.path.basename(filepath)

        media_token = MediaToken(
            token=token,
            job_id=job_id,
            filepath=os.path.abspath(filepath),
            filename=safe_filename,
            created_at=now,
            expires_at=now + ttl_seconds,
            state="ACTIVE",
            active_readers=0,
            consumers=set(consumers) if consumers else set(),
        )

        async with self._lock:
            # Purge expired tokens if approaching capacity
            if len(self._tokens) >= self._max_entries:
                self._purge_expired_locked()
                # If still over limit, drop oldest expired or revoked entries
                if len(self._tokens) >= self._max_entries:
                    oldest_keys = sorted(
                        self._tokens.keys(),
                        key=lambda k: self._tokens[k].created_at,
                    )[: int(self._max_entries * 0.2)]
                    for k in oldest_keys:
                        if self._tokens[k].active_readers == 0:
                            self._tokens.pop(k, None)

            self._tokens[token] = media_token

        LOGS.info(
            f"[media_gateway] Token created for job[{job_id}] | "
            f"token_id={media_token.token_hash} | consumers={media_token.consumers} | "
            f"ttl={ttl_seconds}s"
        )
        return media_token

    async def get_token(self, token: str) -> Optional[MediaToken]:
        """Retrieve token entry if valid, otherwise return None."""
        if not token:
            return None
        async with self._lock:
            entry = self._tokens.get(token)
            if not entry:
                return None
            if not entry.is_valid:
                return None
            return entry

    async def acquire_reader(self, token: str) -> bool:
        """Increment active reader count for streaming requests."""
        async with self._lock:
            entry = self._tokens.get(token)
            if not entry or not entry.is_valid:
                return False
            entry.active_readers += 1
            return True

    async def release_reader(self, token: str) -> None:
        """Decrement active reader count."""
        async with self._lock:
            entry = self._tokens.get(token)
            if entry and entry.active_readers > 0:
                entry.active_readers -= 1

    async def release_consumer(self, token: str, consumer: str) -> bool:
        """
        Mark a consumer destination (e.g. 'turbo' or 'dood') as finished with this token.
        Returns True if no consumers remain.
        """
        async with self._lock:
            entry = self._tokens.get(token)
            if not entry:
                return True
            entry.consumers.discard(consumer)
            remaining = len(entry.consumers)
            LOGS.info(
                f"[media_gateway] Consumer '{consumer}' released token_id={entry.token_hash} | "
                f"remaining_consumers={entry.consumers}"
            )
            return remaining == 0

    async def revoke_token(self, token: str) -> bool:
        """Explicitly revoke a token."""
        async with self._lock:
            entry = self._tokens.get(token)
            if entry:
                entry.state = "REVOKED"
                LOGS.info(f"[media_gateway] Token revoked: token_id={entry.token_hash}")
                return True
            return False

    async def is_file_in_use(self, filepath: str) -> bool:
        """Check if any active token or ongoing reader is still referencing this filepath."""
        abs_path = os.path.abspath(filepath)
        async with self._lock:
            for entry in self._tokens.values():
                if os.path.abspath(entry.filepath) == abs_path:
                    if entry.is_valid and (entry.consumers or entry.active_readers > 0):
                        return True
            return False

    async def get_active_tokens_for_job(self, job_id: str) -> List[MediaToken]:
        """Get all active tokens associated with a job ID."""
        async with self._lock:
            return [
                entry
                for entry in self._tokens.values()
                if entry.job_id == job_id and entry.is_valid
            ]

    def _purge_expired_locked(self) -> None:
        now = time.time()
        expired_keys = [
            k
            for k, v in self._tokens.items()
            if (v.expires_at <= now or v.state in ("EXPIRED", "REVOKED"))
            and v.active_readers == 0
        ]
        for k in expired_keys:
            self._tokens.pop(k, None)

    async def purge_expired(self) -> int:
        """Clean up expired tokens from store."""
        async with self._lock:
            before = len(self._tokens)
            self._purge_expired_locked()
            return before - len(self._tokens)


# Singleton token store instance
token_store = MediaTokenStore()
