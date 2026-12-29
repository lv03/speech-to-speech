# STT Summary

This document summarizes the Speech-to-Text (STT) implementations in the `STT/` folder, including language support, language abbreviations, and usage in `s2s_pipeline.py`.

The default recognizer is Parakeet TDT, through MLX Audio on Apple Silicon and nano-parakeet elsewhere. To try another one, change only `--stt`; the other stages keep their local defaults:

```bash
speech-to-speech local --stt whisper --language auto --stt_device cuda
```

`--stt openai`, `openai-realtime`, and `vllm-realtime` send audio to a separate server or provider; see the [STT endpoint guide](../../../docs/openai-compatible-stt.md).

## Available STT Modes (`--stt`)

- `whisper` → `STT/whisper_stt_handler.py`
- `whisper-mlx` → `STT/lightning_whisper_mlx_handler.py`
- `mlx-audio-whisper` → `STT/mlx_audio_whisper_handler.py`
- `faster-whisper` → `STT/faster_whisper_handler.py`
- `parakeet-tdt` → `STT/parakeet_tdt_handler.py`
- `parakeet-unified` → `STT/nemo_asr_handler.py`
- `nemotron-streaming` → `STT/nemo_asr_handler.py`
- `orukeet` → `STT/nemo_asr_handler.py`
- `paraformer` → `STT/paraformer_handler.py`
- `fun-asr-nano` → `STT/fun_asr_nano_handler.py`
- `qwen3-asr` → `STT/qwen3_asr_handler.py`
- `tinyasr` → `STT/tinyasr_handler.py`
- `openai` → `STT/openai_compatible_handler.py`

## Language Support by Handler

### 1) Whisper (`--stt whisper`)

- Handler: `WhisperSTTHandler`
- Language input flag: `--language` (from shared Whisper args)
- Supports fixed language (e.g. `en`) or `auto`
- Internal supported language list:
  - `en`, `fr`, `es`, `zh`, `ja`, `ko`, `hi`, `de`, `pt`, `pl`, `it`, `nl`
- Behavior:
  - Detects language from token output
  - If detected language is outside the supported list, it falls back to the previous language

### 2) Lightning Whisper MLX (`--stt whisper-mlx`)

- Handler: `LightningWhisperSTTHandler`
- Uses same shared `--language` argument as Whisper
- Internal supported language list:
  - `en`, `fr`, `es`, `zh`, `ja`, `ko`, `hi`, `de`, `pt`, `pl`, `it`, `nl`
- Behavior:
  - If `--language auto`, model auto-detects each utterance
  - If detected language is unsupported, falls back to last supported language

### 3) MLX Audio Whisper (`--stt mlx-audio-whisper`)

- Handler: `MLXAudioWhisperSTTHandler`
- Model flag: `--mlx_audio_whisper_model_name`
- Language still comes from shared `--language` flag (wired in pipeline)
- Internal supported language list:
  - `en`, `fr`, `es`, `zh`, `ja`, `ko`, `hi`, `de`, `pt`, `pl`, `it`, `nl`
- Behavior:
  - Uses fixed language unless `--language auto`
  - Falls back to last known supported language when needed

### 4) Faster-Whisper (`--stt faster-whisper`)

- Handler: `FasterWhisperSTTHandler`
- Language flag: `--faster_whisper_stt_gen_language`
- Default language: `en`
- Note:
  - This handler passes generation kwargs directly to `faster_whisper.WhisperModel.transcribe(...)`
  - Effective language coverage depends on selected Faster-Whisper/OpenAI Whisper model

### 5) Parakeet TDT (`--stt parakeet-tdt`)

- Handler: `ParakeetTDTSTTHandler`
- Language option: `--parakeet_tdt_language` (accepted for compatibility; ignored by the decoder)
- Both decoders choose the transcription language automatically. The reported language is inferred from
  the resulting text when possible; otherwise it is unknown.
- Declared supported language list (25 European languages):
  - `en`, `de`, `fr`, `es`, `it`, `pt`, `nl`, `pl`, `ru`, `uk`, `cs`, `sk`, `hu`, `ro`, `bg`, `hr`, `sl`, `sr`, `da`, `no`, `sv`, `fi`, `et`, `lv`, `lt`
