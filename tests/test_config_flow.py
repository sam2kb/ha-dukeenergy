"""Test the Duke Energy config flow."""

from __future__ import annotations

import asyncio
import pytest

import base64
import json
import time
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from yarl import URL

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

# Importing the flow handler registers it in config_entries.HANDLERS["duke_energy"].
from custom_components.duke_energy.config_flow import DukeEnergyOAuth2FlowHandler  # noqa: F401
from custom_components.duke_energy.const import DOMAIN, IOS_USER_AGENT
from pytest_homeassistant_custom_component.common import MockConfigEntry


def _make_id_token(claims: dict[str, Any] | None = None) -> str:
    """Build a minimal unsigned JWT."""
    header = (
        base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        .rstrip(b"=")
        .decode()
    )
    default_claims = {
        "internal_identifier": "test-user-id",
        "email": "test@example.com",
        "exp": int(time.time()) + 3600,
    }
    if claims:
        default_claims.update(claims)
    payload = (
        base64.urlsafe_b64encode(json.dumps(default_claims).encode())
        .rstrip(b"=")
        .decode()
    )
    return f"{header}.{payload}.fakesig"


def _make_oauth_data(id_token: str | None = None) -> dict[str, Any]:
    """Build a token dict as HA OAuth2 flow would deliver it."""
    return {
        "auth_implementation": DOMAIN,
        "token": {
            "access_token": "test-access-token",
            "id_token": id_token or _make_id_token(),
            "refresh_token": "test-refresh-token",
            "token_type": "Bearer",
            "expires_in": 3600,
            "expires_at": time.time() + 3600,
        },
    }


CALLBACK_URI = "https://login.duke-energy.com/ios/com.duke-energy.app/callback"


def _callback_url(authorize_url: str, **query: str) -> str:
    """Build Duke's callback URL using the state issued for this flow."""
    return str(
        URL(CALLBACK_URI).with_query(
            {"state": URL(authorize_url).query["state"], **query}
        )
    )


def _make_flow(
    hass: HomeAssistant, source: str = config_entries.SOURCE_USER
) -> DukeEnergyOAuth2FlowHandler:
    """Instantiate a flow handler with hass, handler, and context pre-filled.

    The flow manager normally sets ``flow.handler = domain`` when creating a
    flow via ``async_init``.  We set it manually here so that helper methods
    like ``_abort_if_unique_id_configured`` can look up existing entries.
    """
    flow = DukeEnergyOAuth2FlowHandler()
    flow.hass = hass
    flow.handler = DOMAIN
    flow.context = {"source": source}
    return flow


# ---------------------------------------------------------------------------
# Business-logic tests for async_oauth_create_entry
# These call the method directly to test JWT parsing and abort conditions
# without needing to drive the full OAuth redirect machinery.
# ---------------------------------------------------------------------------


