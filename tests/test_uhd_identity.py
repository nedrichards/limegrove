"""Exercise the certificate-only UHD selector without contacting the BBC."""

import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from limegrove import uhd_identity
from limegrove.bbc_http import BBCError, BBCTransport

CERTIFICATE = "LIMEGROVE_UHD_CERTIFICATE"
KEY = "LIMEGROVE_UHD_KEY"
BUNDLE = "LIMEGROVE_UHD_IDENTITY"
VERSION = "m001test"
SELECTOR_PATH = (
    f"/mediaselector/6/select/version/2.0/vpid/{VERSION}/format/json/mediaset/iptv-uhd/proto/https"
)


class SelectorConfigurationTest(unittest.TestCase):
    def test_configuration_is_optional_and_lazy(self):
        with patch.dict(os.environ, {CERTIFICATE: "", KEY: "", BUNDLE: ""}):
            self.assertIsNone(uhd_identity.configured_selector())

        with (
            patch.dict(
                os.environ,
                {CERTIFICATE: "synthetic-cert.pem", KEY: "synthetic-key.pem", BUNDLE: ""},
            ),
            patch.object(uhd_identity, "select_with_identity", return_value=b"result") as select,
        ):
            configured = uhd_identity.configured_selector()
            select.assert_not_called()
            self.assertEqual(configured(VERSION), b"result")
            select.assert_called_once_with(VERSION, "synthetic-cert.pem", "synthetic-key.pem")

    def test_partial_identity_fails_without_loading_credentials(self):
        with (
            patch.dict(os.environ, {CERTIFICATE: "synthetic-cert.pem", KEY: "", BUNDLE: ""}),
            patch.object(uhd_identity, "select_with_identity") as select,
        ):
            configured = uhd_identity.configured_selector()
            with self.assertRaisesRegex(BBCError, "both parts"):
                configured(VERSION)
            select.assert_not_called()

    def test_mixed_bundle_and_separate_paths_are_rejected(self):
        with (
            patch.dict(
                os.environ, {CERTIFICATE: "synthetic-cert.pem", KEY: "", BUNDLE: "synthetic.pem"}
            ),
            patch.object(uhd_identity, "select_with_identity") as select,
        ):
            configured = uhd_identity.configured_selector()
            with self.assertRaisesRegex(BBCError, "either a UHD identity bundle"):
                configured(VERSION)
            select.assert_not_called()

    def test_invalid_version_fails_before_identity_loading(self):
        with patch.object(ssl, "create_default_context") as create_context:
            with self.assertRaisesRegex(BBCError, "Invalid UHD version identifier"):
                uhd_identity.select_with_identity("../../example", "synthetic", "synthetic")
            create_context.assert_not_called()

    def test_loading_error_redacts_local_identity_paths(self):
        with patch.object(ssl, "create_default_context") as create_context:
            chain = create_context.return_value.load_cert_chain
            chain.side_effect = ssl.SSLError("Could not open /synthetic/test-key.pem")
            with self.assertRaisesRegex(BBCError, "identity could not be loaded") as error:
                uhd_identity.select_with_identity(VERSION, "/synthetic/test-cert.pem", "synthetic")
            self.assertNotIn("/synthetic/", str(error.exception))


class SelectorLocalTLSTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        openssl = shutil.which("openssl")
        if not openssl:
            raise unittest.SkipTest("openssl is needed to generate ephemeral TLS certificates")
        try:
            with ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler):
                pass
        except PermissionError:
            raise unittest.SkipTest(
                "this execution environment restricts loopback sockets"
            ) from None

        directory = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.ca = directory / "ca.pem"
        cls.server_certificate = directory / "server.pem"
        cls.server_key = directory / "server.key"
        cls.client_certificate = directory / "client.pem"
        cls.client_key = directory / "client.key"
        cls.client_bundle = directory / "client-bundle.pem"

        def generate(*arguments):
            completed = subprocess.run(
                [openssl, *arguments], cwd=directory, capture_output=True, check=False, timeout=10
            )
            if completed.returncode:
                raise RuntimeError(f"Could not generate local TLS fixture ({completed.returncode})")

        generate(
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=Limegrove Test CA",
            "-keyout",
            "ca.key",
            "-out",
            "ca.pem",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
        )
        extensions = directory / "extensions.cnf"
        extensions.write_text(
            "[server]\nbasicConstraints=critical,CA:FALSE\nextendedKeyUsage=serverAuth\n"
            "authorityKeyIdentifier=keyid:always\n"
            "subjectAltName=IP:127.0.0.1\n"
            "[client]\nbasicConstraints=critical,CA:FALSE\nextendedKeyUsage=clientAuth\n"
            "authorityKeyIdentifier=keyid:always\n",
            encoding="utf-8",
        )
        for role in ("server", "client"):
            generate(
                "req",
                "-new",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-subj",
                f"/CN=Limegrove Test {role}",
                "-keyout",
                f"{role}.key",
                "-out",
                f"{role}.csr",
            )
            generate(
                "x509",
                "-req",
                "-in",
                f"{role}.csr",
                "-CA",
                "ca.pem",
                "-CAkey",
                "ca.key",
                "-CAcreateserial",
                "-days",
                "1",
                "-extfile",
                extensions.name,
                "-extensions",
                role,
                "-out",
                f"{role}.pem",
            )
        cls.client_bundle.write_bytes(
            cls.client_key.read_bytes() + cls.client_certificate.read_bytes()
        )

    @contextmanager
    def tls_server(self, *, authentication, redirect=None):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                requests.append((self.path, self.connection.getpeercert()))
                if redirect:
                    self.send_response(302)
                    self.send_header("Location", redirect)
                    self.end_headers()
                else:
                    payload = b'{"media":[]}'
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.server_certificate, self.server_key)
        context.load_verify_locations(self.ca)
        context.verify_mode = authentication
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.socket = context.wrap_socket(server.socket, server_side=True)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                yield f"127.0.0.1:{server.server_port}", requests
            finally:
                server.shutdown()
                worker.join(timeout=5)

    def test_local_server_requires_and_receives_synthetic_client_certificate(self):
        create_default = ssl.create_default_context

        def trust_local_ca(*args, **kwargs):
            return create_default(*args, **kwargs, cafile=self.ca)

        with self.tls_server(authentication=ssl.CERT_REQUIRED) as (host, requests):
            with (
                patch.object(ssl, "_create_default_https_context", trust_local_ca),
                patch.dict(os.environ, {"no_proxy": "127.0.0.1"}),
                self.assertRaises(BBCError),
            ):
                BBCTransport(timeout=1).get(f"https://{host}/ordinary-media")
            self.assertEqual(requests, [])

            with (
                patch.object(uhd_identity, "_HOST", host),
                patch.object(ssl, "create_default_context", trust_local_ca),
            ):
                payload = uhd_identity.select_with_identity(
                    VERSION, self.client_certificate, self.client_key
                )
            self.assertEqual(payload, b'{"media":[]}')
            self.assertEqual(len(requests), 1)
            path, client_certificate = requests[0]
            self.assertEqual(path, SELECTOR_PATH)
            self.assertIn((("commonName", "Limegrove Test client"),), client_certificate["subject"])

    def test_configured_bundle_completes_local_tls_handshake(self):
        with self.tls_server(authentication=ssl.CERT_REQUIRED) as (host, requests):
            trusted_context = ssl.create_default_context(cafile=self.ca)
            with (
                patch.dict(os.environ, {BUNDLE: str(self.client_bundle), CERTIFICATE: "", KEY: ""}),
                patch.object(uhd_identity, "_HOST", host),
                patch.object(ssl, "create_default_context", return_value=trusted_context),
            ):
                selector = uhd_identity.configured_selector()
                self.assertEqual(selector(VERSION), b'{"media":[]}')
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0][0], SELECTOR_PATH)
            self.assertIn((("commonName", "Limegrove Test client"),), requests[0][1]["subject"])

    def test_selector_does_not_follow_redirect_to_media_transport(self):
        create_default = ssl.create_default_context

        def trust_local_ca(*args, **kwargs):
            return create_default(*args, **kwargs, cafile=self.ca)

        with self.tls_server(authentication=ssl.CERT_OPTIONAL) as (media_host, media_requests):
            url = f"https://{media_host}/ordinary-media"
            with self.tls_server(authentication=ssl.CERT_REQUIRED, redirect=url) as (
                host,
                requests,
            ):
                with (
                    patch.object(uhd_identity, "_HOST", host),
                    patch.object(ssl, "create_default_context", trust_local_ca),
                    self.assertRaisesRegex(BBCError, "HTTP 302") as error,
                ):
                    uhd_identity.select_with_identity(
                        VERSION, self.client_certificate, self.client_key
                    )
                self.assertEqual(error.exception.status, 302)
                self.assertEqual([path for path, _cert in requests], [SELECTOR_PATH])
                self.assertEqual(media_requests, [])

            with (
                patch.object(ssl, "_create_default_https_context", trust_local_ca),
                patch.dict(
                    os.environ,
                    {
                        "no_proxy": "127.0.0.1",
                        CERTIFICATE: str(self.client_certificate),
                        KEY: str(self.client_key),
                    },
                ),
            ):
                self.assertEqual(BBCTransport().get(url), b'{"media":[]}')
            self.assertEqual(media_requests, [("/ordinary-media", None)])
