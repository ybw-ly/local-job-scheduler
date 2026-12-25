# -*- coding: utf-8 -*-
"""gpuslot dashboard — http://127.0.0.1:8813

启动: C:\\py\\python.exe -X utf8 <WORKSPACE>\\agentworkplace3\\gpuslot\\dashboard.py
接口: GET /           看板 HTML
      GET /api/state  当前租约 / 等待队列 / 设备实测 / 日志尾巴
      GET /health     OK
"""
import json
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gpuslot  # noqa: E402

PORT = 8813
LOG_PATH = HERE / "gpuslot.log"
HTML_PATH = HERE / "index.html"

_cache = {"t": 0.0, "gpu": (None, None), "ram": (None, None)}
_cache_lock = threading.Lock()


def device():
    now = time.time()
    with _cache_lock:
        if now - _cache["t"] > 4:
            _cache["gpu"] = gpuslot.gpu_free_mib()
            _cache["ram"] = (gpuslot.mem_avail_gb(), gpuslot.mem_total_gb())
            _cache["t"] = now
        return _cache["gpu"], _cache["ram"]


def hub_status():
    """读取 modelhub 11434 的状态（短超时；没起就 None）。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/hub/status", timeout=1.5) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def get_state():
    d = gpuslot._load()
    (gf, gt), (ra, rt) = device()
    try:
        lines = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
    except Exception:
        lines = []
    try:
        reg = json.loads((HERE / "registry.json").read_text(encoding="utf-8"))
    except Exception:
        reg = {}
    try:
        rot = json.loads((HERE / "rotate.state.json").read_text(encoding="utf-8"))
    except Exception:
        rot = None
    return {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "gpu": {"free_mib": gf, "total_mib": gt},
        "ram": {"avail_gb": round(ra, 1), "total_gb": round(rt, 1)},
        "current": d.get("current"),
        "waiters": d.get("waiters", []),
        "cpu_current": d.get("cpu_current"),
        "cpu_waiters": d.get("cpu_waiters", []),
        "log": lines,
        "registry": {"gpu_jobs": reg.get("gpu_jobs", []), "services": reg.get("services", []),
                     "model_paths": reg.get("model_paths", [])},
        "rotate": rot,
        "modelhub": hub_status(),
    }


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/state":
            self._send(200, json.dumps(get_state(), ensure_ascii=False), "application/json; charset=utf-8")
        elif path == "/health":
            self._send(200, "OK", "text/plain; charset=utf-8")
        elif path in ("/", "/index.html"):
            try:
                html = HTML_PATH.read_text(encoding="utf-8")
            except Exception:
                html = "<h1>index.html missing</h1>"
            self._send(200, html, "text/html; charset=utf-8")
        else:
            self._send(404, "not found", "text/plain; charset=utf-8")

    def log_message(self, fmt, *args):
        pass


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    try:
        print("gpuslot dashboard: http://127.0.0.1:%d" % PORT, flush=True)
    except Exception:
        pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
