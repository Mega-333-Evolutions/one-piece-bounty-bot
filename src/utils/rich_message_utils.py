"""
Rich messages: headings, slideshows of photos and videos, lists, tables, blocks that open and close
("Show Description"), buttons between the paragraphs and so on, in one message (Telegram added them
in 2026). Telethon sends them over MTProto, like all the other messages of the bot, from version
1.45, the first that has the block of buttons (1.44 has the rest of the blocks, and not that one).

This file is where a rich message is described: the functions that make its text and its blocks
(plain dicts, in the shape of the types that Telegram documents at
https://core.telegram.org/bots/api#inputrichblock, which is only how the message is written down),
and the ones that measure them and cut them to the size that a message can have. Sending it is the
work of context.bot.send_rich_message (src/tg_compat/rich.py), which turns them into the objects
that Telethon sends through MTProto and uploads the files that they show.
"""

from __future__ import annotations

# What a RichText is: a plain string, a list of RichText, or a dict with a "type" (bold, url...)
RichText = str | list | dict

# The most characters that the text of a rich message can have (what Telegram says of the messages
# that it takes in its visual editor, which are the ones that the bot sends)
MESSAGE_CHARACTER_LIMIT = 32768

ELLIPSIS = "…"

# The colours that the button of a message can have. Telegram takes no other for a button that
# opens a link ("link", which is a button without borders, is only for the ones that call the bot)
BUTTON_STYLES = ("primary", "danger", "success")

# Where the text of a cut stops, if there is a space this near to the end of it (as part of what is
# cut), so that a word is not left in half
_WORD_BOUNDARY_RATIO = 0.7


# -------------------------------------------------------------------------------------------------
# Rich text
# -------------------------------------------------------------------------------------------------


def bold(text: RichText) -> dict:
    """Bold text"""
    return {"type": "bold", "text": text}


def italic(text: RichText) -> dict:
    """Italic text"""
    return {"type": "italic", "text": text}


def strikethrough(text: RichText) -> dict:
    """Strikethrough text"""
    return {"type": "strikethrough", "text": text}


def code(text: RichText) -> dict:
    """Monospace text"""
    return {"type": "code", "text": text}


def spoiler(text: RichText) -> dict:
    """Text hidden behind Telegram's own spoiler"""
    return {"type": "spoiler", "text": text}


def superscript(text: RichText) -> dict:
    """Superscript text"""
    return {"type": "superscript", "text": text}


def link(text: RichText, url: str) -> dict:
    """Text that opens a link"""
    return {"type": "url", "text": text, "url": url}


def inline_button(text: str, callback_data: str, style: str | None = None) -> dict:
    """
    A small button inside a text, like the "new" and "beta" ones that a menu puts after the name of a
    function: it is as tall as the line, has the colour that it is given, and calls the bot when
    it is tapped (the bot answers with a notice at the top of the chat)
    :param text: What the button says (plain text, Telegram takes no formatting in it)
    :param callback_data: What the bot gets when it is tapped (1 to 64 bytes)
    :param style: The colour (one of BUTTON_STYLES), None for the one that Telegram gives a button
    :return: The text
    """

    button = {"text": text, "callback_data": callback_data}
    if style:
        button["style"] = style
    return {"type": "button", "button": button}


def inline_link_button(text: str, url: str, style: str | None = None) -> dict:
    """
    A small button inside a text that opens a link (<tg-button type="url" url="...">): as tall as the
    line, with the colour that it is given, and no more than that is needed to send it. With no colour
    it has the one that Telegram gives a button of this kind (the light blue of the flair), which is
    not the one that it gives a button of a row of buttons (buttons_block): that one is grey
    :param text: What the button says (plain text, Telegram takes no formatting in it)
    :param url: The link that it opens
    :param style: The colour (one of BUTTON_STYLES), None for the one that Telegram gives a button
    :return: The text
    """

    button = {"text": text, "url": url}
    if style:
        button["style"] = style
    return {"type": "button", "button": button}


# -------------------------------------------------------------------------------------------------
# Blocks
# -------------------------------------------------------------------------------------------------


def heading_block(text: RichText, size: int = 1) -> dict:
    """
    A heading
    :param text: The text
    :param size: 1 (the biggest, H1) to 6 (the smallest)
    :return: The block
    """

    return {"type": "heading", "text": text, "size": size}


