"""
The text of a reddit post (markdown, as reddit's members write it) as the blocks of a Telegram rich
message, to be read inside the block that opens and closes: paragraphs, headings, lists (with the
lists that are inside them), quotes, code, tables and lines between the parts, with the bold, the
italic, the links and the spoilers of reddit (>!hidden!<), which become the spoiler of Telegram.

A spoiler must never be shown, whatever happens to the text on the way: a spoiler that goes over a
blank line (which reddit wouldn't take as one) is hidden to its end instead of showing what the
author hid, and the text is cut (see rich_message_utils.limit_blocks) after it has been turned into
blocks, so that what is left of a spoiler that is cut is still inside it.
"""

from __future__ import annotations

import re
import textwrap

import constants as c
from src.utils.rich_message_utils import (
    RichText,
    code,
    divider_block,
    bold,
    heading_block,
    italic,
    link,
    list_block,
    paragraph_block,
    preformatted_block,
    quote_block,
    spoiler,
    strikethrough,
    superscript,
    table_block,
    table_cell,
)

SPOILER_OPEN = ">!"
SPOILER_CLOSE = "!<"

# What reddit puts in the markdown of a post that it doesn't have anymore
REMOVED_TEXTS = ("[removed]", "[deleted]")

# What of a text is read: reddit lets the post of a member have 40,000 characters, and more than
# what a message can have is of no use (it also keeps what the bot spends on a text in check)
MAX_SOURCE_LENGTH = 50000

# How many quotes can be inside quotes, and lists inside lists. What is deeper is shown as if it
# was at the deepest place that is let
MAX_NESTING_DEPTH = 3
# What an item of a list has to be more to the right than the one before it to be inside it
NESTING_INDENT = 2

# The tables that are bigger than this are shown as code, as they are written
MAX_TABLE_COLUMNS = 12
MAX_TABLE_ROWS = 60

# What the name of a programming language of a block of code is like
_LANGUAGE_REGEX = re.compile(r"^[A-Za-z0-9_+#.-]{1,20}$")

# The most characters that bold, italic, strikethrough and superscript can go over. A text that has
# a * that nothing closes would otherwise be searched to its end from every one of them. (A spoiler
# has no limit: all of the ones that are left open are closed before the text is read, and one that
# is not read would be shown)
_MAX_SPAN = 2000

# The entities that reddit leaves in the markdown of a post (and the zero width space it uses to
# separate the lines of a gallery). Only these: a text that says &copy is not asking for a (c)
_ENTITIES = {
    "&amp;": "&",
    "&lt;": "<",
    "&gt;": ">",
    "&quot;": '"',
    "&#39;": "'",
    "&nbsp;": " ",
    "&#x200B;": "",
    "&#x200b;": "",
    "&#8203;": "",
}
_ENTITY_REGEX = re.compile("|".join(re.escape(entity) for entity in _ENTITIES))

# What a backslash makes a literal character (\* is a star that doesn't start italic)
_ESCAPABLE_CHARACTERS = "\\`*_{}[]()#+-.!>~|^&<"
_ESCAPE_TO_PLACEHOLDER = {
    char: chr(0xE000 + index) for index, char in enumerate(_ESCAPABLE_CHARACTERS)
}
_PLACEHOLDER_TO_ESCAPE = {
    placeholder: char for char, placeholder in _ESCAPE_TO_PLACEHOLDER.items()
}
_ESCAPE_REGEX = re.compile("\\\\([" + re.escape(_ESCAPABLE_CHARACTERS) + "])")
# Code in a line: what is in it is not formatting (and a >! in it is not the start of a spoiler)
_CODE_SPAN_REGEX = re.compile(r"`([^`\n]+)`")
_PLACEHOLDER_REGEX = re.compile("[" + "".join(_PLACEHOLDER_TO_ESCAPE) + "]")

_SPOILER_TOKEN_REGEX = re.compile(re.escape(SPOILER_OPEN) + "|" + re.escape(SPOILER_CLOSE))

