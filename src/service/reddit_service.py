"""
The reddit posts that the bot sends to the main group, one at every time of the timers of
Timer.REDDIT_POST_ONE_PIECE and Timer.REDDIT_POST_MEME_PIECE (see the Reddit Post setting in the
features of the main group, which turns them on and off).

The post that is sent is the first one of the hot posts of a subreddit that wasn't sent before. The
subreddit of the timer is the first to be looked at, then the other of the two main ones, and when
none of them has a post that is new, r/OnePiecePowerScaling and r/onepiecetheories (in a random
order, REDDIT_FALLBACK_SUBREDDITS), so that there is a post at the time of the timer.

A post is sent as a rich message (rich_message_utils.py, reddit_post_utils.py): the title, the flair
of the post as a small button (REDDIT_POST_FLAIR_STYLES), the media (a slideshow when there is more
than one, with each picture whole inside it: REDDIT_POST_MEDIA_LAYOUT, and
REDDIT_POST_SPOILER_MEDIA_LAYOUT for the posts that are a spoiler, which is a slideshow too by default,
with the spoiler of Telegram on each picture), the description in a block
that opens with "Show Description" (as long as the message can have it: 32,768 characters) and a
button with the link of the post, in the center, whose colour is not the same in every post
(REDDIT_POST_BUTTON_STYLES: primary, danger and success, the colours of a button of a row; the flair
button has one of default, primary, danger and success at random, and the default one, which is
the light blue of a small button inside a text, is not one of the colours of the link button: it
can't be centred). The post of a timer is read again from its own page before it is sent, because
the list of hot posts has not always all that a post has (its pictures, its spoiler flag). It goes through
Telethon (MTProto) like every other message of the bot, with context.bot.send_rich_message, and
with all of its media uploaded from files: the pictures and the GIFs are downloaded here (always the
best quality that the post has, and a picture is made smaller only if Telegram would not take it; every
place where it can be is tried before it is given up on), the videos are put together here with their
sound and their subtitles written on the picture (reddit_media_utils.py), because the file that the post
has for the video is the picture alone, and the video that a post shares from YouTube and other sites is
downloaded and sent instead of the link.

The media that a post is sent without (it is gone, or can't be downloaded) is not a reason to not send
it, and it is not lost without a word either: the error chat is told, once for each post, what was
left out and why, and it is in the log.

If Telegram doesn't take the rich message (a block it doesn't know, a Telethon that is too old for
them) the post is sent as the bot has always sent them, with one media and a caption, and it is
logged as an error, to know that it happened: a post is not lost for that. The one that can't be
sent because Telegram could not be reached is not remembered, so that it is sent in a next run.

The same setting turns on the posts that people ask for: when someone sends the link of a post of
one of the four subreddits in the main group, the bot gets that post from reddit and sends it, as a
reply to the message with the link, the same way (see manage_message_links).

A post that has a video of YouTube is not sent when the bot is not set up to download from YouTube
(none of YTDLP_COOKIES_FILE, YTDLP_COOKIES and YTDLP_PROXY has a value: YouTube does not give its
videos to the address of a hosting company, so the post would only go with its link): a timer goes on
to the next post, and whoever sent the link of such a post is told that the bot can't upload it. The
same person is told when the post of the link was taken down (deleted by its author, or removed by
the moderators of its subreddit or by reddit), which no timer sends either.
"""

import asyncio
import functools
import logging
import os
import random
import re
import time
from dataclasses import dataclass, replace

import asyncpraw
import asyncprawcore.exceptions as reddit_errors
from asyncpraw.exceptions import AsyncPRAWException, InvalidURL
from asyncpraw.models import Subreddit
from asyncprawcore.exceptions import AsyncPrawcoreException
from peewee import IntegrityError, fn
from src.tg_compat import Update
from src.tg_compat.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut
from src.tg_compat.ext import ContextTypes
from src.tg_compat.rich import RichMessageFile, get_attach_reference

import constants as c
import resources.Environment as Env
from resources import phrases
from src.model.RedditGroupPost import RedditGroupPost
from src.model.enums.Feature import Feature
from src.model.enums.SavedMedia import SavedMedia
from src.model.enums.SavedMediaType import SavedMediaType
from src.service.group_service import main_group_feature_is_enabled
from src.service.message_service import (
    escape_valid_markdown_chars,
    full_media_send,
    full_message_send,
)
from src.utils.image_fetch import describe_error
from src.utils.reddit_media_utils import (
    MAX_VIDEO_BYTES,
    PreparedVideo,
    RedditMediaError,
    RedditMediaUnavailableError,
    download_animation,
    download_external_video,
    download_photo,
    fit_animation,
    fit_photo_to_slideshow,
    make_video_thumbnail,
    prepare_reddit_video,
    probe_video,
)
from src.utils.reddit_post_utils import (
    ANIMATION,
    PHOTO,
    POST_DELETED,
    POST_REMOVED_BY_MODERATORS,
    VIDEO,
    RedditMedia,
    RedditPost,
    RedditPostLink,
    RichMedia,
    build_rich_blocks_versions,
    extract_post,
    find_reddit_post_links,
    get_made_video_kind,
    get_post_removal,
    get_submission_subreddit_name,
    has_youtube_video,
)
from src.utils.rich_message_utils import BUTTON_STYLES, MESSAGE_CHARACTER_LIMIT

# How many posts Telegram may fail to send (it answers with internal errors, or the connection to
# it fails) in one run before the run gives up and waits for the next one. When Telegram is
# having issues the next posts fail the same way, and every failure takes long: Telethon tries
# the request several times, 2 seconds apart
MAX_TELEGRAM_FAILURES_PER_RUN = 2

# How many times Telegram may not answer while a post is sent before the post is given up on. The
# first time it is tried again in the next run (it may have not got it, and then it is not sent
# if it is not tried again), and then it is remembered as seen, so that a post that makes Telegram
# fail is not what every run starts with
MAX_TIMEOUTS_PER_POST = 2

# How many times the media of a post may fail for a reason that goes away by itself (reddit or the
# network are failing) before the post is sent without it: the first times it is tried again in the next
# run, so that it is not sent without the video that it would have if it was tried a little later
MAX_MEDIA_FAILURES_PER_POST = 3

# The error chat is told once per this many seconds, for each post, what the post was sent without
REPORT_MEDIA_PROBLEMS_EVERY_SECONDS = 24 * 60 * 60

# What the setting of the colours of the flair (REDDIT_POST_FLAIR_STYLES) says for the colour that
# Telegram gives a button when it is not told one. The button with the link of a post has none of it
# (REDDIT_POST_BUTTON_STYLES skips it): a row of buttons has no such colour, it is grey
DEFAULT_STYLE = "default"

# How many of the hot posts of a subreddit are looked at
HOT_POSTS_LIMIT = 10

# How many of the posts that were sent are remembered, not to send them again while they are still
# hot. More than the hot posts of the four subreddits together
REMEMBERED_POSTS = 200

# What the description of a post is cut to if the setting of it is not a number: as long as a
# message can have it (the rest of the message takes some, see reddit_post_utils.py)
DEFAULT_MAX_DESCRIPTION_LENGTH = MESSAGE_CHARACTER_LIMIT

# The posts that people ask for with a link are got a few at a time (each can be a video that is
# downloaded and put together), and the ones that are asked for while all of them are busy wait
# their turn. When there are this many of them (the ones that are being got and the ones that wait)
# the links that are sent are not looked at until there are fewer: someone who sends links in a row
# can't make the bot do more than that
MAX_LINK_JOBS_AT_ONCE = 2
MAX_LINK_JOBS = 10


