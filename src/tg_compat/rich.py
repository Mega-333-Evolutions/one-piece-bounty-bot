"""
Rich messages, sent through Telethon (MTProto) like everything else the bot sends: a heading, a
slideshow of photos and videos, a block that opens and closes, lists, tables, a button between the
paragraphs and so on, all of them in one message.

The message is described with plain dicts (rich_message_utils.py has the functions that make them,
and their shape is the one of the "InputRichBlock" types that Telegram documents for its Bot API,
https://core.telegram.org/bots/api#inputrichblock, which is only how the blocks are written down:
nothing here talks to the Bot API). This file turns them into what MTProto takes (the PageBlock and
RichText objects of Telethon 1.45 or newer, which sendMessage takes in its rich_message field),
uploads the pictures and the videos, and sends the message.

Everything is uploaded from files: Telegram is never asked to get a media from an address, because
how long that takes (or whether it can be done at all) is not up to the bot.

It raises the errors of error.py, as every method of Bot does, and these are the ones to know:
- BadRequest: Telegram does not take the message (or one of its files). Nothing was sent. When
  the message comes with shorter versions of itself (retry_blocks), they are tried one after the
  other first, with the files that were already uploaded
- TimedOut, NetworkError: Telegram could not be reached, or did not answer. A file that was being
  uploaded is not a message, so nothing was sent if the files were what failed. The request that
  sends the message is repeated once with the same random_id, which Telegram does not send twice
- RetryAfter, Forbidden: as for any other message
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
from typing import NamedTuple

from telethon import errors as tl_errors
from telethon.tl import functions, types

from .error import BadRequest, TimedOut

logger = logging.getLogger(__name__)

# How a block says that a media is a file that is uploaded with the message
ATTACH_PREFIX = "attach://"

# The seconds that a file may take to upload: these, and some more for every MB that it has. The
# upload of a video goes on for a while, so what is limited is that it never gets there at all
UPLOAD_BASE_TIMEOUT_SECONDS = 120
UPLOAD_SECONDS_PER_MB = 5

# The seconds that a request to Telegram (not an upload) may take. Telethon repeats the requests
# that fail by itself, so this is the time that all of its tries may take
REQUEST_TIMEOUT_SECONDS = 120

# How many times the request that sends the message is made when Telegram doesn't answer it. It is
# the same request every time, with the same random_id, and Telegram does not send a message twice
# for a random_id: if the first one got to it and only the answer was lost, nothing is repeated
SEND_ATTEMPTS = 2

# The most bytes that the data of a button can have (what Telegram sends to the bot when it is tapped)
MAX_CALLBACK_DATA_BYTES = 64

# What a RichText is: a plain string, a list of RichText, or a dict with a "type" (bold, url...)
RichText = str | list | dict

# The kinds of a media of a block
PHOTO = "photo"
VIDEO = "video"
ANIMATION = "animation"


class _NeverMatches(Exception):
    """Placeholder used when an expected Telethon error class can't be found."""


# Looked up and not imported by name: if a Telethon version renames it, the clause that has it
# never matches, instead of raising an AttributeError while the error is being handled
_MessageIdInvalidError = getattr(tl_errors, "MessageIdInvalidError", _NeverMatches)


# What a Telethon needs to send a rich message, which only the newest ones have
_REQUIRED_TYPES = (
    "InputRichMessage",
    "PageBlockHeading1",
    "PageBlockParagraph",
    "PageBlockPhoto",
    "PageBlockVideo",
    "PageBlockSlideshow",
    "PageBlockBlockquoteBlocks",
    "PageBlockDetails",
    "PageBlockList",
    "PageBlockOrderedList",
    "PageListItemText",
    "PageListItemBlocks",
    "PageListOrderedItemText",
    "PageListOrderedItemBlocks",
    "PageBlockPreformatted",
    "PageBlockDivider",
    "PageBlockTable",
    "PageTableRow",
    "PageTableCell",
    "PageBlockButtonRow",
    "PageButton",
    "RichButtonStyle",
    "InlineButtonTypeUrl",
    "InlineButtonTypeCallback",
    "TextButton",
    "PageCaption",
    "TextSpoiler",
)


