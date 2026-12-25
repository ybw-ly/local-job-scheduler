# -*- coding: utf-8 -*-
"""sched.py — 调度中心总入口（GPU 租约 + CPU 模型槽 + 模型网关 + 看板 + 分片轮转）

目录: <WORKSPACE>\\agentworkplace3\\scheduler\\

用法:
  sched.py status              一屏总览
  sched.py up                  拉起 modelhub(11434) 与看板(8813)，缺哪个起哪个
  sched.py down                停 modelhub 与看板（不动 Ollama / Qwen4 / ComfyUI / 出图）
  sched.py restart             down + up
  sched.py selftest            跑两套隔离自测（gpuslot 自测 + 模型闸门 9 场景）
  sched.py rotate --sd 5 --pb 2 [--once] [--dry]   分片轮转（转发 rotate.py）
  sched.py logs [N]            看 hub.log / gpuslot.log / rotate.log 尾 N 行

文件:
  gpuslot.py       GPU 租约闸门 / CPU 模型槽
  hub.py           模型统一入口 11434（Ollama 协议 + OpenAI /v1）
  dashboard.py     看板 8813（index.html）
  rotate.py        分片轮转 sd-batch / prompt_batch
  registry.json    总账
  hub_config.json  模型网关配置
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent

PY = r"C:\py\python.exe"
PYW = r"C:\py\pythonw.exe" if os.path.exists(r"C:\py\pythonw.exe") else sys.executable

HUB_PORT = 11434
DASH_PORT = 8813
OLLAMA_PORT = 11435
QWEN4_PORT = 8118

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def port_up(port, timeout=1.0):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _run(cmd, timeout=20):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, creationflags=NO_WINDOW)
    except Exception:
        return None


def listening_pids(port):
    r = _run(["netstat", "-ano", "-p", "tcp"])
    pids = []
    if r and r.stdout:
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[3].upper() == "LISTENING" and parts[1].endswith(":%d" % port):
                try:
                    pids.append(int(parts[4]))
                except ValueError:
                    pass
    return pids


def proc_name(pid):
    r = _run(["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"])
    if r and r.stdout:
        lines = [x for x in r.stdout.strip().splitlines() if x.startswith('"')]
        if lines:
            return lines[0].split('","')[0].strip('"').lower()
    return ""


def _get_json(url, timeout=2.0):
    try:
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with op.open(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def ensure(script, port, name, wait=12.0):
    if port_up(port):
        print("  %s 已在 (: %d)" % (name, port))
        return True
    try:
        p = subprocess.Popen([PYW, "-I", "-X", "utf8", str(HERE / script)],
                             cwd=str(HERE), creationflags=NO_WINDOW)
    except Exception as e:
        print("  %s 拉起失败: %s" % (name, e))
        return False
    t0 = time.time()
    while time.time() - t0 < wait:
        if port_up(port):
            print("  %s 已拉起 (: %d, pid %d)" % (name, port, p.pid))
            return True
        time.sleep(0.3)
    print("  %s 拉起失败（等 %ds 端口没开）" % (name, wait))
    return False


def stop_port(port, name):
    pids = listening_pids(port)
    if not pids:
        print("  %s 未在 (: %d)" % (name, port))
        return
    for pid in pids:
        pn = proc_name(pid)
        if pn.startswith("python"):
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, creationflags=NO_WINDOW)
            print("  停 %s pid=%d (%s)" % (name, pid, pn))
        else:
            print("  跳过 %s pid=%d（%s 不是 python 进程）" % (name, pid, pn or "?"))


def cmd_up(ns):
    ok1 = ensure("hub.py", HUB_PORT, "modelhub")
    ok2 = ensure("dashboard.py", DASH_PORT, "看板")
    return 0 if (ok1 and ok2) else 1


def cmd_down(ns):
    stop_port(DASH_PORT, "看板")
    stop_port(HUB_PORT, "modelhub")
    return 0


def cmd_restart(ns):
    cmd_down(ns)
    time.sleep(1.0)
    return cmd_up(ns)


def cmd_status(ns):
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import gpuslot
    print("== 调度中心 %s ==" % HERE)
    print("-- 端口 --")
    for name, port in (("modelhub", HUB_PORT), ("看板", DASH_PORT), ("ollama", OLLAMA_PORT), ("qwen4", QWEN4_PORT)):
        pids = listening_pids(port)
        print("  %-8s :%-5d %s" % (name, port, ("UP pid " + ",".join(map(str, pids))) if pids else "down"))
    print("-- 租约与设备 --")
    gpuslot.cmd_status(None)
    print("-- modelhub --")
    h = _get_json("http://127.0.0.1:%d/hub/status" % HUB_PORT)
    if h is None:
        print("  (11434 无响应)")
    else:
        g = h.get("gating", {})
        print("  ollama_up=%s  qwen4_up=%s" % (h.get("ollama_up"), h.get("qwen4_up")))
        print("  stats: %s" % json.dumps(h.get("stats"), ensure_ascii=False))
        g2 = {k: g.get(k) for k in ("enabled", "gpu_current", "gpu_waiters", "cpu_current", "cpu_waiters")}
        for k in ("gpu_current", "cpu_current"):
            v = g2.get(k)
            if isinstance(v, dict):
                g2[k] = v.get("name") or v.get("token")
        print("  gating: %s" % json.dumps(g2, ensure_ascii=False))
        print("  last: %s" % json.dumps(h.get("last"), ensure_ascii=False))
    print("-- rotate --")
    rp = HERE / "rotate.state.json"
    if rp.exists():
        try:
            print("  " + json.dumps(json.loads(rp.read_text(encoding="utf-8")), ensure_ascii=False)[:300])
        except Exception:
            print("  rotate.state.json 读不动")
    else:
        print("  rotate.state.json 不存在（没跑过）")
    return 0


def cmd_selftest(ns):
    bad = 0
    for script in ("selftest_gpuslot.py", "selftest_model_gate.py"):
        print("== %s ==" % script, flush=True)
        try:
            r = subprocess.run([PY, "-I", "-X", "utf8", str(HERE / script)], cwd=str(HERE))
            rc = r.returncode
        except Exception as e:
            print("  跑不动: %s" % e)
            rc = 1
        print("  rc=%s" % rc, flush=True)
        bad += 1 if rc else 0
    return 1 if bad else 0


def cmd_rotate(ns):
    rest = list(ns.rest)
    if rest and rest[0] == "--":
        rest = rest[1:]
    cmd = [PY, "-I", "-X", "utf8", str(HERE / "rotate.py")] + rest
    return subprocess.call(cmd, cwd=str(HERE))


def cmd_pause(ns):
    (HERE / "PAUSE").write_text("paused at " + time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    print("已暂停：写 %s（rotate 5 秒内发现，挂起当前步骤、不再开新步）" % (HERE / "PAUSE"))
    return 0


def cmd_resume(ns):
    p = HERE / "PAUSE"
    if p.exists():
        p.unlink()
        print("已恢复：删 %s" % p)
    else:
        print("PAUSE 不存在，本来就没暂停")
    return 0


def cmd_logs(ns):
    n = int(ns.n)
    for name in ("hub.log", "gpuslot.log", "rotate.log", "sched.log"):
        p = HERE / name
        if not p.exists():
            continue
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
        except Exception:
            continue
        print("== %s (尾 %d 行) ==" % (name, n))
        for ln in lines:
            print("  " + ln)
    return 0


def build_parser():
    ap = argparse.ArgumentParser(prog="sched")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("up")
    p.set_defaults(func=cmd_up)

    p = sub.add_parser("down")
    p.set_defaults(func=cmd_down)

    p = sub.add_parser("restart")
    p.set_defaults(func=cmd_restart)

    p = sub.add_parser("selftest")
    p.set_defaults(func=cmd_selftest)

    p = sub.add_parser("rotate")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_rotate)

    p = sub.add_parser("logs")
    p.add_argument("n", nargs="?", type=int, default=20)
    p.set_defaults(func=cmd_logs)

    p = sub.add_parser("pause")
    p.set_defaults(func=cmd_pause)

    p = sub.add_parser("resume")
    p.set_defaults(func=cmd_resume)

    return ap


def main():
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ns = build_parser().parse_args()
    return ns.func(ns) or 0


if __name__ == "__main__":
    sys.exit(main())
