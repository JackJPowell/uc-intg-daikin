"""pydaikin lifecycle, serialized commands and polling for framework entities."""

import asyncio
import logging
import math
from abc import abstractmethod
from asyncio import AbstractEventLoop
from typing import Any

import aiohttp
from ucapi_framework import BaseConfigManager, BaseIntegrationDriver, ExternalClientDevice

from const import DeviceConfig
from model import ControllerState, UnitDevice

_LOG = logging.getLogger(__name__)


def number(value: Any) -> float | None:
    """Discard protocol placeholders and non-finite measurements."""
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except ValueError, TypeError:
        return None


class Device(ExternalClientDevice):
    """Abstract lifecycle and command interface for both Daikin connection methods."""

    def __init__(
        self,
        device_config: DeviceConfig,
        loop: AbstractEventLoop | None = None,
        config_manager: BaseConfigManager | None = None,
        driver: BaseIntegrationDriver | None = None,
    ):
        super().__init__(
            device_config,
            loop,
            config_manager=config_manager,
            driver=driver,
            watchdog_interval=5,
            max_reconnect_attempts=0,
        )
        self._session: aiohttp.ClientSession | None = None
        self._poll_task: asyncio.Task | None = None
        self._healthy = False
        self._io_lock = asyncio.Lock()

    @property
    def identifier(self) -> str:
        return self.device_config.identifier

    @property
    def name(self) -> str:
        return self.device_config.name

    @property
    def address(self) -> str:
        return self.device_config.address

    @property
    def log_id(self) -> str:
        return self.name

    @property
    @abstractmethod
    def data(self) -> ControllerState:
        """Return normalized state and supported controls."""

    @property
    def subscription_device(self) -> Device:
        return self

    @property
    def entity_devices(self) -> list[UnitDevice]:
        return [self]

    @abstractmethod
    async def open(self, session: aiohttp.ClientSession) -> Any:
        """Open the selected transport and fetch its initial state."""

    @abstractmethod
    async def refresh(self) -> None:
        """Fetch current transport state."""

    @abstractmethod
    async def send(self, action: str, *args: Any, **kwargs: Any) -> None:
        """Execute a normalized command."""

    async def create_client(self) -> Any:
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30),
            headers={
                "Authorization": aiohttp.encode_basic_auth(self.device_config.username, self.device_config.password)
            }
            if self.device_config.connection_method == "local" and self.device_config.username
            else None,
        )
        try:
            return await self.open(self._session)
        except BaseException:
            await self._session.close()
            self._session = None
            raise

    async def connect_client(self) -> None:
        self._healthy = True
        self._poll_task = asyncio.create_task(self._poll())
        self.push_update()

    def check_client_connected(self) -> bool:
        return self._client is not None and self._healthy and self._session is not None and not self._session.closed

    async def disconnect_client(self) -> None:
        self._healthy = False
        try:
            await self._stop_worker(self._poll_task)
            self._poll_task = None
            async with self._io_lock:
                await self.close_transport()
        finally:
            await self.cleanup_resources()

    async def cleanup_resources(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _refresh(self) -> None:
        async with asyncio.timeout(45):
            await self.refresh()
        self.push_update()

    async def _poll(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.poll_interval)
                async with self._io_lock:
                    await self._refresh()
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.warning("[%s] Poll failed; framework will reconnect", self.log_id, exc_info=True)
            self._healthy = False

    @property
    def poll_interval(self) -> float:
        return self.device_config.poll_interval

    async def close_transport(self) -> None:
        """Override when the library owns resources besides the shared session."""

    async def execute(self, action: str, *args: Any, **kwargs: Any) -> None:
        """Serialize reads and writes, then publish confirmed or acknowledged state."""
        async with self._io_lock:
            if not self.is_connected:
                raise ConnectionError("Daikin controller is unavailable")
            try:
                async with asyncio.timeout(60):
                    await self.send(action, *args, **kwargs)
                    await self.after_command()
            except aiohttp.ClientError, OSError, TimeoutError:
                self._healthy = False
                raise

    async def after_command(self) -> None:
        await self._refresh()


def create_device(
    device_config: DeviceConfig,
    loop: AbstractEventLoop | None = None,
    config_manager: BaseConfigManager | None = None,
    driver: BaseIntegrationDriver | None = None,
) -> Device:
    """Select the implementation solely from the persisted connection method."""
    from const import ConnectionMethod
    from local import LocalDevice
    from onecta import CloudDevice

    method = ConnectionMethod(device_config.connection_method)
    implementation = LocalDevice if method == ConnectionMethod.LOCAL else CloudDevice
    return implementation(device_config, loop, config_manager, driver)
