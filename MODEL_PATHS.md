# 调度中心接入：所有小模型服务路径（2026-12-24）

> 触发：管理员要求「先把所有小模型服务路径都接入调度中心，然后不影响服务的情况下开小样测方案」。
> 调度中心 = `<WORKSPACE>\agentworkplace3\scheduler`（gpuslot.py / hub.py / registry.json / 8813 看板，2026-12-24 整合后）；模型入口 = `<WORKSPACE>\agentworkplace3\scheduler\hub.py`（11434）。

## 1. 接入方式

- **GPU 路径（qwen4*/auto）**：`hub.py` 在调 8118 前先调用 `gpuslot.try_acquire("modelhub:qwen4")`（非阻塞，不插队）：
  - 需空闲显存 ≥6500MiB、内存余量 ≥4GB+2GB；
  - 若 qwen4 `/health` 显示已加载/加载中，则跳过显存实测只查持有者（避免自己占着的显存挡住自己）；
  - 有 gated 任务持有或有人排队或显存/内存不够 → 不调用 8118，立刻降级 `qwen3:14b`（CPU）并记 `qwen4_gate_denied`；
  - 请求期间每 10s 续心跳，结束自动 release。
- **CPU 路径（其他模型：qwen3:14b / qwen3-vl:8b / embedding / gpt-oss）**：`hub.py` 先获取 `gpuslot` 的 **CPU 推理单槽**（`cpu_acquire_loop`，FIFO，独立于 GPU 独占槽，不阻塞出图，也不被出图阻塞；等待上限 82s < 站点 90s 超时）；状态存 `state.json` 的 `cpu_current` / `cpu_waiters`，看板与 `gpuslot status` 可见。
- **OpenAI 兼容入口**：`hub.py` 新增 `GET /v1/models`、`POST /v1/chat/completions`、`POST /v1/completions`、`POST /v1/embeddings`；qwen4 请求原样透传 JSON（含图片 data URL）到 8118，CPU 模型透传 11435；`stream:true` 的 SSE 响应整包转发（非逐块，功能可用）。
- **统计**：`/hub/status` 新增 `stats.qwen4_gate_denied`、`stats.cpu_gate_timeout`、`gating` 快照（gpu_current/gpu_waiters/cpu_current/cpu_waiters）。
- **调度中心登记**：`gpuslot/registry.json` 新增 `model_paths`（8 条路径）与旧字段并存；`dashboard.py` `/api/state` 新增 `cpu_current`/`cpu_waiters`，`registry` 带 `model_paths`。

## 2. 路径清单与现状

| 路径 | 入口 | 状态 |
|---|---|---|
| 情报站点/技能（acg-pulse、bookscreen-intel、event-tracker、frontier-radar、global-news-timeline、sec-pulse、trpg-hub） | 11434 `/api/generate` | ✅ 经 modelhub：qwen4→GPU 租约，其余→CPU 槽 |
| 有声书阅读器翻译 | 11434 | ✅ 走 CPU 槽；其 `qwen3-vl:8b-instruct` 在 Ollama 无此 tag（既有问题未改） |
| OpenCode qwen4 provider | 配置已改 `http://127.0.0.1:11434/v1`（备份 `.bak-20261224-modelhub-route`） | ✅ 配置已改；运行中旧会话需下次 reload/重开才读新配置（未重启 OpenCode） |
| Ollama 纯 CPU 后端 | 11435 | ✅ 作为 hub CPU 槽位后端（hub 按需拉起；不再被业务直连） |
| Qwen4-SC117 后端 | 8118 | ✅ 由 modelhub 租约后调用 |
| Cherry Studio qwen4 provider | 仍直连 8118 | ⚠️ 未收口：Cherry 运行中，未改其 1.4GB SQLite、未重启；界面把端点改成 `http://127.0.0.1:11434/v1` 即受闸门 |
| Qwen4 出片台 8795 | 仍直连 8118 + low.py 起停 | ⚠️ 未收口：其 ensure_qwen/stop_qwen 依赖 8118 `/health`+low.py，改造需测试并重启 8795，本轮不动 |
| Lumina 27B (31821) | — | ⚪ 本机未找到安装目录，登记备查 |

## 3. 小样测试（隔离，不碰现网）

脚本：`<WORKSPACE>\agentworkplace3\gpuslot\model_gate_selftest.py`
结果：`<WORKSPACE>\agentworkplace3\gpuslot\model_gate_selftest_result.json`（9/9 PASS）
隔离方式：临时目录（临时 gpuslot state + 临时 hub 配置）、临时端口、Mock Qwen4 / Mock Ollama、`GPUSLOT_FAKE_GPU` 假显存；**未触碰现网 11434/11435/8118/state.json**。

| # | 场景 | 结果 |
|---|---|---|
| 01 | 测试 hub `/hub/status` 显示 gating enabled | PASS |
| 02 | 空闲 + qwen4 未加载：拿租约→调用 Mock Qwen4→归还，请求期间租约名 `modelhub:qwen4` | PASS |
| 03 | sd-batch 持租约：不调用 Qwen4（0 次），直接降级 qwen3:14b，租约不被抢 | PASS |
| 04 | 有人排队等 GPU：不插队，直接降级 | PASS |
| 05 | qwen4 已加载：跳过显存实测复用租约，不误降级 | PASS |
| 06 | CPU 两路并发：被 CPU 单槽串行（max_active=1，两个都成功，槽位归还） | PASS |
| 07 | `/v1/chat/completions` qwen4 带图 data URL 原样透传；qwen3 走 CPU；`/v1/models` 合并 qwen4 | PASS |
| 08 | `/hub/status` stats 记录 qwen4_ok/fallback/ollama/gate_denied | PASS |
| 09 | CPU 槽等待超时（持槽时第二路 0.4s 超时返回 None） | PASS |

旧 gpuslot `_selftest.py`（隔离 `GPUSLOT_HOME` 临时目录）也通过：waiter 3s 超时 rc=3、holder rc=0、after rc=0。

## 4. 现网部署与验证（2026-12-24 06:57:30）

- 新 hub 通过极短切换上线（停旧 pid 60624 → 启新 pid 34336，约 0.3s）；**未重启** Ollama(11435)、Qwen4(8118)、ComfyUI、sd-batch、prompt_batch、OpenCode、Cherry。
- 现网 `/hub/status`：`gating.enabled=true`，home=`<WORKSPACE>\agentworkplace3\gpuslot`。
- 现网真实请求验证：`POST /api/generate qwen4-sc117` 在出图占卡（free≈1.3GB<6500）时：`qwen4_gate_denied=1` → 1.3s 降级 `qwen3:14b`；`gpuslot.log` 记录 `cpu_acquire/cpu_release modelhub:ollama-cpu`，无残留租约。
- 看板 8813 已重启并显示 `cpu_current/cpu_waiters` 与 8 条 `model_paths`。

## 5. 备份与回退

- 备份：`gpuslot.py.bak-20261224-modelpaths`、`registry.json.bak-20261224-modelpaths`、`dashboard.py.bak-20261224-modelpaths`、`modelhub/hub.py.bak-20261224-modelpaths`、`opencode.jsonc.bak-20261224-modelhub-route`。
- 回退：hub 用备份 hub.py 覆盖并重启 hub（原行为：无 gating）；gpuslot 用备份覆盖；registry/dashboard/opencode 同理恢复；删 `modelhub/hub_config.json` 亦可用默认关闭 gating（默认 enabled 按 config，回退建议直接恢复备份）。
