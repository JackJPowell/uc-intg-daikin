"""API-independent controller state shared by local and OneCTA devices."""

from dataclasses import dataclass, field
from decimal import Decimal
from math import isfinite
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
    temperature_step: float | None = None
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

    @property
    def target_temperature_step(self) -> float:
        """Use the reported resolution, falling back to the native unit."""
        step = self.temperature_step
        if isinstance(step, (int, float)) and not isinstance(step, bool) and isfinite(step) and step > 0:
            return step
        return 1.0 if self.temperature_unit == "FAHRENHEIT" else 0.5

    @property
    def can_adjust_temperature(self) -> bool:
        """Whether the active mode has a usable, writable target."""
        return (
            self.target_control
            and self.mode in ("hot", "cool", "auto")
            and self.target_temperature is not None
            and all(
                isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)
                for value in (self.target_temperature, self.temperature_min, self.temperature_max)
            )
            and self.temperature_min <= self.target_temperature <= self.temperature_max
        )

    def adjusted_temperature(self, direction: int) -> float:
        """Move the active target by one step without exceeding its limits."""
        if not self.can_adjust_temperature or direction not in (-1, 1):
            raise ValueError("Target temperature cannot be adjusted in the current mode")
        value = Decimal(str(self.target_temperature)) + direction * Decimal(str(self.target_temperature_step))
        return float(max(Decimal(str(self.temperature_min)), min(Decimal(str(self.temperature_max)), value)))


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
