"""
A post of reddit, as what the bot needs of it (its text, its media, if it is a spoiler...) and as
the blocks of the rich message that is sent for it. Nothing in here goes to the network, so that
all of it can be tried with the data that reddit gives (see reddit_service.py for what is sent, and
when).

The message is, from the top: the title (H1, in bold, with no link), the flair of the post as a small
button (like the "new" and "beta" ones of a menu: when it is tapped the bot says what kind of post it
is), the media (one under the other, so that all of each of them is seen, or, if it is asked for, a
slideshow that is swiped), the description in a block that is closed until "Show Description" is
tapped (as long as the message can have: 32,768 characters) and a button that opens the post, whose
colour is not the same in every post.
"""

from __future__ import annotations

import html
import logging
import re
import urllib.parse
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import constants as c
from src.utils.reddit_markdown_utils import (
    MAX_SOURCE_LENGTH,
    clean_reddit_text,
    get_link_text,
    reddit_markdown_to_blocks,
)
from src.utils.reddit_media_utils import RedditVideoSource, is_video_link
from src.utils.rich_message_utils import (
    MESSAGE_CHARACTER_LIMIT,
    RichText,
    animation_block,
    bold,
    buttons_block,
    details_block,
    get_blocks_length,
    heading_block,
    inline_button,
    limit_blocks,
    link,
    paragraph_block,
    photo_block,
    slideshow_block,
    spoiler,
    video_block,
)

# The kinds of media
PHOTO = "photo"
ANIMATION = "animation"
VIDEO = "video"

BUTTON_TEXT = "Reddit Post Link"
# What is always shown of the description, which is closed until it is tapped
DESCRIPTION_SUMMARY = "Show Description"

# What the author of a post is called when the user is gone
DELETED_AUTHOR = "[deleted]"
# What the title of a post is when it has none (reddit always has one: this is only not to send a
# heading without text, which Telegram would not take)
UNTITLED_POST = "Reddit post"

# Where the images of reddit are, and the ones of imgur, which reddit's members link to as well
IMAGE_HOSTS = ("i.redd.it", "i.imgur.com")
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
ANIMATION_EXTENSIONS = (".gif",)

# The extension that the file of an image of a gallery has, by its mime type
GALLERY_MIME_EXTENSIONS = {
    "image/jpg": "jpg",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
}

# The extensions that the file of a picture of reddit can have, that are tried (in this order, after
# the one that the address that reddit gives and its mime type say) when a file is not where it was
# looked for: what reddit says a picture is (image/jpg) is not always how its file is named
FALLBACK_IMAGE_EXTENSIONS = ("jpg", "png", "jpeg", "webp")
# The most places where a picture is looked for (the first one that has it is the one that is used)
MAX_MEDIA_CANDIDATES = 8

# The hosts that are reddit itself, whose links are not the page that a link post shares
REDDIT_HOSTS = ("reddit.com", "redd.it")

# The flair of a post (the "Discussion" under the title) is a button that is tapped to see what kind
# of post it is. What its data starts with, and the most that a button can have of it (bytes)
FLAIR_CALLBACK_PREFIX = "rflair:"
FLAIR_CALLBACK_MAX_BYTES = 64
# The most characters of the flair that the button shows (the flairs of reddit have up to 64)
FLAIR_BUTTON_MAX_LENGTH = 40
# What the bot says when the button of the flair is tapped (at the top of the chat, like the "new
# function - enjoy" of a menu), with the flair in it in lower case
FLAIR_ANSWER = "this is a {flair} post"
FLAIR_ANSWER_WITHOUT_NAME = "this is a post with a flair"
# The colour of the button of the flair, when the one that is asked for is none: a button of a flair is
# never without colour
DEFAULT_FLAIR_STYLE = "primary"

# The characters of a message (32,768) that the description does not use, for what the title, the
# captions and the rest take, and for how Telegram counts (it doesn't say that it counts only what
# can be read)
MESSAGE_CHARACTER_RESERVE = 500
# The sizes of the description that are tried, one after the other, if Telegram does not take the
# message with all of it
RETRY_DESCRIPTION_LENGTHS = (8000, 3000)

# The most links to posts of a message that are looked at: someone who sends more is not asking for
# the posts one by one, and each of them is a download
MAX_LINKS_PER_MESSAGE = 3

