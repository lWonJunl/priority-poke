import hashlib
import ipaddress
import socket
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.core.cache import cache
from pywebpush import WebPushException, webpush


class NoRedirectSession(requests.Session):
    """A requests session that never follows a push service redirect."""

    def request(self, method, url, **kwargs):
        kwargs["allow_redirects"] = False
        return super().request(method, url, **kwargs)


def _normalized_hostname(endpoint):
    try:
        parsed = urlsplit(endpoint)
        hostname = parsed.hostname
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if (
        parsed.scheme.lower() != "https"
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
    ):
        return None
    try:
        return hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None


def _hostname_is_allowed(hostname):
    for allowed in settings.WEBPUSH_ALLOWED_HOSTS:
        allowed = allowed.strip().rstrip(".").lower()
        if not allowed:
            continue
        if allowed.startswith("."):
            if hostname.endswith(allowed) and hostname != allowed[1:]:
                return True
        elif hostname == allowed:
            return True
    return False


def _hostname_resolves_publicly(hostname):
    cache_key = f"webpush-public-host:{hashlib.sha256(hostname.encode()).hexdigest()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(
                hostname,
                443,
                type=socket.SOCK_STREAM,
            )
        }
        is_public = bool(addresses) and all(
            ipaddress.ip_address(address).is_global for address in addresses
        )
    except (OSError, ValueError):
        is_public = False
    cache.set(cache_key, is_public, timeout=300)
    return is_public


def is_safe_push_endpoint(endpoint):
    if not isinstance(endpoint, str) or not (1 <= len(endpoint) <= 2048):
        return False
    hostname = _normalized_hostname(endpoint)
    if hostname is None or hostname == "localhost" or hostname.endswith(".localhost"):
        return False
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        return False
    return _hostname_is_allowed(hostname) and _hostname_resolves_publicly(hostname)


def safe_webpush(*, subscription_info, data, vapid_private_key, vapid_claims):
    """Validate the destination again and send without redirects or long waits."""
    endpoint = subscription_info.get("endpoint")
    if not is_safe_push_endpoint(endpoint):
        raise WebPushException("Rejected unsafe push endpoint")

    try:
        with NoRedirectSession() as session:
            return webpush(
                subscription_info=subscription_info,
                data=data,
                vapid_private_key=vapid_private_key,
                vapid_claims=vapid_claims,
                timeout=settings.WEBPUSH_TIMEOUT_SECONDS,
                requests_session=session,
            )
    except requests.RequestException as exc:
        raise WebPushException(f"Push request failed: {exc}") from exc