_HEADING_REGEX = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_LIST_ITEM_REGEX = re.compile(
    r"^(?P<indent>[ \t]*)(?:(?P<bullet>[-*+•])|(?P<number>\d{1,3})[.)])[ \t]+(?P<text>.*)$"
)
# A quote is a > that is not the start of a spoiler (>!)
_QUOTE_REGEX = re.compile(r"^\s*>(?!!)\s?(.*)$")
# All the > that start a line, one after the other (a line can have thousands of them)
_QUOTE_MARKERS_REGEX = re.compile(r"^(?:\s*>(?!!)\s?)+")
_RULE_REGEX = re.compile(r"^([-*_])(\s*\1){2,}$")
_TABLE_SEPARATOR_CELL_REGEX = re.compile(r"^:?-+:?$")
_TABLE_CELL_SPLIT_REGEX = re.compile(r"(?<!\\)\|")

# What an address ends with that is not a part of it, but of the sentence that it is in
_URL_TRAILING_CHARACTERS = ".,;:!?'\"*_~"
_URL_CLOSERS = {")": "(", "]": "[", "}": "{"}

MAX_LINK_TEXT_LENGTH = 60

# The ways a text is formatted. The one that starts first wins, and when two start together, the
# first of them in this list
_INLINE_PATTERNS = [
    ("media", re.compile(r"!\[(?:gif|img)\]\([^)\n]*\)")),
    ("spoiler", re.compile(re.escape(SPOILER_OPEN) + r"(.+?)" + re.escape(SPOILER_CLOSE), re.S)),
    (
        "link",
        re.compile(
            r"\[([^\]\n]+)\]\(\s*<?((?:https?://|/)(?:[^\s()<>]|\([^\s()<>]*\))+)>?"
            r"(?:\s+\"[^\"]*\")?\s*\)"
        ),
    ),
    ("angle_link", re.compile(r"<(https?://[^\s<>]+)>")),
    ("code", _CODE_SPAN_REGEX),
    ("bold_italic", re.compile(r"(\*\*\*|___)(?=\S)(.{1,%d}?)(?<=\S)\1" % _MAX_SPAN, re.S)),
    ("bold", re.compile(r"(\*\*|__)(?=\S)(.{1,%d}?)(?<=\S)\1" % _MAX_SPAN, re.S)),
    ("strike", re.compile(r"~~(?=\S)(.{1,%d}?)(?<=\S)~~" % _MAX_SPAN, re.S)),
    (
        "italic",
        re.compile(
            r"(?<![\w*])\*(?=[^\s*])(.{1,%d}?)(?<=[^\s*])\*(?![\w*])"
            r"|(?<![\w_])_(?=[^\s_])(.{1,%d}?)(?<=[^\s_])_(?![\w_])" % (_MAX_SPAN, _MAX_SPAN),
            re.S,
        ),
    ),
    ("url", re.compile(r"(?<![\w/@=])https?://[^\s<>\[\]]+")),
    ("reddit_name", re.compile(r"(?<![\w/])/?(u|r)/([A-Za-z0-9_-]{2,21})(?![\w-])")),
    ("superscript", re.compile(r"\^\(([^)\n]+)\)|\^(\w+)")),
]
# The ones that are links, which are not made inside the text of another link
_LINK_PATTERN_NAMES = ("link", "angle_link", "url", "reddit_name")


# -------------------------------------------------------------------------------------------------
# Cleaning and spoilers
# -------------------------------------------------------------------------------------------------


def clean_reddit_text(text: str | None) -> str:
    """
    Clean the text of a reddit post: line endings, entities, the post that is gone
    :param text: The text
    :return: The text, empty if there is nothing to show
    """

    if not text:
        return ""

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _ENTITY_REGEX.sub(lambda match: _ENTITIES[match.group(0)], text).strip()

    return "" if text in REMOVED_TEXTS else text


def get_link_text(url: str) -> str:
    """
    Get how an address is shown as the text of its own link
    :param url: The address
    :return: The address without what makes it long (the protocol, www), cut if it is still long
    """

    text = re.sub(r"^https?://(www\.)?", "", url).rstrip("/")
    if len(text) > MAX_LINK_TEXT_LENGTH:
        text = text[: MAX_LINK_TEXT_LENGTH - 1] + "…"
    return text


