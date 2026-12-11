"""Configuration and protocol mappings for Daikin local controllers."""

from dataclasses import dataclass


@dataclass
class DeviceConfig:
    """Persisted connection details. Credentials stay in the local configuration."""

    identifier: str
    name: str
    address: str
    password: str = ""
    key: str = ""
    poll_interval: int = 15


MODES = {"OFF": "off", "HEAT": "hot", "COOL": "cool", "HEAT_COOL": "auto", "FAN": "fan", "AUTO": "auto"}
MODE_OPTIONS = {"Off": "off", "Heat": "hot", "Cool": "cool", "Auto": "auto", "Fan only": "fan", "Dry": "dry"}
