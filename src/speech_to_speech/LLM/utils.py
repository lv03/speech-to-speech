import base64
import io
import logging
import re
import unicodedata
from collections.abc import Callable
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests  # type: ignore[import-untyped]
from PIL import Image

from speech_to_speech.language_codes import LANGUAGE_NAMES as WHISPER_LANGUAGE_TO_LLM_LANGUAGE

logger = logging.getLogger(__name__)

SMART_PUNCT_TRANSLATION = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
    }
)

SPEECHABLE_PATTERN = re.compile(
    r"[^\w\s.,!?;:'\"\-()\/\\@#%&*+=$€£¥₹₽¢\[\]{}<>~`^|…—–，。！？；：、｡؟،؛۔٪٫٬«»।॥\n\r\t]",
    flags=re.UNICODE,
)

MARKDOWN_HEADING_PATTERN = re.compile(r"^[ \t]{0,3}#{1,6}(?:[ \t]+|$)", flags=re.MULTILINE)
MARKDOWN_BULLET_PATTERN = re.compile(r"^[ \t]{0,3}[-*+][ \t]+", flags=re.MULTILINE)

# Protect complete code bodies while prose-only Markdown passes run. Fenced
# blocks are handled first so their backticks are not mistaken for inline code.
MARKDOWN_FENCED_CODE_PATTERN = re.compile(
    r"^[ \t]{0,3}`{3,}[^\r\n]*\r?\n(?P<body>.*?)(?:^[ \t]{0,3}`{3,}[ \t]*$)",
    flags=re.MULTILINE | re.DOTALL,
)
MARKDOWN_INLINE_CODE_PATTERN = re.compile(r"(?P<ticks>`{1,})(?P<body>[^\n]*?)(?P=ticks)")
MARKDOWN_FENCE_LINE_PATTERN = re.compile(
    r"^[ \t]{0,3}(?P<ticks>`{3,})(?P<rest>[^\r\n]*)$",
    flags=re.MULTILINE,
)

# Emphasis is removed only when the same delimiter run opens and closes it at
# conservative word boundaries. Intraword stars are preserved as operators.
# The body closes lazily so adjacent single-character spans ("*A* or *B*") match
# independently instead of merging into one span across the gap between them.
MARKDOWN_BOUNDARY_EMPHASIS_PATTERN = re.compile(
    r"(?<![\w*_])(?P<delimiter>\*{1,3}|_{1,2})(?![*_])"
    r"(?P<body>\S(?:[^\n]*?\S)??)(?P=delimiter)(?![\w*_])"
)


def _protect_markdown_code(text: str, *, keep_delimiters: bool) -> tuple[str, list[str]]:
    protected_code: list[str] = []

    def protect_code(match: re.Match[str]) -> str:
        token = f"\x00markdown-code-{len(protected_code)}\x00"
        protected_code.append(match.group(0) if keep_delimiters else match.group("body"))
        return token

    text = MARKDOWN_FENCED_CODE_PATTERN.sub(protect_code, text)
    text = MARKDOWN_INLINE_CODE_PATTERN.sub(protect_code, text)
    return text, protected_code


def _restore_markdown_code(text: str, protected_code: list[str]) -> str:
    for index, code_body in enumerate(protected_code):
        text = text.replace(f"\x00markdown-code-{index}\x00", code_body)
    return text


def _protect_matched_emphasis(text: str) -> tuple[str, list[str]]:
    protected_emphasis: list[str] = []

    def protect_emphasis(match: re.Match[str]) -> str:
        token = f"\x00markdown-emphasis-{len(protected_emphasis)}\x00"
        protected_emphasis.append(match.group(0))
        return token

    text = MARKDOWN_BOUNDARY_EMPHASIS_PATTERN.sub(protect_emphasis, text)
    return text, protected_emphasis


def _restore_matched_emphasis(text: str, protected_emphasis: list[str]) -> str:
    for index, emphasis in enumerate(protected_emphasis):
        text = text.replace(f"\x00markdown-emphasis-{index}\x00", emphasis)
    return text


def _has_unclosed_markdown_fence(text: str) -> bool:
    opening_ticks: int | None = None
    for match in MARKDOWN_FENCE_LINE_PATTERN.finditer(text):
        ticks = len(match.group("ticks"))
        rest = match.group("rest")
        if opening_ticks is None:
            # Backticks later on the same line make this an inline code span,
            # such as the issue's ```code``` example, rather than a fence.
            if "`" not in rest:
                opening_ticks = ticks
        elif ticks >= opening_ticks and not rest.strip():
            opening_ticks = None
    return opening_ticks is not None