def check_telethon_supports_rich_messages() -> None:
    """
    Check that the Telethon that is installed has rich messages (1.45 or newer does). The bot
    starts with an older one too, where its posts are sent as they were before the rich messages
    :return: None
    :raises BadRequest: If it doesn't
    """

    missing = [name for name in _REQUIRED_TYPES if not hasattr(types, name)]
    send_parameters = functions.messages.SendMessageRequest.__init__.__code__.co_varnames
    if "rich_message" not in send_parameters:
        missing.append("SendMessageRequest.rich_message")

    if missing:
        raise BadRequest(
            "This Telethon has no rich messages (it needs 1.45 or newer, and is missing "
            + ", ".join(missing)
            + ")"
        )


class RichMessageFile(NamedTuple):
    """A file that goes with a rich message, which refers to it as attach://<name>"""

    name: str
    path: str
    file_name: str | None = None
    content_type: str | None = None
    # The picture that Telegram shows of a video or a GIF before it plays (a JPEG of 320 pixels at
    # most and 200 KB at most). A video that has none is a blank block until it is downloaded
    thumbnail_path: str | None = None


class MediaSpec(NamedTuple):
    """A media that a block refers to, and what its block says about it"""

    reference: str
    kind: str
    width: int | None = None
    height: int | None = None
    duration: int | None = None


class UploadedMedia(NamedTuple):
    """A media that Telegram has: the object that the message sends (an InputPhoto or an
    InputDocument), and the id that its block has to say"""

    kind: str
    id: int
    input: types.InputPhoto | types.InputDocument


def get_attach_reference(name: str) -> str:
    """
    Get how a block refers to a file that is uploaded with the message
    :param name: The name of the file (RichMessageFile.name)
    :return: The reference
    """

    return f"{ATTACH_PREFIX}{name}"


def get_attach_name(reference: str) -> str | None:
    """
    Get the name of the file that a block refers to
    :param reference: The reference (see get_attach_reference)
    :return: The name of the file, None if the reference is not one of a file that is uploaded
    """

    if not reference.startswith(ATTACH_PREFIX):
        return None
    return reference[len(ATTACH_PREFIX) :]


# -------------------------------------------------------------------------------------------------
# The text
# -------------------------------------------------------------------------------------------------


def _get_text_styles() -> dict:
    """The RichText that each style of a text is (looked up when it is needed: a Telethon that is
    too old for rich messages has no TextSpoiler, and the bot has to start all the same)"""
    return {
        "bold": types.TextBold,
        "italic": types.TextItalic,
        "strikethrough": types.TextStrike,
        "code": types.TextFixed,
        "spoiler": types.TextSpoiler,
        "superscript": types.TextSuperscript,
    }


def to_rich_text(text: RichText | None) -> types.TypeRichText:
    """
    Turn a text of a block into the RichText of MTProto
    :param text: A string, a list of texts, or a dict with a type (bold, italic, strikethrough,
    code, spoiler, superscript, url, which also has the address, or button, which has a button)
    :return: The RichText. TextEmpty if there is nothing in the text
    :raises BadRequest: If the text is not one that is known
    """

    if text is None or text == "" or text == []:
        return types.TextEmpty()

    if isinstance(text, str):
        return types.TextPlain(text)

    if isinstance(text, list):
        parts = [to_rich_text(part) for part in text]
        parts = [part for part in parts if not isinstance(part, types.TextEmpty)]
        if not parts:
            return types.TextEmpty()
        return parts[0] if len(parts) == 1 else types.TextConcat(parts)

    if isinstance(text, dict):
        kind = text.get("type")
        if kind == "button":  # (what it says is in the button, which is not a text with a "text")
            return _get_text_button(text.get("button") or {})

        inner = to_rich_text(text.get("text"))
        if isinstance(inner, types.TextEmpty):
            return inner

        if kind == "url":
            return types.TextUrl(text=inner, url=text["url"], webpage_id=0)
        styles = _get_text_styles()
        if kind in styles:
            return styles[kind](inner)

        raise BadRequest(f"Unknown type of rich text: {kind}")

    raise BadRequest(f"Unknown rich text: {type(text).__name__}")