def _is_spoiler_open_after(text: str, is_open: bool = False) -> bool:
    """
    Check if a text leaves a spoiler open (a >! that no !< closes), the way reddit's spoilers are
    read: from the first >! to the next !<
    :param text: The text
    :param is_open: If a spoiler was already open when the text starts
    :return: True if a spoiler is open at the end of the text
    """

    for token in _SPOILER_TOKEN_REGEX.findall(text):
        if token == SPOILER_OPEN:
            is_open = True
        elif is_open:
            is_open = False

    return is_open


def _protect_text(text: str) -> str:
    """
    Make the characters that are not formatting (the ones that a backslash escapes, and the < and
    > that are in code) the characters that stand for them, so that nothing that reads the text
    after this (the spoilers, and then the formatting) takes them for formatting. They are turned
    back by _restore_escapes
    :param text: The text of a piece, as it was written
    :return: The text
    """

    text = _ESCAPE_REGEX.sub(lambda match: _ESCAPE_TO_PLACEHOLDER[match.group(1)], text)

    return _CODE_SPAN_REGEX.sub(
        lambda match: match.group(0)
        .replace(">", _ESCAPE_TO_PLACEHOLDER[">"])
        .replace("<", _ESCAPE_TO_PLACEHOLDER["<"]),
        text,
    )


def _remove_spoilers(text: str) -> str:
    """
    Take the spoilers out of a text and leave what is in them, for a text that is all a spoiler
    (which hides it all). The spoilers are the same ones that _is_spoiler_open_after sees. A >! or
    a !< that is not a part of one is text, and it is written so that it is not taken for the
    start or the end of one when the text is read again: as it is with a backslash before it
    :param text: The text
    :return: The text, in which nothing starts or ends a spoiler
    """

    pieces: list[str] = []
    position = 0
    is_open = False
    for match in _SPOILER_TOKEN_REGEX.finditer(text):
        pieces.append(text[position : match.start()])
        position = match.end()

        token = match.group(0)
        if token == SPOILER_OPEN and not is_open:
            is_open = True
        elif token == SPOILER_CLOSE and is_open:
            is_open = False
        elif token == SPOILER_OPEN:
            pieces.append(_ESCAPE_TO_PLACEHOLDER[">"] + "!")
        else:
            pieces.append("!" + _ESCAPE_TO_PLACEHOLDER["<"])

    pieces.append(text[position:])
    return "".join(pieces)


def _iter_leaves(nodes: list[dict]):
    """
    Go over the pieces of text of some nodes, in the order of the post (paragraphs, headings, the
    text of the items of a list, the cells of a table)
    :param nodes: The nodes (see _parse_nodes)
    :return: The pieces (dicts that have the text, as it was written, in "text")
    """

    for node in nodes:
        kind = node["kind"]
        if kind in ("paragraph", "heading"):
            yield node
        elif kind == "list":
            for item in node["items"]:
                yield item
                yield from _iter_leaves(item["children"])
        elif kind == "quote":
            yield from _iter_leaves(node["children"])
        elif kind == "table":
            for row in node["rows"]:
                yield from row


def _balance_spoilers(nodes: list[dict]) -> None:
    """
    Make every piece of text close the spoilers that it opens, and open again the ones that the
    piece before it left open. Reddit doesn't take as a spoiler one that goes over a blank line (or
    over a list item), and the text of it would be shown if it was left like that: instead it is
    all hidden
    :param nodes: The nodes (see _parse_nodes), which are changed
    :return: None
    """

    is_open = False
    for leaf in _iter_leaves(nodes):
        text = leaf["text"]
        leaf["text"] = (SPOILER_OPEN if is_open else "") + text
        is_open = _is_spoiler_open_after(text, is_open)
        if is_open:
            leaf["text"] += SPOILER_CLOSE


