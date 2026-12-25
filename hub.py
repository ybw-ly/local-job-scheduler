# -*- coding: utf-8 -*-
"""modelhub — 本机 qwen/小模型统一入口 + 调度中心准入（Ollama 兼容，127.0.0.1:11434）

替代 ollama_qwen4_bridge.py：所有按 Ollama 协议访问 11434 的站点/技能无需改动。
2026-12-24 接入调度中心 gpuslot：GPU 路由（qwen4）先用 gpuslot.try_acquire 拿独占租约；
CPU 路由（Ollama）先拿 gpuslot CPU 推理槽位；拿不到 GPU 租约立即降级 qwen3:14b。
同时新增 OpenAI 兼容 /v1/* 入口（OpenCode / Cherry / qwen4-video 等直连 8118 的路径改走这里）。

后端:
  ollama  127.0.0.1:11435  纯 CPU/内存（CUDA/Vulkan 屏蔽）
          模型: qwen3:14b / qwen3-vl:8b / qwen3-embedding:0.6b / gpt-oss:20b
  qwen4   127.0.0.1:8118   Qwen4-35B (basalt, GPU, 懒加载, 空闲 180s 自动卸载)

路由:
  model 以 qwen4 开头 / auto -> gpuslot 尝试租约 -> 8118 Qwen4；失败/忙/超时 -> 降级 qwen3:14b(CPU)
  其余 model                      -> 透传 ollama 11435（11435 没起就自动拉起）

配置: hub_config.json（可用环境变量 MODELHUB_CONFIG 指向别的配置，便于隔离小样测试）
启动: C:\\py\\pythonw.exe -I -X utf8 <WORKSPACE>\\agentworkplace3\\modelhub\\hub.py
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent

_DEFAULTS = {
    "host": "127.0.0.1",
    "port": 11434,
    "ollama_port": 11435,
    "ollama_exe": r"<DRIVE>\Apps\Ollama\ollama.exe",
    "ollama_models": r"<WORKSPACE>\ml\ollama-models\models",
    "qwen4_base": "http://127.0.0.1:8118/v1",
    "qwen4_health_url": "http://127.0.0.1:8118/health",
    "qwen4_model": "qwen4-sc117",
    "fallback_model": "qwen3:14b",
    "qwen4_timeout_s": 300.0,
    "ollama_timeout_s": 600.0,
    "gpuslot": {
        "enabled": True,
        "home": r"<WORKSPACE>\agentworkplace3\scheduler",
        "qwen4": {"name": "modelhub:qwen4", "vram_mib": 6500, "ram_gb": 4.0,
                  "ignore_device_when_loaded": True},
        "cpu": {"enabled": True, "name": "modelhub:ollama-cpu", "timeout_s": 82.0},
    },
}


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _load_config() -> dict:
    p = Path(os.environ.get("MODELHUB_CONFIG") or (HERE / "hub_config.json"))
    override = {}
    try:
        if p.is_file():
            override = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        override = {}
    return _merge(_DEFAULTS, override if isinstance(override, dict) else {})


CFG = _load_config()
LOG_PATH = Path(CFG.get("log_path") or (HERE / "hub.log"))
OLLAMA_LOG = Path(CFG.get("ollama_log_path") or (HERE / "ollama_cpu.log"))

HOST = str(CFG.get("host") or "127.0.0.1")
PORT = int(CFG.get("port") or 11434)
OLLAMA_PORT = int(CFG.get("ollama_port") or 11435)
OLLAMA_EXE = str(CFG.get("ollama_exe") or "")
OLLAMA_MODELS = str(CFG.get("ollama_models") or "")
QWEN4_BASE = str(CFG.get("qwen4_base") or "http://127.0.0.1:8118/v1").rstrip("/")
QWEN4_HEALTH_URL = str(CFG.get("qwen4_health_url") or "http://127.0.0.1:8118/health")
QWEN4_MODEL = str(CFG.get("qwen4_model") or "qwen4-sc117")
FALLBACK_MODEL = str(CFG.get("fallback_model") or "qwen3:14b")
QWEN4_TIMEOUT = float(CFG.get("qwen4_timeout_s") or 300.0)
OLLAMA_TIMEOUT = float(CFG.get("ollama_timeout_s") or 600.0)
GPU_CFG = (CFG.get("gpuslot") or {}) if isinstance(CFG.get("gpuslot"), dict) else {}
_gpuslot = None
_gpuslot_err = ""


def _init_gpuslot():
    global _gpuslot, _gpuslot_err
    if not GPU_CFG.get("enabled", True):
        return
    home = str(GPU_CFG.get("home") or r"<WORKSPACE>\agentworkplace3\scheduler")
    module_dir = str(GPU_CFG.get("module_dir") or home)
    try:
        os.environ["GPUSLOT_HOME"] = home
        if module_dir not in sys.path:
            sys.path.insert(0, module_dir)
        import gpuslot as gs  # noqa: E402
        _gpuslot = gs
        log("gpuslot gating enabled home=%s" % home)
    except Exception as e:  # noqa: BLE001
        _gpuslot_err = "%s: %s" % (type(e).__name__, e)
        log("gpuslot init failed: %s" % _gpuslot_err)


def log(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


_stats = {"total": 0, "qwen4_ok": 0, "fallback": 0, "ollama": 0, "errors": 0,
          "qwen4_gate_denied": 0, "qwen4_gate_timeout": 0, "cpu_gate_timeout": 0}
_stats_lock = threading.Lock()
_last = {}


def _bump(key):
    """正常结果：total +1，对应 key +1（保持旧统计口径）。"""
    with _stats_lock:
        _stats["total"] += 1
        if key in _stats:
            _stats[key] += 1


def _bump_only(key):
    """过程事件：不改 total。"""
    with _stats_lock:
        if key in _stats:
            _stats[key] += 1


def _port_up(port, timeout=1.0):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def ensure_ollama():
    """11435 没起就拉起 ollama serve（纯 CPU 环境变量）。"""
    if _port_up(OLLAMA_PORT):
        return True
    if not OLLAMA_EXE or not Path(OLLAMA_EXE).is_file():
        return False
    with _ollama_lock:
        if _port_up(OLLAMA_PORT):
            return True
        env = dict(os.environ)
        env["OLLAMA_HOST"] = "127.0.0.1:%d" % OLLAMA_PORT
        env["OLLAMA_MODELS"] = OLLAMA_MODELS
        # 强制纯 CPU：屏蔽 CUDA 与 Vulkan（Vulkan 不会被 CUDA_VISIBLE_DEVICES 拦住）
        env["CUDA_VISIBLE_DEVICES"] = "-1"
        env["GGML_VK_VISIBLE_DEVICES"] = "-1"
        env["VK_ICD_FILENAMES"] = r"C:\nonexistent\icd.json"
        env["VK_DRIVER_FILES"] = r"C:\nonexistent\icd.json"
        # 内存上限：同一时刻只允许加载 1 个模型（之前 qwen3:14b + gpt-oss:20b 同时常驻 23GB）
        env["OLLAMA_MAX_LOADED_MODELS"] = "1"
        try:
            with open(OLLAMA_LOG, "ab") as lf:
                _proc = subprocess.Popen([OLLAMA_EXE, "serve"], env=env, stdout=lf, stderr=lf,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                # CPU 推理给 16 线程，优先级压到 BelowNormal，桌面不跟着卡（子进程 llama-server 继承）
                import ctypes
                _k32 = ctypes.windll.kernel32
                _k32.OpenProcess.restype = ctypes.c_void_p
                _k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
                _h = _k32.OpenProcess(0x0200, False, _proc.pid)  # PROCESS_SET_INFORMATION
                if _h:
                    _k32.SetPriorityClass(ctypes.c_void_p(_h), ctypes.c_ulong(0x4000))  # BELOW_NORMAL_PRIORITY_CLASS
                    _k32.CloseHandle(ctypes.c_void_p(_h))
            except Exception:
                pass
            log("spawn ollama serve on %d" % OLLAMA_PORT)
        except Exception as e:
            log("spawn ollama failed: %s" % e)
            return False
        for _ in range(80):
            if _port_up(OLLAMA_PORT):
                return True
            time.sleep(0.5)
    return False


_ollama_lock = threading.Lock()
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_call(url, data=None, timeout=60.0, method=None):
    """返回 (status, bytes)；网络错误抛异常。"""
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        with _opener.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def http_call_ex(url, data=None, timeout=60.0, method=None):
    """返回 (status, headers_lower, bytes)；网络错误抛异常。"""
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        with _opener.open(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        hdrs = {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
        return e.code, hdrs, e.read()


def _is_qwen4(model):
    m = (model or "").lower()
    return m.startswith("qwen4") or m == "auto" or m.startswith("auto-")


def _want_wait(model, body=None):
    """strict / 等待模式：qwen4 排队等 GPU 租约（FIFO），等满 wait_timeout_s 仍拿不到就 503，不降级 CPU。
    给读图/视频这类不能降级纯文本的调用方用（qwen4-video 8795）。
    触发：model 名带 strict/wait（如 qwen4-sc117-strict），或 body 里 "gpuslot_wait": true。"""
    m = (model or "").lower()
    if "strict" in m or "wait" in m:
        return True
    if isinstance(body, dict) and (body.get("gpuslot_wait") or body.get("strict")):
        return True
    return False


def qwen4_loaded():
    try:
        st, data = http_call(QWEN4_HEALTH_URL, timeout=0.8)
        if st == 200:
            j = json.loads(data.decode("utf-8", "replace"))
            return bool(j.get("loaded") or j.get("loading"))
    except Exception:
        pass
    return False


def _start_heartbeat(tok, kind="gpu"):
    stop = threading.Event()
    gs = _gpuslot

    def beat():
        while not stop.wait(10):
            try:
                if kind == "cpu":
                    gs.cpu_touch(tok)
                else:
                    gs.touch(tok)
            except Exception:
                pass

    th = threading.Thread(target=beat, daemon=True)
    th.start()
    return stop


def _end_lease(tok, stop, kind="gpu"):
    if stop is not None:
        stop.set()
    if tok and _gpuslot is not None:
        try:
            if kind == "cpu":
                _gpuslot.cpu_release(tok)
            else:
                _gpuslot.release(tok)
        except Exception:
            pass


def gate_qwen4(strict=False):
    """返回 (ok, token, reason)。非 strict：拿不到 GPU 租约立刻返回（调用方降级）；
    strict：进 gpuslot FIFO 排队等（最多 wait_timeout_s 秒），等不到返回失败（不降级）。"""
    gs = _gpuslot
    if gs is None:
        return True, None, "gpuslot_disabled"
    qc = GPU_CFG.get("qwen4") or {}
    loaded = qwen4_loaded()
    ignore = bool(qc.get("ignore_device_when_loaded", True) and loaded)
    name = str(qc.get("name") or "modelhub:qwen4")
    vram = int(qc.get("vram_mib") or 6500)
    ram = float(qc.get("ram_gb") or 4.0)
    if strict:
        timeout = float(qc.get("wait_timeout_s") or 1800.0)
        try:
            tok = gs.acquire_loop(name, vram, ram, timeout, ignore, quiet=True)
        except Exception as e:  # noqa: BLE001
            return False, None, "gpuslot_error:%s" % type(e).__name__
        if not tok:
            _bump_only("qwen4_gate_timeout")
            _set_last("qwen4_gate_timeout", name)
            return False, None, "gpuslot wait timeout %.0fs" % timeout
        return True, tok, "ok(wait)"
    try:
        tok, reason = gs.try_acquire(name, vram=vram, ram=ram, ignore_device=ignore,
                                     meta={"model": QWEN4_MODEL, "loaded": loaded})
    except Exception as e:  # noqa: BLE001
        return False, None, "gpuslot_error:%s" % type(e).__name__
    if not tok:
        _bump_only("qwen4_gate_denied")
        _set_last("qwen4_gate_denied", str(reason)[:80])
        return False, None, str(reason)
    return True, tok, "ok"


def gate_cpu(model=""):
    """CPU 推理槽位；返回 (ok, token, reason)。"""
    gs = _gpuslot
    if gs is None:
        return True, None, "gpuslot_disabled"
    cc = GPU_CFG.get("cpu") or {}
    if not cc.get("enabled", True):
        return True, None, "cpu_gate_disabled"
    name = str(cc.get("name") or "modelhub:ollama-cpu")
    timeout = float(cc.get("timeout_s") or 82.0)
    try:
        tok = gs.cpu_acquire_loop(name, timeout=timeout, meta={"model": model})
    except Exception as e:  # noqa: BLE001
        return True, None, "cpu_gate_error:%s" % type(e).__name__
    if not tok:
        _bump_only("cpu_gate_timeout")
        return False, None, "cpu_gate_timeout"
    return True, tok, "ok"


def _cpu_gate_timeout_response():
    return 503, {"content-type": "application/json; charset=utf-8"}, json.dumps(
        {"error": "modelhub: cpu model slot wait timeout"}, ensure_ascii=False).encode("utf-8")


def _openai_chat(path, body):
    """把 Ollama 的 /api/generate 或 /api/chat 请求转成 OpenAI /v1/chat/completions 请求体。"""
    messages = []
    if path.endswith("/chat"):
        messages = list(body.get("messages") or [])
    else:
        if body.get("system"):
            messages.append({"role": "system", "content": str(body["system"])})
        messages.append({"role": "user", "content": str(body.get("prompt") or "")})
    opts = body.get("options") or {}
    payload = {
        "model": QWEN4_MODEL,
        "messages": messages,
        "stream": False,
        "temperature": float(opts.get("temperature", 0.1)),
    }
    if opts.get("num_predict"):
        payload["max_tokens"] = int(opts["num_predict"])
    if body.get("format") == "json":
        payload["response_format"] = {"type": "json_object"}
    # qwen4 默认关思考：开着会先吐 reasoning_content，max_tokens 小时 content 为空
    think = body.get("think")
    payload["chat_template_kwargs"] = {"enable_thinking": bool(False if think is None else think)}
    return payload


def _ollama_from_openai(path, model, data):
    """把 OpenAI 响应转回 Ollama 格式。"""
    content = ((((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "").strip()
    now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    if path.endswith("/chat"):
        return {"model": model, "created_at": now, "message": {"role": "assistant", "content": content},
                "done": True, "done_reason": "stop"}
    return {"model": model, "created_at": now, "response": content, "done": True, "done_reason": "stop"}


def try_qwen4(path, body):
    """返回 (ok, ollama_format_dict 或 原因文本)。调用前应已拿 gpuslot 租约。"""
    try:
        payload = _openai_chat(path, body)
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        st, data = http_call(QWEN4_BASE + "/chat/completions", raw, timeout=QWEN4_TIMEOUT)
    except Exception as e:
        return False, "qwen4 error: %s" % e
    if st != 200:
        msg = data.decode("utf-8", "replace")[:200]
        return False, "qwen4 http %s: %s" % (st, msg)
    try:
        j = json.loads(data.decode("utf-8", "replace"))
        return True, _ollama_from_openai(path, body.get("model") or QWEN4_MODEL, j)
    except Exception as e:
        return False, "qwen4 bad json: %s" % e


def forward_ollama(path, raw, timeout=None):
    """透传给 ollama 11435。返回 (status, bytes)。"""
    if not ensure_ollama():
        return 503, json.dumps({"error": "ollama 11435 not available"}).encode()
    try:
        return http_call("http://127.0.0.1:%d%s" % (OLLAMA_PORT, path), raw,
                         timeout=timeout or OLLAMA_TIMEOUT)
    except Exception as e:
        return 502, json.dumps({"error": "ollama forward failed: %s" % e}).encode()


def forward_ollama_ex(path, raw, timeout=None, method="POST"):
    if not ensure_ollama():
        return 503, {"content-type": "application/json; charset=utf-8"}, json.dumps(
            {"error": "ollama 11435 not available"}).encode()
    try:
        return http_call_ex("http://127.0.0.1:%d%s" % (OLLAMA_PORT, path), raw,
                            timeout=timeout or OLLAMA_TIMEOUT, method=method)
    except Exception as e:
        return 502, {"content-type": "application/json; charset=utf-8"}, json.dumps(
            {"error": "ollama forward failed: %s" % e}).encode()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_ex(self, code, headers, body):
        if isinstance(body, str):
            body = body.encode("utf-8")
        ctype = (headers or {}).get("content-type") or "application/json; charset=utf-8"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def log_message(self, fmt, *args):
        pass

    def _v1_models(self):
        j = None
        try:
            st, data = http_call("http://127.0.0.1:%d/v1/models" % OLLAMA_PORT, timeout=5.0)
            if st == 200:
                j = json.loads(data.decode("utf-8", "replace"))
        except Exception:
            j = None
        if not isinstance(j, dict) or not isinstance(j.get("data"), list):
            j = {"object": "list", "data": []}
        ids = {str(x.get("id")) for x in j["data"] if isinstance(x, dict)}
        if QWEN4_MODEL not in ids:
            j["data"].append({"id": QWEN4_MODEL, "object": "model", "created": 0, "owned_by": "basalt",
                              "meta": {"n_ctx": 65536, "gated_by": "gpuslot"}})
        self._send(200, json.dumps(j, ensure_ascii=False))

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/hub/status", "/hub/health"):
            return self._json(200, self.hub_status())
        if path == "/v1/models":
            return self._v1_models()
        if path in ("/api/tags", "/api/ps", "/api/version"):
            st, data = forward_ollama(path, None)
            if path == "/api/tags" and st == 200:
                try:
                    j = json.loads(data.decode("utf-8", "replace"))
                    j.setdefault("models", []).append({
                        "name": QWEN4_MODEL, "model": QWEN4_MODEL, "modified_at": "",
                        "size": 0, "digest": "",
                        "details": {"family": "qwen4", "parameter_size": "35B", "quantization_level": "NVFP4"},
                    })
                    return self._send(200, json.dumps(j, ensure_ascii=False).encode("utf-8"))
                except Exception:
                    pass
            return self._send(st, data)
        if path == "/":
            return self._send(200, "Ollama is running (modelhub)", "text/plain; charset=utf-8")
        if path.startswith("/v1/"):
            st, hdrs, data = forward_ollama_ex(self.path, None, method="GET", timeout=60.0)
            return self._send_ex(st, hdrs, data)
        st, data = forward_ollama(self.path, None) if path.startswith("/api/") else (404, b"not found")
        self._send(st, data)

    def do_HEAD(self):
        self._send(200, b"")

    def _handle_api_generate(self, path, raw, body):
        model = str(body.get("model") or "")
        if _is_qwen4(model):
            strict = _want_wait(model, body)
            ok_gate, tok, reason = gate_qwen4(strict=strict)
            stop = None
            if ok_gate and tok:
                stop = _start_heartbeat(tok, "gpu")
            try:
                ok, res = (try_qwen4(path, body) if ok_gate else (False, "gate:%s" % reason))
            finally:
                _end_lease(tok, stop, "gpu")
            if ok:
                _bump("qwen4_ok")
                _set_last("qwen4_ok", model)
                return self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"))
            if strict:
                log("qwen4 strict fail (%s): %s" % (model, str(res)[:160]))
                _bump("errors")
                return self._send(503, json.dumps(
                    {"error": "qwen4 strict (no fallback): %s" % str(res)[:200]},
                    ensure_ascii=False).encode("utf-8"))
            log("qwen4 fallback (%s): %s" % (model, str(res)[:160]))
            _bump("fallback")
            _set_last("fallback", model)
            b2 = dict(body)
            b2["model"] = FALLBACK_MODEL
            b2.pop("keep_alive", None)
            raw2 = json.dumps(b2, ensure_ascii=False).encode("utf-8")
            ok_cpu, ctok, creason = gate_cpu(FALLBACK_MODEL)
            if not ok_cpu:
                return self._send_ex(*_cpu_gate_timeout_response())
            cstop = _start_heartbeat(ctok, "cpu") if ctok else None
            try:
                st, data = forward_ollama(path, raw2)
            finally:
                _end_lease(ctok, cstop, "cpu")
            return self._send(st, data)
        ok_cpu, ctok, creason = gate_cpu(model)
        if not ok_cpu:
            _bump("errors")
            return self._send_ex(*_cpu_gate_timeout_response())
        cstop = _start_heartbeat(ctok, "cpu") if ctok else None
        try:
            _bump("ollama")
            _set_last("ollama", model)
            st, data = forward_ollama(path, raw)
        finally:
            _end_lease(ctok, cstop, "cpu")
        return self._send(st, data)

    def _handle_v1(self, path_only, query, raw, body):
        model = str(body.get("model") or "")
        is_chat = path_only.endswith("/chat/completions") or path_only.endswith("/completions")
        if is_chat and _is_qwen4(model):
            # qwen4 默认关思考（OpenAI 客户端不认识 think；开着会让 content 为空）
            b4 = dict(body)
            ct = b4.get("chat_template_kwargs")
            if not isinstance(ct, dict):
                ct = {}
            ct.setdefault("enable_thinking", False)
            b4["chat_template_kwargs"] = ct
            raw4 = json.dumps(b4, ensure_ascii=False).encode("utf-8")
            strict = _want_wait(model, body)
            ok_gate, tok, reason = gate_qwen4(strict=strict)
            stop = None
            if ok_gate and tok:
                stop = _start_heartbeat(tok, "gpu")
            try:
                if ok_gate:
                    suffix = path_only[len("/v1"):]
                    st, hdrs, data = http_call_ex(QWEN4_BASE + suffix + query, raw4, timeout=QWEN4_TIMEOUT)
                else:
                    st, hdrs, data = 503, {}, ("gate:%s" % reason).encode("utf-8")
            except Exception as e:  # noqa: BLE001
                st, hdrs, data = 502, {}, ("qwen4 error: %s" % e).encode("utf-8")
            finally:
                _end_lease(tok, stop, "gpu")
            if st == 200:
                _bump("qwen4_ok")
                _set_last("qwen4_ok", model)
                return self._send_ex(st, hdrs, data)
            msg = data.decode("utf-8", "replace")[:200]
            if strict:
                log("qwen4 strict fail (%s): http %s %s" % (model, st, msg[:160]))
                _bump("errors")
                return self._send_ex(503, {"content-type": "application/json; charset=utf-8"},
                                     json.dumps({"error": "qwen4 strict (no fallback): %s" % msg[:200]},
                                                ensure_ascii=False).encode("utf-8"))
            log("qwen4 fallback (%s): qwen4 http %s: %s" % (model, st, msg))
            _bump("fallback")
            _set_last("fallback", model)
            b2 = dict(body)
            b2["model"] = FALLBACK_MODEL
            b2.pop("keep_alive", None)
            b2.setdefault("reasoning_effort", "none")
            raw2 = json.dumps(b2, ensure_ascii=False).encode("utf-8")
            ok_cpu, ctok, creason = gate_cpu(FALLBACK_MODEL)
            if not ok_cpu:
                return self._send_ex(*_cpu_gate_timeout_response())
            cstop = _start_heartbeat(ctok, "cpu") if ctok else None
            try:
                st2, hdrs2, data2 = forward_ollama_ex(path_only + query, raw2, method="POST")
            finally:
                _end_lease(ctok, cstop, "cpu")
            return self._send_ex(st2, hdrs2, data2)
        ok_cpu, ctok, creason = gate_cpu(model)
        if not ok_cpu:
            _bump("errors")
            return self._send_ex(*_cpu_gate_timeout_response())
        cstop = _start_heartbeat(ctok, "cpu") if ctok else None
        # OpenAI 协议默认关思考（不传 reasoning_effort 时 qwen3 会先吐 reasoning，content 为空）
        b2 = dict(body)
        b2.setdefault("reasoning_effort", "none")
        raw_eff = json.dumps(b2, ensure_ascii=False).encode("utf-8")
        try:
            _bump("ollama")
            _set_last("ollama", model)
            st, hdrs, data = forward_ollama_ex(path_only + query, raw_eff, method="POST")
        finally:
            _end_lease(ctok, cstop, "cpu")
        return self._send_ex(st, hdrs, data)

    def do_POST(self):
        path_only = self.path.split("?")[0]
        query = self.path[len(path_only):]
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            body = {}

        if path_only in ("/api/generate", "/api/chat"):
            return self._handle_api_generate(path_only, raw, body)
        if path_only.startswith("/v1/"):
            return self._handle_v1(path_only, query, raw, body)

        if not ensure_ollama():
            return self._send(503, json.dumps({"error": "ollama 11435 not available"}).encode())
        st, data = forward_ollama(path_only, raw) if path_only.startswith("/api/") else (404, b"not found")
        self._send(st, data)

    def _gate_snapshot(self):
        if _gpuslot is None:
            return {"enabled": False, "error": _gpuslot_err}
        try:
            with _gpuslot._Lock(_gpuslot.LOCK):
                d = _gpuslot._load()
            cur = d.get("current")
            cpu = d.get("cpu_current")
            return {"enabled": True, "home": str(_gpuslot.HERE),
                    "gpu_current": (cur or {}).get("name"),
                    "gpu_waiters": len(d.get("waiters", [])),
                    "cpu_current": (cpu or {}).get("name"),
                    "cpu_waiters": len(d.get("cpu_waiters", []))}
        except Exception as e:  # noqa: BLE001
            return {"enabled": True, "error": "%s: %s" % (type(e).__name__, e)}

    def hub_status(self):
        return {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "port": PORT,
            "ollama_up": _port_up(OLLAMA_PORT),
            "qwen4_up": _port_up(int(QWEN4_BASE.rsplit(":", 1)[-1].split("/")[0]) if "://" in QWEN4_BASE else 8118),
            "models": {
                "qwen4": {"backend": "%s (GPU, lazy, gpuslot-gated)" % QWEN4_BASE, "fallback": FALLBACK_MODEL},
                "ollama": {"backend": "127.0.0.1:%d (CPU/mem, gpuslot cpu-slot)" % OLLAMA_PORT,
                           "models": ["qwen3:14b", "qwen3-vl:8b", "qwen3-embedding:0.6b", "gpt-oss:20b"]},
            },
            "stats": dict(_stats),
            "last": dict(_last),
            "gating": self._gate_snapshot(),
        }


def _set_last(kind, model):
    global _last
    _last = {"kind": kind, "model": model, "time": time.strftime("%H:%M:%S")}


def _nice_loop():
    """每 8 秒把 CPU 大户压到 BelowNormal：llama-server（Ollama 会把它设成 AboveNormal，继承不了父进程优先级）
    和 ComfyUI / prompt_batch / sd-batch 的 python。桌面响应优先，推理/出图让路。"""
    try:
        import psutil
    except Exception:
        return
    while True:
        try:
            for p in psutil.process_iter(["name", "cmdline"]):
                try:
                    nm = (p.info.get("name") or "").lower()
                    hit = nm in ("llama-server.exe", "llama-cli.exe")
                    if not hit and nm.startswith("python"):
                        cmd = " ".join(p.info.get("cmdline") or [])
                        hit = ("use-ck-attention" in cmd or "prompt_batch.py" in cmd
                               or "generate.py" in cmd or "run_with_slot.py" in cmd)
                    if hit and p.nice() != psutil.BELOW_NORMAL_PRIORITY_CLASS:
                        p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
                except Exception:
                    pass
        except Exception:
            pass
        time.sleep(8)


def main():
    _init_gpuslot()
    try:
        # 上次 hub 进程留下的 CPU 槽租约/等待者直接清掉（否则要等 90s 心跳过期，期间请求全超时）
        gs = _gpuslot
        if gs is not None:
            with gs._Lock(gs.LOCK):
                d = gs._load()
                c = d.get("cpu_current")
                if c and c.get("pid") != os.getpid():
                    d["cpu_current"] = None
                    d["cpu_waiters"] = []
                    gs._save(d)
                    log("cleared stale cpu lease from pid %s" % c.get("pid"))
    except Exception:
        pass
    try:
        threading.Thread(target=_nice_loop, daemon=True).start()
    except Exception:
        pass
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    log("modelhub listening %s:%d" % (HOST, PORT))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
