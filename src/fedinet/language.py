"""Guess an account's language from its profile; posts are not collected."""

import re
from functools import cache

from py3langid.langid import MODEL_FILE, LanguageIdentifier

MIN_LETTERS = 40  # shorter Latin-script profiles are mostly names and keywords
MIN_CONFIDENCE = 0.9


@cache
def identifier() -> LanguageIdentifier:
    return LanguageIdentifier.from_model_file(MODEL_FILE, norm_probs=True)


def detect(name: str | None, note: str) -> str | None:
    """Return an ISO 639-1 code, or None when the profile does not say enough.

    "zh" also covers Japanese profiles written in kanji alone.
    """
    note = re.sub(r"https?://\S+|:\w+:|[@#]\S+", " ", note)
    text = f"{re.sub(r':\w+:', ' ', name or '')} {note}"

    def letters(ranges: str) -> int:
        return len(re.findall(f"[{ranges}]", text))

    kana, hangul, han = letters("ぁ-ゖァ-ヺ"), letters("가-힣"), letters("一-鿿")
    if hangul >= 2 and hangul >= kana:
        return "ko"
    if kana >= 2 or (kana and han):
        return "ja"
    if han >= 4 and han * 3 > letters("A-Za-zÀ-ɏ"):
        return "zh"
    note = " ".join(note.split())
    if len(note) < MIN_LETTERS:
        return None
    code, confidence = identifier().classify(note)
    return code if confidence > MIN_CONFIDENCE and code != "zxx" else None  # zxx: not a language
