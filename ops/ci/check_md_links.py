"""Check relative Markdown link and image destinations, outside fenced code."""

from pathlib import Path
import re
from urllib.parse import unquote, urlsplit


FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
DESTINATION = r"""(?:<([^<>\n]*)>|((?:\\.|[^\s()<>\\]|\((?:\\.|[^()\\])*\))+))"""
LABEL = r"(?<!\\)\[(?:\\.|[^\[\]\\\n]|\[[^\[\]\n]*\])*\]"
SPACE = r"[ \t]*(?:\n[ \t]*)?"
INLINE_LINK = re.compile(
    LABEL + r"\(" + SPACE + DESTINATION
    + r"""(?:[ \t\n]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?""" + SPACE + r"\)"
)
REFERENCE = re.compile(r"^ {0,3}" + LABEL + ":" + SPACE + DESTINATION, re.MULTILINE)
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def prose_blocks(text):
    fence = None
    lines = []
    for number, line in enumerate(text.splitlines(), 1):
        marker = FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
            continue
        if marker and (marker[1][0] == "~" or "`" not in marker[2]):
            if lines:
                yield number - len(lines), "\n".join(lines)
                lines.clear()
            fence = marker[1]
            continue
        # Keep code spans inside link labels and blank out link-like code.
        lines.append(CODE_SPAN.sub(lambda match: " " * len(match[0]), line))
    if lines:
        yield number + 1 - len(lines), "\n".join(lines)


def destinations(text):
    for first_line, block in prose_blocks(text):
        matches = sorted(
            [*INLINE_LINK.finditer(block), *REFERENCE.finditer(block)],
            key=lambda match: match.start(),
        )
        for match in matches:
            number = first_line + block.count("\n", 0, match.start())
            yield number, match[1] if match[1] is not None else match[2]


def check(root, paths):
    for path in sorted(paths):
        if path.suffix.lower() not in {".md", ".markdown"}:
            continue
        text = (root / path).read_text(encoding="utf-8")
        for number, destination in destinations(text):
            value = re.sub(r"\\([^\w\s])", r"\1", destination)
            if value.startswith("/") or SCHEME.match(value):
                continue
            url = urlsplit(value)
            if not url.path:
                continue
            target = Path(unquote(url.path))
            if not (root / path.parent / target).exists():
                yield f"{path}:{number}: missing relative target {destination}"
