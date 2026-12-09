"""Verify the throwback display style from the V2 payload to complete Six frames."""

from __future__ import annotations

from datetime import datetime, timezone
import pickle

import pytest
from PIL import Image

from ticker_core.app.frame_builder import FrameBuilder
from ticker_core.bootstrap import create_default_content_catalog, create_default_frame_builder
from ticker_core.context import RenderContext
from ticker_core.features.throwback import THROWBACK_FAMILIES
from ticker_core.features.throwback.overlays import page_travel
from ticker_core.protocol import PayloadValidationError, TickerResponse
from ticker_core.rendering import ContentScene
from ticker_core.rendering.catalog import UnknownContentRendererError
from ticker_core.rendering.style import BACKGROUND, FINALS_RULE, INACTIVE, scene_divider_colors
from ticker_core.runtime import FrameDecision, FrameKind, TickerRuntime

pytestmark = pytest.mark.critical
NOW = datetime(2026, 12, 9, 20, 41, 7, tzinfo=timezone.utc)


class NoAssets:
    """Provide no prepared images, so renderers use their text fallbacks."""

    def image(self, url, processor, size):
        del url, processor, size
        return None


def _payload(style: str, mode: str = "sports", **content) -> dict:
    return {
        "api_version": "v2",
        "snapshot": {"ticker_id": "six", "revision": 1, "observed_at": NOW.isoformat(), "stale": False},
        "settings": {"mode": mode, "brightness": 100, "scroll_speed": 0.03, "display_style": style,
                     "live_delay_mode": True, "live_delay_seconds": 15.0},
        "content": content,
        "events": {"alerts": [], "news": []},
    }


def _game(identifier: str, **data) -> dict:
    values = {"sport": "nfl", "state": "in", "status": "Q3 08:12", "away_abbr": "DAL", "home_abbr": "NYG",
              "away_score": "17", "home_score": "14", "situation": {"activeTeam": "DAL", "downDist": "3RD & 4", "isRedZone": True}}
    values.update(data)
    return {"id": identifier, "family": "sports", "kind": "scoreboard", "is_shown": True, "data": values}


SCENES = {
    "scoreboard": {"type": "scoreboard", "sport": "nfl", "state": "in", "status": "Q3", "away_abbr": "DAL",
                   "home_abbr": "NYG", "away_score": 7, "home_score": 3, "situation": {"activeTeam": "NYG"}},
    "racing": {"type": "racing", "sport": "nascar", "racing_display": {"race_name": "Phoenix", "signals": [{"code": "GREEN"}],
               "rows": [{"position": 1, "car": "45", "name": "RED", "compact_metric": "LDR"}]}},
    "golf": {"type": "golf", "sport": "golf", "golf": {"event_name": "Open", "players": [{"pos": "1", "name": "A Golfer", "total": -4}]}},
    "weather": {"type": "weather", "sport": "weather", "home_abbr": "41", "away_abbr": "Boston",
                "situation": {"icon": "rain", "stats": {"uv": 2}, "forecast": [{"high": 44, "low": 35}, {"icon": "sun", "high": 40, "low": 30}]}},
    "music": {"type": "music", "sport": "music", "name": "Song", "artist": "Band", "is_playing": True, "progress": 10, "duration": 200},
    "flight": {"type": "flight_visitor", "sport": "flight", "id": "UA123", "route": "EWR > LAX", "alt": 36000, "progress": 40},
    "stock": {"type": "stock_ticker", "sport": "stock", "home_abbr": "AAPL", "home_score": "241.38", "away_score": "-1.20%"},
    "leaderboard": {"type": "leaderboard", "sport": "f1", "tourney_name": "Monaco", "leaders": [{"name": "VER", "score": "LEADER"}]},
    "clock": {"type": "clock", "sport": "clock"},
    "empty": {"no_games": True},
}


@pytest.mark.parametrize("family", sorted(SCENES))
def test_every_content_family_draws_a_throwback_scene(family):
    catalog = create_default_content_catalog(NoAssets())
    item = {**SCENES[family], "display_style": "throwback"}
    image = catalog.render(RenderContext(NOW), ContentScene(item, "sports")).image
    modern = catalog.render(RenderContext(NOW), ContentScene(SCENES[family], "sports")).image
    assert image.mode == "RGB" and image.height == 32
    assert image.getbbox() is not None
    assert image.tobytes() != modern.tobytes()
    if family in {"scoreboard", "racing", "golf", "stock", "leaderboard"}:
        assert image.width == 64
    else:
        assert image.width == 384


def test_the_catalog_has_no_hidden_style_fallback():
    catalog = create_default_content_catalog(NoAssets())
    assert set(THROWBACK_FAMILIES) >= {"clock", "scoreboard", "racing", "golf", "weather", "music", "flight", "stock", "empty"}
    with pytest.raises(UnknownContentRendererError):
        catalog.render(RenderContext(NOW), ContentScene({**SCENES["clock"], "display_style": "neon"}, "clock"))