def paragraph_block(text: RichText) -> dict:
    """A paragraph of text"""
    return {"type": "paragraph", "text": text}


def preformatted_block(text: RichText, language: str | None = None) -> dict:
    """
    A block of code: monospace, with the lines and the spaces as they are
    :param text: The text
    :param language: The programming language of the text
    :return: The block
    """

    block = {"type": "pre", "text": text}
    if language:
        block["language"] = language
    return block


def divider_block() -> dict:
    """A line that separates what is above it from what is below it"""
    return {"type": "divider"}


def _with_caption(block: dict, caption: RichText | None) -> dict:
    """
    Add the caption to a block of media, if there is one
    :param block: The block
    :param caption: The caption
    :return: The block
    """

    if caption:
        block["caption"] = {"text": caption}
    return block


def photo_block(media: str, has_spoiler: bool = False, caption: RichText | None = None) -> dict:
    """
    A photo
    :param media: The address of the photo (for Telegram to get it), or the reference to a file
    that is uploaded with the message (see get_attach_reference)
    :param has_spoiler: If the photo is covered by the spoiler of Telegram
    :param caption: The caption of the photo
    :return: The block
    """

    photo = {"type": "photo", "media": media}
    if has_spoiler:
        photo["has_spoiler"] = True

    return _with_caption({"type": "photo", "photo": photo}, caption)


def video_block(
    media: str,
    width: int | None = None,
    height: int | None = None,
    duration: int | None = None,
    has_spoiler: bool = False,
    caption: RichText | None = None,
) -> dict:
    """
    A video (one that can be watched while it is downloaded)
    :param media: The address of the video, or the reference to a file that is uploaded with the
    message
    :param width: The width of the video
    :param height: The height of the video
    :param duration: The duration of the video, in seconds
    :param has_spoiler: If the video is covered by the spoiler of Telegram
    :param caption: The caption of the video
    :return: The block
    """

    video = {"type": "video", "media": media, "supports_streaming": True}
    if width and height:
        video["width"] = int(width)
        video["height"] = int(height)
    if duration:
        video["duration"] = int(duration)
    if has_spoiler:
        video["has_spoiler"] = True

    return _with_caption({"type": "video", "video": video}, caption)


def animation_block(
    media: str,
    width: int | None = None,
    height: int | None = None,
    duration: int | None = None,
    has_spoiler: bool = False,
    caption: RichText | None = None,
) -> dict:
    """
    An animation (a GIF, or a video without sound that plays by itself)
    :param media: The address of the animation, or the reference to a file that is uploaded with
    the message
    :param width: The width of the animation
    :param height: The height of the animation
    :param duration: The duration of the animation, in seconds
    :param has_spoiler: If the animation is covered by the spoiler of Telegram
    :param caption: The caption of the animation
    :return: The block
    """

    animation = {"type": "animation", "media": media}
    if width and height:
        animation["width"] = int(width)
        animation["height"] = int(height)
    if duration:
        animation["duration"] = int(duration)
    if has_spoiler:
        animation["has_spoiler"] = True

    return _with_caption({"type": "animation", "animation": animation}, caption)


def slideshow_block(blocks: list[dict]) -> dict:
    """
    A slideshow: media that is swiped through
    :param blocks: The blocks of media
    :return: The block
    """

    return {"type": "slideshow", "blocks": blocks}


def quote_block(blocks: list[dict], credit: RichText | None = None) -> dict:
    """
    A quote
    :param blocks: The blocks of the quote
    :param credit: The author of the quote, if it says one
    :return: The block
    """

    block = {"type": "blockquote", "blocks": blocks}
    if credit:
        block["credit"] = credit
    return block


def details_block(summary: RichText, blocks: list[dict], is_open: bool = False) -> dict:
    """
    A block that opens and closes: the summary is always there, and what it hides is shown when it
    is tapped ("Show Description")
    :param summary: What is always shown
    :param blocks: What it hides
    :param is_open: If it is open when the message is shown
    :return: The block
    """

    block = {"type": "details", "summary": summary, "blocks": blocks}
    if is_open:
        block["is_open"] = True
    return block


