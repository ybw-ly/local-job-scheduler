# -*- coding: utf-8 -*-
"""gpuslot 自测：排队/超时/放行。不改任何业务文件。"""
import subprocess
import sys
import time

PY = r"C:\py\python.exe"
G = r"<WORKSPACE>\agentworkplace3\scheduler\gpuslot.py"
BASE = [PY, "-I", "-X", "utf8", G]


def run(args, **kw):
    return subprocess.Popen(BASE + args, **kw)


h = run(["run", "--name", "holder", "--vram", "10", "--ram", "0.1", "--ignore-device", "--",
         PY, "-c", "import time;print('holder start',flush=True);time.sleep(8)"])
time.sleep(1.5)
t0 = time.time()
w = run(["run", "--name", "waiter", "--vram", "10", "--ram", "0.1", "--ignore-device", "--timeout", "3", "--",
         PY, "-c", "print('waiter ran')"])
rc = w.wait()
print("waiter rc=%s after %.1fs (expect 3)" % (rc, time.time() - t0))

st = subprocess.run(BASE + ["status"], capture_output=True, text=True)
print(st.stdout)

h.wait()
print("holder rc=%s (expect 0)" % h.returncode)

r = subprocess.run(BASE + ["run", "--name", "after", "--vram", "10", "--ram", "0.1", "--ignore-device", "--",
                           PY, "-c", "print('after ok')"], capture_output=True, text=True)
print("after rc=%s (expect 0)" % r.returncode)
print(r.stdout.strip())