class _TransientMediaError(Exception):
    """The media of a post can't be got for now (reddit or the network are failing)"""


@dataclass
class _RunState:
    """What happens in a run, over all the subreddits it looks at"""

    failures: int = 0
    should_stop: bool = False


@dataclass(frozen=True)
class _Destination:
    """Where a post is sent: a chat, and for the posts people ask for, the message it replies to"""

    chat_id: int | str
    reply_to_message_id: int | None = None
    message_thread_id: int | None = None


@dataclass
class _MediaPlan:
    """A media of a post, and its file when there is one (a video, or one that was downloaded)"""

    item: RedditMedia
    path: str | None = None
    width: int | None = None
    height: int | None = None
    duration: int | None = None
    is_dropped: bool = False
    # The picture that Telegram shows of a video or a GIF before it plays it (a file that is made)
    thumbnail_path: str | None = None

    def __post_init__(self):
        self.width = self.item.width
        self.height = self.item.height

    @property
    def needs_download(self) -> bool:
        """If it is a picture or a GIF that is still to be downloaded (a video is got as a file
        before that, the ones of reddit and the ones of other sites)"""
        return (
            not self.is_dropped
            and self.path is None
            and self.item.video is None
            and not self.item.is_external
        )


async def manage(context: ContextTypes.DEFAULT_TYPE, subreddit_name: str) -> None:
    """
    Send a reddit post to the main group
    :param context: Context of callback
    :param subreddit_name: Name of the subreddit of the timer
    """

    main_group_id = Env.MAIN_GROUP_ID.get()
    if main_group_id is None:
        logging.error("Main group ID is not set, can't send reddit post")
        return

    # The reddit posts are turned off in the features of the main group
    if not main_group_feature_is_enabled(Feature.REDDIT_POST):
        return

    state = _RunState()
    destination = _Destination(main_group_id)
    first_reddit_error = None

    # Create connection using async with to ensure the session closes properly and prevents memory leaks
    async with asyncpraw.Reddit(
        client_id=Env.REDDIT_CLIENT_ID.get(),
        client_secret=Env.REDDIT_CLIENT_SECRET.get(),
        user_agent=Env.REDDIT_USER_AGENT.get(),
    ) as connection:
        for name in get_subreddit_names(subreddit_name):
            try:
                if await _send_post_of_subreddit(context, connection, name, destination, state):
                    return
            except AsyncPrawcoreException as e:
                # A subreddit that reddit can't give (it is down, or the name is wrong) is no
                # reason not to look at the others
                logging.warning(f"Reddit API error getting the posts of r/{name}: {e}")
                first_reddit_error = first_reddit_error or e

            if state.should_stop:
                return

    # No post was sent because reddit failed (the timer logs it, as it did before)
    if first_reddit_error is not None:
        raise first_reddit_error

    logging.debug("No new reddit post to send")


def _get_subreddit_name(name: str) -> str:
    """
    Get the name of a subreddit as reddit knows it (the setting may say r/name, as people write it)
    :param name: The name
    :return: The name without the r/
    """

    return re.sub(r"^/?r/", "", name.strip(), flags=re.IGNORECASE)


def _get_unique_names(names: list[str]) -> list[str]:
    """
    Get the names of subreddits as reddit knows them, without the ones that are empty or repeated
    :param names: The names, as the settings say them
    :return: The names, in the same order
    """

    unique_names: list[str] = []
    for name in names:
        name = _get_subreddit_name(name)
        if name and name.lower() not in [existing.lower() for existing in unique_names]:
            unique_names.append(name)

    return unique_names


def get_subreddit_names(timer_subreddit_name: str) -> list[str]:
    """
    Get the subreddits that a post is looked for in, in order: the one of the timer, the other main
    one, and the subreddits of the settings that are used when there is no new post in those
    :param timer_subreddit_name: The subreddit of the timer
    :return: The names of the subreddits, without repeating any
    """

    fallback_names = _get_unique_names(Env.REDDIT_FALLBACK_SUBREDDITS.get_list())
    random.shuffle(fallback_names)

    return _get_unique_names(
        [
            timer_subreddit_name,
            Env.REDDIT_ONE_PIECE_SUBREDDIT.get(),
            Env.REDDIT_MEME_PIECE_SUBREDDIT.get(),
            *fallback_names,
        ]
    )


def get_all_subreddit_names() -> list[str]:
    """
    Get the subreddits that the bot uses: the two of its timers and the two that it uses when they
    have no new post (r/onepiece, r/memepiece, r/OnePiecePowerScaling, r/onepiecetheories)
    :return: The names of the subreddits
    """

    return _get_unique_names(
        [
            Env.REDDIT_ONE_PIECE_SUBREDDIT.get(),
            Env.REDDIT_MEME_PIECE_SUBREDDIT.get(),
            *Env.REDDIT_FALLBACK_SUBREDDITS.get_list(),
        ]
    )


def is_subreddit_of_the_bot(subreddit_name: str) -> bool:
    """
    Check if a subreddit is one of the four that the bot uses
    :param subreddit_name: The name of the subreddit
    :return: True if it is
    """

    return _get_subreddit_name(subreddit_name).lower() in [
        name.lower() for name in get_all_subreddit_names()
    ]


def _get_max_description_length() -> int:
    """
    Get the most characters of the description of a post that are sent
    :return: The setting, or the default if it is not a number
    """

    try:
        return Env.REDDIT_POST_MAX_DESCRIPTION_LENGTH.get_int()
    except ValueError:
        logging.error("REDDIT_POST_MAX_DESCRIPTION_LENGTH is not a number, using the default")
        return DEFAULT_MAX_DESCRIPTION_LENGTH


def _get_styles(setting: Env.Environment, can_be_default: bool = True) -> list[str]:
    """
    Get the colours that a setting says a button can have
    :param setting: REDDIT_POST_BUTTON_STYLES or REDDIT_POST_FLAIR_STYLES
    :param can_be_default: False if the button can't have the colour that Telegram gives a button
    that is not told one (default), which is skipped if the setting has it
    :return: The colours of it that a button can have (default, primary, danger, success, or
    without the first), or all of them if the setting has none
    """

    allowed = (DEFAULT_STYLE, *BUTTON_STYLES) if can_be_default else BUTTON_STYLES
    styles = [style.strip().lower() for style in setting.get_list()]
    valid_styles = [style for style in styles if style in allowed]

    if not valid_styles:
        logging.error(f"{setting.name} has no colour of {', '.join(allowed)}, using all of them")
        return list(allowed)

    return valid_styles


def _get_button_styles() -> list[str]:
    """
    Get the colours that the button with the link of a post has, one after the other. It is the
    button of a row, in the center, so default (the colour of a button inside a text, which can't
    be centred) is not one of them, even if the setting has it
    :return: The colours of the setting that a button can have (primary, danger, success), or all
    of them if the setting has none
    """

    return _get_styles(Env.REDDIT_POST_BUTTON_STYLES, can_be_default=False)


def _get_flair_styles() -> list[str]:
    """
    Get the colours that the button of the flair of a post can have
    :return: The colours of the setting that a button can have (default, primary, danger, success),
    or all of them if the setting has none
    """

    return _get_styles(Env.REDDIT_POST_FLAIR_STYLES)


