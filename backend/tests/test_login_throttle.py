import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.core.login_throttle import (
    LoginThrottle,
    account_key,
    reset_login_throttle,
    resolve_client_ip,
)
from app.core.security import hash_password
from app.db import Base, get_db
from app.main import app
from app.models import User


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make(clock, account=3, ip=5, window=100, max_keys=10_000):
    return LoginThrottle(
        max_failures_per_account=account,
        max_failures_per_ip=ip,
        window_seconds=window,
        clock=clock,
        max_keys=max_keys,
    )


# ---- limiter behaviour -------------------------------------------------

def take(t, account, ip=None):
    reservation, wait = t.acquire(account, ip)
    return reservation, wait


def test_account_blocks_after_limit_with_retry_after_and_lifts_after_window():
    clock = Clock()
    t = make(clock)
    acct = account_key("owner@example.com")
    for _ in range(3):
        reservation, wait = take(t, acct)
        assert reservation is not None and wait == 0
        clock.advance(10)
    blocked, wait = take(t, acct)
    assert blocked is None
    assert wait == 70  # oldest attempt at t=0 leaves the 100 s window at t=100; now t=30
    clock.advance(wait - 1)
    assert take(t, acct)[0] is None
    clock.advance(1)
    assert take(t, acct)[0] is not None  # temporary, never permanent


def test_rejected_attempts_are_not_counted_and_never_extend_the_block():
    clock = Clock()
    t = make(clock)
    acct = account_key("owner@example.com")
    for _ in range(3):
        take(t, acct)
    first_wait = take(t, acct)[1]
    for _ in range(50):
        assert take(t, acct)[0] is None
    clock.advance(first_wait)
    assert take(t, acct)[0] is not None


def test_accounts_are_throttled_independently():
    clock = Clock()
    t = make(clock)
    victim = account_key("a@example.com")
    other = account_key("b@example.com")
    for _ in range(3):
        take(t, victim)
    assert take(t, victim)[0] is None
    assert take(t, other)[0] is not None


def test_release_hands_back_only_its_own_slot():
    clock = Clock()
    t = make(clock, account=3, ip=3)
    acct = account_key("a@example.com")
    first, _ = take(t, acct, "198.51.100.5")   # stays counted (a wrong password)
    second, _ = take(t, acct, "198.51.100.5")
    third, _ = take(t, acct, "198.51.100.5")
    assert take(t, acct, "198.51.100.5")[0] is None   # full
    t.release(second)                                  # a successful sign-in
    assert take(t, acct, "198.51.100.5")[0] is not None  # exactly one slot came back
    assert take(t, acct, "198.51.100.5")[0] is None
    t.release(second)                                  # releasing twice is harmless
    assert take(t, acct, "198.51.100.5")[0] is None
    assert first is not None and third is not None


def test_ip_limit_is_independent_of_accounts():
    clock = Clock()
    t = make(clock, account=100, ip=5)
    for i in range(5):
        assert take(t, account_key(f"user{i}@example.com"), "198.51.100.5")[0] is not None
    assert take(t, account_key("fresh@example.com"), "198.51.100.5")[0] is None
    assert take(t, account_key("fresh@example.com"), "198.51.100.6")[0] is not None


def test_a_full_ip_window_does_not_consume_an_account_slot():
    clock = Clock()
    t = make(clock, account=3, ip=1)
    take(t, account_key("a@example.com"), "198.51.100.5")
    acct = account_key("b@example.com")
    assert take(t, acct, "198.51.100.5")[0] is None           # IP window full
    for host in ("198.51.100.9", "198.51.100.10", "198.51.100.11"):
        assert take(t, acct, host)[0] is not None             # account b still has all 3 slots


def test_no_ip_means_account_limit_only():
    clock = Clock()
    t = make(clock, account=100, ip=1)
    for i in range(10):
        assert take(t, account_key(f"user{i}@example.com"), None)[0] is not None


def test_tracked_keys_are_bounded():
    clock = Clock()
    t = make(clock, max_keys=50)
    for i in range(500):
        take(t, account_key(f"flood{i}@example.com"), f"198.51.100.{i % 250}")
    assert len(t._accounts) <= 50
    assert len(t._ips) <= 50


def test_account_key_normalises_and_does_not_store_the_address():
    assert account_key("Owner@Example.com ") == account_key("owner@example.com")
    assert "owner" not in account_key("owner@example.com")


# ---- concurrency regression ----------------------------------------------

def run_simultaneously(n, work):
    barrier = threading.Barrier(n)
    results = [None] * n

    def worker(i):
        barrier.wait()
        results[i] = work(i)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    return results


def test_simultaneous_attempts_never_exceed_the_account_limit():
    for _ in range(25):  # repeat: races are probabilistic
        t = LoginThrottle(max_failures_per_account=5, max_failures_per_ip=1000, window_seconds=900)
        acct = account_key("owner@example.com")
        results = run_simultaneously(24, lambda i: t.acquire(acct, None)[0])
        assert sum(r is not None for r in results) == 5


