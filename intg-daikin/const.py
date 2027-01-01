"""Configuration and protocol mappings for Daikin local controllers."""

from dataclasses import dataclass, field
from enum import StrEnum


class ConnectionMethod(StrEnum):
    LOCAL = "local"
    ONECTA = "onecta"


# Profile ID: (display name, poll interval in seconds, estimated daily actions).
# Adaptive uses its active interval here; its action allowance depends on usage.
CLOUD_POLLING_PROFILES = {
    "conservative": ("Conservative", 900, 100),
    "balanced": ("Balanced", 600, 50),
    "aggressive": ("Aggressive", 480, 20),
    "adaptive": ("Adaptive", 300, None),
}
DEFAULT_CLOUD_POLLING_PROFILE = "conservative"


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
    cloud_polling_profile: str = DEFAULT_CLOUD_POLLING_PROFILE

    @property
    def cloud_poll_interval(self) -> int:
        """Older or unrecognized profiles use the conservative cloud cadence."""
        profile = CLOUD_POLLING_PROFILES.get(
            self.cloud_polling_profile, CLOUD_POLLING_PROFILES[DEFAULT_CLOUD_POLLING_PROFILE]
        )
        return profile[1]


MODES = {"OFF": "off", "HEAT": "hot", "COOL": "cool", "HEAT_COOL": "auto", "FAN": "fan", "AUTO": "auto"}
MODE_OPTIONS = {"Off": "off", "Heat": "hot", "Cool": "cool", "Auto": "auto", "Fan only": "fan", "Dry": "dry"}