# The colour that the button of the last post had (only while the bot runs)
_last_button_style: str | None = None


def _get_button_style() -> str:
    """
    Get the colour of the button of the next post: not the one of the one before it, so that the
    colour changes with each post. They go in the order of the setting, by the posts that were
    remembered (which are not lost when the bot restarts), and the one that the last post had is
    never repeated
    :return: The colour (one of BUTTON_STYLES)
    """

    global _last_button_style

    styles = _get_button_styles()
    try:
        number = RedditGroupPost.select(fn.MAX(RedditGroupPost.id)).scalar() or 0
    except Exception as e:
        logging.warning(f"Can't tell the posts that were sent, choosing a colour at random: {e}")
        number = random.randrange(len(styles))

    index = number % len(styles)
    if len(styles) > 1 and styles[index] == _last_button_style:
        index = (index + 1) % len(styles)

    _last_button_style = styles[index]
    return _last_button_style


def _get_flair_style() -> str | None:
    """
    Get the colour of the button of the flair of the next post: one of the setting, at random
    :return: The colour, None for the one that Telegram gives a button that is not told one (the
    colour that the setting calls default)
    """

    style = random.choice(_get_flair_styles())
    return None if style == DEFAULT_STYLE else style


def _should_stack_media(post: RedditPost, media_count: int) -> bool:
    """
    Check how the media of a post that has more than one is shown
    :param post: The post. The ones that are a spoiler have a setting of their own
    :param media_count: How many media the post is sent with
    :return: True to put them one under the other (each of them whole), False for a slideshow
    """

    setting = (
        Env.REDDIT_POST_SPOILER_MEDIA_LAYOUT
        if post.is_spoiler and media_count > 1
        else Env.REDDIT_POST_MEDIA_LAYOUT
    )

    # (a setting that is set to nothing is the one that it has by default)
    layout = (setting.get() or "").strip().lower() or str(setting.default_value)
    if layout == "stacked":
        return True

    if layout != "slideshow":
        logging.error(f"{setting.name} is not slideshow or stacked, using slideshow")

    return False


async def _send_post_of_subreddit(
    context: ContextTypes.DEFAULT_TYPE,
    connection: asyncpraw.Reddit,
    subreddit_name: str,
    destination: _Destination,
    state: _RunState,
) -> bool:
    """
    Send the first post of the hot ones of a subreddit that wasn't sent
    :param context: Context of callback
    :param connection: The connection to reddit
    :param subreddit_name: The name of the subreddit
    :param destination: Where to send the post
    :param state: What happened in the run so far
    :return: True if a post was sent
    """

    # Get first hot posts
    subreddit: Subreddit = await connection.subreddit(subreddit_name)
    async for submission in subreddit.hot(limit=HOT_POSTS_LIMIT):
        # Post stickied - skip
        if getattr(submission, "stickied", False):
            continue

        # Post nsfw - skip
        if getattr(submission, "over_18", False):
            continue

        # Post that a moderator or the user took down - skip
        if getattr(submission, "removed_by_category", None):
            continue

        # Post already sent - skip
        if (
            RedditGroupPost.select()
            .where(RedditGroupPost.short_link == submission.shortlink)
            .exists()
        ):
            continue

        # (the post is read again from its own page before it is sent: what reddit puts in a list of
        # posts is not always all that the post has)
        if await _send_submission(context, destination, submission, state, connection):
            return True

        if state.should_stop:
            break

    return False


def _count_failure(state: _RunState, short_link: str, who: str, error: Exception) -> None:
    """
    Count a post that failed to be sent for a reason that goes away by itself, which is no reason
    to report an error, and the post is not marked as seen, so that it's sent as soon as it is
    over. Another post is tried (this one may be the problem), unless it keeps failing
    :param state: What happened in the run so far
    :param short_link: The link of the post
    :param who: Who failed (Telegram, reddit)
    :param error: The error
    :return: None
    """

    state.failures += 1
    logging.warning(
        "{} failed to send reddit post {} ({}/{}): {}".format(
            who, short_link, state.failures, MAX_TELEGRAM_FAILURES_PER_RUN, error
        )
    )
    if state.failures >= MAX_TELEGRAM_FAILURES_PER_RUN:
        logging.warning("It keeps failing, no more reddit posts in this run")
        state.should_stop = True


async def _reload_post(connection: asyncpraw.Reddit, submission, post: RedditPost) -> RedditPost:
    """
    Get a post again from its own page, which has all that the post has. The one that is in a list of
    posts (the hot ones of a subreddit) is what reddit puts in the list, and it is not known that it is
    all of it: a post that has pictures, or is a spoiler, may come without them. What the two say that
    is not the same is logged, because it is the only place where it would be seen
    :param connection: The connection to reddit
    :param submission: The post as the list had it (a Submission of asyncpraw)
    :param post: What the bot made of it
    :return: The post as its page has it. The one that was made of the list if the page can't be got:
    a post is not lost for it
    """

    post_id = getattr(submission, "id", None)
    if not post_id:
        return post

    try:
        full_post = extract_post(await connection.submission(id=post_id))
    except Exception as e:
        logging.warning(
            f"Reddit post {post.short_link} could not be read again from its page"
            f" ({describe_error(e)}), it is sent as the list has it"
        )
        return post

    # A post is a spoiler if one of the two says that it is (the one that hides what it should not is
    # the mistake that is noticed)
    full_post.is_spoiler = full_post.is_spoiler or post.is_spoiler

    # What the page of the post has is what is used, unless it has no media and the list had
    if not full_post.media and post.media:
        logging.warning(
            f"Reddit post {post.short_link}: its page has no media and the list had {len(post.media)},"
            " the list is used"
        )
        post.is_spoiler = full_post.is_spoiler
        return post

    if len(full_post.media) != len(post.media) or full_post.is_spoiler != post.is_spoiler:
        logging.warning(
            f"Reddit post {post.short_link}: the list said {len(post.media)} media"
            f"{', spoiler' if post.is_spoiler else ''} and its page says {len(full_post.media)}"
            f"{', spoiler' if full_post.is_spoiler else ''}, the page is used"
            f" (the list: {post.media_shape})"
        )

    return full_post


def _can_download_from_youtube() -> bool:
    """
    Check if the bot is set up to download videos from YouTube. YouTube asks the programs that come
    from the address of a hosting company to sign in ("Sign in to confirm you're not a bot"), so a video
    of it can only be downloaded with the cookies of an account that is signed in (YTDLP_COOKIES_FILE,
    YTDLP_COOKIES) or through a proxy that it lets through (YTDLP_PROXY)
    :return: True if one of the three settings has a value
    """

    return any(
        (setting.get_or_none() or "").strip()
        for setting in (Env.YTDLP_COOKIES_FILE, Env.YTDLP_COOKIES, Env.YTDLP_PROXY)
    )


async def _tell_user(
    context: ContextTypes.DEFAULT_TYPE, destination: _Destination, text: str
) -> None:
    """
    Answer to whoever asked for a post with a link, as a reply to the message with the link. Nothing is
    said for a post that a timer chose: nobody asked for it
    :param context: Context of callback
    :param destination: Where the post would have been sent
    :param text: What to say
    :return: None
    """

    if destination.reply_to_message_id is None:
        return

    try:
        await full_message_send(
            context,
            text,
            chat_id=destination.chat_id,
            reply_to_message_id=destination.reply_to_message_id,
            ignore_exception=True,
        )
    except Exception as e:  # What can't be said is not a reason to not look at the other links
        logging.error(f"Error answering to the message with a reddit link: {e}", exc_info=True)


