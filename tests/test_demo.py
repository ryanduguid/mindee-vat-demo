import io
import json
import runpy
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from unittest.mock import mock_open, patch

import mindee_client
import oa_client
import pipeline
import vat_check
from oa_client import OAClient


ROOT = Path(pipeline.__file__).resolve().parent


class DemoTests(unittest.TestCase):
    def test_domestic_and_unmodelled_invoice_outcomes(self):
        invoice = {"supplier_country": "MT", "customer_country": "MT", "vat_amount": 10, "vat_rate": 0.10}
        cases = [
            (invoice, {}, "info", "Could not confirm"),
            (invoice, {"standard_rate": 0.20}, "warn", "Invoice applied 10%"),
            ({**invoice, "customer_country": "FR"}, {}, "info", "B2C"),
        ]
        for facts, rules, status, detail in cases:
            with self.subTest(facts=facts, rules=rules):
                result = vat_check.check(facts, {"rules": rules})
                self.assertEqual(result["status"], status)
                self.assertIn(detail, result["detail"])

    def test_offline_cli_renders_bundled_data(self):
        script = str(ROOT / "pipeline.py")
        client = OAClient(token=None)
        bundled = ROOT / "samples" / "mt_domestic.json"
        fixture = json.loads(bundled.read_text(encoding="utf-8"))
        fixture["supplier_name"] = "Croft Manor"
        with (
            TemporaryDirectory() as directory,
            patch.object(oa_client, "OAClient", return_value=client),
            patch.object(pipeline, "OAClient", return_value=client),
            patch.multiple(mindee_client, MINDEE_API_KEY=""),
            patch("urllib.request.urlopen", side_effect=AssertionError("Network forbidden")),
        ):
            with (
                redirect_stdout(io.StringIO()) as default,
                patch.object(sys, "argv", [script]),
                self.assertRaises(SystemExit) as exit_status,
            ):
                runpy.run_path(script, run_name="__main__")
            self.assertEqual(exit_status.exception.code, 0)
            explicit = Path(directory) / "custom.json"
            explicit.write_text(json.dumps(fixture), encoding="utf-8")
            with redirect_stdout(io.StringIO()) as custom:
                self.assertEqual(pipeline.main([script, str(explicit)]), 0)
        self.assertIn("[MOCK", default.getvalue())
        self.assertIn("📄", default.getvalue())
        self.assertIn("OpenAccountants →", default.getvalue())
        self.assertIn("Croft Manor", custom.getvalue())

    def test_provider_selection_passes_through_the_extracted_records(self):
        fixture = json.loads((ROOT / "samples" / "mt_domestic.json").read_text(encoding="utf-8"))
        with (
            patch.multiple(mindee_client, MINDEE_API_KEY="fixture"),
            patch.object(mindee_client, "_extract_live", return_value=fixture) as extract,
        ):
            self.assertEqual(mindee_client.extract("example.pdf"), fixture)
        extract.assert_called_once_with("example.pdf")

    def test_pdf_option_dispatches_to_the_invoice_reader(self):
        with (
            patch.object(pipeline, "OAClient", return_value=OAClient(token=None)),
            patch.object(pipeline, "run_one") as run,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(pipeline.main(["pipeline.py", "--pdf", "example.pdf"]), 0)
        self.assertEqual(run.call_args.args[0], "example.pdf")

    def test_adapter_decodes_both_response_formats(self):
        client = OAClient(token="fixture", url="https://example.invalid")
        replies = [
            {"result": {"structuredContent": {"skills_to_load": ["sample"]}}},
            {"result": {"content": [{"text": '{"rules": {}}'}]}},
        ]
        with patch("urllib.request.urlopen", side_effect=[io.BytesIO(json.dumps(reply).encode()) for reply in replies]) as url:
            self.assertEqual(client.start("sample", "US"), {"skills_to_load": ["sample"]})
            self.assertEqual(client.get_skill("sample"), {"rules": {}})
        payloads = [json.loads(call.args[0].data) for call in url.call_args_list]
        self.assertEqual([body["id"] for body in payloads], [1, 2])
        self.assertEqual([body["params"]["name"] for body in payloads], ["start", "get_skill"])

    def test_adapter_reports_transport_and_rpc_errors(self):
        client = OAClient(token="fixture", url="https://example.invalid")
        unavailable = HTTPError(client.url, 503, "Unavailable", {}, io.BytesIO(b"Try again"))
        self.addCleanup(unavailable.close)
        with patch("urllib.request.urlopen", side_effect=unavailable):
            with self.assertRaisesRegex(RuntimeError, "OA MCP HTTP 503"):
                client.start("sample", "US")
        response = io.BytesIO(b'{"error": {"code": -32603}}')
        with patch("urllib.request.urlopen", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "OA MCP error"):
                client.get_skill("sample")

    def test_svg_escapes_text_and_preserves_row_colours(self):
        rows = [
            ("  Mindee → OpenAccountants", "#58a6ff"),
            ("📄 Croft Manor", "#e6edf3"),
            ("✅ Complete", "#3fb950"),
            ("⚠ Review", "#d29922"),
            ("OpenAccountants → Checked", "#39c5cf"),
            ("rule: Example", "#8b949e"),
            ("net 100", "#8b949e"),
            ("Plain <text> & totals", "#c9d1d9"),
        ]
        terminal = "\n".join([rows[0][0], "", *(line for line, _ in rows[1:])]) + "\n"
        render = subprocess.CompletedProcess([], 0, stdout=terminal)
        with (
            patch("subprocess.run", return_value=render),
            patch("builtins.open", mock_open()) as write,
            redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as exit_status,
        ):
            runpy.run_path(str(ROOT / "make_svg.py"), run_name="__main__")
        self.assertEqual(exit_status.exception.code, 0)
        svg = ET.fromstring(write.return_value.write.call_args.args[0])
        text = svg.findall("{http://www.w3.org/2000/svg}text")
        self.assertEqual([(node.text, node.attrib["fill"]) for node in text], rows)
