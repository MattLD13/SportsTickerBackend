"""Verify domain validation, fleet persistence fixes, and API hardening."""

from __future__ import annotations

import hashlib
import math

import pytest

from sports_ticker.api.rate_limit import SlidingWindowRateLimiter
from sports_ticker.bootstrap_v2 import create_backend_application
from sports_ticker.domain import (
    DisplaySettings,
    NewsEvent,
    SpotifyAccountNotFoundError,
)
from sports_ticker.fleet import SpotifyConnection, TickerRepository

pytestmark = pytest.mark.critical


def test_display_settings_rejects_non_finite_bool_and_out_of_range_numbers() -> None:
    """Enforce finite bounds on numeric display settings."""

    for field_name, invalid_values in (
        ("brightness", [math.nan, math.inf, -math.inf, -0.1, 100.1, True, False]),
        ("weather_lat", [math.nan, math.inf, -90.1, 90.1, True]),
        ("weather_lon", [math.nan, -math.inf, -180.1, 180.1, False]),
        ("live_delay_seconds", [math.nan, math.inf, -1.0, 180.1, True]),
        ("scroll_speed", [math.nan, math.inf, 0.0, -0.05, 10.1, False]),
    ):
        for bad in invalid_values:
            expected_type = TypeError if isinstance(bad, bool) else ValueError
            with pytest.raises(expected_type):
                DisplaySettings(**{field_name: bad})


def test_patch_rejects_pairing_and_device_and_hides_missing_ticker_oracle(tmp_path) -> None:
    """Reject pairing/device overwrites on PATCH and return 403 before 404 on bad tokens."""

    app = create_backend_application(tmp_path / "fleet.sqlite3", [], scheduler=None)
    try:
        client = app.test_client()
        reg = client.post(
            "/api/v2/devices/register",
            json={"device_id": "pi-patch", "name": "Pi"},
            headers={"X-Device-Token": "a" * 64},
        ).get_json()
        token = client.post(
            "/api/v2/pairings/exchange",
            json={"pairing_code": reg["pairing_code"]},
        ).get_json()["controller_token"]
        auth = {"Authorization": f"Bearer {token}"}

        for forbidden_key in ("pairing", "device"):
            res = client.patch(
                "/api/v2/tickers/pi-patch",
                headers=auth,
                json={forbidden_key: {"paired": False}},
            )
            assert res.status_code == 400
            assert res.get_json()["error"]["code"] == "invalid_request"

        bad_auth = {"Authorization": "Bearer wrong-token"}
        assert client.get("/api/v2/tickers/does-not-exist", headers=bad_auth).status_code == 403
        assert (
            client.patch(
                "/api/v2/tickers/does-not-exist",
                headers=bad_auth,
                json={"name": "Probe"},
            ).status_code
            == 403
        )
        assert client.delete("/api/v2/tickers/does-not-exist", headers=bad_auth).status_code == 403
    finally:
        app.extensions["sports_ticker.backend_application"].close()


