"""Temporary, in-memory sign-in throttling.

Two independent sliding windows limit sign-in attempts: one per account
(normalised e-mail, whether or not the account exists, so the response never
reveals which e-mails are registered) and one per trusted client IP.

Checking the limit and counting the attempt happen in ONE atomic step
(``acquire``): an attempt takes a slot in both windows before any password
hashing starts, so N simultaneous requests can never get more than the limit
past the gate. The slot stays counted when the password is wrong. It is handed
back (``release``) when the password is right, or when the request fails for an
infrastructure reason (for example a database error), so successful sign-ins
and server faults never consume the budget. When either window is full the
request is rejected with HTTP 429 and Retry-After before any hashing, and a
rejected request is not counted again. Nothing is ever locked permanently: the
block lifts as soon as enough old attempts leave the window.

Trade-offs and limitations of an in-memory limiter (accepted for this containment):
* In-flight attempts count. More simultaneous sign-ins for one account than the
  limit are rejected even if they would all have succeeded.
* A successful sign-in does not erase earlier failures; they age out of the window.
* State is per process and lost on restart or redeploy. With more than one
  instance each instance counts separately, so the effective limit is
  multiplied by the instance count. Do not scale out without a shared store.
* An attacker who can send attempts for the owner's e-mail can temporarily
  block that account (about one window). This is the price of not locking
  permanently and of throttling by account when client IPs are unreliable.
* Tracked keys are capped; a flood of distinct e-mails or IPs evicts the
  oldest entries, which can reset their counters.
* Per-IP throttling needs a trustworthy client IP. By default forwarded
  headers are ignored and non-public peers (loopback, private ranges, i.e.
  typically the platform proxy) are not used as an identity, so the IP limit
  is inactive rather than shared by every visitor. Set TRUSTED_PROXY_HOPS
  only after confirming how many proxies append to X-Forwarded-For, and read
  the interaction with Uvicorn's own proxy-header handling in
  resolve_client_ip's docstring.
"""

import hashlib
import ipaddress
import itertools
import math
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Callable

MAX_TRACKED_KEYS = 10_000


def account_key(email: str) -> str:
    normalised = (email or "").strip().lower()[:320]
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:32]


def _parse_ip(value: str | None):
    if not value:
        return None
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _ip_identity(address) -> str:
    if address.version == 6:
        # A single host commonly controls a whole /64; count them together.
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


def resolve_client_ip(
    peer_host: str | None,
    forwarded_for: str | None,
    trusted_hops: int,
) -> str | None:
    """Return a trustworthy client identity, or None when none is available.

    X-Forwarded-For is only consulted when trusted_hops > 0, and then only the
    entry appended by the Nth proxy from the right is used. Entries further
    left are client-controlled and are never trusted. A missing, short or
    malformed chain falls back to the socket peer.

    Interaction with Uvicorn (0.34.x, as pinned): Uvicorn runs its own proxy
    header handling by default (--proxy-headers is ON) and rewrites the ASGI
    client address from X-Forwarded-For when the connecting peer is listed in
    --forwarded-allow-ips (default "127.0.0.1", env FORWARDED_ALLOW_IPS). This
    function reads the raw header and the (possibly rewritten) peer:
    * Platform proxies such as Render's do not connect from 127.0.0.1, so
      Uvicorn leaves the peer alone (a private proxy address, which this
      function ignores) and TRUSTED_PROXY_HOPS decides whether the header is
      used.
    * Never set FORWARDED_ALLOW_IPS="*" (or --forwarded-allow-ips="*") on a
      service reachable by clients: Uvicorn would then trust a client-supplied
      address as the peer. Keep it at the default.
    * If hops is set higher than the real number of proxies, the entry picked
      is a proxy's address shared by many clients and the per-IP window becomes
      a shared bucket. Verify before setting it.
    """
    if trusted_hops > 0 and forwarded_for:
        parts = [part.strip() for part in forwarded_for.split(",") if part.strip()]
        if len(parts) >= trusted_hops:
            candidate = _parse_ip(parts[-trusted_hops])
            if candidate is not None:
                return _ip_identity(candidate)
    peer = _parse_ip(peer_host)
    if peer is None or not peer.is_global:
        return None
    return _ip_identity(peer)


