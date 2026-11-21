"""Bounded, TLS-only access to catalogue, selector and media metadata."""

import http.client
import urllib.error
import urllib.request
from urllib.parse import urlsplit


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
        or any(character.isspace() or ord(character) < 32 for character in url)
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


class _HTTPSRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_loopback: bool):
        self._allow_loopback = allow_loopback

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not safe_url(newurl, allow_loopback=self._allow_loopback):
            raise BBCError("The service redirected to an unsafe address.")
        if urlsplit(req.full_url).scheme == "https" and urlsplit(newurl).scheme != "https":
            raise BBCError("The service redirected to an unsafe address.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        # Reject before urllib reads the redirect body or follows its address.
        fp.close()
        raise BBCError("The initialization request was redirected.", status=code)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class BBCTransport:
    def __init__(self, *, timeout: float = 8, allow_loopback: bool = False):
        self._timeout = timeout
        self.allow_loopback = allow_loopback
        self._opener = urllib.request.build_opener(_HTTPSRedirects(allow_loopback))

    def get(self, url: str, *, limit: int = 4 * 1024 * 1024) -> bytes:
        return self.get_with_url(url, limit=limit)[0]

    def get_with_url(
        self, url: str, *, limit: int = 4 * 1024 * 1024, follow_redirects: bool = True
    ) -> tuple[bytes, str]:
        if not safe_url(url, allow_loopback=self.allow_loopback):
            raise BBCError("The service supplied an unsafe address.")
        request = urllib.request.Request(url, headers={"User-Agent": "Limegrove/0.1"})
        opener = self._opener if follow_redirects else urllib.request.build_opener(_NoRedirects())
        retries = int(follow_redirects)
        for attempt in range(retries + 1):
            try:
                with opener.open(request, timeout=self._timeout) as response:
                    data = response.read(limit + 1)
                    if len(data) > limit:
                        raise BBCError("The service response exceeded the size limit.")
                    return data, response.geturl()
            except urllib.error.HTTPError as error:
                status = error.code
                error.close()
                if attempt < retries and status in {502, 503, 504}:
                    continue
                if status in {401, 403}:
                    message = f"The service denied access (HTTP {status})."
                else:
                    message = f"The service returned HTTP {status}."
                raise BBCError(message, status=status) from None
            except OSError, http.client.HTTPException, ValueError:
                if attempt == retries:
                    raise BBCError("Could not contact the service.") from None
        raise BBCError("Could not contact the service.")
