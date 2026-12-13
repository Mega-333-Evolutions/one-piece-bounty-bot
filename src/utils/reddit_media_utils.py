"""
The media of the reddit posts, as files that Telegram takes: the videos (v.redd.it, and the ones that
a post shares from YouTube and other sites), with their sound and their subtitles, the pictures and
the GIFs.

Reddit keeps the picture of a video, its sound and its subtitles in different files, and the
address that the post gives for the video (fallback_url) is the picture alone. A video sent like
that has no audio track, and Telegram shows a video without sound as a GIF. So here the pieces are
put together into one mp4 that has the picture, the sound and the subtitles that the video has on
reddit. The picture and the sound are not re-encoded (it takes seconds), but when the video has
subtitles they are written on the picture (hard subtitles, so they are seen in every player and
can't be turned off), which is done by encoding the picture again:

1. Through the files of the video, which are next to the one of the post and that its manifest
   (the DASH playlist) names: DASH_720.mp4 and DASH_AUDIO_128.mp4 in some videos, CMAF_720.mp4 and
   CMAF_AUDIO_128.mp4 in the newer ones. The manifest is what says where the sound is, because a
   name that is guessed is not always the one that reddit gave it (and a video whose sound is not
   found goes without it). The picture of the best quality that fits in what Telegram takes is
   used.
2. If that doesn't work, through the HLS playlist of the video, which lists the picture (in
   every quality), the sound and the subtitles of it.
3. If that doesn't work either, or ffmpeg is not installed, the picture alone, as it was sent
   before.

Whatever the way, a video that is shorter than reddit says it is (a download that was cut, a
piece of a playlist that was not got) is not a video that is sent: the next way is tried. Before
this was checked a video of 1 minute 12 seconds was sent with its first 4 seconds. The same goes
for a video that reddit says has sound and the file has none.

All of it is got in the best quality that reddit has: the biggest picture, the best quality of a
video that fits in what Telegram takes (the picture is encoded again only to write the subtitles on
it, and then with very little loss) and the full size of a GIF. Nothing is made smaller unless
Telegram would not take it.

A picture or a GIF has more than one place where it can be (the file that reddit names, and the
copies that its own preview host has), and they are tried one after the other.

ffmpeg is the one of the system if there is one, or the one that the imageio-ffmpeg package brings
(it is in requirements.txt, so there is one wherever the bot is installed with pip).

A media that can't be sent for good (it is gone, or too big) raises RedditMediaUnavailableError,
and one that failed for a reason that may go away (reddit or the network are failing) raises
RedditMediaError or a urllib error, so that whoever sends the post can tell what to do with each.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from xml.etree import ElementTree
from xml.sax.saxutils import escape as xml_escape

from PIL import (
    Image,
    ImageEnhance,
    ImageFilter,
    ImageOps,
    ImageStat,
    UnidentifiedImageError,
)

from src.utils.download_utils import generate_temp_file_path
from src.utils.image_fetch import (
    BROWSER_USER_AGENT,
    NotAnImageError,
    describe_error,
    fetch_to_file,
    get_browser_headers,
)

# The most that a video (or a GIF) may have, in bytes. Telegram takes a lot more from a bot (2 GB).
# The videos are sent in the best quality that the post has (a minute of video of 1080p has some 20 to
# 60 MB), so it is a lot, and a file that is bigger than this takes too long to get, put together and
# upload from a small host
MAX_VIDEO_BYTES = 150 * 1024 * 1024

# How long ffmpeg may take to put a video together
FFMPEG_TIMEOUT_SECONDS = 300

# How long ffmpeg may take to say what a file is, or how long it lasts
PROBE_TIMEOUT_SECONDS = 30

# The seconds the files of a video may take to download
DOWNLOAD_TIMEOUT_SECONDS = 60

# Telegram takes photos of 10 MB at most, and not of more than 10000 pixels between the width and
# the height. A photo that has more is made smaller, in the way that loses the least
MAX_PHOTO_BYTES = 9 * 1024 * 1024
MAX_PHOTO_SIDES_SUM = 9800
# The formats of a picture that are sent as they are (MPO is the JPEG of some phones)
PHOTO_FORMATS = ("JPEG", "MPO", "PNG")
# (how much smaller than the picture, quality of the JPEG), from the one that loses the least: a picture
# is made smaller only if it has to be, and the first thing that is tried is not to make it smaller
PHOTO_SHRINK_STEPS = (
    (1.0, 95),
    (1.0, 90),
    (1.0, 82),
    (0.8, 80),
    (0.6, 75),
    (0.45, 70),
    (0.3, 65),
)
# From this quality of the JPEG on its colours are saved in every pixel (not in one of every four)
PHOTO_FULL_COLOUR_QUALITY = 90

# The shape (width / height) of the box where Telegram shows each picture of a slideshow: it is as
# wide as the message and 310 dp high (290 x 310 dp in a phone of 360 dp, which is what the
# screenshots of the bot's users measured). Telegram fills the box with the picture and cuts what goes
# out of it, so a picture is put in a box of this shape (fit_photo_to_slideshow), leaving the part of
# it that is its own: a phone with a wider or a narrower message cuts a little of the sides or of the
# top and the bottom of the box
SLIDESHOW_FRAME_ASPECT = 0.935
SLIDESHOW_SAFE_SHARE = 0.94
# A picture that has one of these shapes already fills the box, and is sent as it is
SLIDESHOW_KEEP_ASPECTS = (0.9, 1.0)
# How light what is around the picture is, in comparison with the picture that it is made of
SLIDESHOW_BACKGROUND_BRIGHTNESS = 0.8

# The picture that Telegram shows of a video before it plays it: 320 pixels at most on its longest
# side and 200 KB at most. A frame is taken from each of these places of the video (a part of its
# duration) and the one that has the most in it is the one that is used, if it is not dark or light
THUMBNAIL_MAX_SIDE = 320
THUMBNAIL_MAX_BYTES = 200 * 1024
THUMBNAIL_FRACTIONS = (0.1, 0.3, 0.5, 0.7)
THUMBNAIL_MIN_BRIGHTNESS = 25
THUMBNAIL_MAX_BRIGHTNESS = 235

# The longest side that a video can have for the apps of Telegram to show it as a GIF (a video that
# plays by itself, on a loop, with the "GIF" mark): a bigger one is shown as a video. So the ones that
# are sent as GIFs are made no bigger than this (it is the only media that is not sent at the full
# size that it has: a GIF is not made bigger, either)
ANIMATION_MAX_SIDE = 1280
# The filter of ffmpeg that makes a video of that size: it fits inside the box, keeps its shape, is never
# made bigger, and has sides that are even (the ones of a video of this kind have to be)
ANIMATION_SCALE_FILTER = (
    f"scale='min({ANIMATION_MAX_SIDE},iw)':'min({ANIMATION_MAX_SIDE},ih)'"
    ":force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2"
)

# The status codes with which a host says that a file is not there (v.redd.it says 403 for it too)
GONE_STATUS_CODES = (400, 403, 404, 410)

# What ffmpeg says, as a warning before it goes on, of a piece of a playlist it could not get
SKIPPED_PIECE_MESSAGE = "Failed to open segment"

# How many qualities of the video are tried when the first one is too big
MAX_QUALITIES_TRIED = 3

# The names that reddit has given to the files of a video, next to each other: the older videos have
# DASH_720.mp4 and DASH_AUDIO_128.mp4, the newer ones CMAF_720.mp4 and CMAF_AUDIO_128.mp4. The
# manifest of the video says which ones it has (see parse_dash_manifest), and the names are what is
# tried when it can't be read (a video named in the way of the file that the post gives is tried
# first)
FILE_NAME_PREFIXES = ("DASH", "CMAF")
AUDIO_FILE_ENDINGS = ("AUDIO_128.mp4", "AUDIO_64.mp4", "audio.mp4")
AUDIO_FILE_NAMES = ("DASH_AUDIO_128.mp4", "DASH_AUDIO_64.mp4", "DASH_audio.mp4", "audio")
# The qualities (the height of the picture) that a video may have a file for
DASH_HEIGHTS = (1080, 720, 480, 360, 240)
# Where reddit keeps the (English) captions of a video, when the playlists don't list them
CAPTIONS_FILE_NAME = "wh_ben_en.vtt"
# What is read of the manifest of a video (it has some kilobytes)
MAX_MANIFEST_CHARACTERS = 1024 * 1024

# The code of the language in the subtitles of the mp4 (3 letters)
LANGUAGE_CODES = {
    "ar": "ara",
    "de": "deu",
    "en": "eng",
    "es": "spa",
    "fa": "fas",
    "fr": "fra",
    "hi": "hin",
    "id": "ind",
    "it": "ita",
    "ja": "jpn",
    "ko": "kor",
    "nl": "nld",
    "pl": "pol",
    "pt": "por",
    "ru": "rus",
    "sv": "swe",
    "th": "tha",
    "tr": "tur",
    "uk": "ukr",
    "vi": "vie",
    "zh": "zho",
}
UNKNOWN_LANGUAGE_CODE = "und"

# How much shorter than reddit says a video may be before it is taken as one that was cut (a
# download that stopped, a piece of a playlist that was not got): the duration that reddit says is
# a whole number of seconds, and the sound and the picture of a file don't end together. It is a
# tenth less than it says, and as much as two seconds more (the tenth of a video of 20 seconds): a
# short video can't be let to lose a second
MIN_LENGTH_RATIO = 0.9
LENGTH_TOLERANCE_SECONDS = 2.0
LENGTH_TOLERANCE_RATIO = 0.1

# The subtitles that are written on the picture (hard subtitles). Their letters are the ones of the
# font that the bot has for the posters (it covers the letters of English, and the fonts of Arabic and
# Devanagari that are next to it are used for those scripts): the computers that the bot runs on may
# have no fonts at all
FONTS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "assets", "fonts"
)
SUBTITLE_FONT_NAME = "Blogger Sans"
# The size of the letters, and of their black edge, the space below the subtitles and the one at
# their sides: a part of the shorter side of the picture, so that they have the same size in a
# video that is wide and in one that is tall
SUBTITLE_SIZE_RATIO = 0.055
SUBTITLE_OUTLINE_RATIO = 0.075
SUBTITLE_BOTTOM_MARGIN_RATIO = 0.07
SUBTITLE_SIDE_MARGIN_RATIO = 0.06
# The longest video that gets its subtitles written on it (writing them needs the picture to be
# encoded again, which a small host does at a few times the speed of the video), and how long
# ffmpeg may take to do it
BURN_IN_MAX_SECONDS = 240
BURN_IN_TIMEOUT_SECONDS = 420
# How the picture is encoded when it has to be: the quality (18 is the one at which what is encoded
# looks as the picture that it was made of), how fast, and the sound that the video has (kilobits
# per second) which the size that the picture may have is what is left of
BURN_IN_CRF = 18
BURN_IN_PRESET = "veryfast"
AUDIO_KBPS = 128
# How much of the bytes that a video may have its picture is let to use
BURN_IN_SIZE_SHARE = 0.85
# The least that a picture is let to have (kilobits per second) when the video is very long
MIN_VIDEO_KBPS = 300
# The most pixels that the picture of a video has (1920 x 1080: the best quality that reddit has) when
# it has to be encoded again. A video that is longer than BURN_IN_FULL_QUALITY_SECONDS is encoded
# in a quality that has no more than BURN_IN_LONG_VIDEO_PIXELS (1280 x 720), which is what a small
# host does in the time that it has (one of the qualities of the video that has no more is chosen)
BURN_IN_MAX_PIXELS = 1920 * 1080
BURN_IN_FULL_QUALITY_SECONDS = 150
BURN_IN_LONG_VIDEO_PIXELS = 1280 * 720

# The sites of videos that reddit shows as a video (a link post that shares one of them has a player
# in reddit's page), and that the bot downloads the video of to send it, instead of the link. It is a
# list and not "whatever reddit says is a video" so that the address that is given to the program that
# downloads is always one of a site that is known, and never a page that someone made
VIDEO_LINK_HOSTS = (
    "youtube.com",
    "youtu.be",
    "streamable.com",
    "vimeo.com",
    "dailymotion.com",
    "twitch.tv",
    "redgifs.com",
)
# Of those, the ones of YouTube: it is the site that asks the programs that download from the address of a
# hosting company to sign in ("Sign in to confirm you're not a bot"), which is what the settings
# YTDLP_COOKIES_FILE, YTDLP_COOKIES and YTDLP_PROXY are for. Without any of them its videos are not downloaded
YOUTUBE_HOSTS = ("youtube.com", "youtu.be")
# The most the picture of a video of one of those sites is let to be, in pixels of height (each of
# these is tried, from the first, if the video is too big for Telegram): the best quality first
EXTERNAL_VIDEO_HEIGHTS = (1080, 720, 480, 360)
# How long the download of a video of one of those sites may take, all of its tries together
EXTERNAL_VIDEO_TIMEOUT_SECONDS = 420
# The longest video of one of those sites that is downloaded
EXTERNAL_VIDEO_MAX_SECONDS = 600


class RedditMediaError(Exception):
    """The media can't be got (and it may work another time)"""


class RedditMediaUnavailableError(RedditMediaError):
    """The media can't be sent, and never will: it is gone, or too big for Telegram"""


@dataclass
class RedditVideoSource:
    """Where reddit has the video of a post"""

    fallback_url: str | None = None
    hls_url: str | None = None
    dash_url: str | None = None
    width: int | None = None
    height: int | None = None
    duration: int | None = None
    # What reddit says of its sound: True if the video has it (it is looked for, and a video that
    # comes out without it is a video that is not sent as it is), False if it has none, None if
    # reddit doesn't say
    has_audio: bool | None = None