async def _send_submission(
    context: ContextTypes.DEFAULT_TYPE,
    destination: _Destination,
    submission,
    state: _RunState,
    reload_with: asyncpraw.Reddit | None = None,
) -> bool:
    """
    Send a post, and remember it (or the reason that it was not sent, when it is not going away). A
    post that has a video of YouTube is not sent if the bot can't download from YouTube (see
    _can_download_from_youtube): it is not remembered either, so that the next run of a timer can
    send it if the bot is set up by then, and whoever asked for it with a link is told
    :param context: Context of callback
    :param destination: Where to send the post
    :param submission: The post (a Submission of asyncpraw)
    :param state: What happened in the run so far
    :param reload_with: The connection to reddit to read the post again from its own page, for a post
    that comes from a list of posts (None for one that was got from its page, as the ones of the links
    are: there is nothing more to read)
    :return: True if the post was sent
    :raises TelegramError: If Telegram does not take messages of the bot (it was removed from the
    group...), which is for whoever runs the bot to see
    """

    short_link = submission.shortlink

    try:
        post = extract_post(submission)
    except Exception as e:
        logging.error(f"Error reading reddit post {short_link}: {e}", exc_info=True)
        _remember_post(short_link, None)
        return False

    if reload_with is not None:
        post = await _reload_post(reload_with, submission, post)

    # Without a way to download from YouTube the post could only go with the link of its video (and
    # an error for the error chat), so it is not sent
    if has_youtube_video(post) and not _can_download_from_youtube():
        logging.info(
            f"Reddit post {short_link} has a video of YouTube and none of YTDLP_COOKIES_FILE,"
            " YTDLP_COOKIES and YTDLP_PROXY is set: not sending it"
        )
        await _tell_user(context, destination, phrases.REDDIT_POST_YOUTUBE_NOT_UPLOADED)
        return False

    try:
        message_id = await _send_post(context, destination, post, reload_with is not None)
    except BadRequest as bad_request:
        logging.error(f"Error sending reddit post {short_link}: {bad_request}")
        # Without this, a post that fails for a non-transient reason (e.g. Telegram
        # rejecting the media url/type) gets retried on every single cron run for as
        # long as it stays in the subreddit's top hot posts, spamming the logs with
        # the same error indefinitely. Mark it as seen (no message_id) so it's skipped.
        _remember_post(short_link, None)
        return False
    except TimedOut as timed_out:
        # Telegram didn't answer in time. The request that sends the message is made twice with the
        # same id, which Telegram does not send twice, so what is left is Telegram or the network
        # failing: the post is not lost for it, it is tried again in the next run (and is given up
        # on if it keeps happening, so that it is not what every run starts with)
        _count_failure(state, short_link, "Telegram", timed_out)
        _count_timeout(short_link)
        return False
    except NetworkError as network_error:
        _count_failure(state, short_link, "Telegram", network_error)
        return False
    except _TransientMediaError as media_error:
        _count_failure(state, short_link, "Reddit", media_error)
        return False
    except RetryAfter as retry_after:
        logging.warning(f"Telegram asked to wait to send reddit post {short_link}: {retry_after}")
        state.should_stop = True
        return False
    except TelegramError as telegram_error:  # Stop if Telegram does not take the messages
        logging.error(f"Error sending reddit post {short_link}: {telegram_error}")
        raise
    except Exception as e:
        # Something of the post that the bot didn't expect. The post is skipped, so that it doesn't
        # stop all the ones after it for as long as it is among the hot ones
        logging.error(f"Error sending reddit post {short_link}: {e}", exc_info=True)
        _remember_post(short_link, None)
        return False

    _timeouts.pop(short_link, None)
    _media_failures.pop(short_link, None)
    _remember_post(short_link, message_id)
    return True


# The posts that Telegram did not answer for, and how many times (only while the bot runs)
_timeouts: dict[str, int] = {}


def _count_timeout(short_link: str) -> None:
    """
    Count a time that Telegram didn't answer while a post was sent, and give up on the post (it is
    remembered as seen) if it was MAX_TIMEOUTS_PER_POST
    :param short_link: The link of the post
    :return: None
    """

    if len(_timeouts) > REMEMBERED_POSTS:
        _timeouts.clear()

    _timeouts[short_link] = _timeouts.get(short_link, 0) + 1
    if _timeouts[short_link] >= MAX_TIMEOUTS_PER_POST:
        logging.warning(
            f"Telegram did not answer {_timeouts[short_link]} times for reddit post {short_link},"
            " giving up on it"
        )
        _timeouts.pop(short_link, None)
        _remember_post(short_link, None)


def _remember_post(short_link: str, message_id: int | None) -> None:
    """
    Remember a post, to not send it again. Only the last posts are remembered
    :param short_link: The link of the post
    :param message_id: The message of the group that has it, None if it was not sent
    :return: None
    """

    try:
        reddit_group_post: RedditGroupPost = RedditGroupPost()
        reddit_group_post.short_link = short_link
        reddit_group_post.message_id = message_id
        reddit_group_post.save()
    except IntegrityError:
        return  # Already remembered
    except Exception as e:
        logging.error(f"Error saving reddit post {short_link}: {e}")
        return

    # If saved posts > REMEMBERED_POSTS, delete all but the last ones
    try:
        if RedditGroupPost.select().count() > REMEMBERED_POSTS:
            last_n_posts = list(
                RedditGroupPost.select()
                .order_by(RedditGroupPost.id.desc())
                .limit(REMEMBERED_POSTS)
            )
            (
                RedditGroupPost.delete()
                .where(RedditGroupPost.id.not_in([p.id for p in last_n_posts]))
                .execute()
            )
    except Exception as e:
        logging.error(f"Error deleting the old reddit posts: {e}")


# -------------------------------------------------------------------------------------------------
# Sending a post
# -------------------------------------------------------------------------------------------------


async def _send_post(
    context: ContextTypes.DEFAULT_TYPE,
    destination: _Destination,
    post: RedditPost,
    can_try_later: bool = True,
) -> int | None:
    """
    Send a post, as a rich message, or as the bot sent them before if Telegram doesn't take it
    :param context: Context of callback
    :param destination: Where to send the post
    :param post: The post
    :param can_try_later: True if the post is tried again in a next run when its media can't be got
    for now. False for the ones that are not (the post of a link is asked for once): it is sent
    without the media that it does not have
    :return: The id of the message that was sent, None if Telegram didn't say it
    :raises BadRequest: If Telegram doesn't take the post in any way
    :raises TimedOut, NetworkError, RetryAfter, TelegramError: If Telegram fails
    :raises _TransientMediaError: If the media of the post can't be got for now
    """

    plans = [_MediaPlan(item) for item in post.media]
    temp_paths: list[str] = []
    problems: list[str] = []

    try:
        await _check_unread_media(context, post, problems, can_try_later)
        await _prepare_videos(post, plans, temp_paths, problems)
        await _download_media(post, plans, temp_paths, problems)

        # How the media is shown is known when what could not be got is left out of it
        stack_media = _should_stack_media(post, _count_media(plans))
        await _fit_media(post, plans, temp_paths, stack_media)
        await _probe_media(plans)
        await _make_thumbnails(post, plans, temp_paths)
        await _report_media_problems(context, post, problems)

        try:
            return await _send_rich_message(context, destination, post, plans, stack_media)
        except BadRequest as e:
            logging.error(
                f"Telegram did not take the rich message of reddit post {post.short_link} ({e}),"
                " sending it as the bot did before the rich messages"
            )

        return await _send_legacy_message(context, destination, post, plans)

    finally:
        for temp_path in temp_paths:
            try:
                os.remove(temp_path)
            except OSError:
                # Ignore, will be deleted by auto-cleanup timer
                logging.warning("Error deleting temporary file {}".format(temp_path))


