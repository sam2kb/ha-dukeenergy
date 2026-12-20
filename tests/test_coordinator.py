"""Tests for the Duke Energy coordinator."""

import asyncio

import pytest

from datetime import datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from yarl import URL

from freezegun.api import FrozenDateTimeFactory

from aiodukeenergy_co import DukeEnergyAuthError, DukeEnergyBlockedError
from aiohttp import ClientConnectionError, ClientResponseError
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.duke_energy.const import DOMAIN, STATUS_FAILED
from custom_components.duke_energy.coordinator import DukeEnergyCoordinator

from .conftest import StatsStore


def _call_for(store: StatsStore, statistic_id: str) -> tuple[dict, list]:
    """Return (metadata, statistics) of the most recent insert for a statistic_id."""
    for call in reversed(store.mock_add.call_args_list):
        _, metadata, statistics = call.args
        if metadata["statistic_id"] == statistic_id:
            return metadata, statistics
    msg = f"no external statistics inserted for {statistic_id}"
    raise AssertionError(msg)


def _set_cost_entities(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    mapping: dict,
    *,
    backfill: bool = False,
) -> None:
    """Configure the given meters in sensor mode (serial -> price entity)."""
    cost_meters = {
        serial: {"mode": "sensor", "entity_id": entity_id}
        for serial, entity_id in mapping.items()
    }
    hass.config_entries.async_update_entry(
        entry,
        options={"cost_meters": cost_meters, "backfill_cost": backfill},
    )


def _set_cost_meters(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    cost_meters: dict,
    *,
    backfill: bool = False,
) -> None:
    """Set the structured per-meter cost configuration on the entry."""
    hass.config_entries.async_update_entry(
        entry,
        options={"cost_meters": cost_meters, "backfill_cost": backfill},
    )


