"""Config flow for Duke Energy integration."""

from __future__ import annotations

import asyncio
import logging
from math import isfinite
from typing import TYPE_CHECKING, Any

import jwt
import voluptuous as vol
from homeassistant.components.recorder import (
    get_instance,  # pyright: ignore[reportPrivateImportUsage]
)
from homeassistant.components.recorder.statistics import list_statistic_ids
from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from yarl import URL

from .const import DOMAIN, IOS_USER_AGENT, MOBILE_REDIRECT_URI, mask_email
from .coordinator import _SUPPORTED_METER_TYPES, DukeEnergyConfigEntry
from .oauth import DukeEnergyOAuth2Implementation

if TYPE_CHECKING:
    from collections.abc import Mapping

_LOGGER = logging.getLogger(__name__)

CONF_CALLBACK_URL = "callback_url"

# Translation keys under `config.error` in strings.json.
ERROR_AUTHORIZE_REJECTED = "authorize_rejected"
ERROR_INVALID_CALLBACK_URL = "invalid_callback_url"
ERROR_PUBLIC_SITE = "public_site_redirect"
ERROR_STATE_MISMATCH = "state_mismatch"

# Duke's public website. Landing on one of these means the sign-in was bounced
# back to the site instead of redirecting to the integration's callback.
PUBLIC_SITE_HOSTS = frozenset({"duke-energy.com", "www.duke-energy.com"})

STEP_AUTH_SCHEMA = vol.Schema(
    {
        # Optional + ALLOW_EXTRA so the same step also accepts the callback
        # view's {"code", "state"} payload, which has no form field.
        vol.Optional(CONF_CALLBACK_URL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.URL)
        )
    },
    extra=vol.ALLOW_EXTRA,
)


class InvalidCallbackURLError(Exception):
    """Raised when the pasted callback URL cannot be used."""

    def __init__(self, error_key: str) -> None:
        """Initialize with the translation key describing the problem."""
        super().__init__(error_key)
        self.error_key = error_key


