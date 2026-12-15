"""API-independent controller state shared by local and OneCTA devices."""

from dataclasses import dataclass, field
from typing import Any, Protocol

from ucapi_framework.device import BaseDeviceInterface

from const import DeviceConfig


@dataclass
class ControllerState:
    """Normalized capabilities and latest measurements for one climate unit."""

    mode: str = "off"
    modes: list[str] = field(default_factory=list)
    power_control: bool = True
    target_control: bool = True
    current_temperature: float | None = None
    target_temperature: float | None = None
    temperature_min: float = 7
    temperature_max: float = 35
    temperature_step: float = 0.5
    temperature_unit: str = "CELSIUS"
    fan_modes: list[str] = field(default_factory=list)
    fan_mode: str = ""
    swing_modes: list[str] = field(default_factory=list)
    swing_mode: str = ""
    presets: list[str] = field(default_factory=lambda: ["None"])
    preset: str = "None"
    streamer_control: bool = False
    streamer: bool = False
    demand_control: bool = False
    demand: dict[str, Any] = field(default_factory=dict)
    measurements: dict[str, float | None] = field(default_factory=dict)
    zones: list = field(default_factory=list)
    zone_temperature_control: bool = False
    zone_temperatures: list[float | None] = field(default_factory=list)


class UnitDevice(Protocol):
    """The entity layer never needs a pydaikin or OneCTA client."""

    @property
    def device_config(self) -> DeviceConfig: ...
    @property
    def subscription_device(self) -> BaseDeviceInterface: ...

    @property
    def is_connected(self) -> bool: ...
    @property
    def log_id(self) -> str: ...
    @property
    def data(self) -> ControllerState: ...
    async def execute(self, action: str, *args: Any, **kwargs: Any) -> None: ...