# Where a link to reddit is in a text: with the protocol or without it (Telegram makes a link of
# "reddit.com/r/..." as well), until a space or a bracket. It can't start in the middle of a word,
# a dot, a hyphen or a path, so a site that only ends like reddit (notreddit.com,
# reddit.com.example.org) is not taken for it. Whether it is a link to a post is decided by
# parse_reddit_post_link
LINK_PATTERN = re.compile(
    r"(?<![\w.@/-])(?:https?://)?(?:[a-z0-9-]+\.)*(?:reddit\.com|redd\.it)(?![\w.-])"
    r"(?:/[^\s<>\"'()\[\]]*)?",
    re.IGNORECASE,
)
# What a link has at its end that is not a part of it, but of the sentence it is in
LINK_TRAILING_CHARACTERS = ".,;:!?'\"*>}"

SUBREDDIT_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{2,21}$")
POST_ID_PATTERN = re.compile(r"^[a-z0-9]{3,10}$", re.IGNORECASE)
SHARE_CODE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{4,32}$")

# The addresses of the posts that reddit hosts. The ones of the apps (/s/) say where the post is
# only when they are opened
SHORT_LINK_HOSTS = ("redd.it", "www.redd.it")


@dataclass
class RedditMedia:
    """A picture, a GIF or a video of a post, as reddit has it"""

    kind: str
    url: str
    caption: str | None = None
    video: RedditVideoSource | None = None
    width: int | None = None
    height: int | None = None
    # A video that has no sound on reddit either (the loops that reddit makes of the GIFs)
    is_silent: bool = False
    # The other places where the same picture (or GIF) is, which are tried, one after the other, if
    # it is not in the first one: reddit's signed copies of it, and the extensions that its file
    # could have. The first place that has it is the one that is used
    fallback_urls: list[str] = field(default_factory=list)
    # A video of another site (YouTube...), that is downloaded from the page where it is shown
    is_external: bool = False


@dataclass
class RedditPost:
    """A post of reddit"""

    short_link: str
    url: str
    title: str
    author_name: str | None
    subreddit_name: str
    text: str = ""
    is_spoiler: bool = False
    media: list[RedditMedia] = field(default_factory=list)
    # The page that a link post shares (not one of reddit)
    external_url: str | None = None
    # What the post is called in the subreddit ("Discussion", "Theory"...), None if it has no flair
    flair: str | None = None


@dataclass
class RichMedia:
    """A media that goes in the message, and how the message refers to its file (the reference of
    an upload, see get_attach_reference)"""

    kind: str
    reference: str
    caption: str | None = None
    width: int | None = None
    height: int | None = None
    duration: int | None = None


# -------------------------------------------------------------------------------------------------
# What reddit gives
# -------------------------------------------------------------------------------------------------


def _read(source: Any, name: str, default: Any = None) -> Any:
    """
    Read a field of a post. The posts of asyncpraw have no attribute for what reddit doesn't send
    (a post that is not a gallery has no gallery_data), and the original of a crosspost is a dict
    :param source: The post, or a dict of what reddit sent
    :param name: The name of the field
    :param default: What to give if the post doesn't have it (or has nothing in it)
    :return: The value of the field
    """

    if isinstance(source, dict):
        value = source.get(name)
    else:
        value = getattr(source, name, None)

    return default if value is None else value


def _get_int(value: Any) -> int | None:
    """
    Get a number that reddit sent
    :param value: The value
    :return: The number, None if it is not one (or it is zero)
    """

    try:
        number = int(value)
    except (TypeError, ValueError):
        return None

    return number if number > 0 else None


def _get_clean_text(text: Any) -> str | None:
    """
    Get a text that reddit sent (a title, a caption), which has HTML entities in it
    :param text: The text
    :return: The text, None if there is nothing in it
    """

    if not text:
        return None

    return html.unescape(str(text)).strip() or None


def _get_host(url: str) -> str:
    """
    Get the host of an address
    :param url: The address
    :return: The host, in lower case
    """

    return (urllib.parse.urlparse(url).hostname or "").lower()


def _is_reddit_host(host: str) -> bool:
    """
    Check if a host is one of reddit
    :param host: The host
    :return: True if it is
    """

    return any(
        host == reddit_host or host.endswith("." + reddit_host) for reddit_host in REDDIT_HOSTS
    )


def _clean_url(value: Any) -> str | None:
    """
    Get an address that reddit sent (the ones of its API have HTML entities in them: &amp;)
    :param value: The address
    :return: The address, None if there is none or it is not one of the web
    """

    if not isinstance(value, str) or not value.strip():
        return None

    url = html.unescape(value).strip()
    return url if urllib.parse.urlparse(url).scheme in ("http", "https") else None


def _get_url_extension(url: str) -> str | None:
    """
    Get the extension of the file that an address is of
    :param url: The address
    :return: The extension in lower case, with no dot. None if the file has none
    """

    name = urllib.parse.urlparse(url).path.rsplit("/", 1)[-1]
    if "." not in name:
        return None

    return name.rsplit(".", 1)[-1].lower() or None


