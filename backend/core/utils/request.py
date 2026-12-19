from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import urlsplit

import niquests
from tenacity import RetryError

from backend.core.settings import settings

RETRY_CODES = (429, 503, 502, 504)

DEFAULT_ERROR_BODY_MAX_CHARS = 1200
DEFAULT_ERROR_SUMMARY_MAX_CHARS = 500
_TRUNCATE_SUFFIX = "..."
_REDACTED = "<redacted>"
_SECRET_KEY_PATTERN = (
    r"(?:api[_-]?key|token|authorization|password|passwd|secret|client[_-]?secret|"
    r"x-api-key|x-emby-token|x-plex-token)"
)
_QUERY_SECRET_RE = re.compile(rf"(?i)\b({_SECRET_KEY_PATTERN}=)([^&\s]+)")
_KV_SECRET_RE = re.compile(
    rf"(?i)([\"']?{_SECRET_KEY_PATTERN}[\"']?\s*[:=]\s*)([\"']?)([^\"',}}\s&]+)([\"']?)"
)


_DEFAULT_PORTS = {"http": 80, "https": 443}


def service_tls_unverified() -> bool:
    """Whether requests to configured services skip TLS certificate checks.

    SERVICE_TLS_VERIFY=false asks for it, but a custom CA bundle
    (REQUESTS_CA_BUNDLE or CURL_CA_BUNDLE) takes precedence, as documented.
    """
    if settings.service_tls_verify:
        return False
    return not (
        os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE")
    )


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    return (
        scheme,
        (parts.hostname or "").lower(),
        parts.port or _DEFAULT_PORTS.get(scheme),
    )


class CrossOriginRedirectError(niquests.exceptions.RequestException):
    """A configured service redirected to another origin while TLS checks are off."""


class _UnverifiedServiceSession(niquests.AsyncSession):
    """TLS verification off, and never carried to another origin.

    niquests keeps ``verify=False`` across redirects, so a redirect to another
    host would go unverified too. A cross-origin redirect raises instead: handing
    back the 3xx would pass ``raise_for_status()`` and look like success.
    """

    def rebuild_method(self, prepared_request: Any, response: Any) -> None:
        # niquests calls this once per hop, after releasing the connection and
        # resolving the Location header to an absolute URL.
        if _origin(prepared_request.url or "") != _origin(response.url or ""):
            raise CrossOriginRedirectError(
                f"Refused a redirect from {_origin(response.url or '')[1]} to "
                "another origin because SERVICE_TLS_VERIFY is false. Use the "
                "service's final URL."
            )
        super().rebuild_method(prepared_request, response)


def service_session(**kwargs: Any) -> niquests.AsyncSession:
    """HTTP session for a user-configured service, honouring SERVICE_TLS_VERIFY.

    Only for traffic to the user's own servers: public endpoints (TMDB, plex.tv,
    update checks) keep normal certificate checks.
    """
    if service_tls_unverified():
        return _UnverifiedServiceSession(verify=False, **kwargs)
    return niquests.AsyncSession(**kwargs)


def should_retry_on_status(exception: BaseException) -> bool:
    """Check if exception is a retryable HTTP status code."""
    if isinstance(exception, niquests.HTTPError) and exception.response is not None:
        return exception.response.status_code in RETRY_CODES
    return False


def _truncate(text: str, *, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_TRUNCATE_SUFFIX):
        return _TRUNCATE_SUFFIX[:max_chars]
    return text[: max_chars - len(_TRUNCATE_SUFFIX)] + _TRUNCATE_SUFFIX


def _redact_sensitive(text: str) -> str:
    text = _QUERY_SECRET_RE.sub(rf"\1{_REDACTED}", text)
    return _KV_SECRET_RE.sub(rf"\1\2{_REDACTED}\4", text)


def _response_body_text(response: Any) -> str | None:
    if response is None:
        return None

    text: str | None = None
    try:
        raw_text = getattr(response, "text", None)
    except Exception:
        raw_text = None

    if isinstance(raw_text, bytes):
        text = raw_text.decode("utf-8", errors="replace")
    elif isinstance(raw_text, str):
        text = raw_text

    if text and text.strip():
        return text.strip()

    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)) and content:
        if b"\x00" in content:
            return f"<{len(content)} bytes binary body>"
        return bytes(content).decode("utf-8", errors="replace").strip() or None
    if content:
        return str(content).strip() or None
    return None


def response_body_excerpt(
    response: Any,
    *,
    max_chars: int = DEFAULT_ERROR_BODY_MAX_CHARS,
) -> str | None:
    body = _response_body_text(response)
    if not body:
        return None
    return _truncate(_redact_sensitive(body), max_chars=max_chars)


def format_http_failure(
    *,
    action: str,
    exception: BaseException | None = None,
    response: Any | None = None,
    method: str | None = None,
    endpoint: str | None = None,
    max_body_chars: int = DEFAULT_ERROR_BODY_MAX_CHARS,
) -> str:
    resp = response if response is not None else getattr(exception, "response", None)
    status_code = getattr(resp, "status_code", None)
    req = getattr(resp, "request", None)
    method_name = method or getattr(req, "method", None)
    request_url_raw = endpoint or getattr(req, "url", None)
    request_url = (
        _truncate(_redact_sensitive(str(request_url_raw)), max_chars=max_body_chars)
        if request_url_raw
        else None
    )
    body = response_body_excerpt(resp, max_chars=max_body_chars)

    details: list[str] = []
    if status_code is not None:
        details.append(f"status={status_code}")
    if method_name:
        details.append(f"method={method_name}")
    if request_url:
        details.append(f"url={request_url}")
    if body:
        details.append(f"body={body}")

    message = action
    if details:
        message += f" ({', '.join(details)})"

    exception_text = (
        _truncate(_redact_sensitive(str(exception).strip()), max_chars=max_body_chars)
        if exception
        else ""
    )
    if exception_text and exception_text not in message:
        message = f"{message}: {exception_text}"
    return message


def summarize_error_message(
    message: str | None,
    *,
    max_chars: int = DEFAULT_ERROR_SUMMARY_MAX_CHARS,
) -> str | None:
    if not message:
        return None
    normalized = " ".join(str(message).split())
    if not normalized:
        return None
    return _truncate(_redact_sensitive(normalized), max_chars=max_chars)


# carry an already-written message; their type name adds nothing
_PLAIN_MESSAGE_EXCEPTIONS = (Exception, ValueError, RuntimeError)


def describe_exception(exc: BaseException) -> str:
    """Readable, never-empty text for an exception stored as a failure reason.

    `str(exc)` is empty for many timeout errors and says little for a bare
    `KeyError`, and a tenacity `RetryError` only names the future it wraps, so
    the type is kept and retries are unwrapped to the error that ended them.
    """
    if isinstance(exc, RetryError):
        last = exc.last_attempt
        inner = last.exception() if last.failed else None
        if inner is not None:
            return (
                f"{describe_exception(inner)} "
                f"(gave up after {last.attempt_number} attempts)"
            )
    text = str(exc).strip()
    if not text:
        return type(exc).__name__
    if type(exc) in _PLAIN_MESSAGE_EXCEPTIONS:
        return text
    return f"{type(exc).__name__}: {text}"
