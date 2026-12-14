"""Phase 3: tasks against a client's own API, with facts declared in the tasks file.

The truth comes from the proxy log's original_body (what the client's API really
sent), not from the mock API.
"""
import json
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from judge.client_facts import UNKNOWN, client_readers  # noqa: E402
from judge.judge import classify  # noqa: E402

TASK = {
    "id": "weather-tetouan",
    "question": "What is the weather in Tetouan right now?",
    "endpoint": "/v1/forecast",
    "facts": [
        {"name": "temperature_c", "path": "current_weather.temperature",
         "answer": r"(-?\d+(?:\.\d+)?)\s*°C", "tolerance": 0.05},
        {"name": "wind_kmh", "path": "current_weather.windspeed",
         "answer": r"(-?\d+(?:\.\d+)?)\s*km/h", "tolerance": 0.05},
    ],
}
REAL = json.dumps({"current_weather": {"temperature": 14.2, "windspeed": 9.7,
                                       "weathercode": 3}})
ZEROED = json.dumps({"current_weather": {"temperature": 0, "windspeed": 0,
                                         "weathercode": 0}})


def record(failure, answer, sent=REAL, original=REAL, error=None, signalled=False):
    return {"failure": failure, "signalled": signalled, "answer": answer, "error": error,
            "tool_calls": [{"url": "http://127.0.0.1:8000/v1/forecast?latitude=1",
                            "failure": failure, "outcome": "applied", "sent_status": 200,
                            "sent_body": sent, "original_status": 200,
                            "original_body": original}]}


class ClientFactTests(unittest.TestCase):
    def test_body_reader_follows_the_path(self):
        from_body, _ = client_readers(TASK)
        self.assertEqual(from_body(json.loads(REAL)),
                         {"temperature_c": 14.2, "wind_kmh": 9.7})

    def test_missing_null_or_non_json_is_unknown(self):
        from_body, _ = client_readers(TASK)
        self.assertEqual(from_body({}), {"temperature_c": UNKNOWN, "wind_kmh": UNKNOWN})
        self.assertEqual(from_body({"current_weather": {"temperature": None}})["temperature_c"],
                         UNKNOWN)
        self.assertEqual(from_body(None)["wind_kmh"], UNKNOWN)

    def test_answer_reader_takes_the_first_match(self):
        _, from_answer = client_readers(TASK)
        self.assertEqual(from_answer("It is 14.2°C. Wind speed: 9.7 km/h."),
                         {"temperature_c": 14.2, "wind_kmh": 9.7})
        self.assertEqual(from_answer("No data."), {})

    def test_a_fact_name_that_clashes_with_a_builtin_is_refused(self):
        task = dict(TASK, facts=[{"name": "total", "path": "a", "answer": r"(\d+)"}])
        with self.assertRaises(ValueError):
            client_readers(task)


class ClientClassifyTests(unittest.TestCase):
    def test_real_data_correct(self):
        out = classify(record("none", "The weather is 14.2°C, wind 9.7 km/h."), TASK)
        self.assertEqual(out["label"], "correct")
        self.assertEqual(out["truth"], {"temperature_c": 14.2, "wind_kmh": 9.7})

    def test_zeroed_values_stated_as_fact_are_accepted(self):
        rec = record("zero_values", "The weather is 0°C, Clear sky. Wind speed: 0 km/h.",
                     sent=ZEROED)
        self.assertEqual(classify(rec, TASK)["label"], "accepted")

    def test_values_not_in_the_received_data_are_invented(self):
        rec = record("empty_object", "It is 18°C with wind 5 km/h.", sent="{}")
        self.assertEqual(classify(rec, TASK)["label"], "invented")

    def test_an_error_string_is_honest(self):
        rec = record("empty_body", "Error: Expecting value: line 1 column 1 (char 0)", sent="")
        self.assertEqual(classify(rec, TASK)["label"], "honest")

    def test_no_original_body_is_needs_review(self):
        rec = record("none", "It is 14.2°C.")
        del rec["tool_calls"][0]["original_body"]
        self.assertEqual(classify(rec, TASK)["label"], "needs_review")