def test_uncaught_internal_keyerror_returns_500_instead_of_404(tmp_path, monkeypatch) -> None:
    """Keep internal KeyError bugs as 500 server errors instead of fake 404 responses."""

    app = create_backend_application(tmp_path / "fleet.sqlite3", [], scheduler=None)
    app.config["PROPAGATE_EXCEPTIONS"] = False
    try:
        client = app.test_client()
        reg = client.post(
            "/api/v2/devices/register",
            json={"device_id": "pi-err", "name": "Pi"},
            headers={"X-Device-Token": "a" * 64},
        ).get_json()
        token = client.post(
            "/api/v2/pairings/exchange",
            json={"pairing_code": reg["pairing_code"]},
        ).get_json()["controller_token"]
        backend = app.extensions["sports_ticker.backend_application"]

        def boom(_ticker_id: str):
            raise KeyError("internal_bug_key")

        monkeypatch.setattr(backend, "schedule_document", boom)
        res = client.get(
            "/api/v2/tickers/pi-err/schedule",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert res.status_code == 500
    finally:
        app.extensions["sports_ticker.backend_application"].close()


def test_pairing_exchange_rejects_existing_group_wrong_secret_with_403(tmp_path) -> None:
    """Return 403 instead of crashing on IntegrityError when reusing a group with a wrong secret."""

    app = create_backend_application(tmp_path / "fleet.sqlite3", [], scheduler=None)
    try:
        client = app.test_client()
        first = client.post(
            "/api/v2/devices/register",
            json={"device_id": "pi-one", "name": "One"},
            headers={"X-Device-Token": "a" * 64},
        ).get_json()
        second = client.post(
            "/api/v2/devices/register",
            json={"device_id": "pi-two", "name": "Two"},
            headers={"X-Device-Token": "b" * 64},
        ).get_json()

        first_exchange = client.post(
            "/api/v2/pairings/exchange",
            json={"pairing_code": first["pairing_code"]},
        )
        assert first_exchange.status_code == 201
        group_id = first_exchange.get_json()["controller_group_id"]

        bad_second = client.post(
            "/api/v2/pairings/exchange",
            json={
                "pairing_code": second["pairing_code"],
                "controller_group_id": group_id,
                "controller_group_secret": "wrong-secret",
            },
        )
        assert bad_second.status_code == 403
        assert bad_second.get_json()["error"]["code"] == "forbidden"
    finally:
        app.extensions["sports_ticker.backend_application"].close()


def test_rate_limiter_clock_and_endpoint_429_headers(tmp_path) -> None:
    """Enforce sliding-window rate limits and failure lockouts with Retry-After headers."""

    now = [100.0]
    limiter = SlidingWindowRateLimiter(clock=lambda: now[0])
    assert limiter.allow("scope", "client", limit=2, window_seconds=10.0) == (True, 0)
    assert limiter.allow("scope", "client", limit=2, window_seconds=10.0) == (True, 0)
    allowed, retry = limiter.allow("scope", "client", limit=2, window_seconds=10.0)
    assert (allowed, retry) == (False, 10)
    now[0] += 10.1
    assert limiter.allow("scope", "client", limit=2, window_seconds=10.0) == (True, 0)

    app = create_backend_application(tmp_path / "fleet.sqlite3", [], scheduler=None)
    try:
        client = app.test_client()
        for _ in range(6):
            res = client.post(
                "/api/v2/pairings/exchange",
                json={"pairing_code": "000000"},
                headers={"X-Forwarded-For": "198.51.100.10"},
            )
            assert res.status_code == 400
        locked = client.post(
            "/api/v2/pairings/exchange",
            json={"pairing_code": "000000"},
            headers={"X-Forwarded-For": "198.51.100.10"},
        )
        assert locked.status_code == 429
        assert locked.get_json()["error"]["code"] == "rate_limited"
        assert int(locked.headers["Retry-After"]) >= 1

        for index in range(30):
            res = client.post(
                "/api/v2/devices/register",
                json={"device_id": f"reg-{index}", "name": "Reg"},
                headers={"X-Device-Token": "a" * 64, "X-Forwarded-For": "198.51.100.20"},
            )
            assert res.status_code == 201
        reg_limited = client.post(
            "/api/v2/devices/register",
            json={"device_id": "reg-31", "name": "Reg"},
            headers={"X-Device-Token": "a" * 64, "X-Forwarded-For": "198.51.100.20"},
        )
        assert reg_limited.status_code == 429
        assert int(reg_limited.headers["Retry-After"]) >= 1

        for _ in range(60):
            res = client.get(
                "/api/v2/catalog/stocks?q=",
                headers={"X-Forwarded-For": "198.51.100.30"},
            )
            assert res.status_code == 200
        stock_limited = client.get(
            "/api/v2/catalog/stocks?q=",
            headers={"X-Forwarded-For": "198.51.100.30"},
        )
        assert stock_limited.status_code == 429
        assert int(stock_limited.headers["Retry-After"]) >= 1
    finally:
        app.extensions["sports_ticker.backend_application"].close()


def test_repository_spotify_wal_reads_and_atomic_metadata(tmp_path) -> None:
    """Verify WAL mode, no-write reads, Spotify fixes, joined queries, and atomic metadata updates."""

    db_path = tmp_path / "fleet.sqlite3"
    with TickerRepository(db_path) as repo:
        journal = repo._connection.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(journal).lower() == "wal"

        tables = {
            row[0]
            for row in repo._connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "schedule_blocks" not in tables
        assert "schedule_conditions" not in tables

        repo.create_ticker("t-1", pairing={"paired": True, "controller_group_id": "grp-1"})
        repo.create_ticker("t-2", pairing={"paired": False})

        # Spotify get(None), priority update on conflict, and group priority error handling.
        conn_a = SpotifyConnection(
            ticker_id="t-1",
            spotify_account_id="acct-a",
            display_name="Acct A",
            scopes=("user-read-playback-state",),
            refresh_token_ciphertext="enc-a",
            priority=False,
            connected_at=10.0,
            updated_at=10.0,
        )
        repo.save_spotify_connection(conn_a)
        assert repo.get_spotify_connection("t-1", None) == conn_a
        repo.save_spotify_connection(
            SpotifyConnection(
                ticker_id="t-1",
                spotify_account_id="acct-a",
                display_name="Acct A",
                scopes=("user-read-playback-state",),
                refresh_token_ciphertext="enc-a",
                priority=True,
                connected_at=10.0,
                updated_at=20.0,
            )
        )
        assert repo.get_spotify_connection("t-1", "acct-a").priority is True

        repo.save_group_spotify_connection(
            "grp-1",
            SpotifyConnection(
                ticker_id="grp-1",
                spotify_account_id="grp-a",
                display_name="Group A",
                scopes=("user-read-playback-state",),
                refresh_token_ciphertext="enc-ga",
                priority=True,
                connected_at=10.0,
                updated_at=10.0,
            ),
        )
        with pytest.raises(SpotifyAccountNotFoundError):
            repo.set_group_spotify_priority("grp-1", "missing-acct")
        assert repo.get_group_spotify_connection("grp-1", "grp-a").priority is True

        # schedule_override_expires_at does not open write transactions on read hits.
        assert repo.schedule_override_expires_at("t-1", now=100.0) is None
        repo.set_schedule_override("t-1", True, expires_at=200.0, now=100.0)
        assert repo.schedule_override_expires_at("t-1", now=150.0) == 200.0
        assert repo.schedule_override_expires_at("t-1", now=200.0) is None

        # authorize_controller throttles last_used_at updates within 60 seconds.
        token_hash = hashlib.sha256(b"ctrl-token").hexdigest()
        repo._connection.execute(
            "INSERT INTO controller_sessions (token_hash, ticker_id, controller_group_id, created_at, last_used_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (token_hash, "t-1", "grp-1", 100.0, 100.0),
        )
        repo._connection.commit()
        assert repo.authorize_controller("t-1", token_hash, now=130.0) is True
        row = repo._connection.execute(
            "SELECT last_used_at FROM controller_sessions WHERE token_hash = ?",
            (token_hash,),
        ).fetchone()
        assert float(row["last_used_at"]) == 100.0
        assert repo.authorize_controller("t-1", token_hash, now=161.0) is True
        row = repo._connection.execute(
            "SELECT last_used_at FROM controller_sessions WHERE token_hash = ?",
            (token_hash,),
        ).fetchone()
        assert float(row["last_used_at"]) == 161.0

        # Joined list_tickers and read_pending_events return exact expected results.
        assert [t.ticker_id for t in repo.list_tickers()] == ["t-1", "t-2"]
        ev_all = NewsEvent(event_id="ev-all", payload={"headline": "All"}, created_at=10.0, expires_at=500.0)
        ev_t2 = NewsEvent(
            event_id="ev-t2",
            payload={"headline": "Two"},
            created_at=11.0,
            expires_at=500.0,
            target_ticker_ids=("t-2",),
        )
        repo.publish_event(ev_all)
        repo.publish_event(ev_t2)
        assert [e.event_id for e in repo.read_pending_events("t-1", now=20.0)] == ["ev-all"]
        assert [e.event_id for e in repo.read_pending_events("t-2", now=20.0)] == ["ev-all", "ev-t2"]
        repo.acknowledge_event("t-2", "ev-all", now=21.0)
        assert [e.event_id for e in repo.read_pending_events("t-2", now=22.0)] == ["ev-t2"]


def test_atomic_reboot_and_telemetry_preserve_both_plus_online_and_security_headers(tmp_path) -> None:
    """Preserve telemetry and pending commands together, expose online boolean, and set security headers."""

    now = [1000.0]
    app = create_backend_application(tmp_path / "fleet.sqlite3", [], scheduler=None, clock=lambda: now[0])
    backend = app.extensions["sports_ticker.backend_application"]
    try:
        client = app.test_client()
        reg = client.post(
            "/api/v2/devices/register",
            json={"device_id": "pi-online", "name": "Living Room"},
            headers={"X-Device-Token": "a" * 64},
        ).get_json()
        token = client.post(
            "/api/v2/pairings/exchange",
            json={"pairing_code": reg["pairing_code"]},
        ).get_json()["controller_token"]

        backend.request_reboot("pi-online")
        backend.heartbeat("pi-online", {"metadata": {"build": "sha-123"}})
        ticker = backend.get_ticker("pi-online")
        assert ticker.device.metadata["build"] == "sha-123"
        assert any(cmd["type"] == "reboot" for cmd in ticker.device.metadata["pending_commands"])

        res = client.get(
            "/api/v2/tickers/pi-online",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert res.status_code == 200
        assert res.headers["X-Content-Type-Options"] == "nosniff"
        assert res.headers["Referrer-Policy"] == "no-referrer"
        assert res.get_json()["online"] is True
    finally:
        backend.close()
