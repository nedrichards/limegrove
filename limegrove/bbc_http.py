"""Bounded, TLS-only access to catalogue, selector and media metadata."""

import http.client
import io
import time
import urllib.request
from concurrent.futures import CancelledError
from contextvars import ContextVar
from functools import partial
from urllib.parse import urljoin, urlsplit

_cancel_event = ContextVar("cancel_event", default=None)
_REDIRECTS = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 5


class BBCError(Exception):
    """A service error safe to display without including upstream data."""

    def __init__(self, message: str, *, status: int | None = None, unavailable: bool = False):
        super().__init__(message)
        self.status = status
        self.unavailable = unavailable or status in {404, 410}


def safe_url(url: str, *, allow_loopback: bool = False) -> bool:
    if (
        not isinstance(url, str)
        or "\\" in url
        or any(
            character.isspace() or ord(character) < 32 or ord(character) == 127 for character in url
        )
    ):
        return False
    try:
        target = urlsplit(url)
        return (
            bool(target.hostname)
            and target.port != 0
            and target.username is None
            and target.password is None
            and not target.fragment
            and (
                target.scheme == "https"
                or (
                    allow_loopback
                    and target.scheme == "http"
                    and target.hostname in {"127.0.0.1", "::1"}
                )
            )
        )
    except ValueError:
        return False


def request_scope(cancel_event):
    """Bind a cancellation event to this worker for a single playback request."""
    return _cancel_event.set(cancel_event)


def check_cancelled():
    event = _cancel_event.get()
    if event is not None and event.is_set():
        raise CancelledError


def remaining(deadline):
    check_cancelled()
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise BBCError("The service took too long to respond.")
    return seconds


class _TimedReader(io.RawIOBase):
    """Apply one deadline to the status line, headers, chunk framing and body."""

    def __init__(self, sock, stream, deadline):
        self.sock = sock
        self.stream = stream  # Retain makefile's socket reference until close.
        self.deadline = deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        while True:
            timeout = remaining(self.deadline)
            if _cancel_event.get() is not None:
                timeout = min(timeout, 0.25)
            self.sock.settimeout(timeout)
            try:
                # SocketIO permanently rejects reads after a timeout. Read the
                # socket directly so we can recheck cancellation while idle.
                count = self.sock.recv_into(buffer)
            except TimeoutError:
                continue
            if _cancel_event.get() is not None:
                # The TLS handshake reuses the socket after a proxy CONNECT.
                self.sock.settimeout(remaining(self.deadline))
            return count

    def close(self):
        self.stream.close()
        super().close()


class _TimedResponse(http.client.HTTPResponse):
    def __init__(self, sock, *args, deadline, **kwargs):
        super().__init__(sock, *args, **kwargs)
        self.fp = io.BufferedReader(_TimedReader(sock, self.fp.detach(), deadline))


def bind_deadline(connection, deadline):
    connection.response_class = partial(_TimedResponse, deadline=deadline)
    return connection


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        def connect(*args, **kwargs):
            return bind_deadline(http.client.HTTPConnection(*args, **kwargs), req.deadline)

        return self.do_open(connect, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        def connect(*args, **kwargs):
            return bind_deadline(http.client.HTTPSConnection(*args, **kwargs), req.deadline)

        return self.do_open(connect, req, context=self._context)


class _RawStatus(urllib.request.HTTPErrorProcessor):
    # Return redirects and errors intact, bypassing urllib's unbounded
    # intermediate-body read and any implicit redirect handling.
    def http_response(self, request, response):
        return response

    https_response = http_response


def _origin(url):
    target = urlsplit(url)
    return target.scheme, target.hostname, target.port or (443 if target.scheme == "https" else 80)


def _redirect(url, location, allow_loopback, same_origin):
    message = "The service redirected to an unsafe address."
    if not location or any(c.isspace() or ord(c) < 32 for c in location):
        raise BBCError(message)
    try:
        target = urljoin(url, location)
    except ValueError:
        raise BBCError(message) from None
    if (
        not safe_url(target, allow_loopback=allow_loopback)
        or (urlsplit(url).scheme == "https" and urlsplit(target).scheme != "https")
        or (same_origin and _origin(url) != _origin(target))
    ):
        raise BBCError(message)
    return target


class BBCTransport:
    def __init__(self, *, timeout: float = 8, allow_loopback: bool = False):
        self._timeout = timeout
        self.allow_loopback = allow_loopback
        self._opener = urllib.request.build_opener(_HTTPHandler(), _HTTPSHandler(), _RawStatus())

    def get(self, url: str, *, limit: int = 4 * 1024 * 1024, same_origin=False) -> bytes:
        return self.get_with_url(url, limit=limit, same_origin=same_origin)[0]

    def get_with_url(
        self,
        url: str,
        *,
        limit: int = 4 * 1024 * 1024,
        follow_redirects: bool = True,
        same_origin: bool = False,
    ) -> tuple[bytes, str]:
        if not safe_url(url, allow_loopback=self.allow_loopback):
            raise BBCError("The service supplied an unsafe address.")
        if limit < 0:
            raise ValueError("Invalid response size limit.")
        deadline = time.monotonic() + self._timeout
        retry = follow_redirects
        seen = {url}
        while True:
            try:
                request = urllib.request.Request(url, headers={"User-Agent": "Limegrove/0.1"})
                request.deadline = deadline
                with self._opener.open(request, timeout=remaining(deadline)) as response:
                    remaining(deadline)
                    status = response.status
                    if status in _REDIRECTS:
                        if not follow_redirects:
                            raise BBCError(
                                "The initialization request was redirected.", status=status
                            )
                        url = _redirect(
                            url, response.headers.get("Location"), self.allow_loopback, same_origin
                        )
                        if url in seen or len(seen) > _MAX_REDIRECTS:
                            raise BBCError("The service redirected too many times.")
                        seen.add(url)
                        continue
                    if 200 <= status < 300:
                        data = response.read(limit + 1)
                        remaining(deadline)
                        if len(data) > limit:
                            raise BBCError("The service response exceeded the size limit.")
                        return data, url
                    if retry and status in {502, 503, 504}:
                        retry = False
                        continue
                    if status in {401, 403}:
                        message = f"The service denied access (HTTP {status})."
                    else:
                        message = f"The service returned HTTP {status}."
                    raise BBCError(message, status=status)
            except OSError, http.client.HTTPException, ValueError:
                remaining(deadline)
                if not retry:
                    raise BBCError("Could not contact the service.") from None
                retry = False