def _get_text_button(button: dict) -> types.TextButton:
    """
    Get a button that is inside a text (like the small "new" and "beta" ones of a menu)
    :param button: The button: its text, its colour (style) and what happens when it is tapped. Only
    the one that calls the bot (callback_data, 1 to 64 bytes) and the one that opens a link (url)
    are known
    :return: The button
    :raises BadRequest: If it has no text, or no known thing to do, or data that Telegram would not take
    """

    label = to_rich_text(button.get("text"))
    if isinstance(label, types.TextEmpty):
        raise BadRequest("A button inside a text has no text")

    if button.get("callback_data") is not None:
        data = str(button["callback_data"]).encode("utf-8")
        if not 1 <= len(data) <= MAX_CALLBACK_DATA_BYTES:
            raise BadRequest(
                f"The data of a button must have 1 to {MAX_CALLBACK_DATA_BYTES} bytes, not {len(data)}"
            )
        button_type: types.TypeInlineButtonType = types.InlineButtonTypeCallback(data=data)
    elif button.get("url"):
        button_type = types.InlineButtonTypeUrl(url=button["url"])
    else:
        raise BadRequest("A button inside a text has nothing to do (no callback_data and no url)")

    return types.TextButton(
        text=label, type=button_type, style=_get_button_style(button.get("style"))
    )


def _get_caption(block: dict) -> types.PageCaption:
    """
    Get the caption of a block of media
    :param block: The block
    :return: The caption (an empty one if the block has none)
    """

    caption = block.get("caption") or {}
    return types.PageCaption(text=to_rich_text(caption.get("text")), credit=types.TextEmpty())


# -------------------------------------------------------------------------------------------------
# The blocks
# -------------------------------------------------------------------------------------------------


def _get_heading(size: int):
    """The PageBlock that a heading of a size is (H1, the biggest, to H6)"""
    return {
        1: types.PageBlockHeading1,
        2: types.PageBlockHeading2,
        3: types.PageBlockHeading3,
        4: types.PageBlockHeading4,
        5: types.PageBlockHeading5,
        6: types.PageBlockHeading6,
    }.get(size)


def _get_media_spec(block: dict) -> MediaSpec | None:
    """
    Get the media that a block of media refers to
    :param block: A block
    :return: The media, None if the block is not a block of media
    """

    kind = block.get("type")
    if kind not in (PHOTO, VIDEO, ANIMATION):
        return None

    media = block.get(kind) or {}
    return MediaSpec(
        reference=media.get("media", ""),
        kind=kind,
        width=media.get("width"),
        height=media.get("height"),
        duration=media.get("duration"),
    )


def _get_inner_blocks(block: dict) -> list[dict]:
    """
    Get the blocks that a block has inside (a slideshow, a quote, a block that opens and closes,
    the items of a list)
    :param block: A block
    :return: The blocks, empty if it has none
    """

    inner = list(block.get("blocks") or [])
    for item in block.get("items") or []:
        inner.extend(item.get("blocks") or [])
    return inner


def find_media(blocks: list[dict]) -> list[MediaSpec]:
    """
    Find the media that the blocks of a message refer to, in the order of the message
    :param blocks: The blocks
    :return: The media, each of them once
    """

    specs: list[MediaSpec] = []
    for block in blocks:
        spec = _get_media_spec(block)
        found = [spec] if spec is not None else find_media(_get_inner_blocks(block))
        for item in found:
            if all(existing.reference != item.reference for existing in specs):
                specs.append(item)

    return specs


def _get_uploaded(uploaded: dict[str, UploadedMedia], reference: str) -> UploadedMedia:
    """
    Get the media that Telegram has for a reference of a block
    :param uploaded: The media that were uploaded, by reference
    :param reference: The reference of a block
    :return: The media
    :raises BadRequest: If it was not uploaded
    """

    if reference not in uploaded:
        raise BadRequest(f"The media {reference} is not a file that is uploaded with the message")
    return uploaded[reference]


