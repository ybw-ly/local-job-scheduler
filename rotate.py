# -*- coding: utf-8 -*-
"""rotate.py — 分片轮转调度器：让 sd-batch 与 prompt_batch 交替使用显卡。

每轮:
  1. sd-batch 跑 N 张（run_with_slot.py → gpuslot.Lease, 退出即释放显存/内存）
     之前先等 ComfyUI 队列排空 + POST /free 卸载模型释放显存
  2. prompt_batch 跑 M 条（--todo M → 内部 gpuslot.Lease, 跑完这条即退）
  循环直到两边都输出完成标记。

用法:
  C:\\py\\python.exe -I -X utf8 <WORKSPACE>\\agentworkplace3\\gpuslot\\rotate.py
  ... rotate.py --sd 5 --pb 2     # 每片张数
  ... rotate.py --once            # 只跑一轮
  ... rotate.py --dry             # 只打印命令
"""
import argparse
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG_PATH = HERE / "rotate.log"
STATE_PATH = HERE / "rotate.state.json"
REGISTRY_PATH = HERE / "registry.json"

if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import usergate  # noqa: E402  用户活动闸

PY = r"C:\py\python.exe"
COMFY = "http://127.0.0.1:8188"
USER_IDLE_SEC = 120.0          # 键鼠停这么久才算“人走了”
PAUSE_FILE = HERE / "PAUSE"    # 存在这个文件 = 手动暂停
NO_USERGATE = False            # --no-usergate：不等空闲、不因键鼠/全屏挂起（PAUSE 仍生效）