def list_block(
    items: list[list[dict]], is_ordered: bool = False, start: int = 1, label_type: str = "1"
) -> dict:
    """
    A list
    :param items: The blocks of every item (a paragraph, and the list that is inside it if it has
    one)
    :param is_ordered: If the items have a number
    :param start: The number of the first item, if they have
    :param label_type: What the numbers are: "1" (1, 2, 3), "a" or "A" (letters), "i" or "I"
    (Roman numerals)
    :return: The block
    """

    list_items = []
    for number, blocks in enumerate(items, start):
        item: dict = {"blocks": blocks}
        if is_ordered:
            item["value"] = number
            item["type"] = label_type
        list_items.append(item)

    return {"type": "list", "items": list_items}


def table_cell(text: RichText | None, is_header: bool = False, align: str = "left") -> dict:
    """
    A cell of a table
    :param text: The text of the cell
    :param is_header: If it is the cell of a header
    :param align: Where the text is in the cell: left, center or right
    :return: The cell
    """

    cell: dict = {"text": text if text else "", "align": align}
    if is_header:
        cell["is_header"] = True
    return cell


def table_block(
    rows: list[list[dict]], caption: RichText | None = None, is_bordered: bool = True
) -> dict:
    """
    A table
    :param rows: The cells of every row (see table_cell)
    :param caption: The caption of the table
    :param is_bordered: If the table has borders
    :return: The block
    """

    block: dict = {"type": "table", "cells": rows}
    if is_bordered:
        block["is_bordered"] = True
    if caption:
        block["caption"] = caption
    return block


def buttons_block(
    buttons: list[tuple[str, str]], align: str = "center", style: str | None = None
) -> dict:
    """
    A row of buttons that open a link
    :param buttons: (the text of the button, the link it opens)
    :param align: Where the buttons are: left, center or right
    :param style: The colour of the buttons (one of BUTTON_STYLES), None for the one that Telegram
    gives them
    :return: The block
    """

    items = []
    for text, url in buttons:
        button = {"text": text, "url": url}
        if style:
            button["style"] = style
        items.append(button)

    return {"type": "buttons", "buttons": items, "align": align}


# -------------------------------------------------------------------------------------------------
# Measuring
# -------------------------------------------------------------------------------------------------


def get_text_length(text: RichText | None) -> int:
    """
    Count the characters that a text shows
    :param text: The text
    :return: The characters (the address of a link is not shown, so it is not counted)
    """

    if not text:
        return 0
    if isinstance(text, str):
        return len(text)
    if isinstance(text, list):
        return sum(get_text_length(part) for part in text)
    if text.get("type") == "button":  # (what it says is in the button, not in the text)
        return get_text_length((text.get("button") or {}).get("text"))

    return get_text_length(text.get("text"))


def _get_block_length(block: dict) -> int:
    """
    Count the characters that a block shows, with the ones of the blocks that it has inside
    :param block: The block
    :return: The characters
    """

    total = get_text_length(block.get("text")) + get_text_length(block.get("summary"))
    total += get_text_length(block.get("credit"))

    caption = block.get("caption")
    total += get_text_length(caption.get("text") if isinstance(caption, dict) else caption)

    total += get_blocks_length(block.get("blocks") or [])
    for item in block.get("items") or []:
        total += get_blocks_length(item.get("blocks") or [])
    for row in block.get("cells") or []:
        total += sum(get_text_length(cell.get("text")) for cell in row)
    for button in block.get("buttons") or []:
        total += get_text_length(button.get("text"))

    return total


def get_blocks_length(blocks: list[dict]) -> int:
    """
    Count the characters that some blocks show
    :param blocks: The blocks
    :return: The characters
    """

    return sum(_get_block_length(block) for block in blocks)


# -------------------------------------------------------------------------------------------------
# Cutting
# -------------------------------------------------------------------------------------------------


