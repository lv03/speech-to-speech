from dataclasses import dataclass, field
from typing import Optional

from speech_to_speech.arguments_classes._fields import option


@dataclass
class LocalAudioArguments:
    verbose: bool = option(False, "Show backend transcripts, routine logs, tool details, and Realtime events.")
    local_audio_tool_module: Optional[str] = field(
        default=None,
        metadata={
            "help": "Importable module defining TOOLS and async execute_tool(name, arguments).",
            "aliases": ["--tool-module"],
        },
    )
    local_audio_input_device: Optional[int] = option(
        None, "Optional sounddevice input device index used by the local command."
    )
    local_audio_output_device: Optional[int] = option(
        None, "Optional sounddevice output device index used by the local command."
    )
    local_audio_chunk_size: int = option(
        1024, "Microphone and speaker callback block size in samples. Default is 1024."
    )
    local_audio_playback_buffer_ms: Optional[float] = field(
        default=None,
        metadata={
            "help": (
                "Audio to buffer before local playback starts, in milliseconds. "
                "Defaults to 196 for OpenAI-compatible TTS and 0 otherwise."
            ),
            "aliases": ["--playback-buffer-ms"],
        },
    )
    local_audio_block_mic_during_playback: bool = option(
        False, "Pause local microphone capture while audio is playing. Disabled by default so barge-in works."
    )
    local_audio_memory_backend: Optional[str] = field(
        default=None,
        metadata={
            "help": (
                "Optional long-term memory backend for the local command: off or voicemem. "
                "Unset falls back to S2S_MEMORY_BACKEND, so a parent process can enable it without argv."
            ),
            "choices": ("off", "voicemem"),
            "aliases": ["--memory-backend"],
        },
    )
    local_audio_memory_sidecar_python: Optional[str] = field(
        default=None,
        metadata={
            "help": "Interpreter that has voicemem installed (its own venv, never this runtime).",
            "aliases": ["--memory-sidecar-python"],
        },
    )
    local_audio_memory_sidecar_script: Optional[str] = field(
        default=None,
        metadata={
            "help": "Path to the memory sidecar JSONL entry point.",
            "aliases": ["--memory-sidecar-script"],
        },
    )
    local_audio_memory_root: Optional[str] = field(
        default=None,
        metadata={
            "help": "App-private directory for the memory store.",
            "aliases": ["--memory-root"],
        },
    )
    local_audio_memory_extraction_base_url: Optional[str] = field(
        default=None,
        metadata={
            "help": (
                "OpenAI-compatible endpoint used for memory fact extraction. Required when memory "
                "is enabled; point it at a local server to keep extraction on-device."
            ),
            "aliases": ["--memory-extraction-base-url"],
        },
    )
    local_audio_memory_extraction_model: Optional[str] = field(
        default=None,
        metadata={
            "help": "Chat model used for memory fact extraction (default: voicemem's own default).",
            "aliases": ["--memory-extraction-model"],
        },
    )
    local_audio_memory_max_chars: int = field(
        default=1200,
        metadata={
            "help": "Maximum characters of the memory block injected into a response.",
            "aliases": ["--memory-max-chars"],
        },
    )
    local_audio_vad_threshold: Optional[float] = option(
        None, "Session VAD threshold from 0 to 1 sent by the local client. Defaults to the server's --thresh."
    )
    local_audio_interrupt_response: bool = option(
        True,
        "Let user speech cancel the active response and clear queued local playback. When false, the "
        "microphone stays open and speech is still transcribed. Default is true.",
    )
    local_audio_echo_cancellation: bool = field(
        default=False,
        metadata={
            "help": (
                "Remove speaker playback from the local microphone so voice barge-in works on speakers. "
                "Not needed with headphones or a headset."
            ),
            "aliases": ["--echo-cancellation"],
        },
    )
    local_audio_print_json: bool = option(
        False, "Print raw Realtime events received by the packaged local audio client."
    )