def to_page_block(block: dict, uploaded: dict[str, UploadedMedia]) -> types.TypePageBlock:
    """
    Turn a block of a message into the PageBlock of MTProto
    :param block: The block (see rich_message_utils.py)
    :param uploaded: The media of the message, by the reference that the blocks have of them
    :return: The PageBlock
    :raises BadRequest: If the block is not one that is known, or has a media that was not uploaded
    """

    kind = block.get("type")

    if kind == "heading":
        heading = _get_heading(int(block.get("size") or 1))
        if heading is None:
            raise BadRequest(f"Unknown size of heading: {block.get('size')}")
        return heading(to_rich_text(block.get("text")))

    if kind == "paragraph":
        return types.PageBlockParagraph(to_rich_text(block.get("text")))

    if kind == PHOTO:
        photo = block[PHOTO]
        return types.PageBlockPhoto(
            photo_id=_get_uploaded(uploaded, photo["media"]).id,
            caption=_get_caption(block),
            spoiler=True if photo.get("has_spoiler") else None,
        )

    if kind in (VIDEO, ANIMATION):
        media = block[kind]
        # An animation is a video that plays by itself, on a loop
        return types.PageBlockVideo(
            video_id=_get_uploaded(uploaded, media["media"]).id,
            caption=_get_caption(block),
            autoplay=True if kind == ANIMATION else None,
            loop=True if kind == ANIMATION else None,
            spoiler=True if media.get("has_spoiler") else None,
        )

    if kind == "slideshow":
        return types.PageBlockSlideshow(
            items=[to_page_block(inner, uploaded) for inner in block.get("blocks") or []],
            caption=types.PageCaption(text=types.TextEmpty(), credit=types.TextEmpty()),
        )

    if kind == "blockquote":
        # What a quote says it is by is its caption
        return types.PageBlockBlockquoteBlocks(
            blocks=[to_page_block(inner, uploaded) for inner in block.get("blocks") or []],
            caption=to_rich_text(block.get("credit")),
        )

    if kind == "details":
        return types.PageBlockDetails(
            blocks=[to_page_block(inner, uploaded) for inner in block.get("blocks") or []],
            title=to_rich_text(block.get("summary")),
            open=True if block.get("is_open") else None,
        )

    if kind == "list":
        return _get_list(block, uploaded)

    if kind == "pre":
        return types.PageBlockPreformatted(
            text=to_rich_text(block.get("text")), language=block.get("language") or ""
        )

    if kind == "divider":
        return types.PageBlockDivider()

    if kind == "table":
        return types.PageBlockTable(
            title=to_rich_text(block.get("caption")),
            rows=[
                types.PageTableRow(cells=[_get_table_cell(cell) for cell in row])
                for row in block.get("cells") or []
            ],
            bordered=True if block.get("is_bordered") else None,
            striped=True if block.get("is_striped") else None,
        )

    if kind == "buttons":
        align = block.get("align") or "center"
        return types.PageBlockButtonRow(
            buttons=[
                types.PageButton(
                    text=to_rich_text(button["text"]),
                    type=types.InlineButtonTypeUrl(url=button["url"]),
                    style=_get_button_style(button.get("style")),
                )
                for button in block.get("buttons") or []
            ],
            align_left=True if align == "left" else None,
            align_center=True if align == "center" else None,
            align_right=True if align == "right" else None,
        )

    raise BadRequest(f"Unknown type of rich block: {kind}")


def _get_button_style(style: str | None) -> types.RichButtonStyle | None:
    """
    Get the colour of a button
    :param style: primary, danger or success (None for the one that Telegram gives a button)
    :return: The style
    :raises BadRequest: If it is not a colour that a button that opens a link can have
    """

    if style is None:
        return None
    if style == "primary":
        return types.RichButtonStyle(bg_primary=True)
    if style == "danger":
        return types.RichButtonStyle(bg_danger=True)
    if style == "success":
        return types.RichButtonStyle(bg_success=True)

    raise BadRequest(f"Unknown style of button: {style}")


def _get_table_cell(cell: dict) -> types.PageTableCell:
    """
    Get a cell of a table
    :param cell: The cell (see rich_message_utils.table_cell)
    :return: The cell. One that has no text is not shown
    """

    align = cell.get("align")
    return types.PageTableCell(
        header=True if cell.get("is_header") else None,
        align_center=True if align == "center" else None,
        align_right=True if align == "right" else None,
        text=to_rich_text(cell["text"]) if cell.get("text") else None,
    )