@dataclass
class DashManifest:
    """What the manifest of a video (its DASH playlist) lists: the addresses of its files"""

    # The files with the sound, the best first
    audio_urls: list[str] = field(default_factory=list)
    # The files with the picture, the tallest first, with the height that each of them has
    video_urls: list[tuple[int, str]] = field(default_factory=list)
    # The files with the captions
    caption_urls: list[str] = field(default_factory=list)


@dataclass
class PreparedVideo:
    """A video, as a file that is ready to be sent"""

    path: str
    width: int | None = None
    height: int | None = None
    duration: int | None = None
    has_audio: bool = False
    # How many subtitles are in the video: 1 when they are written on the picture, 0 when it has none
    subtitle_count: int = 0
    # How the video was got ("playlist", "files", "picture", "link"), for the log
    way: str = ""
    # What was left out of the video and why (its subtitles, its sound...), for whoever runs the bot
    notes: list[str] = field(default_factory=list)


@dataclass
class StreamLengths:
    """How long the picture and the sound of a file last (None for what the file doesn't have)"""

    video: float | None = None
    audio: float | None = None


@dataclass
class BurnIn:
    """The subtitles that are written on the picture of a video"""

    subtitle_path: str
    width: int
    height: int
    # The most kilobits per second that the picture may have, so that the video fits in what
    # Telegram takes (None if it is not known how long the video is)
    max_video_kbps: int | None = None


@dataclass
class HlsRendition:
    """The sound or the subtitles of a video, in a playlist"""

    url: str
    language: str | None = None
    is_default: bool = False


@dataclass
class HlsVariant:
    """The picture of a video in one quality, in a playlist"""

    url: str
    bandwidth: int = 0
    width: int | None = None
    height: int | None = None
    audios: list[HlsRendition] = field(default_factory=list)
    subtitles: list[HlsRendition] = field(default_factory=list)


@functools.lru_cache(maxsize=1)
def get_ffmpeg_path() -> str | None:
    """
    Get the ffmpeg to use: the one of the system, or the one of the imageio-ffmpeg package
    :return: The path of ffmpeg, None if there is none
    """

    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg

    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # Not installed, or without a binary for this system
        return None


def get_language_code(language: str | None) -> str:
    """
    Get the code of a language that the mp4 takes
    :param language: The code of the playlist (en, en-US, eng...)
    :return: The code of 3 letters (eng), und if it is not known
    """

    if not language:
        return UNKNOWN_LANGUAGE_CODE

    language = language.lower().split("-")[0]
    if language in LANGUAGE_CODES:
        return LANGUAGE_CODES[language]

    return language if len(language) == 3 and language.isalpha() else UNKNOWN_LANGUAGE_CODE


# -------------------------------------------------------------------------------------------------
# The playlist of the video (HLS)
# -------------------------------------------------------------------------------------------------

_ATTRIBUTE_REGEX = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def _parse_attributes(text: str) -> dict[str, str]:
    """
    Parse the attributes of a line of a playlist (BANDWIDTH=2400000,RESOLUTION=720x1280...)
    :param text: The attributes
    :return: The attributes, without the quotes of their values
    """

    return {name: value.strip('"') for name, value in _ATTRIBUTE_REGEX.findall(text)}


def parse_hls_master_playlist(text: str, base_url: str) -> list[HlsVariant]:
    """
    Parse the playlist of a video, which lists the picture of it in every quality, with its sound
    and subtitles
    :param text: The playlist
    :param base_url: The address of the playlist, which the addresses in it are relative to
    :return: The qualities of the picture, with the best one first. A playlist that is not of the
    kind that lists them (it is the picture itself) is the only quality of it
    """

    lines = [line.strip() for line in text.splitlines() if line.strip()]

    # The sound and the subtitles, by the group that the qualities of the picture ask for
    media: dict[tuple[str, str], list[HlsRendition]] = {}
    for line in lines:
        if not line.startswith("#EXT-X-MEDIA:"):
            continue

        attributes = _parse_attributes(line.split(":", 1)[1])
        media_type = attributes.get("TYPE", "")
        if media_type not in ("AUDIO", "SUBTITLES") or not attributes.get("URI"):
            continue

        media.setdefault((media_type, attributes.get("GROUP-ID", "")), []).append(
            HlsRendition(
                url=urllib.parse.urljoin(base_url, attributes["URI"]),
                language=attributes.get("LANGUAGE"),
                is_default=attributes.get("DEFAULT", "NO").upper() == "YES",
            )
        )

    variants: list[HlsVariant] = []
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        if index + 1 >= len(lines) or lines[index + 1].startswith("#"):
            continue

        attributes = _parse_attributes(line.split(":", 1)[1])
        width = height = None
        if match := re.fullmatch(r"(\d+)x(\d+)", attributes.get("RESOLUTION", "")):
            width, height = int(match.group(1)), int(match.group(2))

        bandwidth = attributes.get("AVERAGE-BANDWIDTH") or attributes.get("BANDWIDTH") or "0"
        variants.append(
            HlsVariant(
                url=urllib.parse.urljoin(base_url, lines[index + 1]),
                bandwidth=int(bandwidth) if bandwidth.isdigit() else 0,
                width=width,
                height=height,
                audios=media.get(("AUDIO", attributes.get("AUDIO", "")), []),
                subtitles=media.get(("SUBTITLES", attributes.get("SUBTITLES", "")), []),
            )
        )

    # The playlist is the one of the picture itself, not the one that lists its qualities
    if not variants and any(line.startswith("#EXTINF") for line in lines):
        variants.append(HlsVariant(url=base_url))

    return sorted(
        variants, key=lambda variant: (variant.height or 0, variant.bandwidth), reverse=True
    )


def add_subtitles_to_playlist_url(url: str) -> str:
    """
    Ask for the subtitles in the address of the playlist of a video. Reddit doesn't list them
    in the playlist unless it is asked to ("f=...,subsAll")
    :param url: The address of the playlist
    :return: The address that asks for them
    """

    parsed = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

    qualities = [part for part in query.get("f", ["hd"])[0].split(",") if part]
    if "subsAll" not in qualities:
        qualities.append("subsAll")
    query["f"] = [",".join(qualities)]

    return urllib.parse.urlunparse(
        parsed._replace(query=urllib.parse.urlencode(query, doseq=True))
    )


# -------------------------------------------------------------------------------------------------
# The manifest of the video (DASH)
# -------------------------------------------------------------------------------------------------

_HEIGHT_IN_NAME_REGEX = re.compile(r"_(\d{3,4})\.mp4$", re.IGNORECASE)
_VIDEO_CODEC_PREFIXES = ("avc", "hvc", "hev", "av01", "vp0", "vp8", "vp9")


def _get_manifest_number(value: str | None) -> int:
    """
    Get a number of a manifest (a bandwidth, a height)
    :param value: What the manifest says
    :return: The number, 0 if it is not one
    """

    return int(value) if value and value.strip().isdigit() else 0


def _get_manifest_kind(
    adaptation: ElementTree.Element, representation: ElementTree.Element
) -> str:
    """
    Tell what a file that a manifest lists is
    :param adaptation: The group of files that it is in
    :param representation: The file
    :return: "audio", "video", "caption", or "" if it is none of them
    """

    description = " ".join(
        (element.get(name) or "").lower()
        for element in (representation, adaptation)
        for name in ("mimeType", "contentType")
    )
    codecs = (representation.get("codecs") or adaptation.get("codecs") or "").lower()

    if "audio" in description or codecs.startswith("mp4a"):
        return "audio"
    if "text" in description or "vtt" in description or codecs in ("wvtt", "stpp"):
        return "caption"
    if "video" in description or codecs.startswith(_VIDEO_CODEC_PREFIXES):
        return "video"

    return ""


def parse_dash_manifest(text: str, base_url: str) -> DashManifest:
    """
    Parse the manifest of a video (its DASH playlist), which names the files that it has: the picture
    in every quality, the sound, the captions. Reddit has not always named them in the same way
    (DASH_720.mp4, CMAF_720.mp4, DASH_AUDIO_128.mp4, CMAF_AUDIO_128.mp4...), and the manifest is what
    says the names that a video has
    :param text: The manifest
    :param base_url: The address of the manifest, which the names in it are relative to
    :return: The files that it lists: the sound with the most bitrate first, the picture that is the
    tallest first
    :raises RedditMediaError: If it is not a manifest
    """

    # (a manifest has no use for definitions, and a text that defines entities is not one)
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise RedditMediaError("the manifest has definitions in it, which are not taken")

    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as e:
        raise RedditMediaError(f"the manifest can't be read ({e})") from None

    def name_of(element: ElementTree.Element) -> str:
        return element.tag.rsplit("}", 1)[-1]

    def with_base(element: ElementTree.Element, parent_url: str) -> str:
        """The address that the names of an element are relative to"""
        for child in element:
            if name_of(child) == "BaseURL" and (child.text or "").strip():
                return urllib.parse.urljoin(parent_url, child.text.strip())
        return parent_url

    audio: list[tuple[int, str]] = []
    video: list[tuple[int, str]] = []
    captions: list[str] = []

    if name_of(root) != "MPD":
        raise RedditMediaError("it is not a manifest of a video")

    root_url = with_base(root, base_url)
    for period in (child for child in root if name_of(child) == "Period"):
        period_url = with_base(period, root_url)
        for adaptation in (child for child in period if name_of(child) == "AdaptationSet"):
            adaptation_url = with_base(adaptation, period_url)
            for representation in (
                child for child in adaptation if name_of(child) == "Representation"
            ):
                file_name = next(
                    (
                        (child.text or "").strip()
                        for child in representation
                        if name_of(child) == "BaseURL" and (child.text or "").strip()
                    ),
                    None,
                )
                if file_name is None:
                    continue  # (a file that is cut in pieces is not one that can be downloaded)

                url = urllib.parse.urljoin(adaptation_url, file_name)
                kind = _get_manifest_kind(adaptation, representation)
                if file_name.lower().endswith(".vtt"):
                    kind = "caption"

                if kind == "audio":
                    audio.append((_get_manifest_number(representation.get("bandwidth")), url))
                elif kind == "video":
                    height = _get_manifest_number(representation.get("height"))
                    if not height and (match := _HEIGHT_IN_NAME_REGEX.search(file_name)):
                        height = int(match.group(1))
                    video.append((height, url))
                elif kind == "caption":
                    captions.append(url)

    manifest = DashManifest()
    for _, url in sorted(audio, key=lambda item: -item[0]):
        if url not in manifest.audio_urls:
            manifest.audio_urls.append(url)
    for height, url in sorted(video, key=lambda item: -item[0]):
        if all(url != other for _, other in manifest.video_urls):
            manifest.video_urls.append((height, url))
    for url in captions:
        if url not in manifest.caption_urls:
            manifest.caption_urls.append(url)

    return manifest


# -------------------------------------------------------------------------------------------------
# ffmpeg
# -------------------------------------------------------------------------------------------------


def _get_input_options(source: str) -> list[str]:
    """
    Get the options of ffmpeg for a file that it reads
    :param source: The file, or its address
    :return: The options
    """

    if not source.startswith(("http://", "https://")):
        return []

    options = [
        "-user_agent",
        BROWSER_USER_AGENT,
        "-rw_timeout",
        "30000000",
        "-protocol_whitelist",
        "http,https,tcp,tls,crypto",
    ]
    if urllib.parse.urlparse(source).path.endswith(".m3u8"):
        # The pieces of the video of reddit are not all named the way ffmpeg wants them to be
        options += ["-allowed_extensions", "ALL"]

    return options


def _add_note(notes: list[str] | None, text: str) -> None:
    """
    Log what was left out of a video, and keep it in the notes of the video
    :param notes: The notes of the video, None if they are not kept
    :param text: What was left out, and why
    :return: None
    """

    logging.warning(f"Reddit video: {text}")
    if notes is not None:
        notes.append(text)


def _quote_filter_value(value: str) -> str:
    """
    Quote a value (a path) for an option of a filter of ffmpeg, where a ':' or a '\\' would be taken
    as a part of the filter
    :param value: The value
    :return: The value, between quotes
    :raises RedditMediaError: If it has a character that can't be quoted (a quote, a line break)
    """

    if any(char in value for char in "'\n\r"):
        raise RedditMediaError(
            f"a path has a character that a filter of ffmpeg can't take: {value!r}"
        )

    return "'" + value.replace("\\", "\\\\").replace(":", "\\:") + "'"


def build_ffmpeg_command(
    ffmpeg: str,
    video: str,
    audio: str | None,
    output_path: str,
    burn_in: BurnIn | None = None,
) -> list[str]:
    """
    Build the command of ffmpeg that puts the picture and the sound of a video together. The picture
    and the sound are copied, which takes seconds. If the video has subtitles (burn_in) they are
    written on the picture, which is encoded again for it
    :param ffmpeg: The path of ffmpeg
    :param video: The file with the picture, or its address
    :param audio: The file with the sound, or its address. None if the video has none
    :param output_path: Where to save the video
    :param burn_in: The subtitles to write on the picture, None for none
    :return: The command
    :raises RedditMediaError: If a path can't be given to a filter of ffmpeg
    """

    # (warnings are what says that a piece of a playlist was left out, see run_ffmpeg)
    command = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin", "-y"]
    for source in [video] + ([audio] if audio else []):
        command += _get_input_options(source) + ["-i", source]

    command += ["-map", "0:v:0"]
    if burn_in is None:
        command += ["-c:v", "copy"]
    else:
        subtitles_filter = (
            f"subtitles=filename={_quote_filter_value(burn_in.subtitle_path)}"
            f":fontsdir={_quote_filter_value(FONTS_DIR)}"
        )
        command += [
            # (a picture is encoded with sides of an even number of pixels)
            "-vf",
            f"scale=trunc(iw/2)*2:trunc(ih/2)*2,{subtitles_filter}",
            "-c:v",
            "libx264",
            "-preset",
            BURN_IN_PRESET,
            "-crf",
            str(BURN_IN_CRF),
            "-pix_fmt",
            "yuv420p",
        ]
        if burn_in.max_video_kbps:
            command += [
                "-maxrate",
                f"{burn_in.max_video_kbps}k",
                "-bufsize",
                f"{burn_in.max_video_kbps * 2}k",
            ]

    if audio:
        # (the bitstream filter is what an mp4 needs for the audio of the segments of a playlist,
        # and it leaves alone the audio that doesn't need it)
        command += ["-map", "1:a:0", "-c:a", "copy", "-bsf:a", "aac_adtstoasc"]

    # The video can be watched while it is downloaded, which is what Telegram wants
    command += ["-movflags", "+faststart", output_path]
    return command


