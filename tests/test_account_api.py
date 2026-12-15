"""Exercise the pinned client's account, usage and billing HTTP contracts."""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import pytest
from aiohttp import ClientResponseError, RequestInfo
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from homeassistant.components.recorder.statistics import statistics_during_period

from custom_components.duke_energy import DukeEnergy
from custom_components.duke_energy.api import DukeEnergyAuth
from custom_components.duke_energy.coordinator import DukeEnergyCoordinator

from .conftest import _make_id_token

BASE = "https://api-v2.cma.duke-energy.app"


def account_payload(*, legacy=False, explicit_ids=False):
    account = {
        "accountNumber": "0000123456",
        "primaryBpNumber" if legacy else "primaryBPNumber": "primary-test",
        "serviceAddressParsed": {"zipCode": "00000"},
    }
    if explicit_ids:
        account.update(
            srcSysCd="CUSTOM", srcAcctId="existing-source", srcAcctId2="secondary"
        )
    return {
        "relatedBpNumber" if legacy else "relatedBPNumber": "related-test",
        "accounts": [account],
    }


def meter_details(service="ELECTRIC", serial="meter-1"):
    return {
        "meterInfo": [
            {
                "serialNum": serial,
                "serviceType": service,
                "agreementActiveDate": "2020-01-01",
                "agreementEndDate": "9999-12-31",
                "meterCertificationDate": "2020-01-01",
                "isCertifiedSmartMeter": True,
            }
        ]
    }


def _raise_for_status_with_url(response):
    """Raise a ClientResponseError carrying a yarl URL, as aiohttp does."""
    if response.status < 400:
        return
    url = URL(response._url)
    raise ClientResponseError(
        request_info=RequestInfo(
            url=url, method=response.method, headers={}, real_url=url
        ),
        history=None,
        status=response.status,
        headers=response.headers,
    )


def account_details_side_effect(responses):
    """Route account/details per accountNumber to a (payload, status) pair."""

    async def _details(method, url, data):
        payload, status = responses[data["accountNumber"]]
        return AiohttpClientMockResponse(method, url, json=payload, status=status)

    return _details


@pytest.fixture
async def api_transport(monkeypatch):
    # Older HA test doubles omit aiohttp's status-derived `ok` property.
    monkeypatch.setattr(
        AiohttpClientMockResponse,
        "ok",
        property(lambda response: response.status < 400),
        raising=False,
    )
    # ...and the content type aiohttp derives from the response headers. The
    # pinned client rejects a success body that does not look like JSON.
    monkeypatch.setattr(
        AiohttpClientMockResponse,
        "content_type",
        property(
            lambda response: response._headers.get("content-type", "application/json")
        ),
        raising=False,
    )
    # The mock raises errors with a string real_url; aiohttp uses a URL, which
    # the pinned client's error redaction expects.
    monkeypatch.setattr(
        AiohttpClientMockResponse,
        "raise_for_status",
        _raise_for_status_with_url,
        raising=False,
    )
    transport = AiohttpClientMocker()
    async with transport.create_session(asyncio.get_running_loop()) as session:
        oauth = Mock(token={"id_token": _make_id_token()})
        oauth.async_ensure_token_valid = AsyncMock()
        auth = DukeEnergyAuth(session, oauth)
        auth.async_get_access_token = AsyncMock(return_value="fixture-duke-api-token")
        # Keep the retired route's exact failure so tests reproduce issue #5.
        transport.get(
            BASE + "/account-list",
            status=403,
            json={"message": "Invalid key=value pair in Authorization header"},
        )
        yield DukeEnergy(auth), transport


@pytest.mark.parametrize(
    "service,interval,period,series",
    [("ELECTRIC", "HOURLY", "DAY", "12 AM"), ("GAS", "DAILY", "WEEK", "10/27/2026")],
)
async def test_client_temperature_strings_reach_native_recorder(
    recorder_mock,
    api_transport,
    hass,
    mock_config_entry,
    mock_api_with_meters,
    coordinator_cleanup,
    service,
    interval,
    period,
    series,
):
    """Real client output records numeric temperature and permits cost ingestion."""
    client, transport = api_transport
    transport.get(BASE + "/account/list", json=account_payload())
    transport.post(BASE + "/account/details", json=meter_details(service))
    transport.post(
        BASE + "/account/usage/graph",
        json={
            "usageArray": [{"date": series, "usage": "1.25", "temperatureAvg": "70"}]
        },
    )
    await client.get_meters()
    start = datetime(2026, 10, 27, tzinfo=ZoneInfo("America/New_York"))
    result = await client.get_energy_usage("meter-1", interval, period, start, start)
    assert next(iter(result["data"].values()))["temperature"] == "70"

    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry,
        options={"cost_meters": {"123": {"mode": "static", "price": 0.2}}},
    )
    meter = mock_api_with_meters.get_meters.return_value["123"]
    meter["serviceType"] = service
    meter["account"]["srcAcctId"] = "account1"
    coordinator = DukeEnergyCoordinator(hass, mock_api_with_meters, mock_config_entry)
    with patch.object(
        coordinator, "_async_get_energy_usage", return_value=(result["data"], interval)
    ):
        await coordinator.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.last_update_success

    temperature_id = "duke_energy:account_account1_temperature"
    cost_id = f"duke_energy:{service.lower()}_123_energy_cost"
    rows = await recorder_mock.async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        None,
        {temperature_id, cost_id},
        "hour",
        None,
        {"mean", "sum"},
    )
    assert rows[temperature_id][0]["mean"] == 70.0
    assert rows[temperature_id][0]["start"] == start.replace(hour=12).timestamp()
    assert rows[cost_id][0]["sum"] == pytest.approx(0.25)