def _unique(urls: Iterable[str | None], limit: int = MAX_MEDIA_CANDIDATES) -> list[str]:
    """
    Get the addresses that there are, each of them once, in the order that they came
    :param urls: The addresses (None is left out)
    :param limit: The most that are given
    :return: The addresses
    """

    unique: list[str] = []
    for url in urls:
        if url and url not in unique:
            unique.append(url)

    return unique[:limit]


def _get_size_url(size: Any) -> str | None:
    """
    Get the address of a size of a preview that reddit made of a picture
    :param size: What reddit sent of it (a dict with "url")
    :return: The address, None if there is none
    """

    return _clean_url(size.get("url")) if isinstance(size, dict) else None


def _get_gallery_urls(media_id: str, entry: dict, size: dict) -> list[str]:
    """
    Get the places where the file of a picture of a gallery can be, the one where it most likely is
    first. Reddit says what a picture is (its mime type) and gives an address of its own preview host
    (preview.redd.it, with a signature), but not where the file is: it is i.redd.it/<id>.<extension>,
    and the extension is not always the one that the mime type says. So the places are: the file with
    the extension of the address that reddit gives (that is how the file is named), the one of the
    mime type, the signed address (which has the picture whatever its file is called), the other
    extensions that a picture can have, and the smaller copies that reddit made, the biggest first
    :param media_id: The id of the picture in the gallery
    :param entry: What reddit sent of the picture (its media_metadata)
    :param size: What reddit sent of the picture at its full size (the "s" of the entry)
    :return: The addresses, with no more than MAX_MEDIA_CANDIDATES of them
    """

    signed_url = _clean_url(size.get("u"))
    signed_extension = _get_url_extension(signed_url) if signed_url else None
    mime_extension = GALLERY_MIME_EXTENSIONS.get(str(entry.get("m", "")).lower())

    extensions = [
        extension
        for extension in (signed_extension, mime_extension)
        if extension in FALLBACK_IMAGE_EXTENSIONS
    ]
    sizes = entry.get("p") if isinstance(entry.get("p"), list) else []
    sizes = [size_of_preview for size_of_preview in sizes if isinstance(size_of_preview, dict)]
    sizes.sort(key=lambda size_of_preview: -(_get_int(size_of_preview.get("x")) or 0))

    return _unique(
        [f"https://i.redd.it/{media_id}.{extension}" for extension in extensions]
        + [signed_url]
        + [f"https://i.redd.it/{media_id}.{extension}" for extension in FALLBACK_IMAGE_EXTENSIONS]
        + [_clean_url(size_of_preview.get("u")) for size_of_preview in sizes]
    )


def _get_gallery_animation_urls(media_id: str, size: dict) -> list[str]:
    """
    Get the places where a GIF of a gallery can be: its file, then the video that reddit made of it
    :param media_id: The id of the GIF in the gallery
    :param size: What reddit sent of it at its full size (the "s" of the entry)
    :return: The addresses
    """

    return _unique(
        [
            _clean_url(size.get("gif")),
            f"https://i.redd.it/{media_id}.gif",
            _clean_url(size.get("mp4")),
        ]
    )


def _extract_gallery(source: Any) -> list[RedditMedia]:
    """
    Get the pictures of a gallery (a post with several of them)
    :param source: The post
    :return: The pictures, in the order of the gallery. Empty if the post is not a gallery
    """

    if not _read(source, "is_gallery", False):
        return []

    gallery_data = _read(source, "gallery_data", {})
    metadata = _read(source, "media_metadata", {})
    if not isinstance(gallery_data, dict) or not isinstance(metadata, dict):
        return []

    gallery: list[RedditMedia] = []
    for item in gallery_data.get("items") or []:
        media_id = item.get("media_id") if isinstance(item, dict) else None
        entry = metadata.get(media_id) if media_id else None

        # A picture that reddit took down or didn't process has no file
        if not isinstance(entry, dict) or entry.get("status", "valid") != "valid":
            continue

        kind = entry.get("e")
        size = entry.get("s") if isinstance(entry.get("s"), dict) else {}
        caption = _get_clean_text(item.get("caption"))
        width, height = _get_int(size.get("x")), _get_int(size.get("y"))

        signed_url = _clean_url(size.get("u"))
        is_gif = "gif" in (
            GALLERY_MIME_EXTENSIONS.get(str(entry.get("m", "")).lower()),
            _get_url_extension(signed_url) if signed_url else None,
        )

        if kind == "AnimatedImage" or (kind == "Image" and is_gif):
            urls = _get_gallery_animation_urls(media_id, size)
            gallery.append(
                RedditMedia(
                    ANIMATION, urls[0], caption, None, width, height, fallback_urls=urls[1:]
                )
            )
        elif kind == "Image":
            urls = _get_gallery_urls(media_id, entry, size)
            gallery.append(
                RedditMedia(PHOTO, urls[0], caption, None, width, height, fallback_urls=urls[1:])
            )

    return gallery


