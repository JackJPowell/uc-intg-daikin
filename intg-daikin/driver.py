"""Daikin integration entry point for Unfolded Circle Remote Two/3."""

import asyncio
from typing import cast

from ucapi_framework import BaseConfigManager, BaseIntegrationDriver, OAuthCallbackOptions, get_config_path

from const import DeviceConfig
from device import Device, create_device
from discover import DeviceDiscovery
from entities import create_entities
from setup import DeviceSetupFlow


async def main() -> None:
    """Register configured controllers and start the integration API."""
    BaseIntegrationDriver.configure_logging()

    driver: BaseIntegrationDriver[Device, DeviceConfig] = BaseIntegrationDriver(
        device_class=cast(type[Device], create_device),
        entity_classes=[create_entities],
        require_connection_before_registry=True,
        driver_id="daikin",
        oauth_callbacks=OAuthCallbackOptions(integration_name="Daikin OneCTA"),
    )
    driver.config_manager = BaseConfigManager(
        get_config_path(driver.api.config_dir_path),
        driver.on_device_added,
        driver.on_device_removed,
        config_class=DeviceConfig,
    )
    await driver.register_all_configured_devices()
    setup_handler = DeviceSetupFlow.create_handler(driver, discovery=DeviceDiscovery(timeout=1))
    await driver.api.init("driver.json", setup_handler)
    try:
        await driver.run()
    finally:
        await driver.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