# The media of the posts that could not be got for a reason that goes away by itself, and how many
# times it happened to each post (only while the bot runs)
_media_failures: dict[str, int] = {}

# The posts whose problems with their media were told to the error chat, and when (only while the bot
# runs)
_reported_media_problems: dict[str, float] = {}


def _count_media_failure(short_link: str) -> bool:
    """
    Count a time that the media of a post could not be got for now (reddit or the network are
    failing)
    :param short_link: The link of the post
    :return: True if the post is to be tried again later. False if it failed MAX_MEDIA_FAILURES_PER_POST
    times: it is sent without that media
    """

    if len(_media_failures) > REMEMBERED_POSTS:
        _media_failures.clear()

    _media_failures[short_link] = _media_failures.get(short_link, 0) + 1
    if _media_failures[short_link] >= MAX_MEDIA_FAILURES_PER_POST:
        _media_failures.pop(short_link, None)
        return False

    return True


def _get_media_name(plans: list[_MediaPlan], plan: _MediaPlan) -> str:
    """
    Get how a media of a post is called in the logs and the reports
    :param plans: The media of the post
    :param plan: The media
    :return: Its kind, and its place among the media of the post if there is more than one
    """

    kind = {PHOTO: "photo", VIDEO: "video", ANIMATION: "GIF"}.get(plan.item.kind, "media")
    if len(plans) == 1:
        return kind

    index = next((index for index, other in enumerate(plans) if other is plan), 0)
    return f"{kind} {index + 1} of {len(plans)}"


def _drop_media(
    post: RedditPost, plans: list[_MediaPlan], plan: _MediaPlan, problems: list[str], reason: str
) -> None:
    """
    Leave a media out of a post: the post is sent without it
    :param post: The post
    :param plans: The media of the post
    :param plan: The media
    :param problems: What the post is sent without, to which this is added
    :param reason: Why it is left out
    :return: None
    """

    plan.is_dropped = True
    problem = f"{_get_media_name(plans, plan)} ({plan.item.url.split('?', 1)[0]}): {reason}"
    problems.append(problem)
    logging.warning(f"Reddit post {post.short_link} is sent without a media, {problem}")


async def _report_media_problems(
    context: ContextTypes.DEFAULT_TYPE,
    post: RedditPost,
    problems: list[str],
    header: str | None = None,
) -> None:
    """
    Tell the error chat what a post is sent without, and what was left out of its media (the
    subtitles of a video...). They are warnings of the logs that nobody would see otherwise: the post
    is sent anyway, so it is no error that reaches the chat by itself. It is one message for the
    post, and it is not repeated for the same post (it may be tried again) for a day
    :param context: Context of callback
    :param post: The post
    :param problems: What was left out, and why
    :param header: What the message says before the problems, if it is not that the post is sent with
    them
    :return: None
    """

    if not problems:
        return

    now = time.monotonic()
    last_reported = _reported_media_problems.get(post.short_link)
    if last_reported is not None and now - last_reported < REPORT_MEDIA_PROBLEMS_EVERY_SECONDS:
        return

    if len(_reported_media_problems) > REMEMBERED_POSTS:
        _reported_media_problems.clear()
    _reported_media_problems[post.short_link] = now

    try:
        await context.bot.report_error(
            (header or f"Reddit post {post.short_link} is sent with problems with its media:")
            + "\n"
            + "\n".join(f"- {problem}" for problem in problems)
        )
    except Exception:
        # Reporting is never a reason to not send the post
        logging.exception("Could not tell the error chat about the media of a reddit post")


async def _check_unread_media(
    context: ContextTypes.DEFAULT_TYPE,
    post: RedditPost,
    problems: list[str],
    can_try_later: bool,
) -> None:
    """
    Deal with a post that reddit says has media, none of which could be read from what it sent (not
    even in the page of the post): a post that is sent without its pictures, which are what it is
    about, is a post that goes wrong without anyone knowing. The error chat is told what reddit sent,
    which is what tells why, and the post is tried again in the next runs (the pictures of a post
    may not be processed yet), and sent without the media if it keeps being so
    :param context: Context of callback
    :param post: The post
    :param problems: What the post is sent without, to which this is added when it is sent
    :param can_try_later: False if the post is not tried again in a next run
    :return: None
    :raises _TransientMediaError: If the post is to be tried again in a next run
    """

    if not post.unread_media:
        return

    problem = (
        f"reddit says that the post has {post.unread_media}, but none of it could be read"
        f" ({post.media_shape})"
    )
    logging.warning(f"Reddit post {post.short_link}: {problem}")

    if can_try_later and _count_media_failure(post.short_link):
        await _report_media_problems(
            context,
            post,
            [problem],
            f"Reddit post {post.short_link} is not sent yet, its media could not be read (it is tried"
            f" again in the next runs, and sent without it if it keeps failing):",
        )
        raise _TransientMediaError(problem)

    problems.append(problem)


def _count_media(plans: list[_MediaPlan]) -> int:
    """
    Count the media of a post that are sent
    :param plans: The media of the post
    :return: How many have a file and were not left out
    """

    return sum(1 for plan in plans if not plan.is_dropped and plan.path is not None)


def _replace_temp_path(temp_paths: list[str], old_path: str, new_path: str) -> None:
    """
    Put the file that was made of a temporary file where it was in the list of the ones to remove
    (the first one is removed by whoever makes the second)
    :param temp_paths: The temporary files
    :param old_path: The file that is gone
    :param new_path: The file that took its place
    :return: None
    """

    if old_path in temp_paths:
        temp_paths[temp_paths.index(old_path)] = new_path
    else:
        temp_paths.append(new_path)


async def _fit_media(
    post: RedditPost, plans: list[_MediaPlan], temp_paths: list[str], stack_media: bool
) -> None:
    """
    Make the media of a post the shape in which Telegram shows it whole: the pictures of a slideshow
    are put in the middle of a box that has the shape of the frame of one (Telegram fills the frame with
    each picture and cuts what goes out of it, so a picture that is not of that shape would be cut), and
    what is sent as a GIF is made no bigger than what the apps of Telegram take for one. What can't be
    made is sent as it is: it is not a reason to leave a media out. In a thread, as it is work
    :param post: The post
    :param plans: The media of the post
    :param temp_paths: The temporary files, in which the ones that are made take the place of the ones
    that they are made of
    :param stack_media: True if the media is shown one under the other (no slideshow)
    :return: None
    """

    is_slideshow = _count_media(plans) > 1 and not stack_media

    for plan in plans:
        if plan.is_dropped or plan.path is None:
            continue

        if plan.item.kind == PHOTO and is_slideshow:
            fit = fit_photo_to_slideshow
        elif plan.item.kind == ANIMATION:
            fit = fit_animation
        else:
            continue

        try:
            fitted_path = await asyncio.to_thread(fit, plan.path)
        except Exception as e:
            logging.warning(
                f"Reddit post {post.short_link}: {_get_media_name(plans, plan)} is sent as it is,"
                f" it could not be fitted ({describe_error(e)})"
            )
            continue

        if fitted_path != plan.path:
            _replace_temp_path(temp_paths, plan.path, fitted_path)
            plan.path = fitted_path


