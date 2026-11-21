"""Verify durable UHD identity behaviour with an isolated secret store."""

import base64
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from textwrap import wrap
from types import SimpleNamespace
from unittest.mock import Mock, patch

from limegrove import identity_store
from limegrove.bbc_http import BBCError
from limegrove.uhd_identity import MAX_BUNDLE_BYTES


class UHDIdentityStoreTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bundle = directory / "identity.pem"
        self.saved = None
        self.secret = Mock(
            COLLECTION_DEFAULT="default", SearchFlags=SimpleNamespace(ALL=1, UNLOCK=2)
        )
        self.secret.password_lookup_sync.side_effect = lambda *_args: self.saved
        self.secret.password_search_sync.side_effect = lambda *_args: (
            [object()] if self.saved else []
        )
        self.secret.password_store_sync.side_effect = self.save
        self.secret.password_clear_sync.side_effect = self.clear
        self.enterContext(
            patch.object(
                identity_store, "_secret_backend", return_value=(self.secret, "schema", OSError)
            )
        )
        self.store = identity_store.UHDIdentityStore()

    def save(self, _schema, _attributes, _collection, _label, pem, _cancellable):
        self.saved = pem
        return True

    def clear(self, *_args):
        self.saved = None
        return True

    def test_import_restores_after_original_is_removed_and_can_be_cleared(self):
        openssl = shutil.which("openssl")
        if openssl is None:
            self.skipTest("openssl is needed to generate a temporary certificate")
        key = self.bundle.with_suffix(".key")
        subprocess.run(
            [
                openssl,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=Limegrove test",
                "-keyout",
                str(key),
                "-out",
                str(self.bundle),
            ],
            check=True,
            capture_output=True,
            timeout=10,
        )
        with self.bundle.open("ab") as combined:
            combined.write(key.read_bytes())
        pem = self.bundle.read_bytes()
        self.assertTrue(callable(self.store.import_file(self.bundle)))
        encoded = base64.b64encode(pem).decode("ascii")
        document = self.bundle.with_suffix(".yaml")
        for form, scalar in (
            ("plain", encoded),
            ("single-quoted", f"'{encoded}'"),
            ("double-quoted", f'"{encoded}"'),
            ("folded", ">-\n  " + "\n  ".join(wrap(encoded))),
        ):
            with self.subTest(form=form):
                document.write_text(f"name: Fixture\ncertificate: {scalar}\nother: not stored\n")
                self.assertTrue(callable(self.store.import_file(document)))
                self.assertEqual(self.saved.encode("ascii"), pem)
        self.bundle.unlink()
        key.unlink()
        document.unlink()
        reopened = identity_store.UHDIdentityStore()
        self.assertTrue(callable(reopened.load()))
        reopened.clear()
        self.assertIsNone(self.store.load())

    def test_invalid_replacement_leaves_the_previous_identity_saved(self):
        self.saved = "previous fixture"
        self.bundle.write_text("invalid fixture", encoding="ascii")
        with self.assertRaisesRegex(BBCError, "identity could not be loaded"):
            self.store.import_file(self.bundle)
        self.secret.password_store_sync.assert_not_called()
        self.assertEqual(self.saved, "previous fixture")

    def test_import_bounds_file_size_before_using_keyring(self):
        self.bundle.write_bytes(b"x" * (MAX_BUNDLE_BYTES + 1))
        with self.assertRaisesRegex(BBCError, "larger than 64 KiB"):
            self.store.import_file(self.bundle)
        self.secret.password_store_sync.assert_not_called()

    def test_rejects_invalid_or_ambiguous_certificate_fields(self):
        document = self.bundle.with_suffix(".yaml")
        self.saved = "previous fixture"
        for contents in (
            "name: no certificate field\n",
            "certificate: *external\n",
            "certificate: [ZmFrZQ==]\n",
            "certificate: ZmFrZQ==\n'certificate': ZmFrZQ==\n",
            "certificate: ZmFrZQ==?unsupported!\n",
        ):
            with self.subTest(contents=contents):
                document.write_text(contents)
                with self.assertRaisesRegex(BBCError, "one inline base64 certificate field"):
                    self.store.import_file(document)
        self.secret.password_store_sync.assert_not_called()
        self.assertEqual(self.saved, "previous fixture")

    def test_bounds_both_yaml_file_and_decoded_bundle(self):
        document = self.bundle.with_suffix(".yml")
        document.write_bytes(b"\0" * (128 * 1024 + 1))
        with self.assertRaisesRegex(BBCError, "larger than 128 KiB"):
            self.store.import_file(document)
        document.write_bytes(b"certificate: " + base64.b64encode(b"x" * (MAX_BUNDLE_BYTES + 1)))
        with self.assertRaisesRegex(BBCError, "larger than 64 KiB"):
            self.store.import_file(document)
        self.secret.password_store_sync.assert_not_called()

    def test_clear_reports_failure_if_the_matching_item_remains_locked(self):
        self.saved = "locked fixture"
        self.secret.password_clear_sync.side_effect = None
        self.secret.password_clear_sync.return_value = False
        with self.assertRaisesRegex(BBCError, "could not be cleared"):
            self.store.clear()
        self.assertEqual(self.saved, "locked fixture")