def test_the_original_card_keeps_its_layout_and_marks_live_facts():
    catalog = create_default_content_catalog(NoAssets())
    card = catalog.render(RenderContext(NOW), ContentScene({**_game("g")["data"], "display_style": "throwback"}, "sports")).image
    assert card.getpixel((0, 0)) == (255, 0, 0)
    assert card.getpixel((63, 31)) == (255, 0, 0)
    assert any(card.getpixel((x, y)) == (0, 255, 0) for x in range(64) for y in range(7))
    assert any(card.getpixel((x, y)) == (170, 85, 0) for x in range(32) for y in range(20, 30))


def test_pinned_games_use_a_full_throwback_scene():
    catalog = create_default_content_catalog(NoAssets())
    item = {**_game("g")["data"], "display_style": "throwback", "sports_presentation": "pinned"}
    image = catalog.render(RenderContext(NOW), ContentScene(item, "sports")).image
    assert image.size == (384, 32)
    assert image.getpixel((0, 0)) == (255, 0, 0)


def test_the_runtime_stamps_only_throwback_content():
    for style, expected in (("throwback", "throwback"), ("modern", None)):
        runtime = TickerRuntime(monotonic=lambda: 10.0, wall_clock=lambda: NOW)
        runtime.accept_response(TickerResponse.from_payload(_payload(style, sports=[_game("a"), _game("b")])))
        assert [item.data.get("display_style") for item in runtime.classification.scrolling] == [expected, expected]
        assert runtime.next_frame().display_style == style


def test_the_protocol_validates_and_preserves_the_display_style():
    response = TickerResponse.from_payload(_payload("throwback", sports=[_game("a")]))
    assert response.settings.display_style == "throwback"
    assert pickle.loads(pickle.dumps(response)).settings.display_style == "throwback"
    older = _payload("modern")
    del older["settings"]["display_style"]
    assert TickerResponse.from_payload(older).settings.display_style == "modern"
    with pytest.raises(PayloadValidationError):
        TickerResponse.from_payload(_payload("neon"))


def test_throwback_cards_use_black_gaps_and_keep_finals_rules():
    modern = scene_divider_colors(({"competition_stage": 0}, {"competition_stage": 0}))
    throwback = scene_divider_colors(({"display_style": "throwback", "competition_stage": 0},
                                      {"display_style": "throwback", "competition_stage": 2}))
    assert modern == [INACTIVE, INACTIVE]
    assert throwback == [FINALS_RULE, FINALS_RULE]
    assert scene_divider_colors(({"display_style": "throwback"},) * 2) == [BACKGROUND, BACKGROUND]


def _decision(kind: FrameKind, style: str, **values) -> FrameDecision:
    return FrameDecision(kind, 0.03, 100, False, NOW, "sports", display_style=style, **values)


def test_frames_use_throwback_overlays_and_empty_screen():
    frames, viewport = create_default_frame_builder(NoAssets())
    try:
        alert = {"headline": "TOUCHDOWN", "team_abbr": "DAL", "away_abbr": "DAL", "away_score": 24,
                 "home_abbr": "NYG", "home_score": 14}
        modern_alert = frames.build(_decision(FrameKind.SCORE_ALERT, "modern", alert=alert, alert_elapsed=2.0))
        throwback_alert = frames.build(_decision(FrameKind.SCORE_ALERT, "throwback", alert=alert, alert_elapsed=2.0))
        assert throwback_alert.size == (384, 32)
        assert throwback_alert.tobytes() != modern_alert.tobytes()
        assert any(throwback_alert.getpixel((x, 10)) == (255, 255, 0) for x in range(384))
        empty = frames.build(_decision(FrameKind.EMPTY, "throwback"))
        assert {pixel for _, pixel in empty.getcolors()} <= {(0, 0, 0), *((value,) * 3 for value in range(51))}
        news = frames.build(_decision(FrameKind.EMPTY, "throwback", news={"kind": "TRADE", "text": "A trade"}, news_elapsed=3.0))
        assert news.getpixel((191, 16)) == (180, 180, 180)
    finally:
        viewport.close()


def test_a_throwback_decision_needs_throwback_overlays():
    catalog = create_default_content_catalog(NoAssets())

    class Viewport:
        revision = 0

        def frame(self, offset, width=384, height=32):
            return Image.new("RGB", (width, height))

    builder = FrameBuilder(catalog, None, None, None, Viewport())
    with pytest.raises(ValueError):
        builder.build(_decision(FrameKind.SCORE_ALERT, "throwback", alert={}, alert_elapsed=1.0))


def test_overlay_pages_slide_with_the_original_timing():
    assert page_travel(0.0, 8.0, 384) == 384
    assert page_travel(0.64, 8.0, 384) == 192
    assert page_travel(1.28, 8.0, 384) == 0
    assert page_travel(4.0, 8.0, 384) == 0
    assert page_travel(8.0, 8.0, 384) == 384
    assert page_travel(0.64, 6.0, 192) == 96