def _get_video_source(reddit_video: dict) -> RedditVideoSource:
    """
    Get the video of reddit that a post has
    :param reddit_video: What reddit sent of it (with the address of its file in "fallback_url")
    :return: The video
    """

    # (the addresses of the API of reddit have &amp; in them when it is asked for the escaped
    # version)
    return RedditVideoSource(
        fallback_url=html.unescape(reddit_video["fallback_url"]),
        hls_url=html.unescape(reddit_video["hls_url"]) if reddit_video.get("hls_url") else None,
        dash_url=html.unescape(reddit_video["dash_url"]) if reddit_video.get("dash_url") else None,
        width=_get_int(reddit_video.get("width")),
        height=_get_int(reddit_video.get("height")),
        duration=_get_int(reddit_video.get("duration")),
    )


def _extract_video(source: Any) -> RedditMedia | None:
    """
    Get the video that reddit hosts (v.redd.it) in a post
    :param source: The post
    :return: The video, None if the post has none
    """

    reddit_video = None
    for field_name in ("media", "secure_media"):
        media = _read(source, field_name)
        if isinstance(media, dict) and isinstance(media.get("reddit_video"), dict):
            reddit_video = media["reddit_video"]
            break

    if reddit_video is None or not reddit_video.get("fallback_url"):
        return None

    video_source = _get_video_source(reddit_video)
    is_silent = bool(reddit_video.get("is_gif"))

    return RedditMedia(
        kind=ANIMATION if is_silent else VIDEO,
        url=video_source.fallback_url,
        video=video_source,
        width=video_source.width,
        height=video_source.height,
        is_silent=is_silent,
    )


def _extract_preview_video(source: Any) -> RedditMedia | None:
    """
    Get the video that reddit made of a GIF that a post links to in another site (the .gifv of imgur,
    redgifs...): the GIF is a video in reddit's own host, which is a place that does not close its
    door to the bot, and that does not have to be downloaded as a GIF (which is far bigger)
    :param source: The post
    :return: The video (a GIF if reddit says so), None if reddit has made none
    """

    preview = _read(source, "preview")
    reddit_video = preview.get("reddit_video_preview") if isinstance(preview, dict) else None
    if not isinstance(reddit_video, dict) or not reddit_video.get("fallback_url"):
        return None

    video_source = _get_video_source(reddit_video)

    return RedditMedia(
        kind=ANIMATION if reddit_video.get("is_gif") else VIDEO,
        url=video_source.fallback_url,
        video=video_source,
        width=video_source.width,
        height=video_source.height,
        is_silent=True,  # (the preview that reddit makes has no sound)
    )


def _get_preview_urls(source: Any, is_animation: bool) -> list[str]:
    """
    Get the places where a picture (or a GIF) that a post links to is, other than the link: the copies
    that reddit made of it in its own host, which is there when the site that the post links to
    (imgur...) does not give the picture to the bot, or the file is not where it is said to be
    :param source: The post
    :param is_animation: True if it is a GIF: the GIF and the video of it that reddit made. If it
    is not, the picture at its full size and then the smaller ones, the biggest first
    :return: The addresses, none if reddit made no preview
    """

    preview = _read(source, "preview")
    images = preview.get("images") if isinstance(preview, dict) else None
    image = images[0] if isinstance(images, list) and images else None
    if not isinstance(image, dict):
        return []

    if is_animation:
        variants = image.get("variants") if isinstance(image.get("variants"), dict) else {}
        return _unique(
            _get_size_url(variants[name].get("source"))
            for name in ("gif", "mp4")
            if isinstance(variants.get(name), dict)
        )

    resolutions = image.get("resolutions") if isinstance(image.get("resolutions"), list) else []
    resolutions = [resolution for resolution in resolutions if isinstance(resolution, dict)]
    resolutions.sort(key=lambda resolution: -(_get_int(resolution.get("width")) or 0))

    return _unique(
        [_get_size_url(image.get("source"))]
        + [_get_size_url(resolution) for resolution in resolutions]
    )


