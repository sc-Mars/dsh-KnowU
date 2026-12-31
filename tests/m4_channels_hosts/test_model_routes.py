"""Additive internal HTTP model control routes (/internal/model/*)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from m4_channels_hosts.http import HttpRequest, InternalTokenStore, build_http_application
from m4_channels_hosts.runtime import RuntimeStatus
from tests.m4_channels_hosts.support import build_dispatcher


class _FakeControls:
    def __init__(self):
        self.calls = []
        self._auto = True

    def status(self):
        return {
            "model": {"state": "absent", "auto_download": self._auto},
            "auto_download": self._auto,
            "network_notice": {
                "notice_id": "network_exception_v1",
                "first_time": True,
                "text": "首次运行联网例外说明",
            },
        }

    def retry(self):
        self.calls.append("retry")
        return {"model": {"state": "ready", "auto_download": self._auto}, "auto_download": self._auto}

    def set_auto_download(self, enabled):
        self.calls.append(("auto", enabled))
        self._auto = enabled
        return {"model": {"state": "absent", "auto_download": enabled}, "auto_download": enabled}


class ModelControlRoutesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-model-routes-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dispatcher, _fake, _params, _ledger = build_dispatcher(self.root)
        self.token_store = InternalTokenStore(self.root / "internal_token")
        self.controls = _FakeControls()
        self.app = self._app(self.controls)
        self.app.prepare()
        self.token = self.token_store.ensure_token()

    def _app(self, controls):
        return build_http_application(
            dispatcher=self.dispatcher,
            status=RuntimeStatus(),
            token_store=self.token_store,
            model_controls=controls,
        )

    def _call(self, path, payload=None, *, token=None, body=None):
        headers = {} if token is None else {"x-knowu-internal": token}
        return self.app.handle(
            HttpRequest(
                headers=headers,
                client_host="127.0.0.1",
                method="POST",
                path=path,
                body=json.dumps(payload if payload is not None else {}).encode("utf-8") if body is None else body,
            )
        )

    @staticmethod
    def _json(response):
        return json.loads(response.body.decode("utf-8"))

    def test_route_table_has_additive_model_routes_with_internal_auth(self):
        table = {(item["method"], item["path"]): item for item in self.app.route_table()}
        self.assertEqual(table[("POST", "/internal/model/status")]["tier"], "read-only")
        self.assertEqual(table[("POST", "/internal/model/retry")]["tier"], "controlled-write")
        self.assertEqual(table[("POST", "/internal/model/auto-download")]["tier"], "controlled-write")
        for path in ("/internal/model/status", "/internal/model/retry", "/internal/model/auto-download"):
            self.assertEqual(table[("POST", path)]["auth"], "internal")

    def test_model_routes_require_internal_token(self):
        for path in ("/internal/model/status", "/internal/model/retry", "/internal/model/auto-download"):
            response = self._call(path, {})
            self.assertEqual(response.status, 401)
            self.assertEqual(self._json(response)["error"]["code"], "internal_auth_missing")
            response = self._call(path, {}, token="wrong-" + "x" * 20)
            self.assertEqual(response.status, 401)
            self.assertEqual(self._json(response)["error"]["code"], "internal_auth_invalid")

    def test_status_retry_and_auto_download_controls(self):
        response = self._call("/internal/model/status", token=self.token)
        self.assertEqual(response.status, 200)
        payload = self._json(response)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["auto_download"], True)
        self.assertEqual(payload["data"]["network_notice"]["notice_id"], "network_exception_v1")
        response = self._call("/internal/model/retry", {}, token=self.token)
        self.assertEqual(response.status, 200)
        self.assertEqual(self._json(response)["data"]["model"]["state"], "ready")
        response = self._call("/internal/model/auto-download", {"enabled": False}, token=self.token)
        self.assertEqual(response.status, 200)
        self.assertEqual(self._json(response)["data"]["auto_download"], False)
        self.assertEqual(self.controls.calls, ["retry", ("auto", False)])
        response = self._call("/internal/model/status", token=self.token)
        self.assertEqual(self._json(response)["data"]["auto_download"], False)

    def test_auto_download_requires_boolean_enabled(self):
        for payload in ({}, {"enabled": "off"}, {"enabled": 0}):
            with self.subTest(payload=payload):
                response = self._call("/internal/model/auto-download", payload, token=self.token)
                self.assertEqual(response.status, 400)
                self.assertEqual(self._json(response)["error"]["code"], "invalid_argument")
        self.assertEqual(self.controls.calls, [])

    def test_unwired_model_controls_are_structured_503(self):
        self.app = self._app(None)
        response = self._call("/internal/model/status", token=self.token)
        self.assertEqual(response.status, 503)
        payload = self._json(response)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "model_controls_unavailable")
        self.assertNotIn("Traceback", response.body.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