# -------------------------------------------------------------------------------------------------
# The parts of the text
# -------------------------------------------------------------------------------------------------


def _get_indent(whitespace: str) -> int:
    """
    Get how far to the right the start of a line is
    :param whitespace: The spaces and tabs that the line starts with
    :return: The width of them (a tab is 4)
    """

    return len(whitespace.expandtabs(4))


def _split_table_row(line: str) -> list[str]:
    """
    Split the line of a table in its cells
    :param line: The line (the | at its ends are not needed)
    :return: The text of the cells, as it was written
    """

    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]

    return [cell.strip() for cell in _TABLE_CELL_SPLIT_REGEX.split(line)]


def _is_table_separator(line: str) -> bool:
    """
    Check if a line is the one that goes under the header of a table (|---|:--:|---:|)
    :param line: The line
    :return: True if it is
    """

    if "|" not in line or not line.strip():
        return False

    return all(_TABLE_SEPARATOR_CELL_REGEX.match(cell) for cell in _split_table_row(line))


def _get_table_alignment(cell: str) -> str:
    """
    Get where the text of the cells of a column goes, by what the separator says
    :param cell: The cell of the separator
    :return: left, center or right
    """

    if cell.startswith(":") and cell.endswith(":"):
        return "center"
    return "right" if cell.endswith(":") else "left"


def _parse_table(lines: list[str], header_index: int) -> tuple[dict, int]:
    """
    Read a table: its header, the separator under it, and the rows that follow
    :param lines: The lines of the text
    :param header_index: The line of the header (the one after it is the separator)
    :return: The node of the table (a block of code with the table as it is written if it is too
    big to be one), and the index of the line after it
    """

    separator = _split_table_row(lines[header_index + 1])
    columns = len(separator)
    alignments = [_get_table_alignment(cell) for cell in separator]

    rows = [_split_table_row(lines[header_index])]
    index = header_index + 2
    while index < len(lines) and "|" in lines[index] and lines[index].strip():
        rows.append(_split_table_row(lines[index]))
        index += 1

    if columns > MAX_TABLE_COLUMNS or len(rows) > MAX_TABLE_ROWS:
        raw = "\n".join(line.rstrip() for line in lines[header_index:index])
        return {"kind": "code", "text": raw, "language": None}, index

    table_rows = []
    for number, row in enumerate(rows):
        row = (row + [""] * columns)[:columns]
        table_rows.append(
            [
                {"text": text, "header": number == 0, "align": alignments[column]}
                for column, text in enumerate(row)
            ]
        )

    return {"kind": "table", "rows": table_rows}, index


