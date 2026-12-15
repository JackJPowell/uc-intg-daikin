"""Validate local controllers and persist their stable identity and credentials."""

import logging
import os
import time
from typing import Any
from urllib.parse import unquote, urlsplit

import aiohttp
from aiohttp.web_exceptions import HTTPForbidden, HTTPUnauthorized
from daikin_onecta import (
    OnectaAuthenticationError,
    OnectaClient,
    OnectaRateLimitError,
    OnectaRequestError,
    get_account_id,
)
from pydaikin.exceptions import DaikinException, DaikinUnsupportedError
from ucapi import IntegrationSetupError, RequestUserInput, SetupError, UserDataResponse
from ucapi_framework import BaseSetupFlow

from const import ConnectionMethod, DeviceConfig
from local import open_client
from oauth import DEFAULT_REDIRECT, Authorization, TokenManager

_LOG = logging.getLogger(__name__)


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
        self._authorization: Authorization | None = None
        self._cloud_config: DeviceConfig | None = None
        self._cloud_retry_until = 0.0

    async def handle_driver_setup(self, msg):
        # The framework's default dispatcher logs the entire UserDataResponse
        # at DEBUG. Route it directly so credentials and callback codes stay private.
        if isinstance(msg, UserDataResponse):
            return await self._handle_user_data_response(msg)
        self._authorization = None
        self._cloud_config = None
        return await super().handle_driver_setup(msg)

    async def get_pre_discovery_screen(self) -> RequestUserInput:
        self._authorization = None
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
        method = msg.input_values.get("connection_method")
        if method not in (ConnectionMethod.LOCAL, ConnectionMethod.ONECTA):
            return await self.get_pre_discovery_screen()
        self._pre_discovery_data = {"connection_method": method}
        if method == ConnectionMethod.ONECTA:
            # Cloud discovery uses the authenticated account, never local UDP.
            return await self._handle_manual_entry()
        return None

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
                                "your OneCTA app. Register the return address below. Daikin requires a Client ID and Client Secret; "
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
                {
                    "id": "redirect_uri",
                    "label": {"en": "Registered return address (Redirect URI)"},
                    "field": {"text": {"value": os.getenv("DAIKIN_ONECTA_REDIRECT_URI", DEFAULT_REDIRECT)}},
                },
            ],
        )

    def _authorization_form(self, error: str = "") -> RequestUserInput:
        assert self._authorization is not None
        return RequestUserInput(
            {"en": "Authorize OneCTA cloud access"},
            [
                {
                    "id": "info",
                    "label": {"en": "Open this link and sign in with Daikin"},
                    "field": {
                        "label": {
                            "value": {
                                "en": (error + " " if error else "")
                                + self._authorization.url
                                + "\n\nGrant access, then copy the entire "
                                "return URL from your browser's address bar and paste it below, including code and state. "
                                "The return page may say it cannot connect; the URL still completes sign-in here. "
                                "Use the browser configurator for this step."
                            }
                        }
                    },
                },
                {
                    "id": "response_url",
                    "label": {"en": "Complete return URL after Daikin sign-in"},
                    "field": {"password": {"value": ""}},
                },
            ],
        )

    def get_manual_entry_form(self) -> RequestUserInput:
        selected = self.selected_config_entry
        method = (
            selected.connection_method
            if selected
            else self._pre_discovery_data.get("connection_method", ConnectionMethod.LOCAL)
        )
        if method == ConnectionMethod.ONECTA:
            return self._cloud_credentials_form()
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
        if method == ConnectionMethod.ONECTA or self._cloud_config is not None:
            return await self._query_cloud(input_values)
        if method != ConnectionMethod.LOCAL:
            return await self.get_pre_discovery_screen()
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

    async def _query_cloud(self, values: dict[str, Any]) -> DeviceConfig | SetupError | RequestUserInput:
        if time.time() < self._cloud_retry_until:
            return self._cloud_retry_form()
        if self._authorization is None and not (self._cloud_config and self._cloud_config.token):
            selected = self.selected_config_entry
            client_id = str(
                values.get("client_id")
                or (selected.client_id if selected else "")
                or os.getenv("DAIKIN_ONECTA_CLIENT_ID", "")
            ).strip()
            secret = str(
                values.get("client_secret")
                or (selected.client_secret if selected else "")
                or os.getenv("DAIKIN_ONECTA_CLIENT_SECRET", "")
            ).strip()
            redirect_uri = str(
                values.get("redirect_uri") or os.getenv("DAIKIN_ONECTA_REDIRECT_URI", DEFAULT_REDIRECT)
            ).strip()
            uri = urlsplit(redirect_uri)
            if (
                not client_id
                or not secret
                or uri.scheme not in ("http", "https")
                or not uri.netloc
                or uri.query
                or uri.fragment
            ):
                return self._cloud_credentials_form("Enter the Client ID, Client Secret and registered return address.")
            self._cloud_config = DeviceConfig(
                "",
                str(values.get("name") or "Daikin OneCTA"),
                "",
                poll_interval=900,
                connection_method=ConnectionMethod.ONECTA,
                client_id=client_id,
                client_secret=secret,
                redirect_uri=redirect_uri,
            )
            self._authorization = Authorization(client_id, redirect_uri)
            return self._authorization_form()
        assert self._cloud_config is not None
        config = self._cloud_config
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                tokens = TokenManager(config, session)
                if not config.token:
                    assert self._authorization is not None
                    try:
                        code = self._authorization.code(str(values.get("response_url", "")))
                    except ValueError as error:
                        self._authorization = Authorization(config.client_id, config.redirect_uri)
                        return self._authorization_form(str(error))
                    await tokens.exchange(code)
                client = OnectaClient(session, tokens.access_token)
                gateways = await client.get_gateway_devices()
                if not any(gateway.management_points_by_type("climateControl") for gateway in gateways):
                    self._authorization = None
                    self._cloud_config = None
                    return self._cloud_credentials_form(
                        "No climate units were found. Use the same account as the OneCTA app."
                    )
                config.identifier = "onecta_" + get_account_id(config.token["access_token"])
            self._authorization = None
            self._cloud_config = None
            return config
        except OnectaAuthenticationError:
            self._authorization = None
            self._cloud_config = None
            return self._cloud_credentials_form(
                "Daikin authorization failed. Check your application credentials and sign in again."
            )
        except OnectaRateLimitError as error:
            self._cloud_retry_until = time.time() + max(60, error.retry_after or 900)
            return self._cloud_retry_form()
        except OnectaRequestError, aiohttp.ClientError, TimeoutError:
            return self._cloud_retry_form()
        except ValueError:
            self._authorization = None
            self._cloud_config = None
            return self._cloud_credentials_form(
                "Daikin did not return usable authorization details. Please sign in again."
            )

    def _cloud_retry_form(self) -> RequestUserInput:
        return RequestUserInput(
            {"en": "OneCTA cloud is temporarily unavailable"},
            [
                {
                    "id": "retry",
                    "label": {"en": "Try again"},
                    "field": {
                        "label": {
                            "value": {
                                "en": "Daikin could not be reached or is limiting requests. Wait before continuing to try again."
                            }
                        }
                    },
                },
            ],
        )
