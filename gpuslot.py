# -*- coding: utf-8 -*-
"""gpuslot.py — 本机 GPU 租约闸门（防多套出图任务同时抢卡 / 挤爆内存）

目录: <WORKSPACE>\\agentworkplace3\\gpuslot\\

用法:
  gpuslot status
  gpuslot run     --name sd-batch --vram 10000 --ram 10 -- <命令...>
  gpuslot acquire --name X --vram 10000 --ram 10 --timeout 3600
  gpuslot touch   --token <token>
  gpuslot release --token <token>
  gpuslot cancel  --token <token>

规则:
  - 同一时刻只放行一个租约（单卡机器）。
  - 放行条件: 持有者为空（或心跳过期 90s）且 显存空闲 >= 申请值 且 可用内存 >= 申请值 + 2GB。
  - 拿不到就进等待队列（FIFO），每 5 秒重试；--timeout 到点退出码 3。
  - --ignore-device 跳过实测，只看持有者与队列（调试用）。
"""
import argparse
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

HERE = Path(os.environ.get("GPUSLOT_HOME") or Path(__file__).resolve().parent)
STATE = HERE / "state.json"
LOCK = HERE / "state.lock"
LOG = HERE / "gpuslot.log"

STALE_SEC = 90
POLL_SEC = 5
RAM_HEADROOM_GB = 2.0

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259

_k32 = ctypes.windll.kernel32
_k32.OpenProcess.restype = ctypes.c_void_p
_k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
_k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
_k32.GetExitCodeProcess.restype = ctypes.c_int
_k32.CloseHandle.argtypes = [ctypes.c_void_p]


class _MEM(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def mem_avail_gb():
    m = _MEM()
    m.dwLength = ctypes.sizeof(_MEM)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return m.ullAvailPhys / (1024.0 ** 3)


def mem_total_gb():
    m = _MEM()
    m.dwLength = ctypes.sizeof(_MEM)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return m.ullTotalPhys / (1024.0 ** 3)


def gpu_free_mib():
    """返回 (空闲 MiB, 总 MiB)；取不到返回 (None, None)。"""
    fake = os.environ.get("GPUSLOT_FAKE_GPU", "").strip()
    if fake:
        try:
            used, total = [float(x) for x in fake.split(",")]
            return total - used, total
        except Exception:
            pass
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip().splitlines()[0]
        used, total = [float(x) for x in out.split(",")]
        return total - used, total
    except Exception:
        return None, None


def pid_alive(pid):
    if not pid:
        return False
    h = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        ok = _k32.GetExitCodeProcess(h, ctypes.byref(code))
        return bool(ok) and code.value == STILL_ACTIVE
    finally:
        _k32.CloseHandle(h)


class _Lock:
    """基于 msvcrt.locking 的阻塞文件锁。"""

    def __init__(self, path, timeout=30.0):
        self.path = str(path)
        self.timeout = timeout
        self.fd = None

    def __enter__(self):
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR)
        t0 = time.time()
        while True:
            try:
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt_locking(self.fd, 1)
                return self
            except OSError:
                if time.time() - t0 > self.timeout:
                    os.close(self.fd)
                    self.fd = None
                    raise
                time.sleep(0.05)

    def __exit__(self, *a):
        if self.fd is not None:
            try:
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt_unlocking(self.fd, 1)
            finally:
                os.close(self.fd)
                self.fd = None


import msvcrt as _msvcrt

def msvcrt_locking(fd, nbytes):
    _msvcrt.locking(fd, _msvcrt.LK_NBLCK, nbytes)


def msvcrt_unlocking(fd, nbytes):
    _msvcrt.locking(fd, _msvcrt.LK_UNLCK, nbytes)


def _load():
    if STATE.exists():
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"current": None, "waiters": []}


def _save(d):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, STATE)


def _log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def touch(tok):
    with _Lock(LOCK):
        d = _load()
        c = d.get("current")
        if c and c.get("token") == tok:
            c["heartbeat"] = time.time()
            _save(d)
            return True
    return False


def release(tok):
    with _Lock(LOCK):
        d = _load()
        c = d.get("current")
        if c and c.get("token") == tok:
            d["current"] = None
            _save(d)
            _log(f"release {c.get('name')} token={tok}")
            return True
    return False


def cancel(tok):
    with _Lock(LOCK):
        d = _load()
        before = len(d.get("waiters", []))
        d["waiters"] = [w for w in d.get("waiters", []) if w.get("token") != tok]
        _save(d)
        return len(d["waiters"]) < before


