"""Behavior tests for the Settings page using real Flet controls."""

from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

from src.core.api_client import SubmissionResult, SubmissionStatus
from src.ui.app import AppPage, SimLapsApp
from src.ui.pages.settings import SettingsPage
from src.utils.config import AppConfig


def test_save_enables_telemetry_without_mutating_active_config() -> None:
    active_config = AppConfig(telemetry_enabled=False)
    saved = []
    page = SettingsPage(config=active_config, on_save=saved.append)
    page._telemetry_enabled_switch.value = True

    fake_page = MagicMock()
    with (
        patch.object(SettingsPage, "page", new_callable=PropertyMock, return_value=fake_page),
        patch("src.ui.pages.settings.show_snackbar") as feedback,
    ):
        page._save_settings(None)

    assert active_config.telemetry_enabled is False
    assert len(saved) == 1
    assert saved[0].telemetry_enabled is True
    assert page.config is saved[0]
    feedback.assert_called_once_with(fake_page, "Settings saved!", "#51cf66")


def test_reset_keeps_active_page_config_when_apply_fails() -> None:
    active_config = AppConfig(telemetry_enabled=True)

    def fail_save(_config: AppConfig) -> None:
        raise OSError("disk full")

    page = SettingsPage(config=active_config, on_save=fail_save)
    fake_page = MagicMock()
    with (
        patch.object(SettingsPage, "page", new_callable=PropertyMock, return_value=fake_page),
        patch("src.ui.pages.settings.show_snackbar") as feedback,
    ):
        page._reset_settings(None)

    assert page.config is active_config
    assert page._telemetry_enabled_switch.value is True
    feedback.assert_called_once_with(
        fake_page,
        "Could not reset settings: disk full",
        "#ff6b6b",
    )


def test_update_config_discards_unsaved_form_edits() -> None:
    active_config = AppConfig(
        telemetry_enabled=False,
        submit_invalid_laps=False,
        telemetry_output_path="C:/saved/telemetry",
    )
    page = SettingsPage(config=active_config)
    page._telemetry_enabled_switch.value = True
    page._submit_invalid_switch.value = True
    page._telemetry_output_path_field.value = "C:/unsaved/telemetry"
    page._connection_status.value = "Unsaved connection result"

    page.update_config(active_config)

    assert page._telemetry_enabled_switch.value is False
    assert page._submit_invalid_switch.value is False
    assert page._telemetry_output_path_field.value == "C:/saved/telemetry"
    assert page._connection_status.value == ""


def test_discord_pb_filter_is_scoped_and_disabled_with_posting() -> None:
    page = SettingsPage(config=AppConfig(discord_enabled=False, discord_pb_only=True))

    assert page._discord_pb_only_switch.disabled is True
    assert page._discord_pb_only_switch.value is True

    page._discord_enabled_switch.value = True
    page._discord_enabled_changed(None)

    assert page._discord_pb_only_switch.disabled is False
    assert page._discord_pb_only_switch.value is True

    labels = []

    def collect_text(control) -> None:
        value = getattr(control, "value", None)
        if isinstance(control, type(page._connection_status)) and value:
            labels.append(value)
        content = getattr(control, "content", None)
        if content is not None:
            collect_text(content)
        for child in getattr(control, "controls", None) or []:
            collect_text(child)

    collect_text(page)
    assert "Post personal bests only" in labels
    assert "Only post new personal best laps to Discord" in labels


@pytest.mark.asyncio
async def test_test_webhook_passes_unsaved_field_to_app_callback() -> None:
    test_callback = AsyncMock(return_value=(True, "Test message sent successfully"))
    page = SettingsPage(
        config=AppConfig(
            discord_enabled=True,
            discord_webhook_url="https://discord.com/api/webhooks/123/old-token",
        ),
        on_test_discord=test_callback,
    )
    unsaved_url = "https://discord.com/api/webhooks/123/new-token"
    page._discord_webhook_field.value = unsaved_url
    page._discord_test_status.update = MagicMock()

    await page._test_discord_webhook(None)

    test_callback.assert_called_once_with(unsaved_url)


def test_opening_settings_reloads_active_config() -> None:
    app = SimLapsApp.__new__(SimLapsApp)
    app.page = MagicMock()
    app._config = AppConfig(telemetry_enabled=True)
    app._settings_page = MagicMock()
    app._home_page = MagicMock()
    app._history_page = MagicMock()

    app._show_page(AppPage.SETTINGS)

    app._settings_page.update_config.assert_called_once_with(app._config)
    app.page.add.assert_called_once_with(app._settings_page)


@pytest.mark.asyncio
async def test_live_submit_button_displays_real_post_response() -> None:
    submit = AsyncMock(return_value=(False, "HTTP 401, code INVALID_SIGNATURE - Signature verification failed"))
    page = SettingsPage(config=AppConfig(), on_live_submit=submit)
    page._live_submit_status.update = MagicMock()
    page._test_car.value = page._test_car.options[0].key
    page._test_track.value = "suzuka"
    page._test_time.value = "2:36.213"
    page._test_steam_id.value = "76561198321627695"

    await page._submit_test_lap(None)

    submit.assert_awaited_once_with(page._test_car.value, "suzuka", 156213, "76561198321627695")
    assert page._live_submit_status.value == "HTTP 401, code INVALID_SIGNATURE - Signature verification failed"


@pytest.mark.asyncio
async def test_live_submit_rejects_invalid_time_without_posting() -> None:
    submit = AsyncMock()
    page = SettingsPage(config=AppConfig(), on_live_submit=submit)
    page._live_submit_status.update = MagicMock()
    page._test_car.value = page._test_car.options[0].key
    page._test_track.value = "suzuka"
    page._test_time.value = "nonsense"
    page._test_steam_id.value = "76561198321627695"

    await page._submit_test_lap(None)

    submit.assert_not_awaited()
    assert "M:SS.mmm" in page._live_submit_status.value


@pytest.mark.asyncio
async def test_diagnostic_live_submit_builds_synthetic_lap() -> None:
    app = SimLapsApp.__new__(SimLapsApp)
    app._api_client = MagicMock()
    app._api_client.submit_lap = AsyncMock(
        return_value=SubmissionResult(
            status=SubmissionStatus.SIGNATURE_ERROR,
            message="Signature verification failed",
            http_status=401,
            server_code="INVALID_SIGNATURE",
        )
    )

    success, message = await app._live_submit_test_lap(
        "ks_honda_nsx_r", "suzuka", 156213, "76561198321627695"
    )

    assert success is False
    assert message == "HTTP 401, code INVALID_SIGNATURE - Signature verification failed"
    kwargs = app._api_client.submit_lap.await_args.kwargs
    assert kwargs["diagnostic"] is True
    assert kwargs["session"].car == "ks_honda_nsx_r"
    assert kwargs["session"].track == "suzuka"
    assert kwargs["session"].player_id == "76561198321627695"
    assert kwargs["lap"].lap_time_ms == 156213
    assert kwargs["session"].setup_notes == "Synthetic diagnostic lap"
