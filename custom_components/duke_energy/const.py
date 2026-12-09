"""Constants for the Duke Energy integration."""

from homeassistant.const import Platform

DOMAIN = "duke_energy"

PLATFORMS = [Platform.SENSOR]

# Update-phase values surfaced by the account Status sensor (see sensor.py).
# "recording" means statistics are queued but the recorder has not committed
# them yet, so they are not visible to the energy dashboard until "complete".
STATUS_FETCHING = "fetching"
STATUS_RECORDING = "recording"
STATUS_COMPLETE = "complete"
STATUS_FAILED = "failed"
STATUS_OPTIONS = [STATUS_FETCHING, STATUS_RECORDING, STATUS_COMPLETE, STATUS_FAILED]

# Auth0 OAuth2 configuration for Duke Energy
OAUTH2_AUTHORIZE = "https://login.duke-energy.com/authorize"
OAUTH2_TOKEN = "https://login.duke-energy.com/oauth/token"  # noqa: S105
OAUTH2_CLIENT_ID = "PitoKqxMh8thrFF8rRlYGrAs3LbSD2dj"

# Scopes required for Duke Energy API access
OAUTH2_SCOPES = ["openid", "profile", "email", "offline_access"]

# Auth0 client identifier (base64 encoded client info for mobile app)
AUTH0_CLIENT = "eyJuYW1lIjoiQXV0aDAuc3dpZnQiLCJlbnYiOnsiaU9TIjoiMjYuMiIsInN3aWZ0IjoiNi54In0sInZlcnNpb24iOiIyLjEzLjAifQ"  # noqa: E501

# Mobile app redirect URI - required by Duke Energy Auth0 config
MOBILE_REDIRECT_URI = "https://login.duke-energy.com/ios/com.duke-energy.app/callback"

# iPhone Safari User-Agent that gets past Duke's desktop-browser check.
IOS_USER_AGENT = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.6 Mobile/15E148 Safari/604.1"  # noqa: E501

_MASK = "\u2022\u2022\u2022"
# How much of an address stays visible: a pair of characters around the mask
# for a longer value, one leading character for a short one.
_MASK_EDGE = 2
_MASK_LONG_MIN = 6


def looks_like_email(value: str) -> bool:
    """Return whether a config entry title is the account's email address."""
    local, at, domain = value.partition("@")
    return bool(local and at and "." in domain and " " not in value)


def mask_email(email: str) -> str:
    """
    Mask an email address for use as a config entry title.

    Home Assistant writes the entry title into log messages, so the title keeps
    only enough of the address to tell two logins apart.
    """
    local, _, domain = email.partition("@")
    name, dot, tld = domain.rpartition(".")
    if not dot:
        name, tld = domain, ""
    if len(local) >= _MASK_LONG_MIN:
        masked_local = f"{local[:_MASK_EDGE]}{_MASK}{local[-_MASK_EDGE:]}"
    else:
        masked_local = f"{local[: _MASK_EDGE - 1]}{_MASK}"
    masked_name = f"{name[:_MASK_EDGE]}{_MASK}" if len(name) > _MASK_EDGE else _MASK
    masked_domain = f"{masked_name}.{tld}" if tld else masked_name
    return f"{masked_local}@{masked_domain}"
