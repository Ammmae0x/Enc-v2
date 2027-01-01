"""Bounded, in-memory, revocable per-job authorized source sessions.

Disabled by default unless ``YTDLP_AUTHORIZED_SOURCE_METHODS`` explicitly
allowlists ``<method>@<exact_https_origin>`` entries. Sessions are never
persisted to SQLite, MongoDB, backups, queue metadata, logs, or telemetry.
"""

from __future__ import annotations

import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any

from bot.utils.source_session_profile import (
    MAX_PROFILE_BYTES,
    MAX_PROFILE_TTL,
    ExactOriginProfile,
    ProfileRejected,
    canonical_https_origin,
    parse_exact_origin_profile,
)

SUPPORTED_METHOD = "exact_origin_cookie"
SUPPORTED_METHODS = frozenset({SUPPORTED_METHOD})
MAX_SESSIONS = 16
MAX_TOMBSTONES = 32
DEFAULT_TTL_SECONDS = 900

STATUS_PUBLIC = "public_access"
STATUS_AUTH_REQUIRED = "authorization_required"
STATUS_UNAUTHORIZED_SOURCE = "unauthorized_source"
STATUS_POLICY_RESTRICTED = "policy_restricted"
STATUS_UNSUPPORTED = "unsupported"
STATUS_AUTHORIZED = "authorized_supported_session"
STATUS_EXPIRED = "expired"
STATUS_REVOKED = "revoked"

STATUS_LABELS: dict[str, str] = {
    STATUS_PUBLIC: "Public access",
    STATUS_AUTH_REQUIRED: "authorization required",
    STATUS_UNAUTHORIZED_SOURCE: "unauthorized source",
    STATUS_POLICY_RESTRICTED: "Policy restricted",
    STATUS_UNSUPPORTED: "Unsupported",
    STATUS_AUTHORIZED: "authorized supported session",
    STATUS_EXPIRED: "expired",
    STATUS_REVOKED: "revoked",
}

ERROR_CODES = frozenset(
    {
        "authorization_required",
        "unauthorized_source",
        "invalid_profile",
        "session_expired",
        "session_revoked",
        "session_limit_reached",
        "session_not_found",
        "job_mismatch",
        "origin_mismatch",
        "replay_unavailable",
        "forbidden",
        "invalid_request",
        "auth_blocked",
        "unsupported",
        "live",
        "height",
        "disk",
        "failed",
    }
)

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}\Z", re.ASCII)
_SESSION_ID_RE = re.compile(r"^[a-f0-9]{24}\Z", re.ASCII)

AUTH_REQUIRED_META_KEY = "source_auth_required"
AUTH_REQUIRED_ORIGIN_KEY = "source_auth_origin"
AUTH_REQUIRED_METHOD_KEY = "source_auth_method"
AUTH_REQUIRED_JOB_KEY = "source_auth_job_id"
AUTH_META_KEYS = (
    AUTH_REQUIRED_META_KEY,
    AUTH_REQUIRED_ORIGIN_KEY,
    AUTH_REQUIRED_METHOD_KEY,
    AUTH_REQUIRED_JOB_KEY,
)
FORBIDDEN_META_SECRET_KEYS = frozenset(
    {
        "session_id",
        "cookie",
        "cookies",
        "set_cookie",
        "cookie_jar",
        "cookie_export",
        "cookie_file",
        "cookies_file",
        "authorization",
        "auth_header",
        "proxy_authorization",
        "token",
        "access_token",
        "refresh_token",
        "auth_token",
        "session_token",
        "csrf_token",
        "xsrf_token",
        "api_key",
        "x_api_key",
        "x-api-key",
        "bearer",
        "password",
        "passwd",
        "secret",
        "http_headers",
        "extra_headers",
        "headers",
    }
)
_FORBIDDEN_META_KEY_SUFFIXES = ("_token", "_secret", "_password", "_passwd")
_FORBIDDEN_META_KEY_PREFIXES = ("x-api-", "x_api_", "x-auth-", "x_auth_", "x-csrf-", "x-xsrf-")
AUTH_FAILURE_CODES = frozenset(
    {
        "authorization_required",
        "session_expired",
        "session_revoked",
        "unauthorized_source",
        "origin_mismatch",
        "auth_blocked",
    }
)


def is_queue_meta_auth_required(meta: Any) -> bool:
    """Return True if queue metadata carries any non-secret source-auth marker."""
    if not isinstance(meta, Mapping):
        return False
    # The marker namespace is written only for an authorized replay. A partial
    # or malformed marker after restore must not silently select public mode.
    return any(key in meta for key in AUTH_META_KEYS)