def _parse_nodes(lines: list[str], depth: int = 0) -> list[dict]:
    """
    Split the lines of a text in its parts: paragraphs, headings, lists, quotes, code, tables and
    lines between the parts
    :param lines: The lines
    :param depth: How many quotes this text is inside of
    :return: The nodes: dicts with a "kind" (paragraph, heading, list, quote, code, divider,
    table) and what that kind has: the text as it was written (not formatted yet), the items of a
    list, what is inside a quote...
    """

    nodes: list[dict] = []
    paragraph: list[str] = []
    # The lists that are open, the one that is inside the others last
    lists: list[dict] = []
    has_blank_line = False
    index = 0

    def flush_paragraph() -> None:
        if paragraph:
            nodes.append({"kind": "paragraph", "text": "\n".join(paragraph)})
            paragraph.clear()

    def start_part() -> None:
        """What is not a part of a paragraph or of a list ends them"""
        nonlocal has_blank_line
        flush_paragraph()
        lists.clear()
        has_blank_line = False

    def add_item(indent: int, is_ordered: bool, number: int, text: str) -> None:
        """Add an item to the list that it is of, which is the one that is open at its level"""
        item = {"text": text, "children": []}

        while lists and indent < lists[-1]["indent"]:
            lists.pop()

        if lists and indent >= lists[-1]["indent"] + NESTING_INDENT:
            if len(lists) >= MAX_NESTING_DEPTH:
                lists[-1]["items"].append(item)
                return

            # Inside the item that it follows
            parent: dict | None = lists[-1]
        else:
            if lists and lists[-1]["is_ordered"] == is_ordered:
                lists[-1]["items"].append(item)
                return

            # A list of another kind (or no list) at this level: a new one
            if lists:
                lists.pop()
            parent = lists[-1] if lists else None

        new_list = {
            "kind": "list",
            "is_ordered": is_ordered,
            "start": number if is_ordered else 1,
            "indent": indent,
            "items": [item],
        }
        if parent is not None:
            parent["items"][-1]["children"].append(new_list)
        else:
            nodes.append(new_list)
        lists.append(new_list)

    while index < len(lines):
        line = lines[index].rstrip()
        stripped = line.strip()
        index += 1

        if stripped.startswith("```") and stripped.count("```") == 1:
            start_part()
            language = stripped[3:].strip()
            code_lines: list[str] = []
            while index < len(lines):
                code_line = lines[index].rstrip()
                index += 1
                if code_line.strip().startswith("```"):
                    break
                code_lines.append(code_line)

            code_text = textwrap.dedent("\n".join(code_lines)).strip("\n")
            if code_text.strip():
                nodes.append(
                    {
                        "kind": "code",
                        "text": code_text,
                        "language": language if _LANGUAGE_REGEX.match(language) else None,
                    }
                )
            continue

        if not stripped:
            flush_paragraph()
            has_blank_line = True
            continue

        if _RULE_REGEX.match(stripped):
            start_part()
            nodes.append({"kind": "divider"})
            continue

        if "|" in stripped and index < len(lines) and _is_table_separator(lines[index]):
            start_part()
            table, index = _parse_table(lines, index - 1)
            nodes.append(table)
            continue

        if match := _HEADING_REGEX.match(stripped):
            start_part()
            nodes.append({"kind": "heading", "level": len(match.group(1)), "text": match.group(2)})
            continue

        if match := _QUOTE_REGEX.match(line):
            start_part()
            quote_lines = [match.group(1)]
            while index < len(lines) and (inner := _QUOTE_REGEX.match(lines[index].rstrip())):
                quote_lines.append(inner.group(1))
                index += 1

            if depth >= MAX_NESTING_DEPTH:
                # Too deep to be a quote of its own: what is in it is part of the quote that it is
                # inside of. All the markers of a line go at once (it can have thousands of them,
                # and one level of recursion for each would be too many)
                flat_lines = [
                    _QUOTE_MARKERS_REGEX.sub("", quote_line, count=1) for quote_line in quote_lines
                ]
                nodes.extend(_parse_nodes(flat_lines, depth))
            elif children := _parse_nodes(quote_lines, depth + 1):
                nodes.append({"kind": "quote", "children": children})
            continue

        if match := _LIST_ITEM_REGEX.match(line):
            flush_paragraph()
            has_blank_line = False
            is_ordered = match.group("number") is not None
            add_item(
                _get_indent(match.group("indent")),
                is_ordered,
                int(match.group("number")) if is_ordered else 1,
                match.group("text").strip(),
            )
            continue

        if lists and not has_blank_line:
            # The text of an item that goes on in the next line
            lists[-1]["items"][-1]["text"] += "\n" + stripped
            continue

        if lists:
            lists.clear()
        has_blank_line = False
        paragraph.append(stripped)

    flush_paragraph()
    return nodes


# -------------------------------------------------------------------------------------------------
# Inline formatting
# -------------------------------------------------------------------------------------------------


def _restore_escapes(rich_text: RichText) -> RichText:
    """
    Turn the characters that stood for an escaped one back into it, in all the text of a rich text
    (and in the addresses of its links)
    :param rich_text: The rich text
    :return: The rich text
    """

    if isinstance(rich_text, str):
        return _PLACEHOLDER_REGEX.sub(
            lambda match: _PLACEHOLDER_TO_ESCAPE[match.group(0)], rich_text
        )
    if isinstance(rich_text, list):
        return [_restore_escapes(item) for item in rich_text]

    restored = dict(rich_text)
    restored["text"] = _restore_escapes(rich_text["text"])
    if "url" in restored:
        restored["url"] = _restore_escapes(restored["url"])
    return restored


