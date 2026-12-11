# Daikin integration for Unfolded Circle

Control local Daikin air conditioners with Remote Two/3 using
[ucapi-framework](https://github.com/JackJPowell/ucapi-framework) and
[pydaikin](https://github.com/fredrike/pydaikin). No Home Assistant instance or cloud account is required.

The feature coverage follows [Home Assistant's Daikin integration](https://www.home-assistant.io/integrations/daikin/).
Actual entities depend on the controller's reported capabilities.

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
climate UI does not expose fan controls. All temperatures use Celsius; temperature sensor display conversion
is handled by the Remote. Target steps come from pydaikin, including its whole-degree fallback detection.

Zone switches and climate entities share the same controller state. Zone power commands never change main
system power. Zone temperature changes require system heat/cool mode and remain within ±2 °C of its target;
they can be stored while that zone is disabled. Zones named `-` are omitted.

The streamer switch follows Home Assistant's capability assumption: advanced-mode support does not guarantee
that every controller has a streamer. Energy measurements and estimates have the controller's native update
cadence, which can be hourly. Missing measurements are reported as unknown. Multiple indoor units may report
the same outdoor compressor totals.

## Supported controllers

Controller detection is delegated to pydaikin 2.24.1: BRP069/BRP072 local controllers, API-key BRP072C,
BRP084 with a supported local API, AirBase and password-protected SKYFi. Cloud-only ONECTA adapters without
a local API cannot be controlled. Hardware-specific functionality still needs validation on physical devices.

## Setup

1. Install and start the integration on your Remote or another machine on the controller's network.
2. Add the Daikin integration in the Remote configurator.
3. Select a discovered controller or enter its IP address/hostname manually.
4. Enter an API key or SKYFi password if required; otherwise leave both blank.
5. Choose a polling interval (5–300 seconds, default 15) and add the desired entities.

Multiple controllers can be added through the framework's setup flow. Configuration uses the controller's MAC
address where available, with the library's address fallback for controllers that do not report one.
Credentials are stored in the local integration configuration. UDP discovery uses local port 30000 and
controller port 30050; manual entry is useful across subnets. Controller access uses local HTTP, HTTPS for
BRP072C, or port 2000 for SKYFi. Region changes remain a controller administration operation via the endpoint
linked in the Home Assistant documentation.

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

Tests use real framework entities and pydaikin data models with isolated network calls. They cover capability
selection, command validation, zone synchronization, setup, authentication, discovery, serialization and
connection recovery. They do not replace testing on a controller and Remote.

The entry point is `intg-daikin/driver.py`. `Device` subclasses `ExternalClientDevice`; the framework handles
connection recovery, while the integration owns its aiohttp session and polling task. Commands and polling
share one lock. Entity factories run after connection so unsupported features are not advertised.

The release workflow uses the shared integration builder and collects pydaikin's controller modules.
For a local executable:

```sh
uv run pyinstaller --onefile --name uc-intg-daikin --collect-all pydaikin intg-daikin/driver.py
```

Keep `driver.json` alongside the executable. Integration sources retain the MPL-2.0 license;
pydaikin is GPL-3.0-or-later. Dependency license information and generation instructions are in
[docs/licenses.md](docs/licenses.md).