def _get_list(block: dict, uploaded: dict[str, UploadedMedia]):
    """
    Get a list. It is a list of numbers if its items have them
    :param block: The block
    :param uploaded: The media of the message, by the reference that the blocks have of them
    :return: The PageBlock
    """

    items = block.get("items") or []
    is_ordered = any("value" in item for item in items)

    page_items = []
    for item in items:
        blocks = item.get("blocks") or []
        # What the number of the item says, the way the old lists of Telegram have it
        number = f"{item['value']}." if is_ordered else None

        # An item that has nothing but a paragraph is the text of the item, as it is in a list that
        # someone makes in an app
        if len(blocks) == 1 and blocks[0].get("type") == "paragraph":
            text = to_rich_text(blocks[0].get("text"))
            page_items.append(
                types.PageListOrderedItemText(text=text, num=number)
                if is_ordered
                else types.PageListItemText(text=text)
            )
            continue

        page_blocks = [to_page_block(inner, uploaded) for inner in blocks]
        page_items.append(
            types.PageListOrderedItemBlocks(blocks=page_blocks, num=number)
            if is_ordered
            else types.PageListItemBlocks(blocks=page_blocks)
        )

    return (
        types.PageBlockOrderedList(items=page_items)
        if is_ordered
        else types.PageBlockList(items=page_items)
    )


def build_input_rich_message(
    blocks: list[dict], uploaded: dict[str, UploadedMedia]
) -> types.InputRichMessage:
    """
    Build the rich message that sendMessage takes
    :param blocks: The blocks of the message (see rich_message_utils.py)
    :param uploaded: The media that were uploaded, by the reference that the blocks have of them
    :return: The message, with the photos and the documents (the videos) that its blocks show
    :raises BadRequest: If a block is not one that is known, or has a media that was not uploaded
    """

    page_blocks = [to_page_block(block, uploaded) for block in blocks]
    photos = [media.input for media in uploaded.values() if media.kind == PHOTO]
    documents = [media.input for media in uploaded.values() if media.kind != PHOTO]

    return types.InputRichMessage(
        blocks=page_blocks, photos=photos or None, documents=documents or None
    )


# -------------------------------------------------------------------------------------------------
# The files
# -------------------------------------------------------------------------------------------------


def _get_document_media(
    input_file: types.TypeInputFile,
    file: RichMessageFile,
    spec: MediaSpec,
    thumbnail: types.TypeInputFile | None = None,
) -> types.InputMediaUploadedDocument:
    """
    Get what Telegram is told about a file that is a video or an animation
    :param input_file: The file, as it was uploaded
    :param file: The file
    :param spec: The media that it is, as its block says
    :param thumbnail: The picture that is shown of it before it plays, as it was uploaded
    :return: The media to upload
    """

    file_name = file.file_name or os.path.basename(file.path)
    mime_type = file.content_type or mimetypes.guess_type(file_name)[0] or "video/mp4"
    is_animation = spec.kind == ANIMATION

    attributes: list[types.TypeDocumentAttribute] = [types.DocumentAttributeFilename(file_name)]
    # A GIF is told to Telegram the way that TDLib tells it (it is what the Bot API does, and the GIFs
    # that it sends are GIFs): the mark of a GIF, and the attribute of video with its size and its
    # duration, and nothing more. In particular, NOT nosound_video: that flag is not "this video has no
    # sound", it is "show this as a video even if it has none", and with it Telegram takes the mark of a
    # GIF off the file (it showed "Video" for the GIFs of the posts, and said so in the log). A GIF has
    # no sound anyway (Telegram makes a GIF of a video that has none, unless it is told not to)
    if is_animation:
        attributes.append(types.DocumentAttributeAnimated())

    # A video that has no attribute of video is a file, which is not played where it is. What is
    # not known of the video is not left out for that: Telegram needs its size and its duration to
    # show it
    if mime_type.startswith("video/"):
        attributes.append(
            types.DocumentAttributeVideo(
                duration=float(spec.duration or 0),
                w=int(spec.width or 1),
                h=int(spec.height or 1),
                supports_streaming=None if is_animation else True,
            )
        )

    return types.InputMediaUploadedDocument(
        file=input_file,
        mime_type=mime_type,
        attributes=attributes,
        thumb=thumbnail,
    )


def _check_animation_mark(document: types.Document, spec: MediaSpec) -> None:
    """
    Say (in the log) when Telegram made a plain video of what was uploaded as an animation: its viewer
    says "Video" and not "GIF" for the document that has no mark of a GIF, whatever the block that
    shows it says. It is not a reason to not send the message
    :param document: The document that Telegram made
    :param spec: The media that it is, as its block says
    :return: None
    """

    if spec.kind != ANIMATION:
        return

    attributes = list(getattr(document, "attributes", None) or [])
    if any(isinstance(attribute, types.DocumentAttributeAnimated) for attribute in attributes):
        return

    logger.warning(
        "Telegram kept no mark of a GIF in the animation that was uploaded, it shows it as a video"
        f" (mime type {document.mime_type}, {document.size} bytes, attributes:"
        f" {', '.join(type(attribute).__name__ for attribute in attributes) or 'none'})"
    )


