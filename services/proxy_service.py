"""Global outbound proxy and Cloudflare clearance helpers."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
import random
import re
import threading
import time
from typing import Any, Callable, Mapping
from urllib import request as urllib_request
from urllib.parse import quote, urlparse

from curl_cffi import CurlECode, CurlInfo
from curl_cffi.requests import Session

from services.config import config
from services.storage.configuration_repository import (
    ProxyConfigurationRepository,
    proxy_configuration_repository,
)
from utils.log import logger


FlareSolverrRequestMethod = Callable[[str, bytes, dict[str, str], float], bytes]

DEFAULT_PROXY_NODE_IMAGE_CONCURRENCY_LIMIT = 30
MAX_PROXY_NODE_IMAGE_CONCURRENCY_LIMIT = 10000
PROXY_NODE_IMAGE_CONCURRENCY_FIELDS = (
    "image_concurrency_limit",
    "image_concurrency",
    "max_image_concurrency",
)
# A proxy group node that fails this many requests in a row is skipped by
# group selection for a cooldown that doubles on every failed retry.
PROXY_NODE_FAILURE_THRESHOLD = 3
PROXY_NODE_COOLDOWN_SECONDS = 300
PROXY_NODE_MAX_COOLDOWN_SECONDS = 3600
# A node still failing this long after its first failure is deleted from its
# group, but only while another node of the same group is working (so a local
# network or ChatGPT outage never deletes proxies) and never the last node.
PROXY_NODE_DELETE_AFTER_SECONDS = 1800
# Curl errors that always mean the proxy itself (or its tunnel) failed.
_PROXY_ALWAYS_FAILED_CURL_CODES = frozenset({
    CurlECode.COULDNT_RESOLVE_PROXY,
    CurlECode.COULDNT_CONNECT,
    CurlECode.SSL_CONNECT_ERROR,
    CurlECode.PROXY,
})
# Curl errors that mean the proxy failed only when they happen before the
# request was sent (no PRETRANSFER time), i.e. while connecting through it.
_PROXY_CONNECT_PHASE_CURL_CODES = frozenset({
    CurlECode.OPERATION_TIMEDOUT,
    CurlECode.GOT_NOTHING,
    CurlECode.SEND_ERROR,
    CurlECode.RECV_ERROR,
})
_PROXY_CONNECT_FAILURE_MARKERS = (
    "connect tunnel failed",
    "proxy connect aborted",
    "connection timed out",
    "failed to connect",
    "resolving timed out",
)
_PROXY_TRACKING_CURL_INFOS = (CurlInfo.APPCONNECT_TIME, CurlInfo.PRETRANSFER_TIME)
PROXY_NODE_FAILURE_ATTR = "proxy_node_failure"


class ProxyReferenceUnavailableError(RuntimeError):
    """Raised when a configured proxy reference cannot provide its egress."""


class ImageEgressDeadlineError(RuntimeError):
    """Raised when image egress capacity cannot be acquired before its deadline."""


def normalize_proxy_url(url: str) -> str:
    """Normalize proxy URLs for curl_cffi.

    SOCKS proxies should use remote-DNS resolution by default, so generic
    ``socks://`` and ``socks5://`` inputs are upgraded to ``socks5h://``.
    HTTP/HTTPS/socks5h inputs are otherwise left untouched except trimming.
    """
    candidate = str(url or "").strip()
    if candidate and "://" not in candidate:
        candidate = _colon_proxy_to_url(candidate)
    lowered = candidate.lower()
    if lowered.startswith("socks://"):
        return "socks5h://" + candidate[len("socks://") :]
    if lowered.startswith("socks5://"):
        return "socks5h://" + candidate[len("socks5://") :]
    return candidate


@dataclass(frozen=True)
class ProxyRuntimeProfile:
    proxy_url: str = ""
    proxy_source: str = "direct"
    egress_key: str = "direct"
    egress_label: str = "direct"
    proxy_group_id: str = ""
    proxy_node_id: str = ""
    proxy_node_name: str = ""
    image_concurrency_limit: int = 0
    image_egress_reserved: bool = False
    image_egress_wait_ms: int = 0
    resource: bool = False
    runtime_enabled: bool = False
    egress_mode: str = "direct"
    skip_ssl_verify: bool = False
    reset_session_status_codes: tuple[int, ...] = field(default_factory=lambda: (403,))
    clearance: dict[str, object] = field(default_factory=dict, repr=False)

    @property
    def clearance_enabled(self) -> bool:
        return (
            self.runtime_enabled
            and bool(self.clearance.get("enabled"))
            and self.clearance_mode in {"manual", "flaresolverr"}
        )

    @property
    def clearance_mode(self) -> str:
        return str(self.clearance.get("mode") or "none").strip().lower()

    @property
    def refresh_interval(self) -> int:
        try:
            return max(0, int(self.clearance.get("refresh_interval") or 0))
        except (OverflowError, TypeError, ValueError):
            return 0

    @property
    def timeout_sec(self) -> int:
        try:
            return max(1, int(self.clearance.get("timeout_sec") or 60))
        except (OverflowError, TypeError, ValueError):
            return 60


@dataclass(frozen=True)
class ClearanceBundle:
    target_host: str
    proxy_url: str = ""
    cookies: dict[str, str] = field(default_factory=dict, repr=False)
    user_agent: str = ""
    created_at: float = field(default_factory=time.time)
    expires_at: float | None = None

    def is_valid_for(self, target_host: str, proxy_url: str, *, now: float | None = None) -> bool:
        host = _normalize_host(target_host)
        if self.target_host and host and _normalize_host(self.target_host) != host:
            return False
        if normalize_proxy_url(self.proxy_url) != normalize_proxy_url(proxy_url):
            return False
        if self.expires_at is not None and (time.time() if now is None else now) >= self.expires_at:
            return False
        return bool(self.cookies or self.user_agent)

    def cookie_header(self) -> str:
        return _cookies_to_header(self.cookies)


@dataclass(frozen=True)
class ProxyGroupSelection:
    proxy_url: str = ""
    group_id: str = ""
    node_id: str = ""
    node_name: str = ""
    image_concurrency_limit: int = 0
    image_egress_reserved: bool = False
    image_egress_wait_ms: int = 0

    @property
    def egress_key(self) -> str:
        if self.group_id and self.node_id:
            return f"group:{self.group_id}:{self.node_id}"
        return _egress_key_for_proxy(self.proxy_url)

    @property
    def egress_label(self) -> str:
        if self.group_id and self.node_id:
            return f"{self.group_id}/{self.node_name or self.node_id}"
        return _egress_key_for_proxy(self.proxy_url)


@dataclass(frozen=True)
class ResolvedProxyReference:
    proxy_url: str = ""
    source: str = "direct"
    terminal: bool = False
    egress_key: str = "direct"
    egress_label: str = "direct"
    proxy_group_id: str = ""
    proxy_node_id: str = ""
    proxy_node_name: str = ""
    image_concurrency_limit: int = 0
    image_egress_reserved: bool = False
    image_egress_wait_ms: int = 0


@dataclass
class _ProxyNodeHealth:
    """Runtime-only health of one proxy group node (reset on restart or URL change)."""

    url: str
    consecutive_failures: int = 0
    cooldown_seconds: float = 0.0
    cooldown_until: float = 0.0
    last_error: str = ""
    last_failure_at: float = 0.0
    last_success_at: float = 0.0
    latency_ms: int | None = None
    failing_since: float = 0.0
    removing: bool = False


class ProxyEgressSession(Session):
    """curl_cffi session that reports proxy group node health to the selection store.

    A response of any HTTP status proves the node works, except a Cloudflare
    challenge, which means the node's IP is blocked. A transport error counts
    against the node only when it happened while connecting through the proxy.
    """

    def __init__(self, store: "ProxySettingsStore", profile: "ProxyRuntimeProfile", **kwargs: Any) -> None:
        curl_infos = list(kwargs.pop("curl_infos", None) or [])
        for info in _PROXY_TRACKING_CURL_INFOS:
            if info not in curl_infos:
                curl_infos.append(info)
        super().__init__(curl_infos=curl_infos, **kwargs)
        self._egress_store = store
        self._egress_profile = profile

    def request(self, *args: Any, **kwargs: Any):
        try:
            response = super().request(*args, **kwargs)
        except Exception as exc:
            reason = proxy_egress_failure_reason(exc)
            if reason:
                try:
                    setattr(exc, PROXY_NODE_FAILURE_ATTR, reason)
                except (AttributeError, TypeError):
                    pass
                self._egress_store.record_proxy_failure(self._egress_profile, reason)
            raise
        reason = proxy_challenge_reason(response)
        if reason:
            self._egress_store.record_proxy_failure(self._egress_profile, reason)
        else:
            self._egress_store.record_proxy_success(
                self._egress_profile,
                latency_ms=_connect_latency_ms(response),
            )
        return response


class FlareSolverrClearanceProvider:
    def __init__(self, flaresolverr_url: str, request_method: FlareSolverrRequestMethod | None = None) -> None:
        self.flaresolverr_url = str(flaresolverr_url or "").strip().rstrip("/")
        self._request_method = request_method or self._urllib_post

    def get_clearance(self, target_url: str, proxy_url: str = "", timeout_sec: int = 60) -> ClearanceBundle | None:
        if not self.flaresolverr_url:
            return None

        timeout = _coerce_timeout(timeout_sec)
        payload: dict[str, object] = {
            "cmd": "request.get",
            "url": str(target_url or ""),
            "maxTimeout": int(timeout * 1000),
        }
        proxy_url = normalize_proxy_url(proxy_url)
        if proxy_url:
            payload["proxy"] = {"url": proxy_url}

        endpoint = f"{self.flaresolverr_url}/v1"
        try:
            body = json.dumps(payload).encode("utf-8")
            raw_response = self._request_method(
                endpoint,
                body,
                {"Content-Type": "application/json"},
                timeout,
            )
            data = json.loads(raw_response.decode("utf-8") if isinstance(raw_response, bytes) else raw_response)
        except Exception:
            return None

        if not isinstance(data, dict) or str(data.get("status") or "").lower() != "ok":
            return None
        solution = data.get("solution")
        if not isinstance(solution, dict):
            return None

        target_host = _host_from_url(target_url)
        cookies = _filter_flaresolverr_cookies(solution.get("cookies"), target_host)
        user_agent = str(solution.get("userAgent") or "").strip()
        if not cookies and not user_agent:
            return None
        return ClearanceBundle(
            target_host=target_host,
            proxy_url=proxy_url,
            cookies=cookies,
            user_agent=user_agent,
        )

    @staticmethod
    def _urllib_post(endpoint: str, body: bytes, headers: dict[str, str], timeout: float) -> bytes:
        req = urllib_request.Request(endpoint, data=body, headers=headers, method="POST")
        with urllib_request.urlopen(req, timeout=timeout) as response:
            return response.read()


class ProxySettingsStore:
    def __init__(
        self,
        config_store=None,
        clearance_provider_factory: Callable[[str], FlareSolverrClearanceProvider] | None = None,
        proxy_repository: ProxyConfigurationRepository | None = None,
    ) -> None:
        self._config = config_store or config
        self._proxy_repository = (
            proxy_repository
            or (config_store if config_store is not None else proxy_configuration_repository)
        )
        self._clearance_provider_factory = clearance_provider_factory or FlareSolverrClearanceProvider
        self._clearance_cache: dict[tuple[str, str], ClearanceBundle] = {}
        self._provider_cache: dict[str, FlareSolverrClearanceProvider] = {}
        self._flight_locks: dict[tuple[str, str], threading.Lock] = {}
        self._egress_inflight: dict[str, int] = {}
        self._node_health: dict[tuple[str, str], _ProxyNodeHealth] = {}
        self._node_remover: Callable[[str, str, str], bool] | None = None
        self._lock = threading.RLock()
        self._egress_condition = threading.Condition(self._lock)

    def get_profile(
        self,
        account: dict | None = None,
        proxy: str = "",
        resource: bool = False,
        upstream: bool = False,
        reserve_image_egress: bool = False,
        deadline_monotonic: float | None = None,
    ) -> ProxyRuntimeProfile:
        runtime = self._get_runtime_settings()
        clearance = dict(runtime.get("clearance") if isinstance(runtime.get("clearance"), dict) else {})
        runtime_enabled = bool(runtime.get("enabled"))

        selected_proxy = ""
        source = "direct"
        terminal = False
        egress_key = "direct"
        egress_label = "direct"
        proxy_group_id = ""
        proxy_node_id = ""
        proxy_node_name = ""
        image_concurrency_limit = 0
        image_egress_reserved = False
        image_egress_wait_ms = 0

        account_proxy = _clean((account or {}).get("proxy") if isinstance(account, dict) else "")
        if account_proxy:
            resolved = self._resolve_proxy_reference(
                account_proxy,
                source="account",
                terminal_when_unresolved=True,
                reserve_image_egress=reserve_image_egress,
                deadline_monotonic=deadline_monotonic,
            )
            selected_proxy, source, terminal = resolved.proxy_url, resolved.source, resolved.terminal
            egress_key = resolved.egress_key
            egress_label = resolved.egress_label
            proxy_group_id = resolved.proxy_group_id
            proxy_node_id = resolved.proxy_node_id
            proxy_node_name = resolved.proxy_node_name
            image_concurrency_limit = resolved.image_concurrency_limit
            image_egress_reserved = resolved.image_egress_reserved
            image_egress_wait_ms = resolved.image_egress_wait_ms

        if not selected_proxy and not terminal:
            account_group_proxy = self._account_group_proxy_reference(account)
            if account_group_proxy:
                resolved = self._resolve_proxy_reference(
                    account_group_proxy,
                    source="account_group",
                    terminal_when_unresolved=False,
                    reserve_image_egress=reserve_image_egress,
                    deadline_monotonic=deadline_monotonic,
                )
                selected_proxy, source, terminal = resolved.proxy_url, resolved.source, resolved.terminal
                egress_key = resolved.egress_key
                egress_label = resolved.egress_label
                proxy_group_id = resolved.proxy_group_id
                proxy_node_id = resolved.proxy_node_id
                proxy_node_name = resolved.proxy_node_name
                image_concurrency_limit = resolved.image_concurrency_limit
                image_egress_reserved = resolved.image_egress_reserved
                image_egress_wait_ms = resolved.image_egress_wait_ms

        if not selected_proxy and not terminal:
            explicit_proxy = _clean(proxy)
            if explicit_proxy:
                resolved = self._resolve_proxy_reference(
                    explicit_proxy,
                    source="explicit",
                    terminal_when_unresolved=True,
                    reserve_image_egress=reserve_image_egress,
                    deadline_monotonic=deadline_monotonic,
                )
                selected_proxy, source, terminal = resolved.proxy_url, resolved.source, resolved.terminal
                egress_key = resolved.egress_key
                egress_label = resolved.egress_label
                proxy_group_id = resolved.proxy_group_id
                proxy_node_id = resolved.proxy_node_id
                proxy_node_name = resolved.proxy_node_name
                image_concurrency_limit = resolved.image_concurrency_limit
                image_egress_reserved = resolved.image_egress_reserved
                image_egress_wait_ms = resolved.image_egress_wait_ms

        if not selected_proxy and not terminal and upstream and resource and runtime_enabled:
            resource_proxy = _clean(runtime.get("resource_proxy_url"))
            if resource_proxy:
                resolved = self._resolve_proxy_reference(
                    resource_proxy,
                    source="resource",
                    terminal_when_unresolved=True,
                    reserve_image_egress=reserve_image_egress,
                    deadline_monotonic=deadline_monotonic,
                )
                selected_proxy, source, terminal = resolved.proxy_url, resolved.source, resolved.terminal
                egress_key = resolved.egress_key
                egress_label = resolved.egress_label
                proxy_group_id = resolved.proxy_group_id
                proxy_node_id = resolved.proxy_node_id
                proxy_node_name = resolved.proxy_node_name
                image_concurrency_limit = resolved.image_concurrency_limit
                image_egress_reserved = resolved.image_egress_reserved
                image_egress_wait_ms = resolved.image_egress_wait_ms

        if not selected_proxy and not terminal:
            legacy_proxy = _clean(self._proxy_configuration().get("proxy"))
            if legacy_proxy:
                resolved = self._resolve_proxy_reference(
                    legacy_proxy,
                    source="default",
                    terminal_when_unresolved=False,
                    reserve_image_egress=reserve_image_egress,
                    deadline_monotonic=deadline_monotonic,
                )
                selected_proxy, source, terminal = resolved.proxy_url, resolved.source, resolved.terminal
                egress_key = resolved.egress_key
                egress_label = resolved.egress_label
                proxy_group_id = resolved.proxy_group_id
                proxy_node_id = resolved.proxy_node_id
                proxy_node_name = resolved.proxy_node_name
                image_concurrency_limit = resolved.image_concurrency_limit
                image_egress_reserved = resolved.image_egress_reserved
                image_egress_wait_ms = resolved.image_egress_wait_ms

        return ProxyRuntimeProfile(
            proxy_url=normalize_proxy_url(selected_proxy),
            proxy_source=source,
            egress_key=egress_key or _egress_key_for_proxy(selected_proxy),
            egress_label=egress_label or source,
            proxy_group_id=proxy_group_id,
            proxy_node_id=proxy_node_id,
            proxy_node_name=proxy_node_name,
            image_concurrency_limit=max(0, int(image_concurrency_limit or 0)),
            image_egress_reserved=bool(image_egress_reserved),
            image_egress_wait_ms=max(0, int(image_egress_wait_ms or 0)),
            resource=bool(resource),
            runtime_enabled=runtime_enabled,
            egress_mode="proxy" if selected_proxy else "direct",
            skip_ssl_verify=bool(runtime.get("skip_ssl_verify")),
            reset_session_status_codes=_status_codes_tuple(runtime.get("reset_session_status_codes")),
            clearance=clearance,
        )

    def get_fallback_proxy_reference(self) -> str:
        reference = _clean(self._proxy_configuration().get("fallback_proxy"))
        return "" if reference.lower() == "global" else reference

    def get_fallback_profile(
        self,
        *,
        resource: bool = False,
        upstream: bool = False,
        reserve_image_egress: bool = False,
        deadline_monotonic: float | None = None,
    ) -> ProxyRuntimeProfile | None:
        reference = self.get_fallback_proxy_reference()
        if not reference:
            return None
        profile = self.get_profile(
            account=None,
            proxy=reference,
            resource=resource,
            upstream=upstream,
            reserve_image_egress=reserve_image_egress,
            deadline_monotonic=deadline_monotonic,
        )
        source = str(profile.proxy_source or "direct").strip() or "direct"
        if source.startswith("explicit"):
            source = "fallback" + source[len("explicit"):]
        elif not source.startswith("fallback"):
            source = f"fallback_{source}"
        label = str(profile.egress_label or "").strip()
        if not label or label.startswith("explicit"):
            label = "fallback" if profile.proxy_url else source
        return replace(profile, proxy_source=source, egress_label=label)

    def build_session_kwargs(
        self,
        account: dict | None = None,
        proxy: str = "",
        resource: bool = False,
        upstream: bool = False,
        **session_kwargs,
    ) -> dict[str, object]:
        profile = self.get_profile(account=account, proxy=proxy, resource=resource, upstream=upstream)
        if profile.proxy_url:
            session_kwargs["proxy"] = profile.proxy_url
        if profile.skip_ssl_verify:
            session_kwargs["verify"] = False
        return session_kwargs

    @staticmethod
    def build_session_kwargs_from_profile(
        profile: ProxyRuntimeProfile,
        **session_kwargs,
    ) -> dict[str, object]:
        if profile.proxy_url:
            session_kwargs["proxy"] = profile.proxy_url
        if profile.skip_ssl_verify:
            session_kwargs["verify"] = False
        return session_kwargs

    def create_session(self, profile: ProxyRuntimeProfile, **session_kwargs) -> Session:
        """Build a curl session for ``profile``; proxy group nodes report their health."""
        kwargs = self.build_session_kwargs_from_profile(profile, **session_kwargs)
        if profile.proxy_url and profile.proxy_group_id and profile.proxy_node_id:
            return ProxyEgressSession(self, profile, **kwargs)
        return Session(**kwargs)

    def record_proxy_success(self, profile: ProxyRuntimeProfile, *, latency_ms: int | None = None) -> None:
        identity = _profile_node_identity(profile)
        if identity is not None:
            self._record_node_success(*identity, latency_ms=latency_ms)

    def record_proxy_failure(self, profile: ProxyRuntimeProfile, reason: str) -> None:
        identity = _profile_node_identity(profile)
        if identity is not None:
            self._record_node_failure(*identity, reason=reason)

    def record_proxy_node_test(
        self,
        group_id: object,
        node_id: object,
        url: object,
        *,
        ok: bool,
        latency_ms: int | None = None,
        error: object = None,
    ) -> None:
        """Apply an admin node test: a pass returns the node to rotation, a fail takes it out now."""
        group = _clean(group_id)
        node = _clean(node_id)
        normalized_url = normalize_proxy_url(_clean(url))
        if not group or not node or not normalized_url:
            return
        if ok:
            self._record_node_success(group, node, normalized_url, latency_ms=latency_ms)
        else:
            reason = _short_proxy_error(_clean(error) or "proxy test failed")
            self._record_node_failure(group, node, normalized_url, reason=f"test failed: {reason}", immediate=True)

    def bind_node_remover(self, remover: Callable[[str, str, str], bool]) -> None:
        """Bind the configuration owner that deletes a dead node: (group_id, node_id, url) -> deleted."""
        self._node_remover = remover

    def proxy_node_health(self, group_id: object, node_id: object, url: object) -> dict[str, object] | None:
        """Return the runtime health projection of a group node, or None when nothing is known."""
        now = time.time()
        with self._lock:
            health = self._node_health.get((_clean(group_id), _clean(node_id)))
            if health is None or health.url != normalize_proxy_url(_clean(url)):
                return None
            health = replace(health)
        failures = health.consecutive_failures
        if health.cooldown_until > now:
            minutes = max(1, int((health.cooldown_until - now + 59) // 60))
            return {
                "state": "unhealthy",
                "checked_at": _iso_timestamp(health.last_failure_at),
                "latency_ms": None,
                "error": (
                    f"Skipped for {minutes} more min after {failures} failed requests in a row "
                    f"(deleted if still failing {PROXY_NODE_DELETE_AFTER_SECONDS // 60} min after the first): "
                    f"{health.last_error}"
                ),
            }
        if failures > 0:
            prefix = (
                f"Back in rotation for a retry after {failures} failed requests"
                if failures >= PROXY_NODE_FAILURE_THRESHOLD
                else f"{failures} failed request{'s' if failures > 1 else ''} in a row"
            )
            return {
                "state": "unhealthy",
                "checked_at": _iso_timestamp(health.last_failure_at),
                "latency_ms": None,
                "error": f"{prefix}: {health.last_error}",
            }
        if health.last_success_at:
            return {
                "state": "healthy",
                "checked_at": _iso_timestamp(health.last_success_at),
                "latency_ms": health.latency_ms,
                "error": None,
            }
        return None

    def _node_health_entry(self, key: tuple[str, str], url: str) -> _ProxyNodeHealth:
        health = self._node_health.get(key)
        if health is None or health.url != url:
            health = _ProxyNodeHealth(url=url)
            self._node_health[key] = health
        return health

    def _record_node_success(
        self,
        group_id: str,
        node_id: str,
        url: str,
        *,
        latency_ms: int | None = None,
    ) -> None:
        with self._lock:
            health = self._node_health_entry((group_id, node_id), url)
            recovered_after = health.consecutive_failures
            health.consecutive_failures = 0
            health.cooldown_seconds = 0.0
            health.cooldown_until = 0.0
            health.failing_since = 0.0
            health.last_error = ""
            health.last_success_at = time.time()
            if latency_ms is not None and latency_ms > 0:
                health.latency_ms = int(latency_ms)
        if recovered_after >= PROXY_NODE_FAILURE_THRESHOLD:
            logger.info({
                "event": "proxy_node_recovered",
                "proxy_group_id": group_id,
                "proxy_node_id": node_id,
                "failed_requests": recovered_after,
            })

    def _record_node_failure(
        self,
        group_id: str,
        node_id: str,
        url: str,
        *,
        reason: str,
        immediate: bool = False,
    ) -> None:
        now = time.time()
        with self._lock:
            health = self._node_health_entry((group_id, node_id), url)
            if health.consecutive_failures == 0:
                health.failing_since = now
            health.consecutive_failures += 1
            if immediate:
                health.consecutive_failures = max(health.consecutive_failures, PROXY_NODE_FAILURE_THRESHOLD)
            health.last_error = reason
            health.last_failure_at = now
            if health.cooldown_until > now or health.consecutive_failures < PROXY_NODE_FAILURE_THRESHOLD:
                return
            health.cooldown_seconds = (
                min(PROXY_NODE_MAX_COOLDOWN_SECONDS, health.cooldown_seconds * 2)
                if health.cooldown_seconds
                else PROXY_NODE_COOLDOWN_SECONDS
            )
            health.cooldown_until = now + health.cooldown_seconds
            failures = health.consecutive_failures
            cooldown_seconds = int(health.cooldown_seconds)
            failing_for = now - health.failing_since
            delete = (
                self._node_remover is not None
                and not health.removing
                and failing_for >= PROXY_NODE_DELETE_AFTER_SECONDS
                and self._group_has_working_node_locked(group_id, node_id, since=health.failing_since)
            )
            if delete:
                health.removing = True
        logger.warning({
            "event": "proxy_node_cooldown",
            "proxy_group_id": group_id,
            "proxy_node_id": node_id,
            "failed_requests": failures,
            "cooldown_seconds": cooldown_seconds,
            "error": reason,
        })
        if delete:
            threading.Thread(
                target=self._remove_dead_node,
                args=(group_id, node_id, url, failures, int(failing_for), reason),
                name="proxy-node-remove",
                daemon=True,
            ).start()

    def _group_has_working_node_locked(self, group_id: str, node_id: str, *, since: float) -> bool:
        return any(
            key[0] == group_id
            and key[1] != node_id
            and other.consecutive_failures == 0
            and other.last_success_at > since
            for key, other in self._node_health.items()
        )

    def _remove_dead_node(
        self,
        group_id: str,
        node_id: str,
        url: str,
        failures: int,
        failing_for_seconds: int,
        reason: str,
    ) -> None:
        remover = self._node_remover
        removed = False
        error = ""
        try:
            removed = bool(remover and remover(group_id, node_id, url))
        except Exception as exc:
            error = _short_proxy_error(str(exc) or exc.__class__.__name__)
        with self._lock:
            health = self._node_health.get((group_id, node_id))
            if removed:
                if health is not None and health.url == url:
                    self._node_health.pop((group_id, node_id), None)
            elif health is not None:
                health.removing = False
        if removed:
            logger.warning({
                "event": "proxy_node_deleted",
                "proxy_group_id": group_id,
                "proxy_node_id": node_id,
                "failed_requests": failures,
                "failing_for_seconds": failing_for_seconds,
                "error": reason,
            })
        else:
            logger.warning({
                "event": "proxy_node_delete_skipped",
                "proxy_group_id": group_id,
                "proxy_node_id": node_id,
                "error": error or "node changed, missing, or last node of its group",
            })

    def build_headers(
        self,
        headers: Mapping[str, object] | None = None,
        target_url: str = "https://chatgpt.com",
        account: dict | None = None,
        proxy: str = "",
        resource: bool = False,
        upstream: bool = True,
    ) -> dict[str, object]:
        merged_headers: dict[str, object] = dict(headers or {})
        profile = self.get_profile(account=account, proxy=proxy, resource=resource, upstream=upstream)
        if not profile.clearance_enabled:
            return merged_headers

        target_host = _host_from_url(target_url)
        bundle = self._bundle_for_headers(profile, target_host)
        if bundle is None or not bundle.is_valid_for(target_host, profile.proxy_url):
            return merged_headers

        if bundle.user_agent and _find_header_key(merged_headers, "user-agent") is None:
            merged_headers["User-Agent"] = bundle.user_agent

        if bundle.cookies:
            cookie_key = _find_header_key(merged_headers, "cookie") or "Cookie"
            existing_cookie = str(merged_headers.get(cookie_key) or "")
            cookie_header = _merge_cookie_header(existing_cookie, bundle.cookies)
            if cookie_header:
                merged_headers[cookie_key] = cookie_header
        return merged_headers

    def refresh_clearance(
        self,
        target_url: str = "https://chatgpt.com",
        account: dict | None = None,
        proxy: str = "",
        resource: bool = False,
        force: bool = False,
        upstream: bool = True,
    ) -> ClearanceBundle | None:
        profile = self.get_profile(account=account, proxy=proxy, resource=resource, upstream=upstream)
        if not profile.clearance_enabled:
            return None

        target_host = _host_from_url(target_url)
        key = self._cache_key(profile.proxy_url, target_host)
        if profile.clearance_mode == "manual":
            bundle = self._build_manual_bundle(profile, target_host)
            if bundle is not None:
                self._set_cached_bundle(key, bundle)
            return bundle
        if profile.clearance_mode != "flaresolverr":
            return None

        cached_before = self._get_cached_bundle(key)
        if cached_before is not None and not force and cached_before.is_valid_for(target_host, profile.proxy_url):
            return cached_before

        lock = self._get_flight_lock(key)
        if not lock.acquire(blocking=False):
            with lock:
                pass
            return self._get_cached_bundle(key) or cached_before

        try:
            cached_now = self._get_cached_bundle(key)
            if cached_now is not None and not force and cached_now.is_valid_for(target_host, profile.proxy_url):
                return cached_now

            flaresolverr_url = str(profile.clearance.get("flaresolverr_url") or "").strip()
            provider = self._get_provider(flaresolverr_url)
            new_bundle = provider.get_clearance(target_url, proxy_url=profile.proxy_url, timeout_sec=profile.timeout_sec)
            if new_bundle is not None:
                expires_at = time.time() + profile.refresh_interval if profile.refresh_interval else None
                if (
                    not new_bundle.target_host
                    or normalize_proxy_url(new_bundle.proxy_url) != normalize_proxy_url(profile.proxy_url)
                    or new_bundle.expires_at != expires_at
                ):
                    new_bundle = replace(
                        new_bundle,
                        target_host=new_bundle.target_host or target_host,
                        proxy_url=profile.proxy_url,
                        expires_at=expires_at,
                    )
                self._set_cached_bundle(key, new_bundle)
                return new_bundle
            return cached_now or cached_before
        finally:
            lock.release()

    def invalidate_clearance(
        self,
        target_url: str = "https://chatgpt.com",
        account: dict | None = None,
        proxy: str = "",
        resource: bool = False,
        upstream: bool = True,
    ) -> None:
        profile = self.get_profile(account=account, proxy=proxy, resource=resource, upstream=upstream)
        target_host = _host_from_url(target_url)
        key = self._cache_key(profile.proxy_url, target_host)
        with self._lock:
            self._clearance_cache.pop(key, None)

    def get_runtime_status(self) -> dict[str, object]:
        profile = self.get_profile(upstream=True)
        with self._lock:
            cached_hosts = [host for _proxy, host in self._clearance_cache]
            cached_count = len(self._clearance_cache)
        return {
            "enabled": profile.runtime_enabled,
            "egress_mode": profile.egress_mode,
            "proxy_source": profile.proxy_source,
            "egress_key": profile.egress_key,
            "egress_label": profile.egress_label,
            "image_concurrency_limit": profile.image_concurrency_limit,
            "has_proxy": bool(profile.proxy_url),
            "skip_ssl_verify": profile.skip_ssl_verify,
            "clearance_enabled": profile.clearance_enabled,
            "clearance_mode": profile.clearance_mode,
            "has_clearance_bundle": cached_count > 0,
            "cached_clearance_hosts": sorted(set(cached_hosts)),
        }

    def should_skip_ssl_verify(self) -> bool:
        return bool(self._get_runtime_settings().get("skip_ssl_verify"))

    def acquire_image_egress(
        self,
        profile: ProxyRuntimeProfile,
        *,
        deadline_monotonic: float | None = None,
    ) -> int:
        if (
            deadline_monotonic is not None
            and deadline_monotonic > 0
            and time.monotonic() >= deadline_monotonic
        ):
            raise ImageEgressDeadlineError(
                "image request deadline exceeded before egress acquisition"
            )
        if bool(getattr(profile, "image_egress_reserved", False)):
            return max(0, int(getattr(profile, "image_egress_wait_ms", 0) or 0))
        limit = max(0, int(getattr(profile, "image_concurrency_limit", 0) or 0))
        if limit <= 0:
            return 0
        key = _clean(getattr(profile, "egress_key", "")) or _egress_key_for_proxy(profile.proxy_url)
        started = time.perf_counter()
        with self._egress_condition:
            while int(self._egress_inflight.get(key, 0)) >= limit:
                remaining = (
                    deadline_monotonic - time.monotonic()
                    if deadline_monotonic is not None and deadline_monotonic > 0
                    else None
                )
                if remaining is not None and remaining <= 0:
                    raise ImageEgressDeadlineError(
                        "image request deadline exceeded while waiting for egress capacity"
                    )
                self._egress_condition.wait(
                    timeout=min(1.0, remaining) if remaining is not None else 1.0
                )
            self._egress_inflight[key] = int(self._egress_inflight.get(key, 0)) + 1
        return int((time.perf_counter() - started) * 1000)

    def release_image_egress(self, profile: ProxyRuntimeProfile) -> None:
        limit = max(0, int(getattr(profile, "image_concurrency_limit", 0) or 0))
        if limit <= 0:
            return
        key = _clean(getattr(profile, "egress_key", "")) or _egress_key_for_proxy(profile.proxy_url)
        with self._egress_condition:
            current = int(self._egress_inflight.get(key, 0))
            if current <= 1:
                self._egress_inflight.pop(key, None)
            else:
                self._egress_inflight[key] = current - 1
            self._egress_condition.notify_all()

    def _get_runtime_settings(self) -> dict[str, object]:
        try:
            runtime = self._config.get_proxy_runtime_settings()
        except AttributeError:
            runtime = {}
        return runtime if isinstance(runtime, dict) else {}

    def _config_dict_list(self, key: str) -> list[dict]:
        data = getattr(self._config, "data", None)
        if not isinstance(data, dict):
            try:
                data = self._config.get()
            except AttributeError:
                data = {}
        raw = data.get(key) if isinstance(data, dict) else None
        if not isinstance(raw, list):
            return []
        return [dict(item) for item in raw if isinstance(item, dict)]

    def _proxy_configuration(self) -> dict[str, object]:
        try:
            value = self._proxy_repository.get()
        except AttributeError:
            value = getattr(self._proxy_repository, "data", None)
        return dict(value) if isinstance(value, dict) else {}

    def _proxy_dict_list(self, key: str) -> list[dict]:
        raw = self._proxy_configuration().get(key)
        if not isinstance(raw, list):
            return []
        return [dict(item) for item in raw if isinstance(item, dict)]

    def _account_group_proxy_reference(self, account: dict | None) -> str:
        if not isinstance(account, dict):
            return ""
        group_id = _clean(account.get("group_id"))
        if not group_id:
            return ""
        for group in self._config_dict_list("account_groups"):
            if _clean(group.get("id")) != group_id or group.get("enabled") is False:
                continue
            proxy = _clean(group.get("proxy"))
            if proxy:
                return proxy
            proxy_group_id = _clean(group.get("proxy_group_id"))
            return f"group:{proxy_group_id}" if proxy_group_id else ""
        return ""

    def _resolve_proxy_reference(
        self,
        value: object,
        *,
        source: str,
        terminal_when_unresolved: bool,
        reserve_image_egress: bool = False,
        deadline_monotonic: float | None = None,
    ) -> ResolvedProxyReference:
        raw = _clean(value)
        lower = raw.lower()
        if not raw or lower == "global":
            return ResolvedProxyReference(source=source)
        if lower == "direct":
            return ResolvedProxyReference(source=f"{source}_direct", terminal=True)
        if lower.startswith("profile:"):
            proxy = self._resolve_proxy_profile(raw.split(":", 1)[1])
            return ResolvedProxyReference(
                proxy_url=proxy,
                source=f"{source}_profile",
                terminal=bool(proxy) or terminal_when_unresolved,
                egress_key=_egress_key_for_proxy(proxy),
                egress_label=f"{source}_profile",
            )
        if lower.startswith("group:"):
            group_id = _clean(raw.split(":", 1)[1])
            selection = self._resolve_proxy_group(
                group_id,
                reserve_image_egress=reserve_image_egress,
                deadline_monotonic=deadline_monotonic,
            )
            if not selection.proxy_url:
                raise ProxyReferenceUnavailableError(
                    f"proxy group is unavailable: {group_id or '(missing id)'}"
                )
            return ResolvedProxyReference(
                proxy_url=selection.proxy_url,
                source=f"{source}_group",
                terminal=bool(selection.proxy_url) or terminal_when_unresolved,
                egress_key=selection.egress_key,
                egress_label=selection.egress_label,
                proxy_group_id=selection.group_id,
                proxy_node_id=selection.node_id,
                proxy_node_name=selection.node_name,
                image_concurrency_limit=selection.image_concurrency_limit,
                image_egress_reserved=selection.image_egress_reserved,
                image_egress_wait_ms=selection.image_egress_wait_ms,
            )
        return ResolvedProxyReference(
            proxy_url=raw,
            source=source,
            terminal=True,
            egress_key=_egress_key_for_proxy(raw),
            egress_label=source,
        )

    def _resolve_proxy_profile(self, profile_id: object) -> str:
        normalized = _clean(profile_id)
        if not normalized:
            return ""
        for profile in self._proxy_dict_list("proxy_profiles"):
            if _clean(profile.get("id")) == normalized and profile.get("enabled", True):
                return _clean(profile.get("proxy"))
        return ""

    def _resolve_proxy_group(
        self,
        group_id: object,
        *,
        reserve_image_egress: bool = False,
        deadline_monotonic: float | None = None,
    ) -> ProxyGroupSelection:
        normalized = _clean(group_id)
        if not normalized:
            return ProxyGroupSelection()
        for group in self._proxy_dict_list("proxy_groups"):
            if _clean(group.get("id")) != normalized or group.get("enabled") is False:
                continue
            nodes = [
                node for node in group.get("nodes", [])
                if isinstance(node, dict)
                and node.get("enabled", True)
                and _clean(node.get("url"))
            ]
            if not nodes:
                return ProxyGroupSelection()
            started = time.perf_counter()
            all_nodes = list(enumerate(nodes))
            with self._egress_condition:
                while True:
                    remaining = (
                        deadline_monotonic - time.monotonic()
                        if deadline_monotonic is not None and deadline_monotonic > 0
                        else None
                    )
                    if remaining is not None and remaining <= 0:
                        raise ImageEgressDeadlineError(
                            "image request deadline exceeded while selecting proxy group capacity"
                        )
                    now = time.time()
                    # Skip nodes cooling down after repeated failures; when every
                    # node is failing, keep using all of them rather than none.
                    indexed_nodes = [
                        (node_index, node)
                        for node_index, node in all_nodes
                        if not self._proxy_node_cooling(normalized, node, node_index, now)
                    ] or all_nodes
                    available_nodes = [
                        (node_index, node)
                        for node_index, node in indexed_nodes
                        if self._proxy_node_has_image_capacity(normalized, node, node_index)
                    ]
                    if available_nodes:
                        selected_index, selected = random.choice(available_nodes)
                        selection = _proxy_group_selection(normalized, selected, selected_index)
                        if reserve_image_egress and selection.image_concurrency_limit > 0:
                            self._egress_inflight[selection.egress_key] = int(
                                self._egress_inflight.get(selection.egress_key, 0)
                            ) + 1
                            selection = replace(
                                selection,
                                image_egress_reserved=True,
                                image_egress_wait_ms=int((time.perf_counter() - started) * 1000),
                            )
                        return selection
                    if not reserve_image_egress:
                        selected_index, selected = min(
                            indexed_nodes,
                            key=lambda item: self._proxy_node_load_score(normalized, item[1], item[0]),
                        )
                        return _proxy_group_selection(normalized, selected, selected_index)
                    self._egress_condition.wait(
                        timeout=min(1.0, remaining) if remaining is not None else 1.0
                    )
        return ProxyGroupSelection()

    def _proxy_node_cooling(self, group_id: str, node: Mapping[str, object], index: int, now: float) -> bool:
        health = self._node_health.get((group_id, _proxy_node_id(node, index)))
        return (
            health is not None
            and health.url == normalize_proxy_url(_clean(node.get("url")))
            and health.cooldown_until > now
        )

    def _proxy_node_has_image_capacity(self, group_id: str, node: Mapping[str, object], index: int) -> bool:
        limit = proxy_node_image_concurrency_limit(node)
        if limit <= 0:
            return True
        key = _proxy_group_node_key(group_id, node, index)
        return int(self._egress_inflight.get(key, 0)) < limit

    def _proxy_node_load_score(self, group_id: str, node: Mapping[str, object], index: int) -> tuple[float, int]:
        key = _proxy_group_node_key(group_id, node, index)
        current = int(self._egress_inflight.get(key, 0))
        limit = proxy_node_image_concurrency_limit(node)
        if limit <= 0:
            return 0.0, current
        return current / max(1, limit), current

    def _bundle_for_headers(self, profile: ProxyRuntimeProfile, target_host: str) -> ClearanceBundle | None:
        key = self._cache_key(profile.proxy_url, target_host)
        if profile.clearance_mode == "manual":
            bundle = self._build_manual_bundle(profile, target_host)
            if bundle is not None:
                self._set_cached_bundle(key, bundle)
            return bundle
        if profile.clearance_mode == "flaresolverr":
            return self._get_cached_bundle(key)
        return None

    def _build_manual_bundle(self, profile: ProxyRuntimeProfile, target_host: str) -> ClearanceBundle | None:
        cookies = _parse_cookie_header(str(profile.clearance.get("cf_cookies") or ""))
        cf_clearance = str(profile.clearance.get("cf_clearance") or "").strip()
        if cf_clearance and "cf_clearance" not in cookies:
            cookies["cf_clearance"] = cf_clearance
        user_agent = str(profile.clearance.get("user_agent") or "").strip()
        if not cookies and not user_agent:
            return None

        now = time.time()
        expires_at = now + profile.refresh_interval if profile.refresh_interval else None
        return ClearanceBundle(
            target_host=target_host,
            proxy_url=profile.proxy_url,
            cookies=cookies,
            user_agent=user_agent,
            created_at=now,
            expires_at=expires_at,
        )

    def _get_provider(self, flaresolverr_url: str) -> FlareSolverrClearanceProvider:
        url = str(flaresolverr_url or "").strip().rstrip("/")
        with self._lock:
            provider = self._provider_cache.get(url)
            if provider is None:
                provider = self._clearance_provider_factory(url)
                self._provider_cache[url] = provider
            return provider

    def _get_flight_lock(self, key: tuple[str, str]) -> threading.Lock:
        with self._lock:
            lock = self._flight_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._flight_locks[key] = lock
            return lock

    def _get_cached_bundle(self, key: tuple[str, str]) -> ClearanceBundle | None:
        with self._lock:
            return self._clearance_cache.get(key)

    def _set_cached_bundle(self, key: tuple[str, str], bundle: ClearanceBundle) -> None:
        with self._lock:
            self._clearance_cache[key] = bundle

    @staticmethod
    def _cache_key(proxy_url: str, target_host: str) -> tuple[str, str]:
        return (normalize_proxy_url(proxy_url), _normalize_host(target_host))


def _clean(value: object) -> str:
    return str(value or "").strip()


def _colon_proxy_to_url(url: str) -> str:
    parts = url.split(":", 3)
    if len(parts) == 4 and parts[1].isdigit():
        host, port, username, password = parts
        return f"http://{quote(username, safe='')}:{quote(password, safe='')}@{host}:{port}"
    if len(parts) == 2 and parts[1].isdigit():
        return f"http://{url}"
    return url


def _normalize_host(host: str) -> str:
    return str(host or "").strip().strip(".").lower()


def _host_from_url(url: str) -> str:
    candidate = str(url or "").strip()
    parsed = urlparse(candidate)
    if not parsed.hostname and candidate and "://" not in candidate:
        parsed = urlparse(f"https://{candidate}")
    return _normalize_host(parsed.hostname or "")


def _status_codes_tuple(value: object) -> tuple[int, ...]:
    source = value if isinstance(value, list) else [403]
    codes: list[int] = []
    for item in source:
        if isinstance(item, bool):
            continue
        try:
            code = int(item)
        except (OverflowError, TypeError, ValueError):
            continue
        if 100 <= code <= 599 and code not in codes:
            codes.append(code)
    return tuple(codes or [403])


def _egress_key_for_proxy(proxy_url: object) -> str:
    normalized = normalize_proxy_url(_clean(proxy_url))
    return f"proxy:{normalized}" if normalized else "direct"


def _proxy_node_id(node: Mapping[str, object], index: int) -> str:
    return _clean(node.get("id")) or _clean(node.get("name")) or f"node-{index + 1}"


def _proxy_group_node_key(group_id: str, node: Mapping[str, object], index: int) -> str:
    return f"group:{group_id}:{_proxy_node_id(node, index)}"


def proxy_node_image_concurrency_limit(
    node: Mapping[str, object],
    *,
    fallback: Mapping[str, object] | None = None,
) -> int:
    for source in (node, fallback):
        if source is None:
            continue
        for key in PROXY_NODE_IMAGE_CONCURRENCY_FIELDS:
            value = source.get(key)
            if value is None or value == "":
                continue
            try:
                return max(0, min(int(float(value)), MAX_PROXY_NODE_IMAGE_CONCURRENCY_LIMIT))
            except (OverflowError, TypeError, ValueError):
                return DEFAULT_PROXY_NODE_IMAGE_CONCURRENCY_LIMIT
    return DEFAULT_PROXY_NODE_IMAGE_CONCURRENCY_LIMIT


def _proxy_group_selection(group_id: str, node: Mapping[str, object], index: int) -> ProxyGroupSelection:
    node_id = _proxy_node_id(node, index)
    return ProxyGroupSelection(
        proxy_url=_clean(node.get("url")),
        group_id=group_id,
        node_id=node_id,
        node_name=_clean(node.get("name")) or node_id,
        image_concurrency_limit=proxy_node_image_concurrency_limit(node),
    )


def _coerce_timeout(value: object) -> float:
    try:
        timeout = float(value)
    except (OverflowError, TypeError, ValueError):
        timeout = 60.0
    return max(1.0, timeout)


def _is_valid_proxy_url(url: str) -> bool:
    parsed = urlparse(normalize_proxy_url(url))
    return parsed.scheme in {"http", "https", "socks5", "socks5h"} and bool(parsed.netloc)


def _domain_matches(host: str, domain: str) -> bool:
    normalized_host = _normalize_host(host)
    normalized_domain = _normalize_host(domain.lstrip("."))
    if not normalized_domain:
        return True
    return normalized_host == normalized_domain or normalized_host.endswith(f".{normalized_domain}")


def _filter_flaresolverr_cookies(raw_cookies: object, target_host: str) -> dict[str, str]:
    if not isinstance(raw_cookies, list):
        return {}

    filtered_cookies: dict[str, str] = {}
    for item in raw_cookies:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        value = str(item.get("value") or "")
        domain = str(item.get("domain") or "").strip()
        if not domain or _domain_matches(target_host, domain):
            filtered_cookies[name] = value
    return filtered_cookies


def _parse_cookie_header(header: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in str(header or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name:
            cookies[name.strip()] = value.strip()
    return cookies


def _cookies_to_header(cookies: Mapping[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in cookies.items() if name)


def _merge_cookie_header(existing_header: str, cookies: Mapping[str, str]) -> str:
    existing = str(existing_header or "").strip()
    existing_names = set(_parse_cookie_header(existing).keys())
    additions = [f"{name}={value}" for name, value in cookies.items() if name and name not in existing_names]
    if existing and additions:
        return existing.rstrip("; ") + "; " + "; ".join(additions)
    if existing:
        return existing
    return "; ".join(additions)


def _find_header_key(headers: Mapping[str, object], name: str) -> str | None:
    target = name.lower()
    for key in headers:
        if str(key).lower() == target:
            return str(key)
    return None


def _redact_url_credentials(text: str) -> str:
    return re.sub(
        r"((?:https?|socks5h?|socks)://)([^\s/@:]+):([^\s/@]+)@",
        r"\1[REDACTED]@",
        str(text or ""),
        flags=re.IGNORECASE,
    )


def _profile_node_identity(profile: ProxyRuntimeProfile) -> tuple[str, str, str] | None:
    group_id = _clean(getattr(profile, "proxy_group_id", ""))
    node_id = _clean(getattr(profile, "proxy_node_id", ""))
    url = normalize_proxy_url(_clean(getattr(profile, "proxy_url", "")))
    if not group_id or not node_id or not url:
        return None
    return group_id, node_id, url


def _short_proxy_error(text: str) -> str:
    message = _redact_url_credentials(text)
    message = message.split(" See https://curl.se/", 1)[0]
    message = message.replace("Failed to perform, ", "").strip()
    return message[:200]


def _curl_info_seconds(response: object, info: CurlInfo) -> float | None:
    infos = getattr(response, "infos", None)
    if not isinstance(infos, Mapping) or info not in infos:
        return None
    try:
        return float(infos.get(info) or 0)
    except (TypeError, ValueError):
        return None


def _connect_latency_ms(response: object) -> int | None:
    seconds = _curl_info_seconds(response, CurlInfo.APPCONNECT_TIME)
    if not seconds or seconds <= 0:
        return None
    return max(1, int(round(seconds * 1000)))


def proxy_egress_failure_reason(exc: BaseException) -> str:
    """Return a short reason when a curl error means the proxy node failed, else "".

    Errors after the request went out (read timeouts, dropped streams) belong to
    the upstream, not the proxy, and return "".
    """
    try:
        code = int(getattr(exc, "code", 0) or 0)
    except (TypeError, ValueError):
        return ""
    if code <= 0:
        return ""
    raw_message = str(exc) or exc.__class__.__name__
    if code in _PROXY_ALWAYS_FAILED_CURL_CODES or (
        code == CurlECode.RECV_ERROR and "CONNECT" in raw_message
    ):
        return _short_proxy_error(raw_message)
    if code not in _PROXY_CONNECT_PHASE_CURL_CODES:
        return ""
    pretransfer = _curl_info_seconds(getattr(exc, "response", None), CurlInfo.PRETRANSFER_TIME)
    if pretransfer is not None:
        return _short_proxy_error(raw_message) if pretransfer <= 0 else ""
    lowered = raw_message.lower()
    if any(marker in lowered for marker in _PROXY_CONNECT_FAILURE_MARKERS):
        return _short_proxy_error(raw_message)
    return ""


def proxy_challenge_reason(response: object) -> str:
    """Return a reason when the response is a Cloudflare challenge (the proxy IP is blocked)."""
    status = int(getattr(response, "status_code", 0) or 0)
    if status not in {403, 429, 503}:
        return ""
    headers = getattr(response, "headers", None)
    try:
        mitigated = _clean(headers.get("cf-mitigated") if headers is not None else "")
    except Exception:
        return ""
    if mitigated.lower() != "challenge":
        return ""
    return f"Cloudflare challenge (HTTP {status}), this proxy IP is blocked by chatgpt.com"


def proxy_node_failure_reason(exc: BaseException | None) -> str:
    """Return the proxy node failure recorded on ``exc`` or any exception it wraps."""
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        reason = getattr(current, PROXY_NODE_FAILURE_ATTR, "")
        if isinstance(reason, str) and reason:
            return reason
        current = current.__cause__ or current.__context__
    return ""


def _iso_timestamp(seconds: float) -> str | None:
    if not seconds:
        return None
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def test_proxy(url: str = "", *, timeout: float = 15.0) -> dict:
    candidate = normalize_proxy_url(_clean(url))
    proxy_source = "input"
    if not candidate:
        profile = proxy_settings.get_profile(upstream=True)
        candidate = profile.proxy_url
        proxy_source = profile.proxy_source
    result_base = {"proxy_source": proxy_source, "has_proxy": bool(candidate)}
    if not candidate:
        return {
            "ok": False,
            "status": 0,
            "latency_ms": 0,
            "error": "no active proxy configured",
            **result_base,
        }
    if not _is_valid_proxy_url(candidate):
        return {
            "ok": False,
            "status": 0,
            "latency_ms": 0,
            "error": "invalid proxy url",
            **result_base,
        }
    session = Session(impersonate="edge101", verify=not proxy_settings.should_skip_ssl_verify(), proxy=candidate)
    started = time.perf_counter()
    try:
        response = session.get(
            "https://chatgpt.com/api/auth/csrf",
            headers={"user-agent": "Mozilla/5.0 (chatgpt2api proxy test)"},
            timeout=timeout,
        )
        latency_ms = int((time.perf_counter() - started) * 1000)
        return {
            "ok": response.status_code < 500,
            "status": int(response.status_code),
            "latency_ms": latency_ms,
            "error": None if response.status_code < 500 else f"HTTP {response.status_code}",
            **result_base,
        }
    except Exception as exc:
        latency_ms = int((time.perf_counter() - started) * 1000)
        return {
            "ok": False,
            "status": 0,
            "latency_ms": latency_ms,
            "error": _redact_url_credentials(str(exc) or exc.__class__.__name__),
            **result_base,
        }
    finally:
        session.close()


def test_clearance(target_url: str = "https://chatgpt.com") -> dict:
    target_url = str(target_url or "https://chatgpt.com").strip() or "https://chatgpt.com"
    started = time.perf_counter()
    status = proxy_settings.get_runtime_status()
    if not status.get("clearance_enabled"):
        return {
            "ok": False,
            "status": "disabled",
            "latency_ms": 0,
            "has_cookies": False,
            "user_agent": "",
            "error": "clearance is disabled",
            "runtime": status,
        }
    try:
        bundle = proxy_settings.refresh_clearance(target_url=target_url, force=True, upstream=True)
    except Exception as exc:
        latency_ms = int((time.perf_counter() - started) * 1000)
        return {
            "ok": False,
            "status": "error",
            "latency_ms": latency_ms,
            "has_cookies": False,
            "user_agent": "",
            "error": _redact_url_credentials(str(exc) or exc.__class__.__name__),
            "runtime": proxy_settings.get_runtime_status(),
        }

    latency_ms = int((time.perf_counter() - started) * 1000)
    runtime = proxy_settings.get_runtime_status()
    if bundle is None:
        return {
            "ok": False,
            "status": "failed",
            "latency_ms": latency_ms,
            "has_cookies": False,
            "user_agent": "",
            "error": "clearance refresh returned no bundle",
            "runtime": runtime,
        }
    return {
        "ok": True,
        "status": "ok",
        "latency_ms": latency_ms,
        "has_cookies": bool(bundle.cookies),
        "user_agent": bundle.user_agent or "",
        "error": None,
        "runtime": runtime,
    }


proxy_settings = ProxySettingsStore()
