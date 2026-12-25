# scheduler — 本机调度中心（整合版）

> 2026-12-24 把 `gpuslot/`（GPU 租约 + 看板 + 轮转）和 `modelhub/`（模型统一入口）合并到这一个目录。
> 旧目录已改名 `gpuslot-merged-20261224/`、`modelhub-merged-20261224/`（只作历史，`MOVED.txt` 里有说明）。

## 一屏总览

```powershell
C:\py\python.exe -I -X utf8 <WORKSPACE>\agentworkplace3\scheduler\sched.py status
```

## 组成

| 文件 | 干什么 | 端口 |
|---|---|---|
| `sched.py` | 总入口：`status / up / down / restart / selftest / rotate / logs` | — |
| `gpuslot.py` | GPU 租约闸门（单持有者 FIFO）+ CPU 模型槽（`cpu_current/cpu_waiters`） | — |
| `hub.py` + `hub_config.json` | 模型统一入口（Ollama 协议 + OpenAI `/v1`），接 gpuslot 门控 | 11434 |
| `dashboard.py` + `index.html` | 看板（租约/等待/设备/模型网关/轮转/总账/日志） | 8813 |
| `rotate.py` | 分片轮转 sd-batch / prompt_batch（一次调多少由 `registry.json` 的 `rotate.steps` 定） | — |
| `registry.json` | 总账：`gpu_jobs` / `services` / `model_paths` / `rotate` | — |
| `selftest_gpuslot.py` | gpuslot 隔离自测 | — |
| `selftest_model_gate.py` | 模型闸门 9 场景隔离自测（Mock Qwen4/Mock Ollama/临时端口） | — |
| `MODEL_PATHS.md` | 小模型服务路径接入清单（8 条） | — |

常驻进程（由 `sched.py up` 拉起，pythonw 无窗口）：

```
11434  hub.py        模型入口（gating home = <WORKSPACE>\agentworkplace3\scheduler）
11435  ollama serve  纯 CPU（hub 按需拉起；CUDA/Vulkan 已屏蔽）
8813   dashboard.py  看板
8118   Qwen4-SC117   按需（basalt，懒加载 180s 卸载，非本目录管）
```

## 常用命令

```powershell
$S = "C:\py\python.exe -I -X utf8 <WORKSPACE>\agentworkplace3\scheduler\sched.py"
& $S status      # 一屏：端口 / 租约 / 设备 / modelhub 统计 / rotate
& $S up          # 缺哪个起哪个：hub(11434) + 看板(8813)
& $S down        # 停 hub + 看板（不动 Ollama/Qwen4/ComfyUI/出图）
& $S restart
& $S selftest    # 两套隔离自测（不碰现网）
& $S rotate --sd 5 --pb 2 --once
& $S logs 20
```

计划任务 `OllamaQwenBridge`（登录触发）的 Action 已改为 `pythonw -I -X utf8 ...\scheduler\sched.py up`（名字保留没改）。

## 用户活动闸（usergate.py）

| 你的状态 | rotate 的动作 |
|---|---|
| 键鼠刚动过（< 120s） | 不开新步骤；正在跑的步骤**挂起**（psutil suspend），空闲了再 resume |
| 前台窗口全屏（游戏 / 全屏视频） | 当前步骤直接**中止**（释放显存/CPU；sd-batch 用 `--missing-only`、prompt_batch 用 `--todo` 断点续），等你退出全屏再算空闲 |
| 键鼠空闲 ≥ 120s | 恢复轮转 |

- 手动暂停/恢复：`sched.py pause`（写 `PAUSE` 文件，rotate 5 秒内挂起）、`sched.py resume`（删文件）。
- 判定在 `usergate.user_busy(idle_sec)`：`GetLastInputInfo` 空闲秒数 + 前台窗口是否全屏（`psutil` 取前台进程名）。
- 实测：`usergate.py` 单跑 → `idle=10s busy=(True,'input 10s ago') fg_fullscreen=(False,'chrome.exe')`。

## qwen4 strict / 等待模式（给不能降级的调用方，如 qwen4-video 8795）

hub 默认对 `qwen4*` 是「try_acquire 拿不到就降级 qwen3:14b（纯文本）」——读图类请求会被降级搞坏，所以加了 strict：

- 触发：model 名带 `strict` / `wait`（如 `qwen4-sc117-strict`），或 body 带 `"gpuslot_wait": true`
- 行为：改走 `gpuslot.acquire_loop` 进 FIFO 排队（和 rotate 的 sd-batch / prompt_batch 排同一队），拿到租约才调 8118；
  等满 `hub_config.json` → `gpuslot.qwen4.wait_timeout_s`（默认 1800 秒）仍拿不到 → `503 {"error": "qwen4 strict (no fallback): ..."}`，**不降级**
