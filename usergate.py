# -*- coding: utf-8 -*-
"""usergate — 用户活动闸：你在用机（键鼠 / 全屏游戏或视频）时让路，空闲了再跑重任务。

user_busy(idle_sec) 返回 (busy, why):
  - 前台窗口全屏（游戏 / 全屏视频）  → (True, "fullscreen:<exe>")
  - 最近 idle_sec 秒内有键鼠输入     → (True, "input <Ns> ago")
  - 否则                            → (False, "idle <Ns>")

用法:
  import usergate
  busy, why = usergate.user_busy(120.0)
  fs, name = usergate.foreground_fullscreen()

挂载点:
  rotate.py  步骤开跑前 wait_user_idle()；步骤跑着时用户回来→挂起子进程树；全屏→中止当前步骤（断点续）
  PAUSE 文件  <scheduler\\PAUSE> 存在 = 手动暂停 rotate
"""
import ctypes
import ctypes.wintypes as wt

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


class _RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


def idle_seconds():
    """距上次键鼠输入的秒数。"""
    li = _LASTINPUTINFO()
    li.cbSize = ctypes.sizeof(li)
    user32.GetLastInputInfo(ctypes.byref(li))
    ms = kernel32.GetTickCount() - li.dwTime
    return max(0.0, ms / 1000.0)


def _foreground():
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return 0, 0, ""
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    name = ""
    try:
        import psutil
        name = psutil.Process(pid.value).name()
    except Exception:
        pass
    return hwnd, int(pid.value), name


def _is_fullscreen(hwnd):
    if not hwnd:
        return False
    r = _RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return False
    sw = user32.GetSystemMetrics(0)
    sh = user32.GetSystemMetrics(1)
    return r.left <= 0 and r.top <= 0 and r.right >= sw and r.bottom >= sh


def foreground_fullscreen():
    """(是否全屏, 前台进程名)。"""
    hwnd, pid, name = _foreground()
    return (_is_fullscreen(hwnd), name)


def user_busy(idle_sec=120.0):
    fs, name = foreground_fullscreen()
    if fs:
        return True, "fullscreen:%s" % (name or "?")
    idl = idle_seconds()
    if idl < idle_sec:
        return True, "input %.0fs ago" % idl
    return False, "idle %.0fs" % idl


if __name__ == "__main__":
    print("idle=%.0fs  busy=%s  fg_fullscreen=%s" % (
        idle_seconds(), user_busy(), foreground_fullscreen()))