def _extract_image(source: Any) -> RedditMedia | None:
    """
    Get the picture or the GIF that a post links to
    :param source: The post
    :return: The picture, None if the post doesn't link to one that is in a host that is trusted
    """

    url = str(_read(source, "url_overridden_by_dest") or _read(source, "url", ""))
    parsed = urllib.parse.urlparse(url)
    path = parsed.path.lower()

    if parsed.scheme not in ("http", "https") or _get_host(url) not in IMAGE_HOSTS:
        return None

    if path.endswith(ANIMATION_EXTENSIONS):
        return RedditMedia(ANIMATION, url, fallback_urls=_get_preview_urls(source, True))
    if path.endswith(IMAGE_EXTENSIONS):
        return RedditMedia(PHOTO, url, fallback_urls=_get_preview_urls(source, False))

    return None


def _extract_external_video(source: Any) -> RedditMedia | None:
    """
    Get the video of a link post that shares one of another site (a YouTube link), which reddit shows
    as a video in the post
    :param source: The post
    :return: The video (its address is the one of the page, where the video is downloaded from).
    None if the post doesn't share a video that reddit shows, or it is of a site that is not known
    """

    if _read(source, "is_self", False):
        return None

    url = _clean_url(str(_read(source, "url_overridden_by_dest") or _read(source, "url", "")))
    if url is None or not is_video_link(url):
        return None

    # What reddit says about the post: its hint, or the video that its page embeds. A page of the site
    # that is not a video (a channel, a playlist) is not shown as one, and is a link
    is_video = _read(source, "post_hint", "") == "rich:video"
    for field_name in ("media", "secure_media"):
        media = _read(source, field_name)
        oembed = media.get("oembed") if isinstance(media, dict) else None
        if isinstance(oembed, dict) and oembed.get("type") == "video":
            is_video = True

    if not is_video:
        return None

    return RedditMedia(VIDEO, url, is_external=True)


def _extract_media(source: Any) -> list[RedditMedia]:
    """
    Get the media of a post
    :param source: The post
    :return: The media, empty if it has none
    """

    gallery = _extract_gallery(source)
    if gallery:
        return gallery

    for extract in (
        _extract_video,
        _extract_image,
        _extract_preview_video,
        _extract_external_video,
    ):
        media = extract(source)
        if media is not None:
            return [media]

    return []


def _extract_flair(source: Any) -> str | None:
    """
    Get the flair of a post: what the subreddit calls it ("Discussion", "Theory"...)
    :param source: The post
    :return: The flair, with no emojis (they are not text), None if the post has none
    """

    def clean(text: Any) -> str | None:
        cleaned = _get_clean_text(text)
        if not cleaned:
            return None

        # (the emojis of a subreddit are in the text as :name:)
        return " ".join(re.sub(r":[A-Za-z0-9_-]+:", " ", cleaned).split()) or None

    richtext = _read(source, "link_flair_richtext", [])
    if isinstance(richtext, list):
        parts = [
            str(part.get("t") or "")
            for part in richtext
            if isinstance(part, dict) and part.get("e") == "text"
        ]
        if flair := clean("".join(parts)):
            return flair

    return clean(_read(source, "link_flair_text"))


def _extract_external_url(source: Any) -> str | None:
    """
    Get the page that a link post shares
    :param source: The post
    :return: The address, None if the post doesn't share a page that is not one of reddit
    """

    if _read(source, "is_self", False):
        return None

    url = str(_read(source, "url_overridden_by_dest") or _read(source, "url", ""))
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or _is_reddit_host(_get_host(url)):
        return None

    return url


def get_submission_subreddit_name(submission: Any) -> str:
    """
    Get the name of the subreddit that a post is in
    :param submission: The post (a Submission of asyncpraw)
    :return: The name (as reddit writes it), an empty text if the post doesn't say
    """

    subreddit = _read(submission, "subreddit")
    return getattr(subreddit, "display_name", None) or str(subreddit or "")