def run_ffmpeg(
    command: list[str],
    timeout: int | None = None,
    environment: dict[str, str] | None = None,
) -> None:
    """
    Run ffmpeg
    :param command: The command
    :param timeout: The seconds that ffmpeg may take, None for FFMPEG_TIMEOUT_SECONDS
    :param environment: The environment variables of ffmpeg, None for the ones of the bot
    :return: None
    :raises RedditMediaError: If ffmpeg fails
    """

    if timeout is None:
        timeout = FFMPEG_TIMEOUT_SECONDS

    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=environment,
        )
    except subprocess.TimeoutExpired:
        raise RedditMediaError(f"ffmpeg took more than {timeout} seconds") from None
    except OSError as e:
        raise RedditMediaError(f"ffmpeg can't run: {e}") from None

    if result.returncode != 0:
        raise RedditMediaError(f"ffmpeg failed: {result.stderr.strip()[-400:]}")

    # ffmpeg leaves out a piece of a playlist that it can't get and makes the video without it (a
    # part of the sound or the picture is missing), with nothing but this warning to say so
    skipped = next(
        (line for line in result.stderr.splitlines() if SKIPPED_PIECE_MESSAGE in line), None
    )
    if skipped is not None:
        raise RedditMediaError(f"ffmpeg left out a piece of the video: {skipped.strip()[-200:]}")


def _get_burn_in_environment() -> tuple[dict[str, str], str | None]:
    """
    Get the environment of the ffmpeg that writes subtitles on a video. Fontconfig (what finds the
    fonts) is told to know the fonts of the bot and no others: the computers that the bot runs on may
    have no fonts, nor the configuration of fontconfig, and then it only complains
    :return: The environment, and the file with the configuration of fontconfig (which is removed
    when ffmpeg is done), None if it could not be written
    """

    environment = dict(os.environ)
    config_path = None
    try:
        config_path = generate_temp_file_path(".conf")
        cache_dir = os.path.join(tempfile.gettempdir(), "fontconfig-cache-of-the-bot")
        with open(config_path, "w", encoding="utf-8") as config_file:
            config_file.write(
                '<?xml version="1.0"?>\n'
                '<!DOCTYPE fontconfig SYSTEM "fonts.dtd">\n'
                "<fontconfig>\n"
                f"  <dir>{xml_escape(FONTS_DIR)}</dir>\n"
                f"  <cachedir>{xml_escape(cache_dir)}</cachedir>\n"
                "</fontconfig>\n"
            )
        environment["FONTCONFIG_FILE"] = config_path
    except OSError as e:
        logging.warning(f"Reddit video: fontconfig is left as it is ({e})")
        _remove_quietly(config_path)
        return environment, None

    return environment, config_path


def _mux(
    ffmpeg: str,
    video: str,
    audio: str | None,
    output_path: str,
    burn_in: BurnIn | None = None,
    notes: list[str] | None = None,
) -> int:
    """
    Put the picture and the sound of a video together, with its subtitles written on the picture if
    it has them. A video that is made without its subtitles is better than none: if they can't be
    written on it (or it takes too long) it is made without them
    :param ffmpeg: The path of ffmpeg
    :param video: The file with the picture, or its address
    :param audio: The file with the sound, or its address
    :param output_path: Where to save the video
    :param burn_in: The subtitles to write on the picture, None for none
    :param notes: Where to say that the subtitles were left out, None to not say it
    :return: How many subtitles the video has (1 if they are written on it)
    :raises RedditMediaError: If ffmpeg fails
    """

    burn_in_error = None
    if burn_in is not None:
        environment, config_path = _get_burn_in_environment()
        try:
            run_ffmpeg(
                build_ffmpeg_command(ffmpeg, video, audio, output_path, burn_in),
                BURN_IN_TIMEOUT_SECONDS,
                environment,
            )
            return 1
        except RedditMediaError as e:
            burn_in_error = e
        finally:
            _remove_quietly(config_path)

        _remove_quietly(output_path)  # (what was written is not what is wanted)

    # If it fails again it was not because of the subtitles, and it is what is raised
    run_ffmpeg(build_ffmpeg_command(ffmpeg, video, audio, output_path))
    if burn_in_error is not None:
        _add_note(
            notes,
            f"no subtitles: ffmpeg could not write them on the picture ({describe_error(burn_in_error)})",
        )

    return 0


# -------------------------------------------------------------------------------------------------
# The subtitles that are written on the picture
# -------------------------------------------------------------------------------------------------

_ASS_STYLE_REGEX = re.compile(r"^Style:\s*Default,.*$", re.MULTILINE)
_ASS_DIALOGUE_REGEX = re.compile(r"^Dialogue:", re.MULTILINE)

# The size that a video is given when it is not known (what almost every video of reddit is)
DEFAULT_VIDEO_WIDTH = 1280
DEFAULT_VIDEO_HEIGHT = 720


def choose_subtitle(subtitles: list[HlsRendition]) -> HlsRendition | None:
    """
    Choose the subtitles that are written on a video, which has them in more than one language: the
    ones in English, or else the ones that the video shows by default, or else the first ones
    :param subtitles: The subtitles that the playlist of the video has
    :return: The subtitles, None if it has none
    """

    if not subtitles:
        return None

    return next(
        (
            subtitle
            for subtitle in subtitles
            if get_language_code(subtitle.language) in ("eng", "en")
        ),
        next((subtitle for subtitle in subtitles if subtitle.is_default), subtitles[0]),
    )


def build_subtitle_script(script: str, width: int, height: int) -> str:
    """
    Make the subtitles of a video (the script of ASS that ffmpeg makes of the captions of reddit)
    ready to be written on its picture: in the size of the video, so that the letters and the spaces
    are in its pixels, and with the style of the bot: the font that it has, white letters with a black
    edge, at the bottom, in the middle
    :param script: The script that ffmpeg made
    :param width: The width of the picture
    :param height: The height of the picture
    :return: The script
    :raises RedditMediaError: If it has no subtitle in it, or it is not a script that is known
    """

    if not _ASS_DIALOGUE_REGEX.search(script):
        raise RedditMediaError("the subtitles have no text in them")
    if not _ASS_STYLE_REGEX.search(script):
        raise RedditMediaError("the subtitles have no style that is known")

    size = max(12, round(min(width, height) * SUBTITLE_SIZE_RATIO))
    outline = max(1, round(size * SUBTITLE_OUTLINE_RATIO))
    margin_bottom = round(height * SUBTITLE_BOTTOM_MARGIN_RATIO)
    margin_side = round(width * SUBTITLE_SIDE_MARGIN_RATIO)
    style = (
        f"Style: Default,{SUBTITLE_FONT_NAME},{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,"
        f"0,0,0,0,100,100,0,0,1,{outline},0,2,{margin_side},{margin_side},{margin_bottom},1"
    )
    script = _ASS_STYLE_REGEX.sub(lambda match: style, script, count=1)

    for key, value in (("PlayResX", width), ("PlayResY", height)):
        line_regex = re.compile(rf"^{key}:.*$", re.MULTILINE)
        if line_regex.search(script):
            script = line_regex.sub(
                lambda match, key=key, value=value: f"{key}: {value}", script, 1
            )
        else:
            script = script.replace("[Script Info]", f"[Script Info]\n{key}: {value}", 1)

    return script


def _get_max_video_kbps(duration: int | None, max_bytes: int, has_audio: bool) -> int | None:
    """
    Get the most kilobits per second that a picture that is encoded again may have, so that the
    video fits in what Telegram takes
    :param duration: The seconds that the video lasts, None if it is not known
    :param max_bytes: The most bytes that the video may have
    :param has_audio: If the video has sound, which takes a part of the bytes
    :return: The kilobits per second, None if there is no way to tell
    """

    if not duration or duration <= 0:
        return None

    total_kbps = max_bytes * 8 * BURN_IN_SIZE_SHARE / duration / 1000
    return max(MIN_VIDEO_KBPS, int(total_kbps - (AUDIO_KBPS if has_audio else 0)))


def _can_burn_in(duration: int | None, notes: list[str] | None = None) -> bool:
    """
    Check if a video is short enough to have its subtitles written on it
    :param duration: The seconds that the video lasts, None if it is not known
    :param notes: Where to say that it is not, None to not say it
    :return: True if it is
    """

    if duration and duration > BURN_IN_MAX_SECONDS:
        _add_note(
            notes,
            f"no subtitles: the video lasts {duration} seconds, and they are written on videos"
            f" of up to {BURN_IN_MAX_SECONDS}",
        )
        return False

    return True