def try_acquire(name, vram=0, ram=0.0, ignore_device=False, meta=None):
    """非阻塞尝试一次拿 GPU 独占租约（不排队，给模型路由用：有卡就用、没卡立刻降级）。
    返回 (token|None, reason)。"""
    me = uuid.uuid4().hex[:12]
    pid = os.getpid()
    now = time.time()
    with _Lock(LOCK):
        d = _load()
        cur = d.get("current")
        if cur and (now - cur.get("heartbeat", 0) > STALE_SEC):
            _log("stale release %s token=%s age=%ds" % (cur.get("name"), cur.get("token"), int(now - cur.get("heartbeat", 0))))
            d["current"] = None
            cur = None
        ws = [w for w in d.get("waiters", []) if pid_alive(w.get("pid")) or now - w.get("since", 0) < 30]
        d["waiters"] = ws
        if cur is not None:
            _save(d)
            return None, "busy by %s (%s)" % (cur.get("name"), cur.get("token"))
        if ws:
            _save(d)
            return None, "queued behind %s (%s)" % (ws[0].get("name"), ws[0].get("token"))
        if not ignore_device:
            free_v, _total_v = gpu_free_mib()
            avail_g = mem_avail_gb()
            if free_v is None:
                _save(d)
                return None, "nvidia-smi unavailable"
            if free_v < vram:
                _save(d)
                return None, "vram free %.0f < need %d" % (free_v, vram)
            if avail_g < ram + RAM_HEADROOM_GB:
                _save(d)
                return None, "ram avail %.1fGB < need %.1fGB" % (avail_g, ram + RAM_HEADROOM_GB)
        rec = {"token": me, "name": name, "vram_mib": vram, "ram_gb": ram, "pid": pid,
               "started": now, "heartbeat": now}
        if meta:
            rec["meta"] = meta
        d["current"] = rec
        _save(d)
        _log("try_acquire %s token=%s vram=%s ram=%s ignore_device=%s" % (name, me, vram, ram, ignore_device))
        return me, "ok"


# ---------------- CPU 推理槽位（小模型 CPU 路径专用，与 GPU 独占槽互不阻塞） ----------------
def _cpu_prune(d, now):
    cur = d.get("cpu_current")
    if cur and (now - cur.get("heartbeat", 0) > STALE_SEC):
        _log("stale cpu release %s token=%s age=%ds" % (cur.get("name"), cur.get("token"), int(now - cur.get("heartbeat", 0))))
        d["cpu_current"] = None
        cur = None
    ws = [w for w in d.get("cpu_waiters", []) if pid_alive(w.get("pid")) or now - w.get("since", 0) < 30]
    d["cpu_waiters"] = ws
    return cur, ws


def cpu_acquire_loop(name, timeout=0.0, quiet=True, poll=0.25, meta=None):
    """CPU 推理单槽位（FIFO，同进程多线程以 pid 存活为准）。返回 token 或 None。"""
    me = uuid.uuid4().hex[:12]
    pid = os.getpid()
    deadline = time.time() + timeout if timeout and timeout > 0 else None
    while True:
        now = time.time()
        with _Lock(LOCK):
            d = _load()
            cur, ws = _cpu_prune(d, now)
            if not any(w.get("token") == me for w in ws):
                w = {"token": me, "name": name, "pid": pid, "since": now}
                if meta:
                    w["meta"] = meta
                ws.append(w)
            ws.sort(key=lambda w: w.get("since", 0))
            d["cpu_waiters"] = ws
            if cur is None and ws and ws[0].get("token") == me:
                rec = {"token": me, "name": name, "pid": pid, "started": now, "heartbeat": now}
                if meta:
                    rec["meta"] = meta
                d["cpu_current"] = rec
                d["cpu_waiters"] = [w for w in ws if w.get("token") != me]
                _save(d)
                _log("cpu_acquire %s token=%s" % (name, me))
                return me
            _save(d)
        if deadline is not None:
            remain = deadline - time.time()
            if remain <= 0:
                with _Lock(LOCK):
                    d = _load()
                    d["cpu_waiters"] = [w for w in d.get("cpu_waiters", []) if w.get("token") != me]
                    _save(d)
                return None
            time.sleep(min(poll, remain))
        else:
            time.sleep(poll)


def cpu_touch(tok):
    with _Lock(LOCK):
        d = _load()
        c = d.get("cpu_current")
        if c and c.get("token") == tok:
            c["heartbeat"] = time.time()
            _save(d)
            return True
    return False


def cpu_release(tok):
    with _Lock(LOCK):
        d = _load()
        c = d.get("cpu_current")
        if c and c.get("token") == tok:
            d["cpu_current"] = None
            _save(d)
            _log("cpu_release %s token=%s" % (c.get("name"), tok))
            return True
    return False


