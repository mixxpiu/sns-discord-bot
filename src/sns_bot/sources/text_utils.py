"""Shared text cleaning and member hashtag parsing helpers for SNS sources."""

import re

MEMBER_HASHTAG_ALIASES: dict[str, str] = {
    "lily": "lily",
    "릴리": "lily",
    "haewon": "haewon",
    "해원": "haewon",
    "sullyoon": "sullyoon",
    "설윤": "sullyoon",
    "bae": "bae",
    "배이": "bae",
    "jiwoo": "jiwoo",
    "지우": "jiwoo",
    "kyujin": "kyujin",
    "규진": "kyujin",
}

_HASHTAG_RE = re.compile(r"(?<!\S)#([^\s#]+)")
_INVISIBLE_LINE_CHARS = " \t\r\n\u2800\u3164\u200b\ufeff"


def extract_member_codes(text: str) -> list[str]:
    """Extract deduplicated canonical member codes from EN/KR hashtags in order."""
    codes: list[str] = []
    for match in _HASHTAG_RE.finditer(text):
        tag = match.group(1).strip().rstrip(".,!?:;\"'()[]{}").lower()
        code = MEMBER_HASHTAG_ALIASES.get(tag)
        if code and code not in codes:
            codes.append(code)
    return codes


def strip_trailing_hashtags(text: str) -> str:
    """Remove #hashtag tokens only at the end of content, preserving inline/middle hashtags."""
    lines = [
        re.sub(r"[ \t]{2,}", " ", line).strip(_INVISIBLE_LINE_CHARS)
        for line in text.splitlines()
    ]
    compact: list[str] = []
    for line in lines:
        if line:
            compact.append(line)
        elif compact and compact[-1] != "":
            compact.append("")
    while compact and compact[-1] == "":
        compact.pop()

    normalized = "\n".join(compact)
    stripped = re.sub(r"(?:^|\s+)(?:#[^\s#]+\s*)+$", "", normalized)
    return stripped.strip(_INVISIBLE_LINE_CHARS)
