# Daikin integration for Unfolded Circle

Control Daikin air conditioners with Remote Two/3 using either a **Local API** connection over your
home network or a **OneCTA cloud-based** connection. No Home Assistant instance is required.

Setup asks which connection to use before searching for units, and saves that choice for future connections.
Existing configurations continue to use the local API.

Local connections use [pydaikin](https://github.com/fredrike/pydaikin). Cloud connections use
[daikin-onecta 0.7.11](https://github.com/jwillemsen/daikin-onecta), the library pinned by the
[Home Assistant OneCTA integration](https://github.com/jwillemsen/daikin_onecta/blob/master/custom_components/daikin_onecta/manifest.json).
Both use [ucapi-framework](https://github.com/JackJPowell/ucapi-framework).

Available features depend on the connection method and the capabilities reported by each unit.
The full local feature set is listed below. OneCTA exposes climate units and their supported power,
temperature, operating mode, fan, swing, eco/boost, streamer, and temperature/humidity sensors.
Water-heater-specific controls, standalone air purifiers, holiday dates, schedules, and cloud energy
history are not currently exposed.

| Control or measurement | Remote entity |
| --- | --- |
| Power, heat, cool, automatic heat/cool, fan only, target and current temperature | Climate |
| Temperature + / Temperature − for the active operating mode | Two buttons per unit |
| All operating modes, including dry | Mode select |
| Fan speed and swing | Separate selects, plus climate fan commands |
| None, away/holiday, eco, boost | Preset select |
| Unit power and streamer air purifier | Switches |
| AirBase/SKYFi zones | One switch per configured zone |
| Zone target temperatures, when temperature tables are available | One climate per zone |
| Inside/outside temperature, current/target humidity, compressor frequency | Sensors |
| Active set temperature (read only) | Set temperature sensor |
| Heating/cooling consumption, energy today, compressor power and energy | Sensors |
| Demand control | Enable switch, manual/auto select, 40–100% power limit number |

UC's climate API has no dry state or swing/preset controls. Dry appears as `UNKNOWN` on the climate entity;
the mode select reports and controls it explicitly. Selects also provide fan control on Remote versions whose
climate UI does not expose fan controls. Local temperatures use Celsius; cloud climate entities use the unit reported by OneCTA.
Temperature sensor display conversion is handled by the Remote. Target steps come from pydaikin, including its whole-degree fallback detection.

Temperature buttons adjust the current mode's target by the reported temperature step, falling back to
0.5 °C or 1 °F in the target's native unit when no valid step is reported. Adjustments stop at the unit's
temperature limits. The buttons are unavailable while disconnected or in a mode without a writable target.

To display the setpoint on a page or activity, add the **Set temperature** sensor from the integration's
available entities. It follows the active mode's setpoint on local and OneCTA units and reports unknown
when no setpoint is available. `climate.target_temperature` is the command for changing a setpoint;
it requires a `temperature` parameter. The climate entity also reports the target as an attribute.

Zone switches and climate entities share the same controller state. Zone power commands never change main
system power. Zone temperature changes require system heat/cool mode and remain within ±2 °C of its target;
they can be stored while that zone is disabled. Zones named `-` are omitted.

The streamer switch follows Home Assistant's capability assumption: advanced-mode support does not guarantee
that every controller has a streamer. Energy measurements and estimates have the controller's native update
cadence, which can be hourly. Missing measurements are reported as unknown. Multiple indoor units may report
the same outdoor compressor totals.

## Supported controllers

Controller detection is delegated to pydaikin 2.24.1: BRP069/BRP072 local controllers, API-key BRP072C,
BRP084 with a supported local API, AirBase and password-protected SKYFi. Local connections also support
optional HTTP username/password authentication.

For units without a local API, choose OneCTA cloud. Units must appear in the OneCTA account used for
Daikin's European cloud API. All climate management points in the account are exposed, including multiple
climate zones on a gateway. Hardware and real-account sign-in still need validation on physical devices.

## Setup

1. Install and start the integration on your Remote or another machine.
2. Add Daikin in the Remote's browser configurator.
3. Choose **Local API** or **OneCTA — cloud-based connection**.

### Upgrading to 0.5.0

OneCTA entity IDs now use a short, stable hash for each unit. When upgrading from 0.4.1 or earlier,
let the configured OneCTA accounts connect and add the new entities in the Remote configurator.
Then open Daikin's **Advanced setup**, choose **Migrate Entities**, and enter the previous version
and the Remote's URL and PIN or API key. Migration replaces the old entity references in activities,
buttons, and pages with the new hashed IDs. If replacement entities are missing, setup lists them
so you can add them and retry. Keep the old entities until migration finishes.
Local entity IDs remain unchanged.

### Local API

Select a discovered controller or enter its IP address/hostname. Enter a username and password if the local
controller requires HTTP authentication, a password alone for SKYFi, or a local API key where required.
Leave credentials blank for controllers that do not need them. Choose a polling interval
(5–300 seconds, default 15) and add the desired entities.

Each local poll refreshes dynamic controller data, bypassing pydaikin's resource cache on BRP069-derived
controllers even when no entities are subscribed. These readings come from the controller's local API;
OneCTA uses Daikin's cloud API and may show changes at a different time.

A username/password pair uses HTTP Basic authentication. A password without a username selects pydaikin's
SKYFi connection. The local API key is separate from OneCTA authorization.

Local discovery uses UDP port 30000 on the integration host and port 30050 on the controller. Manual entry
is useful across subnets. Local access uses HTTP, HTTPS for BRP072C, or port 2000 for SKYFi.

### OneCTA cloud

Like the Home Assistant integration, OneCTA uses OAuth application credentials and browser authorization,
rather than a cloud API key or your account password.

1. Sign in at [Daikin's developer portal](https://developer.cloud.daikineurope.com) with the same login method
   and account used in the OneCTA app, and create an application.
2. Register `https://connect.unfurled.link/oauth/callback` as the application's Redirect URI.
3. Enter the application's Client ID and Client Secret in setup.
4. Choose a cloud polling profile: Conservative, Balanced, Aggressive, or Adaptive.
5. Open the authorization link, sign in on Daikin's website, and grant access.
6. On the relay page, enter the integration host's LAN address and use its button to deliver the sign-in
   response. Return to integration setup and select Continue.
7. Finish setup and select the desired units and entities. You add the account once; all its climate units
   share the same connection and polling cycle.

The Client ID and Client Secret are application credentials, not your OneCTA account password. Operators can
supply them with `DAIKIN_ONECTA_CLIENT_ID` and `DAIKIN_ONECTA_CLIENT_SECRET` so they do not need to be typed
in setup. Existing applications using the old localhost redirect must register the relay address before signing
in again; already saved tokens continue to work.

The framework opens a temporary callback listener on TCP port `10999` during OneCTA authorization. The browser
must reach this port on the integration host (the Remote for an installed integration, or the computer running
an external integration). Bridge-networked Docker deployments must publish `10999:10999`; host networking
uses the host port directly. Local API setup and ordinary token refresh do not open this listener. For bridged
containers whose LAN address differs from the container address, configure `allowed_hosts` in the driver's
`OAuthCallbackOptions` with the browser-facing hostname or IP. Multiple integration processes sharing a host
need separate callback ports or must authorize one at a time.

The beta shortens OneCTA entity IDs to allow sensor widgets to fit the Remote's ID limit. Existing
OneCTA entities must be re-added and their references in activities and pages updated when testing
this beta. Local entity IDs are unchanged. Keep a Remote backup before testing if you plan to return
to the previous release.

Cloud polling uses one account request for all units. Choose the balance between sensor freshness and
calls available for control:

| Profile | Poll interval | Estimated actions per day |
| --- | --- | --- |
| Conservative (default) | 15 minutes | 100 |
| Balanced | 10 minutes | 50 |
| Aggressive | 8 minutes | 20 |
| Adaptive | 5 minutes when any unit is on; 30 minutes when all are off | Depends on time on |

Estimates assume continuous polling against Daikin's 200-call daily quota and one call per action.
Some actions use multiple calls; reconnects and other clients using the same quota can reduce the allowance.
The profile is saved per account; configurations without a profile use Conservative (15 minutes).
These are estimates, not enforced daily action limits.

Adaptive uses the power state of all units in the account, including units enabled but temporarily idle.
Unknown power states use the 5-minute interval until confirmed off. Commands through this integration
reschedule polling using the acknowledged power state; changes made elsewhere can take up to 30 minutes
to appear while all units are off. Adaptive polling uses approximately `48 + (10 × hours with any unit on)`
calls per 24 hours: 128 calls at 8 hours on, or 168 at 12 hours on. Continuous operation uses 288 polling
calls and exceeds the allowance. Adaptive does not track or reserve quota; existing rate-limit backoff
still applies.

Successful commands update the
Remote after Daikin acknowledges them; later polling reconciles changes made elsewhere. Rate-limit responses
are respected, and the integration avoids immediately polling stale cloud data after commands. Daikin API
limits can still be reached through frequent commands or other applications using the same credentials.

Access and refresh tokens are stored locally, refreshed automatically, and saved when Daikin rotates them.
If access is revoked, select the account and **Update OAuth authorization** in integration setup and sign in again. Keep the integration's
configuration and configuration backups private because they contain connection credentials and tokens.

**Update information for selected device** changes the account name and cloud polling profile without signing in again.

Multiple local controllers and OneCTA accounts can coexist. The saved connection method determines how each
entry connects after setup or restart. Local entity IDs are preserved.

## Run from source

Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

```sh
uv sync --group dev
uv run python intg-daikin/driver.py
```

Useful environment variables:

| Variable | Purpose |
| --- | --- |
| `UC_CONFIG_HOME` | Persistent configuration directory |
| `UC_LOG_LEVEL` | Integration log level; default `INFO` |
| `UC_INTEGRATION_INTERFACE` | Bind address; default `0.0.0.0` |
| `UC_INTEGRATION_HTTP_PORT` | Integration port; default `9090` |
| `UC_DISABLE_MDNS_PUBLISH` | Disable integration advertisement if set to `true` |
| `DAIKIN_ONECTA_CLIENT_ID` | Optional OneCTA application Client ID for setup |
| `DAIKIN_ONECTA_CLIENT_SECRET` | Optional OneCTA application Client Secret for setup |

## Docker

```sh
docker build -t uc-intg-daikin .
docker run --rm --network host -v "$PWD/config:/config" uc-intg-daikin
```

Host networking lets discovery broadcasts reach local controllers on Linux. Use a persistent `/config`
volume. For development with the UC Core Simulator, run `docker compose -f dev/docker-compose.yml up --build`.

## Development and packaging

```sh
uv run ruff check intg-daikin tests
uv run ruff format --check intg-daikin tests
uv run ty check
uv run pytest
```

Tests use real framework entities and both libraries' data models with isolated network calls. They cover
local credentials, framework OAuth routing and refresh-token rotation, transport selection, cloud account
polling, capability detection, command validation, zones, discovery, and connection recovery. They do not replace testing on a controller and Remote.

The entry point is `intg-daikin/driver.py`. The abstract `Device` subclasses `ExternalClientDevice` and owns
session cleanup, serialization, and connection recovery. `LocalDevice` and `CloudDevice` implement its
transport hooks. `create_device()` selects the implementation from the persisted `connection_method`.
Entities consume the `UnitDevice` protocol and normalized `ControllerState`, without accessing either API
client. OneCTA units share their account's session, token manager, polling cycle, and command lock.

The integration pins ucapi-framework 1.13.0. OAuth renewal uses `apply_oauth_configuration(restart=True)`
to drain existing work before saving credentials and rebuild active clients afterward. A reconnect failure
after saving does not require another sign-in, and standby defers reconnection until wake. Entities publish
attribute dictionaries through `update()`, benefiting from the framework's change filtering and sensor
value/unit pairing without mutating registered attributes before publication.

The release workflow uses the shared integration builder and collects both libraries' controller modules.
For a local executable:

```sh
uv run pyinstaller --onefile --name uc-intg-daikin --collect-all pydaikin --collect-all daikin_onecta intg-daikin/driver.py
```

Keep `driver.json` alongside the executable. Integration sources retain the MPL-2.0 license;
pydaikin is GPL-3.0-or-later and daikin-onecta is MIT-licensed. Dependency license information and generation instructions are in
[docs/licenses.md](docs/licenses.md).
