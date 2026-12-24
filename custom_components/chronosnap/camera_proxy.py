"""Read-only, recording-scoped snapshot URLs for Home Assistant camera entities."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets

from aiohttp import BasicAuth, web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.network import NoURLAvailableError, get_url
from yarl import URL

from .api import ChronoSnapError
from .const import CONF_HA_BASE_URL, DOMAIN

SNAPSHOT_PATH = "/api/chronosnap/snapshot/{entry_id}/{profile_id}"
SNAPSHOT_USER = "chronosnap"
NO_CACHE = {"Cache-Control": "no-store"}


def validate_base_url(value: str) -> URL:
    """Accept a HA base URL, not an arbitrary path or credential-bearing URL."""
    try:
        url = URL(value)
        if (
            url.scheme in ("http", "https")
            and url.host
            and url.port is not None
            and url.user is None
            and url.password is None
            and url.path in ("", "/")
            and not url.query_string
            and not url.fragment
            and len(value) <= 1800
        ):
            return url
    except ValueError:
        pass
    raise ChronoSnapError("Enter a valid Home Assistant HTTP(S) base URL")


def secret_digest(secret: str) -> str:
    """Store only a digest of the recording-scoped camera credential in HA."""
    return hashlib.sha256(secret.encode()).hexdigest()


def create_snapshot_source(
    hass: HomeAssistant, entry_id: str, profile_id: str, profile: dict
) -> tuple[str, str]:
    """Return a ChronoSnap HTTP source URL and the digest needed to authorize it."""
    base = profile.get(CONF_HA_BASE_URL)
    if not base:
        try:
            base = get_url(hass, allow_external=False, allow_cloud=False)
        except NoURLAvailableError as err:
            raise ChronoSnapError(
                "No internal Home Assistant URL is available. Configure the "
                "Home Assistant base URL in the timelapse profile."
            ) from err

    secret = secrets.token_urlsafe(32)
    url = (
        validate_base_url(base)
        .with_path(SNAPSHOT_PATH.format(entry_id=entry_id, profile_id=profile_id))
        .with_user(SNAPSHOT_USER)
        .with_password(secret)
    )
    return str(url), secret_digest(secret)


async def async_get_image(hass: HomeAssistant, entity_id: str):
    """Load camera support only for HA camera profiles, not URL-only installs."""
    if "camera" not in hass.config.components:
        raise HomeAssistantError("Camera integration is not ready")

    from homeassistant.components.camera import async_get_image as get_image

    return await get_image(hass, entity_id)


class ChronoSnapSnapshotView(HomeAssistantView):
    """Serve only the camera assigned to an active recording, with its own credential."""

    url = SNAPSHOT_PATH
    name = "api:chronosnap:snapshot"
    # ChronoSnap cannot authenticate with a HA bearer token. This endpoint
    # performs its own, narrower authentication before retrieving any image.
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(
        self, request: web.Request, entry_id: str, profile_id: str
    ) -> web.Response:
        """Authenticate FFmpeg's HTTP request and return a fresh camera image."""
        authorization = request.headers.get("Authorization")
        if not authorization:
            # FFmpeg can negotiate Basic auth after a challenge. Return rather
            # than raise HTTPUnauthorized to avoid HA's failed-login ban middleware.
            return web.Response(
                status=401,
                headers={**NO_CACHE, "WWW-Authenticate": 'Basic realm="ChronoSnap"'},
            )
        try:
            auth = BasicAuth.decode(authorization)
        except ValueError:
            return web.Response(status=403, headers=NO_CACHE)

        data = self.hass.data.get(DOMAIN, {}).get(entry_id)
        grant = data["coordinator"].snapshot_grant(profile_id) if data else None
        if (
            grant is None
            or auth.login != SNAPSHOT_USER
            or not hmac.compare_digest(secret_digest(auth.password), grant[1])
        ):
            return web.Response(status=403, headers=NO_CACHE)

        entity_id = grant[0]
        # Fail closed even if configuration or persisted state is malformed.
        if not isinstance(entity_id, str) or not re.fullmatch(
            r"camera\.[a-z0-9_]+", entity_id
        ):
            return web.Response(status=503, headers=NO_CACHE)
        try:
            image = await async_get_image(self.hass, entity_id)
        except (HomeAssistantError, TimeoutError, ValueError):
            return web.Response(status=503, headers=NO_CACHE)
        return web.Response(
            body=image.content, content_type=image.content_type, headers=NO_CACHE
        )