- 实测（2026-12-24 15:28）：GPU 空时 strict 直通 19.8s（含冷加载）；另起 `test-hold` 占租约时 strict 等了 20.4s 才轮到（gpuslot.log: `release test-hold` → `acquire modelhub:qwen4` → `release`），返回 `ok`
- 调用方（qwen4-video 8795 / qwen4_dispatch.py）用法：endpoint 改 `http://127.0.0.1:11434/v1`，`model` 改 `qwen4-sc117-strict`，timeout ≥ 600s；low.py 起停与 8118 /health 探测照旧

## 数据/状态文件

`state.json`（GPU/CPU 租约）、`gpuslot.log`、`hub.log`、`rotate.log`、`rotate.state.json`、`ollama_cpu.log`（ollama 输出）、`hub_config.json`。

## 怎么接新任务

- **要么跑 GPU 又不想抢**：`sched.py` 同目录的 `run_with_slot` 式包装，或直接 `gpuslot.py run --name X --vram N --ram G -- <cmd>`；
- **要么走模型**：发到 `http://127.0.0.1:11434`（Ollama 协议）或 `/v1/*`（OpenAI 协议），hub 自己决定 GPU（qwen4，拿租约）还是 CPU（ollama 单槽，拿 CPU 槽）。
- 新作业/新服务登记进 `registry.json`（`gpu_jobs` / `services` / `model_paths`）。

## 坑（已踩）

- Ollama 0.40 会走 **Vulkan**，只设 `CUDA_VISIBLE_DEVICES=-1` 拦不住 → hub 拉起时一并设 `GGML_VK_VISIBLE_DEVICES=-1` 和 `VK_ICD_FILENAMES/VK_DRIVER_FILES` 指到不存在路径。
- `pythonw` 下 `sys.stdout` 为 None，任何 `print` 直接崩 → dashboard.py / sched.py 里做了兜底。
- `pythonw` 进程再起 console 版 `C:\py\python.exe` 子进程会每轮弹黑窗 → `rotate.py` 的 `subprocess.run(...)` 必须带 `creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)`（2026-12-24 修，备份 `rotate.py.bak-20261224-nowindow`）。
- 桌面卡顿（2026-12-24 11:xx）：Ollama 会把它的 runner `llama-server.exe` 设成 **AboveNormal**（比正常还高），16 线程吃满 CPU 时桌面抢不到 → hub.py 的 `_nice_loop` 线程每 8 秒把 llama-server / ComfyUI(`use-ck-attention`) / prompt_batch / sd-batch 的 python 压到 BelowNormal（用 psutil）。Ollama 重拉时也设 BelowNormal，但 runner 还是会被 Ollama 提回去，所以靠循环盯。
- hub 重启后，上次进程遗留的 `cpu_current` 租约会卡 90s（心跳过期前等待者全 503）→ hub 启动时会清掉非本进程的 cpu 租约（`cleared stale cpu lease from pid ...`）。
- 老进程（sd-batch 04:22 起、prompt_batch 04:28 起、ComfyUI 03:54 起）不走租约；`rotate.py` 还没启动过。

## 开机自启 sched_rotate（2026-12-25 建，扛蓝屏/重启）

- 计划任务 `sched_rotate`：登录触发（AtLogOn，用户 user，延迟 30 秒），已启用；动作
  `C:\py\pythonw.exe -I -X utf8 <WORKSPACE>\agentworkplace3\scheduler\rotate.py --no-usergate`，工作目录 `<WORKSPACE>\agentworkplace3\scheduler`，
  Interactive/Limited，MultipleInstances=IgnoreNew，无执行时限。重启后登录即自动接续生图轮转。
- 手动重拉：`schtasks /run /tn sched_rotate`；停：写 `PAUSE` 文件（--no-usergate 下仍生效）或停任务。
- 2026-12-24 那版 `--no-usergate` 开关在 rotate.py 里（备份 `rotate.py.bak-20261224-nousergate`）。
- 坑：从低完整性（opencode 沙箱）shell 起的进程写不了 <WORKSPACE>\agentworkplace1 / <WORKSPACE>\ml；改任务/查进程用正常令牌通道（如 python MCP）。
- 蓝屏/重启后残留：gpuslot 的旧 GPU 租约自动按 90 秒心跳判死（日志 `stale release ...`），不用手动清；
  sd-batch 的 `*.progress.jsonl` 仅记账，`--missing-only` 按文件重扫；prompt_batch 的 `results.json` 里
  `state=pending` 且带 `prompt_id` 的幽灵条目（ComfyUI history 里已查无此号）才需要备份后删掉，否则会空转等 20 分钟超时。

## 回退

- 旧目录：`<WORKSPACE>\agentworkplace3\backups\gpuslot.bak-20261224-merge`、`...\modelhub.bak-20261224-merge`（原样拷贝）。
- supervisor registry 备份：`registry.json.bak-20261224-scheduler`。
- 回退=把旧目录改回名、计划任务 Action 改回 `pythonw ... modelhub\hub.py`、supervisor registry 还原并 tick。
