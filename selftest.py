"""
不用开麦、不依赖 pipecat 的 API 自检脚本。

依次验证四件事，任何一步失败都会明确告诉你卡在哪：
  1. key 能连上 API，并列出可用模型
  2. LLM 能翻译一句英文
  3. TTS 能把一句中文合成成音频
  4. STT 能把第 3 步的音频转回文字（顺带验证语音识别链路）

用法：
    python selftest.py

退出码 0 表示四步全过，非 0 表示有失败项。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
import uuid

API = "https://api.openai.com/v1"


def load_env(path: str = ".env") -> dict[str, str]:
    env = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def get(path: str, key: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(API + path, headers={"Authorization": "Bearer " + key})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def post_json(path: str, key: str, payload: dict, timeout: int = 60) -> bytes:
    req = urllib.request.Request(
        API + path,
        data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def post_file(path: str, key: str, fields: dict[str, str], filename: str, data: bytes) -> bytes:
    boundary = "----si" + uuid.uuid4().hex
    body = bytearray()
    for k, v in fields.items():
        body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    body += (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"{filename}\"\r\nContent-Type: audio/mpeg\r\n\r\n"
    ).encode()
    body += data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        API + path,
        data=bytes(body),
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    with urllib.request.urlopen(req, timeout=90) as r:
        return r.read()


def explain(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        raw = e.read().decode("utf-8", "replace")
        try:
            err = json.loads(raw)["error"]
            return f"HTTP {e.code} {err.get('code') or err.get('type')}: {err.get('message')}"
        except Exception:
            return f"HTTP {e.code}: {raw[:300]}"
    return f"{type(e).__name__}: {e}"


def main() -> int:
    env = load_env()
    key = env.get("OPENAI_API_KEY", "").strip()
    if not key:
        print("FAIL  .env 里没有 OPENAI_API_KEY")
        return 2

    stt_model = env.get("STT_MODEL", "gpt-4o-mini-transcribe")
    llm_model = env.get("LLM_MODEL", "gpt-4o-mini")
    tts_model = env.get("TTS_MODEL", "gpt-4o-mini-tts")
    voice = env.get("TTS_VOICE", "alloy")
    my_lang = env.get("MY_LANG", "zh")
    peer_lang = env.get("PEER_LANG", "en")

    failures = 0

    # 1) 连通性 + 模型
    try:
        models = sorted(m["id"] for m in json.loads(get("/models", key))["data"])
        print(f"PASS  连接正常，可用模型 {len(models)} 个")
        for m in models:
            print(f"        {m}")
        for need in (stt_model, llm_model, tts_model):
            if need not in models:
                print(f"WARN  .env 指定的模型 {need} 不在列表里，后面调用可能失败")
    except Exception as e:
        print(f"FAIL  连接失败: {explain(e)}")
        return 1

    # 2) LLM 翻译
    try:
        body = post_json(
            "/chat/completions",
            key,
            {
                "model": llm_model,
                "messages": [
                    {
                        "role": "system",
                        "content": "You are a simultaneous interpreter. Output only the translation.",
                    },
                    {
                        "role": "user",
                        "content": "Can we move the meeting to Thursday afternoon?",
                    },
                ],
            },
        )
        text = json.loads(body)["choices"][0]["message"]["content"]
        print(f"PASS  LLM({llm_model}) 翻译: {text.strip()}")
    except Exception as e:
        print(f"FAIL  LLM 调用失败: {explain(e)}")
        failures += 1

    # 3) TTS
    sample_text = "会议可以改到周四下午吗？" if my_lang == "zh" else "Can we move the meeting?"
    audio = b""
    try:
        audio = post_json("/audio/speech", key, {"model": tts_model, "voice": voice, "input": sample_text})
        print(f"PASS  TTS({tts_model}) 合成 {len(audio)} 字节")
    except Exception as e:
        print(f"FAIL  TTS 调用失败: {explain(e)}")
        failures += 1

    # 4) STT（用第 3 步的音频回环）
    if audio:
        try:
            body = post_file(
                "/audio/transcriptions",
                key,
                {"model": stt_model, "language": peer_lang if my_lang == "en" else my_lang},
                "sample.mp3",
                audio,
            )
            text = json.loads(body).get("text", "")
            print(f"PASS  STT({stt_model}) 识别: {text.strip()}")
        except Exception as e:
            print(f"FAIL  STT 调用失败: {explain(e)}")
            failures += 1
    else:
        print("SKIP  STT 未测（上一步没有拿到音频）")

    print()
    if failures:
        print(f"有 {failures} 项失败，先把它们解决再启动 bot.py")
        return 1
    print("四项全部通过，可以启动 bot.py 了")
    return 0


if __name__ == "__main__":
    sys.exit(main())