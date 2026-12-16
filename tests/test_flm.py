"""FastFlowLM (NPU) upstreams: parsers, the probe shape, load guards, the chat guard."""
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from bridge import flm, llama

FLM_LIST = """Models:
  - gemma3:1b ⏬
  - qwen3.5:4b ✅
  - qwen3.5-dflash2:4b ✅ (requires qwen3.5:4b)
  - qwen4:35b-a3b ✅
  - qwen4-lowmem:35b-a3b ⏬
"""


class FakeFlm(BaseHTTPRequestHandler):
    resident = "qwen4:35b-a3b"
    busy = False
    seen = []

    def log_message(self, *a):
        pass

    def _json(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        FakeFlm.seen.append(("GET", self.path))
        if self.path == "/health":
            return self._json(200, {"status": "ok", "model": FakeFlm.resident})
        if self.path == "/v1/flm/devices":
            return self._json(200, {"devices": [], "server": {"accelerator_busy": FakeFlm.busy, "queued_requests": 2 if FakeFlm.busy else 0}})
        if self.path == "/v1/models":   # the catalogue: the bridge must never rely on it
            return self._json(500, {"error": "TEST: /v1/models must not be used"})
        self._json(404, {})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        FakeFlm.seen.append(("POST", self.path, body))
        if self.path == "/v1/chat/completions":
            return self._json(200, {"choices": [{"message": {"role": "assistant", "content": "hola"}}]})
        self._json(404, {})


def run_ok(stdout):
    return {"exit_code": 0, "stdout": stdout, "stderr": "", "ms": 1, "truncated": False}


class FlmParsers(unittest.TestCase):
    def test_parse_flm_list(self):
        self.assertEqual(flm.parse_flm_list(FLM_LIST), ["qwen3.5:4b", "qwen3.5-dflash2:4b", "qwen4:35b-a3b"])
        self.assertEqual(flm.parse_flm_list(""), [])

    def test_parse_systemctl_show(self):
        u = flm.parse_systemctl_show("ActiveState=active\nSubState=running\nMainPID=4242\nUnitFileState=enabled\nLoadState=loaded\n")
        self.assertEqual((u["active"], u["main_pid"], u["enabled"], u["loaded"]), ("active", 4242, "enabled", True))
        self.assertFalse(flm.parse_systemctl_show("LoadState=not-found\nMainPID=0\n")["loaded"])

    def test_classify(self):
        unit = {"main_pid": 100}
        own = {"pid": 100, "ppid": 1, "argv": ["flm", "serve", "x:1b"]}
        child = {"pid": 101, "ppid": 100, "argv": ["flm", "serve", "x:1b"]}
        other = {"pid": 200, "ppid": 50, "argv": ["flm", "serve", "y:1b"]}
        self.assertEqual(flm.classify([own, child], unit), ([], True))
        self.assertEqual(flm.classify([own, other], unit), ([other], True))
        self.assertEqual(flm.classify([other], {"main_pid": 0}), ([other], False))

    def test_parse_servers_kinds_and_labels(self):
        s, k = llama.parse_servers_kinds("router=http://127.0.0.1:8080,npu=flm+http://127.0.0.1:52625")
        self.assertEqual(s, {"router": "http://127.0.0.1:8080", "npu": "http://127.0.0.1:52625"})
        self.assertEqual(k, {"router": "llama", "npu": "flm"})
        with self.assertRaises(ValueError):
            llama.parse_servers_kinds("npu=flm+ftp://x")
        self.assertEqual(llama.parse_labels("router=iGPU · Vulkan, npu=NPU · FLM,bad"), {"router": "iGPU · Vulkan", "npu": "NPU · FLM"})

    def test_env_file_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sub", "flm-npu.env")
            flm.write_env("qwen4:35b-a3b", 65536, 52625, path=p)
            self.assertEqual(flm.read_env_file(p), {"FLM_MODEL": "qwen4:35b-a3b", "FLM_CTX": "65536", "FLM_PORT": "52625"})


class FlmUpstream(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), FakeFlm)
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        cls.saved = (dict(llama.SERVERS), dict(llama.KINDS))
        llama.SERVERS.clear(); llama.KINDS.clear()
        llama.SERVERS.update({"npu": cls.url}); llama.KINDS.update({"npu": "flm"})

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.srv.server_close()
        llama.SERVERS.clear(); llama.KINDS.clear()
        llama.SERVERS.update(cls.saved[0]); llama.KINDS.update(cls.saved[1])

    def setUp(self):
        FakeFlm.resident, FakeFlm.busy = "qwen4:35b-a3b", False
        FakeFlm.seen.clear()
        flm._installed_cache.update({"ts": 0.0, "tags": None, "error": None})
        self.tmp = tempfile.TemporaryDirectory()
        self.env = os.path.join(self.tmp.name, "flm-npu.env")
        self.calls = []
        unit_out = "ActiveState=active\nSubState=running\nMainPID=100\nUnitFileState=enabled\nLoadState=loaded\n"

        def fake_run(argv, timeout=3.0, cap=0):
            self.calls.append(argv)
            if argv[:2] == ["flm", "list"]:
                return run_ok(FLM_LIST)
            if argv[:3] == ["systemctl", "--user", "show"]:
                return run_ok(self.unit_out)
            return run_ok("")
        self.unit_out = unit_out
        self.procs = [{"pid": 100, "ppid": 1, "argv": ["flm", "serve", "qwen4:35b-a3b"]}]
        self.patches = [mock.patch.object(flm, "run", fake_run),
                        mock.patch.object(flm, "flm_processes", lambda: list(self.procs)),
                        mock.patch.object(flm, "ENV_FILE", self.env)]
        for p in self.patches:
            p.start()
        flm.write_env("qwen4:35b-a3b", 65536, 52625, path=self.env)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_probe_shape_running(self):
        FakeFlm.busy = True
        sv = flm.fetch("npu", self.url, llama._get, llama._err)
        self.assertTrue(sv["ok"])
        self.assertEqual(sv["mode"], "flm")
        self.assertEqual(sv["flm"]["state"], "running")
        self.assertEqual((sv["flm"]["resident"], sv["flm"]["busy"], sv["flm"]["queued"]), ("qwen4:35b-a3b", True, 2))
        self.assertEqual([(m["id"], m["status"]["value"]) for m in sv["models"]],
                         [("qwen3.5:4b", "unloaded"), ("qwen3.5-dflash2:4b", "unloaded"), ("qwen4:35b-a3b", "loaded")])
        self.assertNotIn(("GET", "/v1/models"), FakeFlm.seen)    # the catalogue is never consulted
        self.assertEqual(flm.slots(sv), {"qwen4:35b-a3b": {"slots": [{"id": 0, "is_processing": True, "n_queued": 2}], "error": None}})

    def test_probe_external(self):
        self.procs.append({"pid": 777, "ppid": 5, "argv": ["flm", "serve", "gpt-oss:20b"]})
        sv = flm.fetch("npu", self.url, llama._get, llama._err)
        self.assertEqual(sv["flm"]["state"], "external")
        self.assertEqual(sv["flm"]["external"][0]["pid"], 777)

    def test_load_validates_and_writes(self):
        r = flm.load_unload("npu", self.url, "load", "qwen3.5:4b")
        self.assertTrue(r["ok"] and r["pending"])
        self.assertEqual(flm.read_env_file(self.env)["FLM_MODEL"], "qwen3.5:4b")
        self.assertIn(["systemctl", "--user", "restart", flm.UNIT], self.calls)
        self.assertIn(["systemctl", "--user", "enable", flm.UNIT], self.calls)

    def test_load_refuses_not_installed(self):
        with self.assertRaises(flm.FlmError) as cm:
            flm.load_unload("npu", self.url, "load", "gemma3:1b")
        self.assertEqual(cm.exception.status, 404)
        self.assertEqual(flm.read_env_file(self.env)["FLM_MODEL"], "qwen4:35b-a3b")   # untouched
        self.assertFalse([c for c in self.calls if c[:3] == ["systemctl", "--user", "restart"]])

    def test_load_refuses_bad_tag_and_external(self):
        with self.assertRaises(flm.FlmError):
            flm.load_unload("npu", self.url, "load", "../../etc/passwd")
        self.procs.append({"pid": 777, "ppid": 5, "argv": ["flm", "serve", "gpt-oss:20b"]})
        with self.assertRaises(flm.FlmError) as cm:
            flm.load_unload("npu", self.url, "load", "qwen3.5:4b")
        self.assertEqual(cm.exception.status, 409)
        with self.assertRaises(flm.FlmError):
            flm.load_unload("npu", self.url, "unload", "qwen4:35b-a3b")
        self.assertFalse([c for c in self.calls if c[:2] == ["systemctl", "--user"] and c[2] in ("restart", "disable")])

    def test_load_refuses_without_unit(self):
        self.unit_out = "LoadState=not-found\nActiveState=inactive\nMainPID=0\n"
        with self.assertRaises(flm.FlmError) as cm:
            flm.load_unload("npu", self.url, "load", "qwen3.5:4b")
        self.assertEqual(cm.exception.status, 409)

    def test_unload_disables(self):
        r = flm.load_unload("npu", self.url, "unload", "qwen4:35b-a3b")
        self.assertTrue(r["ok"])
        self.assertIn(["systemctl", "--user", "disable", "--now", flm.UNIT], self.calls)

    def test_chat_guard(self):
        with self.assertRaises(llama.LlamaError) as cm:
            llama.chat_open("npu", llama.chat_payload({"model": "qwen3.5:4b", "messages": [{"role": "user", "content": "hi"}], "stream": False}))
        self.assertEqual(cm.exception.status, 409)
        self.assertFalse([s for s in FakeFlm.seen if s[0] == "POST"])
        status, ctype, resp = llama.chat_open("npu", llama.chat_payload({"model": "qwen4:35b-a3b", "messages": [{"role": "user", "content": "hi"}], "stream": False}))
        body = resp.read().decode(); resp.close()
        self.assertEqual(status, 200)
        self.assertIn("hola", body)

    def test_load_unload_dispatch_through_llama(self):
        r = llama.load_unload("npu", "load", "qwen3.5:4b")
        self.assertTrue(r["ok"])
        with self.assertRaises(llama.LlamaError) as cm:
            llama.load_unload("npu", "load", "gemma3:1b")
        self.assertEqual(cm.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
