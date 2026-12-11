# Mac 单端同传（Pipecat 框架版）

用 Pipecat 把“声卡采集 → 静音检测 → 语音识别 → 翻译 → 语音合成 → 播出”串成两条互不干扰的流水线：

- **下行（听对方）**：通话软件把对方声音送到 `BlackHole 2ch` → 程序识别、翻译、合成 → 从你的耳机播出
- **上行（我说给对方）**：你的麦克风 → 程序识别、翻译、合成 → 写入 `BlackHole 16ch` → 通话软件把它当麦克风

两条链各自维护对话上下文和打断策略，不会互相打断。

> 说明：你不需要听对方原声，所以耳机里只会听到翻译后的声音。系统输出可以直接设为 `BlackHole 2ch`，**不需要**建多输出设备。

## 当前这台机器的实测状态（2026-12-11）

- 系统自带 `/usr/bin/python3` 是 3.9.6，**不能用**（Pipecat 1.18 需要 ≥3.11）。本机已有 `~/.local/bin/python3.11`（uv 装的 3.11.15），下面所有命令都用它建虚拟环境。
- `portaudio` / `blackhole-2ch` / `blackhole-16ch` **还没装**：`brew list` 里没有，系统音频设备里也没有 BlackHole。
- 当前默认输入/输出是蓝牙耳机 Bose Mini II。同传建议用**有线耳机**（延迟低）；蓝牙只能应急，延迟会叠加到翻译滞后上。
- 物理麦克风 `MacBook Pro麦克风` 可用；若用耳机自带麦，`.env` 里的 `MY_IN_NAME` 改成耳机名。

## 1. 系统依赖（只需做一次，需要你本人跑，会弹密码）

```bash
brew install portaudio blackhole-2ch blackhole-16ch
```

装完后重启电脑，或执行 `sudo killall coreaudiod` 让系统识别虚拟声卡。

## 2. Python 环境

需要 Python ≥ 3.11。本机已有 3.11.15：

```bash
cd ~/Desktop/mac-pipecat-interpreter
~/.local/bin/python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

> 注意：不要用系统的 `/usr/bin/python3`（3.9.6）建环境，pip 会直接拒绝 Pipecat 1.18。

## 3. 配置

先看声卡（装好 BlackHole 后）：

```bash
python list_devices.py
```

`.env` 已按你给的 key 配好（权限 600）。免费层 key 实测只有 7 个模型可用，已在 `.env` 里指定：

```
STT_MODEL=gpt-4o-mini-transcribe
LLM_MODEL=gpt-4o-mini
TTS_MODE=http
TTS_MODEL=gpt-4o-mini-tts
```

这个 key 目前**没有余额**（调用返回 `insufficient_quota`），充值或换 key 后先跑自检：

```bash
python selftest.py
```

四项（连接 / LLM / TTS / STT 回环）全过再启动同传。

## 4. 通话软件设置（不需要听原声的简化路由）

- **Zoom / Teams**：软件内直接选——扬声器 `BlackHole 2ch`，麦克风 `BlackHole 16ch`。
- **微信 Mac 版**（跟随系统默认，没有按 App 选设备的选项）：
  - 系统**输出**设为 `BlackHole 2ch`（通话声音进程序，你在耳机里听译文）
  - 系统**输入**设为 `BlackHole 16ch`（通话软件从这里取你翻译后的声音）

`.env` 里物理设备建议显式写死，避免系统默认切换后串话：

```
MY_IN_NAME=MacBook Pro 麦克风
MY_OUT_NAME=你的耳机名
```

程序对这点有硬保护：如果 `MY_IN_NAME` / `MY_OUT_NAME` 解析到 BlackHole 会直接报错退出，防止把自己的译文再翻译一遍（回声循环）。

## 5. 启动

```bash
python bot.py
```

终端会同时打印双方原文和译文。按 `Ctrl+C` 停止。

## 常见问题

- **中文上行识别成英文乱码**：旧版没给 STT 传语言（默认 EN），已修复——现在按 `MY_LANG` / `PEER_LANG` 分别传给上下行。
- **只打印原文没有译文**：旧版字幕组件放在 LLM 之前，物理上看不到译文；已修复为两个组件分别打印原文和译文。
- **想换本地模型**：改 `.env` 的 `OPENAI_BASE_URL` 可切 STT 和 LLM（HTTP 模式 TTS 也会跟随）；实时模式 TTS 是 WebSocket，要用 `OPENAI_TTS_WS_URL` 单独指。
- **免费层没有实时 TTS**：默认走 HTTP 普通 TTS（`gpt-4o-mini-tts`），有 `gpt-realtime-*` 权限后把 `TTS_MODE` 改成 `realtime` 即可，延迟会低很多。
