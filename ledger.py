# -*- coding: utf-8 -*-
"""ledger.py — 调度任务台账：谁在什么时候跑了什么、多久、成没成（留档用）。

来源（只读当天日志，不依赖任何运行中的进程）:
  rotate.log    RUN/EXIT、suspend/resume/kill step（用户活动闸）
  gpuslot.log   acquire/release（GPU 租约）、cpu_acquire/cpu_release（CPU 模型槽）、try_acquire
  hub.log       qwen4 降级 / 拉起 ollama / 清过期租约 / 启动

产物:
  ledger.jsonl         追加式台账，一条一行 JSON（k=去重键）
  ledger-report.md     最近 N 天汇总（人读）

用法:
  ledger.py backfill      扫日志补账（幂等，可反复跑）
  ledger.py report [N]    最近 N 天汇总（默认 7），并写 ledger-report.md
  ledger.py tail [N]      最近 N 条台账记录（默认 20）
"""
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
LEDGER = HERE / "ledger.jsonl"
REPORT = HERE / "ledger-report.md"
ROTATE_LOG = HERE / "rotate.log"
GPUSLOT_LOG = HERE / "gpuslot.log"
HUB_LOG = HERE / "hub.log"

LINE_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s*(.*)$")


def _dt(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _secs(a, b):
    da, db = _dt(a), _dt(b)
    if da and db:
        return int((db - da).total_seconds())
    return None


def _lines(p):
    try:
        return p.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return []


def parse_rotate():
    recs = []
    running = {}
    for ln in _lines(ROTATE_LOG):
        m = LINE_RE.match(ln)
        if not m:
            continue
        ts, msg = m.group(1), m.group(2)
        m2 = re.match(r"^RUN (\S+) n=(\d+)", msg)
        if m2:
            running[m2.group(1)] = (ts, int(m2.group(2)))
            continue
        m2 = re.match(r"^EXIT (\S+) rc=(-?\d+) (\d+)s \| ?(.*)$", msg)
        if m2:
            name, rc, sec, tail = m2.group(1), int(m2.group(2)), int(m2.group(3)), m2.group(4)
            st = running.pop(name, None)
            recs.append({"t": "job", "day": ts[:10], "name": name,
                         "start": st[0] if st else None, "end": ts, "sec": sec,
                         "rc": rc, "n": st[1] if st else None, "tail": tail[:200],
                         "src": "rotate.log"})
            continue
        m2 = re.search(r"→ (suspend|resume)\s+(\S+)", msg)
        if m2:
            recs.append({"t": "event", "day": ts[:10], "name": m2.group(2),
                         "what": m2.group(1), "ts": ts, "src": "rotate.log"})
            continue
        m2 = re.search(r"→ kill step\s+(\S+)", msg)
        if m2:
            recs.append({"t": "event", "day": ts[:10], "name": m2.group(1),
                         "what": "kill_step", "ts": ts, "src": "rotate.log"})
            continue
    return recs


def parse_gpuslot():
    recs = []
    open_tok = {}
    for ln in _lines(GPUSLOT_LOG):
        m = LINE_RE.match(ln)
        if not m:
            continue
        ts, msg = m.group(1), m.group(2)
        m2 = re.match(r"^acquire (\S+) token=(\S+)", msg)
        if m2:
            open_tok[m2.group(2)] = {"name": m2.group(1), "start": ts, "kind": "gpu"}
            continue
        m2 = re.match(r"^try_acquire (\S+) token=(\S+)", msg)
        if m2:
            open_tok[m2.group(2)] = {"name": m2.group(1), "start": ts, "kind": "gpu_try"}
            continue
        m2 = re.match(r"^cpu_acquire (\S+) token=(\S+)", msg)
        if m2:
            open_tok[m2.group(2)] = {"name": m2.group(1), "start": ts, "kind": "cpu"}
            continue
        m2 = re.match(r"^(?:stale release|stale cpu release) (\S+) token=(\S+)", msg)
        stale = bool(m2)
        if not m2:
            m2 = re.match(r"^(?:release|cpu_release) (\S+) token=(\S+)", msg)
        if m2:
            name, tok = m2.group(1), m2.group(2)
            st = open_tok.pop(tok, None)
            recs.append({"t": "lease", "day": ts[:10], "name": name,
                         "kind": st["kind"] if st else "gpu",
                         "start": st["start"] if st else None, "end": ts,
                         "sec": _secs(st["start"], ts) if st else None,
                         "stale": stale, "tok": tok, "src": "gpuslot.log"})
            continue
    return recs


def parse_hub():
    recs = []
    for ln in _lines(HUB_LOG):
        m = LINE_RE.match(ln)
        if not m:
            continue
        ts, msg = m.group(1), m.group(2)
        what = None
        if "fallback" in msg:
            what = "qwen4_fallback"
        elif "spawn ollama" in msg:
            what = "spawn_ollama"
        elif "cleared stale" in msg:
            what = "clear_stale_lease"
        elif "listening" in msg:
            what = "hub_start"
        if what:
            recs.append({"t": "event", "day": ts[:10], "name": "hub",
                         "what": what, "ts": ts, "detail": msg[:160], "src": "hub.log"})
    return recs


def _key(rec):
    r = {k: v for k, v in rec.items() if k != "k"}
    return hashlib.sha1(json.dumps(r, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def load_ledger():
    out = []
    for ln in _lines(LEDGER):
        try:
            out.append(json.loads(ln))
        except Exception:
            pass
    return out


def backfill(quiet=False):
    existing = {r.get("k") for r in load_ledger()}
    new = []
    for rec in parse_rotate() + parse_gpuslot() + parse_hub():
        k = _key(rec)
        if k in existing:
            continue
        rec["k"] = k
        existing.add(k)
        new.append(rec)
    if new:
        with LEDGER.open("a", encoding="utf-8") as f:
            for rec in new:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    if not quiet:
        print("backfill: %d 条新记录（台账共 %d 条）" % (len(new), len(existing)))
    return len(new)


def _sort_key(rec):
    return rec.get("end") or rec.get("start") or rec.get("ts") or ""


def report(days=7):
    backfill(quiet=True)
    recs = load_ledger()
    cur = datetime.now()
    day_list = sorted({r.get("day") for r in recs if r.get("day")}, reverse=True)[:days]
    lines = ["# 调度台账汇总（最近 %d 天）" % days, "",
             "> 生成 %s · 来源 ledger.jsonl（由 rotate.log / gpuslot.log / hub.log 解析）" %
             cur.strftime("%Y-%m-%d %H:%M:%S"), ""]
    if not day_list:
        lines.append("（暂无记录）")
    for day in day_list:
        rs = [r for r in recs if r.get("day") == day]
        jobs = [r for r in rs if r.get("t") == "job"]
        leases = [r for r in rs if r.get("t") == "lease"]
        events = [r for r in rs if r.get("t") == "event"]
        lines.append("## %s" % day)
        lines.append("")
        lines.append("- 任务 %d 个 · 总耗时 %ds" % (len(jobs), sum((j.get("sec") or 0) for j in jobs)))
        names = sorted({j.get("name") for j in jobs})
        for nm in names:
            js = [j for j in jobs if j.get("name") == nm]
            ok = sum(1 for j in js if j.get("rc") == 0)
            lines.append("  - `%s`: %d 次（ok %d）· 共 %ds · 均 %ds" % (
                nm, len(js), ok, sum((j.get("sec") or 0) for j in js),
                (sum((j.get("sec") or 0) for j in js) // max(1, len(js)))))
        by_kind = {}
        for l in leases:
            by_kind.setdefault(l.get("kind") or "gpu", []).append(l)
        lines.append("- 租约 %d 条（%s）" % (len(leases), ", ".join(
            "%s %d" % (k, len(v)) for k, v in sorted(by_kind.items()))))
        ev_cnt = {}
        for e in events:
            ev_cnt[e.get("what")] = ev_cnt.get(e.get("what"), 0) + 1
        if ev_cnt:
            lines.append("- 事件: " + ", ".join("%s %d" % (k, v) for k, v in sorted(ev_cnt.items())))
        lines.append("")
    text = "\n".join(lines) + "\n"
    try:
        REPORT.write_text(text, encoding="utf-8")
    except Exception:
        pass
    print(text)
    return 0


def tail(n=20):
    backfill(quiet=True)
    recs = load_ledger()
    recs.sort(key=_sort_key)
    for r in recs[-n:]:
        t = r.get("t")
        if t == "job":
            print("%-19s job   %-28s n=%s rc=%s %ss" % (r.get("end") or r.get("start") or "",
                                                      r.get("name"), r.get("n"), r.get("rc"), r.get("sec")))
        elif t == "lease":
            print("%-19s lease %-28s %s %ss" % (r.get("end") or r.get("start") or "",
                                               r.get("name"), r.get("kind"), r.get("sec")))
        else:
            print("%-19s event %-28s %s" % (r.get("ts") or "", r.get("name"), r.get("what")))
    return 0


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    args = sys.argv[1:]
    if not args or args[0] == "report":
        n = int(args[1]) if len(args) > 1 else 7
        return report(n)
    if args[0] == "backfill":
        backfill()
        return 0
    if args[0] == "tail":
        n = int(args[1]) if len(args) > 1 else 20
        return tail(n)
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
