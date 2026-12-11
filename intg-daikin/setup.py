"""Validate local controllers and persist their stable identity and credentials."""

import logging
from typing import Any
from urllib.parse import unquote

import aiohttp
from aiohttp.web_exceptions import HTTPForbidden, HTTPUnauthorized
from pydaikin.exceptions import DaikinException, DaikinUnsupportedError
from ucapi import IntegrationSetupError, RequestUserInput, SetupError
from ucapi_framework import BaseSetupFlow

from const import DeviceConfig
from device import open_client

_LOG = logging.getLogger(__name__)


def connection_fields() -> list[dict]:
    """Credentials are optional; password selects SKYFi, key selects BRP072C."""
    return [
        {"id": "password", "label": {"en": "SKYFi password (optional)"}, "field": {"password": {"value": ""}}},
        {"id": "key", "label": {"en": "API key (optional)"}, "field": {"password": {"value": ""}}},
        {
            "id": "poll_interval",
            "label": {"en": "Poll interval (seconds)"},
            "field": {"number": {"value": 15, "min": 5, "max": 300}},
        },
    ]


class DeviceSetupFlow(BaseSetupFlow[DeviceConfig]):
    """Use the same validation for discovered and manually entered controllers."""

    def get_manual_entry_form(self) -> RequestUserInput:
        return RequestUserInput(
            {"en": "Daikin local controller"},
            [
                {"id": "name", "label": {"en": "Name (optional)"}, "field": {"text": {"value": ""}}},
                {"id": "address", "label": {"en": "IP address or hostname"}, "field": {"text": {"value": ""}}},
                *connection_fields(),
            ],
        )

    def get_additional_discovery_fields(self) -> list[dict]:
        return connection_fields()

    async def query_device(self, input_values: dict[str, Any]) -> DeviceConfig | SetupError | RequestUserInput:
        address = str(input_values.get("address", "")).strip()
        if not address or "://" in address or "/" in address:
            return self.get_manual_entry_form()
        try:
            interval = int(input_values.get("poll_interval", 15))
            if not 5 <= interval <= 300:
                return self.get_manual_entry_form()
        except TypeError, ValueError:
            return self.get_manual_entry_form()
        password = str(input_values.get("password", ""))
        key = str(input_values.get("key", "")).strip()
        if password and key:
            return self.get_manual_entry_form()
        config = DeviceConfig("", str(input_values.get("name", "")).strip(), address, password, key, interval)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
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