def _get_uploaded_from_result(result, spec: MediaSpec) -> UploadedMedia:
    """
    Get the media that Telegram made of a file that was uploaded
    :param result: What Telegram answers to messages.uploadMedia
    :param spec: The media that it is
    :return: The media
    :raises BadRequest: If Telegram did not make a media of it
    """

    if spec.kind == PHOTO:
        photo = getattr(result, "photo", None)
        if not isinstance(photo, types.Photo):
            raise BadRequest("Telegram did not take the photo")
        return UploadedMedia(
            PHOTO,
            photo.id,
            types.InputPhoto(
                id=photo.id, access_hash=photo.access_hash, file_reference=photo.file_reference
            ),
        )

    document = getattr(result, "document", None)
    if not isinstance(document, types.Document):
        raise BadRequest(f"Telegram did not take the {spec.kind}")

    _check_animation_mark(document, spec)
    return UploadedMedia(
        spec.kind,
        document.id,
        types.InputDocument(
            id=document.id,
            access_hash=document.access_hash,
            file_reference=document.file_reference,
        ),
    )


async def _upload_thumbnail(client, file: RichMessageFile) -> types.TypeInputFile | None:
    """
    Upload the picture that is shown of a video before it plays. It is not a reason to not send the
    video: without it the video is a blank block until it is downloaded, which is a lesser harm than
    a post that is not sent
    :param client: The Telethon client
    :param file: The file of the video
    :return: The picture, as it was uploaded. None if the video has none, or it could not be uploaded
    """

    if not file.thumbnail_path:
        return None

    try:
        return await asyncio.wait_for(
            client.upload_file(file.thumbnail_path, file_name=f"{file.name}-thumbnail.jpg"),
            REQUEST_TIMEOUT_SECONDS,
        )
    except Exception as error:  # (asyncio.TimeoutError, OSError, the errors of Telegram...)
        logger.warning(
            f"The picture of the media {file.name} could not be uploaded, it is sent without it:"
            f" {type(error).__name__}: {error}"
        )
        return None