async def test_oauth_create_entry(
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """async_oauth_create_entry extracts user_id/email from id_token and creates entry."""
    flow = _make_flow(hass)
    result = await flow.async_oauth_create_entry(_make_oauth_data())

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "t•••@ex•••.com"
    # Unique ID is internal_identifier, not email â€” drives deduplication logic.
    assert flow.unique_id == "test-user-id"


async def test_oauth_create_entry_aborts_on_missing_id_token(
    hass: HomeAssistant,
) -> None:
    """Missing id_token results in an oauth_error abort."""
    data = _make_oauth_data()
    del data["token"]["id_token"]

    result = await _make_flow(hass).async_oauth_create_entry(data)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "oauth_error"


async def test_oauth_create_entry_aborts_on_missing_user_id(
    hass: HomeAssistant,
) -> None:
    """id_token without internal_identifier results in oauth_error abort."""
    id_token = _make_id_token({"internal_identifier": ""})
    result = await _make_flow(hass).async_oauth_create_entry(_make_oauth_data(id_token))

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "oauth_error"


# ---------------------------------------------------------------------------
# Flow-manager tests â€” drive the full async_init / async_configure path so
# deduplication, result-dict shape, and the reauth success path are covered.
# ---------------------------------------------------------------------------


async def test_abort_if_already_configured(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """Second setup for the same account aborts as already_configured."""
    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test-user-id",
        title="test@example.com",
        version=2,
        minor_version=1,
        data=_make_oauth_data(),
    )
    existing.add_to_hass(hass)

    with patch(
        "custom_components.duke_energy.oauth.DukeEnergyOAuth2Implementation.async_resolve_external_data",
        return_value=_make_oauth_data()["token"],
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "auth"

        # The OAuth callback view resumes the flow with decoded state data.
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "code": "auth-code",
                "state": {
                    "flow_id": result["flow_id"],
                    "redirect_uri": CALLBACK_URI,
                },
            },
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_success(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """Reauth with matching account updates the entry and aborts with reauth_successful."""
    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test-user-id",
        title="test@example.com",
        version=2,
        minor_version=1,
        data=_make_oauth_data(),
    )
    existing.add_to_hass(hass)

    with patch(
        "custom_components.duke_energy.oauth.DukeEnergyOAuth2Implementation.async_resolve_external_data",
        return_value=_make_oauth_data()["token"],
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={
                "source": config_entries.SOURCE_REAUTH,
                "entry_id": existing.entry_id,
            },
            data=existing.data,
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reauth_confirm"

        # Submit the confirm form â€” advances to pick_implementation â†’ auth step.
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "auth"

        # Paste the callback URL captured from another browser.
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "callback_url": _callback_url(
                    result["description_placeholders"]["authorize_url"],
                    code="auth-code",
                )
            },
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"


async def test_paste_callback_creates_entry(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """Pasting the callback URL completes a fresh setup."""
    with patch(
        "custom_components.duke_energy.oauth.DukeEnergyOAuth2Implementation.async_resolve_external_data",
        return_value=_make_oauth_data()["token"],
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "auth"
        assert result["description_placeholders"]["user_agent"] == IOS_USER_AGENT
        authorize_url = result["description_placeholders"]["authorize_url"]

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"callback_url": _callback_url(authorize_url, code="auth-code")},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "t•••@ex•••.com"


async def test_callback_view_creates_entry(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """A forwarded callback still completes the flow."""
    with patch(
        "custom_components.duke_energy.oauth.DukeEnergyOAuth2Implementation.async_resolve_external_data",
        return_value=_make_oauth_data()["token"],
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "code": "auth-code",
                "state": {"flow_id": result["flow_id"], "redirect_uri": CALLBACK_URI},
            },
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_paste_callback_rejects_authorization_error(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """Duke returning access_denied is reported on the form, not a crash."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    authorize_url = result["description_placeholders"]["authorize_url"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"callback_url": _callback_url(authorize_url, error="access_denied")},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "authorize_rejected"}


async def test_paste_callback_rejects_wrong_state(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """A URL from another flow is rejected instead of exchanging its code."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "callback_url": str(
                URL(CALLBACK_URI).with_query({"code": "auth-code", "state": "stale"})
            )
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "state_mismatch"}


async def test_paste_callback_rejects_missing_code(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """A URL without a code is rejected with a copy-the-address message."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    authorize_url = result["description_placeholders"]["authorize_url"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"callback_url": _callback_url(authorize_url)},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_callback_url"}


@pytest.mark.parametrize(
    "url",
    ["https://www.duke-energy.com/home", "https://duke-energy.com/home"],
)
async def test_paste_callback_rejects_public_site_url(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
    url: str,
) -> None:
    """Landing on Duke's public site is reported as a bounced sign-in."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"callback_url": url},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "public_site_redirect"}


# ---------------------------------------------------------------------------
# Options flow â€” per-meter cost-entity selection.
# ---------------------------------------------------------------------------


@contextmanager
def _patch_price_validation(*, has_lts: bool):
    """Patch the options flow's LTS lookup used by _entity_usable_for_price."""
    recorder = Mock()

    async def _passthrough(func, *args, **kwargs):
        return func(*args, **kwargs)

    recorder.async_add_executor_job = AsyncMock(side_effect=_passthrough)
    with (
        patch(
            "custom_components.duke_energy.config_flow.get_instance",
            return_value=recorder,
        ),
        patch(
            "custom_components.duke_energy.config_flow.list_statistic_ids",
            return_value=[{"statistic_id": "x"}] if has_lts else [],
        ),
    ):
        yield


def _entry_with_meters(hass: HomeAssistant, meters: dict) -> MockConfigEntry:
    """Add an entry whose runtime coordinator reports the given meters."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test-user-id",
        title="test@example.com",
        version=2,
        minor_version=1,
        data=_make_oauth_data(),
    )
    entry.add_to_hass(hass)
    coordinator = Mock()
    coordinator.api.get_meters = AsyncMock(return_value=meters)
    coordinator.meter_info = {
        serial: Mock(service_type=meter["serviceType"])
        for serial, meter in meters.items()
    }
    coordinator.async_rebuild_costs = AsyncMock()
    entry.runtime_data = coordinator
    return entry


_ELECTRIC_METER = {
    "123": {"serialNum": "123", "serviceType": "ELECTRIC", "account": {}},
}


async def _menu_select(hass: HomeAssistant, flow_id: str, value: str) -> dict:
    """Pick an option from the meter menu (init step)."""
    return await hass.config_entries.options.async_configure(flow_id, {"meter": value})


async def _configure_meter(hass: HomeAssistant, flow_id: str, user_input: dict) -> dict:
    """Submit the per-meter cost-source sub-step."""
    return await hass.config_entries.options.async_configure(flow_id, user_input)


async def _save(hass: HomeAssistant, flow_id: str, *, backfill: bool = False) -> dict:
    """Pick Save from the menu and submit the save sub-step."""
    result = await _menu_select(hass, flow_id, "save")
    assert result["step_id"] == "save"
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"backfill_cost": backfill}
    )


async def test_options_flow_reports_entry_not_loaded(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Opening cost options before setup finishes says so instead of erroring."""
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"


async def test_options_flow_saves_sensor_mode(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Sensor mode with a usable price entity stores structured cost_meters."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    with _patch_price_validation(has_lts=True):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "init"

        result = await _menu_select(hass, result["flow_id"], "123")
        assert result["step_id"] == "meter"
        result = await _configure_meter(
            hass,
            result["flow_id"],
            {"mode": "sensor", "entity_id": "sensor.price"},
        )
        # Returns to the menu; now save.
        assert result["step_id"] == "init"
        result = await _save(hass, result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["cost_meters"] == {
        "123": {"mode": "sensor", "entity_id": "sensor.price"}
    }
    assert entry.options["backfill_cost"] is False


async def test_options_flow_saves_static_mode(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Static mode stores the fixed rate; no price entity required."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(
        hass, result["flow_id"], {"mode": "static", "price": 0.1874}
    )
    assert result["step_id"] == "init"
    result = await _save(hass, result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["cost_meters"] == {"123": {"mode": "static", "price": 0.1874}}


async def test_options_flow_off_mode(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Off mode records an explicit disable for the meter."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(hass, result["flow_id"], {"mode": "off"})
    result = await _save(hass, result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["cost_meters"] == {"123": {"mode": "off"}}


async def test_options_flow_sensor_mode_rejects_unusable_entity(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Sensor mode with an unusable entity re-shows the meter form with an error."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    with _patch_price_validation(has_lts=False):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await _menu_select(hass, result["flow_id"], "123")
        result = await _configure_meter(
            hass,
            result["flow_id"],
            {"mode": "sensor", "entity_id": "sensor.price"},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "meter"
    assert result["errors"] == {"base": "no_price_data"}


async def test_options_flow_sensor_mode_requires_entity(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Sensor mode with no entity selected errors rather than saving."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(hass, result["flow_id"], {"mode": "sensor"})

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "entity_required"}


@pytest.mark.parametrize("price", [0, float("nan"), float("inf")])
async def test_options_flow_static_mode_requires_positive_price(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    price: float,
) -> None:
    """Static mode rejects zero and non-finite rates."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(
        hass, result["flow_id"], {"mode": "static", "price": price}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_price"}


async def test_options_flow_state_only_entity_allowed(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """A sensor with no LTS but a numeric current state is accepted."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)
    hass.states.async_set("sensor.price", "0.12")

    with _patch_price_validation(has_lts=False):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await _menu_select(hass, result["flow_id"], "123")
        result = await _configure_meter(
            hass,
            result["flow_id"],
            {"mode": "sensor", "entity_id": "sensor.price"},
        )
        result = await _save(hass, result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["cost_meters"] == {
        "123": {"mode": "sensor", "entity_id": "sensor.price"}
    }


async def test_options_flow_backfill_runs_locally_without_reload(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Explicit backfill uses stored data and never reloads or calls Duke."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)
    rebuild_gate = asyncio.Event()

    async def rebuild(_cost_meters):
        await rebuild_gate.wait()

    entry.runtime_data.async_rebuild_costs.side_effect = rebuild

    with (
        _patch_price_validation(has_lts=True),
        patch.object(hass.config_entries, "async_schedule_reload") as mock_reload,
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await _menu_select(hass, result["flow_id"], "123")
        result = await _configure_meter(
            hass,
            result["flow_id"],
            {"mode": "sensor", "entity_id": "sensor.price"},
        )
        result = await _save(hass, result["flow_id"], backfill=True)
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        rebuild_gate.set()
        await hass.async_block_till_done()
        result = await hass.config_entries.options.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["backfill_cost"] is False
    entry.runtime_data.async_rebuild_costs.assert_awaited_once_with(
        {"123": {"mode": "sensor", "entity_id": "sensor.price"}}
    )
    entry.runtime_data.api.get_meters.assert_not_awaited()
    mock_reload.assert_not_called()


async def test_options_flow_rebuild_error_is_visible_and_retryable(
    recorder_mock, enable_custom_integrations, hass
):
    entry = _entry_with_meters(hass, _ELECTRIC_METER)
    gate = asyncio.Event()

    async def fail(_cost_meters):
        await gate.wait()
        raise ValueError("Price unavailable")

    entry.runtime_data.async_rebuild_costs.side_effect = fail
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(
        hass, result["flow_id"], {"mode": "static", "price": 0.2}
    )
    result = await _save(hass, result["flow_id"], backfill=True)
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    gate.set()
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "save"
    assert result["errors"] == {"base": "cost_rebuild_failed"}
    assert entry.options == {}
    entry.runtime_data.async_rebuild_costs.side_effect = None
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"backfill_cost": True}
    )
    await hass.async_block_till_done()
    if result["type"] is not FlowResultType.CREATE_ENTRY:
        result = await hass.config_entries.options.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["cost_meters"] == {"123": {"mode": "static", "price": 0.2}}
    assert entry.runtime_data.async_rebuild_costs.await_count == 2


async def test_options_flow_rebuild_runs_again_with_unchanged_settings(
    recorder_mock, enable_custom_integrations, hass
):
    entry = _entry_with_meters(hass, _ELECTRIC_METER)
    for _ in range(2):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await _menu_select(hass, result["flow_id"], "123")
        result = await _configure_meter(
            hass, result["flow_id"], {"mode": "static", "price": 0.2}
        )
        result = await _save(hass, result["flow_id"], backfill=True)
        await hass.async_block_till_done()
        if result["type"] is not FlowResultType.CREATE_ENTRY:
            result = await hass.config_entries.options.async_configure(
                result["flow_id"]
            )
        assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.runtime_data.async_rebuild_costs.await_count == 2


@pytest.mark.parametrize("price", ["nan", "inf", "-inf"])
async def test_options_flow_rejects_nonfinite_state_price(
    recorder_mock, enable_custom_integrations, hass, price
):
    entry = _entry_with_meters(hass, _ELECTRIC_METER)
    hass.states.async_set("sensor.price", price)
    with _patch_price_validation(has_lts=False):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await _menu_select(hass, result["flow_id"], "123")
        result = await _configure_meter(
            hass, result["flow_id"], {"mode": "sensor", "entity_id": "sensor.price"}
        )
    assert result["errors"] == {"base": "no_price_data"}