def test_simultaneous_attempts_never_exceed_the_ip_limit():
    for _ in range(25):
        t = LoginThrottle(max_failures_per_account=1000, max_failures_per_ip=4, window_seconds=900)
        results = run_simultaneously(
            24, lambda i: t.acquire(account_key(f"user{i}@example.com"), "198.51.100.7")[0]
        )
        assert sum(r is not None for r in results) == 4


def test_the_old_check_then_record_pattern_is_detectable_by_this_harness():
    """Negative control: proves the concurrency tests can actually see the race."""

    class NaiveGate:
        def __init__(self, limit):
            self.limit, self.failures, self.lock = limit, 0, threading.Lock()

        def check(self):
            with self.lock:
                return self.failures < self.limit

        def record_failure(self):
            with self.lock:
                self.failures += 1

    gate = NaiveGate(5)

    def attempt(_):
        if gate.check():
            time.sleep(0.02)          # the slow password hash
            gate.record_failure()
            return True
        return False

    assert sum(run_simultaneously(24, attempt)) > 5


# ---- client IP resolution ---------------------------------------------

def test_forwarded_headers_are_ignored_by_default():
    assert resolve_client_ip("8.8.8.8", "198.51.100.1", 0) == "8.8.8.8"


def test_non_public_peer_is_not_used_as_an_identity():
    for peer in ("127.0.0.1", "10.0.0.5", "192.168.1.9", "172.16.0.4", "::1", "testclient", None):
        assert resolve_client_ip(peer, None, 0) is None


def test_trusted_hops_use_the_entry_appended_by_the_proxy_not_client_controlled_ones():
    # The client forged the left entries; only the right-most was added by our proxy.
    assert resolve_client_ip("10.0.0.5", "1.1.1.1, 2.2.2.2, 203.0.113.9", 1) == "203.0.113.9"
    assert resolve_client_ip("10.0.0.5", "1.1.1.1, 203.0.113.9, 198.51.100.2", 2) == "203.0.113.9"


def test_short_or_malformed_forwarded_chain_falls_back_to_the_peer():
    assert resolve_client_ip("8.8.8.8", "198.51.100.1", 2) == "8.8.8.8"
    assert resolve_client_ip("8.8.8.8", "not-an-ip", 1) == "8.8.8.8"
    assert resolve_client_ip("10.0.0.5", "garbage", 1) is None


def test_ipv6_addresses_are_grouped_by_64_bit_prefix():
    a = resolve_client_ip("10.0.0.5", "2001:db8:1:2::1", 1)
    b = resolve_client_ip("10.0.0.5", "2001:db8:1:2:ffff::9", 1)
    c = resolve_client_ip("10.0.0.5", "2001:db8:1:3::1", 1)
    assert a == b != c


# ---- HTTP integration ---------------------------------------------------

PASSWORD = "Correct-horse-1!"