def _normalize(pieces: list[RichText]) -> RichText:
    """
    Join the pieces of a rich text: the strings that follow each other are one, and the lists in a
    list are part of it
    :param pieces: The pieces
    :return: The rich text: a string if it has no formatting
    """

    flat: list[RichText] = []
    for piece in pieces:
        for item in piece if isinstance(piece, list) else [piece]:
            if isinstance(item, str):
                if not item:
                    continue
                if flat and isinstance(flat[-1], str):
                    flat[-1] += item
                    continue
            flat.append(item)

    if not flat:
        return ""

    return flat[0] if len(flat) == 1 else flat


def _get_reddit_url(url: str) -> str:
    """
    Get the full address of a link of reddit's markdown ([text](/r/onepiece))
    :param url: The address
    :return: The address
    """

    return c.REDDIT_BASE_URL + url if url.startswith("/") else url


def _trim_url(url: str) -> str:
    """
    Take from the end of an address what is not part of it, but of the sentence it is in: the
    punctuation, and the brackets that it doesn't open
    :param url: What was found, until the next space
    :return: The address
    """

    while url:
        last = url[-1]
        if last in _URL_TRAILING_CHARACTERS:
            url = url[:-1]
        elif last in _URL_CLOSERS and url.count(_URL_CLOSERS[last]) < url.count(last):
            url = url[:-1]
        else:
            break

    return url


def _parse_inline(text: str, allow_links: bool = True) -> RichText:
    """
    Turn the formatting of reddit's markdown in a text into rich text
    :param text: The text
    :param allow_links: If links are made. They are not inside the text of a link
    :return: The rich text
    """

    pieces: list[RichText] = []
    position = 0
    # The next place where each of the ways of formatting is (None if there is no more of it),
    # which is looked for again only when the text has gone past it
    matches: dict[str, re.Match | None] = {}

    while position < len(text):
        found = None
        for name, pattern in _INLINE_PATTERNS:
            if not allow_links and name in _LINK_PATTERN_NAMES:
                continue

            if name not in matches or (
                matches[name] is not None and matches[name].start() < position
            ):
                matches[name] = pattern.search(text, position)

            match = matches[name]
            if match and (found is None or match.start() < found[1].start()):
                found = (name, match)

        if found is None:
            break

        name, match = found
        end = match.end()

        if name == "url":
            url = _trim_url(match.group(0))
            if len(url) <= len("https://"):
                # Nothing is after the protocol: it is not an address
                pieces.append(text[position:end])
                position = end
                continue
            end = match.start() + len(url)

        pieces.append(text[position : match.start()])
        position = end

        match name:
            case "media":
                continue
            case "spoiler":
                pieces.append(spoiler(_parse_inline(match.group(1), allow_links)))
            case "link":
                pieces.append(
                    link(_parse_inline(match.group(1), False), _get_reddit_url(match.group(2)))
                )
            case "angle_link":
                pieces.append(link(get_link_text(match.group(1)), match.group(1)))
            case "url":
                pieces.append(link(get_link_text(url), url))
            case "code":
                pieces.append(code(match.group(1)))
            case "bold_italic":
                pieces.append(bold(italic(_parse_inline(match.group(2), allow_links))))
            case "bold":
                pieces.append(bold(_parse_inline(match.group(2), allow_links)))
            case "strike":
                pieces.append(strikethrough(_parse_inline(match.group(1), allow_links)))
            case "italic":
                inner = match.group(1) if match.group(1) is not None else match.group(2)
                pieces.append(italic(_parse_inline(inner, allow_links)))
            case "reddit_name":
                kind, name_text = match.group(1), match.group(2)
                pieces.append(
                    link(f"{kind}/{name_text}", f"{c.REDDIT_BASE_URL}/{kind}/{name_text}")
                )
            case "superscript":
                inner = match.group(1) if match.group(1) is not None else match.group(2)
                pieces.append(superscript(_parse_inline(inner, allow_links)))

    pieces.append(text[position:])
    return _normalize(pieces)


