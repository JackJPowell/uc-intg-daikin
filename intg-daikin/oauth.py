"""Daikin provider adapter for framework-managed OAuth token lifecycles."""

import logging
import math
import time

import aiohttp
from ucapi_framework import OAuthReauthorizationRequired

from const import DeviceConfig

AUTHORIZE_URL = "https://idp.onecta.daikineurope.com/v1/oidc/authorize"
TOKEN_URL = "https://idp.onecta.daikineurope.com/v1/oidc/token"
SCOPES = "openid onecta:basic.integration offline_access"
_LOG = logging.getLogger(__name__)


async def exchange_code(config: DeviceConfig, session: aiohttp.ClientSession, code: str) -> dict:
    """Exchange a browser grant; the caller validates the account before saving."""
    token = await _request(
        config, session, {"grant_type": "authorization_code", "code": code, "redirect_uri": config.redirect_uri}
    )
    if not token.get("refresh_token"):
        raise OAuthReauthorizationRequired("Daikin did not grant offline access. Authorize again.")
    return token


async def refresh_token(config: DeviceConfig, session: aiohttp.ClientSession, current: dict) -> dict:
    """Supply normalized Daikin credentials to the framework token manager."""
    if not current.get("refresh_token"):
        raise OAuthReauthorizationRequired("Sign in to OneCTA again.")
    return await _request(config, session, {"grant_type": "refresh_token", "refresh_token": current["refresh_token"]})


async def _request(config: DeviceConfig, session: aiohttp.ClientSession, values: dict) -> dict:
    async with session.post(
        TOKEN_URL,
        data={"client_id": config.client_id, "client_secret": config.client_secret, **values},
        allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=30),
    ) as response:
        payload = await response.json()
        if isinstance(payload, dict) and payload.get("error") in (
            "invalid_grant",
            "invalid_client",
            "unauthorized_client",
        ):
            # Log only known protocol errors, never provider descriptions or credentials.
            _LOG.warning("OneCTA token request rejected: %s (HTTP %s)", payload["error"], response.status)
            raise OAuthReauthorizationRequired("Daikin authorization expired. Sign in again.")
        response.raise_for_status()
    if not isinstance(payload, dict) or (
        not isinstance(payload.get("access_token"), str) or not payload["access_token"].strip()
    ):
        raise ValueError("Daikin returned an invalid token response")
    refresh = payload.get("refresh_token")
    if refresh is not None and (not isinstance(refresh, str) or not refresh.strip()):
        raise ValueError("Daikin returned an invalid refresh token")
    token = payload.copy()
    if payload.get("expires_in") is not None:
        lifetime = float(payload["expires_in"])
        if isinstance(payload["expires_in"], bool) or not math.isfinite(lifetime):
            raise ValueError("Daikin returned an invalid token lifetime")
        token["expires_at"] = time.time() + lifetime
    else:
        token.pop("expires_at", None)
    return token