def extract_post(submission: Any) -> RedditPost:
    """
    Get what the bot needs of a post of reddit
    :param submission: The post (a Submission of asyncpraw)
    :return: The post
    """

    short_link = str(_read(submission, "shortlink", ""))
    permalink = str(_read(submission, "permalink", ""))
    if permalink.startswith("/"):
        permalink = c.REDDIT_BASE_URL + permalink

    # A crosspost has nothing but the title: the rest (the media, the text) is in the original
    parents = _read(submission, "crosspost_parent_list", [])
    parent = parents[0] if parents and isinstance(parents[0], dict) else None
    sources = ([parent] if parent else []) + [submission]

    author = _read(submission, "author")
    author_name = getattr(author, "name", None) or (author if isinstance(author, str) else None)

    subreddit_name = get_submission_subreddit_name(submission)

    media: list[RedditMedia] = []
    for source in sources:
        media = _extract_media(source)
        if media:
            break

    # The page that a post shares is its link when it has no media, and when its media is the video of
    # that page: if the video can't be downloaded the link is what is sent
    external_url = None
    if not media or all(item.is_external for item in media):
        external_url = next(
            (url for url in (_extract_external_url(source) for source in sources) if url), None
        )

    text = next((_read(source, "selftext") for source in sources if _read(source, "selftext")), "")

    return RedditPost(
        short_link=short_link,
        url=permalink or short_link,
        title=_get_clean_text(_read(submission, "title")) or UNTITLED_POST,
        author_name=None if author_name in (None, "", DELETED_AUTHOR) else author_name,
        subreddit_name=subreddit_name,
        text=text,
        # What a post of reddit says about itself, or what the original of a crosspost says
        is_spoiler=any(bool(_read(source, "spoiler", False)) for source in sources),
        media=media,
        external_url=external_url,
        # (the flair of the post in the subreddit, not the one that its original has in its own)
        flair=_extract_flair(submission),
    )


# -------------------------------------------------------------------------------------------------
# The links to posts that people send
# -------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RedditPostLink:
    """
    A link to a post of reddit that someone sent. It is the id of the post, or, in the links that
    the apps of reddit make to share a post (reddit.com/r/<subreddit>/s/<code>), the code that
    reddit turns into the post when the link is opened
    """

    post_id: str | None = None
    share_code: str | None = None
    # The subreddit that the link says the post is in, None if it doesn't say (redd.it/<id>)
    subreddit_name: str | None = None

    @property
    def key(self) -> str:
        """What tells this post from the others (to not get the same one twice)"""
        return f"id:{self.post_id}" if self.post_id else f"s:{self.share_code}"

    @property
    def share_url(self) -> str | None:
        """
        The address that reddit turns into the post, for a link of the apps. It is made here and
        not taken from the message, so that what is asked of reddit is always one of its own pages
        """

        if not self.share_code:
            return None

        subreddit = (
            f"r/{urllib.parse.quote(self.subreddit_name, safe='')}/" if self.subreddit_name else ""
        )
        return f"{c.REDDIT_BASE_URL}/{subreddit}s/{urllib.parse.quote(self.share_code, safe='')}"


def parse_reddit_post_link(text: str) -> RedditPostLink | None:
    """
    Check if an address is the link to a post of reddit (not to a comment of it, a subreddit, a
    user or a media of reddit), and which post it is. These are the ones that are taken:
    reddit.com/r/<subreddit>/comments/<id>[/<title>], reddit.com/comments/<id>,
    reddit.com/gallery/<id>, reddit.com/user/<user>/comments/<id>, redd.it/<id> and the ones of the
    apps, reddit.com/r/<subreddit>/s/<code>, in all the hosts of reddit (www, old, np, m...)
    :param text: The address, with the protocol or without it
    :return: The link, None if it is not the link to a post
    """

    candidate = text.strip().rstrip(LINK_TRAILING_CHARACTERS)
    if not re.match(r"https?://", candidate, re.IGNORECASE):
        candidate = "https://" + candidate

    try:
        parsed = urllib.parse.urlparse(candidate)
        host = (parsed.hostname or "").lower()
    except ValueError:  # e.g. an IPv6 address that is not closed
        return None

    segments = [segment for segment in parsed.path.split("/") if segment]

    if host in SHORT_LINK_HOSTS:
        if len(segments) == 1 and POST_ID_PATTERN.match(segments[0]):
            return RedditPostLink(post_id=segments[0].lower())
        return None

    if host != "reddit.com" and not host.endswith(".reddit.com"):
        return None

    subreddit_name = None
    if len(segments) >= 2 and segments[0].lower() == "r":
        if not SUBREDDIT_NAME_PATTERN.match(segments[1]):
            return None
        subreddit_name, segments = segments[1], segments[2:]
    elif len(segments) >= 2 and segments[0].lower() in ("user", "u"):
        # The posts that someone makes in the page of their user
        # (reddit.com/user/<user>/comments/...)
        segments = segments[2:]

    kind = segments[0].lower() if segments else None

    # reddit.com/.../comments/<id>, with the title of the post after it, and nothing else: one more
    # segment is the id of a comment
    if kind == "comments" and 2 <= len(segments) <= 3 and POST_ID_PATTERN.match(segments[1]):
        return RedditPostLink(post_id=segments[1].lower(), subreddit_name=subreddit_name)

    if kind == "gallery" and len(segments) == 2 and POST_ID_PATTERN.match(segments[1]):
        return RedditPostLink(post_id=segments[1].lower())

    if kind == "s" and len(segments) == 2 and SHARE_CODE_PATTERN.match(segments[1]):
        return RedditPostLink(share_code=segments[1], subreddit_name=subreddit_name)

    return None


