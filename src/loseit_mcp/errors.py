"""User-facing error translation.

This server depends on a private, reverse-engineered API: the one Lose It's
phone apps sync through. When Lose It changes it, the failure surfaces as an
HTTP status or a protobuf decoding error — accurate, but useless to whoever is
holding the chat window.

These helpers turn those failures into messages that say what happened, whether
the user can do anything about it, and what the operator should check.
"""

from __future__ import annotations

from .config import ConfigError
from .gateway import LoseItAuthError, LoseItError
from .sealed import SealError
from .wire import WireError


class LoseItMcpError(RuntimeError):
    """An error already phrased for the end user."""


_UPSTREAM_CHANGED = (
    "Lose It's private mobile API did not respond as expected. This usually means "
    "they changed the protocol their phone apps use to sync, which this server "
    "imitates.\n\n"
    "Nothing is wrong with your account or your food log. Tell the user this is "
    "a server-side compatibility problem for the operator to investigate (the "
    "request headers and app version in gateway.py are the first suspects), and "
    "that retrying now will not help.\n\n"
    "Technical detail: {detail}"
)

_RATE_LIMITED = (
    "Lose It is temporarily rate limiting this server.\n\n"
    "Tell the user to wait several minutes before trying again; retrying "
    "immediately extends the limit. Their food log is unaffected.\n\n"
    "Technical detail: {detail}"
)

_AUTH_FAILED = (
    "Lose It rejected the credentials for this request.\n\n"
    "Tell the user to check the email and password configured for this server. "
    "If they recently changed their Lose It password, the stored credentials "
    "need updating (re-enroll, or update the configured headers).\n\n"
    "Technical detail: {detail}"
)

_UNREACHABLE = (
    "Could not reach Lose It. The service may be down or the network path from "
    "this server may be blocked.\n\n"
    "Tell the user this is likely temporary and worth retrying in a few "
    "minutes.\n\n"
    "Technical detail: {detail}"
)

# Gateway statuses meaning the request no longer matches what Lose It expects,
# as opposed to an ordinary server-side failure. A 409 is what the gateway
# answers when the app's identifying headers are missing or wrong.
_PROTOCOL_STATUSES = frozenset({400, 404, 409, 410, 415})


def translate(exc: Exception) -> Exception:
    """Return an exception whose message is fit to show a user.

    Anything already user-facing (``ValueError`` from argument validation,
    configuration problems, enrollment failures) is passed through unchanged;
    those messages are actionable as they stand.
    """
    if isinstance(exc, LoseItMcpError | ValueError | ConfigError | SealError):
        return exc

    if isinstance(exc, LoseItAuthError):
        return LoseItMcpError(_AUTH_FAILED.format(detail=exc))

    if isinstance(exc, WireError):
        return LoseItMcpError(_UPSTREAM_CHANGED.format(detail=f"protobuf: {exc}"))

    if isinstance(exc, LoseItError):
        detail = str(exc)
        if exc.status == 429:
            return LoseItMcpError(_RATE_LIMITED.format(detail=detail))
        if exc.status in _PROTOCOL_STATUSES or "not a SQLite file" in detail:
            return LoseItMcpError(_UPSTREAM_CHANGED.format(detail=detail))
        return LoseItMcpError(
            f"Lose It returned an error for this request.\n\n"
            f"Tell the user what was attempted and that Lose It refused it.\n\n"
            f"Technical detail: {detail}"
        )

    # httpx raises a family of transport errors; match by module rather than
    # importing every subclass.
    if type(exc).__module__.startswith("httpx"):
        return LoseItMcpError(_UNREACHABLE.format(detail=exc))

    # Decoding failures arrive as plain structural errors.
    if isinstance(exc, KeyError | IndexError | TypeError | AttributeError):
        return LoseItMcpError(
            _UPSTREAM_CHANGED.format(detail=f"{type(exc).__name__}: {exc}")
        )

    return exc
