from dataclasses import dataclass

from speech_to_speech.arguments_classes._fields import option


@dataclass
class ChibiTTSZhHandlerArguments:
    chibi_tts_zh_root: str | None = option(
        None,
        "Path to the local chibi-tts-zh checkout containing checkpoints/ggg-v9/model and "
        "datasets/ggg-v9/yomi. Defaults to CHIBI_TTS_ZH_ROOT, or the current directory when it is a checkout.",
    )
    chibi_tts_zh_device: str = option(
        "cpu",
        "Torch device for the chibi-tts-zh student: 'auto', 'cuda', 'mps', or 'cpu'. Default is 'cpu'.",
    )
    chibi_tts_zh_speed: float = option(1.0, "Speech speed in the range 0.25 to 4. Default is 1.0.")
    chibi_tts_zh_pitch_shift: float = option(0.0, "Global pitch shift in semitones. Default is 0.0.")
    chibi_tts_zh_pitch_range: float = option(
        1.0, "Pitch movement multiplier from 0 to 3; 1 keeps the model contour. Default is 1.0."
    )
    chibi_tts_zh_seed: int = option(0, "Random seed for synthesis. Default is 0.")
    chibi_tts_zh_blocksize: int = option(512, "Audio chunk size in samples for pipeline output. Default is 512.")
    chibi_tts_zh_prosody_mode: str = option(
        "native",
        "Optional Yomi prosody mode: native, duration, duration_pitch, or yomi. Default is native.",
    )
    chibi_tts_zh_style: str = option(
        "默认",
        "Optional Yomi delivery style: 默认, 疑问, 撒娇, 惊喜, or 安慰. Default is 默认.",
    )
    chibi_tts_zh_prosody_strength: float = option(
        0.3, "Strength of optional Yomi prosody guidance from 0 to 1. Default is 0.3."
    )