# NLTK's Punkt tokenizer only ends a sentence at ASCII ". ? !", so CJK, Arabic,
# Urdu and Devanagari replies would otherwise stay one sentence until the stream
# ends. Split again after those terminators, keeping closing quotes and brackets
# with the sentence they close.
_NON_LATIN_SENTENCE_END_PATTERN = re.compile(r"[。！？｡؟۔।॥]+[」』）”’\"')»]*")


def _split_after_non_latin_terminators(sentence: str) -> list[str]:
    # Complete Markdown code and emphasis are already masked. A delimiter left
    # here may open a span that is still streaming, so leave the sentence whole,
    # as Punkt alone would, rather than send half a span to TTS.
    if "`" in sentence or "*" in sentence:
        return [sentence]
    parts: list[str] = []
    start = 0
    for match in _NON_LATIN_SENTENCE_END_PATTERN.finditer(sentence):
        parts.append(sentence[start : match.end()].strip())
        start = match.end()
    if not parts:
        return [sentence]
    remainder = sentence[start:].strip()
    if remainder:
        parts.append(remainder)
    return parts


def sent_tokenize_preserving_markdown_code(
    text: str,
    tokenizer: Callable[[str], list[str]],
) -> list[str]:
    """Tokenize prose without splitting complete Markdown constructs."""
    if _has_unclosed_markdown_fence(text):
        return [text]
    protected_text, protected_code = _protect_markdown_code(text, keep_delimiters=True)
    protected_text, protected_emphasis = _protect_matched_emphasis(protected_text)
    return [
        _restore_markdown_code(_restore_matched_emphasis(part, protected_emphasis), protected_code)
        for sentence in tokenizer(protected_text)
        for part in _split_after_non_latin_terminators(sentence)
    ]


# ---------------------------------------------------------------------------
# Multilingual sentence segmentation (wtpsplit) with nltk fallback
#
# nltk's Punkt tokenizer has no Chinese model, so Chinese LLM output would never
# be sentence-split (the whole utterance stayed one "sentence"), which broke
# streaming TTS batching for Chinese dialogue. wtpsplit's segmenters are
# punctuation-agnostic and multilingual (zh/en included), which is what the
# 3-sentence TTS batching needs. When wtpsplit is not installed, fall back to
# nltk's English Punkt so the pipeline keeps working for English-only setups.
# ---------------------------------------------------------------------------

#: 当前用的句段模型。`wtp-bert-mini` 是字符级小模型（bert-char，仓库里 29.6MB 权重、
#: 另带 2.4MB mixtures.skops），在 2026-09-13 从 sat-3l-sm 换过来，理由是启动/内存代价：
#:
#:                         wtp-bert-mini        sat-3l-sm
#:   下载                   47MB                 855MB
#:   常驻内存（实测）        +29MB                +750MB
#:   加载耗时（实测）        0.24s                1-4s（冷盘 ~12s）
#:   单次切句               2-50ms               9-148ms
#:
#: 代价要知道：① 上游已把这条模型族标记 deprecated（`WtP` 只会打一条 DeprecationWarning，
#: wtpsplit 的 README 明确推荐 SaT）；② 中文质量略差——实测 7 条真实回复里 WtP 有 2 条在
#: 中文里从拉丁数字/字母处切断（"…以" | "2017 年那份…"、"秋天吃火锅太合适" | "啦，…"），
#: 而 sat-3l-sm 有 1 条切在句中。切错会让 TTS 把半句话当成一句来读（语气重置 + 每段都要付
#: 一次 TTFA）。要换回大模型：改下面两个常量，并把注释里的 tokenizer 常量一起恢复。
_SAT_MODEL_NAME = "wtp-bert-mini"
_SAT_HUB_REPO = "benjamin/wtp-bert-mini"
#: 缓存判定用的必需文件。char 模型只有 pytorch_model.bin（没有 safetensors）。
_SAT_REQUIRED_FILES = ("config.json", "pytorch_model.bin")
#: char 模型自带哈希分词（config 里 model_type=bert-char），不需要外部 tokenizer。
#: 这也让它能离线加载：不需要额外去 Hub 解析一个 tokenizer 仓库。
_SAT_TOKENIZER_REPO: Optional[str] = None

# 旧配置（sat-3l-sm，855MB/多语/上游仍在维护），保留备查：
# _SAT_MODEL_NAME = "sat-3l-sm"
# _SAT_HUB_REPO = "segment-any-text/sat-3l-sm"
# _SAT_REQUIRED_FILES = ("config.json", "model.safetensors")
# # wtpsplit 默认给 SaT 用这个 tokenizer 仓库，权重同样缓存在 HF cache 根下。
# _SAT_TOKENIZER_REPO = "FacebookAI/xlm-roberta-base"

_sat: Any = None
_sat_failed: Optional[Exception] = None


