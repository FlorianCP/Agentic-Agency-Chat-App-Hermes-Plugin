"""The readable text of a reply for a notification.

The app (ReplyPreview.swift) and the companion (reply_preview.go) have the same rule.
contracts/reply-preview.json holds the shared cases.
"""

import re
import string

HEARD_LINE = re.compile(r"\[\s*heard\s*:.*\]", re.I)
HEARD_START = re.compile(r"\[\s*heard\s*:[^\]]*\]", re.I)
SNIPPET_MARKER = re.compile(r"\[snippet-updated v[0-9]+\]")
FENCE = re.compile(r"`{3,}|~{3,}")
HEADING = re.compile(r"#{1,6}\s+")
BULLET = re.compile(r"[-*+]\s+")
ORDERED = re.compile(r"[0-9]+[.)] ")
RULE = re.compile(r"-{3,}|\*{3,}|_{3,}")
TABLE_RULE = re.compile(r":*-{3,}:*")
IMAGE_ADDRESS = re.compile(r"https?://[^\s?]+\.(?:png|jpe?g|gif|webp|heic)(?:\?\S*)?", re.I)
LINK = re.compile(r"!?\[([^\[\]]*)\]\((?:(?i:media)://[^()]*|(?:[^()\s]|\([^()\s]*\))*(?:\s+\"[^\"]*\")?)\)")
AUTO_LINK = re.compile(r"<((?:https?://|mailto:)[^<>\s]+)>")
EMPHASIS = re.compile(r"\*+|_+|~+")
CODE_MARKS = re.compile(r"`+")
# Stands for a code span or an escaped character while the other marks go.
PLACEHOLDER = "\ue000"


def readable_reply(reply):
    """One line, not truncated. Empty when the reply holds only UI, media or markers."""
    text = without_heard_marker(reply.replace("\r\n", "\n"))
    lines = without_ui(SNIPPET_MARKER.sub("", text).split("\n"))
    return " ".join(" ".join(readable_blocks(lines)).split())


def without_heard_marker(text):
    text = text.strip()
    line, _, rest = text.partition("\n")
    if HEARD_LINE.fullmatch(line.strip()):
        return rest
    start = HEARD_START.match(line)
    return text[start.end():] if start else text


def fence_mark(line):
    match = FENCE.match(line)
    return match[0] if match else ""


def without_ui(lines):
    """Remove the marker lines and the UI fences. An unclosed UI fence hides the rest."""
    kept = []
    hidden = ""
    for raw in lines:
        line = raw.strip()
        mark = fence_mark(line)
        info = line[len(mark):].strip().lower()
        if hidden:
            if not info and mark.startswith(hidden):
                hidden = ""
        elif mark and info in ("agency-ui", "agency-desk"):
            hidden = mark
        elif not (line.startswith("[agency-") and line.endswith("]")):
            kept.append(raw)
    return kept


def readable_blocks(lines):
    blocks = []
    paragraph = []

    def add(text=""):
        blocks.extend((plain_text("\n".join(paragraph)), plain_text(text)))
        paragraph.clear()

    index = 0
    while index < len(lines):
        line = lines[index].strip()
        mark = fence_mark(line)
        index += 1
        if mark.startswith("`") and "`" not in line[len(mark):]:
            add()
            while index < len(lines) and not lines[index].strip().startswith(mark):
                blocks.append(lines[index])
                index += 1
            index += 1
        elif not line or RULE.fullmatch(line) or IMAGE_ADDRESS.fullmatch(line):
            add()
        elif line.startswith(">"):
            quote = [line.lstrip("> ")]
            while index < len(lines) and lines[index].strip().startswith(">"):
                quote.append(lines[index].strip().lstrip("> "))
                index += 1
            add()
            blocks.extend(readable_blocks(quote))
        elif index < len(lines) and starts_table(line, lines[index]):
            add(" ".join(table_cells(line)))
            index += 1
            while index < len(lines) and is_table_row(lines[index].strip()):
                add(" ".join(table_cells(lines[index])))
                index += 1
        elif HEADING.match(line) or BULLET.match(line):
            add(line.split(None, 1)[1])
        elif ORDERED.match(line):
            # The number stays: "3. Oktober" is not a list.
            add(line)
        else:
            paragraph.append(line)
    add()
    return blocks


def starts_table(header, rule):
    cells = table_cells(rule)
    return (len(cells) > 1 and len(cells) == len(table_cells(header))
            and all(TABLE_RULE.fullmatch(cell) for cell in cells))


def is_table_row(line):
    if line.startswith("|"):
        return True
    return "|" in line and not (fence_mark(line) or line.startswith(">") or HEADING.match(line)
                                or BULLET.match(line) or ORDERED.match(line))


def table_cells(line):
    line = line.strip().replace("\\|", "\0").removeprefix("|").removesuffix("|")
    return [cell.replace("\0", "|").strip() for cell in line.split("|")]


def plain_text(text):
    text, kept = without_code_marks(text.replace(PLACEHOLDER, ""))
    # The second pass is for an image inside a link.
    text = LINK.sub(r"\1", LINK.sub(r"\1", text))
    parts = without_emphasis(AUTO_LINK.sub(r"\1", text)).split(PLACEHOLDER)
    text = "".join(part + value for part, value in zip(parts, kept + [""]))
    return " ".join(word for word in text.split()
                    if "media://" not in word.lower() and "data:image/" not in word.lower())


def without_code_marks(text):
    """Put a placeholder for each code span and each escaped character."""
    out = []
    kept = []
    index = 0
    while index < len(text):
        if text[index] == "\\" and text[index + 1:index + 2] in tuple(string.punctuation):
            kept.append(text[index + 1])
            out.append(PLACEHOLDER)
            index += 2
            continue
        marks = CODE_MARKS.match(text, index)
        if not marks:
            out.append(text[index])
            index += 1
            continue
        end = next((close for close in CODE_MARKS.finditer(text, marks.end()) if close[0] == marks[0]), None)
        if end:
            kept.append(text[marks.end():end.start()])
            out.append(PLACEHOLDER)
        else:
            out.append(marks[0])
        index = (end or marks).end()
    return "".join(out), kept


def without_emphasis(text):
    """Remove pairs of *, _ and ~~. A mark without a partner is text."""
    drop = set()
    openers = {"*": [], "_": [], "~": []}
    for run in EMPHASIS.finditer(text):
        mark, start, end = run[0][0], run.start(), run.end()
        if mark == "~" and end - start != 2:
            continue
        before, after = text[start - 1:start] or " ", text[end:end + 1] or " "
        opens, closes = not after.isspace(), not before.isspace()
        if mark == "_":
            opens, closes = opens and not before.isalnum(), closes and not after.isalnum()
        stack = openers[mark]
        while closes and start < end and stack:
            opener = stack.pop()
            pair = min(len(opener), end - start)
            drop.update(opener[len(opener) - pair:], range(start, start + pair))
            start += pair
            if len(opener) > pair:
                stack.append(opener[:len(opener) - pair])
        if opens and start < end:
            stack.append(range(start, end))
    return "".join(character for index, character in enumerate(text) if index not in drop)