def _make_burn_in(
    ffmpeg: str,
    subtitle_source: str,
    width: int | None,
    height: int | None,
    duration: int | None,
    max_bytes: int,
    has_audio: bool,
    notes: list[str] | None = None,
) -> BurnIn | None:
    """
    Get the subtitles of a video ready to be written on its picture: ffmpeg reads them (the
    playlist of them, or the file) and makes a script of them, which is given the style of the bot
    :param ffmpeg: The path of ffmpeg
    :param subtitle_source: The file with the subtitles of the video, or its address
    :param width: The width of the picture, None if it is not known
    :param height: The height of the picture, None if it is not known
    :param duration: The seconds that the video lasts, None if it is not known
    :param max_bytes: The most bytes that the video may have
    :param has_audio: If the video has sound
    :param notes: Where to say why there are none, None to not say it
    :return: The subtitles. None if they can't be written (they are not text, they are empty, the
    video is too long...), which is no reason to lose the video: it goes without them
    """

    if not _can_burn_in(duration, notes):
        return None

    width = width or DEFAULT_VIDEO_WIDTH
    height = height or DEFAULT_VIDEO_HEIGHT
    script_path = generate_temp_file_path(".ass")

    try:
        run_ffmpeg(
            [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin", "-y"]
            + _get_input_options(subtitle_source)
            + ["-i", subtitle_source, "-map", "0:s:0", "-f", "ass", script_path]
        )
        with open(script_path, encoding="utf-8", errors="replace") as script_file:
            script = build_subtitle_script(script_file.read(), width, height)
        with open(script_path, "w", encoding="utf-8") as script_file:
            script_file.write(script)
    except (RedditMediaError, OSError) as e:
        _remove_quietly(script_path)
        _add_note(notes, f"no subtitles: they can't be read ({describe_error(e)})")
        return None

    return BurnIn(script_path, width, height, _get_max_video_kbps(duration, max_bytes, has_audio))


# -------------------------------------------------------------------------------------------------
# How long a video really is
# -------------------------------------------------------------------------------------------------

# The time that ffmpeg got to in what it read ("out_time=00:01:12.034000", with a minus sign when
# the stream begins before the time that it counts from)
_OUT_TIME_REGEX = re.compile(r"^out_time=(-?)(\d+):(\d{2}):(\d{2}(?:\.\d+)?)\s*$", re.MULTILINE)


def measure_stream_seconds(path: str, stream: str) -> float | None:
    """
    Get how long the picture ("v") or the sound ("a") of a file really lasts. It is not what the
    header of the file says: a file that was cut has in its header the length of the whole of it
    (that is how a video of 1 minute 12 seconds was sent with 4 of them, or with a picture that stops
    while the sound goes on). ffmpeg reads the stream to its end without decoding it, which takes
    less than a second, and the time that it got to is how long it lasts. It blocks, so it has to run
    in a thread
    :param path: The file
    :param stream: "v" for the picture, "a" for the sound
    :return: The seconds, None if it can't be said (ffmpeg is not installed, or the file has no
    such stream)
    """

    ffmpeg = get_ffmpeg_path()
    if not ffmpeg:
        return None

    try:
        result = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-v",
                "error",
                "-i",
                path,
                "-map",
                f"0:{stream}:0",
                "-c",
                "copy",
                "-f",
                "null",
                "-",
                "-progress",
                "pipe:1",
                "-nostats",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None

    times = _OUT_TIME_REGEX.findall(result.stdout)
    if not times:
        return None

    sign, hours, minutes, seconds = times[-1]
    total = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    return 0.0 if sign else total


def check_video_length(
    path: str, expected_seconds: float | None, has_audio: bool
) -> StreamLengths:
    """
    Check that the picture and the sound of a video last what they have to: what reddit says that
    the video lasts, or when it doesn't say it, as much as the longest of the two. A video whose
    picture or sound was cut (a download that stopped, a piece of a playlist that was not got) is not
    to be sent: it is the video that is stuck after a few seconds, or that has only the first ones
    :param path: The file
    :param expected_seconds: The seconds that the video lasts, None if it is not known
    :param has_audio: If the video has sound
    :return: How long the picture and the sound last
    :raises RedditMediaError: If one of them is shorter than it has to be
    """

    lengths = StreamLengths(
        video=measure_stream_seconds(path, "v"),
        audio=measure_stream_seconds(path, "a") if has_audio else None,
    )
    if lengths.video is None:
        return lengths  # (ffmpeg can't say, the file is taken as it is)

    measured = [
        (name, seconds)
        for name, seconds in (("picture", lengths.video), ("sound", lengths.audio))
        if seconds is not None
    ]
    reference = (
        float(expected_seconds) if expected_seconds else max(seconds for _, seconds in measured)
    )
    tolerance = min(LENGTH_TOLERANCE_SECONDS, reference * LENGTH_TOLERANCE_RATIO)
    minimum = max(0.0, reference * MIN_LENGTH_RATIO - tolerance)

    for name, seconds in measured:
        if seconds < minimum:
            raise RedditMediaError(
                f"the video is shorter than it should be: its {name} lasts {seconds:.0f}"
                f" seconds of {reference:.0f}"
            )

    return lengths


def _remove_quietly(*paths: str | None) -> None:
    """
    Remove files, if they are there
    :param paths: The files
    :return: None
    """

    for path in paths:
        if path:
            try:
                os.remove(path)
            except OSError:
                pass


def _get_size(path: str) -> int:
    """
    Get the size of a file
    :param path: The file
    :return: Its size, in bytes
    """

    return os.path.getsize(path)


@dataclass
class VideoInfo:
    """What is known of a video or a GIF that is a file (None for what is not)"""

    width: int | None = None
    height: int | None = None
    duration: int | None = None
    # The codec of the picture and the one of the sound (None if the file has no sound)
    video_codec: str | None = None
    audio_codec: str | None = None


_DURATION_REGEX = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
# The line of the picture of the file: "Stream #0:0: Video: h264 (High), yuv420p, 1280x720 [SAR..."
# (the size is the first thing that is two numbers with an x between them, whole: the code of the
# format that comes before it is 0x31637661, and 0 is only one digit)
_VIDEO_STREAM_REGEX = re.compile(r"Stream #\d+:\d+.*?: Video: (\w+).*?\b(\d{2,5})x(\d{2,5})\b")
# The line of the sound of the file: "Stream #0:1(und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz"
_AUDIO_STREAM_REGEX = re.compile(r"Stream #\d+:\d+.*?: Audio: (\w+)")


def probe_video(path: str) -> VideoInfo:
    """
    Get the size and the duration of a video or a GIF. Telegram needs them to show it, and with
    MTProto the sender has to say them (the Bot API finds them out by itself). ffmpeg says them
    (the installs of it don't all have ffprobe). It blocks, so it has to run in a thread
    :param path: The file
    :return: What ffmpeg says of the file, nothing of what it doesn't (it is not installed, or
    can't read the file)
    """

    ffmpeg = get_ffmpeg_path()
    if not ffmpeg:
        return VideoInfo()

    try:
        # With no output file ffmpeg says what the input is, and fails: that is how it is asked
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostdin", "-i", path],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except (subprocess.TimeoutExpired, OSError):
        return VideoInfo()

    info = VideoInfo()
    stream = _VIDEO_STREAM_REGEX.search(result.stderr)
    if stream:
        info.video_codec = stream.group(1).lower()
        info.width, info.height = int(stream.group(2)), int(stream.group(3))

    audio_stream = _AUDIO_STREAM_REGEX.search(result.stderr)
    if audio_stream:
        info.audio_codec = audio_stream.group(1).lower()

    duration = _DURATION_REGEX.search(result.stderr)
    if duration:
        hours, minutes, seconds = duration.groups()
        info.duration = round(int(hours) * 3600 + int(minutes) * 60 + float(seconds))

    return info


# -------------------------------------------------------------------------------------------------
# The ways to get the video
# -------------------------------------------------------------------------------------------------


def _get_video_id(source: RedditVideoSource) -> str | None:
    """
    Get the id of a video of reddit (the one in https://v.redd.it/<id>/...)
    :param source: The video
    :return: The id, None if the video doesn't say it
    """

    for url in (source.fallback_url, source.hls_url, source.dash_url):
        if url and (match := re.match(r"https?://v\.redd\.it/([^/?#]+)", url)):
            return match.group(1)

    return None


def _read_dash_manifest(source: RedditVideoSource) -> DashManifest | None:
    """
    Read the manifest of a video, which says which files it has (the sound among them)
    :param source: The video
    :return: What it lists, None if it can't be read (reddit has none for the video, or it doesn't
    give it): the files are then looked for by their names
    """

    manifest_url = source.dash_url
    if not manifest_url and (video_id := _get_video_id(source)):
        manifest_url = f"https://v.redd.it/{video_id}/DASHPlaylist.mpd"
    if not manifest_url:
        return None

    path = generate_temp_file_path(".mpd")
    try:
        # (quiet: the files are looked for by their names if it is not there)
        fetch_to_file(manifest_url, path, timeout=DOWNLOAD_TIMEOUT_SECONDS, quiet=True)
        with open(path, encoding="utf-8", errors="replace") as manifest_file:
            return parse_dash_manifest(manifest_file.read(MAX_MANIFEST_CHARACTERS), manifest_url)
    except (RedditMediaError, OSError) as e:  # (OSError: reddit or the network failed)
        logging.info(
            f"Reddit video {_get_video_id(source)}: its manifest can't be used,"
            f" the files are looked for by their names ({describe_error(e)})"
        )
        return None
    finally:
        _remove_quietly(path)


def _get_file_name_prefixes(source: RedditVideoSource) -> list[str]:
    """
    Get the ways that the files of a video may be named (DASH_720.mp4, CMAF_720.mp4), the one of the
    file that the post gives first
    :param source: The video
    :return: The prefixes of the names
    """

    name = urllib.parse.urlparse(source.fallback_url or "").path.rsplit("/", 1)[-1]
    own = name.split("_", 1)[0].upper()

    return ([own] if own in FILE_NAME_PREFIXES else []) + [
        prefix for prefix in FILE_NAME_PREFIXES if prefix != own
    ]


def _get_audio_urls_to_try(base_url: str, prefixes: list[str]) -> list[str]:
    """
    Get the places where the sound of a video can be, when its manifest doesn't say it: the names that
    the files with the sound have had, the best quality first
    :param base_url: The folder of the files of the video
    :param prefixes: The ways that the files of the video may be named (the likeliest first)
    :return: The addresses
    """

    names = [f"{prefix}_{ending}" for ending in AUDIO_FILE_ENDINGS for prefix in prefixes]
    names += [name for name in AUDIO_FILE_NAMES if name not in names]
    return [f"{base_url}/{name}" for name in names]


def _get_burn_in_max_pixels(duration: int | None) -> int:
    """
    Get the most pixels that the picture of a video may have when it is encoded again to write its
    subtitles on it: all that reddit has for a video that is short, and less for one that is long (so that
    it is done in the time that there is)
    :param duration: The seconds that the video lasts, None if it is not known
    :return: The pixels
    """

    if duration and duration > BURN_IN_FULL_QUALITY_SECONDS:
        return BURN_IN_LONG_VIDEO_PIXELS

    return BURN_IN_MAX_PIXELS


def _check_sound(path: str, expected: bool) -> None:
    """
    Check that a video that was put together has the sound that it has to have (that it was not lost
    in the way: a file that has no sound is not what a video that has it is sent as)
    :param path: The video
    :param expected: If the sound was put in it
    :return: None
    :raises RedditMediaError: If it was and the file has none
    """

    if not expected:
        return

    info = probe_video(path)
    if info.video_codec is not None and info.audio_codec is None:
        raise RedditMediaError("the video that was made has no sound in it")


def _prepare_with_hls(
    ffmpeg: str, source: RedditVideoSource, max_bytes: int, burn_subtitles: bool = True
) -> PreparedVideo:
    """
    Get the video through its playlist (HLS)
    :param ffmpeg: The path of ffmpeg
    :param source: The video
    :param max_bytes: The most bytes that the video may have
    :param burn_subtitles: True to write the subtitles of the video on its picture
    :return: The video
    :raises RedditMediaError: If it can't be done, or the video that was made is shorter than it
    has to be
    :raises RedditMediaUnavailableError: If it is too big in every quality
    """

    playlist_url = source.hls_url
    if not playlist_url and (video_id := _get_video_id(source)):
        playlist_url = f"https://v.redd.it/{video_id}/HLSPlaylist.m3u8"
    if not playlist_url:
        raise RedditMediaError("the video has no playlist")

    playlist_url = add_subtitles_to_playlist_url(playlist_url)
    playlist_path = generate_temp_file_path(".m3u8")
    try:
        # (quiet: if the playlist is not there the files of the video are tried next, and whoever
        # asks says what failed if nothing works)
        fetch_to_file(playlist_url, playlist_path, timeout=DOWNLOAD_TIMEOUT_SECONDS, quiet=True)
        with open(playlist_path, encoding="utf-8", errors="replace") as playlist_file:
            variants = parse_hls_master_playlist(playlist_file.read(), playlist_url)
    finally:
        _remove_quietly(playlist_path)

    if not variants:
        raise RedditMediaError("the playlist has no video in it")

    # The qualities that fit, estimated with the bitrate of them (a playlist may not say it)
    candidates = variants
    if source.duration:
        fitting = [
            variant
            for variant in variants
            if variant.bandwidth == 0 or variant.bandwidth * source.duration / 8 <= max_bytes
        ]
        candidates = fitting or variants[-1:]

    # The subtitles are written on the picture, which is encoded again then: of the qualities, the
    # ones that have no more pixels than a small host encodes in the time that there is (all of reddit's
    # for a video that is short) are the ones to use (the best quality of a video that has no
    # subtitles is not given up for it)
    if burn_subtitles and any(variant.subtitles for variant in candidates):
        max_pixels = _get_burn_in_max_pixels(source.duration)
        light = [
            variant
            for variant in candidates
            if not variant.width
            or not variant.height
            or variant.width * variant.height <= max_pixels
        ]
        candidates = light or candidates[-1:]

    was_too_big = False
    for variant in candidates[:MAX_QUALITIES_TRIED]:
        audio = next(
            (rendition for rendition in variant.audios if rendition.is_default),
            variant.audios[0] if variant.audios else None,
        )
        has_audio = audio is not None
        if source.has_audio and not has_audio:
            raise RedditMediaError("the playlist lists no sound, and reddit says the video has it")

        width = variant.width or source.width
        height = variant.height or source.height
        subtitle = choose_subtitle(variant.subtitles) if burn_subtitles else None

        notes: list[str] = []
        burn_in = None
        output_path = generate_temp_file_path(".mp4")
        try:
            if subtitle is not None:
                burn_in = _make_burn_in(
                    ffmpeg,
                    subtitle.url,
                    width,
                    height,
                    source.duration,
                    max_bytes,
                    has_audio,
                    notes,
                )

            subtitle_count = _mux(
                ffmpeg, variant.url, audio.url if audio else None, output_path, burn_in, notes
            )
            if _get_size(output_path) <= max_bytes:
                _check_sound(output_path, has_audio)
                check_video_length(output_path, source.duration, has_audio)
                return PreparedVideo(
                    path=output_path,
                    width=width,
                    height=height,
                    duration=source.duration,
                    has_audio=has_audio,
                    subtitle_count=subtitle_count,
                    way="playlist",
                    notes=notes,
                )

            was_too_big = True
            _remove_quietly(output_path)
        except BaseException:
            _remove_quietly(output_path)
            raise
        finally:
            _remove_quietly(burn_in.subtitle_path if burn_in else None)

    if was_too_big:
        raise RedditMediaUnavailableError("the video is too big for Telegram, in every quality")
    raise RedditMediaError("no quality of the video could be put together")


def _get_content_length(url: str) -> int | None:
    """
    Ask how big a file is
    :param url: The address of the file
    :return: Its size in bytes, None if the host doesn't say it
    """

    request = urllib.request.Request(url, method="HEAD", headers=get_browser_headers(url))
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            length = response.headers.get("Content-Length")
            return int(length) if length and length.isdigit() else None
    except (urllib.error.URLError, OSError):
        return None


def _download_first_that_exists(urls: list[str], extension: str) -> tuple[str, str] | None:
    """
    Download the first of some files that is there
    :param urls: The addresses of the files
    :param extension: The extension for the file that is saved
    :return: (the path of the file, the address it was downloaded from), None if none is there
    """

    for url in urls:
        path = generate_temp_file_path(extension)
        try:
            # (quiet: most of the files that are asked for are not there, which is how it is known)
            fetch_to_file(url, path, timeout=DOWNLOAD_TIMEOUT_SECONDS, quiet=True)
            return path, url
        except urllib.error.HTTPError as e:
            # Reddit answers 403 (not 404) for a file that the video doesn't have
            if e.code not in GONE_STATUS_CODES:
                raise

    return None


def _get_file_label(url: str | None) -> str:
    """
    Get how a file of a video is called in the logs
    :param url: The address of the file
    :return: The name of the file, "none" if there is no file
    """

    return urllib.parse.urlparse(url).path.rsplit("/", 1)[-1] if url else "none"


def _fits_pixels(height: int, source: RedditVideoSource, max_pixels: int) -> bool:
    """
    Check that the picture of a video in a quality has no more pixels than are let
    :param height: The height of the quality, 0 if it is not known
    :param source: The video, whose proportions the width of the quality is estimated with
    :param max_pixels: The most pixels
    :return: True if it has no more (or it is not known)
    """

    if not height:
        return True

    ratio = source.width / source.height if source.width and source.height else 16 / 9
    return height * round(height * ratio) <= max_pixels


def _get_video_files(
    source: RedditVideoSource,
    manifest: DashManifest | None,
    base_url: str,
    video_url: str,
    prefixes: list[str],
) -> list[tuple[int, str]]:
    """
    Get the files with the picture of a video, one for each quality that it has
    :param source: The video
    :param manifest: What the manifest of the video lists, None if it could not be read
    :param base_url: The folder of the files of the video
    :param video_url: The address of the file that the post gives
    :param prefixes: The ways that the files of the video may be named (the likeliest first)
    :return: (the height of the picture, the address of the file), the best quality first. The
    height is 0 when it is not known
    """

    own_height = source.height or 0

    if manifest is not None and manifest.video_urls:
        files = list(manifest.video_urls)
        if all(url.split("?")[0] != video_url for _, url in files):
            files.append((own_height, video_url))
        return sorted(files, key=lambda file: -file[0])

    # (the files of a video are all named in the same way, the one of the file that the post gives)
    files = [(own_height, video_url)]
    for quality in DASH_HEIGHTS:
        url = f"{base_url}/{prefixes[0]}_{quality}.mp4"
        if (not own_height or quality < own_height) and url != video_url:
            files.append((quality, url))

    return files


def _prepare_with_dash_files(
    ffmpeg: str, source: RedditVideoSource, max_bytes: int, burn_subtitles: bool = True
) -> PreparedVideo:
    """
    Get the video through its files: the one of the picture, the one of the sound and the one of the
    captions, which are next to the one that the post gives. The manifest of the video says which
    ones it has (the files are looked for by the names that reddit has given them when it can't be
    read)
    :param ffmpeg: The path of ffmpeg
    :param source: The video
    :param max_bytes: The most bytes that the video may have
    :param burn_subtitles: True to write the captions of the video on its picture
    :return: The video
    :raises RedditMediaError: If it can't be done, the sound of a video that has it is not found,
    or the video that was made is shorter than it has to be
    :raises RedditMediaUnavailableError: If it is too big in every quality
    """

    if not source.fallback_url:
        raise RedditMediaError("the video has no file")

    video_url = source.fallback_url.split("?")[0]
    base_url = video_url.rsplit("/", 1)[0]
    prefixes = _get_file_name_prefixes(source)
    manifest = _read_dash_manifest(source)

    # Where the sound is: what the manifest lists, which is what the video has (what reddit says in the
    # post of it, that it has none, is not believed over it: it is the one thing that is not known to
    # be right, and a video that is sent without the sound that it has is the one that is noticed). If
    # the manifest can't be read: the names that the sound has had, unless reddit says that there is none
    audio_urls: list[str]
    if manifest is not None:
        audio_urls = manifest.audio_urls
    elif source.has_audio is False:
        audio_urls = []
    else:
        audio_urls = _get_audio_urls_to_try(base_url, prefixes)

    # (the captions that the manifest lists, the ones in English first, and the name that they have
    # had)
    caption_urls = sorted(
        manifest.caption_urls if manifest is not None else [],
        key=lambda url: "_en." not in url.lower(),
    )
    if f"{base_url}/{CAPTIONS_FILE_NAME}" not in caption_urls:
        caption_urls.append(f"{base_url}/{CAPTIONS_FILE_NAME}")

    audio_file = captions_file = None
    video_path = output_path = burn_in = None
    try:
        audio_file = _download_first_that_exists(audio_urls, ".mp4") if audio_urls else None
        sound_notes: list[str] = []
        if audio_file is None:
            # A video that has sound (reddit says it, or it doesn't say and there are files that could
            # be it) whose sound was not found is not one that is sent without: the other way (the
            # playlist) says what sound it has, whatever the files are called
            if source.has_audio or (source.has_audio is None and audio_urls):
                raise RedditMediaError(
                    f"the sound of the video was not found ({len(audio_urls)} places were looked"
                    f" at: {', '.join(_get_file_label(url) for url in audio_urls) or 'none'})"
                )
            if audio_urls:
                # (reddit says that the video has none, or it would have been an error above)
                _add_note(
                    sound_notes,
                    "no sound: the manifest of the video lists one, but its file was not found"
                    " (reddit says that the video has none)",
                )

        if burn_subtitles:
            captions_file = _download_first_that_exists(caption_urls, ".vtt")
        audio_bytes = _get_size(audio_file[0]) if audio_file else 0

        # The qualities of the picture, the best one first. The subtitles are written on the picture,
        # which is encoded again then: the qualities that have no more pixels than a small host
        # encodes in the time that there is are the ones to use (the best quality of a video that has
        # no subtitles is not given up for it)
        video_files = _get_video_files(source, manifest, base_url, video_url, prefixes)
        if captions_file:
            max_pixels = _get_burn_in_max_pixels(source.duration)
            video_files = [
                file for file in video_files if _fits_pixels(file[0], source, max_pixels)
            ] or video_files[-1:]

        was_too_big = False
        too_big_count = 0
        for _, url in video_files:
            if too_big_count >= MAX_QUALITIES_TRIED:
                break

            size = _get_content_length(url)
            if size is not None and size + audio_bytes > max_bytes:
                was_too_big = True
                too_big_count += 1
                continue

            video_path = generate_temp_file_path(".mp4")
            try:
                # (quiet: the qualities that the video has are not known when its manifest could not
                # be read, and whoever asks says what failed if nothing works)
                fetch_to_file(url, video_path, timeout=DOWNLOAD_TIMEOUT_SECONDS, quiet=True)
            except urllib.error.HTTPError as e:
                # The video has no file for that quality
                if e.code in GONE_STATUS_CODES:
                    _remove_quietly(video_path)
                    video_path = None
                    continue
                raise

            if _get_size(video_path) + audio_bytes > max_bytes:
                was_too_big = True
                too_big_count += 1
                _remove_quietly(video_path)
                video_path = None
                continue

            has_audio = audio_file is not None
            notes = list(sound_notes)
            if captions_file:
                info = probe_video(video_path)
                burn_in = _make_burn_in(
                    ffmpeg,
                    captions_file[0],
                    info.width or source.width,
                    info.height or source.height,
                    source.duration,
                    max_bytes,
                    has_audio,
                    notes,
                )

            output_path = generate_temp_file_path(".mp4")
            subtitle_count = _mux(
                ffmpeg,
                video_path,
                audio_file[0] if audio_file else None,
                output_path,
                burn_in,
                notes,
            )
            _remove_quietly(video_path, burn_in.subtitle_path if burn_in else None)
            video_path = burn_in = None

            # (the picture that is encoded again for the subtitles has the size that they say)
            if _get_size(output_path) > max_bytes:
                was_too_big = True
                too_big_count += 1
                _remove_quietly(output_path)
                output_path = None
                continue

            _check_sound(output_path, has_audio)
            check_video_length(output_path, source.duration, has_audio)
            logging.info(
                f"Reddit video {_get_video_id(source)}: made of the files {_get_file_label(url)},"
                f" {_get_file_label(audio_file[1] if audio_file else None)} (sound) and"
                f" {_get_file_label(captions_file[1] if captions_file else None)} (captions)"
            )
            prepared = PreparedVideo(
                path=output_path,
                width=source.width,
                height=source.height,
                duration=source.duration,
                has_audio=has_audio,
                subtitle_count=subtitle_count,
                way="files",
                notes=notes,
            )
            output_path = None
            return prepared

        if was_too_big:
            raise RedditMediaUnavailableError(
                "the video is too big for Telegram, in every quality"
            )
        raise RedditMediaError("no file of the video could be downloaded")

    finally:
        _remove_quietly(
            audio_file[0] if audio_file else None,
            captions_file[0] if captions_file else None,
            video_path,
            output_path,
            burn_in.subtitle_path if burn_in else None,
        )


def _prepare_video_only(source: RedditVideoSource, max_bytes: int) -> PreparedVideo:
    """
    Get the picture of the video alone, as the bot did before the sound was added to it
    :param source: The video
    :param max_bytes: The most bytes that the video may have
    :return: The video
    :raises RedditMediaError: If the post has no file for the video, or the one that was downloaded
    is shorter than the video is
    :raises RedditMediaUnavailableError: If it is too big
    """

    if not source.fallback_url:
        raise RedditMediaError("the video has no file")

    path = generate_temp_file_path(".mp4")
    try:
        fetch_to_file(source.fallback_url.split("?")[0], path, timeout=DOWNLOAD_TIMEOUT_SECONDS)
        if _get_size(path) > max_bytes:
            raise RedditMediaUnavailableError("the video is too big for Telegram")
        check_video_length(path, source.duration, False)
    except urllib.error.HTTPError as e:
        _remove_quietly(path)
        if e.code in GONE_STATUS_CODES:
            raise RedditMediaUnavailableError(f"the video is gone ({e})") from None
        raise
    except BaseException:
        _remove_quietly(path)
        raise

    return PreparedVideo(
        path=path,
        width=source.width,
        height=source.height,
        duration=source.duration,
        way="picture",
    )


def _get_video_ways() -> list[tuple[str, Callable[..., PreparedVideo]]]:
    """
    Get the ways that a video is put together in, the one to try first first: its files (the
    picture, the sound and the captions, each of them downloaded by the name that the manifest of the
    video gives it), and its playlist (the HLS one, which ffmpeg downloads)
    :return: (the name of the way, what makes the video in it), each of them
    """

    return [("files", _prepare_with_dash_files), ("playlist", _prepare_with_hls)]


def prepare_reddit_video(
    source: RedditVideoSource,
    max_bytes: int = MAX_VIDEO_BYTES,
    with_sound: bool = True,
    burn_subtitles: bool = True,
) -> PreparedVideo:
    """
    Get the video of a reddit post as a file that Telegram plays, with its sound and its subtitles
    (written on the picture). It blocks while it downloads, so it has to run in a thread
    :param source: The video
    :param max_bytes: The most bytes that the video may have
    :param with_sound: False for a video that has no sound (reddit makes videos of the GIFs that
    are posted, which are the picture alone): there is nothing to put together then
    :param burn_subtitles: False to leave the subtitles out (writing them on the picture takes
    the time of encoding it)
    :return: The video. It is a temporary file, which whoever asks for it removes. What was left
    out of it, and why, is in its notes
    :raises RedditMediaUnavailableError: If the video is too big for Telegram
    :raises RedditMediaError: If there is no way to get it, or the one that there is gets less of it
    than it has
    :raises urllib.error.URLError: If reddit can't be reached
    """

    if not with_sound:
        return _prepare_video_only(source, max_bytes)

    ffmpeg = get_ffmpeg_path()
    failures: list[str] = []

    if ffmpeg:
        for way_name, way in _get_video_ways():
            try:
                video = way(ffmpeg, source, max_bytes, burn_subtitles)
            except RedditMediaUnavailableError:
                raise
            except Exception as e:
                failures.append(f"{way_name}: {describe_error(e)}")
                continue

            if failures:
                # (what failed is said even when the next way works: it is the only place where
                # it is known why a video was not made in the way that comes first)
                logging.warning(
                    f"Reddit video {_get_video_id(source)}: the way that comes first failed, it was"
                    f" made through its {way_name} ({'; '.join(failures)})"
                )
            return video
    else:
        failures.append("ffmpeg is not installed")

    logging.warning(
        f"Reddit video {_get_video_id(source)} goes without sound and subtitles"
        f" ({'; '.join(failures)})"
    )
    video = _prepare_video_only(source, max_bytes)
    video.notes.append(f"sent without sound and subtitles ({'; '.join(failures)})")
    return video


def _is_link_of(url: str | None, sites: tuple[str, ...]) -> bool:
    """
    Check if an address is of a page of one of some sites (or of a part of one: www.youtube.com is of youtube.com)
    :param url: The address
    :param sites: The sites
    :return: True if it is
    """

    if not url:
        return False

    try:
        parsed = urllib.parse.urlparse(url.strip())
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False

    if parsed.scheme not in ("http", "https"):
        return False

    return any(host == site or host.endswith("." + site) for site in sites)


def is_video_link(url: str | None) -> bool:
    """
    Check if an address is of a page of one of the sites of videos that the bot downloads from
    :param url: The address
    :return: True if it is
    """

    return _is_link_of(url, VIDEO_LINK_HOSTS)


def is_youtube_link(url: str | None) -> bool:
    """
    Check if an address is of a page of YouTube
    :param url: The address
    :return: True if it is
    """

    return _is_link_of(url, YOUTUBE_HOSTS)


# -------------------------------------------------------------------------------------------------
# Pictures and GIFs
# -------------------------------------------------------------------------------------------------


def _get_extension(url: str, default: str, allowed: tuple[str, ...]) -> str:
    """
    Get the extension that the file of an address has
    :param url: The address
    :param default: The extension to give if the address has none that is allowed
    :param allowed: The extensions that are allowed
    :return: The extension, with its dot
    """

    extension = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower()
    return extension if extension in allowed else default


def _save_jpeg(image: Image.Image, path: str, quality: int) -> None:
    """
    Save a picture as a JPEG, with the colours of every pixel from PHOTO_FULL_COLOUR_QUALITY on. The
    encoder that makes the smallest file needs the whole file in a buffer that it sizes by a guess
    (twice the pixels), and a picture of fine noise (a grainy photo) can need more than that: it
    fails then ("broken data stream"), and the picture is saved by the plain encoder, which has no
    such limit (its file is a little bigger)
    :param image: The picture, in RGB
    :param path: Where to save it
    :param quality: The quality of the JPEG (1 to 95)
    :return: None
    :raises OSError: If the picture can't be written in either way (a full disk, for one)
    """

    options = {"subsampling": 0} if quality >= PHOTO_FULL_COLOUR_QUALITY else {}
    try:
        image.save(path, "JPEG", quality=quality, optimize=True, **options)
    except OSError:
        image.save(path, "JPEG", quality=quality, optimize=False, **options)


def _fit_photo(path: str) -> str:
    """
    Make a photo what Telegram takes: a JPEG or a PNG (a WebP, which the hosts of reddit send as
    well, is not a photo for it), of no more than 10 MB, and not too tall or wide
    :param path: The file of the photo
    :return: The same file if it already is, or the one of a JPEG that is (the first is removed
    then)
    :raises RedditMediaUnavailableError: If it is not a picture, or can't be made small enough
    """

    try:
        with Image.open(path) as image:
            width, height = image.size
            if (
                image.format in PHOTO_FORMATS
                and _get_size(path) <= MAX_PHOTO_BYTES
                and width + height <= MAX_PHOTO_SIDES_SUM
            ):
                return path

            # A JPEG has no transparency: what there is of it is put on white
            picture = image.convert("RGBA")
            background = Image.new("RGBA", picture.size, (255, 255, 255, 255))
            picture = Image.alpha_composite(background, picture).convert("RGB")
    except (UnidentifiedImageError, Image.DecompressionBombError) as e:
        raise RedditMediaUnavailableError(f"the file is not a picture ({e})") from None

    sides_scale = min(1.0, MAX_PHOTO_SIDES_SUM / (width + height))
    output_path = generate_temp_file_path(".jpg")
    try:
        for scale, quality in PHOTO_SHRINK_STEPS:
            scale *= sides_scale
            size = (max(1, int(width * scale)), max(1, int(height * scale)))
            resized = (
                picture if size == picture.size else picture.resize(size, Image.Resampling.LANCZOS)
            )
            _save_jpeg(resized, output_path, quality)

            if _get_size(output_path) <= MAX_PHOTO_BYTES:
                _remove_quietly(path)
                return output_path
    except BaseException:
        _remove_quietly(output_path)
        raise

    _remove_quietly(output_path)
    raise RedditMediaUnavailableError("the photo is too big for Telegram, even made smaller")


def _flatten_picture(image: Image.Image) -> Image.Image:
    """
    Make a picture one that has no transparency (a JPEG has none): what there is of it is put on white
    :param image: The picture, as it was opened
    :return: The picture, in RGB
    """

    picture = ImageOps.exif_transpose(image).convert("RGBA")
    background = Image.new("RGBA", picture.size, (255, 255, 255, 255))
    return Image.alpha_composite(background, picture).convert("RGB")


def _get_slideshow_box(width: int, height: int) -> tuple[int, int]:
    """
    Get the size of the box that holds a picture of a slideshow: it has the shape of the frame where
    Telegram shows it, and the picture takes SLIDESHOW_SAFE_SHARE of it at the most (the rest is what a
    phone that cuts more than another one cuts)
    :param width: The width of the picture
    :param height: The height of the picture
    :return: The width and the height of the box
    """

    box_width = math.ceil(max(width, height * SLIDESHOW_FRAME_ASPECT) / SLIDESHOW_SAFE_SHARE)
    return box_width, math.ceil(box_width / SLIDESHOW_FRAME_ASPECT)


def fit_photo_to_slideshow(path: str) -> str:
    """
    Make a picture one that Telegram shows whole in a slideshow. Telegram shows each picture of one
    in a box that is as wide as the message and of a fixed height, and it fills the box with the
    picture, cutting what goes out of it: the sides of a picture that is wide (the subtitles of a
    screenshot), the top and the bottom of one that is tall. So the picture is put in the middle of a
    box of that shape, with what is around it made of the picture itself (blurred), and it is only
    what is around it that Telegram cuts. The picture keeps all of its pixels. One that already has the
    shape of the box (or about) is left as it is. Not for the picture of a post that has no slideshow
    (it is shown as it is)
    :param path: The file of the picture (one that Telegram takes: see download_photo)
    :return: The same file if the picture has about the shape of the box, or the file of a JPEG that is
    one that has it (the first is removed then)
    :raises RedditMediaUnavailableError: If it is not a picture, or can't be made small enough
    """

    try:
        with Image.open(path) as image:
            picture = _flatten_picture(image)
    except (UnidentifiedImageError, Image.DecompressionBombError) as e:
        raise RedditMediaUnavailableError(f"the file is not a picture ({e})") from None

    width, height = picture.size
    if SLIDESHOW_KEEP_ASPECTS[0] <= width / height <= SLIDESHOW_KEEP_ASPECTS[1]:
        return path

    # The box that holds the picture and the space that it is let to leave to what Telegram cuts
    canvas_width, canvas_height = _get_slideshow_box(width, height)
    if canvas_width + canvas_height > MAX_PHOTO_SIDES_SUM:
        # Telegram takes no picture of more than MAX_PHOTO_SIDES_SUM pixels between its sides, and the
        # box of a picture that is long (a strip of a comic, a banner) is much bigger than it: the
        # picture is made smaller now, as the box would be later, and not after a box of 100 megapixels
        # was built (which a small host can't)
        scale = MAX_PHOTO_SIDES_SUM * 0.99 / (canvas_width + canvas_height)
        picture = picture.resize(
            (max(1, int(width * scale)), max(1, int(height * scale))), Image.Resampling.LANCZOS
        )
        width, height = picture.size
        canvas_width, canvas_height = _get_slideshow_box(width, height)

    # What is around the picture: a very small copy of it, made as big as the box (so it is soft) and
    # blurred, a little darker so that the picture is what is seen
    small = picture.copy()
    small.thumbnail((64, 64), Image.Resampling.LANCZOS)
    cover = max(canvas_width / small.width, canvas_height / small.height)
    background = small.resize(
        (math.ceil(small.width * cover), math.ceil(small.height * cover)), Image.Resampling.BICUBIC
    )
    left = (background.width - canvas_width) // 2
    top = (background.height - canvas_height) // 2
    background = background.crop((left, top, left + canvas_width, top + canvas_height))
    background = background.filter(ImageFilter.GaussianBlur(max(2, canvas_width // 90)))
    background = ImageEnhance.Brightness(background).enhance(SLIDESHOW_BACKGROUND_BRIGHTNESS)
    background.paste(picture, ((canvas_width - width) // 2, (canvas_height - height) // 2))

    output_path = generate_temp_file_path(".jpg")
    try:
        _save_jpeg(background, output_path, PHOTO_SHRINK_STEPS[0][1])
        # (a picture that is very big is made smaller as every other one is)
        output_path = _fit_photo(output_path)
    except BaseException:
        _remove_quietly(output_path)
        raise

    _remove_quietly(path)
    return output_path


def _get_frame_score(frame_path: str) -> float | None:
    """
    Tell how good a frame is to be the thumbnail of a video: one that is not dark or white, and has
    something in it (a frame that is all of one colour is the blank thumbnail that is not wanted)
    :param frame_path: The file of the frame
    :return: Its score (the higher the better), None if it is too dark, too light or can't be read
    """

    try:
        with Image.open(frame_path) as frame:
            statistics = ImageStat.Stat(frame.convert("L"))
    except (OSError, UnidentifiedImageError):
        return None

    brightness, contrast = statistics.mean[0], statistics.stddev[0]
    if not THUMBNAIL_MIN_BRIGHTNESS <= brightness <= THUMBNAIL_MAX_BRIGHTNESS:
        return None

    return contrast


def make_video_thumbnail(path: str, duration: float | None) -> str | None:
    """
    Make the picture that Telegram shows of a video before it plays it (without one the video is a
    blank block): a frame of it that has something in it, which is the best of some that are taken from
    different places of the video (the first frame of a video is often black). It blocks, so it has to
    run in a thread
    :param path: The file of the video
    :param duration: The seconds that it lasts, None if it is not known
    :return: The file of a JPEG that Telegram takes as a thumbnail (320 pixels at most, 200 KB at most),
    None if it can't be made (ffmpeg is not installed, the file has no picture). It is a temporary
    file, which whoever asks for it removes
    """

    ffmpeg = get_ffmpeg_path()
    if not ffmpeg:
        return None

    if duration and duration > 0.5:
        seconds = [duration * fraction for fraction in THUMBNAIL_FRACTIONS]
    else:
        seconds = [0.0, 0.3, 0.6]

    best_path: str | None = None
    best_score = -1.0
    fallback_path: str | None = None  # (the frame that is used if all of them are dark or light)
    taken: list[str] = []

    try:
        for second in seconds:
            frame_path = generate_temp_file_path(".jpg")
            taken.append(frame_path)
            try:
                run_ffmpeg(
                    [
                        ffmpeg,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-nostdin",
                        "-y",
                        "-ss",
                        f"{second:.2f}",
                        "-i",
                        path,
                        "-frames:v",
                        "1",
                        "-vf",
                        # (a video that is smaller than the thumbnail is not made bigger)
                        f"scale='min({THUMBNAIL_MAX_SIDE},iw)':'min({THUMBNAIL_MAX_SIDE},ih)'"
                        ":force_original_aspect_ratio=decrease",
                        "-q:v",
                        "3",
                        frame_path,
                    ],
                    PROBE_TIMEOUT_SECONDS,
                )
            except RedditMediaError:
                continue

            if not os.path.isfile(frame_path) or _get_size(frame_path) == 0:
                continue
            if _get_size(frame_path) > THUMBNAIL_MAX_BYTES:
                continue

            fallback_path = fallback_path or frame_path
            score = _get_frame_score(frame_path)
            if score is not None and score > best_score:
                best_path, best_score = frame_path, score

        best_path = best_path or fallback_path
        if best_path is not None:
            taken.remove(best_path)
        return best_path
    finally:
        _remove_quietly(*taken)


def _download(url: str, path: str, expect_image: bool, what: str, quiet: bool = False) -> None:
    """
    Download a file of reddit
    :param url: The address of the file
    :param path: Where to save it
    :param expect_image: If it has to be a picture (a host that blocks the bot answers with a web
    page)
    :param what: What the file is, for the errors
    :param quiet: True if the file may well not be there (there are other addresses to try), so
    that a failure is not a warning
    :return: None
    :raises RedditMediaUnavailableError: If the file is gone, or is not what it has to be
    :raises urllib.error.URLError: If the file can't be got right now
    """

    try:
        fetch_to_file(
            url, path, timeout=DOWNLOAD_TIMEOUT_SECONDS, expect_image=expect_image, quiet=quiet
        )
    except urllib.error.HTTPError as e:
        _remove_quietly(path)
        if e.code in GONE_STATUS_CODES:
            raise RedditMediaUnavailableError(f"the {what} is gone ({e})") from None
        raise
    except NotAnImageError as e:
        _remove_quietly(path)
        raise RedditMediaUnavailableError(f"the {what} is not a picture ({e})") from None
    except BaseException:
        _remove_quietly(path)
        raise


def _get_unique_urls(url: str, fallback_urls: Iterable[str] | None) -> list[str]:
    """
    Get the addresses where a media may be, without repeating any
    :param url: The address that reddit gives for it
    :param fallback_urls: The other places where it is
    :return: The addresses, the first one first
    """

    urls: list[str] = []
    for address in [url, *(fallback_urls or [])]:
        if address and address not in urls:
            urls.append(address)

    return urls


def _shorten_url(url: str) -> str:
    """
    Shorten an address for the logs and the errors: the signed ones of reddit have a long query
    :param url: The address
    :return: The address without its query
    """

    return url.split("?", 1)[0]


def _try_each(urls: list[str], attempt: Callable[[str, bool], str], what: str) -> str:
    """
    Get a media from the first of its addresses that has it: the file that reddit names for it is not
    always there (a gallery says that a picture is a .jpg and its file is a .png, or the picture is
    gone but its copies in the preview host of reddit are not)
    :param urls: The addresses, the one to try first first
    :param attempt: Gets the media from an address, and returns the path of its file. It is told if the
    address is the last one (the others are not a warning when they fail). It raises what the
    downloads raise
    :param what: What the media is, for the logs and the errors
    :return: What the attempt that worked returned
    :raises RedditMediaUnavailableError: If the media is gone in every address (what each of them said
    is in the message)
    :raises urllib.error.URLError, RedditMediaError: If none worked and one of them failed for a
    reason that may go away: it is not known that the media is gone, and it is tried again later
    """

    gone: list[str] = []
    transient: BaseException | None = None

    for index, url in enumerate(urls):
        try:
            result = attempt(url, index == len(urls) - 1)
        except RedditMediaUnavailableError as e:
            gone.append(f"{_shorten_url(url)}: {e}")
            continue
        except (RedditMediaError, OSError) as e:  # (reddit or the network is failing)
            transient = transient or e
            gone.append(f"{_shorten_url(url)}: {describe_error(e)}")
            continue

        if index > 0:
            logging.info(
                f"Reddit {what} {_shorten_url(urls[0])} was got from another address,"
                f" {_shorten_url(url)}"
            )
        return result

    if transient is not None:
        raise transient

    raise RedditMediaUnavailableError(
        f"the {what} can't be sent, it is gone or not usable in each of the {len(urls)}"
        f" address{'es' if len(urls) != 1 else ''} that were tried: " + "; ".join(gone)
    )


def download_photo(url: str, fallback_urls: Iterable[str] | None = None) -> str:
    """
    Download a photo as a file that Telegram takes as a photo. It blocks while it downloads, so it
    has to run in a thread
    :param url: The address of the photo
    :param fallback_urls: The other addresses where it is, which are tried if it is not in the first
    :return: The path of the file. It is a temporary file, which whoever asks for it removes
    :raises RedditMediaUnavailableError: If the photo is gone (everywhere), or can't be made one
    for Telegram
    :raises urllib.error.URLError: If the photo can't be got right now
    """

    def attempt(address: str, is_last: bool) -> str:
        path = generate_temp_file_path(
            _get_extension(address, ".jpg", (".jpg", ".jpeg", ".png", ".webp"))
        )
        _download(address, path, True, "photo", quiet=not is_last)

        try:
            return _fit_photo(path)
        except BaseException:
            _remove_quietly(path)
            raise

    return _try_each(_get_unique_urls(url, fallback_urls), attempt, "photo")


def get_file_kind(path: str) -> str:
    """
    Tell what a file is by its first bytes (the address that it was downloaded from may say it is a
    GIF and the host send a video, as reddit does for its GIFs, or a web page when it blocks the bot)
    :param path: The file
    :return: "gif", "mp4" (the videos of every kind that Telegram takes: mp4, mov), "webm", "webp",
    "png", "jpeg" or "other"
    """

    try:
        with open(path, "rb") as file:
            head = file.read(32)
    except OSError:
        return "other"

    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[4:8] == b"ftyp":
        return "mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    return "other"


def _with_extension(path: str, extension: str) -> str:
    """
    Give a file the extension that its content has (Telegram and the uploads go by it)
    :param path: The file
    :param extension: The extension, with its dot
    :return: The path of the file, which is the same one if it had it
    """

    if path.lower().endswith(extension):
        return path

    new_path = generate_temp_file_path(extension)
    os.replace(path, new_path)
    return new_path


def _convert_gif_to_video(path: str) -> str:
    """
    Make a GIF a video without sound, which is what Telegram plays on a loop as an animation (a
    GIF is a heavy way of saying the same, and the rich messages show videos). ffmpeg is what does
    it, and the GIF stays as it is if it can't
    :param path: The file of the GIF
    :return: The file of the video (the GIF is removed then), or the same file if it could not be
    made one
    """

    ffmpeg = get_ffmpeg_path()
    if not ffmpeg:
        return path

    output_path = generate_temp_file_path(".mp4")
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        path,
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        BURN_IN_PRESET,
        "-crf",
        str(BURN_IN_CRF),
        "-pix_fmt",
        "yuv420p",
        # (the sides of a video of this kind have to be even, and no longer than the apps of Telegram
        # take for a GIF)
        "-vf",
        ANIMATION_SCALE_FILTER,
        "-movflags",
        "+faststart",
        output_path,
    ]

    try:
        run_ffmpeg(command)
        if _get_size(output_path) == 0:
            raise RedditMediaError("ffmpeg made an empty video")
    except (RedditMediaError, OSError) as e:
        _remove_quietly(output_path)
        logging.warning(f"Reddit GIF is sent as it is, ffmpeg could not make a video of it ({e})")
        return path

    _remove_quietly(path)
    return output_path


def fit_animation(path: str) -> str:
    """
    Make a video that is sent as a GIF one that Telegram takes for a GIF. Its GIFs are H.264 videos with
    no sound: a file that has a sound track is a video for it (even a silent track), and the apps of
    Telegram show a video as a GIF only when none of its sides is longer than ANIMATION_MAX_SIDE. So a
    file that has a sound track loses it (its picture is copied as it is), and one that is bigger, or is
    not H.264, is made smaller, or H.264 (it keeps its shape; a GIF is not made bigger). It blocks, so it
    has to run in a thread
    :param path: The file of the video
    :return: The same file if it is as it has to be, or ffmpeg can't make it so (the GIF is sent as it is
    then, which can be a video that is not shown as a GIF), or the file that was made (the first one is
    removed then)
    """

    info = probe_video(path)
    is_too_big = bool(
        info.width and info.height and max(info.width, info.height) > ANIMATION_MAX_SIDE
    )
    # (what stays a GIF, as a file, has "gif" for codec, and what ffmpeg can't read has none: neither is
    # touched for its codec)
    is_not_h264 = info.video_codec not in (None, "h264", "gif")
    has_sound = info.audio_codec is not None
    if not (is_too_big or is_not_h264 or has_sound):
        return path

    ffmpeg = get_ffmpeg_path()
    if not ffmpeg:
        return path

    changes = []
    if has_sound:
        changes.append(f"its sound track ({info.audio_codec}) was taken out")
    if is_too_big:
        changes.append(f"it was made smaller ({info.width}x{info.height})")
    if is_not_h264:
        changes.append(f"it was made H.264 ({info.video_codec})")

    if is_too_big or is_not_h264:
        picture = [
            "-c:v",
            "libx264",
            "-preset",
            BURN_IN_PRESET,
            "-crf",
            str(BURN_IN_CRF),
            "-pix_fmt",
            "yuv420p",
            "-vf",
            ANIMATION_SCALE_FILTER,
        ]
    else:
        # Only the sound goes: the picture is copied as it is (fast, and nothing of it is lost)
        picture = ["-c:v", "copy"]

    output_path = generate_temp_file_path(".mp4")
    try:
        run_ffmpeg(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-i",
                path,
                "-an",
                *picture,
                "-movflags",
                "+faststart",
                output_path,
            ]
        )
        if _get_size(output_path) == 0:
            raise RedditMediaError("ffmpeg made an empty video")
    except (RedditMediaError, OSError) as e:
        _remove_quietly(output_path)
        logging.warning(
            f"A GIF of {info.width}x{info.height} is sent as it is, ffmpeg could not fit it for"
            f" Telegram ({e})"
        )
        return path

    logging.info(f"A GIF was fitted for Telegram: {', '.join(changes)}")
    _remove_quietly(path)
    return output_path


def _make_animation(path: str, max_bytes: int) -> str:
    """
    Make what was downloaded for a GIF the file that is sent as one: a GIF becomes a video without
    sound if ffmpeg can make it one, and a video (reddit makes them of its GIFs, and its preview
    host has them as .mp4 copies) is the file as it is
    :param path: The file that was downloaded
    :param max_bytes: The most bytes that it may have
    :return: The file (the one that was downloaded, or the one that was made of it)
    :raises RedditMediaUnavailableError: If it is not a GIF or a video (a picture that doesn't move, a
    web page), or it is too big for Telegram
    """

    kind = get_file_kind(path)
    if kind not in ("gif", "mp4"):
        raise RedditMediaUnavailableError(f"the file is not a GIF or a video ({kind})")

    if _get_size(path) > max_bytes:
        raise RedditMediaUnavailableError("the GIF is too big for Telegram")

    if kind == "mp4":
        return _with_extension(path, ".mp4")

    return _convert_gif_to_video(_with_extension(path, ".gif"))


def download_animation(
    url: str, max_bytes: int = MAX_VIDEO_BYTES, fallback_urls: Iterable[str] | None = None
) -> str:
    """
    Download a GIF as a file, a video without sound if ffmpeg can make one of it. It blocks while
    it downloads, so it has to run in a thread
    :param url: The address of the GIF
    :param max_bytes: The most bytes that it may have
    :param fallback_urls: The other addresses where it is (its copies as a video, among them), which
    are tried if it is not in the first
    :return: The path of the file (.mp4 if it was made a video, .gif if not). It is a temporary
    file, which whoever asks for it removes
    :raises RedditMediaUnavailableError: If the GIF is gone (everywhere), or too big for Telegram
    :raises urllib.error.URLError: If the GIF can't be got right now
    """

    def attempt(address: str, is_last: bool) -> str:
        path = generate_temp_file_path(_get_extension(address, ".gif", (".gif", ".mp4")))
        _download(address, path, False, "GIF", quiet=not is_last)

        try:
            return _make_animation(path, max_bytes)
        except BaseException:
            _remove_quietly(path)
            raise

    return _try_each(_get_unique_urls(url, fallback_urls), attempt, "GIF")


# -------------------------------------------------------------------------------------------------
# The videos of other sites (YouTube...)
# -------------------------------------------------------------------------------------------------

# The files that yt-dlp makes next to the video
_EXTERNAL_VIDEO_NAME = "video"
_EXTERNAL_INFO_NAME = "video.info.json"
_EXTERNAL_LOG_NAME = "yt-dlp.log"
# The pieces of a video (video.f137.mp4, video.f140.m4a) that it puts together, and that are left when it
# could not
_EXTERNAL_PIECE_REGEX = re.compile(r"^video\.f[\w-]+\.\w+$")

# What yt-dlp says when a video is not there for good (it was removed, it is private, a country
# or a membership is needed...) and when the bot is not let to have it: it asks to sign in, to see if
# the one who asks is not a bot, which it does to the servers of the hosting companies
_EXTERNAL_GONE_REGEX = re.compile(
    r"video unavailable|this video is (?:unavailable|not available|private|no longer available)"
    r"|private video|video is private|has been (?:removed|deleted|terminated)|was deleted"
    r"|no longer available|copyright|members-only|join this channel|unsupported url"
    r"|http error (?:404|410)|does not pass filter|does not exist|live event|is live"
    r"|premieres in|age-restricted|confirm your age|not available in your country"
    r"|not made this video available|not available from your location|geo restriction"
    r"|blocked it|requires payment|premium members|drm protected|protected by a password",
    re.IGNORECASE,
)
_EXTERNAL_BOT_CHECK_REGEX = re.compile(
    r"not a bot|sign in to confirm|use --cookies|cookies-from-browser", re.IGNORECASE
)
# What it says when the connection to the site is cut or refused (not when the site answers that
# the video is not there): a TLS handshake that ends before it is done (SSL:
# UNEXPECTED_EOF_WHILE_READING) is what a network that blocks a site does, and a connection that
# is made in another way (IPv4, as a browser makes it) may go through where the first did not
_EXTERNAL_NETWORK_REGEX = re.compile(
    r"\bssl|unexpected_eof|eof occurred|connection (?:reset|aborted|refused|error|closed)"
    r"|remote end closed|timed out|timeout|network is unreachable|no route to host"
    r"|name or service not known|temporary failure in name resolution|getaddrinfo"
    r"|broken pipe|transporterror|unable to download (?:webpage|video data|api json)"
    r"|http error (?:403|429|5\d\d)|too many requests|forbidden|impersonate",
    re.IGNORECASE,
)
# The ways of connecting that yt-dlp is run with, one after the other, until one is not cut: the
# way that it connects by default, IPv4 only (a host with an IPv6 that goes nowhere makes the
# connection wait or end), and the way a browser connects (curl_cffi, which it has to be installed
# for). The last two wait less than the first, which has already waited
EXTERNAL_CONNECTION_WAYS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("the default connection", ()),
    ("IPv4 only", ("--force-ipv4",)),
    ("a browser's connection", ("--force-ipv4", "--impersonate", "chrome")),
)


def get_external_connection_ways() -> list[tuple[str, tuple[str, ...]]]:
    """
    Get the ways of connecting that yt-dlp can be run with here
    :return: (what it is called, the options of yt-dlp), the one to start with first. The one of
    a browser is only there if curl_cffi is installed
    """

    can_impersonate = importlib.util.find_spec("curl_cffi") is not None
    return [
        way for way in EXTERNAL_CONNECTION_WAYS if can_impersonate or "--impersonate" not in way[1]
    ]


def get_deno_path() -> str | None:
    """
    Get the JavaScript runtime that yt-dlp needs to read YouTube (deno): the one that pip puts next
    to the python of the bot (the package "deno" of requirements.txt), or the one of the system
    :return: The path of deno, None if there is none
    """

    for name in ("deno", "deno.exe"):
        path = os.path.join(os.path.dirname(sys.executable), name)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path

    return shutil.which("deno")


def _get_external_format(height: int) -> str:
    """
    Get what yt-dlp is asked for: the picture and the sound that Telegram plays by themselves (H.264
    and AAC) when the video has them, then what is nearest to that, then whatever there is
    :param height: The most pixels of height that the picture may have
    :return: The format, in the language of yt-dlp
    """

    return (
        f"bv*[height<={height}][vcodec^=avc1]+ba[acodec^=mp4a]"
        f"/bv*[height<={height}][ext=mp4]+ba[ext=m4a]"
        f"/b[height<={height}][ext=mp4]"
        f"/bv*[height<={height}]+ba"
        f"/b[height<={height}]"
        "/b"
    )


def build_external_video_command(
    url: str,
    work_dir: str,
    height: int,
    ffmpeg: str | None = None,
    cookies_file: str | None = None,
    proxy: str | None = None,
    deno_path: str | None = None,
    connection_options: Iterable[str] = (),
    is_retry: bool = False,
) -> list[str]:
    """
    Build the command of yt-dlp that downloads the video of a page of another site. It is a program
    of its own and not a call to its library so that it can be stopped when it hangs (YouTube makes it
    wait, or it waits for a program that it started), with all that it started
    :param url: The address of the page
    :param work_dir: The folder where it saves the video, its data and what it says
    :param height: The most pixels of height that the picture may have
    :param ffmpeg: The path of ffmpeg, which puts together the picture and the sound
    :param cookies_file: The file with the cookies of the one who has an account in the site, which
    some of the videos need (the age of the one who watches, the check that it is not a bot)
    :param proxy: The address of the proxy to download through
    :param deno_path: The path of the JavaScript runtime that YouTube needs
    :param connection_options: The options that say how it connects (EXTERNAL_CONNECTION_WAYS)
    :param is_retry: True if the connection before this one was cut: it waits less for this one
    :return: The command
    """

    command = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--no-playlist",
        "--playlist-items",
        "1",
        "--no-progress",
        "--no-part",
        "--no-mtime",
        "--socket-timeout",
        "15" if is_retry else "30",
        "--retries",
        "1" if is_retry else "3",
        "--fragment-retries",
        "1" if is_retry else "3",
        # A live stream never ends, and the videos that are too long are not what a post shows
        "--match-filters",
        f"!is_live & duration <=? {EXTERNAL_VIDEO_MAX_SECONDS}",
        "-f",
        _get_external_format(height),
        "--merge-output-format",
        "mp4",
        "--write-info-json",
        "-o",
        os.path.join(work_dir, _EXTERNAL_VIDEO_NAME + ".%(ext)s"),
    ]
    if ffmpeg:
        command += ["--ffmpeg-location", ffmpeg]
    if deno_path:
        command += ["--js-runtimes", f"deno:{deno_path}"]
    if cookies_file:
        command += ["--cookies", cookies_file]
    if proxy:
        command += ["--proxy", proxy]
    command += list(connection_options)

    return command + ["--", url]


def _kill_process_tree(process: subprocess.Popen) -> None:
    """
    Kill a program and everything that it started (yt-dlp starts ffmpeg and deno, which would go on
    working with nobody to wait for them)
    :param process: The program, which was started as the leader of its own group when the system has
    them
    :return: None
    """

    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass

    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _run_with_deadline(
    command: list[str], seconds: float, work_dir: str, environment: dict[str, str] | None = None
) -> tuple[int | None, str]:
    """
    Run a program and wait for it, as long as it is let to take
    :param command: The command
    :param seconds: How long it may take
    :param work_dir: The folder that it works in, where what it says is saved
    :param environment: Its environment variables, None for the ones of the bot
    :return: (how it ended: None if it took too long and was killed, what it said at the end of it)
    """

    log_path = os.path.join(work_dir, _EXTERNAL_LOG_NAME)
    options: dict = {"start_new_session": True} if os.name == "posix" else {}

    # (what it says goes to a file and not to a pipe: a program that it started and that is left
    # running would keep a pipe open, and the wait for it would never end)
    with open(log_path, "wb") as log_file:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            cwd=work_dir,
            env=environment,
            **options,
        )
        try:
            process.wait(timeout=max(1.0, seconds))
            return_code = process.returncode
        except subprocess.TimeoutExpired:
            _kill_process_tree(process)
            return_code = None

    try:
        with open(log_path, "rb") as log_file:
            log_file.seek(0, os.SEEK_END)
            log_file.seek(max(0, log_file.tell() - 6000))
            tail = log_file.read().decode("utf-8", errors="replace")
    except OSError:
        tail = ""

    return return_code, tail


def _get_external_error(log: str) -> str:
    """
    Get what a failure of yt-dlp was, from what it said
    :param log: The end of what it said
    :return: The last error that it said, or its last line
    """

    lines = [line.strip() for line in log.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR")]
    return (errors or lines or ["it said nothing"])[-1][:300]


def _get_connection_failure(
    cut_connections: list[str], has_proxy: bool, ways: list[tuple[str, tuple[str, ...]]]
) -> str:
    """
    Say why a video could not be downloaded when every way of connecting to the site was cut
    :param cut_connections: What each of the ways said ("the way: what yt-dlp said")
    :param has_proxy: True if it was going through a proxy
    :param ways: The ways of connecting that were available
    :return: The text, which is what the one who runs the bot reads in the reports of the bot
    """

    cure = (
        "check that the proxy (YTDLP_PROXY) goes to the site"
        if has_proxy
        else "set YTDLP_PROXY to a proxy that the site lets through, or run the bot where it is"
        " not blocked"
    )
    tried = ", ".join(name for name, _ in ways[: len(cut_connections)])
    return (
        f"the connection to the site was cut every time that it was made ({tried}), which is what"
        f" a network that blocks the site does, and not something that the bot can go around"
        f" ({cure}): {cut_connections[0]}"
    )


def _normalise_cookies(content: str) -> str:
    """
    Make the text of a file of cookies one that yt-dlp reads, when it was kept in a setting (a text
    that is pasted often has its lines joined by \\n and its tabs made spaces)
    :param content: What the setting says: the text of a file of cookies in the Netscape format
    :return: The text of the file
    """

    text = content.strip().replace("\r\n", "\n").replace("\r", "\n")
    if "\n" not in text and "\\n" in text:
        text = text.replace("\\n", "\n")

    lines = []
    for line in text.split("\n"):
        line = line.strip()
        is_comment = line.startswith("#") and not line.startswith("#HttpOnly_")
        if line and not is_comment and "\t" not in line:
            fields = line.split(None, 6)
            if len(fields) == 7:
                line = "\t".join(fields)
        lines.append(line)

    if not lines or "HTTP Cookie File" not in lines[0]:
        lines.insert(0, "# Netscape HTTP Cookie File")

    return "\n".join(lines) + "\n"


def _write_cookies(path: str, content: str) -> None:
    """
    Write the cookies of a setting to a file that yt-dlp reads. Nobody else can read it, and it is
    in the folder of the download, which is removed at its end
    :param path: The file
    :param content: What the setting says
    :return: None
    :raises OSError: If it can't be written
    """

    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as cookies_file:
        cookies_file.write(_normalise_cookies(content))


def _find_external_video(work_dir: str) -> str | None:
    """
    Find the video that yt-dlp downloaded
    :param work_dir: The folder where it saved it
    :return: The path of the video, None if there is none (a video that did not pass its filter, for
    one)
    """

    for name in sorted(os.listdir(work_dir)):
        if (
            name.startswith(_EXTERNAL_VIDEO_NAME + ".")
            and name != _EXTERNAL_INFO_NAME
            and not name.endswith((".part", ".ytdl", ".json", ".temp"))
            and ".temp." not in name
            and not _EXTERNAL_PIECE_REGEX.match(name)
        ):
            return os.path.join(work_dir, name)

    return None


def _read_external_duration(work_dir: str) -> float | None:
    """
    Read how long a video lasts, from the data that yt-dlp saved of it
    :param work_dir: The folder where it saved them
    :return: The seconds, None if they are not there
    """

    try:
        with open(os.path.join(work_dir, _EXTERNAL_INFO_NAME), encoding="utf-8") as info_file:
            duration = json.load(info_file).get("duration")
    except (OSError, ValueError, AttributeError):
        return None

    return float(duration) if isinstance(duration, (int, float)) and duration > 0 else None


def _finish_external_video(
    ffmpeg: str, path: str, info: VideoInfo, max_bytes: int, duration: float | None
) -> str:
    """
    Make the video that was downloaded what Telegram plays while it is downloaded: an mp4 with the
    picture in H.264 and the sound in AAC, and the data that it needs at its start. What is not
    already so is encoded again, which takes a lot more than copying it
    :param ffmpeg: The path of ffmpeg
    :param path: The video that was downloaded
    :param info: What ffmpeg says of it
    :param max_bytes: The most bytes that the video may have
    :param duration: The seconds that it lasts, None if it is not known
    :return: The path of the video that is sent (it is not the one that was downloaded)
    :raises RedditMediaError: If ffmpeg fails
    """

    needs_encoding = info.video_codec != "h264" or info.audio_codec not in (None, "aac")
    output_path = generate_temp_file_path(".mp4")
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", path]
    command += ["-map", "0:v:0"]

    if needs_encoding:
        command += [
            "-vf",
            "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v",
            "libx264",
            "-preset",
            BURN_IN_PRESET,
            "-crf",
            str(BURN_IN_CRF),
            "-pix_fmt",
            "yuv420p",
        ]
        max_kbps = _get_max_video_kbps(
            round(duration) if duration else None, max_bytes, info.audio_codec is not None
        )
        if max_kbps:
            command += ["-maxrate", f"{max_kbps}k", "-bufsize", f"{max_kbps * 2}k"]
    else:
        command += ["-c:v", "copy"]

    if info.audio_codec is not None:
        command += ["-map", "0:a:0"]
        command += (
            ["-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k"] if needs_encoding else ["-c:a", "copy"]
        )

    command += ["-movflags", "+faststart", output_path]

    try:
        run_ffmpeg(command, BURN_IN_TIMEOUT_SECONDS if needs_encoding else FFMPEG_TIMEOUT_SECONDS)
    except BaseException:
        _remove_quietly(output_path)
        raise

    return output_path


def download_external_video(
    url: str,
    max_bytes: int = MAX_VIDEO_BYTES,
    cookies_file: str | None = None,
    proxy: str | None = None,
    cookies: str | None = None,
) -> PreparedVideo:
    """
    Download the video that a post shares from another site (YouTube...), as a file that Telegram
    plays, to send it instead of the link to it. yt-dlp is what downloads it. It blocks (as long as
    EXTERNAL_VIDEO_TIMEOUT_SECONDS), so it has to run in a thread. The best quality that fits in
    what Telegram takes is what it downloads (up to 1080p), and when the connection to the site is
    cut it is made again in the other ways that there are (IPv4 only, the way a browser connects)
    :param url: The address of the page of the video, of one of the sites of VIDEO_LINK_HOSTS
    :param max_bytes: The most bytes that the video may have: the picture is asked for in a lower
    quality when it is bigger
    :param cookies_file: The file with the cookies of the account that the site is asked with (a
    copy of it is what yt-dlp uses, because it writes to the file that it is given)
    :param proxy: The address of the proxy to download through
    :param cookies: The text of a file of cookies, for the one who can't have a file where the bot
    runs (a setting): it is used when there is no file of cookies. It is never written to the logs
    :return: The video. It is a temporary file, which whoever asks for it removes
    :raises RedditMediaUnavailableError: If the video is gone, is too long or too big, or the site
    doesn't let the bot have it
    :raises RedditMediaError: If it could not be downloaded (and it may work another time), or what was
    downloaded is shorter than the video
    """

    if not is_video_link(url):
        raise RedditMediaUnavailableError(
            "the site of the video is not one that the bot downloads from"
        )

    ffmpeg = get_ffmpeg_path()
    if not ffmpeg:
        raise RedditMediaError(
            "ffmpeg is not installed, which puts the picture and the sound together"
        )

    environment = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    deno_path = get_deno_path()
    deadline = time.monotonic() + EXTERNAL_VIDEO_TIMEOUT_SECONDS
    work_dir = tempfile.mkdtemp(prefix="reddit-video-")
    final_path = None
    was_too_big = False
    last_error = "it was not tried"

    try:
        cookies_copy = None
        if cookies_file:
            try:
                cookies_copy = os.path.join(work_dir, "cookies.txt")
                shutil.copyfile(cookies_file, cookies_copy)
            except OSError as e:
                cookies_copy = None
                logging.warning(
                    f"The file of cookies of yt-dlp can't be read, it is not used: {e}"
                )

        if cookies_copy is None and cookies and cookies.strip():
            cookies_copy = os.path.join(work_dir, "cookies.txt")
            try:
                _write_cookies(cookies_copy, cookies)
            except OSError as e:
                cookies_copy = None
                logging.warning(f"The cookies of yt-dlp can't be written, they are not used: {e}")

        ways = get_external_connection_ways()
        way_index = 0  # (the way of connecting that works is the one that the next qualities use)
        way_worked = False
        cut_connections: list[str] = []
        timed_out = False

        for height in EXTERNAL_VIDEO_HEIGHTS:
            attempt_dir = None
            while True:
                remaining = deadline - time.monotonic()
                if remaining < 20:
                    last_error = f"it took more than {EXTERNAL_VIDEO_TIMEOUT_SECONDS} seconds"
                    timed_out = True
                    break

                way_name, way_options = ways[way_index]
                attempt_dir = os.path.join(work_dir, f"h{height}-{way_index}")
                os.makedirs(attempt_dir)
                return_code, log = _run_with_deadline(
                    build_external_video_command(
                        url,
                        attempt_dir,
                        height,
                        ffmpeg,
                        cookies_copy,
                        proxy,
                        deno_path,
                        way_options,
                        is_retry=bool(cut_connections) and not way_worked,
                    ),
                    remaining,
                    attempt_dir,
                    environment,
                )

                if return_code is None:
                    last_error = f"yt-dlp took more than {round(remaining)} seconds"
                    timed_out = True
                    break

                if return_code == 0:
                    way_worked = True
                    break

                last_error = _get_external_error(log)
                if _EXTERNAL_GONE_REGEX.search(last_error):
                    raise RedditMediaUnavailableError(
                        f"the video can't be downloaded ({last_error})"
                    )
                if _EXTERNAL_BOT_CHECK_REGEX.search(last_error):
                    raise RedditMediaError(
                        "the site doesn't let the bot download videos, from where it runs: set"
                        " YTDLP_COOKIES_FILE or YTDLP_COOKIES (the cookies of an account) or"
                        f" YTDLP_PROXY (a proxy that it doesn't block) ({last_error})"
                    )

                if _EXTERNAL_NETWORK_REGEX.search(last_error):
                    cut_connections.append(f"{way_name}: {last_error}")
                    if way_index + 1 < len(ways):
                        logging.warning(
                            f"The connection of yt-dlp to the site was cut with {way_name}"
                            f" ({last_error}), trying {ways[way_index + 1][0]}"
                        )
                        way_index += 1
                        continue

                    raise RedditMediaError(
                        _get_connection_failure(cut_connections, bool(proxy), ways)
                    )

                raise RedditMediaError(f"yt-dlp failed ({last_error})")

            if timed_out:
                break

            downloaded = _find_external_video(attempt_dir)
            if downloaded is None:
                if _EXTERNAL_GONE_REGEX.search(log):
                    raise RedditMediaUnavailableError(
                        f"the video is a live stream or lasts more than {EXTERNAL_VIDEO_MAX_SECONDS}"
                        " seconds"
                    )
                raise RedditMediaError(f"yt-dlp made no video ({_get_external_error(log)})")

            if _get_size(downloaded) > max_bytes:
                was_too_big = True
                continue  # (the next quality is smaller)

            info = probe_video(downloaded)
            expected = _read_external_duration(attempt_dir) or info.duration
            final_path = _finish_external_video(ffmpeg, downloaded, info, max_bytes, expected)

            if _get_size(final_path) > max_bytes:
                was_too_big = True
                _remove_quietly(final_path)
                final_path = None
                continue

            check_video_length(final_path, expected, info.audio_codec is not None)
            result_info = probe_video(final_path)
            prepared = PreparedVideo(
                path=final_path,
                width=result_info.width or info.width,
                height=result_info.height or info.height,
                duration=result_info.duration or (round(expected) if expected else None),
                has_audio=info.audio_codec is not None,
                way="yt-dlp",
            )
            final_path = None
            return prepared

        if was_too_big:
            raise RedditMediaUnavailableError(
                "the video is too big for Telegram, in every quality"
            )
        raise RedditMediaError(f"the video could not be downloaded ({last_error})")

    finally:
        _remove_quietly(final_path)
        shutil.rmtree(work_dir, ignore_errors=True)
