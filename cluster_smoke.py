# -*- coding: utf-8 -*-
"""cluster_smoke.py — 小模型集群部署冒烟（走现网 modelhub 11434，不碰任何文件）

检查:
  1 /hub/status  gating.enabled=true, home=scheduler
  2 /api/tags    5 个模型（ollama 4 + qwen4-sc117）
  3 /api/generate qwen3:14b 中英翻译（CPU 槽）
  4 /v1/chat/completions qwen3:14b（OpenAI 兼容）
  5 /api/generate qwen4-sc117（GPU 租约路径；出图占卡时允许降级 qwen3:14b，记 fallback）
  6 gpuslot 无残留租约

用法: C:\\py\\python.exe -I -X utf8 <WORKSPACE>\\agentworkplace3\\scheduler\\cluster_smoke.py
输出: cluster_smoke_result.json
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "cluster_smoke_result.json"
HUB = "http://127.0.0.1:11434"

_op = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get(path, timeout=10):
    with _op.open(HUB + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _post(path, payload, timeout=300):
    """POST 到 hub；503（CPU 槽排队超时）时重试一次。"""
    import urllib.error
    data = json.dumps(payload).encode("utf-8")
    for attempt in range(2):
        req = urllib.request.Request(HUB + path, data=data,
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with _op.open(req, timeout=timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 503 and attempt == 0:
                time.sleep(5)
                continue
            raise


def main():
    cases = []

    def add(name, ok, detail):
        cases.append({"case": name, "ok": bool(ok), "detail": detail})
        print(("PASS " if ok else "FAIL ") + name + " " + json.dumps(detail, ensure_ascii=False)[:300], flush=True)

    t0 = time.time()
    # 1 hub status
    try:
        h = _get("/hub/status")
        g = h.get("gating", {})
        add("01-hub-gating", g.get("enabled") is True and "scheduler" in str(g.get("home", "")),
            {"enabled": g.get("enabled"), "home": g.get("home")})
    except Exception as e:
        add("01-hub-gating", False, {"error": str(e)})

    # 2 tags
    try:
        t = _get("/api/tags")
        names = sorted(m["name"] for m in t.get("models", []))
        need = {"qwen3:14b", "qwen3-vl:8b", "qwen3-embedding:0.6b", "gpt-oss:20b", "qwen4-sc117"}
        add("02-tags", need <= set(names), {"models": names})
    except Exception as e:
        add("02-tags", False, {"error": str(e)})

    # 3 ollama cpu translate
    try:
        t1 = time.time()
        st, r = _post("/api/generate", {"model": "qwen3:14b",
                                        "prompt": "Translate to Simplified Chinese only: Hello world, how are you today?",
                                        "stream": False, "think": False, "options": {"num_predict": 24}})
        resp = (r.get("response") or "").strip()
        add("03-ollama-translate", st == 200 and len(resp) > 0 and r.get("model") == "qwen3:14b",
            {"resp": resp[:80], "sec": round(time.time() - t1, 1)})
    except Exception as e:
        add("03-ollama-translate", False, {"error": str(e)})

    # 4 openai v1
    try:
        t1 = time.time()
        st, r = _post("/v1/chat/completions", {"model": "qwen3:14b", "stream": False,
                                               "messages": [{"role": "user", "content": "Reply with the single word: pong"}],
                                               "max_tokens": 8})
        c = (((r.get("choices") or [{}])[0]).get("message") or {}).get("content", "")
        add("04-openai-v1", st == 200 and len(c.strip()) > 0, {"content": c.strip()[:60], "sec": round(time.time() - t1, 1)})
    except Exception as e:
        add("04-openai-v1", False, {"error": str(e)})

    # 5 qwen4 via gpu lease (fallback allowed)
    try:
        st0 = _get("/hub/status").get("stats", {})
        t1 = time.time()
        st, r = _post("/api/generate", {"model": "qwen4-sc117",
                                        "prompt": "Translate to Simplified Chinese only: The cat is on the mat.",
                                        "stream": False, "think": False, "options": {"num_predict": 24}}, timeout=320)
        st1 = _get("/hub/status").get("stats", {})
        resp = (r.get("response") or "").strip()
        used_model = r.get("model", "")
        ok = st == 200 and len(resp) > 0
        add("05-qwen4-or-fallback", ok, {"resp": resp[:80], "model": used_model, "sec": round(time.time() - t1, 1),
                                          "qwen4_ok_delta": st1.get("qwen4_ok", 0) - st0.get("qwen4_ok", 0),
                                          "fallback_delta": st1.get("fallback", 0) - st0.get("fallback", 0),
                                          "gate_denied_delta": st1.get("qwen4_gate_denied", 0) - st0.get("qwen4_gate_denied", 0)})
    except Exception as e:
        add("05-qwen4-or-fallback", False, {"error": str(e)})

    # 6 no leftover lease
    try:
        s = json.loads((HERE / "state.json").read_text(encoding="utf-8"))
        cur = s.get("current")
        add("06-no-leftover-lease", cur is None, {"current": cur and cur.get("name")})
    except Exception as e:
        add("06-no-leftover-lease", False, {"error": str(e)})

    ok_all = all(c["ok"] for c in cases)
    out = {"ok": ok_all, "passed": sum(1 for c in cases if c["ok"]), "total": len(cases),
           "time": time.strftime("%Y-%m-%d %H:%M:%S"), "sec": round(time.time() - t0, 1), "cases": cases}
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("SUMMARY " + json.dumps({k: out[k] for k in ("ok", "passed", "total", "sec")}, ensure_ascii=False))
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