@pytest.mark.parametrize(
    "legacy,explicit_ids", [(False, False), (False, True), (True, True)]
)
async def test_account_discovery_uses_new_route_and_normalizes_fields(
    api_transport, legacy, explicit_ids
):
    client, transport = api_transport
    transport.get(
        BASE + "/account/list",
        json=account_payload(legacy=legacy, explicit_ids=explicit_ids),
    )
    transport.post(BASE + "/account/details", json=meter_details())

    accounts = await client.get_accounts()
    account = accounts["0000123456"]
    assert account["srcSysCd"] == ("CUSTOM" if explicit_ids else "ISU")
    assert account["srcAcctId"] == ("existing-source" if explicit_ids else "0000123456")
    # 1.5.4 no longer normalizes or sends srcAcctId2; a value the API returns
    # is passed through untouched.
    if explicit_ids:
        assert account["srcAcctId2"] == "secondary"
    else:
        assert "srcAcctId2" not in account
    assert account["primaryBpNumber"] == "primary-test"
    details_call = transport.mock_calls[1]
    assert details_call[0].upper() == "POST"
    assert details_call[1].path == "/account/details"
    assert details_call[2] == {"accountNumber": "0000123456"}
    assert transport.mock_calls[0][1].path == "/account/list"
    assert transport.mock_calls[0][1].query["fetchFreshData"] == "true"
    assert all(
        call[3]["Authorization"] == "Bearer fixture-duke-api-token"
        for call in transport.mock_calls
    )


@pytest.mark.parametrize("empty", [None, ""])
async def test_empty_source_ids_and_legacy_bp_values_use_new_fields(
    api_transport, empty
):
    client, transport = api_transport
    payload = account_payload()
    payload["relatedBpNumber"] = empty
    payload["accounts"][0].update(
        srcSysCd=empty, srcAcctId=empty, srcAcctId2=empty, primaryBpNumber=empty
    )
    transport.get(BASE + "/account/list", json=payload)
    transport.post(BASE + "/account/details", json=meter_details())
    account = (await client.get_accounts())["0000123456"]
    assert (account["srcSysCd"], account["srcAcctId"]) == (
        "ISU",
        "0000123456",
    )
    assert transport.mock_calls[1][2] == {"accountNumber": "0000123456"}


async def test_current_bp_numbers_take_precedence_over_legacy_fields(api_transport):
    client, transport = api_transport
    payload = account_payload(legacy=True, explicit_ids=True)
    payload["relatedBPNumber"] = "current-related"
    payload["accounts"][0]["primaryBPNumber"] = "current-primary"
    transport.get(BASE + "/account/list", json=payload)
    transport.post(BASE + "/account/details", json=meter_details())
    accounts = await client.get_accounts()
    assert accounts["0000123456"]["primaryBpNumber"] == "current-primary"
    assert transport.mock_calls[1][2] == {"accountNumber": "0000123456"}


