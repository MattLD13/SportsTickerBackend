"""Verify the server-owned display style fact at the V2 settings boundary."""

from datetime import datetime, timezone

import pytest

from sports_ticker.domain import DisplaySettings
from sports_ticker.domain.settings import settings_from_mapping, settings_to_mapping
from sports_ticker.domain.snapshot import TickerSnapshot
from sports_ticker.projections.data_api import project_data_v2

pytestmark = pytest.mark.critical


@pytest.mark.parametrize("mode,seconds,expected", [
    (True, 15, "throwback"),
    (True, 15.0, "throwback"),
    (True, 30, "retro"),
    (True, 30.0, "retro"),
    (True, 45, "modern"),
    (True, 20, "modern"),
    (False, 15, "modern"),
    (False, 30, "modern"),
])
def test_a_style_live_delay_selects_its_display_style(mode, seconds, expected):
    settings = DisplaySettings(live_delay_mode=mode, live_delay_seconds=seconds)
    assert settings.display_style == expected


def test_the_data_response_projects_the_style_and_storage_ignores_it():
    settings = DisplaySettings(live_delay_mode=True, live_delay_seconds=15)
    snapshot = TickerSnapshot("six", 1, datetime.now(timezone.utc), (), (), (), settings)
    projected = project_data_v2(snapshot, {"healthy": True}, {})["settings"]
    assert projected["display_style"] == "throwback"
    assert projected["live_delay_seconds"] == 15.0
    stored = settings_to_mapping(settings)
    assert "display_style" not in stored
    assert settings_from_mapping(projected) == settings
