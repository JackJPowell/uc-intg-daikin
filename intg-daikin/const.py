"""Configuration and protocol mappings for Daikin local controllers."""

from dataclasses import dataclass, field
from enum import StrEnum


class ConnectionMethod(StrEnum):
    LOCAL = "local"
    ONECTA = "onecta"


@dataclass
class DeviceConfig:
    """Persisted connection details. Credentials stay in the local configuration."""

    identifier: str
    name: str
    address: str
    password: str = field(default="", repr=False)
    key: str = field(default="", repr=False)
    poll_interval: int = 15
    # Absent in older configuration files: keep existing devices local.
    connection_method: str = ConnectionMethod.LOCAL
    username: str = ""
    client_id: str = ""
    client_secret: str = field(default="", repr=False)
    redirect_uri: str = ""
    token: dict = field(default_factory=dict, repr=False)


MODES = {"OFF": "off", "HEAT": "hot", "COOL": "cool", "HEAT_COOL": "auto", "FAN": "fan", "AUTO": "auto"}
MODE_OPTIONS = {"Off": "off", "Heat": "hot", "Cool": "cool", "Auto": "auto", "Fan only": "fan", "Dry": "dry"}