@dataclass(frozen=True)
class Reservation:
    """A slot taken in the windows by one in-flight sign-in attempt."""

    account: str
    ip: str | None
    rid: int


class LoginThrottle:
    def __init__(
        self,
        *,
        max_failures_per_account: int,
        max_failures_per_ip: int,
        window_seconds: int,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = MAX_TRACKED_KEYS,
    ) -> None:
        self.max_account = max(1, max_failures_per_account)
        self.max_ip = max(1, max_failures_per_ip)
        self.window = max(1, window_seconds)
        self._clock = clock
        self._max_keys = max(1, max_keys)
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._accounts: OrderedDict[str, deque[tuple[float, int]]] = OrderedDict()
        self._ips: OrderedDict[str, deque[tuple[float, int]]] = OrderedDict()

    def _fresh(self, store, key: str, now: float):
        entries = store.get(key)
        if entries is None:
            return None
        cutoff = now - self.window
        while entries and entries[0][0] <= cutoff:
            entries.popleft()
        if not entries:
            del store[key]
            return None
        return entries

    def _retry_after(self, entries, limit: int, now: float) -> int:
        if entries is None or len(entries) < limit:
            return 0
        # The block lifts when enough old attempts leave the window for the
        # count to drop below the limit.
        release_at = entries[len(entries) - limit][0] + self.window
        return max(1, math.ceil(release_at - now))

    def _append(self, store, key: str, now: float, rid: int) -> None:
        entries = self._fresh(store, key, now)
        if entries is None:
            entries = deque()
            store[key] = entries
        entries.append((now, rid))
        store.move_to_end(key)
        while len(store) > self._max_keys:
            store.popitem(last=False)

    def acquire(self, account: str, ip: str | None) -> tuple[Reservation | None, int]:
        """Atomically check both windows and, if open, take a slot in each.

        Returns (reservation, 0) when the attempt may proceed, or (None, seconds)
        when it must be rejected. The single lock makes check-and-count one step,
        so concurrent callers can never exceed the limit.
        """
        now = self._clock()
        with self._lock:
            account_entries = self._fresh(self._accounts, account, now)
            wait = self._retry_after(account_entries, self.max_account, now)
            if ip is not None:
                ip_entries = self._fresh(self._ips, ip, now)
                wait = max(wait, self._retry_after(ip_entries, self.max_ip, now))
            if wait:
                return None, wait
            rid = next(self._ids)
            self._append(self._accounts, account, now, rid)
            if ip is not None:
                self._append(self._ips, ip, now, rid)
            return Reservation(account, ip, rid), 0

    def release(self, reservation: Reservation) -> None:
        """Hand a slot back (successful sign-in or infrastructure error).

        Removes only this attempt's own entries, so other attempts and earlier
        failures keep counting. Safe to call more than once.
        """
        with self._lock:
            for store, key in ((self._accounts, reservation.account), (self._ips, reservation.ip)):
                if key is None:
                    continue
                entries = store.get(key)
                if entries is None:
                    continue
                remaining = deque(item for item in entries if item[1] != reservation.rid)
                if remaining:
                    store[key] = remaining
                else:
                    del store[key]


_throttle: LoginThrottle | None = None
_throttle_lock = threading.Lock()


def get_login_throttle(settings) -> LoginThrottle:
    global _throttle
    with _throttle_lock:
        if _throttle is None:
            _throttle = LoginThrottle(
                max_failures_per_account=settings.login_max_failures_per_account,
                max_failures_per_ip=settings.login_max_failures_per_ip,
                window_seconds=settings.login_throttle_window_seconds,
            )
        return _throttle


def reset_login_throttle() -> None:
    global _throttle
    with _throttle_lock:
        _throttle = None