async def _make_thumbnails(
    post: RedditPost, plans: list[_MediaPlan], temp_paths: list[str]
) -> None:
    """
    Make the picture that Telegram shows of each video and GIF before it plays it (a video that has no
    one is a blank block). A frame of the video that has something in it. A video that has no thumbnail
    is sent anyway. In a thread, as it is work
    :param post: The post
    :param plans: The media of the post
    :param temp_paths: The temporary files, to which the thumbnails are added
    :return: None
    """

    for plan in plans:
        if plan.is_dropped or plan.path is None or plan.item.kind == PHOTO:
            continue

        try:
            thumbnail_path = await asyncio.to_thread(
                make_video_thumbnail, plan.path, plan.duration
            )
        except Exception as e:
            logging.warning(
                f"Reddit post {post.short_link}: no thumbnail for {_get_media_name(plans, plan)}"
                f" ({describe_error(e)})"
            )
            continue

        if thumbnail_path is None:
            logging.warning(
                f"Reddit post {post.short_link}: no thumbnail for {_get_media_name(plans, plan)},"
                " it is sent without one"
            )
            continue

        temp_paths.append(thumbnail_path)
        plan.thumbnail_path = thumbnail_path


async def _prepare_videos(
    post: RedditPost, plans: list[_MediaPlan], temp_paths: list[str], problems: list[str]
) -> None:
    """
    Get the videos of a post as files: the ones of reddit put together with their sound and their
    subtitles (written on the picture), and the one that the post shares from another site, which is
    downloaded. Done in a thread, so that the bot doesn't stand still while reddit is slow
    :param post: The post
    :param plans: The media of the post
    :param temp_paths: The temporary files, to which the ones of the videos are added
    :param problems: What the post is sent without, and what was left out of its videos
    :return: None
    :raises _TransientMediaError: If a video can't be got for now, and it did not fail before as many
    times as the post is given up on
    """

    burn_subtitles = Env.REDDIT_VIDEO_HARD_SUBTITLES.get_bool()

    for plan in plans:
        if plan.item.is_external:
            await _download_external_video(post, plans, plan, temp_paths, problems)
            continue

        if plan.item.video is None:
            continue

        try:
            video = await asyncio.to_thread(
                prepare_reddit_video,
                plan.item.video,
                MAX_VIDEO_BYTES,
                not plan.item.is_silent,
                burn_subtitles,
            )
        except RedditMediaUnavailableError as e:
            _drop_media(post, plans, plan, problems, str(e))
            continue
        except (RedditMediaError, OSError) as e:  # OSError: reddit or the network failed
            if _count_media_failure(post.short_link):
                raise _TransientMediaError(f"{type(e).__name__}: {e}") from None

            _drop_media(
                post,
                plans,
                plan,
                problems,
                f"it failed {MAX_MEDIA_FAILURES_PER_POST} times: {describe_error(e)}",
            )
            continue

        temp_paths.append(video.path)
        plan.path = video.path
        plan.width = video.width or plan.width
        plan.height = video.height or plan.height
        plan.duration = video.duration
        problems.extend(f"{_get_media_name(plans, plan)}: {note}" for note in video.notes)
        logging.info(
            f"Reddit post {post.short_link}: video made through its {video.way}, with"
            f"{'' if video.has_audio else 'out'} sound and {video.subtitle_count} subtitles"
        )

        _set_kind_of_made_video(post, plans, plan, video)


def _set_kind_of_made_video(
    post: RedditPost, plans: list[_MediaPlan], plan: _MediaPlan, video: PreparedVideo
) -> None:
    """
    Make a video be sent as what its file is (see get_made_video_kind), whatever it was taken for: what
    has sound is not a GIF (a GIF has none, and what is sent as one is played without it), and what has
    none and is short is one, even when reddit doesn't call it that (it doesn't say it in every post,
    and Telegram only shows "GIF" for what is sent as one)
    :param post: The post
    :param plans: The media of the post
    :param plan: The video
    :param video: The file that was made of it
    :return: None
    """

    kind = get_made_video_kind(plan.item.kind, video.has_audio, video.duration)
    if kind == plan.item.kind:
        return

    was = _get_media_name(plans, plan)
    plan.item = replace(plan.item, kind=kind)
    reason = (
        "it has sound"
        if video.has_audio
        else f"it has no sound and lasts {video.duration} seconds"
    )
    logging.info(
        f"Reddit post {post.short_link}: the {was} is sent as a {_get_media_name(plans, plan)},"
        f" {reason}"
    )


async def _download_external_video(
    post: RedditPost,
    plans: list[_MediaPlan],
    plan: _MediaPlan,
    temp_paths: list[str],
    problems: list[str],
) -> None:
    """
    Download the video that a post shares from another site (YouTube...), to send it instead of the
    link. If it can't be downloaded the link is what the post has, as before: it is not tried again
    later (the site doesn't let the bot download videos from where it runs, or the video is gone, and
    it would fail the same). Done in a thread, so that the bot doesn't stand still while it downloads
    :param post: The post
    :param plans: The media of the post
    :param plan: The video
    :param temp_paths: The temporary files, to which the one of the video is added
    :param problems: What the post is sent without
    :return: None
    """

    try:
        video = await asyncio.to_thread(
            download_external_video,
            plan.item.url,
            MAX_VIDEO_BYTES,
            Env.YTDLP_COOKIES_FILE.get_or_none() or None,
            Env.YTDLP_PROXY.get_or_none() or None,
            Env.YTDLP_COOKIES.get_or_none() or None,
        )
    except (RedditMediaError, OSError) as e:
        _drop_media(
            post, plans, plan, problems, f"the link is sent, the video was not downloaded ({e})"
        )
        return

    temp_paths.append(video.path)
    plan.path = video.path
    plan.width = video.width or plan.width
    plan.height = video.height or plan.height
    plan.duration = video.duration
    logging.info(
        f"Reddit post {post.short_link}: video downloaded from {plan.item.url}, with"
        f"{'' if video.has_audio else 'out'} sound"
    )
    _set_kind_of_made_video(post, plans, plan, video)


async def _download_media(
    post: RedditPost, plans: list[_MediaPlan], temp_paths: list[str], problems: list[str]
) -> None:
    """
    Download the pictures and the GIFs of a post, to upload them (a picture is made smaller if it
    is too big, and a GIF is made a video if ffmpeg can). Every place where a media can be is tried
    before it is given up on. Downloaded in a thread, so that the bot doesn't stand still while
    reddit is slow
    :param post: The post
    :param plans: The media of the post
    :param temp_paths: The temporary files, to which the ones that are downloaded are added
    :param problems: What the post is sent without
    :return: None
    :raises _TransientMediaError: If a media can't be got for now, and it did not fail before as many
    times as the post is given up on
    """

    for plan in plans:
        if not plan.needs_download:
            continue

        if plan.item.kind == PHOTO:
            download = functools.partial(download_photo, plan.item.url, plan.item.fallback_urls)
        else:
            download = functools.partial(
                download_animation, plan.item.url, MAX_VIDEO_BYTES, plan.item.fallback_urls
            )

        try:
            path = await asyncio.to_thread(download)
        except RedditMediaUnavailableError as e:
            _drop_media(post, plans, plan, problems, str(e))
            continue
        except (RedditMediaError, OSError) as e:  # OSError: reddit or the network failed
            if _count_media_failure(post.short_link):
                raise _TransientMediaError(f"{type(e).__name__}: {e}") from None

            _drop_media(
                post,
                plans,
                plan,
                problems,
                f"it failed {MAX_MEDIA_FAILURES_PER_POST} times: {describe_error(e)}",
            )
            continue

        temp_paths.append(path)
        plan.path = path

        # (what each media was and how big it came is what tells why a picture is shown as it is)
        logging.info(
            f"Reddit post {post.short_link}: {_get_media_name(plans, plan)} downloaded,"
            f" {_get_file_size(path) // 1024} KB (reddit says {plan.width}x{plan.height})"
        )