class CpuLease:
    """with 用法：CPU 推理槽位，拿不到（超时）抛 TimeoutError；后台每 10 秒续心跳。"""

    def __init__(self, name, timeout=0.0, meta=None):
        self.name = name
        self.timeout = timeout
        self.meta = meta
        self.token = None
        self._stop = None
        self._th = None

    def __enter__(self):
        self.token = cpu_acquire_loop(self.name, timeout=self.timeout, meta=self.meta)
        if not self.token:
            raise TimeoutError("gpuslot: cpu wait timeout for %s" % self.name)
        self._stop = threading.Event()

        def beat():
            while not self._stop.wait(10):
                cpu_touch(self.token)

        self._th = threading.Thread(target=beat, daemon=True)
        self._th.start()
        return self

    def __exit__(self, *a):
        if self._stop is not None:
            self._stop.set()
        if self.token:
            cpu_release(self.token)
            self.token = None
        return False


def acquire_loop(name, vram, ram, timeout, ignore_device, quiet=False):
    me = uuid.uuid4().hex[:12]
    pid = os.getpid()
    deadline = time.time() + timeout if timeout and timeout > 0 else None
    said = False
    while True:
        now = time.time()
        with _Lock(LOCK):
            d = _load()
            cur = d.get("current")
            if cur and (now - cur.get("heartbeat", 0) > STALE_SEC):
                _log(f"stale release {cur.get('name')} token={cur.get('token')} age={int(now - cur.get('heartbeat', 0))}s")
                d["current"] = None
                cur = None
            ws = d.get("waiters", [])
            ws = [w for w in ws if w.get("token") == me or pid_alive(w.get("pid")) or now - w.get("since", 0) < 30]
            if not any(w.get("token") == me for w in ws):
                ws.append({"token": me, "name": name, "vram_mib": vram, "ram_gb": ram,
                           "pid": pid, "since": now})
            ws.sort(key=lambda w: w.get("since", 0))
            d["waiters"] = ws
            head = ws[0]["token"] == me
            reason = ""
            got = False
            if cur is not None:
                reason = "busy by %s (%s)" % (cur.get("name"), cur.get("token"))
            elif not head:
                reason = "queued behind %s (%s)" % (ws[0].get("name"), ws[0].get("token"))
            elif ignore_device:
                got = True
            else:
                free_v, total_v = gpu_free_mib()
                avail_g = mem_avail_gb()
                if free_v is None:
                    reason = "nvidia-smi unavailable"
                elif free_v < vram:
                    reason = "vram free %.0f < need %d" % (free_v, vram)
                elif avail_g < ram + RAM_HEADROOM_GB:
                    reason = "ram avail %.1fGB < need %.1fGB" % (avail_g, ram + RAM_HEADROOM_GB)
                else:
                    got = True
            if got:
                d["current"] = {"token": me, "name": name, "vram_mib": vram, "ram_gb": ram,
                                "pid": pid, "started": now, "heartbeat": now}
                d["waiters"] = [w for w in ws if w.get("token") != me]
                _save(d)
                _log(f"acquire {name} token={me} vram={vram} ram={ram}")
                return me
            _save(d)
        if not quiet and not said:
            said = True
            print("gpuslot: waiting (%s)" % reason, file=sys.stderr)
        if deadline is not None:
            remain = deadline - time.time()
            if remain <= 0:
                with _Lock(LOCK):
                    d = _load()
                    d["waiters"] = [w for w in d.get("waiters", []) if w.get("token") != me]
                    _save(d)
                return None
            time.sleep(min(POLL_SEC, remain))
        else:
            time.sleep(POLL_SEC)


class Lease:
    """with 用法：拿不到租约（超时）抛 TimeoutError；期间后台线程每 10 秒续心跳。"""

    def __init__(self, name, vram=0, ram=0.0, timeout=0.0, ignore_device=False):
        self.name = name
        self.vram = vram
        self.ram = ram
        self.timeout = timeout
        self.ignore_device = ignore_device
        self.token = None
        self._stop = None
        self._th = None

    def __enter__(self):
        self.token = acquire_loop(self.name, self.vram, self.ram, self.timeout, self.ignore_device)
        if not self.token:
            raise TimeoutError("gpuslot: wait timeout for %s" % self.name)
        self._stop = threading.Event()

        def beat():
            while not self._stop.wait(10):
                touch(self.token)

        self._th = threading.Thread(target=beat, daemon=True)
        self._th.start()
        return self

    def __exit__(self, *a):
        if self._stop is not None:
            self._stop.set()
        if self.token:
            release(self.token)
            self.token = None
        return False


