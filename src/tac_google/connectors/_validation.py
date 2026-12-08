"""Checks on configured values before they go into a URL."""

import re

_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def require_dns_label(value: str, name: str) -> str:
    """Return `value` if it is a lowercase DNS label, else raise `ValueError`.

    Used for a location that becomes part of a Google API hostname, such as
    `us-central1` in `us-central1-aiplatform.googleapis.com`.
    """
    if not _DNS_LABEL.fullmatch(value):
        raise ValueError(f"{name} must be a lowercase DNS label, got {value!r}")
    return value