async def _upload_media(client, peer, file: RichMessageFile, spec: MediaSpec) -> UploadedMedia:
    """
    Upload a file, and have Telegram make a media of it (which is not sent to the chat: the message
    that shows it is)
    :param client: The Telethon client
    :param peer: The chat that the message is for
    :param file: The file
    :param spec: The media that it is, as its block says
    :return: The media
    :raises BadRequest: If the file can't be read, or Telegram does not take it
    :raises TimedOut: If Telegram takes too long to take it
    """

    try:
        size = os.path.getsize(file.path)
    except OSError:
        raise BadRequest(f"The file of the media {file.name} can't be read") from None

    file_name = file.file_name or os.path.basename(file.path)
    timeout = UPLOAD_BASE_TIMEOUT_SECONDS + UPLOAD_SECONDS_PER_MB * size / (1024 * 1024)

    try:
        input_file = await asyncio.wait_for(
            client.upload_file(file.path, file_name=file_name), timeout
        )

        if spec.kind == PHOTO:
            media = types.InputMediaUploadedPhoto(file=input_file)
        else:
            thumbnail = await _upload_thumbnail(client, file)
            media = _get_document_media(input_file, file, spec, thumbnail)

        result = await asyncio.wait_for(
            client(functions.messages.UploadMediaRequest(peer=peer, media=media)),
            REQUEST_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        raise TimedOut(f"Timed out uploading the media {file.name} ({size} bytes)") from None

    return _get_uploaded_from_result(result, spec)


# -------------------------------------------------------------------------------------------------
# Sending
# -------------------------------------------------------------------------------------------------


def _get_sent_message_id(result, random_id: int) -> int | None:
    """
    Get which message Telegram made of the one that was sent
    :param result: What Telegram answers to messages.sendMessage
    :param random_id: The random_id of the request, with which the answer says it is the one
    :return: The id of the message, None if the answer doesn't say
    """

    if isinstance(result, types.UpdateShortSentMessage):
        return result.id

    updates = getattr(result, "updates", None)
    if updates is None and getattr(result, "update", None) is not None:  # UpdateShort
        updates = [result.update]

    updates = list(updates or [])
    for update in updates:
        if isinstance(update, types.UpdateMessageID) and update.random_id == random_id:
            return update.id

    # The answers that don't map the random_id to the id: the new message that is the bot's own
    for update in updates:
        if isinstance(update, (types.UpdateNewMessage, types.UpdateNewChannelMessage)):
            message = update.message
            if getattr(message, "out", False) and isinstance(getattr(message, "id", None), int):
                return message.id

    return None


async def _make_request(client, request):
    """
    Make the request that sends the message, once more if Telegram doesn't answer it (it is the
    same request, with the same random_id, so Telegram does not send the message twice), and
    without the reply if the message that it replies to is gone
    :param client: The Telethon client
    :param request: The request
    :return: The answer of Telegram
    :raises TimedOut: If Telegram does not answer
    """

    timeouts = 0
    while True:
        try:
            return await asyncio.wait_for(client(request), REQUEST_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            timeouts += 1
            if timeouts >= SEND_ATTEMPTS:
                raise TimedOut(
                    f"Telegram did not answer the rich message ({timeouts} tries)"
                ) from None
            logger.warning("Telegram did not answer the rich message, making the request again")
        except _MessageIdInvalidError:
            # The message that this one replies to was deleted while the post was being got. It is
            # not a reason not to send the post, but it is sent as a message of its own then
            if request.reply_to is None:
                raise
            logger.info("The message that the rich message replies to is gone, sending it without")
            request.reply_to = None


async def send_rich_message(
    client,
    chat_id: int | str,
    blocks: list[dict],
    files: list[RichMessageFile] | None = None,
    silent: bool = True,
    reply_to: int | None = None,
    retry_blocks: list[list[dict]] | None = None,
) -> int | None:
    """
    Send a rich message
    :param client: The Telethon client
    :param chat_id: The chat
    :param blocks: The blocks of the message (see rich_message_utils.py)
    :param files: The files that the blocks show, which they refer to with get_attach_reference.
    All the media of the blocks are uploaded from them
    :param silent: If the message is sent without sound
    :param reply_to: The message that it is a reply to (or the topic of a forum that it is sent
    to, the way Telegram has it)
    :param retry_blocks: Other versions of the same message (shorter ones, with the same media),
    which are sent, one after the other, if Telegram does not take the one before. The files are
    uploaded once, for all of them
    :return: The id of the message that was sent, None if Telegram doesn't say which it is
    :raises BadRequest: If Telegram does not take the message, or a media of it is not a file
    :raises TimedOut: If Telegram takes too long
    :raises Exception: The errors of Telethon, which Bot.send_rich_message translates
    """

    check_telethon_supports_rich_messages()

    versions = [blocks, *(retry_blocks or [])]
    files_by_name = {file.name: file for file in files or []}

    specs: list[MediaSpec] = []
    for version in versions:
        for spec in find_media(version):
            if all(existing.reference != spec.reference for existing in specs):
                specs.append(spec)

    # What is wrong with the message by itself is known before anything is uploaded
    for spec in specs:
        if get_attach_name(spec.reference) not in files_by_name:
            raise BadRequest(
                f"The media {spec.reference} is not a file that is uploaded with the message"
            )

    peer = await client.get_input_entity(chat_id)

    uploaded: dict[str, UploadedMedia] = {}
    for spec in specs:
        file = files_by_name[get_attach_name(spec.reference)]
        uploaded[spec.reference] = await _upload_media(client, peer, file, spec)

    for number, version in enumerate(versions, 1):
        request = functions.messages.SendMessageRequest(
            peer=peer,
            message="",
            rich_message=build_input_rich_message(version, uploaded),
            silent=True if silent else None,
            reply_to=(
                types.InputReplyToMessage(reply_to_msg_id=reply_to)
                if reply_to is not None
                else None
            ),
        )

        try:
            result = await _make_request(client, request)
        except tl_errors.BadRequestError as error:
            if number == len(versions):
                raise
            logger.warning(
                f"Telegram did not take the rich message ({error}), sending a shorter version"
            )
            continue

        message_id = _get_sent_message_id(result, request.random_id)
        if message_id is None:
            logger.warning("Telegram sent a rich message but did not say which message it is")
        return message_id

    return None  # (not reached: the last version returns, or raises)