async def test_update(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    stats_store: StatsStore,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Coordinator inserts consumption + temperature stats, then refreshes incrementally."""
    mock_config_entry.add_to_hass(hass)
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    consumption_id = "duke_energy:electric_123_energy_consumption"

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    assert mock_api_with_meters.get_meters.call_count == 1
    # 3 years of electric data in 30-day windows (ceil(3*365/30) == 37),
    # plus one MONTHLY billing-cycle lookup.
    assert mock_api_with_meters.get_energy_usage.call_count == 38

    metadata, statistics = _call_for(stats_store, consumption_id)
    assert metadata["source"] == "duke_energy"
    assert metadata["name"] == "Duke Energy Electric 123 Consumption"
    assert metadata["unit_class"] == EnergyConverter.UNIT_CLASS
    assert metadata["unit_of_measurement"] == UnitOfEnergy.KILO_WATT_HOUR
    assert metadata["has_sum"] is True
    assert metadata["mean_type"] == StatisticMeanType.NONE

    reading_ts = next(iter(mock_api_with_meters.get_energy_usage.return_value["data"]))
    assert len(statistics) == 1
    assert statistics[0]["start"] == reading_ts
    assert statistics[0]["state"] == pytest.approx(1.3)
    assert statistics[0]["sum"] == pytest.approx(1.3)

    # A temperature stat is registered per account.
    assert "duke_energy:account_src-1_temperature" in stats_store.data

    # --- Incremental refresh on a later day: the one reading equals the last
    # stored start, so it is filtered out and the consumption insert is empty.
    # Tick 48h so we deterministically cross both the next scheduled slot (at
    # most ~26h out given the ±2h offset) and into a new ET day — otherwise the
    # scheduled poll could land on the same day and short-circuit on the
    # "already retrieved today" guard before get_meters is called. ---
    inserts_before = len(stats_store.mock_add.call_args_list)
    freezer.tick(timedelta(hours=48))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert coordinator.last_update_success is True
    assert mock_api_with_meters.get_meters.call_count == 2
    # Nothing new is written, and an empty insert is not queued at all.
    new_inserts = stats_store.mock_add.call_args_list[inserts_before:]
    assert all(call.args[1]["statistic_id"] != consumption_id for call in new_inserts)


async def test_daily_temperature_is_the_mean_of_the_days_readings(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """A day with several readings stores their mean, and an existing row is restated."""
    mock_config_entry.add_to_hass(hass)
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    tz = ZoneInfo("America/New_York")
    day = datetime(2026, 7, 1, tzinfo=tz)
    # A row written before the mean was stored: it must be corrected, not skipped.
    stats_store.seed(
        "duke_energy:account_src-1_temperature",
        [{"start": datetime(2026, 7, 1, 12, tzinfo=tz), "mean": 60}],
    )
    mock_api_with_meters.get_energy_usage.return_value = {
        "data": {
            day.replace(hour=0): {"energy": 1.0, "temperature": 60},
            day.replace(hour=12): {"energy": 1.0, "temperature": 65},
            day.replace(hour=23): {"energy": 1.0, "temperature": 80},
        },
        "missing": [],
    }

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    _, statistics = _call_for(stats_store, "duke_energy:account_src-1_temperature")
    assert len(statistics) == 1
    assert statistics[0]["start"] == datetime(2026, 7, 1, 12, tzinfo=tz)
    assert statistics[0]["mean"] == pytest.approx((60 + 65 + 80) / 3)
    # The poll schedules the next check; cancel it before teardown.
    coordinator._on_unload()


async def test_unchanged_temperature_is_not_restated(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """A day whose stored mean already matches is not written again."""
    mock_config_entry.add_to_hass(hass)
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    tz = ZoneInfo("America/New_York")
    day = datetime(2026, 7, 1, tzinfo=tz)
    mock_api_with_meters.get_energy_usage.return_value = {
        "data": {
            day.replace(hour=0): {"energy": 1.0, "temperature": 60},
            day.replace(hour=12): {"energy": 1.0, "temperature": 80},
        },
        "missing": [],
    }
    stats_store.seed(
        "duke_energy:account_src-1_temperature",
        [{"start": datetime(2026, 7, 1, 12, tzinfo=tz), "mean": 70}],
    )

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    temperature_inserts = [
        call
        for call in stats_store.mock_add.call_args_list
        if call.args[1]["statistic_id"] == "duke_energy:account_src-1_temperature"
    ]
    assert temperature_inserts == []
    coordinator._on_unload()


@pytest.mark.parametrize("invalid", [None, "", "unavailable", "nan", "inf", "-inf"])
async def test_temperature_ignores_invalid_readings(
    hass, mock_config_entry, mock_api_with_meters, stats_store, invalid
):
    """Only finite readings contribute to a day's mean; invalid-only days are omitted."""
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    day = datetime(2026, 7, 1, tzinfo=ZoneInfo("America/New_York"))
    usage = {
        day: {"energy": 1.0, "temperature": "60"},
        day + timedelta(hours=1): {"energy": 1.0, "temperature": 80},
        day + timedelta(hours=2): {"energy": 1.0, "temperature": invalid},
        day + timedelta(days=1): {"energy": 1.0, "temperature": invalid},
    }
    await coordinator._async_update_temperature(usage, "src-1", day.tzinfo)
    rows = stats_store.data["duke_energy:account_src-1_temperature"]
    assert len(rows) == 1
    assert rows[0]["mean"] == 70.0
    assert rows[0]["start"] == day.replace(hour=12).timestamp()


@pytest.mark.parametrize("endpoint", ["cycle", "summary", "billing"])
@pytest.mark.parametrize("failure", [401, 403, 503, "blocked"])
async def test_optional_endpoint_failures_preserve_ingestion_except_rejected_auth(
    hass, mock_config_entry, mock_api_with_meters, stats_store, endpoint, failure
):
    """Optional data can fail independently, while rejected credentials still propagate."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry,
        options={"cost_meters": {"123": {"mode": "static", "price": 0.2}}},
    )
    error = (
        DukeEnergyBlockedError("Edge refused optional request")
        if failure == "blocked"
        else ClientResponseError(
            SimpleNamespace(real_url=URL("https://example.test/optional")),
            (),
            status=failure,
        )
    )
    if endpoint == "cycle":
        dispatch = mock_api_with_meters.get_energy_usage.side_effect

        def usage(*args, **kwargs):
            if args[1] == "MONTHLY":
                raise error
            return dispatch(*args, **kwargs)

        mock_api_with_meters.get_energy_usage.side_effect = usage
    elif endpoint == "summary":
        mock_api_with_meters.get_monthly_usage.side_effect = error
    else:
        mock_api_with_meters.get_billing_payment_info.side_effect = error

    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    coordinator.monthly_usage["123"] = {"this_cycle": 42.0}
    coordinator.billing_payment_info = {"acct-1": {"balance": 12.0}}
    if failure == 401:
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()
        assert coordinator.status == STATUS_FAILED
        return

    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert "duke_energy:electric_123_energy_consumption" in stats_store.data
    assert "duke_energy:electric_123_energy_cost" in stats_store.data
    if endpoint == "summary":
        assert coordinator.monthly_usage["123"] == {"this_cycle": 42.0}
    elif endpoint == "billing":
        assert coordinator.billing_payment_info == {"acct-1": {"balance": 12.0}}


async def test_blocked_request_fails_poll_without_reauth(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    auto_enable_custom_integrations: None,
) -> None:
    """An edge/WAF refusal is a failed poll, not an auth failure: no reauth."""
    mock_config_entry.add_to_hass(hass)
    mock_config_entry.mock_state(hass, ConfigEntryState.LOADED)
    mock_api_with_meters.get_meters.side_effect = DukeEnergyBlockedError("403")
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.status == STATUS_FAILED
    assert not hass.config_entries.flow.async_progress_by_handler(
        DOMAIN, match_context={"source": SOURCE_REAUTH}
    )


@pytest.mark.parametrize("status", [408, 429, 500, 503])
async def test_transient_http_error_fails_poll_without_reauth(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    auto_enable_custom_integrations: None,
    status: int,
) -> None:
    """Duke's login being down is a failed poll that retries, not an auth failure.

    The 500 case is Duke's "Login is disabled at this time" answer from the
    token exchange, which the client raises as an HTTP error since 1.5.5.
    """
    mock_config_entry.add_to_hass(hass)
    mock_config_entry.mock_state(hass, ConfigEntryState.LOADED)
    mock_api_with_meters.get_meters.side_effect = ClientResponseError(
        SimpleNamespace(
            real_url=URL("https://api-v2.cma.duke-energy.app/login/auth-token")
        ),
        (),
        status=status,
        message="Login is disabled at this time",
    )
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.status == STATUS_FAILED
    assert not hass.config_entries.flow.async_progress_by_handler(
        DOMAIN, match_context={"source": SOURCE_REAUTH}
    )


async def test_auth_error_starts_reauth(
    recorder_mock: object,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    auto_enable_custom_integrations: None,
) -> None:
    """A rejected token is still an auth failure and starts the reauth flow."""
    mock_config_entry.add_to_hass(hass)
    mock_config_entry.mock_state(hass, ConfigEntryState.LOADED)
    mock_api_with_meters.get_meters.side_effect = DukeEnergyAuthError("401")
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, ConfigEntryAuthFailed)
    assert coordinator.status == STATUS_FAILED
    assert hass.config_entries.flow.async_progress_by_handler(
        DOMAIN, match_context={"source": SOURCE_REAUTH}
    )


async def test_http_auth_failure_on_meters_starts_reauth(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
) -> None:
    """A 401 on the first call of a poll is an auth failure, not a generic one."""
    mock_config_entry.add_to_hass(hass)
    mock_api_with_meters.get_meters.side_effect = ClientResponseError(
        None, (), status=401
    )
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)

    # Asserted here rather than through async_refresh: HA formats the exception
    # while logging it, and a ClientResponseError built without request info
    # cannot be stringified.
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()
    assert coordinator.status == STATUS_FAILED
    # The failed poll still schedules the next check; cancel it before teardown.
    coordinator._on_unload()


async def test_gas_meter_update(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_gas_meter: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """Coordinator handles gas meters: DAILY/WEEK API params, noon offset, CCF unit."""
    mock_config_entry.add_to_hass(hass)
    coordinator = DukeEnergyCoordinator(
        hass, mock_api_with_gas_meter, mock_config_entry
    )

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    sample_call = mock_api_with_gas_meter.get_energy_usage.call_args
    assert sample_call.args[1] == "DAILY"
    assert sample_call.args[2] == "WEEK"

    metadata, statistics = _call_for(
        stats_store, "duke_energy:gas_456_energy_consumption"
    )
    assert metadata["name"] == "Duke Energy Gas 456 Consumption"
    assert metadata["unit_class"] == "volume"
    assert metadata["unit_of_measurement"] == UnitOfVolume.CENTUM_CUBIC_FEET
    assert metadata["has_sum"] is True
    assert metadata["mean_type"] == StatisticMeanType.NONE

    # Daily readings are registered at noon (start + 12h), not at midnight.
    reading_ts = next(
        iter(mock_api_with_gas_meter.get_energy_usage.return_value["data"])
    )
    assert len(statistics) == 1
    assert statistics[0]["start"] == reading_ts + timedelta(hours=12)
    assert statistics[0]["state"] == pytest.approx(2.5)
    assert statistics[0]["sum"] == pytest.approx(2.5)


@pytest.mark.freeze_time("2026-07-04T16:00:00Z")
async def test_gas_incremental_sum_with_real_recorder(
    recorder_mock: object,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_gas_meter: AsyncMock,
    freezer: FrozenDateTimeFactory,
    coordinator_cleanup: None,
) -> None:
    """A second gas import must not count the first stored day twice."""
    mock_config_entry.add_to_hass(hass)
    coordinator = DukeEnergyCoordinator(
        hass, mock_api_with_gas_meter, mock_config_entry
    )
    tz = ZoneInfo("America/New_York")
    # Real statistic IDs allow underscores, not the hyphens in fixture IDs.
    mock_api_with_gas_meter.get_meters.return_value["456"]["account"]["srcAcctId"] = (
        "src2"
    )
    usage = {
        datetime(2026, 7, day, tzinfo=tz): {"energy": 2.5, "temperature": None}
        for day in (1, 2)
    }
    with patch.object(
        coordinator, "_async_get_energy_usage", return_value=(usage, "DAILY")
    ):
        await coordinator.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)

        freezer.tick(timedelta(days=1))
        usage[datetime(2026, 7, 3, tzinfo=tz)] = {
            "energy": 2.5,
            "temperature": None,
        }
        await coordinator.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert coordinator.last_update_success is True
    statistic_id = "duke_energy:gas_456_energy_consumption"
    result = await recorder_mock.async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2026, 7, 1, tzinfo=tz),
        None,
        {statistic_id},
        "hour",
        None,
        {"sum"},
    )
    assert [row["sum"] for row in result[statistic_id]] == pytest.approx(
        [2.5, 5.0, 7.5]
    )


async def test_cost_incremental_electric(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """A configured price sensor with LTS yields energy x price cost stats."""
    mock_config_entry.add_to_hass(hass)
    _set_cost_entities(hass, mock_config_entry, {"123": "sensor.price"})
    reading_ts = next(iter(mock_api_with_meters.get_energy_usage.return_value["data"]))
    stats_store.seed("sensor.price", [{"start": reading_ts, "mean": 0.10}])

    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    metadata, statistics = _call_for(
        stats_store, "duke_energy:electric_123_energy_cost"
    )
    assert metadata["name"] == "Duke Energy Electric 123 Cost"
    assert metadata["has_sum"] is True
    assert metadata["mean_type"] == StatisticMeanType.NONE
    assert metadata["unit_of_measurement"] == (hass.config.currency or "USD")

    assert len(statistics) == 1
    assert statistics[0]["start"] == reading_ts
    assert statistics[0]["state"] == pytest.approx(0.13)  # 1.3 kWh x $0.10
    assert statistics[0]["sum"] == pytest.approx(0.13)


async def test_cost_incremental_continues_sum(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """Cost resumes its running sum from the existing cost stat baseline."""
    mock_config_entry.add_to_hass(hass)
    _set_cost_entities(hass, mock_config_entry, {"123": "sensor.price"})
    base = next(iter(mock_api_with_meters.get_energy_usage.return_value["data"]))
    t1 = base - timedelta(hours=1)
    t2 = base
    mock_api_with_meters.get_energy_usage.return_value = {
        "data": {
            t1: {"energy": 1.0, "temperature": 70},
            t2: {"energy": 1.0, "temperature": 70},
        },
        "missing": [],
    }
    stats_store.seed(
        "sensor.price",
        [{"start": t1, "mean": 0.10}, {"start": t2, "mean": 0.10}],
    )
    # t1 was already priced in a prior run (sum 0.10); t2 is new.
    stats_store.seed(
        "duke_energy:electric_123_energy_cost",
        [{"start": t1, "state": 0.10, "sum": 0.10}],
    )

    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    cost_rows = stats_store.data["duke_energy:electric_123_energy_cost"]
    # t1 kept its baseline; t2 accumulates onto it (0.10 -> 0.20).
    assert [r["sum"] for r in cost_rows] == pytest.approx([0.10, 0.20])


async def test_cost_unpriced_interval_omitted(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """An interval before the sensor's first known price gets no cost (head skip).

    Prices never reach backward-in-time: carry-forward only heals gaps *after*
    a known price, so an interval preceding all price history is omitted.
    """
    mock_config_entry.add_to_hass(hass)
    _set_cost_entities(hass, mock_config_entry, {"123": "sensor.price"})
    reading_ts = next(iter(mock_api_with_meters.get_energy_usage.return_value["data"]))
    # Price exists in the queried window but only AFTER the reading's hour.
    stats_store.seed(
        "sensor.price", [{"start": reading_ts + timedelta(hours=2), "mean": 0.10}]
    )

    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    _, statistics = _call_for(stats_store, "duke_energy:electric_123_energy_cost")
    assert statistics == []


async def test_cost_gap_carried_forward(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """An interval with no price of its own uses the most recent prior price.

    Covers the price sensor going quiet (e.g. HA downtime) while Duke kept
    metering: rates change irregularly, so the last known price still applies.
    """
    mock_config_entry.add_to_hass(hass)
    _set_cost_entities(hass, mock_config_entry, {"123": "sensor.price"})
    base = next(iter(mock_api_with_meters.get_energy_usage.return_value["data"]))
    t1 = base - timedelta(hours=1)
    t2 = base
    mock_api_with_meters.get_energy_usage.return_value = {
        "data": {
            t1: {"energy": 1.0, "temperature": 70},
            t2: {"energy": 2.0, "temperature": 70},
        },
        "missing": [],
    }
    # Price recorded only at t1; t2 must carry the $0.10 forward.
    stats_store.seed("sensor.price", [{"start": t1, "mean": 0.10}])

    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    _, statistics = _call_for(stats_store, "duke_energy:electric_123_energy_cost")
    assert [s["state"] for s in statistics] == pytest.approx([0.10, 0.20])
    assert [s["sum"] for s in statistics] == pytest.approx([0.10, 0.30])


async def test_cost_current_state_fallback(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """With no LTS, cost is priced at the sensor's current numeric state."""
    mock_config_entry.add_to_hass(hass)
    _set_cost_entities(hass, mock_config_entry, {"123": "sensor.price"})
    hass.states.async_set("sensor.price", "0.20")
    # No LTS seeded for sensor.price -> fallback to current state.

    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    _, statistics = _call_for(stats_store, "duke_energy:electric_123_energy_cost")
    assert len(statistics) == 1
    assert statistics[0]["state"] == pytest.approx(0.26)  # 1.3 kWh x $0.20


async def test_cost_gas_daily(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_gas_meter: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """Gas cost prices the daily reading by its Eastern calendar day."""
    mock_config_entry.add_to_hass(hass)
    _set_cost_entities(hass, mock_config_entry, {"456": "sensor.gas_price"})

    # Fix the reading to an Eastern-midnight day so day bucketing is unambiguous.
    et = ZoneInfo("America/New_York")
    reading = datetime(2024, 1, 15, 0, 0, tzinfo=et)
    mock_api_with_gas_meter.get_energy_usage.return_value = {
        "data": {reading: {"energy": 2.5, "temperature": 68}},
        "missing": [],
    }
    # Hourly price mean on the same ET day → averaged to that date.
    stats_store.seed(
        "sensor.gas_price", [{"start": reading + timedelta(hours=12), "mean": 0.50}]
    )

    coordinator = DukeEnergyCoordinator(
        hass, mock_api_with_gas_meter, mock_config_entry
    )
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    _, statistics = _call_for(stats_store, "duke_energy:gas_456_energy_cost")
    assert len(statistics) == 1
    # Cost is registered at noon (matching daily consumption), 2.5 CCF × $0.50.
    assert statistics[0]["start"] == reading + timedelta(hours=12)
    assert statistics[0]["state"] == pytest.approx(1.25)
    assert statistics[0]["sum"] == pytest.approx(1.25)


async def test_cost_backfill_electric(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """Backfill reprices the full consumption history and resets the flag."""
    mock_config_entry.add_to_hass(hass)
    _set_cost_entities(hass, mock_config_entry, {"123": "sensor.price"}, backfill=True)

    reading_ts = next(iter(mock_api_with_meters.get_energy_usage.return_value["data"]))
    t0 = reading_ts - timedelta(hours=3)
    t1 = reading_ts - timedelta(hours=2)
    # Pre-existing consumption history (as if written by prior runs).
    stats_store.seed(
        "duke_energy:electric_123_energy_consumption",
        [
            {"start": t0, "state": 1.0, "sum": 1.0},
            {"start": t1, "state": 1.0, "sum": 2.0},
            {"start": reading_ts, "state": 1.3, "sum": 3.3},
        ],
    )
    # Price only from t1 onward -> t0 must use the earliest available price.
    stats_store.seed(
        "sensor.price",
        [
            {"start": t1, "mean": 0.10},
            {"start": reading_ts, "mean": 0.10},
        ],
    )

    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    cost_rows = stats_store.data["duke_energy:electric_123_energy_cost"]
    # Full history repriced: t0 via earliest price, cumulative sum from zero.
    assert [r["state"] for r in cost_rows] == pytest.approx([0.10, 0.10, 0.13])
    assert [r["sum"] for r in cost_rows] == pytest.approx([0.10, 0.20, 0.33])

    # One-shot: the flag is cleared after the backfill runs.
    assert mock_config_entry.options["backfill_cost"] is False


async def test_cost_backfill_mid_gap_uses_previous_price(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """A gap inside the price history carries the previous price forward.

    Guards against pricing a gap at the *earliest* price: after a rate change
    (0.10 -> 0.30), an unpriced hour must cost 0.30 (most recent prior), while
    earliest_price remains reserved for pre-history (head) intervals only.
    """
    mock_config_entry.add_to_hass(hass)
    _set_cost_entities(hass, mock_config_entry, {"123": "sensor.price"}, backfill=True)

    reading_ts = next(iter(mock_api_with_meters.get_energy_usage.return_value["data"]))
    t0 = reading_ts - timedelta(hours=2)
    t1 = reading_ts - timedelta(hours=1)
    stats_store.seed(
        "duke_energy:electric_123_energy_consumption",
        [
            {"start": t0, "state": 1.0, "sum": 1.0},
            {"start": t1, "state": 1.0, "sum": 2.0},
            {"start": reading_ts, "state": 1.0, "sum": 3.0},
        ],
    )
    # Rate change at t1, then the sensor goes quiet for reading_ts.
    stats_store.seed(
        "sensor.price",
        [
            {"start": t0, "mean": 0.10},
            {"start": t1, "mean": 0.30},
        ],
    )

    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    cost_rows = stats_store.data["duke_energy:electric_123_energy_cost"]
    # reading_ts priced at 0.30 (carried forward), NOT 0.10 (earliest).
    assert [r["state"] for r in cost_rows] == pytest.approx([0.10, 0.30, 0.30])
    assert [r["sum"] for r in cost_rows] == pytest.approx([0.10, 0.40, 0.70])


async def test_cost_static_incremental(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """A static mode meter prices every interval at its fixed rate."""
    mock_config_entry.add_to_hass(hass)
    _set_cost_meters(
        hass, mock_config_entry, {"123": {"mode": "static", "price": 0.15}}
    )
    reading_ts = next(iter(mock_api_with_meters.get_energy_usage.return_value["data"]))

    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    _, statistics = _call_for(stats_store, "duke_energy:electric_123_energy_cost")
    assert len(statistics) == 1
    assert statistics[0]["start"] == reading_ts
    assert statistics[0]["state"] == pytest.approx(0.195)  # 1.3 kWh x $0.15
    assert statistics[0]["sum"] == pytest.approx(0.195)


async def test_cost_static_backfill(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """Static backfill reprices the full history flat, contiguous from zero."""
    mock_config_entry.add_to_hass(hass)
    _set_cost_meters(
        hass,
        mock_config_entry,
        {"123": {"mode": "static", "price": 0.20}},
        backfill=True,
    )
    reading_ts = next(iter(mock_api_with_meters.get_energy_usage.return_value["data"]))
    t0 = reading_ts - timedelta(hours=2)
    t1 = reading_ts - timedelta(hours=1)
    stats_store.seed(
        "duke_energy:electric_123_energy_consumption",
        [
            {"start": t0, "state": 1.0, "sum": 1.0},
            {"start": t1, "state": 2.0, "sum": 3.0},
            {"start": reading_ts, "state": 1.5, "sum": 4.5},
        ],
    )

    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    cost_rows = stats_store.data["duke_energy:electric_123_energy_cost"]
    # Every interval priced at the flat 0.20, cumulative sum from zero.
    assert [r["state"] for r in cost_rows] == pytest.approx([0.20, 0.40, 0.30])
    assert [r["sum"] for r in cost_rows] == pytest.approx([0.20, 0.60, 0.90])
    assert mock_config_entry.options["backfill_cost"] is False


async def test_cost_mode_off_skips(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api_with_meters: AsyncMock,
    stats_store: StatsStore,
) -> None:
    """A meter explicitly set to off records no cost statistic."""
    mock_config_entry.add_to_hass(hass)
    _set_cost_meters(hass, mock_config_entry, {"123": {"mode": "off"}})

    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    assert "duke_energy:electric_123_energy_cost" not in stats_store.data


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError(),
        ClientConnectionError("offline"),
        ClientResponseError(None, (), status=503),
        ClientResponseError(None, (), status=429),
        ClientResponseError(None, (), status=408),
    ],
)
async def test_history_transient_failure_does_not_return_partial_success(
    hass, mock_config_entry, mock_api_with_meters, failure
):
    """A failed older window must be retried, not accepted as complete history."""
    mock_config_entry.add_to_hass(hass)
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    meter = mock_api_with_meters.get_meters.return_value["123"]
    mock_api_with_meters.get_energy_usage.side_effect = [
        {"data": {}, "missing": []},
        failure,
        {"data": {}, "missing": []},
    ]
    with pytest.raises(UpdateFailed):
        await coordinator._async_get_energy_usage(meter)
    # The failure is in the first batch, so no later batch is requested.
    assert mock_api_with_meters.get_energy_usage.await_count == 3


async def test_native_shutdown_cancels_custom_poll_and_does_not_rearm(
    hass, mock_config_entry, mock_api_with_meters
):
    mock_config_entry.add_to_hass(hass)
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    zone = ZoneInfo("America/New_York")
    coordinator._schedule_next_check(zone, had_success=False)
    assert coordinator._unsub_scheduled is not None
    await coordinator.async_shutdown()
    try:
        assert coordinator._unsub_scheduled is None
        coordinator._schedule_next_check(zone, had_success=False)
        assert coordinator._unsub_scheduled is None
    finally:
        coordinator._on_unload()


async def test_successful_poll_schedules_tomorrows_first_slot(
    hass, mock_config_entry, mock_api_with_meters
):
    """A successful poll waits for tomorrow instead of retrying later today."""
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    tz = ZoneInfo("America/New_York")
    tomorrow = dt_util.now(tz).date() + timedelta(days=1)

    coordinator._schedule_next_check(tz, had_success=True)
    try:
        expected = datetime.combine(
            tomorrow, time(9, 0), tzinfo=tz
        ) + coordinator._get_or_create_daily_offset(tomorrow)
        assert coordinator.next_poll_time == expected
    finally:
        coordinator._on_unload()


@pytest.mark.parametrize("price", ["nan", "inf", "-inf"])
async def test_nonfinite_current_price_is_not_written_to_cost_history(
    hass, mock_config_entry, mock_api_with_meters, price
):
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    hass.states.async_set("sensor.price", price)
    assert coordinator._get_current_price("sensor.price") is None


async def test_consumption_resumes_when_api_window_no_longer_overlaps_recorder(
    hass, mock_config_entry, mock_api_with_meters, stats_store
):
    mock_config_entry.add_to_hass(hass)
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    statistic_id = "duke_energy:electric_123_energy_consumption"
    reading = next(iter(mock_api_with_meters.get_energy_usage.return_value["data"]))
    old = reading - timedelta(days=90)
    stats_store.seed(statistic_id, [{"start": old, "state": 1.0, "sum": 100.0}])
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True
    _, rows = _call_for(stats_store, statistic_id)
    assert len(rows) == 1
    assert rows[0]["sum"] == pytest.approx(101.3)


async def test_history_ranges_are_fetched_concurrently_in_batches(
    hass, mock_config_entry, mock_api_with_meters
):
    """At most three history requests are in flight at once."""
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    sample = mock_api_with_meters.get_energy_usage.return_value
    in_flight = 0
    max_in_flight = 0

    async def get_energy_usage(*_args):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0)
        in_flight -= 1
        return sample

    mock_api_with_meters.get_energy_usage.side_effect = get_energy_usage
    usage, _ = await coordinator._async_get_energy_usage(
        mock_api_with_meters.get_meters.return_value["123"]
    )
    assert usage == sample["data"]
    # 3 years of data in 30-day windows (ceil(3*365/30) == 37).
    assert mock_api_with_meters.get_energy_usage.await_count == 37
    assert max_in_flight == 3


async def test_history_boundary_in_later_batch_keeps_newer_data(
    hass, mock_config_entry, mock_api_with_meters
):
    """Ranges after the boundary are ignored and no further batch is requested."""
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    reading = next(iter(mock_api_with_meters.get_energy_usage.return_value["data"]))

    def window(days: int) -> dict:
        return {
            "data": {reading - timedelta(days=days): {"energy": 1.0}},
            "missing": [],
        }

    mock_api_with_meters.get_energy_usage.side_effect = [
        window(0),
        window(30),
        window(60),
        window(90),
        ClientResponseError(None, (), status=404),
        window(150),
    ]
    usage, _ = await coordinator._async_get_energy_usage(
        mock_api_with_meters.get_meters.return_value["123"]
    )
    assert set(usage) == {reading - timedelta(days=d) for d in (0, 30, 60, 90)}
    assert mock_api_with_meters.get_energy_usage.await_count == 6


async def test_history_auth_failure_reauths_instead_of_truncating(
    hass, mock_config_entry, mock_api_with_meters
):
    """A rejected token is an auth failure, not the end of Duke's history."""
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    mock_api_with_meters.get_energy_usage.side_effect = ClientResponseError(
        None, (), status=401
    )
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_get_energy_usage(
            mock_api_with_meters.get_meters.return_value["123"]
        )


async def test_history_forbidden_is_retried_not_reauth(
    hass, mock_config_entry, mock_api_with_meters
):
    """A 403 is the edge refusing the request, so retry instead of prompting sign-in."""
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    mock_api_with_meters.get_energy_usage.side_effect = ClientResponseError(
        None, (), status=403
    )
    with pytest.raises(UpdateFailed):
        await coordinator._async_get_energy_usage(
            mock_api_with_meters.get_meters.return_value["123"]
        )


@pytest.mark.parametrize("status", [400, 404])
async def test_existing_history_boundary_response_keeps_available_data(
    hass, mock_config_entry, mock_api_with_meters, status
):
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    sample = mock_api_with_meters.get_energy_usage.return_value
    mock_api_with_meters.get_energy_usage.side_effect = [
        sample,
        ClientResponseError(None, (), status=status),
    ]
    usage, interval = await coordinator._async_get_energy_usage(
        mock_api_with_meters.get_meters.return_value["123"]
    )
    assert usage == sample["data"]
    assert interval == "HOURLY"
