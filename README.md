# Duke Energy for Home Assistant

A custom integration that imports your Duke Energy electric and gas usage into
Home Assistant's Energy dashboard, with optional cost tracking.

- Hourly electric and daily gas statistics, backfilled up to three years
- Cost statistics derived from a price entity or a fixed rate, with optional
  historical backfill
- Account and meter devices with poll status, bill-cycle usage and bill amounts
- Average daily temperature per account
- Three polls a day, spread with a per-installation offset

This fork continues [hunterjm/ha-dukeenergy](https://github.com/hunterjm/ha-dukeenergy)
and is based on [crash0verride11's v2.1.4](https://github.com/crash0verride11/ha-dukeenergy).
It adds a browser sign-in flow with a pasted callback URL, config-entry
diagnostics, tests in CI and release-version checks. See
[CREDITS.md](CREDITS.md).

> [!WARNING]
> This integration uses Duke Energy's private mobile API. It is unofficial and
> can break whenever Duke changes its app, its login or its bot protection. It
> is maintained on a best-effort basis, not as a supported product.

## Requirements

- Home Assistant 2026.2 or later
- A desktop browser for the one-time sign-in (Firefox, Safari, Chrome or Edge)
- A Duke Energy account with electric and/or gas service
- HACS (recommended) or manual installation

Configuration is through the Home Assistant UI; no YAML or application
credentials are needed. Home Assistant's recorder must be enabled.

## Install

### 1. Install the integration

Add this repository to HACS as a custom repository:

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=sam2kb&repository=ha-dukeenergy&category=integration)

Or, in HACS: **Custom repositories** → add
`https://github.com/sam2kb/ha-dukeenergy` → category **Integration** → install →
restart Home Assistant.

Manual install: copy `custom_components/duke_energy/` into your HA
`config/custom_components/` directory and restart.

### 2. Sign in

Open **Settings → Devices & services → Add integration → Duke Energy**, then:

1. Emulate an iPhone **before** you open the sign-in link: Chrome's device
   toolbar (`Ctrl+Shift+M`) or Firefox's Responsive Design Mode, with an iPhone
   preset. Changing only a User-Agent string is not enough in Chrome, because
   the browser still reports its desktop platform through client hints.
2. Open the sign-in link shown in the integration and log in to Duke Energy.
   Stay in that tab. Signing in at `www.duke-energy.com` does not work: that is
   the public site, and it never redirects to the integration's callback.
3. When Duke redirects, copy the entire address from the address bar. It starts
   with `https://login.duke-energy.com/ios/com.duke-energy.app/callback` and
   contains a `code` parameter.
4. Paste the address into **Callback URL** in the integration UI and submit.

Keep the setup form open until you submit the URL. Treat that URL as a sign-in
credential and keep it out of issue reports and screenshots. Turn device
emulation off when you are done.

Home Assistant then imports up to three years of usage. This can take a minute
or two; leave the integration in place while it initializes. The account's
**Status** sensor shows **Fetching**, **Recording**, then **Finished**.

iPhone User-Agent, if your emulation mode or extension asks for one:

```
Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.6 Mobile/15E148 Safari/604.1
```

An extension is optional. [hunterjm/aiodukeenergy#23](https://github.com/hunterjm/aiodukeenergy/pull/23)
adds a rule to the Chrome extension that sends this User-Agent and strips the
client hints, which removes the need for emulation.

### 3. Add usage to the Energy dashboard

Once the account's **Status** is **Finished**:

1. Open **Settings → Dashboards → Energy**.
2. Under **Electricity grid**, add grid consumption and select the Duke Energy
   electric consumption statistic for your meter.
3. For gas service, add the corresponding statistic under **Gas consumption**.
4. Save, then choose a date with imported usage to view the history.

Consumption and calculated costs are external statistics. They appear in the
Energy dashboard's selectors and **Developer tools → Statistics**, rather than
as consumption entities under **Developer tools → States**. The bill-cycle
sensors are summaries and should not be selected as Energy dashboard sources.

## If the sign-in fails

| What you see | Cause | What to do |
| --- | --- | --- |
| `access_denied` / "An error has occurred" instead of a code | Duke's login still saw a desktop browser | Turn on iPhone emulation, then start a fresh sign-in from the current form |
| "Not Found" **before** signing in, with no `code` in the address | Duke's login refused a desktop browser | Turn on iPhone emulation first, then reopen the link from the setup form |
| You signed in at `www.duke-energy.com` and see no `code` | That is the public site, not the integration's sign-in | Use the link shown in the setup form |
| "Not Found" page **with** `code` and `state` in the address | This is the expected landing page | Copy the whole address into **Callback URL** |
| No `code` in the address | Sign-in did not complete | Reopen the current setup form's sign-in link with iPhone emulation still on |
| "That URL belongs to a different sign-in attempt" | The pasted URL came from an older flow | Open the sign-in link from the current form again and paste the new address |
| Setup seems stuck after submitting | It is importing up to three years of usage in 30-day windows | Wait a minute or two; check **Settings → System → Logs** only if it exceeds several minutes |
| `403 Forbidden` on `/account-list` after successful sign-in | Duke retired the account-list route | Update to **2.3.5 or newer**, then restart Home Assistant. Signing in again will not repair the retired route. See [#5](https://github.com/sam2kb/ha-dukeenergy/issues/5) for details. |
| `403 Access Denied` on token exchange | Duke's API edge blocked the request | Update the integration through HACS; if it persists, open an issue with diagnostics |
| Reauthentication prompt never clears | A transient block was treated as a bad credential | Update to 2.2.0+; if it persists, download diagnostics (**Settings → Devices & services → Duke Energy → ⋮ → Download diagnostics**) and attach it to an issue |

## Cost tracking

After setup, open the integration's **Configure** dialog and pick a meter:

- **Entity price:** a sensor's long-term statistics supply historical prices,
  so a template sensor can represent time-of-use or seasonal rates. If there
  are no price statistics in the unpriced usage window, a numeric current
  state is used as a flat rate. This also allows `number` and `input_number`
  entities.
- **Static price:** one fixed rate.
- **Do not track:** stops adding costs for that meter and keeps existing cost
  history.

Enter prices per **kWh** for electricity or per **CCF** for gas, in Home
Assistant's configured currency. For a dollar rate, 15 cents/kWh is `0.15`.
These are usage-based estimates; fixed charges, taxes and other bill adjustments
are not added automatically.

Choose **Save and apply**, then submit the historical-cost form. Without a
backfill, the new settings apply at the next poll. Existing cost rows stay in
place, and costs catch up from stored consumption after the last cost row.
When you first enable costs, this can include older recorded usage. A price
change does not automatically reprice existing cost rows.

**Backfill historical cost** recomputes costs from stored consumption for every
meter with cost tracking enabled, without reloading or fetching usage from Duke.
A static rate applies to the whole history. With a price entity, gaps carry the
preceding price forward;
usage before the first recorded price uses that earliest price. If no price
history exists, the current numeric value prices the whole history. Backfill
replaces historical cost values, so enable it only when you intend to reprice
them. It does not change consumption history.

Cost is written as an external statistic
(`duke_energy:electric_<serial>_energy_cost`) so the Energy dashboard can track
costs with **Use an entity tracking the total costs**.

Select the cost statistic that matches the consumption meter. Cost statistics
use Home Assistant's configured currency (USD if unset); no currency conversion
is performed.

## When data updates

Duke publishes usage with a delay. The integration polls around **09:00, 14:00
and 19:00 America/New_York**, each shifted earlier or later by up to two hours.
The offset comes from the config entry ID and date. It stops for the day once
every supported meter has usage for yesterday. Setup and reload also trigger
an immediate poll. **Next scheduled update** shows the actual next attempt;
**Last updated** records an attempt, including a failed one.

## Statistics and entities

| Thing | Example |
| --- | --- |
| Electric consumption | `duke_energy:electric_<serial>_energy_consumption` (kWh, hourly) |
| Gas consumption | `duke_energy:gas_<serial>_energy_consumption` (CCF, daily at noon) |
| Cost | `duke_energy:<type>_<serial>_energy_cost` (configured HA currency) |
| Temperature | `duke_energy:account_<id>_temperature` (°F, daily) |

Devices: one per account (`Status`, `Last updated`, `Next scheduled update`,
bill-cycle and last-year costs, bill balance/due date/status) and one per meter
(`Last changed`, bill-cycle and last-year usage). After a meter swap, the device
for a meter Duke no longer reports can be deleted from its device page; its
statistics are kept.

### Updating and removing

Update through HACS and restart Home Assistant. For a manual update, replace
the `custom_components/duke_energy/` folder and restart. Keep the existing
integration entry; use its reauthentication prompt if sign-in is needed again.

Statistics persist across reloads, updates and restarts. Deleting the **last
Duke Energy login** from **Devices & services** deletes all Duke Energy external
statistics, including calculated costs and temperature history. If another Duke
Energy login remains configured, statistics are kept because meters can be
shared between logins. Back up Home Assistant before removing the last login
if you want to retain that history.

## Reporting a problem

Include your Home Assistant and integration versions, whether the problem
affects electricity or gas, the steps to reproduce it, and what you expected.
Download diagnostics from **Settings → Devices & services → Duke Energy → ⋮ →
Download diagnostics** when available. Diagnostics hide tokens and replace meter
identifiers with local labels while keeping update times and cost settings.

For a reproducible failure, enable debug logging from the integration's menu,
reproduce the problem, then disable it to download the log. Review attachments
before posting: logs can include account details, service addresses and API
responses. Remove personal information, tokens and callback URLs. A setup
failure may occur before diagnostics can be downloaded; the error and a
redacted log excerpt are enough to start a report.

## Known limitations

- **Unofficial API.** Duke has declined to offer automated third-party data
  access, so this integration impersonates the mobile app. When Duke changes the
  app version, user agent, client credentials or bot rules, it can break until
  someone updates the code.
- **Delayed data.** Duke's usage is roughly a day behind; there is no real-time
  reading, so the integration publishes statistics rather than live sensors.
- **Occasional reauthentication.** Refresh tokens eventually need a browser
  login. Updates reduce this by not treating CDN blocks as expired credentials,
  but it can still happen.
- **Manual imports.** This integration does not import Duke's Green Button
  downloads. Using those files in the Energy dashboard requires separate
  import tooling.

## Changelog

See [CHANGELOG.md](CHANGELOG.md) for the full history since this fork.

## Credits

See [CREDITS.md](CREDITS.md). MIT licensed, see [LICENSE](LICENSE).
