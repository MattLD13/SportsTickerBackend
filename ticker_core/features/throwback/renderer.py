"""Route every content family to its original style card or scene."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from PIL import Image

from ticker_core.context import RenderContext
from ticker_core.rendering import ContentScene, RenderedContent
from ticker_core.rendering.catalog import content_family

from .cards import LogoSource, ThrowbackCards
from .drawing import ThrowbackFonts
from .scenes import ThrowbackScenes

THROWBACK_FAMILIES = (
    "clock", "scoreboard", "sports", "racing", "golf", "weather",
    "music", "flight", "stock", "leaderboard", "empty",
)


class ThrowbackRenderer:
    """Render the content families that the catalog registers for the throwback style."""

    def __init__(self, fonts: ThrowbackFonts, team_logos: LogoSource, logos: LogoSource) -> None:
        self.cards = ThrowbackCards(fonts, team_logos, logos)
        self.scenes = ThrowbackScenes(fonts, self.cards, team_logos, logos)
        self._visual_item: Mapping[str, Any] | None = None
        self._visual_item_json: str | None = None

    def render(self, context: RenderContext, scene: ContentScene) -> RenderedContent:
        """Render one content item in the original ticker style."""
        return RenderedContent(self._image(context, scene).convert("RGB"))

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
            return self._pinned_card(self.cards.golf(item)) if pinned else self.cards.golf(item)
        if family == "racing":
            return self._pinned_card(self.cards.racing(item)) if pinned else self.cards.racing(item)
        if family in {"scoreboard", "sports"}:
            return self.scenes.pinned(item) if pinned else self.cards.scoreboard(item)
        raise ValueError(f"The throwback renderer cannot draw family {family!r}.")

    @staticmethod
    def _pinned_card(card: Image.Image) -> Image.Image:
        """Center one leaderboard card on the full panel for a pinned event."""
        image = Image.new("RGBA", (384, 32), (0, 0, 0, 255))
        image.paste(card, ((384 - card.width) // 2, 0))
        return image

    def visual_key(self, context: RenderContext, scene: ContentScene, asset_revision: int | None = None) -> object:
        """Invalidate animated scenes at the cadence that changes their pixels."""
        family = content_family(scene.item, scene.mode)
        timestamp = context.now.timestamp()
        if family in {"clock", "music"}:
            phase: int | None = int(timestamp)
        elif family == "empty":
            phase = int(timestamp // 60)
        elif family == "weather":
            phase = int(timestamp * 2)
        else:
            phase = None
        if scene.item is not self._visual_item:
            self._visual_item = scene.item
            self._visual_item_json = json.dumps(scene.item, sort_keys=True, default=str, separators=(",", ":"))
        return ("throwback", family, self._visual_item_json, scene.mode, asset_revision, phase)
