from dataclasses import dataclass

from speech_to_speech.arguments_classes._fields import option


@dataclass
class TinyASRSTTHandlerArguments:
    tinyasr_model_dir: str | None = option(
        None,
        "Directory containing tinyasr models. Without explicit file paths, the handler looks for "
        "<language>.tzf(.gz) and silero_vad.onnx(.gz). Defaults to TINYASR_MODEL_DIR or "
        "~/.cache/speech-to-speech/tinyasr/models.",
    )
    tinyasr_asr_model: str | None = option(
        None,
        "Path to a tinyasr recognizer (.tzf or .tzf.gz). Overrides tinyasr_model_dir. "
        "Default resolves <language>.tzf(.gz) from the model directory.",
    )
    tinyasr_vad_model: str | None = option(
        None,
        "Path to tinyasr's Silero VAD ONNX model (.onnx or .onnx.gz). Overrides tinyasr_model_dir. "
        "Default resolves silero_vad.onnx(.gz) from the model directory.",
    )
    tinyasr_para_model: str | None = option(
        None,
        "Optional tinypar paragraph/line-break model (.tpar or .tpar.gz). "
        "Usually unnecessary for short speech-to-speech turns.",
    )
    tinyasr_language: str = option(
        "zh",
        "The single language code recognized by the selected tinyasr model, such as zh, en, or ja. "
        "tinyasr does not auto-detect language; choose a model file that supports this language.",
    )
    tinyasr_beam: int = option(4, "Beam width for tinyasr's full-context pass. 1 is greedy and fastest. Default is 4.")
    tinyasr_threads: int = option(
        4,
        "Number of CPU threads tinyasr may use. 0 or 1 runs only on the calling thread. Default is 4.",
    )
    tinyasr_library_path: str | None = option(
        None,
        "Path to the compiled libtinyasr shared library. Defaults to TINYASR_LIBRARY or "
        "~/.cache/speech-to-speech/tinyasr/native/libtinyasr.{dylib,so}.",
    )
