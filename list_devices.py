"""用 PyAudio 列出当前 Mac 所有音频设备编号，供 Pipecat LocalAudioTransport 使用。"""

import pyaudio


def main() -> None:
    pa = pyaudio.PyAudio()
    try:
        default_in = pa.get_default_input_device_info()["index"]
    except IOError:
        default_in = -1
    try:
        default_out = pa.get_default_output_device_info()["index"]
    except IOError:
        default_out = -1

    print("\n=== 当前 Mac 可用音频设备（PyAudio 编号） ===")
    bh2 = None
    bh16 = None

    for idx in range(pa.get_device_count()):
        info = pa.get_device_info_by_index(idx)
        in_ch = info["maxInputChannels"]
        out_ch = info["maxOutputChannels"]
        tags = []
        if idx == default_in:
            tags.append("默认输入")
        if idx == default_out:
            tags.append("默认输出")
        tag_str = f" [{' / '.join(tags)}]" if tags else ""
        print(f"  [{idx:2d}] {info['name']}  (输入:{in_ch}ch, 输出:{out_ch}ch){tag_str}")

        name_lower = info["name"].lower()
        if "blackhole 2ch" in name_lower and in_ch > 0:
            bh2 = idx
        if "blackhole 16ch" in name_lower and out_ch > 0:
            bh16 = idx

    pa.terminate()

    print("\n=== 检测结果 ===")
    if bh2 is not None and bh16 is not None:
        print(f"已检测到 BlackHole 2ch (输入 #{bh2}) 与 BlackHole 16ch (输出 #{bh16})。")
        print("下一步：配置好 .env 文件里的 OPENAI_API_KEY 后，直接运行：\n  python bot.py")
    else:
        print("未同时检测到 BlackHole 2ch 和 BlackHole 16ch，请先运行：")
        print("  brew install portaudio blackhole-2ch blackhole-16ch")
        print("安装完成后重启电脑（或执行 sudo killall coreaudiod）再重试。")


if __name__ == "__main__":
    main()
