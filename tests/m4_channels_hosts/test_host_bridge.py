"""M4 host bridge component tests: fail-closed descriptor checks and loopback slices."""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from common.diagnostics import KnowUError
from m4_channels_hosts.bridge import DshHostReaderClient

_POINTER = {
    "host": "dsh",
    "session": "s",
    "turn": "1",
    "offset": {"start": 0, "end": 4},
    "sha256": "x",
}


class HostBridgeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="knowu-host-bridge-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.client = DshHostReaderClient(self.root, timeout_ms=1000)

    def test_missing_and_non_loopback_descriptor_fail_closed(self):
        with self.assertRaises(KnowUError) as missing:
            self.client.read_slice(_POINTER)
        self.assertEqual(missing.exception.code, "reference_host_unavailable")
        self.assertEqual(missing.exception.details["reason"], "descriptor_missing")
        connect = self.root / "connect"
        connect.mkdir(parents=True, exist_ok=True)
        (connect / "host-reader.json").write_text(
            json.dumps({"url": "http://192.0.2.10:1234", "token": "secret-token"}),
            encoding="utf-8",
        )
        with self.assertRaises(KnowUError) as non_loopback:
            self.client.read_slice(_POINTER)
        self.assertEqual(non_loopback.exception.code, "reference_host_unavailable")
        self.assertEqual(non_loopback.exception.details["reason"], "non_loopback_bridge")
        with self.assertRaises(KnowUError) as bad_pointer:
            self.client.read_slice("not-a-pointer")  # type: ignore[arg-type]
        self.assertEqual(bad_pointer.exception.code, "reference_pointer_not_found")

    def test_loopback_slice_success_and_error_mapping(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.headers.get("Authorization") != "Bearer secret-token":
                    payload = {"ok": False, "error": {"code": "reference_host_unavailable", "message": "auth"}}
                elif body.get("offset", {}).get("end") == 999:
                    payload = {"ok": False, "error": {"code": "reference_pointer_out_of_range", "message": "range"}}
                else:
                    payload = {"ok": True, "text": "甲\n乙😀"}
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        connect = self.root / "connect"
        connect.mkdir(parents=True, exist_ok=True)
        (connect / "host-reader.json").write_text(
            json.dumps({"url": f"http://127.0.0.1:{server.server_port}", "token": "secret-token"}),
            encoding="utf-8",
        )
        self.assertEqual(self.client.read_slice(_POINTER), "甲\n乙😀")
        with self.assertRaises(KnowUError) as out_of_range:
            self.client.read_slice({**_POINTER, "offset": {"start": 0, "end": 999}})
        self.assertEqual(out_of_range.exception.code, "reference_pointer_out_of_range")


if __name__ == "__main__":
    unittest.main()
