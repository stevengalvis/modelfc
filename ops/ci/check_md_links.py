"""Check relative Markdown link and image destinations, outside fenced code."""

from pathlib import Path
import re
from urllib.parse import unquote, urlsplit


FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
QUOTE = re.compile(r"^ {0,3}>[ \t]?")
LIST_ITEM = re.compile(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)]) {1,4}(?=\S)")
LABEL_TOKEN = re.compile(r"\\[^\n]|[\[\]]|\n[ \t]*\n")
SPACE = r"[ \t]*(?:\n[ \t]*)?"
INLINE_LINK = re.compile(r"\(" + SPACE)
REFERENCE = re.compile(":" + SPACE)
ANGLE_DESTINATION = re.compile(r"<((?:\\.|[^<>\\\n])*)>")
INLINE_END = re.compile(
    r"""(?:[ \t\n]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?""" + SPACE + r"\)"
)
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def container_line(line, containers):
    """Strip the prefixes of continuing Markdown containers."""
    active = []
    for prefix in containers:
        if prefix == ">":
            quote = QUOTE.match(line)
            if not quote:
                break
            line = line[quote.end():]
        elif line.startswith(" " * prefix):
            line = line[prefix:]
        elif line.strip():
            break
        active.append(prefix)

    continued = len(active) == len(containers)
    return line, active, continued


def prose_blocks(text):
    fence = None
    containers = []
    lines = []
    for number, line in enumerate(text.splitlines(), 1):
        content, active, continued = container_line(line, containers)
        if fence and continued:
            marker = FENCE.match(content)
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
            continue
        fence = None
        containers = active
        while True:
            if quote := QUOTE.match(content):
                containers.append(">")
                content = content[quote.end():]
            elif item := LIST_ITEM.match(content):
                containers.append(item.end())
                content = content[item.end():]
            else:
                break
        marker = FENCE.match(content)
        if marker and (marker[1][0] == "~" or "`" not in marker[2]):
            if lines:
                yield number - len(lines), "\n".join(lines)
                lines.clear()
            fence = marker[1]
            continue
        # Keep code spans inside link labels and blank out link-like code.
        lines.append(CODE_SPAN.sub(lambda match: " " * len(match[0]), content))
    if lines:
        yield number + 1 - len(lines), "\n".join(lines)


def parse_destination(block, start):
    if block.startswith("<", start):
        match = ANGLE_DESTINATION.match(block, start)
        if match:
            return match[1], match.end()
        return "", start
    depth = 0
    end = start
    while end < len(block):
        char = block[end]
        if char == "\\" and end + 1 < len(block) and not block[end + 1].isspace():
            end += 2
            continue
        if char.isspace() or char in "<>":
            break
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                break
            depth -= 1
        end += 1
    if depth:
        return "", start
    return block[start:end], end


def label_ends(block):
    starts = []
    for token in LABEL_TOKEN.finditer(block):
        if token[0] == "[":
            starts.append(token.start())
        elif token[0] == "]" and starts:
            yield starts.pop(), token.end()
        elif token[0].startswith("\n"):
            starts.clear()


def destinations(text):
    for first_line, block in prose_blocks(text):
        for start, label_end in label_ends(block):
            match = INLINE_LINK.match(block, label_end)
            inline = match is not None
            if not inline:
                line_start = block.rfind("\n", 0, start) + 1
                indent = block[line_start:start]
                if len(indent) > 3 or indent.strip(" "):
                    continue
                match = REFERENCE.match(block, label_end)
                if not match:
                    continue
            value, end = parse_destination(block, match.end())
            if not value or (inline and not INLINE_END.match(block, end)):
                continue
            if not inline and end < len(block) and not block[end].isspace():
                continue
            yield first_line + block.count("\n", 0, start), value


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
