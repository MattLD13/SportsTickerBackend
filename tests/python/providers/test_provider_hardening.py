"""Regression tests covering Phase 4 provider and worker hardening."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
import zlib

import pytest

from sports_ticker.domain import DisplaySettings
from sports_ticker.production import _provider_settings_key
from sports_ticker.providers import espn_fastcast
from sports_ticker.providers.catalog import EspnTeamCatalog
from sports_ticker.providers.contracts import ProviderHealth, ProviderResult
from sports_ticker.providers.flight_source import FlightRadarSource
from sports_ticker.providers.http import JsonHttpError, PooledJsonHttpClient
from sports_ticker.providers.news_transactions import NhlTradeTrackerSource
from sports_ticker.providers.racing_sockets import AlkamelSnapshot
from sports_ticker.providers.singleflight import SingleFlightCache
from sports_ticker.providers.stale_cache import SettingsResultCache
from sports_ticker.providers.stock_catalog import StockSymbolCatalog
from sports_ticker.providers.weather import HybridWeatherProvider


pytestmark = pytest.mark.critical


def test_racing_settings_key_includes_all_series() -> None:
    key_fn = _provider_settings_key("racing")
    baseline = key_fn(DisplaySettings())
    for series in ("f1", "indycar", "nascar", "wec", "imsa"):
        disabled = DisplaySettings(active_sports={series: False})
        assert key_fn(disabled) != baseline


def test_catalog_modes_includes_airports() -> None:
    catalog = EspnTeamCatalog({})
    try:
        modes = [entry["id"] for entry in catalog.modes()]
    finally:
        catalog.close()
    assert modes == ["sports", "stock", "music", "flights", "airports", "weather", "clock"]


def test_settings_result_cache_bounds_lru_entries() -> None:
    cache = SettingsResultCache(max_entries=2)
    s1 = DisplaySettings(weather_city="A")
    s2 = DisplaySettings(weather_city="B")
    s3 = DisplaySettings(weather_city="C")
    r1 = ProviderResult(health=ProviderHealth(healthy=True, provider="w"))
    r2 = ProviderResult(health=ProviderHealth(healthy=True, provider="w"))
    r3 = ProviderResult(health=ProviderHealth(healthy=True, provider="w"))

    cache.set(s1, r1)
    cache.set(s2, r2)
    assert cache.get(s1) is r1  # Refresh s1 as MRU.
    cache.set(s3, r3)
    assert cache.get(s2) is None
    assert cache.get(s1) is r1
    assert cache.get(s3) is r3


def test_singleflight_cache_evicts_expired_and_caps_entries() -> None:
    now = [0.0]
    cache: SingleFlightCache[str, str] = SingleFlightCache(ttl=10.0, clock=lambda: now[0], max_entries=2)
    assert cache.get("a", lambda: "va") == "va"
    assert cache.get("b", lambda: "vb") == "vb"
    assert cache.get("a", lambda: "va2") == "va"  # Promote "a" to MRU.
    assert cache.get("c", lambda: "vc") == "vc"  # Evict "b" LRU.
    assert cache.get("b", lambda: "vb2") == "vb2"

    now[0] = 50.0
    assert cache.get("x", lambda: "vx") == "vx"
    assert len(cache._values) <= 2


def test_pooled_http_client_caps_response_size_and_redacts_query_secrets() -> None:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/big"):
                body = b'{"data":"' + b"x" * 256 + b'"}'
                status = 200
            elif self.path.startswith("/fail"):
                body = b"denied"
                status = 503
            else:
                body = b'{"ok":true}'
                status = 200
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    worker.start()
    url = f"http://127.0.0.1:{server.server_port}"
    client = PooledJsonHttpClient(max_response_bytes=64)
    try:
        with pytest.raises(JsonHttpError) as big_err:
            client.get_json(f"{url}/big?token=supersecretvalue&symbol=AAPL", timeout=1)
        assert "supersecretvalue" not in str(big_err.value)
        assert "REDACTED" in str(big_err.value)

        with pytest.raises(JsonHttpError) as http_err:
            client.get_json(f"{url}/fail?api_key=anothersecret", timeout=1)
        assert "anothersecret" not in str(http_err.value)
        assert "REDACTED" in str(http_err.value)

        assert client.get_json(f"{url}/ok", timeout=1) == {"ok": True}
    finally:
        client.close()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def test_hybrid_weather_exposes_unhealthy_stale_result_on_double_outage() -> None:
    class FailingOnSecondPassClient:
        def __init__(self) -> None:
            self.fail = False

        def get_json(self, url: str, *, timeout: float):
            if self.fail:
                raise JsonHttpError("upstream unavailable")
            if "api.weather.gov" in url:
                raise JsonHttpError("outside US")
            if "air-quality-api.open-meteo.com" in url:
                return {"current": {"us_aqi": 25}}
            return {
                "utc_offset_seconds": 0,
                "current": {
                    "time": "2026-08-15T12:00",
                    "temperature_2m": 72.4,
                    "weather_code": 0,
                    "apparent_temperature": 72.0,
                    "wind_speed_10m": 5.0,
                    "relative_humidity_2m": 40,
                    "is_day": 1,
                    "cloud_cover": 10,
                },
                "hourly": {"time": [], "temperature_2m": []},
                "daily": {
                    "weather_code": [0],
                    "temperature_2m_max": [75.0],
                    "temperature_2m_min": [60.0],
                    "uv_index_max": [5.0],
                    "sunrise": ["2026-08-15T06:00"],
                    "sunset": ["2026-08-15T19:30"],
                    "precipitation_probability_max": [0],
                    "wind_speed_10m_max": [8.0],
                },
            }

    client = FailingOnSecondPassClient()
    provider = HybridWeatherProvider(client)
    settings = DisplaySettings(weather_city="London", weather_lat=51.5072, weather_lon=-0.1276)
    fresh = provider.fetch(settings)
    assert fresh.health.healthy is True
    assert len(fresh.content) == 1

    client.fail = True
    degraded = provider.fetch(settings)
    assert degraded.health.healthy is False
    assert degraded.health.error and degraded.health.error.startswith("stale:")
    assert degraded.content == fresh.content


def test_fastcast_rejects_untrusted_checkpoint_urls_and_zlib_bombs(monkeypatch) -> None:
    assert espn_fastcast._checkpoint_url({"edgeUrl": "http://127.0.0.1/latest.json"}, {}) is None
    assert espn_fastcast._checkpoint_url({"edgeUrl": "https://169.254.169.254/latest"}, {}) is None
    assert espn_fastcast._checkpoint_url({"edgeUrl": "https://evil.example.com/hook"}, {}) is None
    assert (
        espn_fastcast._checkpoint_url(
            {"edgeUrl": "https://fastcast.semfs.engsvc.go.com/checkpoint.json"},
            {},
        )
        == "https://fastcast.semfs.engsvc.go.com/checkpoint.json"
    )

    monkeypatch.setattr(espn_fastcast, "_MAX_INFLATED_BYTES", 64)
    bomb = base64.b64encode(zlib.compress(b"A" * 512)).decode("ascii")
    with pytest.raises(ValueError, match="size limit"):
        espn_fastcast._inflate_base64(bomb)


def test_trade_tracker_does_not_cache_transient_failures_or_hold_lock() -> None:
    started = Event()
    release = Event()
    now = [0.0]

    class BlockingClient:
        def __init__(self) -> None:
            self.calls = 0

        def get_text(self, url: str, *, timeout: float) -> str:
            self.calls += 1
            if self.calls == 1:
                started.set()
                assert release.wait(2)
                raise JsonHttpError("network down")
            return ""

    client = BlockingClient()
    source = NhlTradeTrackerSource(lambda league: {}, client, cache_seconds=300.0, clock=lambda: now[0])
    result: list[object] = []
    now_dt = datetime.now(timezone.utc)
    worker = Thread(target=lambda: result.append(source._records(now_dt)), daemon=True)
    worker.start()
    assert started.wait(2)
    acquired = source._lock.acquire(timeout=0.5)
    assert acquired is True
    source._lock.release()
    release.set()
    worker.join(timeout=2)
    assert result == [()]

    now[0] = 20.0  # Well before 300s cache TTL, past 15s failure backoff.
    source._records(now_dt)
    assert client.calls == 2


def test_stock_catalog_releases_lock_across_http(monkeypatch) -> None:
    monkeypatch.setenv("FINNHUB_API_KEY", "test-key")
    started = Event()
    release = Event()

    class BlockingClient:
        def get_json(self, url: str, *, timeout: float):
            started.set()
            assert release.wait(2)
            return {"result": [{"symbol": "AAPL", "description": "Apple Inc"}]}

    catalog = StockSymbolCatalog(BlockingClient())
    out: list[object] = []
    worker = Thread(target=lambda: out.append(catalog.search("AAPL")), daemon=True)
    worker.start()
    assert started.wait(2)
    acquired = catalog._lock.acquire(timeout=0.5)
    assert acquired is True
    catalog._lock.release()
    release.set()
    worker.join(timeout=2)
    assert out == [[{"symbol": "AAPL", "name": "Apple Inc"}]]


def test_alkamel_snapshot_closes_socket_if_connect_send_fails() -> None:
    class FailingSocket:
        def __init__(self) -> None:
            self.closed = False

        def send(self, payload: str) -> None:
            raise OSError("handshake send failed")

        def close(self) -> None:
            self.closed = True

    sock = FailingSocket()
    with pytest.raises(OSError, match="handshake"):
        AlkamelSnapshot(socket_factory=lambda *args, **kwargs: sock)
    assert sock.closed is True


def test_flight_radar_source_closes_owned_client() -> None:
    class OwnedApi:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    source = FlightRadarSource()
    owned = OwnedApi()
    with source._api_lock:
        source._api = owned
        source._owns_api = True
    source.close()
    assert owned.closed is True
