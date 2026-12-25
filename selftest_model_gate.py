# -*- coding: utf-8 -*-
r"""model_gate_selftest.py — 调度中心（gpuslot）接入小模型路径后的隔离小样测试。

不碰现网：使用临时目录/临时端口/假 Qwen4/假 Ollama/假 nvidia-smi(GPUSLOT_FAKE_GPU)，
启动一个测试用 modelhub 进程，跑 8 个小样场景并输出结果 JSON/Markdown。

用法: C:\py\python.exe -I -X utf8 <WORKSPACE>\agentworkplace3\gpuslot\model_gate_selftest.py
"""
import concurrent.futures
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PY = r"C:\py\python.exe"
GPUSLOT_DIR = Path(r"<WORKSPACE>\agentworkplace3\scheduler")
HUB_PY = Path(r"<WORKSPACE>\agentworkplace3\scheduler\hub.py")
TMP_ROOT = Path(r"<DRIVE>\Cache\Temp\opencode")
OUT_JSON = GPUSLOT_DIR / "model_gate_selftest_result.json"

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_counter_lock = threading.Lock()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def req(method, url, body=None, timeout=20):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with OPENER.open(r, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def make_state(gpuslot_home: Path, *, current=None, waiters=None, gpu="1000,16303",
               cpu_timeout=None):
    st = {
        "current": current,
        "waiters": waiters or [],
        "cpu_current": None,
        "cpu_waiters": [],
    }
    (gpuslot_home / "state.json").write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


class Mocks:
    def __init__(self, state_file: Path):
        self.lock = threading.Lock()
        self.state_file = state_file
        self.qwen = {"calls": 0, "loaded": False, "sleep": 0.0, "fail": 0, "bodies": [],
                     "lease_during_call": []}
        self.ollama = {"calls": 0, "v1_calls": 0, "sleep": 0.0, "active": 0, "max_active": 0,
                       "bodies": []}
        outer = self

        class QH(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self.path.split("?")[0] == "/health":
                    with outer.lock:
                        ld = outer.qwen["loaded"]
                    return self._json(200, {"status": "ok", "loaded": ld, "loading": False})
                self._json(404, {"error": "not found"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8", "replace") or "{}")
                except Exception:
                    body = {}
                with outer.lock:
                    outer.qwen["calls"] += 1
                    outer.qwen["bodies"].append(body)
                    try:
                        lease = json.loads(outer.state_file.read_text(encoding="utf-8")).get("current")
                    except Exception:
                        lease = None
                    outer.qwen["lease_during_call"].append(lease)
                    sl = outer.qwen["sleep"]
                    fail = outer.qwen["fail"]
                if sl:
                    time.sleep(sl)
                if fail:
                    return self._json(fail, {"error": {"message": "mock qwen4 unavailable"}})
                content = "MOCK-QWEN4"
                out = {"id": "chatcmpl-mock", "object": "chat.completion", "model": body.get("model", "qwen4-sc117"),
                       "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}
                self._json(200, out)

        class OH(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj, ctype="application/json; charset=utf-8"):
                b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                p = self.path.split("?")[0]
                if p == "/v1/models":
                    return self._json(200, {"object": "list", "data": [
                        {"id": "qwen3:14b", "object": "model", "owned_by": "library"},
                        {"id": "qwen3-vl:8b", "object": "model", "owned_by": "library"}]})
                if p == "/api/tags":
                    return self._json(200, {"models": [{"name": "qwen3:14b"}]})
                if p == "/api/version":
                    return self._json(200, {"version": "mock"})
                if p == "/api/ps":
                    return self._json(200, {"models": []})
                self._json(404, {"error": "not found"})

            def do_POST(self):
                p = self.path.split("?")[0]
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8", "replace") or "{}")
                except Exception:
                    body = {}
                with outer.lock:
                    if p.startswith("/v1/"):
                        outer.ollama["v1_calls"] += 1
                    else:
                        outer.ollama["calls"] += 1
                    outer.ollama["bodies"].append({"path": p, "body": body})
                    outer.ollama["active"] += 1
                    outer.ollama["max_active"] = max(outer.ollama["max_active"], outer.ollama["active"])
                    sl = outer.ollama["sleep"]
                try:
                    if sl:
                        time.sleep(sl)
                    model = body.get("model", "qwen3:14b")
                    if p == "/api/generate":
                        return self._json(200, {"model": model, "response": "MOCK-OLLAMA:" + model, "done": True})
                    if p == "/api/chat":
                        return self._json(200, {"model": model, "message": {"role": "assistant", "content": "MOCK-OLLAMA:" + model}, "done": True})
                    if p == "/v1/chat/completions":
                        return self._json(200, {"id": "chatcmpl-mock-o", "object": "chat.completion", "model": model,
                                                "choices": [{"index": 0, "message": {"role": "assistant", "content": "MOCK-OLLAMA-V1:" + model}, "finish_reason": "stop"}]})
                    if p == "/api/show":
                        return self._json(200, {"modelfile": "mock"})
                    return self._json(404, {"error": "not found"})
                finally:
                    with outer.lock:
                        outer.ollama["active"] -= 1

        self.qport = free_port()
        self.oport = free_port()
        self.qsrv = ThreadingHTTPServer(("127.0.0.1", self.qport), QH)
        self.osrv = ThreadingHTTPServer(("127.0.0.1", self.oport), OH)
        for srv in (self.qsrv, self.osrv):
            threading.Thread(target=srv.serve_forever, daemon=True).start()

    def close(self):
        for srv in (self.qsrv, self.osrv):
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass


def wait_port(port, timeout=8.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def main():
    tmp = Path(tempfile.mkdtemp(prefix="modelsched_selftest_", dir=str(TMP_ROOT)))
    gh = tmp / "gpuslot"
    gh.mkdir(parents=True, exist_ok=True)
    mocks = Mocks(gh / "state.json")
    hport = free_port()
    cfg = {
        "host": "127.0.0.1", "port": hport, "ollama_port": mocks.oport,
        "ollama_exe": "", "ollama_models": "",
        "qwen4_base": "http://127.0.0.1:%d/v1" % mocks.qport,
        "qwen4_health_url": "http://127.0.0.1:%d/health" % mocks.qport,
        "qwen4_model": "qwen4-sc117", "fallback_model": "qwen3:14b",
        "qwen4_timeout_s": 10.0, "ollama_timeout_s": 10.0,
        "log_path": str(tmp / "hub_test.log"), "ollama_log_path": str(tmp / "ollama_test.log"),
        "gpuslot": {
            "enabled": True, "home": str(gh), "module_dir": str(GPUSLOT_DIR),
            "qwen4": {"name": "modelhub:qwen4", "vram_mib": 6500, "ram_gb": 0.1,
                      "ignore_device_when_loaded": True},
            "cpu": {"enabled": True, "name": "modelhub:ollama-cpu", "timeout_s": 5.0},
        },
    }
    cfg_path = tmp / "hub_test_config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    env = dict(os.environ)
    env["MODELHUB_CONFIG"] = str(cfg_path)
    env["GPUSLOT_FAKE_GPU"] = "1000,16303"
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen([PY, "-I", "-X", "utf8", str(HUB_PY)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace")
    results = []
    ok_all = True

    def check(name, fn):
        nonlocal ok_all
        try:
            detail = fn() or {}
            results.append({"case": name, "ok": True, "detail": detail})
            print("PASS", name, json.dumps(detail, ensure_ascii=False)[:180])
        except Exception as e:  # noqa: BLE001
            ok_all = False
            results.append({"case": name, "ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:300])})
            print("FAIL", name, type(e).__name__, str(e)[:300])

    try:
        assert wait_port(hport, 10), "test hub not listening"
        base = "http://127.0.0.1:%d" % hport

        def case1():
            st, body = req("GET", base + "/hub/status")
            assert st == 200, (st, body)
            j = json.loads(body)
            assert j["gating"]["enabled"] is True, j
            return {"gating": j["gating"], "port": j["port"]}
        check("01-hub-status-gating-enabled", case1)

        def case2():
            make_state(gh, current=None)
            mocks.qwen["loaded"] = False
            before = mocks.ollama["calls"]
            st, body = req("POST", base + "/api/generate", {"model": "qwen4-sc117", "prompt": "hi", "stream": False})
            assert st == 200, (st, body)
            j = json.loads(body)
            assert j.get("response") == "MOCK-QWEN4", j
            assert mocks.qwen["calls"] == 1, mocks.qwen["calls"]
            assert mocks.ollama["calls"] == before
            lease = mocks.qwen["lease_during_call"][-1]
            assert lease and lease.get("name") == "modelhub:qwen4", lease
            stt = json.loads((gh / "state.json").read_text(encoding="utf-8"))
            assert stt.get("current") is None, stt
            return {"lease_during_call": lease.get("name"), "released": True}
        check("02-idle-gpu-qwen4-gated-and-served", case2)

        def case3():
            make_state(gh, current={"token": "tok-sd", "name": "sd-batch", "pid": os.getpid(),
                                     "vram_mib": 10000, "ram_gb": 10, "started": time.time(), "heartbeat": time.time()})
            q0 = mocks.qwen["calls"]; o0 = mocks.ollama["calls"]
            st, body = req("POST", base + "/api/generate", {"model": "qwen4-sc117", "prompt": "hi", "stream": False})
            assert st == 200, (st, body)
            j = json.loads(body)
            assert j.get("response") == "MOCK-OLLAMA:qwen3:14b", j
            assert mocks.qwen["calls"] == q0, "qwen4 must not be called while sd-batch holds lease"
            assert mocks.ollama["calls"] == o0 + 1
            stt = json.loads((gh / "state.json").read_text(encoding="utf-8"))
            assert stt["current"]["name"] == "sd-batch", stt
            return {"qwen4_calls_delta": 0, "fallback_to": "MOCK-OLLAMA:qwen3:14b"}
        check("03-gpu-busy-by-sd-batch-fallback-no-qwen4-call", case3)

        def case4():
            make_state(gh, current=None)
            mocks.qwen["loaded"] = False
            # 调小假 GPU？env 在子进程里固定为 1000,16303；改成直接写 gpuslot state waiters 模拟排队
            make_state(gh, current=None, waiters=[{"token": "w1", "name": "prompt_batch", "pid": os.getpid(), "since": time.time()}])
            q0 = mocks.qwen["calls"]
            st, body = req("POST", base + "/api/generate", {"model": "qwen4-sc117", "prompt": "hi", "stream": False})
            assert st == 200 and "MOCK-OLLAMA:qwen3:14b" in body, (st, body[:200])
            assert mocks.qwen["calls"] == q0, "must not jump ahead of queued waiter"
            return {"queued_waiter_respected": True}
        check("04-queued-waiter-respected-no-jump", case4)

        def case5():
            make_state(gh, current=None)
            mocks.qwen["loaded"] = True
            q0 = mocks.qwen["calls"]
            st, body = req("POST", base + "/api/generate", {"model": "qwen4-sc117", "prompt": "hi", "stream": False})
            assert st == 200 and "MOCK-QWEN4" in body, (st, body[:200])
            assert mocks.qwen["calls"] == q0 + 1
            lease = mocks.qwen["lease_during_call"][-1]
            assert lease and lease.get("meta", {}).get("loaded") is True, lease
            return {"loaded_model_ignore_device": True, "lease": lease.get("name")}
        check("05-qwen4-already-loaded-reuses-without-vram-check", case5)

        def case6():
            make_state(gh, current=None)
            mocks.qwen["loaded"] = False
            with mocks.lock:
                mocks.ollama["sleep"] = 0.5
                mocks.ollama["active"] = 0
                mocks.ollama["max_active"] = 0

            def one(i):
                return req("POST", base + "/api/generate", {"model": "qwen3:14b", "prompt": "p%d" % i, "stream": False})

            t0 = time.time()
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                rs = list(ex.map(one, [1, 2]))
            dt = time.time() - t0
            with mocks.lock:
                mocks.ollama["sleep"] = 0.0
                mx = mocks.ollama["max_active"]
            assert all(st == 200 for st, _ in rs), rs
            assert mx == 1, "cpu slot must serialize ollama calls, max_active=%s" % mx
            stt = json.loads((gh / "state.json").read_text(encoding="utf-8"))
            assert not stt.get("cpu_current") and not stt.get("cpu_waiters"), stt
            return {"max_concurrent_ollama": mx, "elapsed_s": round(dt, 2), "two_requests_serialized": True}
        check("06-cpu-slot-serializes-ollama-requests", case6)

        def case7():
            make_state(gh, current=None)
            mocks.qwen["loaded"] = False
            body = {"model": "qwen4-sc117", "messages": [{"role": "user", "content": [
                {"type": "text", "text": "看图"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]}
            st, txt = req("POST", base + "/v1/chat/completions", body)
            assert st == 200, (st, txt)
            j = json.loads(txt)
            assert j["choices"][0]["message"]["content"] == "MOCK-QWEN4", j
            raw_seen = json.dumps(mocks.qwen["bodies"][-1], ensure_ascii=False)
            assert "image_url" in raw_seen and "data:image/png;base64,AAAA" in raw_seen, "vision body not passed through"
            st2, txt2 = req("POST", base + "/v1/chat/completions", {"model": "qwen3:14b", "messages": [{"role": "user", "content": "hi"}]})
            assert st2 == 200 and "MOCK-OLLAMA-V1:qwen3:14b" in txt2, (st2, txt2[:200])
            st3, txt3 = req("GET", base + "/v1/models")
            assert st3 == 200, (st3, txt3)
            ids = [x.get("id") for x in json.loads(txt3).get("data", [])]
            assert "qwen4-sc117" in ids and "qwen3:14b" in ids, ids
            return {"v1_qwen4_vision_passthrough": True, "v1_cpu_fallback_ok": True, "v1_models": ids}
        check("07-openai-v1-route-qwen4-vision-and-cpu", case7)

        def case8():
            st, body = req("GET", base + "/hub/status")
            j = json.loads(body)
            s = j["stats"]
            for k in ("total", "qwen4_ok", "fallback", "ollama", "errors", "qwen4_gate_denied", "cpu_gate_timeout"):
                assert k in s, s
            assert s["qwen4_ok"] >= 2 and s["fallback"] >= 2 and s["qwen4_gate_denied"] >= 2, s
            return {"stats": s, "last": j.get("last")}
        check("08-stats-recorded", case8)

        # 直接单测 CPU 槽超时（独立 temp home，不走 hub）
        def direct_cpu_timeout():
            dhome = tmp / "gpuslot_direct"
            dhome.mkdir(exist_ok=True)
            code = (
                "import os,sys,time; os.environ['GPUSLOT_HOME']=r'%s'; sys.path.insert(0,r'%s');\n"
                "import gpuslot as g\n"
                "a=g.cpu_acquire_loop('holder',timeout=1.0,quiet=True)\n"
                "t0=time.time(); b=g.cpu_acquire_loop('waiter',timeout=0.4,quiet=True); dt=time.time()-t0\n"
                "g.cpu_release(a)\n"
                "print('A',bool(a),'B',bool(b),'DT',round(dt,2))\n" % (str(dhome), str(GPUSLOT_DIR)))
            r = subprocess.run([PY, "-I", "-X", "utf8", "-c", code], capture_output=True, text=True, encoding="utf-8")
            out = (r.stdout or "").strip()
            assert r.returncode == 0 and "A True B False" in out and 0.3 <= float(out.split("DT")[1]) <= 1.5, out + (r.stderr or "")
            return {"cpu_timeout_check": out}
        check("09-cpu-slot-wait-timeout", direct_cpu_timeout)

    finally:
        proc.terminate()
        try:
            so, se = proc.communicate(timeout=3)
        except Exception:
            proc.kill(); so, se = proc.communicate(timeout=3)
        mocks.close()
        log_text = ""
        try:
            log_text = (tmp / "hub_test.log").read_text(encoding="utf-8", errors="replace")[-2000:]
        except Exception:
            pass
        if not ok_all:
            print("--- hub stdout ---\n", (so or "")[-1000:])
            print("--- hub stderr ---\n", (se or "")[-1500:])
            print("--- hub log ---\n", log_text)
        else:
            shutil.rmtree(tmp, ignore_errors=True)

    summary = {"ok": ok_all, "passed": sum(1 for r in results if r["ok"]), "total": len(results),
               "time": time.strftime("%Y-%m-%d %H:%M:%S"), "cases": results,
               "note": "隔离测试：临时端口/假Qwen4/假Ollama/临时gpuslot目录，未触碰现网 11434/11435/8118/state.json"}
    OUT_JSON.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("SUMMARY", json.dumps({k: summary[k] for k in ("ok", "passed", "total", "time")}, ensure_ascii=False))
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