@pytest.mark.parametrize(
    "service,interval,period,series",
    [
        ("ELECTRIC", "HOURLY", "DAY", "12 AM"),
        ("GAS", "DAILY", "WEEK", "10/27/2026"),
    ],
)
@pytest.mark.parametrize("explicit_ids", [False, True])
async def test_new_accounts_feed_existing_usage_and_billing_methods(
    api_transport, service, interval, period, series, explicit_ids
):
    client, transport = api_transport
    transport.get(
        BASE + "/account/list", json=account_payload(explicit_ids=explicit_ids)
    )
    transport.post(BASE + "/account/details", json=meter_details(service))
    transport.post(
        BASE + "/account/usage/graph",
        json={
            "usageArray": [{"date": series, "usage": "1.25", "temperatureAvg": "70"}]
        },
    )
    transport.post(
        BASE + "/account/usage/comparison",
        json={"thisPeriod": {"totalUsage": 1.25}},
    )
    transport.get(
        BASE + "/billing-and-payment/multi-account-payment/info-v3",
        json={"accounts": [{"accountNumber": "0000123456", "balance": 10}]},
    )

    meters = await client.get_meters()
    assert meters["meter-1"]["serviceType"] == service
    start = datetime(2026, 10, 27)
    usage = await client.get_energy_usage("meter-1", interval, period, start, start)
    assert next(iter(usage["data"].values()))["energy"] == 1.25
    summary = await client.get_monthly_usage("meter-1", start_date=start)
    assert summary["thisPeriod"]["totalUsage"] == 1.25
    billing = await client.get_billing_payment_info()
    assert billing["0000123456"]["balance"] == 10
    bodies = [call[2] for call in transport.mock_calls if call[0].upper() == "POST"]
    assert len(bodies) == 3
    assert bodies[0] == {"accountNumber": "0000123456"}
    usage_body, comparison_body = bodies[1], bodies[2]
    assert usage_body["serviceType"] == service
    assert usage_body["srcSysCd"] == ("CUSTOM" if explicit_ids else "ISU")
    assert usage_body["srcAcctId"] == (
        "existing-source" if explicit_ids else "0000123456"
    )
    assert "srcAcctId2" not in usage_body
    assert usage_body["includeWeatherData"] is True
    assert usage_body["showYear"] is True
    assert usage_body["includeNetMetering"] is True
    assert comparison_body["accountNumber"] == "0000123456"
    assert "srcSysCd" not in comparison_body
    assert "srcAcctId" not in comparison_body
    assert comparison_body["meterNumber"] == "meter-1"
    assert comparison_body["unitOfMeasure"] == ("CCF" if service == "GAS" else "KWH")
    assert comparison_body["periodType"] == "BILLINGCYCLE"
    assert comparison_body["startDate"] == "10/27/2026"
    assert (
        len([call for call in transport.mock_calls if call[1].path == "/account/list"])
        == 1
    )


async def test_multiple_accounts_keep_separate_source_ids_and_meter_links(
    api_transport,
):
    client, transport = api_transport
    payload = account_payload(explicit_ids=True)
    payload["accounts"].append(
        {"accountNumber": "0000654321", "primaryBPNumber": "second-bp"}
    )
    transport.get(BASE + "/account/list", json=payload)
    transport.request(
        "post",
        BASE + "/account/details",
        side_effect=account_details_side_effect(
            {
                "0000123456": (meter_details(), 200),
                "0000654321": (meter_details("GAS", "meter-2"), 200),
            }
        ),
    )
    meters = await client.get_meters()
    assert meters["meter-1"]["account"]["srcAcctId"] == "existing-source"
    assert meters["meter-2"]["account"]["srcAcctId"] == "0000654321"
    assert "srcAcctId2" not in meters["meter-2"]["account"]
    assert set(meters) == {"meter-1", "meter-2"}


async def test_account_cache_and_explicit_refresh_are_preserved(api_transport):
    client, transport = api_transport
    transport.get(BASE + "/account/list", json=account_payload())
    transport.post(BASE + "/account/details", json=meter_details())
    original = await client.get_accounts()
    assert await client.get_accounts() is original
    assert transport.call_count == 2
    await client.get_accounts(fresh=True)
    assert transport.call_count == 4


@pytest.mark.parametrize("status", [401, 403, 429, 503])
async def test_new_route_errors_are_not_retried_with_different_credentials(
    api_transport, status
):
    client, transport = api_transport
    transport.get(BASE + "/account/list", status=status)
    with pytest.raises(ClientResponseError) as raised:
        await client.get_accounts()
    assert raised.value.status == status
    assert transport.call_count == 1
    assert transport.mock_calls[0][1].path == "/account/list"


async def test_failed_account_refresh_keeps_previous_cache(api_transport):
    client, transport = api_transport
    transport.get(BASE + "/account/list", json=account_payload())
    transport.post(BASE + "/account/details", json=meter_details())
    original = await client.get_accounts()
    transport.clear_requests()
    payload = account_payload()
    payload["accounts"].append(
        {"accountNumber": "0000654321", "primaryBPNumber": "second-bp"}
    )
    transport.get(BASE + "/account/list", json=payload)
    transport.request(
        "post",
        BASE + "/account/details",
        side_effect=account_details_side_effect(
            {
                "0000123456": (meter_details(), 200),
                "0000654321": (None, 503),
            }
        ),
    )
    with pytest.raises(ClientResponseError):
        await client.get_accounts(fresh=True)
    assert await client.get_accounts() is original
    assert set(original) == {"0000123456"}
