#!/usr/bin/env python3
"""Pre-deploy hardening tests (spec B7): slowloris read deadline,
header/body size caps, concurrent-connection cap, and case-insensitive
deposit-address refusal. Raw sockets where the point is wire behaviour;
upstream is mocked, no quote quota is touched. Stdlib only."""
import json
import socket
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
import server  # noqa: E402


def read_all(sock, timeout=5.0):
    sock.settimeout(timeout)
    chunks = []
    try:
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
    except (socket.timeout, ConnectionResetError):
        pass
    return b"".join(chunks)


def status_of(raw):
    first = raw.split(b"\r\n", 1)[0].decode(errors="replace")
    parts = first.split()
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None


class DepositAddressCaseInsensitive(unittest.TestCase):
    def test_key_variants_all_detected(self):
        for key in ("depositAddress", "deposit_address", "DepositAddress",
                    "DEPOSITADDRESS", "deposit-address", "Deposit_Address",
                    "DEPOSIT_ADDRESS", "depositAddresses",
                    "Deposit-Addresses"):
            self.assertTrue(server._contains_deposit_address(
                {"quote": {"nested": [{key: "0xabc"}]}}), key)

    def test_empty_and_unrelated_keys_do_not_abort(self):
        for body in ({"depositAddress": ""}, {"depositAddress": None},
                     {"DepositAddress": []},
                     {"depositType": "ORIGIN_CHAIN"},
                     {"quote": {"amountOut": "1", "refundTo": "x"}}):
            self.assertFalse(server._contains_deposit_address(body), body)

    def test_fetch_quote_aborts_on_cased_deposit_address(self):
        # The one quote-response path: a 201 carrying a deposit address
        # under any casing is refused whole, no amounts leak through.
        for key in ("DepositAddress", "DEPOSITADDRESS", "deposit-address"):
            body = json.dumps({"quote": {"amountOut": "5", key: "0xabc"}})
            response = mock.MagicMock()
            response.status = 201
            response.read.return_value = body.encode()
            opener = mock.MagicMock()
            opener.open.return_value.__enter__.return_value = response
            with mock.patch.object(server.urllib.request, "build_opener",
                                   return_value=opener):
                result = server.fetch_quote(
                    server.PAIRS["bnb-wnear"], 10 ** 17, "public")
            self.assertFalse(result["ok"], key)
            self.assertEqual(result["errorCode"],
                             "deposit_address_refused", key)
            self.assertNotIn("amountOut", result, key)


