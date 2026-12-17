"""Client authentication for the BBC's UHD media selector."""

import http.client
import os
import re
import ssl
import time
from functools import partial
from pathlib import Path

from .bbc_http import BBCError, bind_deadline, remaining

_HOST = "securegate.iplayer.bbc.co.uk"
_MAX_RESPONSE = 4 * 1024 * 1024
MAX_BUNDLE_BYTES = 64 * 1024


def configured_selector():
    bundle = os.environ.get("LIMEGROVE_UHD_IDENTITY")
    certificate = os.environ.get("LIMEGROVE_UHD_CERTIFICATE")
    key = os.environ.get("LIMEGROVE_UHD_KEY")
    if not (bundle or certificate or key):
        return None

    def select(version_pid):
        if bundle:
            if certificate or key:
                raise BBCError("Configure either a UHD identity bundle or two separate PEM files.")
            return select_with_identity(version_pid, bundle)
        if not certificate or not key:
            raise BBCError("Configure both parts of the authorized UHD identity.")
        return select_with_identity(version_pid, certificate, key)

    return select


def select_with_identity(version_pid, certificate, key=None):
    _validate_version(version_pid)
    return _select_with_context(_identity_context(certificate, key), version_pid)


def selector_from_pem(bundle: bytes):
    """Prepare a selector from a PEM bundle without a plaintext file on disk."""
    if not bundle or len(bundle) > MAX_BUNDLE_BYTES:
        raise BBCError("Choose a PEM bundle containing a certificate and matching private key.")
    try:
        with os.fdopen(os.memfd_create("limegrove-uhd", os.MFD_CLOEXEC), "wb") as pem:
            pem.write(bundle)
            pem.flush()
            context = _identity_context(f"/proc/self/fd/{pem.fileno()}")
    except OSError:
        raise BBCError("The authorized UHD identity could not be loaded.") from None
    return partial(_select_with_context, context)


def _validate_version(version_pid):
    if not re.fullmatch(r"[a-z0-9]{8}", version_pid):
        raise BBCError("Invalid UHD version identifier.")


def _identity_context(certificate, key=None):
    try:
        context = ssl.create_default_context()
        # A callback prevents OpenSSL prompting on a GUI process's terminal.
        key_path = None if key is None else Path(key)
        context.load_cert_chain(Path(certificate), key_path, password=lambda: b"")
    except OSError, ValueError:
        raise BBCError("The authorized UHD identity could not be loaded.") from None
    return context


def _select_with_context(context, version_pid):
    _validate_version(version_pid)
    path = (
        f"/mediaselector/6/select/version/2.0/vpid/{version_pid}"
        "/format/json/mediaset/iptv-uhd/proto/https"
    )
    # Keep the client identity on this connection. The selector has no redirects,
    # and catalogue, subtitles and media continue through the ordinary transport.
    deadline = time.monotonic() + 8
    connection = bind_deadline(
        http.client.HTTPSConnection(_HOST, timeout=remaining(deadline), context=context), deadline
    )
    try:
        connection.request("GET", path, headers={"User-Agent": "Limegrove/0.1"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise BBCError(
                    f"The BBC UHD selector returned HTTP {response.status}.",
                    status=response.status,
                )
            payload = response.read(_MAX_RESPONSE + 1)
            remaining(deadline)
            if len(payload) > _MAX_RESPONSE:
                raise BBCError("The BBC UHD selector response exceeded the size limit.")
            return payload
    except OSError, http.client.HTTPException:
        raise BBCError("Could not establish the authenticated BBC UHD connection.") from None
    finally:
        connection.close()
