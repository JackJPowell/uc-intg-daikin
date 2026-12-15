"""Attach test entities to a real UC registry before coordinator updates run."""

import asyncio

import pytest
from ucapi import IntegrationAPI
from ucapi_framework.entity import Entity


@pytest.fixture(autouse=True)
def configure_entities(monkeypatch):
    original = Entity.subscribe_to_device

    def subscribe(entity, device):
        entity._api = IntegrationAPI(asyncio.get_running_loop())
        entity._api.configured_entities.add(entity)
        original(entity, device)

    monkeypatch.setattr(Entity, "subscribe_to_device", subscribe)