DEFAULT_STEPS = [
    {
        "id": "sd-batch",
        "limit": 5,
        "free_comfy": True,
        "done_marker": "没有待生成图片",
        "cmd": [PY, "-I", "-X", "utf8",
                r"<WORKSPACE>\agentworkplace1\sd-batch\run_with_slot.py",
                r"<WORKSPACE>\agentworkplace1\sd-batch\config_fetish1000.json",
                "--missing-only", "--limit", "{n}"],
    },
    {
        "id": "prompt_batch",
        "limit": 2,
        "free_comfy": False,
        "done_marker": "没有待做的 job",
        "cmd": [PY, "-I", "-X", "utf8",
                r"<WORKSPACE>\ml\work\comfy-anime-20261214\prompt_batch.py", "run",
                r"<WORKSPACE>\ml\work\comfy-anime-20261214\configs\batch_042827.txt",
                "--todo", "{n}"],
    },
]


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _get(path, timeout=10):
    with urllib.request.urlopen(COMFY + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _post(path, payload, timeout=15):
    req = urllib.request.Request(COMFY + path, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def queue_empty():
    try:
        q = _get("/queue")
        return not q.get("queue_running") and not q.get("queue_pending")
    except Exception:
        return False


def wait_queue_empty(timeout=1800):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if queue_empty():
            return True
        time.sleep(5)
    return False


def free_comfy():
    try:
        _post("/free", {"unload_models": True, "free_memory": True})
        log("comfy /free sent")
    except Exception as e:
        log("comfy /free failed: %s" % e)


def steps():
    try:
        r = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        s = r.get("rotate", {}).get("steps")
        if isinstance(s, list) and s:
            return s
    except Exception:
        pass
    return [dict(x) for x in DEFAULT_STEPS]


def load_state():
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(st):
    try:
        STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def _busy_now():
    """(busy, why)：PAUSE 文件 / 全屏 / 键鼠活跃 都算 busy。"""
    if PAUSE_FILE.exists():
        return True, "PAUSE file"
    if NO_USERGATE:
        return False, "no-usergate"
    return usergate.user_busy(USER_IDLE_SEC)


def wait_user_idle():
    """用户在用机就等着；空闲满 USER_IDLE_SEC 才开下一步。"""
    said = None
    while True:
        busy, why = _busy_now()
        if not busy:
            if said is not None:
                log("user idle → go")
            return
        if why != said:
            said = why
            log("wait user idle (%s)" % why)
        time.sleep(5)


def _children_of(me, p):
    if me is None:
        return []
    try:
        return [c for c in me.children(recursive=True) if c.pid != me.pid]
    except Exception:
        return []


def run_step(st):
    n = int(st.get("limit", 5))
    cmd = [str(x).replace("{n}", str(n)) for x in st["cmd"]]
    wait_user_idle()
    if st.get("free_comfy"):
        if not queue_empty():
            log("wait ComfyUI queue empty ...")
        if not wait_queue_empty(1800):
            log("queue still busy after 1800s, continue without free")
        else:
            free_comfy()
            time.sleep(3)
    log("RUN %s n=%d" % (st["id"], n))
    t0 = time.time()
    import tempfile
    tf = tempfile.TemporaryFile()
    p = subprocess.Popen(cmd, stdout=tf, stderr=subprocess.STDOUT,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        import psutil
        me = psutil.Process()
    except Exception:
        me = None
    paused = False
    while p.poll() is None:
        busy, why = _busy_now()
        if busy and why.startswith("fullscreen"):
            # 全屏（游戏/视频）：这一步直接中止，把显存/CPU 让出来（进度都有断点，下一轮接着走）
            log("user %s → kill step %s" % (why, st["id"]))
            for c in _children_of(me, p):
                try:
                    c.kill()
                except Exception:
                    pass
            try:
                p.kill()
            except Exception:
                pass
            break
        if busy and not paused:
            paused = True
            log("user busy (%s) → suspend %s" % (why, st["id"]))
            for c in _children_of(me, p):
                try:
                    c.suspend()
                except Exception:
                    pass
        elif (not busy) and paused:
            paused = False
            log("user idle → resume %s" % st["id"])
            for c in _children_of(me, p):
                try:
                    c.resume()
                except Exception:
                    pass
        time.sleep(3)
    try:
        p.wait(timeout=15)
    except Exception:
        pass
    tf.seek(0)
    out = tf.read().decode("utf-8", "replace")
    tf.close()
    rc = p.returncode
    tail = " / ".join([x.strip() for x in out.strip().splitlines()[-2:]])[-400:]
    log("EXIT %s rc=%s %.0fs | %s" % (st["id"], rc, time.time() - t0, tail))
    finished = st.get("done_marker", "") in out
    return {"rc": rc, "finished": finished, "tail": tail}


def main():
    ap = argparse.ArgumentParser(prog="rotate")
    ap.add_argument("--sd", type=int, default=None, help="sd-batch 每片张数")
    ap.add_argument("--pb", type=int, default=None, help="prompt_batch 每片条数")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--max-rounds", type=int, default=100000)
    ap.add_argument("--no-usergate", action="store_true",
                    help="不等键鼠空闲、不因键鼠/全屏挂起或中止（PAUSE 文件仍生效）")
    ns = ap.parse_args()
    global NO_USERGATE
    NO_USERGATE = bool(ns.no_usergate)

    ss = steps()
    for st in ss:
        if st["id"] == "sd-batch" and ns.sd is not None:
            st["limit"] = ns.sd
        if st["id"] == "prompt_batch" and ns.pb is not None:
            st["limit"] = ns.pb
    if ns.dry:
        for st in ss:
            print(st["id"], [str(x).replace("{n}", str(st.get("limit", 5))) for x in st["cmd"]])
        return 0

    log("rotate start: " + ", ".join("%s=%s" % (s["id"], s.get("limit")) for s in ss))
    finished = set()
    state = load_state()
    state.update({"started": time.strftime("%Y-%m-%d %H:%M:%S"), "finished": [], "rounds": 0})
    save_state(state)
    rounds = 0
    while rounds < ns.max_rounds:
        rounds += 1
        for st in ss:
            if st["id"] in finished:
                continue
            res = run_step(st)
            state["rounds"] = rounds
            state["last"] = {"id": st["id"], "time": time.strftime("%Y-%m-%d %H:%M:%S"), **res}
            if res["finished"]:
                finished.add(st["id"])
                state["finished"] = sorted(finished)
            save_state(state)
        if len(finished) == len(ss):
            log("all steps finished")
            break
        if ns.once:
            log("--once done")
            break
    state["ended"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
