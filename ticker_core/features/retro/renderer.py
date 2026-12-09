"""Route every content family to its terminal card or screen."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from PIL import Image

from ticker_core.context import RenderContext
from ticker_core.rendering import ContentScene, RenderedContent
from ticker_core.rendering.catalog import content_family

from .cards import RetroCards
from .screen import PANEL_H, PANEL_W, LogoSource, canvas
from .scenes import RetroScenes

RETRO_FAMILIES = (
    "clock", "scoreboard", "sports", "racing", "golf", "weather",
    "music", "flight", "stock", "leaderboard", "empty",
)
_CARD_FAMILIES = frozenset({"scoreboard", "sports", "racing", "golf", "stock", "leaderboard"})


class RetroRenderer:
    """Render the content families that the catalog registers for the retro style."""

    def __init__(self, team_logos: LogoSource, logos: LogoSource) -> None:
        self.cards = RetroCards(team_logos, logos)
        self.scenes = RetroScenes(self.cards, team_logos, logos)
        self._visual_item: Mapping[str, Any] | None = None
        self._visual_item_json: str | None = None

    def render(self, context: RenderContext, scene: ContentScene) -> RenderedContent:
        """Render one content item as terminal output."""
        return RenderedContent(self._image(context, scene))

    def _image(self, context: RenderContext, scene: ContentScene) -> Image.Image:
        item, now = scene.item, context.now
        family = content_family(item, scene.mode)
        pinned = item.get("sports_presentation") == "pinned"
        if family == "clock":
            return self.scenes.clock(now)
        if family == "empty":
            return self.scenes.empty(now)
        if family == "weather":
            return self.scenes.weather(item, now)
        if family == "music":
            return self.scenes.music(item, now)
        if family == "flight":
            if str(item.get("type") or "").lower() == "flight_airport_hud":
                return self.scenes.airport(item)
            return self.scenes.flight(item)
        if family == "stock":
            return self.cards.stock(item)
        if family == "leaderboard":
            return self.cards.leaderboard(item)
        if family == "golf":
            return _pinned_card(self.cards.golf(item)) if pinned else self.cards.golf(item)
        if family == "racing":
            return _pinned_card(self.cards.racing(item)) if pinned else self.cards.racing(item)
        if family in {"scoreboard", "sports"}:
            return self.scenes.pinned(item, now) if pinned else self.cards.scoreboard(item)
        raise ValueError(f"The retro renderer cannot draw family {family!r}.")

    def visual_key(self, context: RenderContext, scene: ContentScene, asset_revision: int | None = None) -> object:
        """Invalidate full screens at the cursor blink rate and keep scrolling cards static."""
        family = content_family(scene.item, scene.mode)
        pinned = scene.item.get("sports_presentation") == "pinned"
        phase = None if family in _CARD_FAMILIES and not pinned else int(context.now.timestamp() * 2)
        if scene.item is not self._visual_item:
            self._visual_item = scene.item
            self._visual_item_json = json.dumps(scene.item, sort_keys=True, default=str, separators=(",", ":"))
        return ("retro", family, self._visual_item_json, scene.mode, asset_revision, phase)


def _pinned_card(card: Image.Image) -> Image.Image:
    """Center one leaderboard card on the full screen for a pinned event."""
    image, _ = canvas(PANEL_W)
    image.paste(card, ((PANEL_W - card.width) // 2, (PANEL_H - card.height) // 2))
    return image