def cmd_status(ns):
    with _Lock(LOCK):
        d = _load()
    free_v, total_v = gpu_free_mib()
    print("GPU: free %s / total %s MiB" % (
        "n/a" if free_v is None else "%.0f" % free_v,
        "n/a" if total_v is None else "%.0f" % total_v))
    print("RAM: avail %.1f / total %.1f GB" % (mem_avail_gb(), mem_total_gb()))
    c = d.get("current")
    if c:
        age = time.time() - c.get("heartbeat", 0)
        print("CURRENT: %s  token=%s  vram=%s  ram=%s  pid=%s  heartbeat %.0fs ago" % (
            c.get("name"), c.get("token"), c.get("vram_mib"), c.get("ram_gb"), c.get("pid"), age))
    else:
        print("CURRENT: (none)")
    ws = d.get("waiters", [])
    if ws:
        print("WAITERS (%d):" % len(ws))
        for w in ws:
            print("  - %s  token=%s  vram=%s  ram=%s  pid=%s  wait %.0fs" % (
                w.get("name"), w.get("token"), w.get("vram_mib"), w.get("ram_gb"),
                w.get("pid"), time.time() - w.get("since", 0)))
    else:
        print("WAITERS: (none)")
    cpu = d.get("cpu_current")
    if cpu:
        age = time.time() - cpu.get("heartbeat", 0)
        print("CPU_MODEL: %s  token=%s  pid=%s  heartbeat %.0fs ago" % (
            cpu.get("name"), cpu.get("token"), cpu.get("pid"), age))
    else:
        print("CPU_MODEL: (none)")
    cws = d.get("cpu_waiters", [])
    if cws:
        print("CPU_WAITERS (%d):" % len(cws))
        for w in cws:
            print("  - %s  token=%s  pid=%s  wait %.0fs" % (
                w.get("name"), w.get("token"), w.get("pid"), time.time() - w.get("since", 0)))
    else:
        print("CPU_WAITERS: (none)")


def cmd_acquire(ns):
    tok = acquire_loop(ns.name, ns.vram, ns.ram, ns.timeout, ns.ignore_device)
    if not tok:
        print("gpuslot: timeout, not acquired", file=sys.stderr)
        sys.exit(3)
    print(tok)


def cmd_touch(ns):
    ok = touch(ns.token)
    if not ok:
        print("gpuslot: token not current", file=sys.stderr)
        sys.exit(2)


def cmd_release(ns):
    ok = release(ns.token)
    if not ok:
        print("gpuslot: token not current", file=sys.stderr)
        sys.exit(2)


def cmd_cancel(ns):
    ok = cancel(ns.token)
    if not ok:
        print("gpuslot: token not in waiters", file=sys.stderr)
        sys.exit(2)


def cmd_run(ns):
    rest = list(ns.cmd_rest)
    if rest and rest[0] == "--":
        rest = rest[1:]
    if not rest:
        print("gpuslot: no command after --", file=sys.stderr)
        sys.exit(2)
    tok = acquire_loop(ns.name, ns.vram, ns.ram, ns.timeout, ns.ignore_device)
    if not tok:
        print("gpuslot: timeout, not acquired", file=sys.stderr)
        sys.exit(3)
    stop = threading.Event()

    def beat():
        while not stop.wait(10):
            touch(tok)

    th = threading.Thread(target=beat, daemon=True)
    th.start()
    rc = 1
    try:
        rc = subprocess.call(rest)
    except KeyboardInterrupt:
        rc = 130
    finally:
        stop.set()
        release(tok)
    sys.exit(rc)


def build_parser():
    ap = argparse.ArgumentParser(prog="gpuslot")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_stat = sub.add_parser("status")
    p_stat.set_defaults(func=cmd_status)

    def add_gate_args(p):
        p.add_argument("--name", required=True)
        p.add_argument("--vram", type=int, default=0, help="显存需求 MiB")
        p.add_argument("--ram", type=float, default=0.0, help="内存需求 GB")
        p.add_argument("--timeout", type=float, default=1800.0, help="等待上限秒，0=一直等")
        p.add_argument("--ignore-device", action="store_true", help="跳过显存/内存实测")

    p_run = sub.add_parser("run")
    add_gate_args(p_run)
    p_run.add_argument("cmd_rest", nargs=argparse.REMAINDER)
    p_run.set_defaults(func=cmd_run)

    p_acq = sub.add_parser("acquire")
    add_gate_args(p_acq)
    p_acq.set_defaults(func=cmd_acquire)

    p_touch = sub.add_parser("touch")
    p_touch.add_argument("--token", required=True)
    p_touch.set_defaults(func=cmd_touch)

    p_rel = sub.add_parser("release")
    p_rel.add_argument("--token", required=True)
    p_rel.set_defaults(func=cmd_release)

    p_can = sub.add_parser("cancel")
    p_can.add_argument("--token", required=True)
    p_can.set_defaults(func=cmd_cancel)

    return ap


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = build_parser()
    ns = ap.parse_args()
    ns.func(ns)


if __name__ == "__main__":
    main()
