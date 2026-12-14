"""Google Trends review fixes: incremental refresh ships on; hourly-cap wording is honest."""
from settings import Settings, settings


def test_incremental_refresh_default_on_for_fresh_settings():
    fresh = settings.model_copy()
    field = Settings.model_fields["GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED"]
    assert field.default is True
    assert isinstance(fresh.GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED, bool)


def test_incremental_description_does_not_say_off_by_default():
    desc = Settings.model_fields["GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED"].description
    assert "On by default" in desc


def test_interval_description_mentions_55_minute_window():
    desc = Settings.model_fields["GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS"].description
    assert "55 minutes" in desc
    assert "twice" in desc
    assert "rolling hour" not in desc
