import json
import unittest

from common.diagnostics import Diagnostic, KnowUError


class DiagnosticTests(unittest.TestCase):
    def test_diagnostic_is_json_serialisable(self):
        diagnostic = Diagnostic(
            code="DEMO_WARNING",
            message="demo",
            severity="warning",
            details={"file": "x.json", "key": "a.b"},
        )
        payload = diagnostic.to_dict()
        self.assertEqual(payload["code"], "DEMO_WARNING")
        self.assertEqual(payload["severity"], "warning")
        self.assertEqual(payload["details"]["key"], "a.b")
        self.assertEqual(json.loads(json.dumps(payload))["code"], "DEMO_WARNING")

    def test_diagnostic_rejects_bad_severity_and_empty_code(self):
        with self.assertRaises(ValueError):
            Diagnostic(code="X", message="m", severity="fatal")
        with self.assertRaises(ValueError):
            Diagnostic(code="", message="m")


class KnowUErrorTests(unittest.TestCase):
    def test_error_exposes_code_and_structured_diagnostic(self):
        error = KnowUError("E_DEMO", "broken", details={"field": "x"})
        self.assertEqual(error.code, "E_DEMO")
        self.assertEqual(str(error), "broken")
        self.assertEqual(error.to_diagnostic().code, "E_DEMO")
        self.assertEqual(error.to_dict()["details"], {"field": "x"})

    def test_error_requires_code(self):
        with self.assertRaises(ValueError):
            KnowUError("", "no code")