@pytest.fixture()
def client(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    db = factory()
    db.add(User(email="owner@example.com", password_hash=hash_password(PASSWORD)))
    db.commit()
    db.close()

    def override_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_db
    settings = get_settings()
    monkeypatch.setattr(settings, "login_throttle_enabled", True)
    monkeypatch.setattr(settings, "login_max_failures_per_account", 3)
    monkeypatch.setattr(settings, "login_max_failures_per_ip", 4)
    monkeypatch.setattr(settings, "login_throttle_window_seconds", 900)
    monkeypatch.setattr(settings, "trusted_proxy_hops", 0)
    reset_login_throttle()
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        reset_login_throttle()


def login(client, email="owner@example.com", password="wrong", headers=None):
    return client.post("/api/v1/auth/login", json={"email": email, "password": password}, headers=headers)


def test_failures_return_401_then_429_with_retry_after(client):
    assert [login(client).status_code for _ in range(3)] == [401, 401, 401]
    blocked = login(client)
    assert blocked.status_code == 429
    assert blocked.json() == {"detail": "Too many failed sign-in attempts. Try again later."}
    assert 1 <= int(blocked.headers["Retry-After"]) <= 900


def test_correct_password_is_also_rejected_while_blocked(client):
    for _ in range(3):
        login(client)
    assert login(client, password=PASSWORD).status_code == 429


def test_unknown_accounts_are_throttled_identically(client):
    for _ in range(3):
        login(client, email="nobody@example.com")
    blocked = login(client, email="nobody@example.com")
    real = [login(client) for _ in range(3)] and login(client)
    assert (blocked.status_code, blocked.json()) == (real.status_code, real.json())


def test_successful_login_neither_consumes_budget_nor_erases_earlier_failures(client):
    # limit is 3 per account: two failures, a success, then exactly one more failure fits.
    assert login(client).status_code == 401
    assert login(client).status_code == 401
    assert login(client, password=PASSWORD).status_code == 200   # slot handed back
    assert login(client).status_code == 401                      # third counted failure
    assert login(client).status_code == 429                      # earlier failures still count


def test_infrastructure_errors_do_not_consume_the_budget(client, monkeypatch):
    def broken(*_a, **_k):
        raise RuntimeError("simulated database or hashing fault")

    monkeypatch.setattr("app.routers.auth.verify_password", broken)
    faulty = TestClient(app, raise_server_exceptions=False)
    assert [login(faulty).status_code for _ in range(6)] == [500] * 6
    monkeypatch.undo()
    assert login(client, password=PASSWORD).status_code == 200   # never throttled by faults


def test_throttled_requests_skip_password_hashing(client, monkeypatch):
    for _ in range(3):
        login(client)

    def explode(*_a, **_k):
        raise AssertionError("password hashing must not run for a throttled request")

    monkeypatch.setattr("app.routers.auth.verify_password", explode)
    assert login(client, password=PASSWORD).status_code == 429


def test_other_accounts_are_not_affected_by_one_account_block(client):
    for _ in range(3):
        login(client)
    assert login(client, email="someone-else@example.com").status_code == 401


def test_ip_limit_uses_trusted_hop_and_ignores_forged_headers(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 1)
    reset_login_throttle()
    # Attacker rotates accounts and forges leading X-Forwarded-For entries,
    # but the proxy-appended right-most entry stays 203.0.113.9.
    for i in range(4):
        forged = {"X-Forwarded-For": f"9.9.9.{i}, 203.0.113.9"}
        assert login(client, email=f"user{i}@example.com", headers=forged).status_code == 401
    blocked = login(client, email="fresh@example.com", headers={"X-Forwarded-For": "8.8.8.8, 203.0.113.9"})
    assert blocked.status_code == 429
    other = login(client, email="fresh@example.com", headers={"X-Forwarded-For": "8.8.8.8, 203.0.113.77"})
    assert other.status_code == 401


def test_forwarded_header_is_ignored_when_no_proxy_is_trusted(client):
    # hops=0: the forged header must not create per-IP buckets or bypass anything.
    for i in range(6):
        response = login(client, email=f"user{i}@example.com", headers={"X-Forwarded-For": f"203.0.113.{i}"})
        assert response.status_code == 401  # TestClient peer is non-public => no IP limiter


def test_throttle_can_be_disabled(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "login_throttle_enabled", False)
    assert {login(client).status_code for _ in range(10)} == {401}


# ---- concurrent HTTP requests -------------------------------------------

@pytest.fixture()
def concurrent_env(tmp_path, monkeypatch):
    """File-backed SQLite so several request threads can use real connections."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'throttle.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as db:
        db.add(User(email="owner@example.com", password_hash=hash_password(PASSWORD)))
        db.commit()

    def override_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_db
    settings = get_settings()
    monkeypatch.setattr(settings, "login_throttle_enabled", True)
    monkeypatch.setattr(settings, "login_max_failures_per_account", 3)
    monkeypatch.setattr(settings, "login_max_failures_per_ip", 4)
    monkeypatch.setattr(settings, "login_throttle_window_seconds", 900)
    monkeypatch.setattr(settings, "trusted_proxy_hops", 0)
    reset_login_throttle()

    # Make every password check slow, like bcrypt under load, so that without an
    # atomic gate all simultaneous requests would pass the limit check first.
    def slow_wrong_password(*_a, **_k):
        time.sleep(0.08)
        return False

    monkeypatch.setattr("app.routers.auth.verify_password", slow_wrong_password)
    try:
        yield
    finally:
        app.dependency_overrides.clear()
        reset_login_throttle()
        engine.dispose()


def fire(n, make_request):
    barrier = threading.Barrier(n)

    def worker(i):
        client = TestClient(app)          # one client per thread
        barrier.wait()
        return make_request(client, i)

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(worker, range(n)))


def test_concurrent_wrong_passwords_never_exceed_the_account_limit(concurrent_env):
    for _ in range(3):
        reset_login_throttle()
        responses = fire(12, lambda c, i: login(c, password="wrong"))
        codes = sorted(r.status_code for r in responses)
        assert codes.count(401) == 3                 # the limit, not 12
        assert codes.count(429) == 9
        assert all(int(r.headers["Retry-After"]) >= 1 for r in responses if r.status_code == 429)


def test_concurrent_attempts_across_accounts_never_exceed_the_ip_limit(concurrent_env, monkeypatch):
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 1)
    reset_login_throttle()
    responses = fire(
        12,
        lambda c, i: login(
            c, email=f"user{i}@example.com", headers={"X-Forwarded-For": f"9.9.9.{i}, 198.51.100.50"}
        ),
    )
    codes = [r.status_code for r in responses]
    assert codes.count(401) == 4                     # the per-IP limit
    assert codes.count(429) == 8


def test_in_flight_attempts_count_toward_the_limit_documented_trade_off(concurrent_env, monkeypatch):
    # Even correct passwords: more simultaneous attempts than the limit are
    # rejected. Accepted trade-off of an atomic gate (see the module docstring).
    monkeypatch.setattr("app.routers.auth.verify_password", lambda *_a, **_k: (time.sleep(0.08), True)[1])
    codes = [r.status_code for r in fire(10, lambda c, i: login(c, password=PASSWORD))]
    assert codes.count(200) == 3 and codes.count(429) == 7
    assert login(TestClient(app), password=PASSWORD).status_code == 200   # slots were handed back