def find_reddit_post_links(
    text: str | None,
    urls: Iterable[str] = (),
    is_wanted: Callable[[RedditPostLink], bool] | None = None,
    limit: int = MAX_LINKS_PER_MESSAGE,
) -> list[RedditPostLink]:
    """
    Find the links to posts of reddit that a message has
    :param text: The text of the message (or its caption)
    :param urls: The addresses that the message has behind its words (a link made of text)
    :param is_wanted: Tells which of the links count (the others are as if they weren't in the
    message, and don't use the places of the limit). All of them count if it is not given
    :param limit: The most links that are given
    :return: The links, in the order that they are in the message, with none of them twice
    """

    candidates = [match.group(0) for match in LINK_PATTERN.finditer(text or "")]
    candidates.extend(urls)

    post_links: list[RedditPostLink] = []
    keys: set[str] = set()
    for candidate in candidates:
        post_link = parse_reddit_post_link(candidate)
        if post_link is None or post_link.key in keys:
            continue
        if is_wanted is not None and not is_wanted(post_link):
            continue

        keys.add(post_link.key)
        post_links.append(post_link)
        if len(post_links) >= limit:
            break

    return post_links


# -------------------------------------------------------------------------------------------------
# What is sent
# -------------------------------------------------------------------------------------------------


def _get_media_block(item: RichMedia, has_spoiler: bool) -> dict:
    """
    Get the block of a media
    :param item: The media
    :param has_spoiler: If it is covered by the spoiler of Telegram (and so is its caption)
    :return: The block
    """

    caption: RichText | None = item.caption
    if caption and has_spoiler:
        caption = spoiler(caption)

    if item.kind == VIDEO:
        return video_block(
            item.reference, item.width, item.height, item.duration, has_spoiler, caption
        )
    if item.kind == ANIMATION:
        return animation_block(
            item.reference, item.width, item.height, item.duration, has_spoiler, caption
        )

    return photo_block(item.reference, has_spoiler, caption)


def get_description_blocks(post: RedditPost, max_length: int) -> list[dict]:
    """
    Get the blocks with the description of a post, as it is formatted in reddit (lists, quotes,
    code, tables...). What the post hides behind a spoiler is hidden behind the one of Telegram
    :param post: The post
    :param max_length: The most characters of it that are sent. What is more is cut
    :return: The blocks, none if the post has no description
    """

    try:
        blocks = reddit_markdown_to_blocks(post.text, hide_everything=post.is_spoiler)
        return limit_blocks(blocks, max_length)
    except Exception:  # Whatever a person wrote, the post is sent
        logging.exception(f"Could not format the description of reddit post {post.url}")
        return limit_blocks(_get_plain_description_blocks(post), max_length)


def _get_plain_description_blocks(post: RedditPost) -> list[dict]:
    """
    Get the description of a post as paragraphs with no formatting, for when it can't be formatted
    :param post: The post
    :return: The blocks, none if the post has no description
    """

    text = clean_reddit_text(post.text)[:MAX_SOURCE_LENGTH]
    parts = [part.strip() for part in text.split("\n\n")]

    return [paragraph_block(spoiler(part) if post.is_spoiler else part) for part in parts if part]


def get_flair_button_text(flair: str) -> str:
    """
    Get what the button of a flair says: the flair, cut if it is too long for a small button
    :param flair: The flair
    :return: The text
    """

    if len(flair) <= FLAIR_BUTTON_MAX_LENGTH:
        return flair

    return flair[: FLAIR_BUTTON_MAX_LENGTH - 1].rstrip() + "…"


def get_flair_callback_data(flair: str) -> str:
    """
    Get what the button of a flair sends to the bot when it is tapped. It is the flair itself, so that
    nothing has to be kept of the post: the bot can be restarted, and the button of an old message
    still says what it did. It is cut where a button ends (64 bytes), never in the middle of a
    character
    :param flair: The flair
    :return: The data
    """

    data = (FLAIR_CALLBACK_PREFIX + flair).encode("utf-8")[:FLAIR_CALLBACK_MAX_BYTES]
    return data.decode("utf-8", errors="ignore")


