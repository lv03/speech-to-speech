"""Lightweight tone conversion for the frozen Chibi GGG v9 inference path.

The full :mod:`pypinyin` package eagerly loads large phrase dictionaries (about
60 MiB RSS) even when a caller only imports ``contrib.tone_convert``.  Chibi's
compact runtime uses just the two strict conversions below while decoding its
finite Mandarin phone inventory, so this module implements the same mapping
without loading those dictionaries.
"""

from __future__ import annotations

import re

_TONE = re.compile(r"[1-5]$")
_INITIALS = ("zh", "ch", "sh") + tuple("bpmfdtnlgkhjqxrzcs")
_ZERO_INITIAL_FINALS = {
    "yi": "i",
    "ya": "ia",
    "yai": "ai",
    "yao": "iao",
    "ye": "ie",
    "you": "iou",
    "yan": "ian",
    "yin": "in",
    "yang": "iang",
    "ying": "ing",
    "yong": "iong",
    "yo": "o",
    "wu": "u",
    "wa": "ua",
    "wo": "uo",
    "wai": "uai",
    "wei": "uei",
    "wan": "uan",
    "wen": "uen",
    "wang": "uang",
    "weng": "ueng",
    "yu": "v",
    "yue": "ve",
    "yuan": "van",
    "yun": "vn",
}
_CONTRACTED_FINALS = {
    "ui": "uei",
    "un": "uen",
    "iu": "iou",
}


def _base(pinyin: str) -> str:
    return _TONE.sub("", pinyin.strip().lower())


def to_initials(pinyin: str, *, strict: bool = False) -> str:
    """Return the written initial, with strict tone-three spelling rules."""
    del strict
    value = _base(pinyin)
    if value.startswith(("y", "w")):
        return ""
    for initial in _INITIALS:
        if value.startswith(initial):
            return initial
    return ""


def to_finals(pinyin: str, *, strict: bool = False) -> str:
    """Return the underlying final used by Chibi's ``zh-l1-1`` inventory."""
    del strict
    value = _base(pinyin)
    if value in _ZERO_INITIAL_FINALS:
        return _ZERO_INITIAL_FINALS[value]
    initial = to_initials(value, strict=True)
    final = value[len(initial) :]
    if initial in {"j", "q", "x"} and final.startswith("u"):
        final = "v" + final[1:]
    else:
        final = _CONTRACTED_FINALS.get(final, final)
    return final