def _cached_snapshot(repo_id: str, required_files: tuple[str, ...]) -> Optional[str]:
    """Return a local Hugging Face cache snapshot containing *required_files*.

    wtpsplit resolves both the model and its tokenizer by repo id, which makes
    ``huggingface_hub`` ask the Hub to resolve the revision on every call. When the
    Hub is slow or unreachable that turns a cached, one-second model load into a
    multi-minute startup stall, so callers pass local directory paths instead.
    """
    try:
        from huggingface_hub import constants as hf_constants
        from huggingface_hub import try_to_load_from_cache
    except ImportError:
        return None

    candidates = []
    for required_file in required_files:
        cached_file = try_to_load_from_cache(repo_id, required_file)
        if isinstance(cached_file, (str, Path)):
            candidates.append(Path(cached_file).parent)
            break

    snapshots_dir = Path(hf_constants.HF_HUB_CACHE) / f"models--{repo_id.replace('/', '--')}" / "snapshots"
    if snapshots_dir.is_dir():
        candidates.extend(path for path in sorted(snapshots_dir.iterdir(), reverse=True) if path.is_dir())

    for candidate in candidates:
        if all((candidate / required_file).is_file() for required_file in required_files):
            return str(candidate)
    return None


def _get_sat() -> Any:
    """Lazily load the sentence segmenter once; cache success or failure."""
    global _sat, _sat_failed
    if _sat is not None or _sat_failed is not None:
        return _sat
    try:
        model_source = _cached_snapshot(_SAT_HUB_REPO, _SAT_REQUIRED_FILES) or _SAT_MODEL_NAME
        if _SAT_TOKENIZER_REPO:
            # xlm 系（sat-*）：wtpsplit 自己按仓库 id 找 tokenizer，这里同样钉到本地快照。
            from wtpsplit import SaT

            tokenizer_source = _cached_snapshot(_SAT_TOKENIZER_REPO, ("tokenizer.json",)) or _SAT_TOKENIZER_REPO
            _sat = SaT(model_source, tokenizer_name_or_path=tokenizer_source)
        else:
            # char 系（wtp-bert-*）：分词由模型的哈希词表负责，SaT 那条路走不通
            # （wtpsplit 的 extract() 只在 "xlm" in model_type 时才做 tokenize，否则
            # tokenizer_output 为 None，切句时会 TypeError）。WtP 上游已标记 deprecated，
            # 但它是唯一能加载 char 模型的入口；DeprecationWarning 在这里被显式吞掉，
            # 否则每次启动都会打一条吓人的栈。
            import warnings

            from wtpsplit import WtP

            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                _sat = WtP(model_source, ignore_legacy_warning=True)
        logger.info("Loaded sentence segmenter (%s) from %s", _SAT_MODEL_NAME, model_source)
    except Exception as exc:  # noqa: BLE001 - any failure degrades to nltk
        _sat_failed = exc
        logger.warning(
            "sentence segmenter unavailable (%s: %s); falling back to nltk sent_tokenize (English-only splitting)",
            type(exc).__name__,
            exc,
        )
        return None
    return _sat


def preload_sat() -> None:
    """Load the sentence segmenter eagerly.

    Called during pipeline construction so the first conversational turn does
    not pay the model load; the cached loader makes this a no-op on every later
    call.
    """
    _get_sat()


def sent_tokenize(text: str) -> list[str]:
    """Segment *text* into sentences, multilingual.

    ASCII-only text goes through nltk's English Punkt (well-punctuated Latin
    scripts, matches upstream behaviour); text containing non-ASCII scripts
    (zh/ja/ko etc., where Punkt is unreliable) uses the wtpsplit segmenter when
    installed (punctuation-agnostic, multilingual), falling back to nltk's Punkt.
    """
    if not text:
        return []
    if text.isascii():
        from nltk import sent_tokenize as _nltk_sent_tokenize

        return _nltk_sent_tokenize(text)
    sat = _get_sat()
    if sat is not None:
        try:
            # wtpsplit keeps trailing whitespace on each segment (e.g. "Hello. "),
            # while nltk's sent_tokenize strips it. Normalize to match nltk so
            # the whitespace-preserving stream batching in the LLM handlers does
            # not double spaces when re-joining sentences.
            return [sentence.strip() for sentence in sat.split(text) if sentence.strip()]
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "sentence split failed (%s: %s); falling back to nltk",
                type(exc).__name__,
                exc,
            )
    from nltk import sent_tokenize as _nltk_sent_tokenize

    return _nltk_sent_tokenize(text)


def remove_markdown(text: str) -> str:
    """Strip common Markdown delimiters while preserving the enclosed text.

    Must run on complete text, not per-token deltas: a delimiter run can arrive
    split across two streaming chunks.
    """
    text, protected_code = _protect_markdown_code(text, keep_delimiters=False)
    text = MARKDOWN_HEADING_PATTERN.sub("", text)
    text = MARKDOWN_BULLET_PATTERN.sub("", text)
    text = MARKDOWN_BOUNDARY_EMPHASIS_PATTERN.sub(r"\g<body>", text)
    return _restore_markdown_code(text, protected_code)


