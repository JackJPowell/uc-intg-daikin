"""Validate local controllers and persist their stable identity and credentials."""

import logging
import os
import re
import time
from dataclasses import replace
from typing import Any
from urllib.parse import unquote, urlencode

import aiohttp
from aiohttp.web_exceptions import HTTPForbidden, HTTPUnauthorized
from daikin_onecta import (
    OnectaClient,
    OnectaRateLimitError,
    get_account_id,
)
from pydaikin.exceptions import DaikinException, DaikinUnsupportedError
from ucapi import IntegrationSetupError, RequestUserInput, SetupError, UserDataResponse
from ucapi_framework import (
    BaseSetupFlow,
    MigrationData,
    OAuthCallbackError,
    OAuthCallbackResult,
    OAuthCallbackSession,
    create_entity_id,
)

from const import CLOUD_POLLING_PROFILES, DEFAULT_CLOUD_POLLING_PROFILE, ConnectionMethod, DeviceConfig
from local import open_client
from oauth import AUTHORIZE_URL, SCOPES, exchange_code
from onecta import CloudDevice, CloudUnit

_LOG = logging.getLogger(__name__)


def _release_version(value: str) -> tuple[int, int, int] | None:
    """Read release numbers, including tagged and prerelease driver versions."""
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", value.strip())
    if match is None:
        return None
    return int(match[1]), int(match[2]), int(match[3])


class NoCloudClimateUnits(ValueError):
    """Sign-in succeeded, but the account has nothing supported to add."""


def connection_fields() -> list[dict]:
    """Credentials are optional; password selects SKYFi, key selects BRP072C."""
    return [
        {"id": "username", "label": {"en": "Local username (optional)"}, "field": {"text": {"value": ""}}},
        {
            "id": "password",
            "label": {"en": "Local password / SKYFi password (optional)"},
            "field": {"password": {"value": ""}},
        },
        {"id": "key", "label": {"en": "API key (optional)"}, "field": {"password": {"value": ""}}},
        {
            "id": "poll_interval",
            "label": {"en": "Poll interval (seconds)"},
            "field": {"number": {"value": 15, "min": 5, "max": 300}},
        },
    ]


