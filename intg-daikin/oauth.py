"""Daikin OAuth authorization and refresh tokens; no account passwords are collected."""

import asyncio
import secrets
import time
from collections.abc import Callable
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp
from daikin_onecta import OnectaAuthenticationError

from const import DeviceConfig

AUTHORIZE_URL = "https://idp.onecta.daikineurope.com/v1/oidc/authorize"
TOKEN_URL = "https://idp.onecta.daikineurope.com/v1/oidc/token"
SCOPES = "openid onecta:basic.integration offline_access"
DEFAULT_REDIRECT = "http://localhost:8765/onecta/callback"


class Authorization:
    """Bind a browser authorization response to this setup attempt."""

    def __init__(self, client_id: str, redirect_uri: str):
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.state = secrets.token_urlsafe(32)
        self.created_at = time.monotonic()

    @property
    def url(self) -> str:
        return (
            AUTHORIZE_URL
            + "?"
            + urlencode(
                {
                    "response_type": "code",
                    "client_id": self.client_id,
                    "redirect_uri": self.redirect_uri,
                    "scope": SCOPES,
                    "state": self.state,
                }
            )
        )

    def code(self, response_url: str) -> str:
        """Require the complete callback URL, including the matching state."""
        result = urlsplit(response_url.strip())
        expected = urlsplit(self.redirect_uri)
        query = parse_qs(result.query)
        if time.monotonic() - self.created_at > 600:
            raise ValueError("Sign-in expired. Start again.")
        if (result.scheme, result.netloc, result.path) != (expected.scheme, expected.netloc, expected.path):
            raise ValueError("The sign-in return address does not match.")
        if len(query.get("state", [])) != 1 or not secrets.compare_digest(query["state"][0], self.state):
            raise ValueError("The sign-in response belongs to another setup attempt.")
        if "error" in query or len(query.get("code", [])) != 1:
            raise ValueError("Daikin sign-in was not completed. Start again.")
        return query["code"][0]


class TokenManager:
    """Refresh once per account and persist rotated refresh tokens immediately."""

    def __init__(
        self, config: DeviceConfig, session: aiohttp.ClientSession, save: Callable[[dict], object] | None = None
    ):
        self.config, self.session, self.save = config, session, save
        self._lock = asyncio.Lock()

    async def exchange(self, code: str) -> dict:
        return await self._request(
            {"grant_type": "authorization_code", "code": code, "redirect_uri": self.config.redirect_uri}
        )

    async def access_token(self) -> str:
        async with self._lock:
            token = self.config.token
            if token.get("access_token") and float(token.get("expires_at", 0)) > time.time() + 60:
                return token["access_token"]
            if not token.get("refresh_token"):
                raise OnectaAuthenticationError(401, method="POST", path="/oidc/token")
            refreshed = await self._request({"grant_type": "refresh_token", "refresh_token": token["refresh_token"]})
            return refreshed["access_token"]

    async def _request(self, values: dict) -> dict:
        async with self.session.post(
            TOKEN_URL,
            data={
                "client_id": self.config.client_id,
                "client_secret": self.config.client_secret,
                **values,
            },
        ) as response:
            if response.status in (400, 401, 403):
                raise OnectaAuthenticationError(response.status, method="POST", path="/oidc/token")
            response.raise_for_status()
            payload = await response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("access_token"), str):
            raise ValueError("Daikin returned an invalid token response")
        token = {**payload, "expires_at": time.time() + float(payload.get("expires_in", 3600))}
        token["refresh_token"] = payload.get("refresh_token") or self.config.token.get("refresh_token")
        if not token["refresh_token"]:
            raise ValueError("Daikin did not grant offline access. Authorize again.")
        self.config.token = token
        if self.save:
            self.save(token)
        return token
