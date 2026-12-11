"""
基于 Pipecat 框架的 macOS 单端透明同传程序。

架构说明：
  在一个进程内并行运行两条完全独立的 Pipecat 流水线（两个 PipelineWorker 共享一个 WorkerRunner）：
  1. 下行流水线（听对方）：BlackHole 2ch -> SileroVAD -> STT -> LLM(只做翻译) -> TTS -> 你的耳机
  2. 上行流水线（我说给对方）：你的麦克风 -> SileroVAD -> STT -> LLM(只做翻译) -> TTS -> BlackHole 16ch

为什么用两条独立流水线：
  - 上下行各自维护独立的对话上下文和打断策略，不会因为对方说话而打断你的翻译；
  - 以后想把其中任意一环（比如 STT 或 TTS）换成本地开源模型，只需改对应的 Service 一行代码。

环境变量（见 .env.example）：
  OPENAI_API_KEY        必填
  OPENAI_BASE_URL       可选，OpenAI 兼容的 HTTP 地址，同时作用于 STT / LLM / HTTP 模式 TTS
  OPENAI_TTS_WS_URL     可选，实时 TTS 的 WebSocket 地址（仅 TTS_MODE=realtime）
  MY_LANG / PEER_LANG   语言代码，如 zh / en / ja
  STT_MODEL             默认 gpt-4o-mini-transcribe
  LLM_MODEL             默认 gpt-4o-mini
  TTS_MODE              http（默认）或 realtime
  TTS_MODEL             http 模式默认 gpt-4o-mini-tts；realtime 模式默认 gpt-realtime-2.1-mini
  TTS_VOICE             默认 alloy
  CALL_IN_NAME          默认 BlackHole 2ch
  CALL_OUT_NAME         默认 BlackHole 16ch
  MY_IN_NAME            你的物理麦克风（系统默认输入是 BlackHole 时必须显式指定）
  MY_OUT_NAME           你的耳机（系统默认输出是 BlackHole 时必须显式指定）
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Optional

import pyaudio
from dotenv import load_dotenv
from loguru import logger

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import (
    Frame,
    LLMFullResponseEndFrame,
    TextFrame,
    TranscriptionFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker, ProcessorUnusablePolicy
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.services.openai.stt import OpenAISTTService
from pipecat.services.openai.tts import OpenAITTSService, OpenAIRealtimeTTSService
from pipecat.transcriptions.language import Language
from pipecat.transports.local.audio import LocalAudioTransport, LocalAudioTransportParams
from pipecat.turns.user_start import TranscriptionUserTurnStartStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.workers.runner import WorkerRunner

load_dotenv(override=True)

LANG_NAMES = {
    "zh": "简体中文",
    "en": "English",
    "ja": "日本語",
}

# 环境变量里的语言代码 -> pipecat 的 Language 枚举
LANG_ENUM = {
    "zh": Language.ZH,
    "en": Language.EN,
    "ja": Language.JA,
}


def resolve_language(code: str) -> Language:
    """把 .env 里的语言代码转成 pipecat 的 Language，未知代码直接报错而不是猜。"""
    lang = LANG_ENUM.get(code.lower())
    if lang is None:
        try:
            lang = Language(code)
        except ValueError as e:
            raise SystemExit(
                f"不支持的语言代码 '{code}'，请在 .env 里使用 zh / en / ja 之一。"
            ) from e
    return lang


def find_device_index(pa: pyaudio.PyAudio, keyword: Optional[str], kind: str) -> int:
    if not keyword:
        info = pa.get_default_input_device_info() if kind == "input" else pa.get_default_output_device_info()
        return int(info["index"])

    if keyword.isdigit():
        return int(keyword)

    needle = keyword.lower()
    for idx in range(pa.get_device_count()):
        info = pa.get_device_info_by_index(idx)
        ch_ok = info["maxInputChannels"] > 0 if kind == "input" else info["maxOutputChannels"] > 0
        if ch_ok and needle in info["name"].lower():
            return idx

    raise SystemExit(
        f"找不到匹配的{kind}设备 '{keyword}'，请先运行 python list_devices.py 查看可用设备。"
    )


class SubtitlePrinter(FrameProcessor):
    """在终端实时打印双语字幕。

    src=True 的实例放在 STT 之后，打印原文（TranscriptionFrame 只在上游）；
    src=False 的实例放在 LLM 之后，打印译文（TextFrame 由 LLM 往下游推）。
    """

    def __init__(self, tag: str, src: bool) -> None:
        super().__init__()
        self._tag = tag
        self._src = src
        self._line_open = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if self._src:
            if isinstance(frame, TranscriptionFrame) and frame.text.strip():
                print(f"\n[{self._tag} 原文] {frame.text.strip()}")
        else:
            if isinstance(frame, TextFrame) and not isinstance(frame, TranscriptionFrame) and frame.text:
                if not self._line_open:
                    print(f"\n[{self._tag} 译文] ", end="")
                    self._line_open = True
                sys.stdout.write(frame.text)
                sys.stdout.flush()
            elif isinstance(frame, LLMFullResponseEndFrame) and self._line_open:
                sys.stdout.write("\n")
                sys.stdout.flush()
                self._line_open = False
        await self.push_frame(frame, direction)


def build_tts(
    mode: str,
    model: str,
    voice: str,
    api_key: str,
    http_base_url: Optional[str],
    ws_base_url: Optional[str],
):
    if mode == "realtime":
        kwargs = {
            "api_key": api_key,
            "settings": OpenAIRealtimeTTSService.Settings(model=model, voice=voice),
        }
        if ws_base_url:
            kwargs["base_url"] = ws_base_url
        return OpenAIRealtimeTTSService(**kwargs)

    kwargs = {
        "api_key": api_key,
        "settings": OpenAITTSService.Settings(model=model, voice=voice),
    }
    if http_base_url:
        kwargs["base_url"] = http_base_url
    return OpenAITTSService(**kwargs)


def build_direction_worker(
    name: str,
    in_idx: int,
    out_idx: int,
    src_lang: str,
    dst_lang: str,
    api_key: str,
    base_url: Optional[str],
    stt_model: str,
    llm_model: str,
    tts_mode: str,
    tts_model: str,
    tts_voice: str,
    tts_ws_url: Optional[str],
) -> PipelineWorker:
    transport = LocalAudioTransport(
        LocalAudioTransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            input_device_index=in_idx,
            output_device_index=out_idx,
        )
    )

    stt_kwargs = {"api_key": api_key, "language": resolve_language(src_lang)}
    llm_kwargs = {"api_key": api_key}
    if base_url:
        stt_kwargs["base_url"] = base_url
        llm_kwargs["base_url"] = base_url

    stt = OpenAISTTService(
        **stt_kwargs,
        settings=OpenAISTTService.Settings(model=stt_model),
    )
    tts = build_tts(tts_mode, tts_model, tts_voice, api_key, base_url, tts_ws_url)

    src_name = LANG_NAMES.get(src_lang, src_lang)
    dst_name = LANG_NAMES.get(dst_lang, dst_lang)
    llm = OpenAILLMService(
        **llm_kwargs,
        settings=OpenAILLMService.Settings(
            model=llm_model,
            system_instruction=(
                f"You are a simultaneous interpreter. Translate everything from {src_name} into natural, "
                f"spoken {dst_name}. Output ONLY the translation. Never answer questions, never explain, "
                f"and never add greetings or extra words."
            ),
        ),
    )

    context = LLMContext()
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            user_turn_strategies=UserTurnStrategies(
                start=[TranscriptionUserTurnStartStrategy(enable_interruptions=False)],
            ),
            vad_analyzer=SileroVADAnalyzer(),
        ),
    )

    src_subtitles = SubtitlePrinter(name, src=True)
    dst_subtitles = SubtitlePrinter(name, src=False)

    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            src_subtitles,
            user_aggregator,
            llm,
            dst_subtitles,
            tts,
            transport.output(),
            assistant_aggregator,
        ]
    )

    return PipelineWorker(
        pipeline,
        params=PipelineParams(
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
        processor_unusable_policy=ProcessorUnusablePolicy.END,
    )


def main() -> None:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        logger.error("缺少 OPENAI_API_KEY，请在 .env 中配置")
        sys.exit(1)

    base_url = os.getenv("OPENAI_BASE_URL", "").strip() or None
    tts_ws_url = os.getenv("OPENAI_TTS_WS_URL", "").strip() or None
    my_lang = os.getenv("MY_LANG", "zh").strip()
    peer_lang = os.getenv("PEER_LANG", "en").strip()

    stt_model = os.getenv("STT_MODEL", "gpt-4o-mini-transcribe").strip()
    llm_model = os.getenv("LLM_MODEL", "gpt-4o-mini").strip()
    tts_mode = os.getenv("TTS_MODE", "http").strip().lower()
    tts_model = os.getenv("TTS_MODEL", "").strip()
    if not tts_model:
        tts_model = "gpt-realtime-2.1-mini" if tts_mode == "realtime" else "gpt-4o-mini-tts"
    tts_voice = os.getenv("TTS_VOICE", "alloy").strip()

    pa = pyaudio.PyAudio()
    try:
        call_in = find_device_index(pa, os.getenv("CALL_IN_NAME", "BlackHole 2ch"), "input")
        call_out = find_device_index(pa, os.getenv("CALL_OUT_NAME", "BlackHole 16ch"), "output")
        my_in = find_device_index(pa, os.getenv("MY_IN_NAME") or None, "input")
        my_out = find_device_index(pa, os.getenv("MY_OUT_NAME") or None, "output")

        name_of = lambda idx: str(pa.get_device_info_by_index(idx)["name"])

        # 防自激：本程序的麦克风不能是 BlackHole（否则会把自己的译文再翻译一遍），
        # 输出也不能是 BlackHole（否则译文会直接回灌给通话软件而不是进你耳朵）。
        if "blackhole" in name_of(my_in).lower():
            raise SystemExit(
                f"MY_IN_NAME 解析到了虚拟声卡 [{my_in}] {name_of(my_in)}，会造成回声循环。\n"
                "请在 .env 里把 MY_IN_NAME 设为你的物理麦克风名称（用 python list_devices.py 查看）。"
            )
        if "blackhole" in name_of(my_out).lower():
            raise SystemExit(
                f"MY_OUT_NAME 解析到了虚拟声卡 [{my_out}] {name_of(my_out)}。\n"
                "请在 .env 里把 MY_OUT_NAME 设为你的耳机名称（用 python list_devices.py 查看）。"
            )

        print("=== Pipecat 单端声卡路由 ===")
        print(f"  下行（听对方）: [{call_in}] {name_of(call_in)} -> [{my_out}] {name_of(my_out)}")
        print(f"  上行（我说给对方）: [{my_in}] {name_of(my_in)} -> [{call_out}] {name_of(call_out)}")
        print(f"  模型: STT={stt_model}  LLM={llm_model}  TTS={tts_mode}/{tts_model}")
    finally:
        pa.terminate()

    downlink_worker = build_direction_worker(
        name=f"对方({peer_lang}->{my_lang})",
        in_idx=call_in,
        out_idx=my_out,
        src_lang=peer_lang,
        dst_lang=my_lang,
        api_key=api_key,
        base_url=base_url,
        stt_model=stt_model,
        llm_model=llm_model,
        tts_mode=tts_mode,
        tts_model=tts_model,
        tts_voice=tts_voice,
        tts_ws_url=tts_ws_url,
    )
    uplink_worker = build_direction_worker(
        name=f"我方({my_lang}->{peer_lang})",
        in_idx=my_in,
        out_idx=call_out,
        src_lang=my_lang,
        dst_lang=peer_lang,
        api_key=api_key,
        base_url=base_url,
        stt_model=stt_model,
        llm_model=llm_model,
        tts_mode=tts_mode,
        tts_model=tts_model,
        tts_voice=tts_voice,
        tts_ws_url=tts_ws_url,
    )

    async def run() -> None:
        runner = WorkerRunner(handle_sigint=True)
        await runner.add_workers(downlink_worker, uplink_worker)
        print("\nPipecat 双向同传已启动，请戴好耳机在微信 / Zoom 中通话（按 Ctrl+C 停止）。\n")
        await runner.run()

    asyncio.run(run())


if __name__ == "__main__":
    main()