def _get_file_size(path: str) -> int:
    """
    Get the size of a file
    :param path: The file
    :return: Its bytes, 0 if it can't be read
    """

    try:
        return os.path.getsize(path)
    except OSError:
        return 0


async def _probe_media(plans: list[_MediaPlan]) -> None:
    """
    Read the size and the duration of the videos and the GIFs from their files. Telegram needs
    them to show a video, and what reddit says of them is not always there (or the one of the file
    that was made). In a thread, because ffmpeg is what says them
    :param plans: The media of the post
    :return: None
    """

    for plan in plans:
        if plan.is_dropped or plan.path is None or plan.item.kind == PHOTO:
            continue

        info = await asyncio.to_thread(probe_video, plan.path)
        plan.width = info.width or plan.width
        plan.height = info.height or plan.height
        plan.duration = info.duration or plan.duration


async def _send_rich_message(
    context: ContextTypes.DEFAULT_TYPE,
    destination: _Destination,
    post: RedditPost,
    plans: list[_MediaPlan],
    stack_media: bool | None = None,
) -> int | None:
    """
    Send the rich message of a post
    :param context: Context of callback
    :param destination: Where to send the post
    :param post: The post
    :param plans: The media of the post, the ones that couldn't be got are left out
    :param stack_media: True to put the media one under the other, False for a slideshow (what the
    pictures were made for). None to decide it from the settings
    :return: The id of the message that was sent, None if Telegram didn't say it
    :raises BadRequest: If Telegram doesn't take the message
    :raises TimedOut, NetworkError, RetryAfter, TelegramError: If Telegram fails
    """

    media: list[RichMedia] = []
    files: list[RichMessageFile] = []

    for index, plan in enumerate(plans):
        if plan.is_dropped or plan.path is None:
            continue

        name = f"media{index}"
        files.append(
            RichMessageFile(
                name,
                plan.path,
                name + os.path.splitext(plan.path)[1].lower(),
                thumbnail_path=plan.thumbnail_path,
            )
        )
        media.append(
            RichMedia(
                kind=plan.item.kind,
                reference=get_attach_reference(name),
                caption=plan.item.caption,
                width=plan.width,
                height=plan.height,
                duration=plan.duration,
            )
        )

    # (what each media goes as: it is what decides the label that Telegram shows in its viewer, "GIF"
    # or "Video")
    logging.info(
        f"Reddit post {post.short_link}: the message goes with "
        f"{', '.join(item.kind for item in media) or 'no media'}"
    )

    # (the database is asked here, and not in the thread that builds the message)
    max_description_length = _get_max_description_length()
    button_style = _get_button_style()
    flair_style = _get_flair_style() if post.flair else None
    if stack_media is None:
        stack_media = _should_stack_media(post, len(media))

    # Reading a description that is long is work, which is not done where the bot stands still
    versions = await asyncio.to_thread(
        build_rich_blocks_versions,
        post,
        media,
        max_description_length,
        button_style,
        flair_style,
        stack_media,
    )

    return await context.bot.send_rich_message(
        destination.chat_id,
        versions[0],
        files or None,
        disable_notification=True,
        message_thread_id=destination.message_thread_id,
        reply_to_message_id=destination.reply_to_message_id,
        retry_blocks=versions[1:] or None,
    )


def _get_legacy_caption(post: RedditPost) -> str:
    """
    Get the caption that the posts had before the rich messages: the title, with the link of the
    post, and who posted it
    :param post: The post
    :return: The caption
    """

    caption = "[{}]({})".format(
        escape_valid_markdown_chars(post.title), post.short_link or post.url
    )
    caption += "\n\n"

    subreddit = "[r/{}]({})".format(
        escape_valid_markdown_chars(post.subreddit_name),
        c.REDDIT_SUBREDDIT_URL_PREFIX + post.subreddit_name,
    )
    if post.author_name is None:
        return caption + "_Posted on {}_".format(subreddit)

    return caption + "_Posted by [u/{}]({}) on {}_".format(
        escape_valid_markdown_chars(post.author_name),
        c.REDDIT_USER_URL_PREFIX + post.author_name,
        subreddit,
    )


async def _send_legacy_message(
    context: ContextTypes.DEFAULT_TYPE,
    destination: _Destination,
    post: RedditPost,
    plans: list[_MediaPlan],
) -> int | None:
    """
    Send a post as the bot did before the rich messages: the first media of it with a caption. A
    post that is a spoiler is sent without media, which that way can't hide
    :param context: Context of callback
    :param destination: Where to send the post
    :param post: The post
    :param plans: The media of the post
    :return: The id of the message that was sent
    """

    caption = _get_legacy_caption(post)
    plan = next((plan for plan in plans if not plan.is_dropped), None)

    if plan is not None and not post.is_spoiler:
        saved_media: SavedMedia = SavedMedia()
        saved_media.type = {
            PHOTO: SavedMediaType.PHOTO,
            VIDEO: SavedMediaType.VIDEO,
            ANIMATION: SavedMediaType.ANIMATION,
        }[plan.item.kind]
        saved_media.media_id = plan.item.url

        try:
            if plan.path is not None:
                with open(plan.path, "rb") as media_file:
                    saved_media.media_id = media_file.read()

            message = await full_media_send(
                context,
                saved_media,
                caption=caption,
                chat_id=destination.chat_id,
                reply_to_message_id=destination.reply_to_message_id,
            )
            return message.message_id
        except BadRequest as e:
            logging.warning(
                f"Telegram did not take the media of reddit post {post.short_link}: {e}"
            )

    message = await full_message_send(
        context,
        caption,
        chat_id=destination.chat_id,
        reply_to_message_id=destination.reply_to_message_id,
    )
    return getattr(message, "message_id", None)


# -------------------------------------------------------------------------------------------------
# The posts that people ask for with a link
# -------------------------------------------------------------------------------------------------

# The posts that are being got or wait to be (the ones of the links in the messages that are being
# done), so that a post that two people send is not got twice at the same time, and how many jobs
# (one for each message with links) there are. The jobs that run at the same time are limited by a
# semaphore, that is made when it is needed because it belongs to the loop that runs the bot
_pending_links: set[str] = set()
_jobs = 0
_link_semaphore: asyncio.Semaphore | None = None
_link_semaphore_loop: asyncio.AbstractEventLoop | None = None

# What reddit answers when a link doesn't lead to a post that can be got (the post is gone, the
# subreddit is private, the link has a mistake...). It is the fault of the link and not of reddit,
# so nobody has to know about it
_LINK_ERRORS = (
    InvalidURL,
    reddit_errors.NotFound,
    reddit_errors.Forbidden,
    reddit_errors.Redirect,
    reddit_errors.BadRequest,
    reddit_errors.UnavailableForLegalReasons,
)


