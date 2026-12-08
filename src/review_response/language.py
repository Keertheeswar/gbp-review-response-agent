"""Deterministic language handling based on Unicode script, so reply language never depends on the model's guess."""

from __future__ import annotations

# Unicode block → language we reply in. Devanagari is treated as Hindi (Marathi reviews get a Hindi reply).
_SCRIPTS: dict[str, tuple[int, int]] = {
    "Hindi": (0x0900, 0x097F),
    "Bengali": (0x0980, 0x09FF),
    "Punjabi": (0x0A00, 0x0A7F),
    "Gujarati": (0x0A80, 0x0AFF),
    "Tamil": (0x0B80, 0x0BFF),
    "Telugu": (0x0C00, 0x0C7F),
    "Kannada": (0x0C80, 0x0CFF),
    "Malayalam": (0x0D00, 0x0D7F),
    "Urdu": (0x0600, 0x06FF),
}
_LATIN_LANGUAGES = {"English", "Hinglish", "Tanglish"}  # written with the Latin alphabet
_MIN_LETTERS = 3  # fewer script letters than this is noise (an emoji-like glyph, a stray character)


def _script_counts(text: str) -> dict[str, int]:
    counts = {name: 0 for name in _SCRIPTS}
    counts["Latin"] = 0
    for char in text:
        if not char.isalpha():
            continue
        code = ord(char)
        if code < 0x0250:
            counts["Latin"] += 1
            continue
        for name, (low, high) in _SCRIPTS.items():
            if low <= code <= high:
                counts[name] += 1
                break
    return counts


def detect_language(text: str) -> str:
    """Language of ``text`` from its dominant Indian script, or "" when it is Latin-script (English, Hinglish...)."""
    counts = _script_counts(text)
    counts.pop("Latin")
    name, letters = max(counts.items(), key=lambda item: item[1], default=("", 0))
    return name if letters >= _MIN_LETTERS else ""


def written_in(text: str, language: str) -> bool:
    """True when most letters of ``text`` belong to the script of ``language`` (Latin for English/Hinglish/Tanglish)."""
    counts = _script_counts(text)
    total = sum(counts.values())
    if total == 0:
        return True
    script = "Latin" if language in _LATIN_LANGUAGES or language not in _SCRIPTS else language
    return counts[script] * 2 >= total
