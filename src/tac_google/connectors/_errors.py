"""Describe failed calls for logs without request or response content."""

from urllib.parse import urlsplit

import requests
from tac.context.base import describe_error as describe_tac_error


def describe_error(error: BaseException) -> str:
    """Describe a failed call for logs, like core's `describe_error`.

    Also covers the HTTP errors the Google clients here raise, whose messages
    can quote the response body: a `requests` HTTP error gives the method,
    path and status code, and a google-genai API error gives its status code.
    """
    if isinstance(error, requests.HTTPError) and error.response is not None:
        description = f"status {error.response.status_code}"
        request = error.response.request
        if request is not None and request.url:
            description = f"{request.method} {urlsplit(request.url).path}: {description}"
        return description
    if _is_genai_api_error(error):
        return f"{type(error).__name__}: status {getattr(error, 'code', None)}"
    if not isinstance(error, Exception):
        return type(error).__name__
    return describe_tac_error(error)


def _is_genai_api_error(error: BaseException) -> bool:
    try:
        from google.genai.errors import APIError
    except ImportError:
        return False
    return isinstance(error, APIError)