def strip_forbidden_auth_meta_keys(meta: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy stripped of secret-bearing key names."""
    def _is_forbidden(key: Any) -> bool:
        low = str(key or "").strip().lower()
        return (
            low in FORBIDDEN_META_SECRET_KEYS
            or "cookie" in low
            or low.endswith(_FORBIDDEN_META_KEY_SUFFIXES)
            or low.startswith(_FORBIDDEN_META_KEY_PREFIXES)
        )

    return {k: v for k, v in meta.items() if not _is_forbidden(k)}


def build_auth_required_marker(*, origin: str, method: str, job_id: str) -> dict[str, Any]:
    """Build strictly non-secret metadata binding a queued job to authorized mode."""
    if not isinstance(method, str) or method.strip().lower() not in SUPPORTED_METHODS:
        raise SourceSessionError("unauthorized_source", http_status=403)
    norm_method = method.strip().lower()
    canon_origin = canonical_https_origin(origin)
    if canon_origin is None:
        raise SourceSessionError("unauthorized_source", http_status=403)
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id.strip()):
        raise SourceSessionError("invalid_request", http_status=400)
    return {
        AUTH_REQUIRED_META_KEY: True,
        AUTH_REQUIRED_ORIGIN_KEY: canon_origin,
        AUTH_REQUIRED_METHOD_KEY: norm_method,
        AUTH_REQUIRED_JOB_KEY: job_id.strip(),
    }


class SourceSessionError(ValueError):
    """Enum-only error code; never carries cookie, header, URL, or credential data."""

    def __init__(self, code: str, *, http_status: int = 400):
        safe_code = code if code in ERROR_CODES else "invalid_request"
        super().__init__(safe_code)
        self.code = safe_code
        self.http_status = http_status


def configured_allowlist() -> frozenset[tuple[str, str]]:
    """Return explicitly allowlisted ``(method, canonical_https_origin)`` pairs.

    Empty by default. Wildcards, subdomains, HTTP, non-default ports, userinfo,
    paths, queries, and unknown methods fail closed and are ignored.
    """
    raw = os.environ.get("YTDLP_AUTHORIZED_SOURCE_METHODS")
    if raw is None:
        try:
            from bot.config import conf

            raw = getattr(conf, "YTDLP_AUTHORIZED_SOURCE_METHODS", "")
        except Exception:  # noqa: BLE001
            raw = ""
    text = str(raw or "").strip()
    if not text:
        return frozenset()
    allowed: set[tuple[str, str]] = set()
    for entry in text.split(","):
        item = entry.strip()
        if not item or item.count("@") != 1:
            continue
        method, origin = item.split("@", 1)
        method = method.strip().lower()
        origin = origin.strip()
        if method not in SUPPORTED_METHODS:
            continue
        canon = canonical_https_origin(origin)
        if canon is None:
            continue
        if origin not in (canon, f"{canon}:443"):
            continue
        allowed.add((method, canon))
    return frozenset(allowed)


def is_authorized_mode_enabled() -> bool:
    return bool(configured_allowlist())


def is_method_allowlisted(origin: str, method: str = SUPPORTED_METHOD) -> bool:
    canon = canonical_https_origin(origin)
    if canon is None or method not in SUPPORTED_METHODS:
        return False
    if origin not in (canon, f"{canon}:443"):
        return False
    return (method, canon) in configured_allowlist()


class AuthorizedSourceLease:
    """In-memory single-job exact-origin lease. Non-serializable and revocable."""

    __slots__ = (
        "__active_procs",
        "__bound_queue_id",
        "__consumed",
        "__created_mono",
        "__created_wall",
        "__expires_mono",
        "__expires_wall",
        "__job_id",
        "__lock",
        "__method",
        "__origin",
        "__owner_actor",
        "__profile",
        "__revoked",
        "__session_id",
        "__test_status",
        "__tested_at",
    )

    def __init__(
        self,
        *,
        session_id: str,
        owner_actor: str,
        origin: str,
        job_id: str,
        method: str,
        created_wall: float,
        expires_wall: float,
        created_mono: float,
        expires_mono: float,
        profile: ExactOriginProfile,
    ):
        self.__session_id = session_id
        self.__owner_actor = owner_actor
        self.__origin = origin
        self.__job_id = job_id
        self.__method = method
        self.__created_wall = created_wall
        self.__expires_wall = expires_wall
        self.__created_mono = created_mono
        self.__expires_mono = expires_mono
        self.__profile: ExactOriginProfile | None = profile
        self.__revoked = False
        self.__consumed = False
        self.__bound_queue_id: Any = None
        self.__active_procs: set[Any] = set()
        self.__test_status = "untested"
        self.__tested_at: int | None = None
        self.__lock = threading.Lock()

    def __reduce__(self):
        raise TypeError("Authorized source leases are not serializable")

    def __repr__(self):
        return f"<AuthorizedSourceLease id={self.__session_id[:6]}>"

    @property
    def session_id(self) -> str:
        return self.__session_id

    @property
    def origin(self) -> str:
        return self.__origin

    @property
    def job_id(self) -> str:
        return self.__job_id

    @property
    def method(self) -> str:
        return self.__method

    @property
    def created_at(self) -> float:
        return self.__created_wall

    @property
    def expires_at(self) -> float:
        return self.__expires_wall

    @property
    def bound_queue_id(self) -> Any:
        with self.__lock:
            return self.__bound_queue_id

    def is_revoked(self) -> bool:
        with self.__lock:
            return self.__revoked

    def is_expired(
        self,
        *,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> bool:
        import math

        nw = time.time() if now_wall is None else now_wall
        nm = time.monotonic() if now_mono is None else now_mono
        if not (isinstance(nw, (int, float)) and not isinstance(nw, bool) and math.isfinite(nw)):
            return True
        if not (isinstance(nm, (int, float)) and not isinstance(nm, bool) and math.isfinite(nm)):
            return True
        if nw < self.__created_wall or nm < self.__created_mono:
            return True
        return nw >= self.__expires_wall or nm >= self.__expires_mono

    def is_live(
        self,
        *,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> bool:
        with self.__lock:
            if self.__revoked or self.__profile is None:
                return False
        if not is_method_allowlisted(self.__origin, self.__method):
            return False
        return not self.is_expired(now_wall=now_wall, now_mono=now_mono)

    def status(
        self,
        *,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> str:
        with self.__lock:
            if self.__revoked:
                return STATUS_REVOKED
            if self.__profile is None:
                return STATUS_EXPIRED
        if not is_method_allowlisted(self.__origin, self.__method):
            return STATUS_POLICY_RESTRICTED
        if self.is_expired(now_wall=now_wall, now_mono=now_mono):
            return STATUS_EXPIRED
        return STATUS_AUTHORIZED

    def record_test_result(self, status: str, *, now_wall: float | None = None) -> None:
        safe = status if status in ("verified", "auth_blocked", "session_expired", "session_revoked", "unsupported", "failed") else "failed"
        nw = int(time.time() if now_wall is None else now_wall)
        with self.__lock:
            self.__test_status = safe
            self.__tested_at = nw

    def bind_queue_id(self, queue_id: Any) -> None:
        with self.__lock:
            self.__bound_queue_id = queue_id

    def bind_proc(self, proc: Any, terminate_fn: Callable[[Any], None] | None = None) -> bool:
        """Attach an isolated worker process so revoke kills it immediately."""
        kill_now = False
        with self.__lock:
            if self.__revoked or self.__profile is None:
                kill_now = True
            else:
                self.__active_procs.add(proc)
        if kill_now or not self.is_live():
            if terminate_fn is not None:
                terminate_fn(proc)
            return False
        return True

    def unbind_proc(self, proc: Any) -> None:
        with self.__lock:
            self.__active_procs.discard(proc)

    def mark_consumed(self) -> None:
        with self.__lock:
            self.__consumed = True
            self.__profile = None

    def revoke(self, terminate_fn: Callable[[Any], None] | None = None) -> list[Any]:
        with self.__lock:
            self.__revoked = True
            self.__profile = None
            procs = list(self.__active_procs)
            self.__active_procs.clear()
        if terminate_fn is not None:
            for proc in procs:
                try:
                    terminate_fn(proc)
                except Exception as exc:  # noqa: BLE001
                    import logging

                    logging.getLogger(__name__).warning(
                        "[source_session] Failed terminating worker: %s", type(exc).__name__
                    )
        return procs

    def export_for_worker(
        self,
        url: str,
        *,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        """Validate origin, allowlist, expiry, and revocation, then export stdin-IPC dict."""
        if not is_method_allowlisted(self.__origin, self.__method):
            raise SourceSessionError("unauthorized_source", http_status=403)
        if canonical_https_origin(url) != self.__origin:
            raise SourceSessionError("origin_mismatch", http_status=403)
        nw = time.time() if now_wall is None else now_wall
        nm = time.monotonic() if now_mono is None else now_mono
        with self.__lock:
            if self.__revoked or self.__consumed or self.__profile is None:
                raise SourceSessionError("session_revoked", http_status=403)
            if self.is_expired(now_wall=nw, now_mono=nm):
                self.__profile = None
                raise SourceSessionError("session_expired", http_status=403)
            payload = self.__profile.export_ephemeral_payload(now=nw)
        if payload is None:
            self.revoke()
            raise SourceSessionError("session_expired", http_status=403)
        return payload

    def summary(
        self,
        *,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        st = self.status(now_wall=now_wall, now_mono=now_mono)
        with self.__lock:
            test_status = self.__test_status
            tested_at = self.__tested_at
            bound_qid = self.__bound_queue_id is not None
        return {
            "session_id": self.__session_id,
            "origin": self.__origin,
            "job_id": self.__job_id,
            "method": self.__method,
            "status": st,
            "status_label": STATUS_LABELS[st],
            "created_at": int(self.__created_wall),
            "expires_at": int(self.__expires_wall),
            "test_status": test_status,
            "tested_at": tested_at,
            "bound": bound_qid,
        }


def _default_terminate_proc(proc: Any) -> None:
    try:
        from bot.utils.ytdlp_utils import _terminate_proc_group

        _terminate_proc_group(proc)
    except Exception as exc:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).warning(
            "[source_session] Default terminate failed: %s", type(exc).__name__
        )


class SourceSessionStore:
    """Thread-safe, bounded, ephemeral in-memory store for authorized source sessions."""

    def __init__(self, *, max_sessions: int = MAX_SESSIONS, max_tombstones: int = MAX_TOMBSTONES):
        self._lock = threading.Lock()
        self._max_sessions = max_sessions
        self._max_tombstones = max_tombstones
        self._sessions: OrderedDict[str, AuthorizedSourceLease] = OrderedDict()
        self._queue_bindings: OrderedDict[Any, str] = OrderedDict()
        self._revoked_queue_bindings: OrderedDict[Any, str] = OrderedDict()
        self._tombstones: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _record_tombstone_locked(self, lease: AuthorizedSourceLease, status: str) -> None:
        self._tombstones[lease.session_id] = {
            "session_id": lease.session_id,
            "origin": lease.origin,
            "job_id": lease.job_id,
            "method": lease.method,
            "status": status,
            "status_label": STATUS_LABELS.get(status, STATUS_LABELS[STATUS_EXPIRED]),
            "created_at": int(lease.created_at),
            "expires_at": int(lease.expires_at),
        }
        self._tombstones.move_to_end(lease.session_id)
        while len(self._tombstones) > self._max_tombstones:
            self._tombstones.popitem(last=False)

    def _prune_locked(self, *, now_wall: float, now_mono: float) -> list[AuthorizedSourceLease]:
        expired: list[AuthorizedSourceLease] = []
        for sid, lease in list(self._sessions.items()):
            if lease.is_revoked() or lease.is_expired(now_wall=now_wall, now_mono=now_mono):
                self._sessions.pop(sid, None)
                tomb_status = STATUS_REVOKED if lease.is_revoked() else STATUS_EXPIRED
                reason = "session_revoked" if lease.is_revoked() else "session_expired"
                self._record_tombstone_locked(lease, tomb_status)
                for qid, bound_sid in list(self._queue_bindings.items()):
                    if bound_sid == sid:
                        self._queue_bindings.pop(qid, None)
                        self._revoked_queue_bindings[qid] = reason
                        self._revoked_queue_bindings.move_to_end(qid)
                        while len(self._revoked_queue_bindings) > self._max_sessions * 4:
                            self._revoked_queue_bindings.popitem(last=False)
                expired.append(lease)
        return expired

    def create_session(
        self,
        *,
        origin: str,
        cookie_export: bytes | str,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        job_id: str,
        method: str = SUPPORTED_METHOD,
        owner_actor: str = "owner",
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        if not isinstance(method, str) or method.strip().lower() not in SUPPORTED_METHODS:
            raise SourceSessionError("unauthorized_source", http_status=403)
        norm_method = method.strip().lower()
        if not isinstance(origin, str):
            raise SourceSessionError("invalid_request", http_status=400)
        canon_origin = canonical_https_origin(origin.strip())
        if canon_origin is None or origin.strip() not in (canon_origin, f"{canon_origin}:443"):
            raise SourceSessionError("unauthorized_source", http_status=403)
        if not is_method_allowlisted(canon_origin, norm_method):
            raise SourceSessionError("unauthorized_source", http_status=403)
        if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id.strip()):
            raise SourceSessionError("invalid_request", http_status=400)
        clean_job_id = job_id.strip()
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
            raise SourceSessionError("invalid_request", http_status=400)
        if not 1 <= ttl_seconds <= MAX_PROFILE_TTL:
            raise SourceSessionError("invalid_request", http_status=400)

        if isinstance(cookie_export, str):
            try:
                payload = cookie_export.encode("ascii")
            except UnicodeEncodeError:
                raise SourceSessionError("invalid_profile", http_status=400) from None
        elif isinstance(cookie_export, (bytes, bytearray)):
            payload = bytes(cookie_export)
        else:
            raise SourceSessionError("invalid_profile", http_status=400)
        if not 0 < len(payload) <= MAX_PROFILE_BYTES:
            raise SourceSessionError("invalid_profile", http_status=400)

        nw = time.time() if now_wall is None else float(now_wall)
        nm = time.monotonic() if now_mono is None else float(now_mono)
        expires_wall = nw + float(ttl_seconds)
        expires_mono = nm + float(ttl_seconds)
        try:
            profile = parse_exact_origin_profile(
                canon_origin, payload, now=nw, expires_at=expires_wall
            )
        except ProfileRejected:
            raise SourceSessionError("invalid_profile", http_status=400) from None

        sid = secrets.token_hex(12)
        lease = AuthorizedSourceLease(
            session_id=sid,
            owner_actor=str(owner_actor or "owner")[:64],
            origin=canon_origin,
            job_id=clean_job_id,
            method=norm_method,
            created_wall=nw,
            expires_wall=expires_wall,
            created_mono=nm,
            expires_mono=expires_mono,
            profile=profile,
        )
        to_kill: list[AuthorizedSourceLease] = []
        with self._lock:
            to_kill = self._prune_locked(now_wall=nw, now_mono=nm)
            # Replace any prior unbound active lease for the same (origin, job_id) to avoid slot exhaustion.
            superseded_sids = [
                old_sid
                for old_sid, old_lease in self._sessions.items()
                if old_lease.origin == canon_origin
                and old_lease.job_id == clean_job_id
                and old_lease.bound_queue_id is None
            ]
            if len(self._sessions) - len(superseded_sids) >= self._max_sessions:
                raise SourceSessionError("session_limit_reached", http_status=429)
            for old_sid in superseded_sids:
                old_lease = self._sessions.pop(old_sid, None)
                if old_lease is not None:
                    self._record_tombstone_locked(old_lease, STATUS_REVOKED)
                    to_kill.append(old_lease)
            self._sessions[sid] = lease
        for dead in to_kill:
            dead.revoke(_default_terminate_proc)
        return lease.summary(now_wall=nw, now_mono=nm)

    def renew_session(
        self,
        session_id: str,
        *,
        cookie_export: bytes | str,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        owner_actor: str = "owner",
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        """Atomically replace an existing active lease with a freshly validated profile."""
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id.strip()):
            raise SourceSessionError("session_not_found", http_status=404)
        sid = session_id.strip()
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
            raise SourceSessionError("invalid_request", http_status=400)
        if not 1 <= ttl_seconds <= MAX_PROFILE_TTL:
            raise SourceSessionError("invalid_request", http_status=400)
        if isinstance(cookie_export, str):
            try:
                payload = cookie_export.encode("ascii")
            except UnicodeEncodeError:
                raise SourceSessionError("invalid_profile", http_status=400) from None
        elif isinstance(cookie_export, (bytes, bytearray)):
            payload = bytes(cookie_export)
        else:
            raise SourceSessionError("invalid_profile", http_status=400)
        if not 0 < len(payload) <= MAX_PROFILE_BYTES:
            raise SourceSessionError("invalid_profile", http_status=400)

        nw = time.time() if now_wall is None else float(now_wall)
        nm = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            existing = self._sessions.get(sid)
            if existing is None:
                tomb = self._tombstones.get(sid)
                if tomb is not None:
                    code = "session_revoked" if tomb.get("status") == STATUS_REVOKED else "session_expired"
                    raise SourceSessionError(code, http_status=403)
                raise SourceSessionError("session_not_found", http_status=404)
            if existing.is_revoked():
                self._sessions.pop(sid, None)
                self._record_tombstone_locked(existing, STATUS_REVOKED)
                raise SourceSessionError("session_revoked", http_status=403)
            if existing.is_expired(now_wall=nw, now_mono=nm):
                self._sessions.pop(sid, None)
                self._record_tombstone_locked(existing, STATUS_EXPIRED)
                raise SourceSessionError("session_expired", http_status=403)
            origin = existing.origin
            job_id = existing.job_id
            method = existing.method

        if not is_method_allowlisted(origin, method):
            raise SourceSessionError("unauthorized_source", http_status=403)
        expires_wall = nw + float(ttl_seconds)
        expires_mono = nm + float(ttl_seconds)
        try:
            profile = parse_exact_origin_profile(origin, payload, now=nw, expires_at=expires_wall)
        except ProfileRejected:
            raise SourceSessionError("invalid_profile", http_status=400) from None

        new_sid = secrets.token_hex(12)
        new_lease = AuthorizedSourceLease(
            session_id=new_sid,
            owner_actor=str(owner_actor or "owner")[:64],
            origin=origin,
            job_id=job_id,
            method=method,
            created_wall=nw,
            expires_wall=expires_wall,
            created_mono=nm,
            expires_mono=expires_mono,
            profile=profile,
        )
        old_to_kill: AuthorizedSourceLease | None = None
        pruned: list[AuthorizedSourceLease] = []
        race_error: SourceSessionError | None = None
        with self._lock:
            pruned = self._prune_locked(now_wall=nw, now_mono=nm)
            old_to_kill = self._sessions.pop(sid, None)
            if old_to_kill is None:
                tomb = self._tombstones.get(sid)
                code = "session_revoked" if (tomb and tomb.get("status") == STATUS_REVOKED) else "session_expired"
                race_error = SourceSessionError(code, http_status=403)
            else:
                bound_qid = old_to_kill.bound_queue_id
                self._record_tombstone_locked(old_to_kill, STATUS_REVOKED)
                if bound_qid is not None and self._queue_bindings.get(bound_qid) == sid:
                    new_lease.bind_queue_id(bound_qid)
                    self._queue_bindings[bound_qid] = new_sid
                self._sessions[new_sid] = new_lease
        for dead in pruned:
            dead.revoke(_default_terminate_proc)
        if race_error is not None:
            raise race_error
        old_to_kill.revoke(_default_terminate_proc)
        return new_lease.summary(now_wall=nw, now_mono=nm)

    def get_lease(
        self,
        session_id: str,
        *,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> AuthorizedSourceLease:
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id.strip()):
            raise SourceSessionError("session_not_found", http_status=404)
        sid = session_id.strip()
        nw = time.time() if now_wall is None else float(now_wall)
        nm = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            lease = self._sessions.get(sid)
            if lease is None:
                tomb = self._tombstones.get(sid)
                if tomb is not None:
                    code = "session_revoked" if tomb.get("status") == STATUS_REVOKED else "session_expired"
                    raise SourceSessionError(code, http_status=403)
                raise SourceSessionError("session_not_found", http_status=404)
            if lease.is_revoked():
                self._sessions.pop(sid, None)
                self._record_tombstone_locked(lease, STATUS_REVOKED)
                for qid, bound_sid in list(self._queue_bindings.items()):
                    if bound_sid == sid:
                        self._queue_bindings.pop(qid, None)
                        self._revoked_queue_bindings[qid] = "session_revoked"
                        self._revoked_queue_bindings.move_to_end(qid)
                raise SourceSessionError("session_revoked", http_status=403)
            if lease.is_expired(now_wall=nw, now_mono=nm):
                self._sessions.pop(sid, None)
                self._record_tombstone_locked(lease, STATUS_EXPIRED)
                for qid, bound_sid in list(self._queue_bindings.items()):
                    if bound_sid == sid:
                        self._queue_bindings.pop(qid, None)
                        self._revoked_queue_bindings[qid] = "session_expired"
                        self._revoked_queue_bindings.move_to_end(qid)
                dead = lease
            else:
                dead = None
        if dead is not None:
            dead.revoke(_default_terminate_proc)
            raise SourceSessionError("session_expired", http_status=403)
        if not is_method_allowlisted(lease.origin, lease.method):
            raise SourceSessionError("unauthorized_source", http_status=403)
        return lease

    def bind_queue_job(
        self,
        session_id: str,
        queue_id: Any,
        *,
        expected_job_id: str,
        expected_origin: str,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> AuthorizedSourceLease:
        """Bind a verified lease to a replayed queue item purely in memory."""
        lease = self.get_lease(session_id, now_wall=now_wall, now_mono=now_mono)
        if lease.job_id != expected_job_id:
            raise SourceSessionError("job_mismatch", http_status=403)
        canon = canonical_https_origin(expected_origin)
        if canon is None or canon != lease.origin:
            raise SourceSessionError("origin_mismatch", http_status=403)
        if not is_method_allowlisted(lease.origin, lease.method):
            raise SourceSessionError("unauthorized_source", http_status=403)
        lease.bind_queue_id(queue_id)
        with self._lock:
            self._revoked_queue_bindings.pop(queue_id, None)
            self._queue_bindings[queue_id] = lease.session_id
            self._queue_bindings.move_to_end(queue_id)
            while len(self._queue_bindings) > self._max_sessions * 4:
                self._queue_bindings.popitem(last=False)
        return lease

    def is_queue_job_restricted(self, queue_id: Any) -> bool:
        """Return True if ``queue_id`` has an active or revoked/consumed auth binding."""
        if queue_id is None:
            return False
        with self._lock:
            return queue_id in self._queue_bindings or queue_id in self._revoked_queue_bindings

    def _mark_revoked_queue_locked(self, queue_id: Any, reason: str) -> None:
        safe_reason = reason if reason in AUTH_FAILURE_CODES else "authorization_required"
        self._revoked_queue_bindings[queue_id] = safe_reason
        self._revoked_queue_bindings.move_to_end(queue_id)
        while len(self._revoked_queue_bindings) > self._max_sessions * 4:
            self._revoked_queue_bindings.popitem(last=False)

    def checkout_for_queue_job(
        self,
        queue_id: Any,
        url: str,
        *,
        auth_required: bool = False,
        expected_origin: str | None = None,
        expected_method: str | None = None,
        expected_job_id: str | None = None,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> AuthorizedSourceLease | None:
        """Return the active lease bound to ``queue_id``, or ``None`` if not restricted.

        If ``auth_required`` is True (persisted non-secret queue marker) or
        ``queue_id`` had a bound session that expired, was revoked, or was
        consumed, raise ``SourceSessionError`` so execution fails closed without
        falling back to public/global cookies, direct HTTP, aria2, or mirrors.
        """
        if auth_required:
            canon_url = canonical_https_origin(url)
            if canon_url is None:
                raise SourceSessionError("unauthorized_source", http_status=403)
            canon_expected = canonical_https_origin(expected_origin or "")
            if canon_expected is None:
                raise SourceSessionError("authorization_required", http_status=403)
            if canon_url != canon_expected:
                raise SourceSessionError("origin_mismatch", http_status=403)
            norm_method = str(expected_method or "").strip().lower()
            if norm_method not in SUPPORTED_METHODS or not is_method_allowlisted(
                canon_expected, norm_method
            ):
                raise SourceSessionError("unauthorized_source", http_status=403)
        if queue_id is None:
            if auth_required:
                raise SourceSessionError("authorization_required", http_status=403)
            return None
        with self._lock:
            # Never pop the sticky revoked/consumed marker on checkout; only a new
            # explicit owner-authorized bind_queue_job clears it.
            revoked_reason = self._revoked_queue_bindings.get(queue_id)
            sid = self._queue_bindings.get(queue_id)
        if revoked_reason is not None and sid is None:
            raise SourceSessionError(revoked_reason, http_status=403)
        if sid is None:
            if auth_required:
                raise SourceSessionError("authorization_required", http_status=403)
            return None
        lease = self.get_lease(sid, now_wall=now_wall, now_mono=now_mono)
        if canonical_https_origin(url) != lease.origin:
            raise SourceSessionError("origin_mismatch", http_status=403)
        if auth_required:
            if expected_origin and canonical_https_origin(expected_origin) != lease.origin:
                raise SourceSessionError("origin_mismatch", http_status=403)
            if expected_method and lease.method != str(expected_method).strip().lower():
                raise SourceSessionError("unauthorized_source", http_status=403)
            if expected_job_id and lease.job_id != expected_job_id:
                raise SourceSessionError("job_mismatch", http_status=403)
        if not is_method_allowlisted(lease.origin, lease.method):
            raise SourceSessionError("unauthorized_source", http_status=403)
        return lease

    def release_queue_job(
        self,
        queue_id: Any,
        *,
        consume: bool = True,
        reason: str = "authorization_required",
    ) -> None:
        if queue_id is None:
            return
        with self._lock:
            sid = self._queue_bindings.pop(queue_id, None)
            if consume:
                self._mark_revoked_queue_locked(queue_id, reason)
                lease = self._sessions.pop(sid, None) if sid else None
                if lease is not None:
                    self._record_tombstone_locked(lease, STATUS_EXPIRED)
            else:
                lease = self._sessions.get(sid) if sid else None
                if lease is not None and lease.bound_queue_id == queue_id:
                    lease.bind_queue_id(None)
                lease = None
        if lease is not None:
            lease.mark_consumed()

    def revoke(
        self,
        session_id: str | None = None,
        *,
        all_sessions: bool = False,
        terminate_fn: Callable[[Any], None] | None = None,
    ) -> int:
        killer = _default_terminate_proc if terminate_fn is None else terminate_fn
        to_kill: list[AuthorizedSourceLease] = []
        with self._lock:
            if all_sessions:
                to_kill = list(self._sessions.values())
                self._sessions.clear()
                for qid in list(self._queue_bindings):
                    self._queue_bindings.pop(qid, None)
                    self._revoked_queue_bindings[qid] = "session_revoked"
                    self._revoked_queue_bindings.move_to_end(qid)
                while len(self._revoked_queue_bindings) > self._max_sessions * 4:
                    self._revoked_queue_bindings.popitem(last=False)
                for lease in to_kill:
                    self._record_tombstone_locked(lease, STATUS_REVOKED)
            elif isinstance(session_id, str) and _SESSION_ID_RE.fullmatch(session_id.strip()):
                sid = session_id.strip()
                lease = self._sessions.pop(sid, None)
                if lease is not None:
                    to_kill.append(lease)
                    self._record_tombstone_locked(lease, STATUS_REVOKED)
                    for qid, bound_sid in list(self._queue_bindings.items()):
                        if bound_sid == sid:
                            self._queue_bindings.pop(qid, None)
                            self._revoked_queue_bindings[qid] = "session_revoked"
                            self._revoked_queue_bindings.move_to_end(qid)
                    while len(self._revoked_queue_bindings) > self._max_sessions * 4:
                        self._revoked_queue_bindings.popitem(last=False)
            else:
                raise SourceSessionError("invalid_request", http_status=400)
        for lease in to_kill:
            lease.revoke(killer)
        return len(to_kill)

    def clear_all_for_test(self) -> None:
        with self._lock:
            leases = list(self._sessions.values())
            self._sessions.clear()
            self._queue_bindings.clear()
            self._revoked_queue_bindings.clear()
            self._tombstones.clear()
        for lease in leases:
            lease.revoke()

    def status_snapshot(
        self,
        *,
        blocked_jobs: list[dict[str, Any]] | None = None,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        nw = time.time() if now_wall is None else float(now_wall)
        nm = time.monotonic() if now_mono is None else float(now_mono)
        allowlist = configured_allowlist()
        allowlisted_origins = sorted({origin for _, origin in allowlist})
        expired_to_kill: list[AuthorizedSourceLease] = []
        with self._lock:
            expired_to_kill = self._prune_locked(now_wall=nw, now_mono=nm)
            live_rows = [
                lease.summary(now_wall=nw, now_mono=nm)
                for lease in self._sessions.values()
            ]
            tomb_rows = list(reversed(self._tombstones.values()))
        for dead in expired_to_kill:
            dead.revoke(_default_terminate_proc)

        if any(row["status"] == STATUS_AUTHORIZED for row in live_rows):
            overall = STATUS_AUTHORIZED
        elif not allowlist:
            overall = STATUS_UNAUTHORIZED_SOURCE
        elif tomb_rows and not live_rows:
            overall = tomb_rows[0]["status"] if tomb_rows[0].get("status") in (STATUS_REVOKED, STATUS_EXPIRED) else STATUS_EXPIRED
        else:
            overall = STATUS_AUTH_REQUIRED

        recent_events = tomb_rows[: max(0, self._max_tombstones)]
        return {
            "enabled": bool(allowlist),
            "supported_methods": sorted({method for method, _ in allowlist}),
            "allowlisted_origins": allowlisted_origins,
            "status": overall,
            "status_label": STATUS_LABELS[overall],
            "max_ttl_seconds": MAX_PROFILE_TTL,
            "max_profile_bytes": MAX_PROFILE_BYTES,
            "max_sessions": self._max_sessions,
            "active_count": len(live_rows),
            "active_sessions": live_rows,
            "recent_events": recent_events,
            "sessions": live_rows + recent_events,
            "blocked_jobs": blocked_jobs or [],
        }


source_sessions = SourceSessionStore()
