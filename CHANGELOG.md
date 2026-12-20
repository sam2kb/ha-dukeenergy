# Changelog

Release history for this fork, starting on 2026-10-19. Versions match
`custom_components/duke_energy/manifest.json`.

This fork builds on [hunterjm/ha-dukeenergy](https://github.com/hunterjm/ha-dukeenergy)
0.3.1 and [crash0verride11's v2.1.4](https://github.com/crash0verride11/ha-dukeenergy).
The 2.2.0 entry credits the features inherited from that base.

## [Unreleased]

## [2.5.2] - 2026-12-20

- Update `aiodukeenergy-co` to 1.5.5. While Duke had its login disabled, the token exchange answered a JSON 500 and the client raised an auth failure, which put the integration into reauthentication until it was reloaded. That answer now arrives as a retryable HTTP error, and the failed sign-in log includes Duke's message. A poll that hits an HTTP 408, 429 or 5xx response now fails and retries at the next scheduled time instead of logging an unexpected error.
- The sign-in link now carries the same app version marker as the client used for the token exchange.

## [2.5.1] - 2026-12-15

- Update `aiodukeenergy-co` to 1.5.4. Usage graph requests now carry the flags the Duke app sends, including net metering, which fixes HTTP 500 responses for net-metered accounts that broke the bill-cycle summary, and no longer send `srcAcctId2`.

## [2.5.0] - 2026-12-09

- Update `aiodukeenergy-co` to 1.5.3. Duke's app 7.12.1 moved account details and the invoice list, so the client now posts to `account/details` and `billing-and-payment/invoice/list`. The update also fixes hourly temperatures landing a day late, keeps the last hour of a window when a duplicate and a missing hour overlap, releases connections it used to hold, reports a non-JSON response from Duke's edge as blocked instead of as an API error, dates the bill-cycle summary in Eastern time whatever the host time zone, and redacts personal data from logs.
- Stop an in-flight poll when the config entry is reloaded or removed, so two downloads cannot write the same statistics.
- Fail a poll after 30 minutes if the recorder stops committing queued statistics, instead of leaving the status on Fetching. Skip empty statistics inserts.
- Report that Duke Energy is not running yet when cost options are opened during setup, and keep a requested backfill for the first poll after it loads.
- Mask the account email in the config entry title, since Home Assistant writes the title into logs. Existing entries are renamed once; devices, statistics and sign-in are unchanged.
- Allow deleting the device for a meter Duke no longer reports, such as after a meter swap. Statistics are kept.
- Accumulate usage in date order so totals do not depend on the order Duke returns rows.

## [2.4.1] - 2026-11-26

- Fix setup being cancelled after a Home Assistant restart when cost tracking is enabled. The first poll waited for the recorder, which does not process its queue until startup finishes; cost updates now run once Home Assistant has started. Reported and fixed by @QbitPrime in #13.
- Say when a pasted address is Duke's public website rather than the callback, instead of reporting it as a malformed callback URL. The public site is where a rejected sign-in lands, so the message now points at iPhone emulation.

## [2.4.0] - 2026-11-18

- Fetch usage history in batches of three concurrent 30-day requests instead of one at a time, with half a second between batches so the average request rate stays close to the old sequential walk. Keep the existing handling of history boundaries and failed requests. Adapted from [hunterjm/ha-dukeenergy#63](https://github.com/hunterjm/ha-dukeenergy/pull/63).
- Treat a 401 from the usage endpoint as an authentication failure that starts reauthentication, and retry a 403. A rejected token previously looked like the end of Duke Energy's history, silently truncating the import while the cached token stayed rejected. A 403 is Duke's edge refusing the request rather than a verdict on the token, so it is retried instead of prompting sign-in.
- Record the daily temperature as the mean of the day's readings, and rewrite a day's row only when its stored mean differs. Taking the first reading stored a midnight value under the noon timestamp, so the temperature history did not match the daily average; days recorded under the old value are corrected once, when they next fall inside the window.
- Keep a cost backfill queued by an older version when the options form is saved without one, instead of clearing it.
- Accept numeric temperature strings from Duke when calculating daily averages. Skip invalid or non-finite readings.
- Keep importing usage and costs when optional billing or bill-cycle requests are blocked. Rejected credentials still start reauthentication.
- Update setup and reauthentication guidance to use iPhone emulation, matching the README's sign-in steps.

## [2.3.8] - 2026-11-02

- Fix the deprecated device-link warning by linking meter devices to their account using the registry's `via_device_id`. Keep existing device and entity IDs.

## [2.3.7] - 2026-11-02

- Catch up missing costs from recorded consumption, including usage older than Duke's recent fetch window. Keep existing cost rows unless a historical backfill is requested.
- Rebuild historical costs directly from the Configure dialog without reloading the integration or fetching usage from Duke. Show progress and report failures in the dialog.

## [2.3.6] - 2026-10-30

- Update the pinned `aiodukeenergy-co` client to 1.3.2 and remove the local account-discovery override. The client now handles the account route change and sends bill-cycle summaries to Duke's new `account/usage/comparison` endpoint using the account number.
- Fix the summary window on billing-cycle rollover day: keep the cycle that just ended until the new cycle has a day of usage. Adapted from [@crash0verride11's fix](https://github.com/crash0verride11/ha-dukeenergy/commit/f316ba0b7979236d8b0ba3f97fde57e2d0d4b6d9).

## [2.3.5] - 2026-10-29

- Fix the setup failure in [#5](https://github.com/sam2kb/ha-dukeenergy/issues/5) after Duke retired `account-list`. Account discovery now uses `account/list`, accepts both BP-number spellings, and fills missing source fields needed by meter and usage requests. Keep source IDs supplied by Duke and the existing authentication flow.
- Adapt [@b-v-co's upstream fix](https://github.com/hunterjm/aiodukeenergy/pull/25) to the pinned `aiodukeenergy-co` client without replacing its gas, billing or cost support.
- Add mocked HTTP regressions for account discovery, electric/gas usage, billing, multiple accounts, cache refreshes and request failures. Pass all 102 tests on HA 2026.2.3 and 2026.10.4.

## [2.3.4] - 2026-10-20

- Retry setup after OAuth timeouts and temporary HTTP 408/429 responses. Rejected token refreshes during normal polling now start Home Assistant reauthentication.
- Retry interrupted historical usage requests after network failures, rate limits and server errors instead of treating partial history as a completed import. Preserve the existing handling of other 4xx history-boundary responses.
- Resume consumption totals from the last recorded sum when Duke's returned data no longer overlaps stored history.
- Cancel the custom poll timer during coordinator shutdown and prevent a late update from scheduling it again.
- Reject non-finite current or static prices before using them for cost tracking.
- Test against both the locked HA 2026.2 environment and pinned HA 2026.10.2, including native recorder imports and shutdown cleanup. Keep entity IDs, sign-in steps and existing history intact.

## [2.3.3] - 2026-10-19

### Changed

- Clarified release notes, upstream attribution, polling and diagnostic details.
- Consolidated the original fork research into
  [maintenance notes](docs/upstream-research.md), preserving the full triage
  report in Git history.
- Updated the hassfest action pin to
  `d05c25388490cd662baef8495e1bc764c3386153`. The hassfest action files are
  unchanged from the previous pin.

## [2.3.2] - 2026-10-19

### Changed

- Simplified the sign-in instructions in the README and setup dialog: change
  the User-Agent to the supplied iPhone value, open the sign-in link and log in,
  copy the redirected tab's address, then paste it into **Callback URL**.
- Removed the browser-specific walkthroughs from the setup instructions.

## [2.3.1] - 2026-10-19

### Fixed

- Removing one Duke Energy login now preserves statistics while another login
  remains configured. Removing the final login still clears all Duke Energy
  statistics. Statistics cannot be assigned to individual logins because their
  IDs do not record which entry created them.

### Changed

- Diagnostics redact price-entity IDs and replace meter serials with local labels
  such as `meter_1`. Statistics are reported as counts by type instead of
  statistic IDs, which contain internal account IDs or meter serials.
- Pinned the API client to `aiodukeenergy-co==1.3.0`, matching the tested version.
  Added the `aiodukeenergy_co` logger so integration debug logging includes the
  API client.
- CI uses the dependency lockfile (`--locked` / `--frozen`). Release checks now
  compare the tag, manifest and `pyproject.toml` versions; manual runs check the
  project and manifest versions.
- Bundled the official Duke Energy icons and logos in
  `custom_components/duke_energy/brand/` and enabled HACS brand validation.
- Expanded the README with Energy dashboard setup, price units, cost backfills,
  polling, updates and removal behavior. Updated CONTRIBUTING and the bug-report
  form, including reports where setup fails before diagnostics are available.
- Aligned `scripts/lint` with CI's separate lint rules for integration code and
  tests.

### Validation

- Added regression coverage for multiple logins, diagnostic redaction and
  repeated gas imports using a real Home Assistant recorder.
- All 61 tests, Ruff, hassfest and HACS validation passed.

## [2.3.0] - 2026-10-19

### Changed

- Made pasted callback URLs the documented sign-in method. The setup dialog
  includes sign-in instructions, the iPhone User-Agent and an initial-import
  notice.
- Updated README troubleshooting to explain the callback page and the wait
  during the first usage import.
- Reduced the release workflow to version verification after removing the
  extension build and upload steps.

### Added

- A shared `IOS_USER_AGENT` constant in `const.py`, passed to the setup dialog
  through the `{user_agent}` placeholder.

### Removed

- The Chrome/Edge OAuth helper extension, its build script and release asset.
  Existing OAuth callback handling was retained.

## [2.2.1] - 2026-10-19

### Added

- A **Callback URL** field beside the sign-in link. Users can paste the address
  returned by Duke in Firefox, Safari or a mobile browser.
- Specific errors for rejected sign-ins (`access_denied`), missing authorization
  codes and callback URLs from a different sign-in attempt.
- The same callback form for reauthentication.
- Five tests for pasted callbacks, callback-view handling, rejected sign-ins,
  stale state and missing codes, bringing the suite to 59 tests.

### Changed

- Updated the README with User-Agent guidance and sign-in troubleshooting.
  At this release, the OAuth helper was optional; it was removed in 2.3.0.

## [2.2.0] - 2026-10-19

First release of this fork.

### Added in this fork

- Downloadable config-entry diagnostics with token, title and identifier
  redaction.
- Automated pytest and release-version checks, plus updates to the Ruff,
  hassfest and HACS validation workflows.
- An OAuth helper that sent an iPhone User-Agent to `login.duke-energy.com`.
  This helper was removed in 2.3.0.
- `CREDITS.md`, preserved MIT copyright notices, and updated repository,
  manifest and HACS metadata.

### Inherited from crash0verride11 v2.1.4

These features and fixes were already in the v2.1.4 base and account for most
of the changes from hunterjm's 0.3.1 release:

- Daily gas consumption statistics in CCF and daily temperature statistics.
- Per-meter cost statistics using a price entity or a fixed rate, with optional
  historical backfills.
- Account and meter devices with update status, last and next poll times,
  bill-cycle and prior-year usage and costs, bill balance, due date and status.
- Up to three scheduled checks per day around 09:00, 14:00 and 19:00 Eastern,
  shifted by a per-installation daily offset of up to two hours. Remaining
  checks are skipped once every supported meter has yesterday's data.
- Statistics survive reloads and restarts. The original integration cleared
  them when it unloaded.
- Separate handling for temporary Duke API CDN/WAF blocks and rejected
  credentials. Blocked requests fail the poll and retry on the next schedule,
  reducing unnecessary reauthentication prompts.
- An existing suite of 52 tests.

### Validation

- All 54 tests passed: 52 inherited tests and two diagnostics tests.
- Ruff, hassfest and HACS validation passed.

## Earlier versions

- **hunterjm 0.3.1** (2026-09-19): Auth0/iOS OAuth, `id_token` expiry handling,
  hourly electricity statistics and 12-hour polling. This release had no test
  suite.
- **crash0verride11 v2.1.4**: the gas, cost, device, polling, statistics-retention
  and authentication improvements credited in the 2.2.0 entry above.

[Unreleased]: https://github.com/sam2kb/ha-dukeenergy/compare/v2.3.8...HEAD
[2.3.8]: https://github.com/sam2kb/ha-dukeenergy/releases/tag/v2.3.8
[2.3.7]: https://github.com/sam2kb/ha-dukeenergy/releases/tag/v2.3.7
[2.3.6]: https://github.com/sam2kb/ha-dukeenergy/releases/tag/v2.3.6
[2.3.5]: https://github.com/sam2kb/ha-dukeenergy/releases/tag/v2.3.5
[2.3.4]: https://github.com/sam2kb/ha-dukeenergy/releases/tag/v2.3.4
[2.3.3]: https://github.com/sam2kb/ha-dukeenergy/releases/tag/v2.3.3
[2.3.2]: https://github.com/sam2kb/ha-dukeenergy/releases/tag/v2.3.2
[2.3.1]: https://github.com/sam2kb/ha-dukeenergy/releases/tag/v2.3.1
[2.3.0]: https://github.com/sam2kb/ha-dukeenergy/releases/tag/v2.3.0
[2.2.1]: https://github.com/sam2kb/ha-dukeenergy/releases/tag/v2.2.1
[2.2.0]: https://github.com/sam2kb/ha-dukeenergy/releases/tag/v2.2.0
