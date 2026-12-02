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

1. Through the HLS playlist of the video, which lists the picture (in every quality), the sound
   and the subtitles of it. The picture of the best quality that fits in what Telegram takes is
   used.
2. If that doesn't work, through the files of the video (DASH_720.mp4, DASH_AUDIO_128.mp4 ...),
   which are next to the one of the post.
3. If that doesn't work either, or ffmpeg is not installed, the picture alone, as it was sent
   before.

Whatever the way, a video that is shorter than reddit says it is (a download that was cut, a
piece of a playlist that was not got) is not a video that is sent: the next way is tried. Before
this was checked a video of 1 minute 12 seconds was sent with its first 4 seconds.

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
import json
import logging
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
from xml.sax.saxutils import escape as xml_escape

from PIL import Image, UnidentifiedImageError

from src.utils.download_utils import generate_temp_file_path
from src.utils.image_fetch import (
    BROWSER_USER_AGENT,
    NotAnImageError,
    describe_error,
    fetch_to_file,
    get_browser_headers,
)

# The most that a video (or a GIF) may have, in bytes. Telegram takes a lot more from a bot (2 GB),
# but a bigger file takes too long to get, put together and upload from a small host
MAX_VIDEO_BYTES = 48 * 1024 * 1024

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
# (how much smaller than the picture, quality of the JPEG), from the one that loses the least
PHOTO_SHRINK_STEPS = ((1.0, 88), (1.0, 75), (0.8, 75), (0.6, 70), (0.45, 65), (0.3, 60))

# The status codes with which a host says that a file is not there (v.redd.it says 403 for it too)
GONE_STATUS_CODES = (400, 403, 404, 410)

# What ffmpeg says, as a warning before it goes on, of a piece of a playlist it could not get
SKIPPED_PIECE_MESSAGE = "Failed to open segment"

# How many qualities of the video are tried when the first one is too big
MAX_QUALITIES_TRIED = 3

# The names that reddit has given to the file with the sound of a video, next to the picture
AUDIO_FILE_NAMES = ("DASH_AUDIO_128.mp4", "DASH_AUDIO_64.mp4", "DASH_audio.mp4", "audio")
# The qualities (the height of the picture) that a video may have a file for
DASH_HEIGHTS = (1080, 720, 480, 360, 240)
# Where reddit keeps the (English) captions of a video, when the playlists don't list them
CAPTIONS_FILE_NAME = "wh_ben_en.vtt"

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
# How the picture is encoded when it has to be: the quality, how fast, and the sound that the video has
# (kilobits per second) which the size that the picture may have is what is left of
BURN_IN_CRF = 23
BURN_IN_PRESET = "veryfast"
AUDIO_KBPS = 128
# How much of the bytes that a video may have its picture is let to use
BURN_IN_SIZE_SHARE = 0.85
# The least that a picture is let to have (kilobits per second) when the video is very long
MIN_VIDEO_KBPS = 300
# The most pixels that the picture of a video has (1280 x 720) when it has to be encoded again: it is
# what a small host does at a good speed, and one of the qualities of the video that has no more is chosen
BURN_IN_MAX_PIXELS = 1280 * 720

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
# The most the picture of a video of one of those sites is let to be, in pixels of height (each of
# these is tried, from the first, if the video is too big for Telegram)
EXTERNAL_VIDEO_HEIGHTS = (720, 480, 360)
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
    # ones that have no more pixels than a small host encodes at a good speed are the ones to use
    # (the best quality of a video that has no subtitles is not given up for it)
    if burn_subtitles and any(variant.subtitles for variant in candidates):
        light = [
            variant
            for variant in candidates
            if not variant.width
            or not variant.height
            or variant.width * variant.height <= BURN_IN_MAX_PIXELS
        ]
        candidates = light or candidates[-1:]

    was_too_big = False
    for variant in candidates[:MAX_QUALITIES_TRIED]:
        audio = next(
            (rendition for rendition in variant.audios if rendition.is_default),
            variant.audios[0] if variant.audios else None,
        )
        has_audio = audio is not None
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