def _cut_text_parts(text: RichText, max_length: int) -> tuple[RichText, int]:
    """
    Keep the first characters of a text, with all the formatting that they have (a spoiler that is
    cut is still a spoiler: the text that is left is hidden as the whole of it was)
    :param text: The text
    :param max_length: The most characters to keep
    :return: The text that is kept, and how many characters it has
    """

    if isinstance(text, str):
        if len(text) <= max_length:
            return text, len(text)

        kept = text[:max_length]
        space = max(kept.rfind(" "), kept.rfind("\n"))
        if space >= max_length * _WORD_BOUNDARY_RATIO:
            kept = kept[:space]
        kept = kept.rstrip()
        return kept, len(kept)

    if isinstance(text, list):
        parts: list[RichText] = []
        used = 0
        for part in text:
            if used >= max_length:
                break
            kept, length = _cut_text_parts(part, max_length - used)
            if length:
                parts.append(kept)
            used += length
        return parts, used

    if text.get("type") == "button":  # (a button is kept whole or not at all)
        length = get_text_length(text)
        return (text, length) if length <= max_length else ("", 0)

    kept, length = _cut_text_parts(text.get("text"), max_length)
    return {**text, "text": kept}, length


def cut_text(text: RichText, max_length: int) -> RichText:
    """
    Cut a text that is too long
    :param text: The text
    :param max_length: The most characters that it can have (the ellipsis that says that it was
    cut included)
    :return: The text, with an ellipsis at its end if it was cut. Empty if nothing of it fits
    """

    if get_text_length(text) <= max_length:
        return text
    if max_length < 2:
        return ""

    kept, length = _cut_text_parts(text, max_length - len(ELLIPSIS))
    if not length:
        return ""

    return [kept, ELLIPSIS]


def _cut_block(block: dict, max_length: int) -> tuple[dict | None, bool]:
    """
    Cut a block that has more characters than fit
    :param block: The block
    :param max_length: The most characters that it can have
    :return: The block that is left, None if nothing of it fits, and if what is left ends with an
    ellipsis (the text of a block that was cut says that it was)
    """

    kind = block.get("type")

    if kind in ("paragraph", "heading", "pre"):
        text = cut_text(block.get("text"), max_length)
        return ({**block, "text": text}, True) if get_text_length(text) else (None, False)

    if kind in ("blockquote", "details"):
        blocks, has_ellipsis = _cut_blocks(block.get("blocks") or [], max_length)
        return ({**block, "blocks": blocks}, has_ellipsis) if blocks else (None, False)

    if kind == "list":
        items: list[dict] = []
        has_ellipsis = False
        for item in block.get("items") or []:
            length = get_blocks_length(item.get("blocks") or [])
            if length <= max_length:
                items.append(item)
                max_length -= length
                continue

            blocks, has_ellipsis = _cut_blocks(item.get("blocks") or [], max_length)
            if blocks:
                items.append({**item, "blocks": blocks})
            break

        return ({**block, "items": items}, has_ellipsis) if items else (None, False)

    if kind == "table":
        rows: list[list[dict]] = []
        for row in block.get("cells") or []:
            length = sum(get_text_length(cell.get("text")) for cell in row)
            if length > max_length:
                break
            rows.append(row)
            max_length -= length

        return ({**block, "cells": rows}, False) if rows else (None, False)

    return None, False


def _cut_blocks(blocks: list[dict], max_length: int) -> tuple[list[dict], bool]:
    """
    Cut some blocks: the ones that fit are kept, the one that doesn't is cut, and the others are
    left out
    :param blocks: The blocks
    :param max_length: The most characters that they can have
    :return: The blocks that are left, and if the last of them ends with an ellipsis. Whether
    something was cut is for whoever calls it to see (the blocks have fewer characters)
    """

    kept: list[dict] = []
    for block in blocks:
        length = _get_block_length(block)
        if length <= max_length:
            kept.append(block)
            max_length -= length
            continue

        cut, has_ellipsis = _cut_block(block, max_length)
        if cut is not None:
            kept.append(cut)
        return kept, has_ellipsis

    return kept, False


def limit_blocks(blocks: list[dict], max_length: int) -> list[dict]:
    """
    Cut some blocks to the characters that they are let to have: what comes first is kept, the
    block that doesn't fit is cut at the end of a word, and what comes after it is left out. An
    ellipsis says that it was cut
    :param blocks: The blocks
    :param max_length: The most characters that they can have, the ellipsis included
    :return: The blocks (the same ones if they fit)
    """

    if get_blocks_length(blocks) <= max_length:
        return blocks
    if max_length < 2:
        return []

    kept, has_ellipsis = _cut_blocks(blocks, max_length - len(ELLIPSIS))
    if kept and not has_ellipsis:
        # Whole blocks were left out, so none of the ones that are left says it
        kept = [*kept, paragraph_block(ELLIPSIS)]

    return kept
