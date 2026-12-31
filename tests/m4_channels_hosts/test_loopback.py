import unittest

from m4_channels_hosts.loopback import (
    EndpointError,
    LoopbackEndpoint,
    format_port_file,
    is_loopback_host,
    parse_port_file,
)


class LoopbackHostTests(unittest.TestCase):
    def test_only_explicit_loopback_ip_literals_are_accepted(self):
        self.assertTrue(is_loopback_host("127.0.0.1"))
        self.assertTrue(is_loopback_host("::1"))
        for host in ("localhost", "0.0.0.0", "::", "192.168.1.20", "127.0.0.1 ", "127.0.0.1:80", ""):
            with self.subTest(host=host):
                self.assertFalse(is_loopback_host(host))

    def test_endpoint_validates_host_and_ports(self):
        endpoint = LoopbackEndpoint("127.0.0.1", 8765, 8767)
        self.assertEqual(endpoint.host, "127.0.0.1")
        self.assertEqual(endpoint.port_start, 8765)
        self.assertEqual(endpoint.port_end, 8767)
        self.assertEqual(endpoint.candidate_ports(), (8765, 8766, 8767))
        self.assertEqual(endpoint.base_url(8766), "http://127.0.0.1:8766")
        self.assertEqual(LoopbackEndpoint("::1", 8765, 8765).base_url(8765), "http://[::1]:8765")

    def test_invalid_endpoint_inputs_are_structured_errors(self):
        cases = [
            (("0.0.0.0", 8765, 8790), "ENDPOINT_INVALID_HOST"),
            (("localhost", 8765, 8790), "ENDPOINT_INVALID_HOST"),
            (("127.0.0.1", 0, 8790), "ENDPOINT_INVALID_PORT"),
            (("127.0.0.1", 8765, 65536), "ENDPOINT_INVALID_PORT"),
            (("127.0.0.1", True, 8790), "ENDPOINT_INVALID_PORT"),
            (("127.0.0.1", 8791, 8790), "ENDPOINT_INVALID_PORT_RANGE"),
        ]
        for args, code in cases:
            with self.subTest(args=args):
                with self.assertRaises(EndpointError) as ctx:
                    LoopbackEndpoint(*args)
                self.assertEqual(ctx.exception.code, code)

    def test_base_url_rejects_out_of_range_port(self):
        endpoint = LoopbackEndpoint("127.0.0.1", 8765, 8767)
        with self.assertRaises(EndpointError) as ctx:
            endpoint.base_url(9000)
        self.assertEqual(ctx.exception.code, "ENDPOINT_PORT_OUT_OF_RANGE")


class PortFileCodecTests(unittest.TestCase):
    def test_valid_port_file_forms(self):
        self.assertEqual(parse_port_file("8765"), 8765)
        self.assertEqual(parse_port_file("8765\n"), 8765)
        self.assertEqual(parse_port_file("8765\r\n"), 8765)
        self.assertEqual(parse_port_file("1"), 1)
        self.assertEqual(parse_port_file("65535\n"), 65535)

    def test_invalid_port_file_forms(self):
        for text in ("", " 8765", "8765 ", "08765", "8765\n\n", "8765\r", "-1", "abc", "65536", "0", "8765 1"):
            with self.subTest(text=text):
                with self.assertRaises(EndpointError) as ctx:
                    parse_port_file(text)
                self.assertEqual(ctx.exception.code, "PORT_FILE_INVALID")

    def test_format_and_round_trip(self):
        self.assertEqual(format_port_file(8765), "8765\n")
        self.assertEqual(parse_port_file(format_port_file(65535)), 65535)
        for value in (0, 65536, True, "8765"):
            with self.subTest(value=value):
                with self.assertRaises(EndpointError):
                    format_port_file(value)