def _prepare_with_dash_files(
    ffmpeg: str, source: RedditVideoSource, max_bytes: int, burn_subtitles: bool = True
) -> PreparedVideo:
    """
    Get the video through its files, the one of the picture that the post gives and the ones that
    are next to it (the sound, the captions, the picture in a lower quality)
    :param ffmpeg: The path of ffmpeg
    :param source: The video
    :param max_bytes: The most bytes that the video may have
    :param burn_subtitles: True to write the captions of the video on its picture
    :return: The video
    :raises RedditMediaError: If it can't be done, or the video that was made is shorter than it
    has to be
    :raises RedditMediaUnavailableError: If it is too big in every quality
    """

    if not source.fallback_url:
        raise RedditMediaError("the video has no file")

    video_url = source.fallback_url.split("?")[0]
    base_url = video_url.rsplit("/", 1)[0]
    height = source.height or 0

    audio_file = captions_file = None
    video_path = output_path = burn_in = None
    try:
        audio_file = _download_first_that_exists(
            [f"{base_url}/{name}" for name in AUDIO_FILE_NAMES], ".mp4"
        )
        if burn_subtitles:
            captions_file = _download_first_that_exists(
                [f"{base_url}/{CAPTIONS_FILE_NAME}"], ".vtt"
            )
        audio_bytes = _get_size(audio_file[0]) if audio_file else 0

        # The picture of the post first, then the ones of lower quality
        lower_urls = [
            f"{base_url}/DASH_{quality}.mp4"
            for quality in DASH_HEIGHTS
            if (height == 0 or quality < height) and f"{base_url}/DASH_{quality}.mp4" != video_url
        ]
        video_urls = [video_url] + lower_urls

        was_too_big = False
        for url in video_urls[: MAX_QUALITIES_TRIED + 1]:
            size = _get_content_length(url)
            if size is not None and size + audio_bytes > max_bytes:
                was_too_big = True
                continue

            video_path = generate_temp_file_path(".mp4")
            try:
                # (quiet: the qualities that the video has are not known, and whoever asks says
                # what failed if nothing works)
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
                _remove_quietly(video_path)
                video_path = None
                continue

            has_audio = audio_file is not None
            notes: list[str] = []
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
                _remove_quietly(output_path)
                output_path = None
                continue

            check_video_length(output_path, source.duration, has_audio)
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
        for way_name, way in (
            ("playlist", _prepare_with_hls),
            ("files", _prepare_with_dash_files),
        ):
            try:
                return way(ffmpeg, source, max_bytes, burn_subtitles)
            except RedditMediaUnavailableError:
                raise
            except Exception as e:
                failures.append(f"{way_name}: {describe_error(e)}")
    else:
        failures.append("ffmpeg is not installed")

    logging.warning(
        f"Reddit video {_get_video_id(source)} goes without sound and subtitles"
        f" ({'; '.join(failures)})"
    )
    video = _prepare_video_only(source, max_bytes)
    video.notes.append(f"sent without sound and subtitles ({'; '.join(failures)})")
    return video


def is_video_link(url: str | None) -> bool:
    """
    Check if an address is of a page of one of the sites of videos that the bot downloads from
    :param url: The address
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

    return any(host == site or host.endswith("." + site) for site in VIDEO_LINK_HOSTS)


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
            resized.save(output_path, "JPEG", quality=quality, optimize=True)

            if _get_size(output_path) <= MAX_PHOTO_BYTES:
                _remove_quietly(path)
                return output_path
    except BaseException:
        _remove_quietly(output_path)
        raise

    _remove_quietly(output_path)
    raise RedditMediaUnavailableError("the photo is too big for Telegram, even made smaller")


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
        "veryfast",
        "-crf",
        "23",
        "-pix_fmt",
        "yuv420p",
        # (the sides of a video of this kind have to be even)
        "-vf",
        "scale=trunc(iw/2)*2:trunc(ih/2)*2",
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
        "30",
        "--retries",
        "3",
        "--fragment-retries",
        "3",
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
) -> PreparedVideo:
    """
    Download the video that a post shares from another site (YouTube...), as a file that Telegram
    plays, to send it instead of the link to it. yt-dlp is what downloads it. It blocks (as long as
    EXTERNAL_VIDEO_TIMEOUT_SECONDS), so it has to run in a thread
    :param url: The address of the page of the video, of one of the sites of VIDEO_LINK_HOSTS
    :param max_bytes: The most bytes that the video may have: the picture is asked for in a lower
    quality when it is bigger
    :param cookies_file: The file with the cookies of the account that the site is asked with (a
    copy of it is what yt-dlp uses, because it writes to the file that it is given)
    :param proxy: The address of the proxy to download through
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

        for height in EXTERNAL_VIDEO_HEIGHTS:
            remaining = deadline - time.monotonic()
            if remaining < 20:
                last_error = f"it took more than {EXTERNAL_VIDEO_TIMEOUT_SECONDS} seconds"
                break

            attempt_dir = os.path.join(work_dir, f"h{height}")
            os.makedirs(attempt_dir)
            return_code, log = _run_with_deadline(
                build_external_video_command(
                    url, attempt_dir, height, ffmpeg, cookies_copy, proxy, deno_path
                ),
                remaining,
                attempt_dir,
                environment,
            )

            if return_code is None:
                last_error = f"yt-dlp took more than {round(remaining)} seconds"
                break

            if return_code != 0:
                last_error = _get_external_error(log)
                if _EXTERNAL_GONE_REGEX.search(last_error):
                    raise RedditMediaUnavailableError(
                        f"the video can't be downloaded ({last_error})"
                    )
                if _EXTERNAL_BOT_CHECK_REGEX.search(last_error):
                    raise RedditMediaError(
                        "the site doesn't let the bot download videos, from where it runs: set"
                        " YTDLP_COOKIES_FILE (the cookies of an account) or YTDLP_PROXY (a proxy"
                        f" that it doesn't block) ({last_error})"
                    )
                raise RedditMediaError(f"yt-dlp failed ({last_error})")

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
