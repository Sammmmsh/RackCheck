import socket
import socketserver
import struct
import threading
import unittest
from unittest.mock import Mock, patch

from rackcheck.probes import _dns_read_exact, dns_packet, dns_query, probe


def reply(request, truncated=False):
    flags = 0x8380 if truncated else 0x8180
    data = request[:2] + struct.pack("!HHHHH", flags, 1, 0 if truncated else 1, 0, 0) + request[12:]
    if not truncated:
        kind = struct.unpack("!H", request[-4:-2])[0]
        address = b"\x00" * 15 + b"\x01" if kind == 28 else b"\x7f\x00\x00\x01"
        data += b"\xc0\x0c" + struct.pack("!HHIH", kind, 1, 0, len(address)) + address
    return data


class UdpHandler(socketserver.BaseRequestHandler):
    def handle(self):
        request, sock = self.request
        self.server.requests.append(request)
        data = reply(request, self.server.truncated)
        if self.server.wrong_question:
            data = data[:13] + b"x" + data[14:]
        sock.sendto(data, self.client_address)


class TcpHandler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(1)

        def read(length):
            data = b""
            while len(data) < length:
                chunk = self.request.recv(length - len(data))
                if not chunk:
                    return data
                data += chunk
            return data

        length = struct.unpack("!H", read(2))[0]
        request = read(length)
        self.server.requests.append(request)
        data = reply(request, self.server.mode == "truncated")
        if self.server.mode == "wrong-id":
            data = bytes([data[0] ^ 0xFF]) + data[1:]
        frame = struct.pack("!H", len(data)) + data
        if self.server.mode == "short-header":
            frame = frame[:1]
        elif self.server.mode == "short-body":
            frame = frame[:-1]
        elif self.server.mode == "invalid-length":
            frame = b"\x00\x00"
        # Exercise a stream, not a single datagram-sized recv contract.
        for start in range(0, len(frame), 3):
            self.request.sendall(frame[start:start + 3])


class DnsTransportTests(unittest.TestCase):
    def setUp(self):
        self.tcp = socketserver.TCPServer(("127.0.0.1", 0), TcpHandler)
        self.addCleanup(self.tcp.server_close)
        self.udp = socketserver.UDPServer(self.tcp.server_address, UdpHandler)
        self.addCleanup(self.udp.server_close)
        self.tcp.mode = "success"
        self.udp.truncated = True
        self.udp.wrong_question = False
        for server in (self.tcp, self.udp):
            server.requests = []
            thread = threading.Thread(target=server.serve_forever,
                                      kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            self.addCleanup(server.shutdown)
        self.target = {"name": "lab.test", "server": "127.0.0.1",
                       "port": self.tcp.server_address[1]}

    def test_truncated_udp_retries_same_question_over_tcp(self):
        self.assertEqual(dns_query(self.target, 1)["addresses"], ["127.0.0.1"])
        self.assertEqual(self.tcp.requests, self.udp.requests)
        self.assertEqual(len(self.tcp.requests), 1)

    def test_complete_udp_does_not_open_tcp_connection(self):
        self.udp.truncated = False
        self.assertTrue(dns_query(self.target, 1)["ok"])
        self.assertEqual(self.tcp.requests, [])

    def test_both_address_families_can_fall_back(self):
        self.target["expected_addresses"] = ["127.0.0.1", "::1"]
        self.assertEqual(dns_query(self.target, 1)["addresses"], ["127.0.0.1", "::1"])
        self.assertEqual(self.tcp.requests, self.udp.requests)
        self.assertEqual(len(self.tcp.requests), 2)

    def test_mismatched_truncated_question_does_not_trigger_tcp(self):
        self.udp.wrong_question = True
        result = probe("dns", self.target, 1)
        self.assertFalse(result["ok"])
        self.assertIn("question", result["error"])
        self.assertEqual(self.tcp.requests, [])

    def test_tcp_response_is_still_validated(self):
        self.tcp.mode = "wrong-id"
        result = probe("dns", self.target, 1)
        self.assertFalse(result["ok"])
        self.assertIn("transaction", result["error"])

    def test_incomplete_tcp_frames_fail_without_hanging(self):
        for mode in ("short-header", "short-body", "invalid-length"):
            with self.subTest(mode=mode):
                self.tcp.mode = mode
                result = probe("dns", self.target, 1)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_kind"], "network")

    def test_truncated_tcp_response_fails_without_another_retry(self):
        self.tcp.mode = "truncated"
        result = dns_query(self.target, 1)
        self.assertEqual(result["error_kind"], "truncated")
        self.assertEqual(len(self.tcp.requests), 1)

    def test_tcp_refusal_is_reported(self):
        self.tcp.shutdown()
        self.tcp.server_close()
        result = probe("dns", self.target, 1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_kind"], "refused")


class DnsDeadlineTests(unittest.TestCase):
    def test_partial_reads_do_not_extend_the_deadline(self):
        sock = Mock()
        sock.recv.return_value = b"x"
        with patch("rackcheck.probes.time.monotonic", side_effect=[10, 10.5, 11]):
            with self.assertRaises(TimeoutError):
                _dns_read_exact(sock, 3, deadline=11)
        self.assertEqual(sock.recv.call_count, 2)
        self.assertEqual([call.args[0] for call in sock.settimeout.call_args_list], [1, 0.5])

    def test_udp_and_tcp_share_one_deadline(self):
        udp = Mock()
        udp.__enter__ = Mock(return_value=udp)
        udp.__exit__ = Mock(return_value=False)
        request = dns_packet("lab.test", b"\x12\x34")
        udp.recv.return_value = reply(request, truncated=True)
        target = {"name": "lab.test", "server": "127.0.0.1", "port": 53}
        with patch("rackcheck.probes.socket.socket", return_value=udp), \
             patch("rackcheck.probes.dns_packet", return_value=request), \
             patch("rackcheck.probes.time.monotonic", side_effect=[10, 10, 10.2, 10.4]), \
             patch("rackcheck.probes._dns_tcp_query", return_value={"ok": True, "addresses": ["127.0.0.1"]}) as tcp:
            self.assertTrue(dns_query(target, 1)["ok"])
        tcp.assert_called_once_with("127.0.0.1", 53, socket.AF_INET, request, 11)
