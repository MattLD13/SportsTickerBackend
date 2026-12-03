"""Regression tests covering Phase 5 projection and dashboard hardening."""

from __future__ import annotations

from datetime import datetime, timezone
from threading import Event, Thread
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from sports_ticker.bootstrap_v2 import create_backend_application
from sports_ticker.dashboard_v2 import preview as preview_module
from sports_ticker.dashboard_v2 import routes as dashboard_routes
from sports_ticker.domain import ContentItem, DisplaySettings, TickerSnapshot
from sports_ticker.projections import project_data_v2
from sports_ticker.providers.contracts import ProviderHealth


pytestmark = pytest.mark.critical


def test_project_data_v2_redacts_secrets_in_health_errors() -> None:
    snapshot = TickerSnapshot(
        ticker_id="ticker-1",
        revision=1,
        observed_at=datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc),
        content=(ContentItem(id="clock", family="clock", kind="clock", data={"type": "clock"}),),
        alerts=(),
        news=(),
        effective_settings=DisplaySettings(),
    )

    projected = project_data_v2(
        snapshot,
        ProviderHealth(
            healthy=False,
            provider="stock",
            error="HTTP 503 for https://finnhub.io/api/v1/quote?symbol=AAPL&token=secret-123 Bearer abc.def",
        ),
        {"stale": True},
    )
    error_text = projected["health"]["error"]
    assert "secret-123" not in error_text
    assert "abc.def" not in error_text
    assert "[REDACTED]" in error_text

    mapped = project_data_v2(
        snapshot,
        {"provider": "weather", "healthy": False, "error": "https://example.com/v1?api_key=xyz"},
        {},
    )
    assert "xyz" not in mapped["health"]["error"]

    clean = project_data_v2(snapshot, ProviderHealth(healthy=True, provider="clock", error=None), {})
    assert clean["health"]["error"] is None


def test_demo_preview_routes_enforce_sliding_window_rate_limits(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(dashboard_routes, "time", lambda: 1792168467.0)
    monkeypatch.setattr(dashboard_routes, "_SAMPLE_STARTED", 1792168355.0)
    app = create_backend_application(tmp_path / "test.sqlite3", [], scheduler=None)
    client = app.test_client()
    try:
        segment = 1792168467 // 3
        for _ in range(20):
            ok = client.get(f"/api/v2/demo/animation.png?mode=music&segment={segment}")
            assert ok.status_code == 200
        limited_anim = client.get(f"/api/v2/demo/animation.png?mode=music&segment={segment}")
        assert limited_anim.status_code == 429
        assert int(limited_anim.headers["Retry-After"]) >= 1

        limiter = app.extensions["sports_ticker.rate_limiter"]
        for _ in range(300):
            allowed, _ = limiter.allow("demo_frame", "127.0.0.1", limit=300, window_seconds=60.0)
            assert allowed is True
        limited_frame = client.get("/api/v2/demo/frame.png?mode=clock")
        assert limited_frame.status_code == 429
        assert int(limited_frame.headers["Retry-After"]) >= 1
    finally:
        assets = app.extensions.get("sports_ticker.dashboard_preview_assets")
        if assets is not None:
            assets.close()
        app.extensions["sports_ticker.backend_application"].close()


def test_live_sports_content_uses_public_list_snapshots_api(tmp_path, monkeypatch) -> None:
    app = create_backend_application(tmp_path / "test.sqlite3", [], scheduler=None)
    application = app.extensions["sports_ticker.backend_application"]
    try:
        snapshot = TickerSnapshot(
            ticker_id="ticker-1",
            revision=1,
            observed_at=datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc),
            content=(
                ContentItem(
                    id="nfl:1",
                    family="sports",
                    kind="scoreboard",
                    data={
                        "type": "scoreboard",
                        "sport": "nfl",
                        "state": "in",
                        "away_abbr": "NYJ",
                        "home_abbr": "BUF",
                        "away_score": "14",
                        "home_score": "17",
                    },
                ),
            ),
            alerts=(),
            news=(),
            effective_settings=DisplaySettings(),
        )
        fake_store = SimpleNamespace(list_snapshots=lambda: (snapshot,))
        monkeypatch.setattr(application, "snapshot_store", fake_store)
        with app.test_request_context("/"):
            content = dashboard_routes._live_sports_content()
        assert "sports" in content
        assert len(content["sports"]) == 1
    finally:
        application.close()


def test_preview_renderer_does_not_block_cached_frame_during_animation_render(tmp_path, monkeypatch) -> None:
    from ticker_core.platform.assets import AssetCoordinator

    coordinator = AssetCoordinator(tmp_path / "assets")
    assets = SimpleNamespace(
        revision=1,
        image=coordinator.image,
        coordinator=coordinator,
    )
    renderer = preview_module.PreviewRenderer(assets)
    try:
        start = datetime.fromtimestamp(1792168467, ZoneInfo("America/New_York"))
        clock_game = preview_module.layout_case("MD20")["game"]
        cached = renderer.render([clock_game], "clock", "pinned", start)
        assert cached

        weather_game = preview_module.layout_case("MD04")["game"]
        started = Event()
        release = Event()

        class SlowWeatherRenderer:
            def __init__(self, fonts) -> None:
                self._inner = None

            def detailed(self, context, game):
                started.set()
                assert release.wait(2)
                from PIL import Image

                return Image.new("RGB", (384, 32), (0, 0, 0))

        import ticker_core.features.weather as weather_mod

        monkeypatch.setattr(weather_mod, "WeatherRenderer", SlowWeatherRenderer)
        anim_out: list[bytes] = []
        worker = Thread(target=lambda: anim_out.append(renderer.animation([weather_game], "weather", start)), daemon=True)
        worker.start()
        assert started.wait(2)

        hit = renderer.render([clock_game], "clock", "pinned", start)
        assert hit == cached
        release.set()
        worker.join(timeout=3)
        assert len(anim_out) == 1 and len(anim_out[0]) > 0
        assert renderer.animation([weather_game], "weather", start) == anim_out[0]
    finally:
        renderer.close()
        coordinator.close()
