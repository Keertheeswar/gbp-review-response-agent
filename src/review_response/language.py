"""Deterministic language handling based on Unicode script, so reply language never depends on the model's guess."""

from __future__ import annotations

import re
from collections.abc import Iterable

# Unicode block of each script we recognise. Latin is everything below U+0250.
_SCRIPT_RANGES: dict[str, tuple[int, int]] = {
    "Devanagari": (0x0900, 0x097F),
    "Bengali": (0x0980, 0x09FF),
    "Gurmukhi": (0x0A00, 0x0A7F),
    "Gujarati": (0x0A80, 0x0AFF),
    "Tamil": (0x0B80, 0x0BFF),
    "Telugu": (0x0C00, 0x0C7F),
    "Kannada": (0x0C80, 0x0CFF),
    "Malayalam": (0x0D00, 0x0D7F),
    "Arabic": (0x0600, 0x06FF),
}
# Language we reply in when a script dominates the review (Devanagari is answered in Hindi; Marathi reviews get Hindi).
_DETECTED_LANGUAGE = {"Devanagari": "Hindi", "Bengali": "Bengali", "Gurmukhi": "Punjabi", "Gujarati": "Gujarati", "Tamil": "Tamil", "Telugu": "Telugu", "Kannada": "Kannada", "Malayalam": "Malayalam", "Arabic": "Urdu"}
# Script a requested language must be written in (several languages share a script).
_LANGUAGE_SCRIPT = {
    **{language: script for script, language in _DETECTED_LANGUAGE.items()},
    "Marathi": "Devanagari", "Nepali": "Devanagari", "Sanskrit": "Devanagari", "Arabic": "Arabic",
    "English": "Latin", "Hinglish": "Latin", "Tanglish": "Latin",
}
_MIN_LETTERS = 3  # fewer script letters than this is noise (an emoji-like glyph, a stray character)
_MIN_DETECT_SHARE = 0.25  # one Hindi word inside an English review does not make it a Hindi review
_MIN_WRITTEN_SHARE = 0.5  # a reply is "in Tamil" when at least half its letters are Tamil (names, 'WiFi' may stay Latin)


def _script_counts(text: str) -> dict[str, int]:
    counts = dict.fromkeys(_SCRIPT_RANGES, 0)
    counts["Latin"] = 0
    for char in text:
        if not char.isalpha():
            continue
        code = ord(char)
        if code < 0x0250:
            counts["Latin"] += 1
            continue
        for name, (low, high) in _SCRIPT_RANGES.items():
            if low <= code <= high:
                counts[name] += 1
                break
    return counts


def detect_language(text: str) -> str:
    """Language of ``text`` from its dominant Indian script, or "" when it is Latin-script (English, Hinglish...).

    A script counts only when it has at least a few letters and a real share of the text, so "Food was good
    लेकिन service slow" is still answered in English.
    """
    counts = _script_counts(text)
    total = sum(counts.values())
    counts.pop("Latin")
    script, letters = max(counts.items(), key=lambda item: item[1], default=("", 0))
    if letters < _MIN_LETTERS or letters < _MIN_DETECT_SHARE * total:
        return ""
    return _DETECTED_LANGUAGE[script]


def written_in(text: str, language: str, ignore: Iterable[str] = ()) -> bool:
    """True when most letters of ``text`` belong to the script of ``language``.

    ``ignore`` lists phrases that may legitimately stay in Latin script, such as the business name.
    A language whose script is not known cannot be checked and passes.
    """
    script = _LANGUAGE_SCRIPT.get(language)
    if script is None:
        return True
    for phrase in ignore:
        if phrase:
            text = re.sub(re.escape(phrase), " ", text, flags=re.IGNORECASE)
    counts = _script_counts(text)
    total = sum(counts.values())
    return total == 0 or counts[script] >= _MIN_WRITTEN_SHARE * total
