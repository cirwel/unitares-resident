from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")

PRIVATE_VOCAB_RE = re.compile(
    r"\b("
    r"eisv|basins?|coherence|coherent|propriocept\w*|dialectic\w*|cirs|"
    r"ode_fallback|void|verdicts?"
    r")\b",
    re.IGNORECASE,
)

# Product name (`UNITARES Resident` / capitalized `Resident`) is allowed;
# generic lowercase `resident` / `residents` is flagged.
GENERIC_RESIDENT_RE = re.compile(r"\bresidents?\b")


def _visible_prose(markdown: str) -> str:
    cleaned = FENCED_CODE_RE.sub(
        lambda m: "\n" * m.group(0).count("\n"),
        markdown,
    )
    cleaned = INLINE_CODE_RE.sub("", cleaned)
    return MARKDOWN_LINK_RE.sub(r"\1", cleaned)


def test_readme_has_zero_private_instrument_vocabulary() -> None:
    readme = _visible_prose((REPO_ROOT / "README.md").read_text(encoding="utf-8"))
    hits: list[tuple[int, str, str]] = []
    for idx, line in enumerate(readme.splitlines(), start=1):
        if match := PRIVATE_VOCAB_RE.search(line):
            hits.append((idx, match.group(0), line.strip()))
        elif match := GENERIC_RESIDENT_RE.search(line):
            hits.append((idx, match.group(0), line.strip()))
    assert hits == [], f"README.md leaked private UNITARES vocabulary: {hits}"