class DeviceSetupFlow(BaseSetupFlow[DeviceConfig]):
    """Use the same validation for discovered and manually entered controllers."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._cloud_config: DeviceConfig | None = None
        self._cloud_retry_until = 0.0
        self._cloud_setup_message: str | None = None

    async def is_migration_required(self, previous_version: str) -> bool:
        """Versions through 0.4.1 used unbounded OneCTA unit identifiers."""
        version = _release_version(previous_version)
        return version is not None and version <= (0, 4, 1)

    async def get_migration_data(self, previous_version: str, current_version: str) -> MigrationData:
        """Replace legacy OneCTA entity references using the cached gateway inventory."""
        data: MigrationData = {"previous_driver_id": "daikin", "new_driver_id": "daikin", "entity_mappings": []}
        current = _release_version(current_version)
        if not await self.is_migration_required(previous_version) or current is None or current < (0, 5, 0):
            return data

        for config in self.config.all():
            if config.connection_method != ConnectionMethod.ONECTA:
                continue
            device = self.driver.get_device(config.identifier) if self.driver else None
            if not isinstance(device, CloudDevice) or not device.gateways:
                raise ValueError("Connect the configured OneCTA accounts before retrying migration.")
            entity_ids = sorted(self.driver.get_entity_ids_for_device(config.identifier))
            for gateway in device.gateways:
                for point in gateway.management_points:
                    if point.climate_control is None:
                        continue
                    unit = CloudUnit(device, gateway.id, point.embedded_id)
                    identifier = unit.device_config.identifier
                    legacy_identifier = f"{config.identifier}.{gateway.mac_address or gateway.id}_{point.embedded_id}"
                    mapped = False
                    for entity_id in entity_ids:
                        entity_type, _, unit_id = entity_id.partition(".")
                        if unit_id != identifier and not unit_id.startswith(identifier + "."):
                            continue
                        suffix = unit_id[len(identifier) :].removeprefix(".")
                        data["entity_mappings"].append(
                            {
                                "previous_entity_id": create_entity_id(entity_type, legacy_identifier, suffix),
                                "new_entity_id": entity_id,
                            }
                        )
                        mapped = True
                    if not mapped:
                        raise ValueError("Wait for OneCTA entities to become available before retrying migration.")
        return data

    async def get_pre_discovery_screen(self) -> RequestUserInput | None:
        if self.selected_config_entry:
            return None
        self._cloud_config = None
        return RequestUserInput(
            {"en": "How would you like to connect to Daikin?"},
            [
                {
                    "id": "connection_method",
                    "label": {"en": "Connection method"},
                    "field": {
                        "dropdown": {
                            "value": ConnectionMethod.LOCAL,
                            "items": [
                                {
                                    "id": ConnectionMethod.LOCAL,
                                    "label": {"en": "Local API — connect over your home network"},
                                },
                                {"id": ConnectionMethod.ONECTA, "label": {"en": "OneCTA — cloud-based connection"}},
                            ],
                        }
                    },
                },
                {
                    "id": "info",
                    "label": {"en": "Choose the connection your unit supports"},
                    "field": {
                        "label": {
                            "value": {
                                "en": "Local connections can use a username/password or API key. OneCTA connects through "
                                "Daikin's cloud and requires internet access and a Daikin developer application."
                            }
                        }
                    },
                },
            ],
        )

    async def handle_pre_discovery_response(self, msg: UserDataResponse):
        method = self._pre_discovery_data.get("connection_method")
        if method not in (ConnectionMethod.LOCAL, ConnectionMethod.ONECTA):
            return await self.get_pre_discovery_screen()
        if method == ConnectionMethod.ONECTA:
            if "connection_method" in msg.input_values:
                return self._cloud_credentials_form()
            client_id, secret = self._client_credentials()
            if not client_id or not secret:
                return self._cloud_credentials_form(
                    "Enter the Client ID and Client Secret for your Daikin application."
                )
            if self._pre_discovery_data.get("cloud_polling_profile") not in CLOUD_POLLING_PROFILES:
                return self._cloud_polling_form()
        return None

    def _cloud_polling_field(self, profile: str = DEFAULT_CLOUD_POLLING_PROFILE) -> dict:
        return {
            "id": "cloud_polling_profile",
            "label": {"en": "Cloud polling"},
            "field": {
                "dropdown": {
                    "value": profile if profile in CLOUD_POLLING_PROFILES else DEFAULT_CLOUD_POLLING_PROFILE,
                    "items": [
                        {
                            "id": key,
                            "label": {
                                "en": (
                                    f"{label} — 5 min when any unit is on, 30 min when all are off"
                                    if key == "adaptive"
                                    else f"{label} — poll every {interval / 60:g} min, about {actions} actions/day"
                                )
                            },
                        }
                        for key, (label, interval, actions) in CLOUD_POLLING_PROFILES.items()
                    ],
                }
            },
        }

    def _cloud_polling_form(self) -> RequestUserInput:
        return RequestUserInput(
            {"en": "Choose your OneCTA polling frequency"},
            [
                self._cloud_polling_field(),
                {
                    "id": "info",
                    "label": {"en": "Polling and actions share the daily allowance"},
                    "field": {
                        "label": {
                            "value": {
                                "en": "Daikin allows 200 API calls per day. Faster polling leaves fewer calls for "
                                "control. Action estimates assume continuous polling and one call per action; "
                                "some actions use multiple calls, and reconnects or other clients may use calls too. "
                                "One poll updates all units in this account. Adaptive usage depends on time on; "
                                "continuous operation exceeds the allowance. External power changes can take "
                                "30 minutes to appear while all units are off."
                            }
                        }
                    },
                },
            ],
        )

    def _client_credentials(self) -> tuple[str, str]:
        return (
            str(self._pre_discovery_data.get("client_id") or os.getenv("DAIKIN_ONECTA_CLIENT_ID", "")).strip(),
            str(self._pre_discovery_data.get("client_secret") or os.getenv("DAIKIN_ONECTA_CLIENT_SECRET", "")).strip(),
        )

    def _cloud_credentials_form(self, error: str = "") -> RequestUserInput:
        return RequestUserInput(
            {"en": "Connect to Daikin OneCTA cloud"},
            [
                {
                    "id": "info",
                    "label": {"en": "Sign in with Daikin"},
                    "field": {
                        "label": {
                            "value": {
                                "en": error
                                or "Create an application at https://developer.cloud.daikineurope.com using the same login as "
                                "your OneCTA app. Register https://connect.unfurled.link/oauth/callback as the return address. "
                                "Daikin requires a Client ID and Client Secret; "
                                "a cloud API key cannot be used. You will sign in on Daikin's website next."
                            }
                        }
                    },
                },
                {
                    "id": "name",
                    "label": {"en": "Account name (optional)"},
                    "field": {"text": {"value": "Daikin OneCTA"}},
                },
                {
                    "id": "client_id",
                    "label": {"en": "OAuth Client ID"},
                    "field": {"text": {"value": os.getenv("DAIKIN_ONECTA_CLIENT_ID", "")}},
                },
                {"id": "client_secret", "label": {"en": "OAuth Client Secret"}, "field": {"password": {"value": ""}}},
            ],
        )

    async def requires_oauth(self) -> bool:
        return self._pre_discovery_data.get("connection_method") == ConnectionMethod.ONECTA

    async def prepare_oauth(self, selected_config: DeviceConfig | None) -> None:
        self._cloud_setup_message = None
        if time.time() < self._cloud_retry_until:
            raise OAuthCallbackError("Daikin is limiting requests. Wait before restarting sign-in.")
        if self.oauth_reauthorization:
            if selected_config is None or selected_config.connection_method != ConnectionMethod.ONECTA:
                raise OAuthCallbackError("Select a OneCTA account to update authorization.")
            self._cloud_config = replace(selected_config, token={})
        else:
            client_id, secret = self._client_credentials()
            self._cloud_config = DeviceConfig(
                "",
                str(self._pre_discovery_data.get("name") or "Daikin OneCTA"),
                "",
                poll_interval=900,
                connection_method=ConnectionMethod.ONECTA,
                client_id=client_id,
                client_secret=secret,
                cloud_polling_profile=self._pre_discovery_data.get(
                    "cloud_polling_profile", DEFAULT_CLOUD_POLLING_PROFILE
                ),
            )

    async def get_oauth_screen(self) -> RequestUserInput:
        screen = await super().get_oauth_screen()
        if self._cloud_setup_message and self.oauth_error:
            screen.title = {"en": "No supported Daikin devices found"}
            for setting in screen.settings:
                if setting["id"] == "oauth_instructions":
                    setting["label"] = {"en": "Account devices"}
                    setting["field"]["label"]["value"] = {"en": self._cloud_setup_message}
                elif setting["id"] == "oauth_action":
                    setting["field"]["dropdown"]["items"] = [{"id": "restart", "label": {"en": "Sign in again"}}]
        return screen

    async def continue_after_oauth(self, oauth_data: DeviceConfig) -> DeviceConfig | None:
        # New accounts use framework finalization. Reauthorization uses the save
        # hook below because the existing client must restart after the commit.
        return None if self.oauth_reauthorization else oauth_data

    async def discover_devices(self):
        selected = self.selected_config_entry
        if selected and selected.connection_method == ConnectionMethod.ONECTA:
            return []
        return await super().discover_devices()

    async def get_oauth_authorization_url(self, session: OAuthCallbackSession) -> str:
        assert self._cloud_config is not None
        self._cloud_config.redirect_uri = session.redirect_uri
        return (
            AUTHORIZE_URL
            + "?"
            + urlencode(
                {
                    "response_type": "code",
                    "client_id": self._cloud_config.client_id,
                    "redirect_uri": session.redirect_uri,
                    "scope": SCOPES,
                    "state": session.state,
                }
            )
        )

    async def handle_oauth_response(self, result: OAuthCallbackResult) -> DeviceConfig:
        assert self._cloud_config is not None and result.code is not None
        config = replace(self._cloud_config)
        stage = "token exchange"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                config.token = await exchange_code(config, session, result.code)

                async def access_token() -> str:
                    return config.token["access_token"]

                client = OnectaClient(session, access_token)
                stage = "gateway discovery"
                gateways = await client.get_gateway_devices()
                if not any(g.management_points_by_type("climateControl") for g in gateways):
                    self._cloud_setup_message = (
                        "Sign-in succeeded, but this OneCTA account has no "
                        + ("supported air conditioners. " if gateways else "devices. ")
                        + "Nothing was added. Add a supported air conditioner in the OneCTA app, "
                        "then sign in again, or cancel setup. If your devices are in another account, "
                        "sign in with that account instead."
                    )
                    raise NoCloudClimateUnits("No OneCTA climate units were found")
                stage = "account identity validation"
                config.identifier = "onecta_" + get_account_id(config.token["access_token"])
                selected = self.selected_config_entry
                if selected and config.identifier != selected.identifier:
                    _LOG.warning("OneCTA setup account does not match the configured account")
                    raise OAuthCallbackError("Sign in with the configured OneCTA account.")
            return config
        except NoCloudClimateUnits:
            _LOG.info("OneCTA sign-in succeeded, but no supported climate units were found; configuration unchanged")
            raise
        except OnectaRateLimitError as error:
            self._cloud_retry_until = time.time() + max(60, error.retry_after or 900)
            _LOG.warning("OneCTA setup rate limited during %s; wait before restarting sign-in", stage)
            raise
        except Exception as error:
            # Exception text/tracebacks can include tokens, client secrets, or provider bodies.
            status = getattr(error, "status", None)
            _LOG.warning(
                "OneCTA setup failed during %s (%s, HTTP status %s)",
                stage,
                type(error).__name__,
                status if type(status) is int else "unavailable",
            )
            raise

    async def save_oauth_configuration(self, oauth_data: DeviceConfig) -> None:
        result = await self.apply_oauth_configuration([oauth_data], restart=True)
        if result.failed:
            # Authorization is saved. A runtime failure must not trigger another
            # provider exchange or claim the credential commit failed.
            _LOG.warning("OneCTA authorization saved, but runtime application or reconnection failed")

    def get_manual_entry_form(self) -> RequestUserInput:
        selected = self.selected_config_entry
        method = (
            selected.connection_method
            if selected
            else self._pre_discovery_data.get("connection_method", ConnectionMethod.LOCAL)
        )
        if method == ConnectionMethod.ONECTA:
            return RequestUserInput(
                {"en": "Daikin OneCTA account"},
                [
                    {
                        "id": "name",
                        "label": {"en": "Account name"},
                        "field": {"text": {"value": selected.name if selected else "Daikin OneCTA"}},
                    },
                    self._cloud_polling_field(
                        selected.cloud_polling_profile if selected else DEFAULT_CLOUD_POLLING_PROFILE
                    ),
                    {
                        "id": "info",
                        "label": {"en": "Sign-in"},
                        "field": {"label": {"value": {"en": "Use Update OAuth authorization to sign in again."}}},
                    },
                ],
            )
        form = RequestUserInput(
            {"en": "Daikin local controller"},
            [
                {"id": "name", "label": {"en": "Name (optional)"}, "field": {"text": {"value": ""}}},
                {"id": "address", "label": {"en": "IP address or hostname"}, "field": {"text": {"value": ""}}},
                *connection_fields(),
            ],
        )

        if selected and selected.connection_method == ConnectionMethod.LOCAL:
            for setting in form.settings:
                value = getattr(selected, setting["id"], None)
                if value is not None:
                    next(iter(setting["field"].values()))["value"] = value
        return form

    async def prepare_input_from_discovery(self, discovered, additional_input):
        values = await super().prepare_input_from_discovery(discovered, additional_input)
        values["connection_method"] = ConnectionMethod.LOCAL
        return values

    def get_additional_discovery_fields(self) -> list[dict]:
        return connection_fields()

    async def query_device(self, input_values: dict[str, Any]) -> DeviceConfig | SetupError | RequestUserInput:
        selected = self.selected_config_entry
        method = input_values.get("connection_method") or (
            selected.connection_method
            if selected
            else self._pre_discovery_data.get("connection_method", ConnectionMethod.LOCAL)
        )
        if selected and method == ConnectionMethod.ONECTA:
            profile = input_values.get("cloud_polling_profile", selected.cloud_polling_profile)
            if profile not in CLOUD_POLLING_PROFILES:
                return self.get_manual_entry_form()
            return replace(selected, name=str(input_values.get("name") or selected.name), cloud_polling_profile=profile)
        if method != ConnectionMethod.LOCAL:
            return SetupError(IntegrationSetupError.NOT_FOUND)
        address = str(input_values.get("address", "")).strip()
        if not address or "://" in address or "/" in address:
            return self.get_manual_entry_form()
        try:
            interval = int(input_values.get("poll_interval", 15))
            if not 5 <= interval <= 300:
                return self.get_manual_entry_form()
        except TypeError, ValueError:
            return self.get_manual_entry_form()
        username = str(input_values.get("username", "")).strip()
        password = str(input_values.get("password", ""))
        key = str(input_values.get("key", "")).strip()
        if password and key and not username:
            return self.get_manual_entry_form()
        config = DeviceConfig(
            "",
            str(input_values.get("name", "")).strip(),
            address,
            password,
            key,
            interval,
            connection_method=ConnectionMethod.LOCAL,
            username=username,
        )
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15),
                headers={"Authorization": aiohttp.encode_basic_auth(username, password)} if username else None,
            ) as session:
                client = await open_client(config, session)
                try:
                    config.identifier = str(client.mac).lower().replace(":", "").replace("-", "")
                    if not config.identifier:
                        return SetupError(IntegrationSetupError.NOT_FOUND)
                    if not config.name:
                        config.name = unquote(str((client.values or {}).get("name") or f"Daikin ({address})"))
                finally:
                    await client.aclose()
            return config
        except TimeoutError:
            return SetupError(IntegrationSetupError.TIMEOUT)
        except aiohttp.ClientResponseError as error:
            return SetupError(
                IntegrationSetupError.AUTHORIZATION_ERROR
                if error.status in (401, 403)
                else IntegrationSetupError.CONNECTION_REFUSED
            )
        except HTTPForbidden, HTTPUnauthorized:
            return SetupError(IntegrationSetupError.AUTHORIZATION_ERROR)
        except ValueError:
            return SetupError(IntegrationSetupError.NOT_FOUND)
        except DaikinUnsupportedError:
            _LOG.warning("Controller at %s has no supported local control API", address)
            return SetupError(IntegrationSetupError.NOT_FOUND)
        except DaikinException, aiohttp.ClientError, OSError:
            _LOG.warning("Unable to initialize controller at %s", address)
            return SetupError(IntegrationSetupError.CONNECTION_REFUSED)