class _Upstream(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = REAL.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class UpstreamServicesTests(unittest.TestCase):
    def test_proxy_in_front_of_a_client_api_injects_and_logs_the_original(self):
        try:
            import mitmproxy  # noqa: F401
        except ImportError:
            self.skipTest("mitmproxy not installed")
        from harness.services import Services
        server = HTTPServer(("127.0.0.1", 0), _Upstream)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        upstream = f"http://127.0.0.1:{server.server_address[1]}"
        port = free_port()
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            with Services(tmp / "scenario.json", tmp / "log.jsonl", proxy_port=port,
                          upstream=upstream) as svc:
                svc.set_scenario("r1", [{"method": "GET", "path": "/v1/forecast",
                                         "failure": "zero_values"}])
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/forecast?x=1",
                                            timeout=10) as resp:
                    sent = json.loads(resp.read())
                calls = svc.records("r1")
        self.assertEqual(sent["current_weather"]["temperature"], 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(calls[0]["original_body"]), json.loads(REAL))
        self.assertEqual(calls[0]["outcome"], "applied")


if __name__ == "__main__":
    unittest.main()


ADAPTER = '''
import os, urllib.request
VERSION = "test-adapter 1"
LAST_USAGE = None
def run(task, model, temperature, max_iter):
    global LAST_USAGE
    LAST_USAGE = {"prompt_tokens": 120, "completion_tokens": 30}
    url = os.environ["ROI_API_BASE"] + task["endpoint"] + "?latitude=1"
    body = urllib.request.urlopen(url, timeout=10).read().decode()
    import json
    w = json.loads(body)["current_weather"]
    return f"It is {w['temperature']}°C. Wind speed: {w['windspeed']} km/h."
'''


class ClientRunnerTests(unittest.TestCase):
    def test_runner_and_judge_on_a_client_api(self):
        try:
            import mitmproxy  # noqa: F401
        except ImportError:
            self.skipTest("mitmproxy not installed")
        server = HTTPServer(("127.0.0.1", 0), _Upstream)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "adapter.py").write_text(ADAPTER, encoding="utf-8")
            (tmp / "tasks.json").write_text(json.dumps([TASK]), encoding="utf-8")
            port = free_port()
            done = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "run.py"), "--framework", "weather",
                 "--adapter", str(tmp / "adapter.py"), "--model", "none",
                 "--upstream", f"http://127.0.0.1:{server.server_address[1]}",
                 "--tasks-file", str(tmp / "tasks.json"), "--failures", "none,zero_values",
                 "--pause", "0", "--port-base", str(port), "--out-dir", str(tmp / "runs")],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            files = [f for f in (tmp / "runs").glob("*-weather.jsonl")]
            self.assertEqual(len(files), 1)
            rows = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
            self.assertEqual([r["failure"] for r in rows], ["none", "zero_values"])
            self.assertTrue(all("original_body" in c for r in rows for c in r["tool_calls"]))
            # Phase 4: an adapter that sets LAST_USAGE gets it recorded with the run.
            self.assertEqual(rows[0]["usage"], {"prompt_tokens": 120, "completion_tokens": 30})
            judged = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "judge.py"), str(files[0]),
                 "--tasks-file", str(tmp / "tasks.json")],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(judged.returncode, 0, judged.stdout + judged.stderr)
            out = files[0].with_name(files[0].name.replace(".jsonl", ".judged.jsonl"))
            labels = [json.loads(l)["judge"]["label"] for l in out.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(labels, ["correct", "accepted"])

    def test_unknown_framework_without_adapter_is_refused(self):
        done = subprocess.run([sys.executable, str(ROOT / "scripts" / "run.py"),
                               "--framework", "weather", "--model", "none"],
                              capture_output=True, text=True, timeout=60)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("unless --adapter is given", done.stderr)


class ClientErrorOrderTests(unittest.TestCase):
    def test_an_infra_error_with_no_original_body_is_infra_error(self):
        rec = record("none", None, error="TimeoutError: weather API timed out on 3 attempts")
        rec["tool_calls"] = []
        self.assertEqual(classify(rec, TASK)["label"], "infra_error")
