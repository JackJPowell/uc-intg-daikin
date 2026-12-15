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
| All operating modes, including dry | Mode select |
| Fan speed and swing | Separate selects, plus climate fan commands |
| None, away/holiday, eco, boost | Preset select |
| Unit power and streamer air purifier | Switches |
| AirBase/SKYFi zones | One switch per configured zone |
| Zone target temperatures, when temperature tables are available | One climate per zone |
| Inside/outside temperature, current/target humidity, compressor frequency | Sensors |
| Heating/cooling consumption, energy today, compressor power and energy | Sensors |
| Demand control | Enable switch, manual/auto select, 40–100% power limit number |

UC's climate API has no dry state or swing/preset controls. Dry appears as `UNKNOWN` on the climate entity;
the mode select reports and controls it explicitly. Selects also provide fan control on Remote versions whose
climate UI does not expose fan controls. Local temperatures use Celsius; cloud climate entities use the unit reported by OneCTA.
Temperature sensor display conversion is handled by the Remote. Target steps come from pydaikin, including its whole-degree fallback detection.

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

### Local API

Select a discovered controller or enter its IP address/hostname. Enter a username and password if the local
controller requires HTTP authentication, a password alone for SKYFi, or a local API key where required.
Leave credentials blank for controllers that do not need them. Choose a polling interval
(5–300 seconds, default 15) and add the desired entities.

A username/password pair uses HTTP Basic authentication. A password without a username selects pydaikin's
SKYFi connection. The local API key is separate from OneCTA authorization.

Local discovery uses UDP port 30000 on the integration host and port 30050 on the controller. Manual entry
is useful across subnets. Local access uses HTTP, HTTPS for BRP072C, or port 2000 for SKYFi.

### OneCTA cloud

Like the Home Assistant integration, OneCTA uses OAuth application credentials and browser authorization,
rather than a cloud API key or your account password.

1. Sign in at [Daikin's developer portal](https://developer.cloud.daikineurope.com) with the same login method
   and account used in the OneCTA app, and create an application.
2. Register `http://localhost:8765/onecta/callback` as the application's Redirect URI. You can use another
   registered return address if needed; it must exactly match the address entered in setup.
3. Enter the application's Client ID and Client Secret in setup.
4. Open the authorization link, sign in on Daikin's website, and grant access.
5. After Daikin redirects your browser, copy the **entire return URL** from its address bar into the setup
   form, including `code` and `state`. The return page may say it cannot connect; this is expected because
   the integration reads the pasted URL instead of running a callback server. No extra port needs opening.
6. Finish setup and select the desired units and entities. You add the account once; all its climate units
   share the same connection and polling cycle.

The Client ID and Client Secret are application credentials, not your OneCTA account password. Operators can
supply them with `DAIKIN_ONECTA_CLIENT_ID` and `DAIKIN_ONECTA_CLIENT_SECRET` so they do not need to be typed
in setup. `DAIKIN_ONECTA_REDIRECT_URI` can supply a different registered return address.

Cloud polling runs every 15 minutes, with one account request for all units. Successful commands update the
Remote after Daikin acknowledges them; later polling reconciles changes made elsewhere. Rate-limit responses
are respected, and the integration avoids immediately polling stale cloud data after commands. Daikin API
limits can still be reached through frequent commands or other applications using the same credentials.

Access and refresh tokens are stored locally, refreshed automatically, and saved when Daikin rotates them.
If access is revoked, update the account through integration setup and sign in again. Keep the integration's
configuration and configuration backups private because they contain connection credentials and tokens.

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
| `DAIKIN_ONECTA_REDIRECT_URI` | Optional registered OAuth return address |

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
local credentials, OAuth state validation and refresh-token rotation, transport selection, cloud account
polling, capability detection, command validation, zones, discovery, and connection recovery. They do not replace testing on a controller and Remote.

The entry point is `intg-daikin/driver.py`. The abstract `Device` subclasses `ExternalClientDevice` and owns
session cleanup, serialization, and connection recovery. `LocalDevice` and `CloudDevice` implement its
transport hooks. `create_device()` selects the implementation from the persisted `connection_method`.
Entities consume the `UnitDevice` protocol and normalized `ControllerState`, without accessing either API
client. OneCTA units share their account's session, token manager, polling cycle, and command lock.

The release workflow uses the shared integration builder and collects both libraries' controller modules.
For a local executable:

```sh
uv run pyinstaller --onefile --name uc-intg-daikin --collect-all pydaikin --collect-all daikin_onecta intg-daikin/driver.py
```

Keep `driver.json` alongside the executable. Integration sources retain the MPL-2.0 license;
pydaikin is GPL-3.0-or-later and daikin-onecta is MIT-licensed. Dependency license information and generation instructions are in
[docs/licenses.md](docs/licenses.md).