def _render(text: str, hide_everything: bool) -> RichText:
    """
    Turn a piece of text into rich text
    :param text: The text, as it was written but for what _protect_text does and the spoilers that
    _balance_spoilers closes
    :param hide_everything: If a spoiler hides everything (the post is marked as a spoiler)
    :return: The rich text, empty if there is nothing in it
    """

    if hide_everything:
        # A spoiler inside a spoiler: the text of it is shown, the one around it hides it
        text = _remove_spoilers(text)

    rich_text = _restore_escapes(_parse_inline(text))

    if rich_text in ("", []):
        return ""
    return spoiler(rich_text) if hide_everything else rich_text


# -------------------------------------------------------------------------------------------------
# Blocks
# -------------------------------------------------------------------------------------------------


def _to_blocks(nodes: list[dict], hide_everything: bool) -> list[dict]:
    """
    Make the blocks of a rich message of some nodes
    :param nodes: The nodes (see _parse_nodes), with their spoilers balanced
    :param hide_everything: If a spoiler hides everything (the post is marked as a spoiler)
    :return: The blocks. What has no text is left out
    """

    blocks: list[dict] = []

    for node in nodes:
        kind = node["kind"]

        if kind == "paragraph":
            if text := _render(node["text"], hide_everything):
                blocks.append(paragraph_block(text))

        elif kind == "heading":
            # The title of the post is the biggest heading (H1)
            if text := _render(node["text"], hide_everything):
                blocks.append(heading_block(text, min(node["level"] + 1, 6)))

        elif kind == "list":
            items = []
            for item in node["items"]:
                item_blocks = []
                if text := _render(item["text"], hide_everything):
                    item_blocks.append(paragraph_block(text))
                item_blocks.extend(_to_blocks(item["children"], hide_everything))
                if item_blocks:
                    items.append(item_blocks)

            if items:
                blocks.append(list_block(items, node["is_ordered"], node["start"]))

        elif kind == "quote":
            if inner := _to_blocks(node["children"], hide_everything):
                blocks.append(quote_block(inner))

        elif kind == "code":
            text = node["text"]
            blocks.append(
                preformatted_block(spoiler(text) if hide_everything else text, node["language"])
            )

        elif kind == "divider":
            blocks.append(divider_block())

        elif kind == "table":
            rows = [
                [
                    table_cell(
                        _render(cell["text"], hide_everything), cell["header"], cell["align"]
                    )
                    for cell in row
                ]
                for row in node["rows"]
            ]
            blocks.append(table_block(rows))

    return blocks


def _tidy_dividers(blocks: list[dict]) -> list[dict]:
    """
    Take out the lines between the parts that don't separate anything: the ones at the start and
    at the end of the text, and the ones that follow each other
    :param blocks: The blocks
    :return: The blocks
    """

    tidy: list[dict] = []
    for block in blocks:
        if block["type"] == "divider" and (not tidy or tidy[-1]["type"] == "divider"):
            continue
        tidy.append(block)

    while tidy and tidy[-1]["type"] == "divider":
        tidy.pop()

    return tidy


def reddit_markdown_to_blocks(text: str | None, hide_everything: bool = False) -> list[dict]:
    """
    Turn the text of a reddit post into the blocks of a rich message
    :param text: The text, in reddit's markdown
    :param hide_everything: If all of it is hidden by a spoiler (the post is marked as a spoiler)
    :return: The blocks, empty if the post has no text. They are not cut to a size: see
    rich_message_utils.limit_blocks
    """

    text = clean_reddit_text(text)[:MAX_SOURCE_LENGTH]
    if not text:
        return []

    nodes = _parse_nodes(text.split("\n"))
    for leaf in _iter_leaves(nodes):
        leaf["text"] = _protect_text(leaf["text"])
    _balance_spoilers(nodes)

    return _tidy_dividers(_to_blocks(nodes, hide_everything))