# Variation selectors only choose a glyph (emoji/text style, ideograph variants) and
# are not spoken; dropping them also removes the U+FE0F left by emoji.
_VARIATION_SELECTORS = frozenset([*range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)])
_JOINERS = "\u200c\u200d"


def remove_unspeechable(text: str) -> str:
    """Keep only speechable characters: letters, digits, punctuation, whitespace.
    support unicode characters (english, arabic, chinese, japanese, korean, etc.)

    Combining marks (Indic vowel signs and viramas, Thai tone marks, Arabic
    harakat, decomposed accents) and the zero-width joiners that Persian and
    Indic scripts use inside words are kept next to the letters they modify.
    Marks that belong to an emoji (variation selectors, keycap enclosures) are
    dropped with it.

    Use remove_unspeechable_delta for a stream split across chunks. Markdown stripping is
    intentionally not included here -- unlike character filtering, it needs
    complete text (see remove_markdown), so callers apply it separately once a
    full sentence exists.
    """
    return remove_unspeechable_delta(text, None)[0]


def remove_unspeechable_delta(text: str, previous: str | None) -> tuple[str, str | None]:
    """Carry the last kept source character, or an empty string if it was dropped."""
    text = text.translate(SMART_PUNCT_TRANSLATION)
    kept: list[str] = []
    for index, char in enumerate(text):
        keep = SPEECHABLE_PATTERN.match(char) is None
        if not keep and previous != "":
            if char in _JOINERS and previous is not None:
                keep = unicodedata.category(previous)[0] in "LM"
            elif char in _JOINERS:
                following = text[index + 1 : index + 2]
                # First in a delta: the previous character is not known. Streamed emoji
                # sequences arrive one code point per delta, so a ZWJ that ends a delta
                # is dropped; a ZWNJ is kept for Persian.
                keep = unicodedata.category(following)[0] in "LM" if following else char == "\u200c"
            else:
                keep = unicodedata.category(char) in ("Mn", "Mc") and ord(char) not in _VARIATION_SELECTORS
        if keep:
            kept.append(char)
        previous = char if keep else ""
    return "".join(kept), previous


def format_language_instruction(lang_name: str) -> str:
    """Build the opt-in language instruction for ``--enable_lang_prompt``."""
    return f"Please reply to my message in {lang_name}."


def language_name_for_prompt(language_code: Optional[str], *, enable: bool) -> Optional[str]:
    """Resolve the language name injected into the system prompt when enabled."""
    if not enable:
        return None
    _, lang_name = resolve_auto_language(language_code)
    return lang_name


def format_current_date(now: datetime) -> str:
    """Build the ``--llm_current_date`` line, e.g. 'Today is Wednesday, November 4, 2026.'"""
    return f"Today is {now:%A}, {now:%B} {now.day}, {now.year}."


def current_date_for_prompt(*, enable: bool, timezone: Optional[tzinfo] = None) -> Optional[str]:
    """Today's date line for the system prompt; call per request so it rolls over at midnight."""
    if not enable:
        return None
    return format_current_date(datetime.now(timezone))


def prompt_timezone(name: Optional[str]) -> Optional[ZoneInfo]:
    """Resolve ``--llm_timezone`` to a ``ZoneInfo``, or ``None`` for the server's local time."""
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        raise ValueError(
            f"Unknown --llm_timezone {name!r}: use an IANA name like 'America/New_York' (on Windows, install 'tzdata')"
        ) from None


def resolve_auto_language(language_code: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Strip the ``-auto`` suffix and resolve the human-readable language name.

    Returns ``(clean_code, language_name)``.  ``language_name`` is non-None
    when the code (with or without ``-auto``) maps to a known language.
    """
    if not language_code:
        return language_code, None
    if language_code.endswith("-auto"):
        language_code = language_code[:-5]
    if language_code not in WHISPER_LANGUAGE_TO_LLM_LANGUAGE:
        return language_code, None
    return language_code, WHISPER_LANGUAGE_TO_LLM_LANGUAGE.get(language_code)


def image_url_to_pil(image_url: str) -> Image.Image:
    """Convert an image URL or base64 data URI to a PIL Image.

    Accepts:
    - 'data:image/...;base64,<b64>' data URIs
    - 'https://...`` or ``http://...' URLs (fetched with a 10s timeout)
    """
    if image_url.startswith("data:"):
        _, b64_data = image_url.split(",", 1)
        return Image.open(io.BytesIO(base64.b64decode(b64_data)))
    resp = requests.get(image_url, timeout=10)
    resp.raise_for_status()
    return Image.open(io.BytesIO(resp.content))