def get_flair_answer(callback_data: str | None) -> str | None:
    """
    Get what the bot says (at the top of the chat) when the button of a flair is tapped
    :param callback_data: The data of the button that was tapped
    :return: What to say, None if the button is not the one of a flair
    """

    if not isinstance(callback_data, str) or not callback_data.startswith(FLAIR_CALLBACK_PREFIX):
        return None

    flair = callback_data[len(FLAIR_CALLBACK_PREFIX) :].strip()
    return FLAIR_ANSWER.format(flair=flair.lower()) if flair else FLAIR_ANSWER_WITHOUT_NAME


def _get_flair_block(flair: str, style: str | None) -> dict:
    """
    Get the block with the flair of a post: a small button, like the "new" and "beta" ones of a menu
    :param flair: The flair
    :param style: The colour of the button (one of BUTTON_STYLES). It is never without one
    :return: The block
    """

    return paragraph_block(
        inline_button(
            get_flair_button_text(flair),
            get_flair_callback_data(flair),
            style or DEFAULT_FLAIR_STYLE,
        )
    )


def build_rich_blocks(
    post: RedditPost,
    media: list[RichMedia],
    max_description_length: int | None = None,
    button_style: str | None = None,
    flair_style: str | None = None,
    stack_media: bool = True,
) -> list[dict]:
    """
    Build the blocks of the rich message of a post
    :param post: The post
    :param media: The media that goes in the message, which can be fewer than the ones of the post
    (the ones that couldn't be got are not in it), or none: a post without media is sent without it
    :param max_description_length: The most characters of the description that are sent. The
    description is let to have what the rest of the message leaves of its 32,768 characters,
    whatever this says
    :param button_style: The colour of the button (one of BUTTON_STYLES), None for Telegram's own
    :param flair_style: The colour of the button of the flair (one of BUTTON_STYLES). The button is
    never without colour: it is DEFAULT_FLAIR_STYLE if this is None
    :param stack_media: True to put the media one under the other, each of them whole. False for a
    slideshow, where they are swiped, but Telegram shows them in a box of a size that is not theirs
    :return: The blocks, in the order of the message
    """

    blocks = [heading_block(bold(post.title), 1)]

    if post.flair:
        blocks.append(_get_flair_block(post.flair, flair_style))

    media_blocks = [_get_media_block(item, post.is_spoiler) for item in media]
    if len(media_blocks) > 1 and not stack_media:
        blocks.append(slideshow_block(media_blocks))
    else:
        blocks.extend(media_blocks)

    # A post that shares a page has no description: the page is what it has to say. It is not in
    # the block that closes, where it would be hidden. When its video is in the message, the video is
    # what it has to say, and the link is not sent
    if post.external_url and not media:
        page = link(get_link_text(post.external_url), post.external_url)
        blocks.append(paragraph_block(spoiler(page) if post.is_spoiler else page))

    footer = [buttons_block([(BUTTON_TEXT, post.url)], "center", button_style)]

    room = (
        MESSAGE_CHARACTER_LIMIT
        - MESSAGE_CHARACTER_RESERVE
        - get_blocks_length(blocks)
        - get_blocks_length(footer)
        - len(DESCRIPTION_SUMMARY)
    )
    if max_description_length is not None:
        room = min(room, max_description_length)

    # A post without a description has no block for it (it would have nothing to show)
    if description := get_description_blocks(post, max(room, 0)):
        blocks.append(details_block(DESCRIPTION_SUMMARY, description))

    return blocks + footer


def build_rich_blocks_versions(
    post: RedditPost,
    media: list[RichMedia],
    max_description_length: int | None = None,
    button_style: str | None = None,
    flair_style: str | None = None,
    stack_media: bool = True,
) -> list[list[dict]]:
    """
    Build the rich message of a post, and shorter versions of it for Telegram to take if it
    doesn't take the one with all of the description (what a message can have is what Telegram
    says, and the bot can't try it before it sends)
    :param post: The post
    :param media: The media that goes in the message
    :param max_description_length: The most characters of the description that are sent
    :param button_style: The colour of the button
    :param flair_style: The colour of the button of the flair
    :param stack_media: True to put the media one under the other (see build_rich_blocks)
    :return: The versions, the longest first. There is only one if the description is short
    """

    versions = [
        build_rich_blocks(
            post, media, max_description_length, button_style, flair_style, stack_media
        )
    ]

    details = next((block for block in versions[0] if block["type"] == "details"), None)
    description_length = get_blocks_length(details["blocks"]) if details else 0

    for length in RETRY_DESCRIPTION_LENGTHS:
        if length < description_length:
            versions.append(
                build_rich_blocks(post, media, length, button_style, flair_style, stack_media)
            )

    return versions