class DukeEnergyOAuth2FlowHandler(
    config_entry_oauth2_flow.AbstractOAuth2FlowHandler,
    domain=DOMAIN,
):
    """Handle a config flow for Duke Energy."""

    VERSION = 2
    MINOR_VERSION = 1

    DOMAIN = DOMAIN

    def __init__(self) -> None:
        """Initialize the Duke Energy config flow."""
        super().__init__()
        self._authorize_url: str | None = None
        self._expected_state: str | None = None
        self._redirect_uri: str | None = None

    @property
    def logger(self) -> logging.Logger:
        """Return logger."""
        return _LOGGER

    @staticmethod
    @callback
    def async_get_options_flow(
        _config_entry: DukeEnergyConfigEntry,
    ) -> DukeEnergyOptionsFlow:
        """Return the options flow for per-meter cost tracking."""
        return DukeEnergyOptionsFlow()

    async def async_step_pick_implementation(
        self, _: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle picking implementation - directly use our implementation."""
        implementation = DukeEnergyOAuth2Implementation(self.hass)
        self.flow_impl = implementation
        self._redirect_uri = implementation.redirect_uri
        return await self.async_step_auth()

    async def async_step_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """
        Authorize with Duke Energy and finish from the callback data.

        Two ways in:

        - the OAuth callback view resumes the flow with ``code``/``state`` (or
          ``error``) when something forwards Duke's redirect;
        - the form below accepts the callback URL pasted by the user.
        """
        # Callback view: user_input is the decoded external data (state is a
        # dict), not our form.
        if user_input is not None and isinstance(user_input.get("state"), dict):
            self.external_data = user_input
            if "error" in user_input:
                return self.async_abort(
                    reason="user_rejected_authorize",
                    description_placeholders={"error": user_input["error"]},
                )
            return await self.async_step_creation()

        if self.flow_impl is None:
            implementation = DukeEnergyOAuth2Implementation(self.hass)
            self.flow_impl = implementation
            self._redirect_uri = implementation.redirect_uri

        if self._authorize_url is None:
            try:
                async with asyncio.timeout(
                    config_entry_oauth2_flow.OAUTH_AUTHORIZE_URL_TIMEOUT_SEC
                ):
                    self._authorize_url = await self.async_generate_authorize_url()
            except TimeoutError:
                _LOGGER.exception("Timeout generating authorize url")
                return self.async_abort(reason="authorize_url_timeout")
            self._expected_state = URL(self._authorize_url).query.get("state")

        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                self.external_data = self._parse_callback_url(
                    user_input.get(CONF_CALLBACK_URL) or ""
                )
            except InvalidCallbackURLError as err:
                errors["base"] = err.error_key
            else:
                return await self.async_step_creation()

        return self.async_show_form(
            step_id="auth",
            data_schema=STEP_AUTH_SCHEMA,
            description_placeholders={
                "authorize_url": self._authorize_url,
                "callback_prefix": MOBILE_REDIRECT_URI,
                "user_agent": IOS_USER_AGENT,
            },
            errors=errors,
        )

    def _parse_callback_url(self, raw_url: str) -> dict[str, Any]:
        """
        Turn the pasted callback URL into OAuth2 external data.

        Returns a mapping shaped like the one the OAuth callback view hands the
        flow: the authorization code plus the decoded state.

        Raises:
            InvalidCallbackURLError: If the URL is unusable, is a Duke public
                site page, carries an authorization error, lacks a code, or does
                not match the state issued for this flow.

        """
        try:
            url = URL(raw_url.strip())
        except ValueError as err:
            raise InvalidCallbackURLError(ERROR_INVALID_CALLBACK_URL) from err

        # A public site address means Duke sent the browser back instead of to
        # the callback, which is a sign-in rejection rather than a bad paste.
        if url.host in PUBLIC_SITE_HOSTS:
            raise InvalidCallbackURLError(ERROR_PUBLIC_SITE)

        query = url.query

        if "error" in query:
            raise InvalidCallbackURLError(ERROR_AUTHORIZE_REJECTED)

        if not (code := query.get("code")):
            raise InvalidCallbackURLError(ERROR_INVALID_CALLBACK_URL)

        if not self._expected_state or query.get("state") != self._expected_state:
            raise InvalidCallbackURLError(ERROR_STATE_MISMATCH)

        return {
            "code": code,
            "state": {
                "flow_id": self.flow_id,
                "redirect_uri": self._redirect_uri or self.flow_impl.redirect_uri,
            },
        }

    async def async_step_reauth(self, _: Mapping[str, Any]) -> ConfigFlowResult:
        """Perform reauth upon an API authentication error."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm reauth dialog."""
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")
        return await self.async_step_user()

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Create an entry for the flow."""
        # Extract user info from id_token
        try:
            id_token = data["token"]["id_token"]
            token_data = jwt.decode(id_token, options={"verify_signature": False})
            user_id = token_data.get("internal_identifier", "").lower()
            email = token_data.get("email", "").lower()
        except (KeyError, ValueError):
            _LOGGER.exception("Failed to decode ID token")
            return self.async_abort(reason="oauth_error")

        if not user_id:
            _LOGGER.error("No internal_identifier in ID token claims")
            return self.async_abort(reason="oauth_error")

        await self.async_set_unique_id(user_id)
        if self.source == SOURCE_REAUTH:
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(),
                data_updates=data,
            )
        self._abort_if_unique_id_configured()

        return self.async_create_entry(
            title=mask_email(email) if email else user_id, data=data
        )


# Expected price unit per meter service type, surfaced in the form so users
# enter (or pick a sensor for) a rate that multiplies cleanly against usage.
_EXPECTED_UNIT = {"ELECTRIC": "$/kWh", "GAS": "$/CCF"}

# Menu sentinel that finishes the flow instead of routing to a meter.
_SAVE = "save"


class DukeEnergyOptionsFlow(OptionsFlow):
    """
    Handle per-meter cost tracking options.

    A menu lists each supported meter; picking one opens a sub-step where its
    cost source is set to ``sensor`` (price from a sensor's statistics/state),
    ``static`` (a fixed rate), or ``off`` (no cost tracking). Choosing "Save"
    writes the per-meter configuration to ``cost_meters`` and, if requested,
    backfills historical cost.
    """

    config_entry: DukeEnergyConfigEntry
    _meters: dict[str, dict[str, Any]]
    _cost_meters: dict[str, dict[str, Any]]
    _current_serial: str

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the meter menu and route to the chosen meter or to Save."""
        if not hasattr(self, "_meters"):
            coordinator = getattr(self.config_entry, "runtime_data", None)
            if coordinator is None:
                return self.async_abort(reason="not_loaded")
            self._meters = {
                serial: {"serviceType": info.service_type}
                for serial, info in coordinator.meter_info.items()
                if info.service_type in _SUPPORTED_METER_TYPES
            }
            if not self._meters:
                return self.async_abort(reason="no_meters")
            # Working copy so per-meter edits accumulate before a single save.
            self._cost_meters = {
                serial: dict(config)
                for serial, config in self.config_entry.options.get(
                    "cost_meters", {}
                ).items()
            }

        if user_input is not None:
            choice = user_input["meter"]
            if choice == _SAVE:
                return await self.async_step_save()
            self._current_serial = choice
            return await self.async_step_meter()

        options = [
            SelectOptionDict(value=serial, label=self._meter_menu_label(serial, meter))
            for serial, meter in self._meters.items()
        ]
        options.append(SelectOptionDict(value=_SAVE, label="Save and apply"))
        schema = vol.Schema(
            {
                vol.Required("meter", default=_SAVE): SelectSelector(
                    SelectSelectorConfig(options=options, mode=SelectSelectorMode.LIST)
                )
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)

    def _meter_menu_label(self, serial: str, meter: dict[str, Any]) -> str:
        """Return a menu label summarizing a meter's current cost source."""
        service = str(meter["serviceType"]).capitalize()
        config = self._cost_meters.get(serial, {})
        mode = config.get("mode", "off")
        if mode == "sensor":
            detail = config.get("entity_id", "?")
        elif mode == "static":
            unit = _EXPECTED_UNIT.get(meter["serviceType"], "")
            detail = f"{config.get('price')} {unit}".strip()
        else:
            detail = "Off"
        return f"{service} meter {serial}: {detail}"

    async def async_step_meter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set the cost source (sensor / static / off) for one meter."""
        serial = self._current_serial
        meter = self._meters[serial]
        service_type = str(meter["serviceType"])
        errors: dict[str, str] = {}

        if user_input is not None:
            mode = user_input["mode"]
            entity_id = user_input.get("entity_id")
            price = user_input.get("price")
            if mode == "sensor":
                if not entity_id:
                    errors["base"] = "entity_required"
                elif not await self._entity_usable_for_price(entity_id):
                    errors["base"] = "no_price_data"
                else:
                    self._cost_meters[serial] = {
                        "mode": "sensor",
                        "entity_id": entity_id,
                    }
                    return await self.async_step_init()
            elif mode == "static":
                if price is None:
                    errors["base"] = "price_required"
                elif not isfinite(price) or price <= 0:
                    errors["base"] = "invalid_price"
                else:
                    self._cost_meters[serial] = {"mode": "static", "price": price}
                    return await self.async_step_init()
            else:
                self._cost_meters[serial] = {"mode": "off"}
                return await self.async_step_init()

        defaults = (
            user_input if user_input is not None else self._cost_meters.get(serial, {})
        )
        schema = vol.Schema(
            {
                vol.Required(
                    "mode", default=defaults.get("mode", "off")
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=["off", "sensor", "static"],
                        translation_key="cost_mode",
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                vol.Optional(
                    "entity_id",
                    description={"suggested_value": defaults.get("entity_id")},
                ): EntitySelector(
                    EntitySelectorConfig(domain=["sensor", "input_number", "number"])
                ),
                vol.Optional(
                    "price",
                    description={"suggested_value": defaults.get("price")},
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        step="any",
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement=_EXPECTED_UNIT.get(service_type, ""),
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="meter",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "meter": f"{service_type.capitalize()} meter {serial}",
                "unit": _EXPECTED_UNIT.get(service_type, ""),
            },
        )

    async def async_step_save(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Persist the per-meter configuration and optionally backfill."""
        if user_input is not None:
            backfill = user_input.get("backfill_cost", False)
            if backfill:
                coordinator = getattr(self.config_entry, "runtime_data", None)
                if coordinator is None:
                    # The entry is mid-setup or reloading. Keep the request so
                    # the first poll after it loads consumes it.
                    self._rebuild_deferred = True
                    return await self.async_step_finish()
                self._rebuild_requested = True
                self._rebuild_task = self.hass.async_create_task(
                    coordinator.async_rebuild_costs(self._cost_meters),
                    name="duke_energy_cost_rebuild",
                )
                self.config_entry.async_on_unload(self._rebuild_task.cancel)
                return await self.async_step_rebuild()
            return await self.async_step_finish()

        # Each rebuild needs an explicit request; never save it as a recurring
        # action or make it the default on the next visit.
        schema = vol.Schema(
            {vol.Optional("backfill_cost", default=False): BooleanSelector()}
        )
        return self.async_show_form(
            step_id="save",
            data_schema=schema,
            errors={"base": "cost_rebuild_failed"}
            if getattr(self, "_rebuild_error", False)
            else {},
        )

    async def async_step_rebuild(
        self, _user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show progress while stored consumption is repriced locally."""
        if not self._rebuild_task.done():
            return self.async_show_progress(
                step_id="rebuild",
                progress_action="rebuild_cost",
                progress_task=self._rebuild_task,
            )
        try:
            self._rebuild_task.result()
        except Exception:  # The form must report recorder/price failures.
            _LOGGER.exception("Could not rebuild Duke Energy costs")
            self._rebuild_error = True
            return self.async_show_progress_done(next_step_id="save")
        self._rebuild_error = False
        return self.async_show_progress_done(next_step_id="finish")

    async def async_step_finish(
        self, _user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save price settings without persisting a recurring rebuild request."""
        # backfill_cost is a one-shot request that an older version may have
        # queued and never consumed. Saving this form is no reason to drop it:
        # it is cleared only when a rebuild started here succeeded, matching how
        # the poll consumes it after a successful run.
        rebuilt = getattr(self, "_rebuild_requested", False) and not getattr(
            self, "_rebuild_error", False
        )
        if getattr(self, "_rebuild_deferred", False):
            pending_backfill = True
        elif rebuilt:
            pending_backfill = False
        else:
            pending_backfill = self.config_entry.options.get("backfill_cost", False)
        return self.async_create_entry(
            data={"cost_meters": self._cost_meters, "backfill_cost": pending_backfill}
        )

    async def _entity_usable_for_price(self, entity_id: str) -> bool:
        """
        Return whether the entity can price usage.

        Preferred: long-term statistics (per-interval historical price). Failing
        that, a numeric current state is enough — the coordinator falls back to
        it as a flat rate for ongoing usage.
        """
        result = await get_instance(self.hass).async_add_executor_job(
            list_statistic_ids, self.hass, {entity_id}
        )
        if result:
            return True
        state = self.hass.states.get(entity_id)
        if state is None:
            return False
        try:
            price = float(state.state)
        except (ValueError, TypeError):
            return False
        return isfinite(price)
