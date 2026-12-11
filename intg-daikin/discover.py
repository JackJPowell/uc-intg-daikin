"""Run pydaikin UDP discovery without blocking the integration event loop."""

import asyncio

from pydaikin.discovery import Discovery, is_unsupported
from ucapi_framework import DiscoveredDevice
from ucapi_framework.discovery import BaseDiscovery


class DeviceDiscovery(BaseDiscovery):
    """Discover local controllers on UDP 30000/30050."""

    def _scan(self) -> list[DiscoveredDevice]:
        discovery = Discovery()
        discovery.sock.settimeout(self.timeout)
        try:
            return [
                DiscoveredDevice(
                    identifier=item["mac"], name=item.get("name") or "Daikin", address=item["ip"], extra_data=item
                )
                for item in discovery.poll()
                if not is_unsupported(item)
            ]
        finally:
            discovery.sock.close()

    async def discover(self) -> list[DiscoveredDevice]:
        self._discovered_devices = await asyncio.to_thread(self._scan)
        return self.devices