class HardeningHttp(unittest.TestCase):
    """Live handler on an ephemeral port via make_server (the bounded
    server main() uses), with a short read deadline so slowloris tests
    run in about a second."""

    @classmethod
    def setUpClass(cls):
        cls.timeout_patch = mock.patch.object(
            server, "REQUEST_READ_TIMEOUT_SECONDS", 0.6)
        cls.timeout_patch.start()
        cls.conf_patch = mock.patch.object(
            server, "confidential_available", return_value=False)
        cls.conf_patch.start()
        cls.httpd = server.make_server("127.0.0.1", 0, max_connections=4)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.conf_patch.stop()
        cls.timeout_patch.stop()

    def setUp(self):
        with server._cache_lock:
            server._cache.clear()
            server._last_analyze.clear()

    def raw(self, payload, timeout=5.0):
        with socket.create_connection(("127.0.0.1", self.port),
                                      timeout=timeout) as sock:
            try:
                sock.sendall(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return read_all(sock, timeout)

    def get_pairs_status(self):
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/api/pairs",
                    timeout=5) as response:
                response.read()
                return response.status
        except urllib.error.HTTPError as error:
            error.read()
            return error.code

    # -- slowloris ----------------------------------------------------
    def test_slow_header_drip_is_cut_at_deadline_and_server_stays_up(self):
        started = time.monotonic()
        with socket.create_connection(("127.0.0.1", self.port),
                                      timeout=5) as sock:
            sock.sendall(b"GET /api/pairs HTTP/1.1\r\nHost: x\r\nX-Drip: ")
            # A normal request is served while the slow one is held.
            self.assertEqual(self.get_pairs_status(), 200)
            # Dripping a byte every 0.2s must not extend the 0.6s total
            # deadline: the server closes the connection anyway.
            sock.settimeout(5)
            closed_at = None
            try:
                while time.monotonic() - started < 4:
                    sock.sendall(b"a")
                    sock.settimeout(0.2)
                    try:
                        if sock.recv(4096) == b"":
                            closed_at = time.monotonic() - started
                            break
                    except socket.timeout:
                        continue
            except (BrokenPipeError, ConnectionResetError):
                closed_at = time.monotonic() - started
        self.assertIsNotNone(closed_at, "slow connection was never cut")
        self.assertLess(closed_at, 2.5)
        self.assertEqual(self.get_pairs_status(), 200)

    def test_slow_body_drip_is_cut_at_deadline(self):
        body = b'{"snapshot": {}}'
        started = time.monotonic()
        with socket.create_connection(("127.0.0.1", self.port),
                                      timeout=5) as sock:
            sock.sendall(
                b"POST /api/score HTTP/1.1\r\nHost: x\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: 100\r\n\r\n" + body)
            raw = read_all(sock, timeout=5)
            elapsed = time.monotonic() - started
        # Cut by the deadline, not after 100 bytes eventually arrive,
        # and no score was computed from the partial body.
        self.assertLess(elapsed, 2.5)
        self.assertNotIn(b'"ok": true', raw)
        self.assertEqual(self.get_pairs_status(), 200)

    def test_slow_upstream_after_body_does_not_trip_read_deadline(self):
        # Quote latency happens after the body is fully read; a handler
        # busy well past the 0.6s read deadline still answers 200.
        def slow_analyze(*args, **kwargs):
            time.sleep(1.2)
            return {"ok": True, "pair": "bnb-wnear"}

        payload = json.dumps(
            {"pair": "bnb-wnear", "amountToken": 0.1}).encode()
        with mock.patch.object(server, "analyze", slow_analyze):
            raw = self.raw(
                b"POST /api/analyze HTTP/1.1\r\nHost: x\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(payload)).encode()
                + b"\r\n\r\n" + payload, timeout=5)
        self.assertEqual(status_of(raw), 200, raw[:200])

    # -- size caps ------------------------------------------------------
    def test_oversize_header_block_is_431(self):
        raw = self.raw(b"GET / HTTP/1.1\r\nHost: x\r\nX-Big: "
                       + b"a" * 20000 + b"\r\n\r\n")
        self.assertEqual(status_of(raw), 431, raw[:200])
        self.assertEqual(self.get_pairs_status(), 200)

    def test_too_many_header_lines_is_431(self):
        lines = b"".join(b"X-H%d: v\r\n" % i for i in range(70))
        raw = self.raw(b"GET / HTTP/1.1\r\nHost: x\r\n" + lines + b"\r\n")
        self.assertEqual(status_of(raw), 431, raw[:200])
        self.assertEqual(self.get_pairs_status(), 200)

    def test_oversize_request_line_is_414(self):
        raw = self.raw(b"GET /" + b"a" * 9000 + b" HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertEqual(status_of(raw), 414, raw[:200])
        self.assertEqual(self.get_pairs_status(), 200)

    def test_oversize_body_is_400(self):
        raw = self.raw(
            b"POST /api/score HTTP/1.1\r\nHost: x\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: 70000\r\n\r\n{}")
        self.assertEqual(status_of(raw), 400, raw[:200])

    def test_duplicate_content_length_and_transfer_encoding_are_400(self):
        raw = self.raw(
            b"POST /api/score HTTP/1.1\r\nHost: x\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}")
        self.assertEqual(status_of(raw), 400, raw[:200])
        raw = self.raw(
            b"POST /api/score HTTP/1.1\r\nHost: x\r\n"
            b"Content-Type: application/json\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n")
        self.assertEqual(status_of(raw), 400, raw[:200])
        self.assertEqual(self.get_pairs_status(), 200)

    def test_normal_request_still_works(self):
        self.assertEqual(self.get_pairs_status(), 200)


class ConnectionCap(unittest.TestCase):
    def test_over_cap_gets_503_and_slots_are_released(self):
        with mock.patch.object(server, "REQUEST_READ_TIMEOUT_SECONDS", 5.0), \
                mock.patch.object(server, "confidential_available",
                                  return_value=False):
            httpd = server.make_server("127.0.0.1", 0, max_connections=2)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever,
                                      daemon=True)
            thread.start()
            held = []
            try:
                for _ in range(2):
                    sock = socket.create_connection(("127.0.0.1", port),
                                                    timeout=5)
                    sock.sendall(b"GET /api/pairs HTTP/1.1\r\nHost: x\r\n")
                    held.append(sock)
                time.sleep(0.3)  # both slots taken by the slow pair
                with socket.create_connection(("127.0.0.1", port),
                                              timeout=5) as third:
                    third.sendall(b"GET /api/pairs HTTP/1.1\r\n"
                                  b"Host: x\r\n\r\n")
                    raw = read_all(third, timeout=5)
                self.assertEqual(status_of(raw), 503, raw[:200])
                self.assertIn(b"Retry-After", raw)
                # Releasing the held connections frees slots again.
                for sock in held:
                    sock.close()
                held = []
                deadline = time.monotonic() + 3
                status = None
                while time.monotonic() < deadline:
                    try:
                        with urllib.request.urlopen(
                                f"http://127.0.0.1:{port}/api/pairs",
                                timeout=2) as response:
                            response.read()
                            status = response.status
                    except urllib.error.HTTPError as error:
                        error.read()
                        status = error.code
                    if status == 200:
                        break
                    time.sleep(0.1)
                self.assertEqual(status, 200)
            finally:
                for sock in held:
                    sock.close()
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
