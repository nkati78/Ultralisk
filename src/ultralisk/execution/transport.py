"""One HTTP request for the broker clients, retried when that is safe.

A read (or a token request) asked twice does no harm, so a dropped connection, a timeout, a rate limit or a
server error is tried again a few times. An order must never be sent twice by accident: after a timeout the
broker may already have it, so orders and cancels are sent once and the caller checks what happened."""

import http.client
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping

RETRY_DELAYS = (1.0, 2.0, 4.0)  # seconds before each further try
RETRY_STATUSES = {429, 500, 502, 503, 504}
READ_TIMEOUT = 10.0  # short, so a read's retries still fit in the last minute before the close
ORDER_TIMEOUT = 30.0

log = logging.getLogger("ultralisk.live")


def send(request: urllib.request.Request, label: str, retry: bool, pause: Callable[[float], None] = time.sleep) -> tuple[bytes, Mapping[str, str]]:
    """The reply's body and headers; an HTTP error status raises RuntimeError with the broker's message."""
    for delay in (*RETRY_DELAYS, None) if retry else (None,):
        try:
            with urllib.request.urlopen(request, timeout=READ_TIMEOUT if retry else ORDER_TIMEOUT) as response:
                return response.read(), response.headers
        except urllib.error.HTTPError as e:
            error: Exception = RuntimeError(f"{label}: {e.code} {e.read().decode(errors='replace')}")
            if delay is None or e.code not in RETRY_STATUSES:
                raise error from None
        except (OSError, http.client.HTTPException) as e:  # URLError, timeouts and resets are OSErrors
            error = e
            if delay is None:
                raise
        log.warning("%s failed (%s); trying again in %.0f s", label, error, delay)
        pause(delay)
    raise AssertionError("unreachable")
