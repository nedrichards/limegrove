"""Persist an authorized UHD identity using the desktop secret backend."""

import base64
import os
import re
import stat
from pathlib import Path

from . import APP_ID
from .bbc_http import BBCError
from .uhd_identity import MAX_BUNDLE_BYTES, selector_from_pem

_ATTRIBUTES = {"purpose": "bbc-uhd-selector"}
_MAX_YAML_BYTES = 128 * 1024
_CERTIFICATE_FIELD = re.compile(
    r"""^(?:certificate|'certificate'|"certificate")[ \t]*:(?:[ \t]+|$)(.*)"""
)
_BLOCK_SCALARS = {"|", "|-", "|+", ">", ">-", ">+"}


def _secret_backend():
    try:
        import gi

        gi.require_version("Secret", "1")
        from gi.repository import GLib, Secret
    except ImportError, ValueError:
        raise BBCError("The desktop secret store is unavailable.") from None
    schema = Secret.Schema.new(
        f"{APP_ID}.UHDIdentity",
        Secret.SchemaFlags.NONE,
        {"purpose": Secret.SchemaAttributeType.STRING},
    )
    return Secret, schema, GLib.Error


def _yaml_bundle(data):
    """Read the inline certificate scalar without interpreting other config fields."""
    message = "Choose a YAML file with one inline base64 certificate field."
    lines = data.decode("utf-8-sig").splitlines()
    fields = [
        (i, match[1]) for i, line in enumerate(lines) if (match := _CERTIFICATE_FIELD.match(line))
    ]
    if len(fields) != 1:
        raise BBCError(message)
    index, value = fields[0]
    value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
    if value in _BLOCK_SCALARS:
        parts = []
        for line in lines[index + 1 :]:
            if line and not line.startswith(" "):
                break
            parts.append(line.strip())
        value = "".join(parts)
    elif value[:1] in {"'", '"'} and value[-1:] == value[:1]:
        value = value[1:-1]
    try:
        return base64.b64decode(value, validate=True)
    except ValueError:
        raise BBCError(message) from None


def _read_identity(path):
    yaml = Path(path).suffix.casefold() in {".yaml", ".yml"}
    limit = _MAX_YAML_BYTES if yaml else MAX_BUNDLE_BYTES
    try:
        # A selected special file must not block the import worker.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise BBCError("Choose a local PEM or YAML identity file.")
            data = file.read(limit + 1)
        if len(data) > limit and yaml:
            raise BBCError("The YAML file is larger than 128 KiB.")
        pem = _yaml_bundle(data) if yaml else data
        if len(pem) > MAX_BUNDLE_BYTES:
            raise BBCError("The PEM bundle is larger than 64 KiB.")
        return pem.decode("ascii")
    except OSError, UnicodeError:
        raise BBCError("The selected identity file could not be read.") from None


class UHDIdentityStore:
    def load(self, cancellable=None):
        secret, schema, store_error = _secret_backend()
        try:
            pem = secret.password_lookup_sync(schema, _ATTRIBUTES, cancellable)
        except store_error:
            raise BBCError(
                "The saved UHD identity could not be read from the secret store."
            ) from None
        if pem is None:
            return None
        try:
            return selector_from_pem(pem.encode("ascii"))
        except UnicodeError, BBCError:
            raise BBCError(
                "The saved UHD identity is invalid. Import a replacement or clear it."
            ) from None

    def import_file(self, path, cancellable=None):
        pem = _read_identity(path)
        selector = selector_from_pem(pem.encode("ascii"))
        secret, schema, store_error = _secret_backend()
        try:
            saved = secret.password_store_sync(
                schema,
                _ATTRIBUTES,
                secret.COLLECTION_DEFAULT,
                "Limegrove UHD Identity",
                pem,
                cancellable,
            )
        except store_error:
            saved = False
        if not saved:
            raise BBCError("The UHD identity could not be saved to the secret store.")
        return selector

    def clear(self, cancellable=None):
        secret, schema, store_error = _secret_backend()
        try:
            matches = secret.password_search_sync(
                schema, _ATTRIBUTES, secret.SearchFlags.ALL | secret.SearchFlags.UNLOCK, cancellable
            )
            if matches and not secret.password_clear_sync(schema, _ATTRIBUTES, cancellable):
                raise BBCError("The saved UHD identity could not be cleared.")
        except store_error:
            raise BBCError("The saved UHD identity could not be cleared.") from None