- Backend behavior:
  - On macOS/MPS: MLX (`mlx-community/parakeet-tdt-0.6b-v3`)
  - On CUDA/CPU: nano-parakeet (`nvidia/parakeet-tdt-0.6b-v3`)

### 6) Paraformer (`--stt paraformer`)

- Handler: `ParaformerSTTHandler`
- Model flag: `--paraformer_stt_model_name`
- Default model: `paraformer-zh`
- No dedicated language flag in current args class
- Practical support:
  - Depends on selected FunASR model checkpoint
  - Default setup is Chinese-oriented (`zh`)
- **Exact model (don't confuse with plain Paraformer-large)**
  - The handler does not pass `hub`, so it defaults to ModelScope, where
    `paraformer-zh` resolves to `iic/speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch`
    — **SEACO-Paraformer-large** (`model: SeacoParaformer`), 220M params, 8404 vocab, 60k hours.
  - SEACO adds a semantic bias encoder for hotword customization and emits
    **per-character-spaced Chinese** (`"皮 酒 病"`) — which is why the handler has
    `_space_each()` hotword normalization and joins the output with `.replace(" ", "")`.
  - Alias map:
    - `paraformer` (no `-zh`) → plain `Paraformer-large` (220M, no char-spacing, no semantic bias)
    - `paraformer-zh` → **SEACO-Paraformer-large** (this repo's default)
  - **Hub pitfall**: the same `paraformer-zh` resolves to `funasr/paraformer-zh` (plain
    Paraformer, no char-spacing) on HuggingFace. Switching to `hub="hf"` (or passing
    `funasr/paraformer-zh` directly) would change the model and break the hotword
    spacing normalization.

### 7) Fun-ASR-Nano (`--stt fun-asr-nano`)

- Handler: `FunASRNanoSTTHandler`
- Model flag: `--fun_asr_nano_stt_model_name`
- Default model: `FunAudioLLM/Fun-ASR-Nano-2512` (HuggingFace)
- Device flag: `--fun_asr_nano_stt_device` (`cuda`, `mps`, or `cpu`)
- Hub flag: `--fun_asr_nano_stt_hub` (`hf` or `ms`)
- Language flag: `--fun_asr_nano_stt_gen_language` (e.g. `中文`, `en`, `auto`)
- Hotwords: `--fun_asr_nano_stt_gen_hotword` (space-separated) or
  `--fun_asr_nano_stt_gen_hotword_file` (one term per line)
- Practical support:
  - LLM-based ASR (~0.8B): zh/en/ja plus 7 Chinese dialect groups and 26 accents
  - 31-language coverage requires the separate `FunAudioLLM/Fun-ASR-MLT-Nano-2512` checkpoint
  - Requires `funasr>=1.4.0` (installed via `pip install speech-to-speech[paraformer]`)
  - GPU recommended; the PyTorch CPU path runs ~3.6x realtime
  - No reliable character-level timestamps (upstream issue #106)

### 7) Qwen3-ASR (`--stt qwen3-asr`)

- Handler: `Qwen3ASRSTTHandler`
- Model flag: `--qwen3_asr_model_name` (default `Qwen/Qwen3-ASR-0.6B-hf`; `Qwen/Qwen3-ASR-1.7B-hf` is more accurate)
- Revision flag: `--qwen3_asr_revision` (Hub branch, tag, or commit). Pin a full commit hash to load the same processor and weights in repeat runs.
- Language flag: `--qwen3_asr_language` (ISO code or name, default `auto`)
- Context flag: `--qwen3_asr_prompt` (optional hotwords or domain context)
- The default checkpoint supports 30 languages. Fine-tunes may support a subset.
  - `ar`, `yue`, `zh`, `cs`, `da`, `nl`, `en`, `fil`, `fi`, `fr`, `de`, `el`, `hi`, `hu`, `id`, `it`, `ja`, `ko`, `mk`, `ms`, `fa`, `pl`, `pt`, `ro`, `ru`, `es`, `sv`, `th`, `tr`, `vi`
- Behavior:
  - With `auto`, the model identifies the language of each final turn and reports it with the `-auto` suffix
  - Progressive (partial) windows are short and fool the language ID, so they reuse the language of the last final turn
  - A forced language is passed on every request and reported as is
- The required Transformers version supports the prompt and explicit language forcing on all platforms.

### 8) OpenAI-compatible endpoint (`--stt openai`)

- Handler: `OpenAICompatibleSTTHandler`
- Endpoint: `POST /v1/audio/transcriptions`
- Upload: mono PCM16 WAV at 16 kHz
- Supports JSON (`{"text": "..."}`) and plain-text responses
- Keeps one active progressive request and the latest pending window per pipeline;
  final requests proceed independently, with cancellation and session-safe delivery
- Bounds pending finals to eight per pipeline; overflow produces a typed failure
  without uploading audio, and accepted finals retain their order
- Endpoint capacity and provider quotas remain the inference service/proxy's responsibility
- See [`docs/openai-compatible-stt.md`](../../../docs/openai-compatible-stt.md)

### 9) Parakeet Unified (`--stt parakeet-unified`)

- Handler: `NemoASRSTTHandler`
- Install: `pip install "speech-to-speech[nemo]"`
- Model flag: `--parakeet_unified_model_name`
- Default model: `nvidia/parakeet-unified-en-0.6b`
- Language flag: `--parakeet_unified_language` (default `en`)
- Device flag: `--parakeet_unified_device` (default `auto`)
- The pipeline transcribes each VAD utterance with NeMo `ASRModel.transcribe` (offline API)

### 10) Nemotron Streaming (`--stt nemotron-streaming`)

- Handler: `NemoASRSTTHandler`
- Install: `pip install "speech-to-speech[nemo]"`
- Model flag: `--nemotron_streaming_model_name`
- Default model: `nvidia/nemotron-speech-streaming-en-0.6b`
- Override: `nvidia/nemotron-3.5-asr-streaming-0.6b` for multilingual
- Override: [`mehdi-hf/nemotron-asr-streaming-farsi`](https://huggingface.co/mehdi-hf/nemotron-asr-streaming-farsi) for Persian, with NeMo Speech 3.0 or newer and Python 3.11 or newer
- Language flag: `--nemotron_streaming_language` (default `en`). Fallback if the model does not emit a tag. The English-only checkpoint always reports this value. Nemotron 3.5 detects language per utterance (`target_lang=auto`), strips `<xx-XX>` from the text, and reports the detected code on the final transcription.
- Device flag: `--nemotron_streaming_device` (default `auto`)
- The English and multilingual checkpoints use NeMo `ASRModel.transcribe`. The Persian checkpoint uses cache-aware inference with the trained `fa-IR` prompt and always reports `fa`.

### 11) Orukeet (`--stt orukeet`)

- Handler: `NemoASRSTTHandler`
- Install: `pip install "speech-to-speech[nemo]"`
- Model flag: `--orukeet_model_name`
- Default model: `oruk/orukeet`
- Checkpoint flags: `--orukeet_checkpoint_filename` (default `orukeet-v0.1.0.nemo`), `--orukeet_checkpoint_revision`
- Language flag: `--orukeet_language` (default `auto`). Fallback until text language detection returns a code, then the last detected code.
- Device flag: `--orukeet_device` (default `auto`)
- The pipeline downloads the NeMo file, loads it with `ASRModel.restore_from`, and transcribes each VAD utterance with `ASRModel.transcribe` (offline API)

## Language Abbreviations (ISO-style codes seen in STT handlers)

| Code | Language |
|---|---|
| `en` | English |
| `fr` | French |
| `es` | Spanish |
| `zh` | Chinese |
| `ja` | Japanese |
| `ko` | Korean |
| `hi` | Hindi |
| `de` | German |
| `pt` | Portuguese |
| `pl` | Polish |
| `it` | Italian |
| `nl` | Dutch |
| `ru` | Russian |
| `uk` | Ukrainian |
| `cs` | Czech |
| `sk` | Slovak |
| `hu` | Hungarian |
| `ro` | Romanian |
| `bg` | Bulgarian |
| `hr` | Croatian |
| `sl` | Slovenian |
| `sr` | Serbian |
| `da` | Danish |
| `no` | Norwegian |
| `sv` | Swedish |
| `fi` | Finnish |
| `et` | Estonian |
| `lv` | Latvian |
| `lt` | Lithuanian |
| `auto` | Per-utterance automatic language detection |

## Usage Examples

### Whisper (Transformers)

```bash
speech-to-speech serve --stt whisper --language en
speech-to-speech serve --stt whisper --language auto
```

### Whisper MLX (LightningWhisperMLX)

```bash
speech-to-speech serve --stt whisper-mlx --language auto --device mps
```

### MLX Audio Whisper

```bash
speech-to-speech serve --stt mlx-audio-whisper \
  --mlx_audio_whisper_model_name mlx-community/whisper-large-v3-turbo \
  --language auto
```

### Faster-Whisper

```bash
speech-to-speech serve --stt faster-whisper \
  --faster_whisper_stt_model_name large-v3 \
  --faster_whisper_stt_gen_language en
```

### Parakeet TDT

```bash
speech-to-speech serve --stt parakeet-tdt --parakeet_tdt_device auto
```

With live transcription (MLX or CUDA/nano-parakeet backend):

```bash
speech-to-speech serve --stt parakeet-tdt \
  --enable_live_transcription \
  --live_transcription_update_interval 0.25
```

### Paraformer

```bash
speech-to-speech serve --stt paraformer --paraformer_stt_model_name paraformer-zh
```

### Fun-ASR-Nano

```bash
speech-to-speech serve --stt fun-asr-nano \
  --fun_asr_nano_stt_device cuda \
  --fun_asr_nano_stt_gen_language 中文 \
  --fun_asr_nano_stt_gen_hotword "开放时间 脐腐病"
```

On Apple Silicon the macOS preset defaults the device to MPS:

```bash
speech-to-speech serve --stt fun-asr-nano --mac-optimal-settings
```

### Qwen3-ASR

```bash
speech-to-speech serve --stt qwen3-asr
speech-to-speech serve --stt qwen3-asr --qwen3_asr_language fr
speech-to-speech serve --stt qwen3-asr \
  --qwen3_asr_model_name Qwen/Qwen3-ASR-1.7B-hf \
  --qwen3_asr_prompt "Vocabulary: Quilter, apostle."
speech-to-speech serve --stt qwen3-asr \
  --qwen3_asr_model_name Qwen/Qwen3-ASR-1.7B-hf \
  --qwen3_asr_revision <commit-hash>
```

### TinyASR (`--stt tinyasr`)

TinyASR is an optional native Rust recognizer with small INT4 models. The
handler keeps the pipeline's Silero VAD + Smart Turn turn detection and sends
each completed VAD utterance through TinyASR's full-context file API. This is
an offline per-turn pass; live transcription windows are also transcribed as
partials when `--enable_live_transcription` is enabled.

Primary args prefix: `--tinyasr_*`

- `--tinyasr_language` is the single language in the selected model file. It
  defaults to `zh`; TinyASR does not auto-detect language.
- `--tinyasr_model_dir` defaults to `TINYASR_MODEL_DIR` or
  `~/.cache/speech-to-speech/tinyasr/models`. The handler resolves
  `<language>.tzf` (or `.tzf.gz`) and `silero_vad.onnx` (or `.onnx.gz`).
- `--tinyasr_asr_model`, `--tinyasr_vad_model`, and the optional
  `--tinyasr_para_model` override individual files. Gzipped assets are expanded
  once into the cache.
- `--tinyasr_beam` defaults to `4`; use `1` for greedy decoding.
- `--tinyasr_threads` defaults to `4`; `0` or `1` stays on the calling thread.
- `--tinyasr_library_path` or `TINYASR_LIBRARY` points at the compiled shared
  library. The default cache path is
  `~/.cache/speech-to-speech/tinyasr/native/libtinyasr.dylib` on macOS,
  `libtinyasr.so` on Linux, or `tinyasr.dll` on Windows.

Build the native library and download the model files for the default cache:

```bash
git clone https://github.com/dkaraush/tinyasr.git
cd tinyasr
# Add "cdylib" to [lib] crate-type in Cargo.toml, then:
cargo build --release --features c-api

mkdir -p ~/.cache/speech-to-speech/tinyasr/native ~/.cache/speech-to-speech/tinyasr/models
cp target/release/libtinyasr.dylib ~/.cache/speech-to-speech/tinyasr/native/
cd ~/.cache/speech-to-speech/tinyasr/models
curl -L -O https://huggingface.co/TelegramMessenger/TinyASR/resolve/main/models/zh.tzf.gz
curl -L -O https://huggingface.co/TelegramMessenger/TinyASR/resolve/main/models/silero_vad.onnx.gz
```

Use `.so` instead of `.dylib` on Linux and `.dll` on Windows. The handler
expands the `.gz` model files on first use.

```bash
speech-to-speech serve --stt tinyasr \
  --tinyasr_language zh \
  --tinyasr_threads 4
```

TinyASR is licensed GPL-3.0-or-later; review its
[license](https://github.com/dkaraush/tinyasr/blob/main/LICENSE) before
redistributing it with an application.

### Parakeet Unified

```bash
pip install "speech-to-speech[nemo]"
speech-to-speech serve --stt parakeet-unified
```

The pipeline transcribes VAD utterances with NeMo `ASRModel.transcribe` (offline API).

### Nemotron Streaming

```bash
pip install "speech-to-speech[nemo]"
speech-to-speech serve --stt nemotron-streaming
# Mixed-language sessions with the multilingual checkpoint:
speech-to-speech serve --stt nemotron-streaming \
  --nemotron_streaming_model_name nvidia/nemotron-3.5-asr-streaming-0.6b
# Persian speech:
speech-to-speech serve --stt nemotron-streaming \
  --nemotron_streaming_model_name mehdi-hf/nemotron-asr-streaming-farsi
```

The English-only checkpoint reports `--nemotron_streaming_language` on every
final transcription. Nemotron 3.5 detects the language of each utterance,
strips the `<xx-XX>` tag from the text, and reports that code for
`--enable_lang_prompt` and language-sensitive TTS.

The Persian checkpoint requires `pip install "nemo_toolkit[asr]>=3.0"` and
Python 3.11 or newer. It downloads the `.nemo` checkpoint and uses the trained
`fa-IR` prompt with 1.12 seconds of look-ahead. Each VAD window starts with fresh
encoder and decoder caches; the last chunk flushes the remaining output.
Progressive VAD windows produce partial transcripts, and final windows report
language code `fa`, regardless of `--nemotron_streaming_language`. These windows
are processed independently rather than sharing caches across VAD events.
Ordinary NeMo `transcribe()` is unsuitable for this checkpoint because its
dataloader can randomly select an untrained language prompt.

To run the real-checkpoint integration test from a source checkout, use a
Persian recording of at least one second:

```bash
FARSI_ASR_TEST_AUDIO=/path/to/persian.wav \
  python -m pytest tests/test_nemotron_farsi_integration.py -q
```

The test checks repeated final decoding, partial output, turn metadata, silence,
and session language reset. Set `FARSI_ASR_TEST_DEVICE=cuda` to test on a GPU,
`FARSI_ASR_TEST_MODEL=/path/to/model.nemo` to use a local checkpoint, or
`FARSI_ASR_TEST_EXPECTED_TEXT` to assert an exact transcript.

### Orukeet

```bash
pip install "speech-to-speech[nemo]"
speech-to-speech serve --stt orukeet
```

The pipeline downloads `orukeet-v0.1.0.nemo` from `oruk/orukeet`, loads it with
`ASRModel.restore_from`, and transcribes VAD utterances with NeMo
`ASRModel.transcribe` (offline API). Language codes come from text detection
on each final transcription.

## Speaker activity alongside STT

For setup and streaming speaker labels in live conversations, see the
[speaker-aware conversation guide](../../../examples/streaming-diarization/README.md).
In the conversation pipeline, VAD sends speech chunks to a background diarization
worker while STT handles the finalized audio. Long idle silence is not processed.
Enable `--diarization` in `serve` or `local` to carry speaker metadata
through STT into the LLM's conversation history. Mixed-speaker utterances are
explicitly marked as ambiguous; live word-level attribution is not inferred.
