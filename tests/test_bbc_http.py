"""Offline transport policy tests. All addresses and payloads are synthetic."""

import io
import threading
import unittest
from concurrent.futures import CancelledError
from unittest.mock import Mock, patch

from limegrove.bbc import BBCClient, Programme
from limegrove.bbc_http import BBCError, BBCTransport, _TimedResponse, request_scope
from limegrove.subtitles import MAX_CAPTION_BYTES

_MASTER = "https://cdn.example.invalid/show/master.m3u8"
_OTHER = "https://other.example.invalid/file?key=synthetic"


class Response(io.BytesIO):
    def __init__(self, status=200, location=None, payload=b"fixture"):
        super().__init__(payload)
        self.status = status
        self.headers = {"Location": location} if location is not None else {}
        self.reads = []

    def read(self, size):
        self.reads.append(size)
        return super().read(size)


class TransportTest(unittest.TestCase):
    def setUp(self):
        self.transport = BBCTransport(allow_loopback=True)
        self.transport._opener = Mock()
        self.client = BBCClient(transport=self.transport, uhd_selector=None)

    def supply(self, *responses):
        self.transport._opener.open.side_effect = responses
        for response in responses:
            if isinstance(response, Response):
                self.addCleanup(lambda value=response: self.assertTrue(value.closed))

    def destinations(self):
        return [args[0].full_url for args, _ in self.transport._opener.open.call_args_list]

    def test_redirect_bodies_never_read(self):
        responses = [Response(code, f"../next/{code}") for code in (301, 302, 303, 307, 308)]
        final = Response()
        self.supply(*responses, final)
        self.assertEqual(
            self.transport.get_with_url(_MASTER, same_origin=True, limit=7),
            (b"fixture", "https://cdn.example.invalid/next/308"),
        )
        for response in responses:
            self.assertEqual(response.reads, [])
        self.assertEqual(final.reads, [8])

    def test_opener_closes_redirect_without_waiting_for_unavailable_body(self):
        sock = Mock()
        first, second = io.BytesIO(), io.BytesIO()
        sock.makefile.side_effect = [io.BufferedReader(first), io.BufferedReader(second)]
        headers = iter(
            [
                b"HTTP/1.1 302 Found\r\nLocation: /child\r\nContent-Length: 9999999\r\n\r\n",
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n",
                b"2\r\nOK\r\n0\r\n\r\n",
            ]
        )

        def receive(buffer):
            data = next(headers)
            if data.startswith(b"HTTP/1.1 200"):
                self.assertTrue(first.closed)
            buffer[: len(data)] = data
            return len(data)

        sock.recv_into.side_effect = receive
        with (
            patch("urllib.request.getproxies", return_value={}),
            patch("socket.create_connection", return_value=sock) as connection,
            request_scope(threading.Event()),
        ):
            result = BBCTransport(allow_loopback=True).get_with_url(
                "http://127.0.0.1:8080/start", limit=2, same_origin=True
            )
        self.assertEqual(connection.call_count, 2)
        self.assertEqual(result, (b"OK", "http://127.0.0.1:8080/child"))
        self.assertTrue(second.closed)

    def test_invalid_hops_are_never_contacted(self):
        for destination in (
            None,
            "",
            _MASTER,
            "file:///tmp/ignored",
            "http://127.0.0.1/ignored",
            "https://user@cdn.example.invalid/path",
            "https://[malformed",
            "https://cdn.example.invalid:444/show",
            "https://cdn.example.invalid#fragment",
            _OTHER,
        ):
            with self.subTest(destination=destination):
                self.transport._opener.reset_mock()
                redirect = Response(302, destination)
                self.supply(redirect)
                with self.assertRaises(BBCError) as failed:
                    self.client.fetch_manifest_with_url(_MASTER, same_origin=True)
                self.assertNotIn("synthetic", str(failed.exception))
                self.assertEqual(self.destinations(), [_MASTER])
                self.assertEqual(redirect.reads, [])

    def test_limit_and_loop(self):
        for destinations in (["/other", _MASTER], [f"/{i}" for i in range(6)]):
            with self.subTest(destinations=destinations):
                self.transport._opener.reset_mock()
                self.supply(*(Response(307, dest) for dest in destinations))
                with self.assertRaisesRegex(BBCError, "too many"):
                    self.transport.get(_MASTER)
                self.assertEqual(len(self.destinations()), len(destinations))

    def test_top_level_media_redirect_allowed(self):
        self.supply(Response(302, _OTHER), Response())
        self.assertEqual(self.client.fetch_manifest_with_url(_MASTER), (b"fixture", _OTHER))
        self.assertEqual(self.destinations(), [_MASTER, _OTHER])

    def test_artwork_host_enforced_for_every_hop(self):
        image = "https://ichef.bbci.co.uk/path"
        self.supply(Response(301, "/moved"), Response(302, _OTHER))
        with self.assertRaisesRegex(BBCError, "unsafe"):
            self.client.fetch_artwork(Programme("m0123456", "Title", image_url=image))
        self.assertEqual(self.destinations(), [image, "https://ichef.bbci.co.uk/moved"])

    def test_initialization_never_redirects(self):
        self.supply(Response(308, "/same"))
        with self.assertRaisesRegex(BBCError, "initialization request was redirected"):
            self.client.fetch_initialization(_MASTER, limit=32)
        self.assertEqual(self.destinations(), [_MASTER])

    def test_caption_size_limit(self):
        response = Response(payload=b"x" * (MAX_CAPTION_BYTES + 1))
        self.supply(response)
        with self.assertRaisesRegex(BBCError, "size limit"):
            self.client.fetch_captions(_MASTER)
        self.assertEqual(response.reads, [1024 * 1024 + 1])

    def test_denied_and_transient_failures(self):
        for code in (401, 403, 502, 503, 504):
            with self.subTest(code=code):
                self.transport._opener.reset_mock()
                count = 2 if code >= 500 else 1
                responses = [Response(code) for _ in range(count)]
                self.supply(*responses)
                with self.assertRaises(BBCError) as failed:
                    self.transport.get(_OTHER)
                self.assertEqual(failed.exception.status, code)
                self.assertNotIn("synthetic", str(failed.exception))
                self.assertEqual(self.destinations(), [_OTHER] * count)
                self.assertFalse(any(response.reads for response in responses))

    def test_redirect_and_retry_share_the_original_deadline(self):
        self.supply(Response(503), Response(301, "/other"), Response())
        with (
            patch("limegrove.bbc_http.time.monotonic", side_effect=[0, 1, 2, 3, 4, 5, 6, 9]),
            self.assertRaisesRegex(BBCError, "too long"),
        ):
            self.transport.get(_MASTER)
        self.assertEqual(
            [kw["timeout"] for _, kw in self.transport._opener.open.call_args_list],
            [7, 5, 3],
        )

    def test_cancellation_scope_restored_before_next_job(self):
        cancel = threading.Event()
        cancel.set()
        with request_scope(cancel), self.assertRaises(CancelledError):
            self.transport.get(_MASTER)
        self.transport._opener.open.assert_not_called()
        self.supply(Response())
        self.assertEqual(self.transport.get(_MASTER), b"fixture")

    def test_deadline_checked_inside_trickling_body_and_headers(self):
        for data in (b"H", b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\n"):
            with self.subTest(data=data):
                sock = Mock()
                stream = io.BytesIO()
                sock.makefile.return_value = io.BufferedReader(stream)
                values = iter([data, b"x", b"y"])

                def receive(buffer, values=values):
                    part = next(values)
                    buffer[: len(part)] = part
                    return len(part)

                sock.recv_into.side_effect = receive
                with (
                    patch("limegrove.bbc_http.time.monotonic", side_effect=[0, 1, 2, 3]),
                    self.assertRaisesRegex(BBCError, "too long"),
                    _TimedResponse(sock, deadline=3) as response,
                ):
                    response.begin()
                    response.read(100)
                self.assertTrue(stream.closed)
                self.assertEqual(sock.recv_into.call_count, 3)

    def test_cancel_idle_read_before_timeout(self):
        cancel = threading.Event()
        sock = Mock()
        stream = io.BytesIO()
        sock.makefile.return_value = io.BufferedReader(stream)

        def idle(_buffer):
            cancel.set()
            raise TimeoutError

        sock.recv_into.side_effect = idle
        with (
            patch("limegrove.bbc_http.time.monotonic", return_value=0),
            request_scope(cancel),
            self.assertRaises(CancelledError),
            _TimedResponse(sock, deadline=8) as response,
        ):
            response.begin()
        sock.settimeout.assert_called_once_with(0.25)
        self.assertTrue(stream.closed)