def _is_link_of_the_bot(link: RedditPostLink) -> bool:
    """
    Check if a link is to a post of one of the subreddits of the bot, as far as the link says (the
    ones that don't say it, like redd.it/<id>, are checked when the post is got)
    :param link: The link
    :return: True if it can be
    """

    return link.subreddit_name is None or is_subreddit_of_the_bot(link.subreddit_name)


def _get_message_urls(message) -> list[str]:
    """
    Get the addresses that a message has behind its words (a link that is made of a text, where the
    address is not written in the message)
    :param message: The message
    :return: The addresses
    """

    entities = getattr(getattr(message, "_tl_message", None), "entities", None) or []
    return [
        url
        for url in (getattr(entity, "url", None) for entity in entities)
        if isinstance(url, str) and url
    ]


def _get_link_semaphore() -> asyncio.Semaphore:
    """
    Get what limits the posts that are got at the same time
    :return: The semaphore
    """

    global _link_semaphore, _link_semaphore_loop

    loop = asyncio.get_running_loop()
    if _link_semaphore is None or _link_semaphore_loop is not loop:
        _link_semaphore = asyncio.Semaphore(MAX_LINK_JOBS_AT_ONCE)
        _link_semaphore_loop = loop

    return _link_semaphore


def _release_links(links: list[RedditPostLink]) -> None:
    """
    Say that a job is over: its posts can be asked for again, and there is room for another job
    :param links: The links of the job
    :return: None
    """

    global _jobs

    _jobs = max(0, _jobs - 1)
    _pending_links.difference_update(link.key for link in links)


def _start_link_job(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Start getting the posts that a message has the links of, if it has any that count
    :param update: The update
    :param context: Context of callback
    :return: None
    """

    global _jobs

    message = update.message
    user = update.effective_user
    if message is None or not message.text or user is None or user.is_bot:
        return

    # A command is a message for the bot, whatever it says
    if message.text.lstrip().startswith("/"):
        return

    # The links are looked for first, which is quick and is the only thing that most of the
    # messages of the group need, and then the settings
    if not Env.ENABLE_REDDIT_POSTS.get_bool():
        return

    links = find_reddit_post_links(message.text, _get_message_urls(message), _is_link_of_the_bot)
    if not links:
        return

    if not main_group_feature_is_enabled(Feature.REDDIT_POST):
        return

    # The posts that are already being got are not asked for again
    links = [link for link in links if link.key not in _pending_links]
    if not links:
        return

    if _jobs >= MAX_LINK_JOBS:
        logging.debug("There are too many reddit posts to get, ignoring the links of a message")
        return

    destination = _Destination(
        chat_id=update.effective_chat.id,
        reply_to_message_id=message.message_id,
        # The topic of the group that the message is in, if it is one (the general topic has none)
        message_thread_id=message.message_thread_id if message.is_topic_message else None,
    )

    _jobs += 1
    _pending_links.update(link.key for link in links)
    try:
        context.application.create_task(
            _post_links(context, destination, links), name="reddit-link-post"
        )
    except Exception:
        _release_links(links)
        raise


async def manage_message_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Send the posts of reddit that a message of the main group has the links of. It is called for
    every message of the main group, and does something only if the Reddit Post setting of its
    features is on and the message has the link of a post of one of the four subreddits of the bot:
    the post is got from reddit and sent as a reply to the message. It is done in the background,
    so that whatever the users send next is not held back by a video that is being downloaded
    :param update: The update
    :param context: Context of callback
    :return: None
    """

    try:
        _start_link_job(update, context)
    except Exception as e:  # This is never a reason for what the user sent to not be managed
        logging.error(
            f"Error looking for the links of reddit posts in a message: {e}", exc_info=True
        )


async def _post_links(
    context: ContextTypes.DEFAULT_TYPE, destination: _Destination, links: list[RedditPostLink]
) -> None:
    """
    Get the posts of the links of a message and send them, one after the other
    :param context: Context of callback
    :param destination: Where to send the posts
    :param links: The links
    :return: None
    :raises TelegramError: If Telegram does not take the messages of the bot
    """

    try:
        async with _get_link_semaphore():
            state = _RunState()

            try:
                async with asyncpraw.Reddit(
                    client_id=Env.REDDIT_CLIENT_ID.get(),
                    client_secret=Env.REDDIT_CLIENT_SECRET.get(),
                    user_agent=Env.REDDIT_USER_AGENT.get(),
                ) as connection:
                    for link in links:
                        await _post_link(context, connection, destination, link, state)
                        if state.should_stop:
                            break

            except AsyncPRAWException as e:  # e.g. the credentials of reddit are not set
                logging.error(f"Reddit can't be used to get the posts of links: {e}")

    finally:
        _release_links(links)


async def _post_link(
    context: ContextTypes.DEFAULT_TYPE,
    connection: asyncpraw.Reddit,
    destination: _Destination,
    link: RedditPostLink,
    state: _RunState,
) -> bool:
    """
    Get the post of a link, and send it if it is one that the bot sends: of one of its four
    subreddits, that is not for adults and was not taken down. Whoever asked for it is not told if
    it is not (the link may be anything, and the bot doesn't answer to it), except for a post of the
    four subreddits that was taken down, and for one that has a video of YouTube when the bot can't
    download from YouTube (see _send_submission): the link is of a post that was there, and it is not
    sent for a reason that the bot knows, so it says it
    :param context: Context of callback
    :param connection: The connection to reddit
    :param destination: Where to send the post
    :param link: The link
    :param state: What happened so far with the links of the message
    :return: True if the post was sent
    """

    try:
        if link.post_id:
            submission = await connection.submission(id=link.post_id)
        else:
            submission = await connection.submission(url=link.share_url)
    except _LINK_ERRORS as e:
        logging.debug(f"The reddit link {link.key} doesn't lead to a post: {type(e).__name__}")
        return False
    except AsyncPrawcoreException as e:
        logging.warning(f"Reddit API error getting the post of the link {link.key}: {e}")
        return False

    subreddit_name = get_submission_subreddit_name(submission)
    if not is_subreddit_of_the_bot(subreddit_name):
        logging.debug(
            f"The reddit post of the link {link.key} is in r/{subreddit_name}, ignoring it"
        )
        return False

    # A post that was taken down (the timers don't send them either): whoever sent the link is told,
    # as it is not that the link is wrong
    removal = get_post_removal(submission)
    if removal is not None:
        logging.debug(f"The reddit post of the link {link.key} was taken down ({removal})")
        await _tell_user(context, destination, _get_removal_text(removal, subreddit_name))
        return False

    # The posts for adults are not sent by the timers either, and nothing is said about them
    if getattr(submission, "over_18", False):
        logging.debug(f"The reddit post of the link {link.key} is not for the group, ignoring it")
        return False

    return await _send_submission(context, destination, submission, state)


def _get_removal_text(removal: str, subreddit_name: str) -> str:
    """
    Get what the bot says about a post that was taken down
    :param removal: How it was taken down (a POST_* of reddit_post_utils.py)
    :param subreddit_name: The subreddit of the post
    :return: The text, in the language of the chat
    """

    if removal == POST_DELETED:
        return phrases.REDDIT_POST_DELETED
    if removal == POST_REMOVED_BY_MODERATORS:
        return phrases.REDDIT_POST_REMOVED_BY_MODERATORS.format(
            escape_valid_markdown_chars(subreddit_name)
        )

    return phrases.REDDIT_POST_REMOVED
