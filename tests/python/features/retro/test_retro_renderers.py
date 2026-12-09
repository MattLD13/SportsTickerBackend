"""Verify the retro terminal display style from the V2 payload to complete Six frames."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from PIL import Image

from ticker_core.app.frame_builder import FrameBuilder
from ticker_core.bootstrap import create_default_content_catalog, create_default_frame_builder
from ticker_core.context import RenderContext
from ticker_core.features.retro import RETRO_FAMILIES
from ticker_core.features.retro.glyphs import GLYPHS, terminal_text, text_width
from ticker_core.features.retro.overlays import crt_height, news_rows, typed, wrap
from ticker_core.features.retro.screen import AMBER, DIM, MID, PHOSPHOR, SCANLINE, ega, scanlines, sprite
from ticker_core.protocol import TickerResponse
from ticker_core.rendering import ContentScene
from ticker_core.rendering.style import FINALS_RULE, scene_divider_colors
from ticker_core.runtime import FrameDecision, FrameKind, TickerRuntime

pytestmark = pytest.mark.critical
NOW = datetime(2026, 12, 9, 20, 41, 7, tzinfo=timezone.utc)


class NoAssets:
    """Provide no prepared images, so renderers draw their placeholders."""

    def image(self, url, processor, size):
        del url, processor, size
        return None


def _game(**data) -> dict:
    values = {"sport": "nfl", "state": "in", "status": "Q3 08:12", "away_abbr": "DAL", "home_abbr": "NYG",
              "away_score": "17", "home_score": "14",
              "situation": {"activeTeam": "DAL", "downDist": "3rd & 4 at NYG 12", "isRedZone": False}}
    values.update(data)
    return values


SCENES = {
    "scoreboard": _game(),
    "racing": {"type": "racing", "sport": "nascar", "racing_display": {"race_name": "Phoenix", "signals": [{"code": "YELLOW"}],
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
WIDTHS = {"scoreboard": 96, "racing": 96, "golf": 96, "stock": 96, "leaderboard": 96}


def _render(item: dict, mode: str = "sports") -> Image.Image:
    catalog = create_default_content_catalog(NoAssets())
    return catalog.render(RenderContext(NOW), ContentScene({**item, "display_style": "retro"}, mode)).image


def _dim(color: tuple[int, int, int]) -> tuple[int, ...]:
    return tuple(channel * SCANLINE // 255 for channel in color)


def _colors(image: Image.Image) -> set[tuple[int, int, int]]:
    return {color for _, color in image.convert("RGB").getcolors(1 << 16)}


@pytest.mark.parametrize("family", sorted(SCENES))
def test_every_content_family_draws_a_retro_screen(family):
    assert family in RETRO_FAMILIES
    image = _render(SCENES[family], family if family in {"weather", "music", "clock"} else "sports")
    assert image.size == (WIDTHS.get(family, 384), 32)
    assert len(_colors(image)) > 1


def test_retro_cards_are_phosphor_terminal_cards():
    card = _render(_game())
    assert card.getpixel((60, 2)) == PHOSPHOR
    assert card.getpixel((60, 1)) == _dim(PHOSPHOR)
    warning = _render(_game(situation={"activeTeam": "DAL", "downDist": "3rd & 4", "isRedZone": True}))
    assert warning.getpixel((60, 2)) == AMBER


def test_the_header_shortens_the_down_and_distance():
    from ticker_core.features.retro.cards import game_detail

    assert game_detail("football", True, {"downDist": "3rd & 4 at NYG 12"}) == ("3&4", False)
    assert game_detail("football", True, {"downDist": "1st & Goal", "isRedZone": True}) == ("1&GOAL", True)
    assert game_detail("hockey", True, {"powerPlay": True, "manpower": {"powerPlayLabel": "5V3"}}) == ("5V3", True)
    assert game_detail("football", False, {"downDist": "3rd & 4"}) == ("", False)


def test_pinned_games_use_a_full_retro_screen():
    image = _render({**_game(), "sports_presentation": "pinned"})
    assert image.size == (384, 32)
    assert image.getpixel((96, 2)) == PHOSPHOR


def test_the_cell_font_draws_every_terminal_character():
    assert terminal_text("Café 72°") == "CAFE 72°"
    assert terminal_text("~") == "?"
    assert all(len(rows) == 7 and all(0 <= row < 32 for row in rows) for rows in GLYPHS.values())
    assert text_width("ABC") == 17
    assert text_width("ABC", 2) == 34


def test_sprites_use_the_ega_palette_and_a_binary_mask():
    logo = Image.new("RGBA", (24, 24), (200, 30, 40, 255))
    logo.paste((0, 0, 0, 0), (0, 0, 12, 24))
    blocky = sprite(logo, 12)
    assert blocky is not None and blocky.size == (24, 24)
    assert blocky.getpixel((0, 0)) == (0, 0, 0, 0)
    assert blocky.getpixel((23, 0)) == (170, 0, 0, 255)
    assert ega((0, 0, 0)) == (0, 0, 0)
    dark = sprite(Image.new("RGBA", (24, 24), (5, 5, 5, 255)), 12)
    assert dark is not None and dark.getpixel((0, 0)) == (85, 85, 85, 255)


def test_scanlines_dim_only_odd_rows():
    image = scanlines(Image.new("RGB", (4, 4), (200, 100, 0)))
    assert image.getpixel((0, 0)) == (200, 100, 0)
    assert image.getpixel((0, 1)) == _dim((200, 100, 0)) == (109, 54, 0)


def test_the_runtime_stamps_retro_content_from_a_thirty_second_delay():
    payload = {
        "api_version": "v2",
        "snapshot": {"ticker_id": "six", "revision": 1, "observed_at": NOW.isoformat(), "stale": False},
        "settings": {"mode": "sports", "brightness": 100, "scroll_speed": 0.03, "display_style": "retro",
                     "live_delay_mode": True, "live_delay_seconds": 30.0},
        "content": {"sports": [{"id": key, "family": "sports", "kind": "scoreboard", "is_shown": True, "data": _game()}
                               for key in ("a", "b")]},
        "events": {"alerts": [], "news": []},
    }
    runtime = TickerRuntime(monotonic=lambda: 10.0, wall_clock=lambda: NOW)
    runtime.accept_response(TickerResponse.from_payload(payload))
    assert [item.data.get("display_style") for item in runtime.classification.scrolling] == ["retro", "retro"]
    assert runtime.next_frame().display_style == "retro"


def test_retro_cards_use_dim_phosphor_rules_and_keep_finals_rules():
    assert scene_divider_colors(({"display_style": "retro"},) * 2) == [DIM, DIM]
    assert scene_divider_colors(({"display_style": "retro", "competition_stage": 2},) * 2) == [FINALS_RULE, FINALS_RULE]


def _decision(kind: FrameKind, **values) -> FrameDecision:
    return FrameDecision(kind, 0.03, 100, False, NOW, "sports", display_style="retro", **values)


def test_frames_use_retro_overlays_and_empty_screen():
    frames, viewport = create_default_frame_builder(NoAssets())
    try:
        alert = {"headline": "TOUCHDOWN", "team_abbr": "DAL", "team_color": "003594", "away_abbr": "DAL",
                 "away_score": 24, "home_abbr": "NYG", "home_score": 14}
        page = frames.build(_decision(FrameKind.SCORE_ALERT, alert=alert, alert_elapsed=2.0))
        assert page.getpixel((0, 0)) == ega((0, 0x35, 0x94)) == (0, 85, 170)
        assert page.getpixel((300, 2)) == PHOSPHOR
        closed = frames.build(_decision(FrameKind.SCORE_ALERT, alert=alert, alert_elapsed=0.239))
        assert closed.getpixel((0, 0)) == (0, 0, 0)
        empty = frames.build(_decision(FrameKind.EMPTY))
        assert _colors(empty) <= {(0, 0, 0), DIM, MID, _dim(DIM), _dim(MID)}
        news = frames.build(_decision(FrameKind.EMPTY, news={"kind": "TRADE", "text": "A trade"}, news_elapsed=3.0))
        assert news.getpixel((100, 2)) == AMBER
    finally:
        viewport.close()


def test_a_retro_decision_needs_retro_overlays():
    class Viewport:
        revision = 0

        def frame(self, offset, width=384, height=32):
            return Image.new("RGB", (width, height))

    builder = FrameBuilder(create_default_content_catalog(NoAssets()), None, None, None, Viewport())
    with pytest.raises(ValueError, match="retro"):
        builder.build(_decision(FrameKind.SCORE_ALERT, alert={}, alert_elapsed=1.0))


def test_overlay_timing_types_text_and_opens_the_crt():
    assert crt_height(0.24, 8.0) == 0
    assert crt_height(0.36, 8.0) == 16
    assert crt_height(0.48, 8.0) == 32
    assert crt_height(7.88, 8.0) == 16
    assert crt_height(8.0, 8.0) == 0
    assert typed("TOUCHDOWN", 0.1) == "TOUC"
    assert typed("TOUCHDOWN", 0.1, 0.2) == ""
    assert news_rows(1.0, 8.0) == 4
    assert news_rows(7.85, 8.0) == 2
    assert news_rows(8.0, 8.0) == 0
    assert wrap("one two three four", 9, 2) == ["ONE TWO", "THREE"]
