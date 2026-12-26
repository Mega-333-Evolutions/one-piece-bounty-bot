"""
The reddit settings of the chats of the groups (see the Reddit screens of /settings), and the rules
that the reddit posts that the bot sends to them follow: when the next post of a chat is due (at
whole hours of its timezone), which subreddit has the turn, which posts are new enough to be sent as
soon as they are posted, and which of the posts that were sent are deleted.

It does not send anything and does not talk to reddit (reddit_service.py does): it reads and
writes the settings, and decides. Every date that it saves and reads is in UTC without a timezone
(what the database stores), the timezone of a chat is only used to find the time of its next post.
"""

import datetime
import logging
import re
from dataclasses import dataclass
from enum import Enum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import resources.Environment as Env
from peewee import IntegrityError
from src.model.BaseModel import db_obj
from src.model.Group import Group
from src.model.GroupChat import GroupChat
from src.model.GroupChatEnabledDisabledFeature import GroupChatEnabledDisabledFeature
from src.model.GroupChatReddit import DEFAULT_TIMEZONE, GroupChatReddit
from src.model.GroupChatRedditPost import GroupChatRedditPost
from src.model.GroupChatRedditSubreddit import GroupChatRedditSubreddit
from src.model.RedditGroupPost import RedditGroupPost
from src.model.enums.Feature import Feature
from src.model.enums.RedditPostSource import RedditPostSource

# The subreddits that a chat starts with, in the order of their turns, and which of them are enabled
DEFAULT_SUBREDDITS = (
    ("OnePiece", True),
    ("MemePiece", True),
    ("OnePieceTheories", False),
    ("OnePiecePowerScaling", False),
    ("OnePieceSpoilers", False),
)

# How many subreddits a chat can have
MAX_SUBREDDITS = len(DEFAULT_SUBREDDITS)

# How often a chat can get a post, in hours. They are the ones that divide the day: the posts of a
# chat are at the whole hours of its timezone that the number of hours goes into (every 2 hours: 00:00,
# 02:00, 04:00...), so that they are at the same times every day
FREQUENCY_HOURS_VALUES = (1, 2, 3, 4, 6, 8, 12, 24)

# After how many minutes the posts that were sent are deleted: 15 minutes, 30 minutes, 1 hour, 3
# hours, 6 hours, 12 hours, 24 hours and 48 hours. A chat that was set to another number (2 hours
# was one of them) keeps it until its admins pick one of these
AUTO_DELETE_MINUTES_VALUES = (15, 30, 60, 180, 360, 720, 1440, 2880)

# The time that the switch of the auto delete turns it on with when the chat has no time to bring
# back (see set_auto_delete_enabled): 24 hours
DEFAULT_AUTO_DELETE_MINUTES = 1440

# How many of the posts that were sent a chat keeps: the latest ones
CAPACITY_VALUES = (2, 3, 4, 5, 10, 15, 20)

# Telegram does not delete a message that was sent more than 48 hours ago, so the posts that are set to
# be deleted after 48 hours are deleted this many minutes before, which is when Telegram still does
MAX_AUTO_DELETE_MINUTES = 48 * 60 - 10

# What the bot waits for in a chat (GroupChatReddit.pending_action): the name of a subreddit that is
# added, the new name of one, the place that the timezone is found from
PENDING_ADD_SUBREDDIT = "add"
PENDING_EDIT_SUBREDDIT = "edit"
PENDING_TIMEZONE = "timezone"

# How long the bot waits for the answer that it asked for
PENDING_MINUTES = 10

# How many posts a chat remembers (what was sent to it, and what was given up on), so that it does
# not send them again while they are still among the hot ones of their subreddit. The ones that
# can still be deleted are not forgotten before they are this old
REMEMBERED_POSTS = 300
KEEP_DELETABLE_POSTS_DAYS = 3

# The longest that an admin can keep a post for (/keep 3d), in days. A longer time is refused, and
# so is one that is so big that it can't be added to a date
MAX_KEEP_DAYS = 365

# How many of the posts whose time is up (or about to be) are looked at in one look: the rest are
# done in the next one, a minute later
MAX_KEEP_ENDS_PER_LOOK = 200

# When the post of a chat can't be sent for a reason that goes away by itself (Telegram or reddit are
# failing) it is tried again after this many minutes, up to this many times in a row, and then the
# chat waits for the next time of its schedule
RETRY_MINUTES = 5
MAX_FAILED_ATTEMPTS = 3

# The new posts (the ones that are sent as soon as they are posted) are sent when they are at least
# this old, to be sure that what a post has (its video, for one) is ready and the moderators had the
# time to take down the ones that don't belong; and not when they are older than this, which is a post
# that the bot would have sent long ago if it was running, and no longer news
INSTANT_MIN_AGE_SECONDS = 90
INSTANT_MAX_AGE_SECONDS = 60 * 60

# How many new posts a chat gets at most each time that the new posts are looked at
INSTANT_MAX_POSTS_PER_LOOK = 3

# The names of the subreddits are letters, numbers and underscores
_SUBREDDIT_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{2,21}$")
_SUBREDDIT_URL_PATTERN = re.compile(
    r"^(?:https?://)?(?:(?:www|old|new|np|m)\.)?reddit\.com/", re.IGNORECASE
)

# How far the next time of a schedule is looked for, in quarters of an hour (8 days)
_MAX_SLOT_SEARCH_QUARTERS = 8 * 24 * 4

_QUARTER = datetime.timedelta(minutes=15)


class SubredditChange(Enum):
    """What happened when a subreddit of a chat was added or changed"""

    DONE = 1
    INVALID_NAME = 2
    ALREADY_THERE = 3
    FULL = 4
    NOT_FOUND = 5  # The subreddit that was to be changed is not there (it was removed meanwhile)


class SubredditCheck(Enum):
    """What Reddit says about a subreddit that a chat wants to use"""

    OK = 1
    NOT_FOUND = 2
    PRIVATE = 3  # Private, banned or quarantined: its posts can't be read
    NSFW = 4  # For adults: the bot does not post those
    UNAVAILABLE = 5  # Reddit could not tell right now


@dataclass(frozen=True)
class NewPost:
    """A post that is in the list of the latest posts of a subreddit"""

    short_link: str
    subreddit_name: str
    created_utc: float  # Seconds since the epoch


# -------------------------------------------------------------------------------------------------
# Time
# -------------------------------------------------------------------------------------------------


def utc_now() -> datetime.datetime:
    """
    Get the current time as the dates of the reddit settings have it
    :return: The current time in UTC, without a timezone
    """

    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def is_valid_timezone(timezone_name: str | None) -> bool:
    """
    Check if a name is a timezone
    :param timezone_name: The name (Asia/Kolkata)
    :return: True if it is
    """

    if not timezone_name:
        return False

    try:
        ZoneInfo(timezone_name)
        return True
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False


def _get_zone(timezone_name: str | None) -> ZoneInfo:
    """
    Get a timezone
    :param timezone_name: The name of it
    :return: The timezone, the default one if the name is not one
    """

    if is_valid_timezone(timezone_name):
        return ZoneInfo(timezone_name)

    logging.warning(
        f"The timezone {timezone_name!r} of a chat is not one, using {DEFAULT_TIMEZONE}"
    )
    return ZoneInfo(DEFAULT_TIMEZONE)


def get_next_post_date(
    now: datetime.datetime, hours: int, timezone_name: str | None
) -> datetime.datetime:
    """
    Get when the post of a schedule that comes after a time is due
    :param now: The time, in UTC without a timezone
    :param hours: How often there is a post, in hours
    :param timezone_name: The timezone that the posts are at the whole hours of. None for the ones
    that are not: the post is due that many hours after the time
    :return: When the post is due, in UTC without a timezone. With a timezone it is the first whole
    hour of it (minutes and seconds at zero) after the time whose hour the number of hours goes into
    (every 2 hours: 00:00, 02:00, 04:00...)
    """

    hours = max(1, int(hours))
    if not timezone_name:
        return now + datetime.timedelta(hours=hours)

    zone = _get_zone(timezone_name)

    # The offsets of the timezones are all a number of quarters of an hour, so a whole hour of a
    # timezone is on a quarter of an hour of UTC: they are looked at, starting with the next one
    seconds_into_quarter = (now.minute % 15) * 60 + now.second + now.microsecond / 1_000_000
    candidate = now.replace(tzinfo=datetime.timezone.utc) + (
        _QUARTER - datetime.timedelta(seconds=seconds_into_quarter)
    )

    for _ in range(_MAX_SLOT_SEARCH_QUARTERS):
        local = candidate.astimezone(zone)

        # (the hour that is repeated when the clocks go back counts once)
        if local.minute == 0 and local.hour % hours == 0 and local.fold == 0:
            return candidate.replace(tzinfo=None)

        candidate += _QUARTER

    logging.warning(f"No whole hour found in {timezone_name} for every {hours} hours")
    return now + datetime.timedelta(hours=hours)


# -------------------------------------------------------------------------------------------------
# The names of the subreddits
# -------------------------------------------------------------------------------------------------


def normalize_subreddit_name(text: str | None) -> str | None:
    """
    Get the name of a subreddit from what someone wrote for it
    :param text: What was written: the name (OnePiece), as people write it (r/OnePiece, /r/OnePiece) or the
    link of the subreddit
    :return: The name, without the r/. None if it can't be the name of a subreddit
    """

    if text is None:
        return None

    name = text.strip()

    # The link of the subreddit, or of one of its posts: the name is what comes after /r/
    name = _SUBREDDIT_URL_PATTERN.sub("", name)
    name = name.lstrip("/")
    name = re.sub(r"^r/", "", name, flags=re.IGNORECASE)
    name = name.split("/", 1)[0].split("?", 1)[0]

    if not _SUBREDDIT_NAME_PATTERN.match(name):
        return None

    return name


# -------------------------------------------------------------------------------------------------
# The settings of a chat
# -------------------------------------------------------------------------------------------------


def is_main_general_chat(group_chat: GroupChat) -> bool:
    """
    Check if a chat is the general chat of the main group: the one that had the reddit posts before
    every chat could have them
    :param group_chat: The chat
    :return: True if it is
    """

    main_group_id = Env.MAIN_GROUP_ID.get()
    if not main_group_id or group_chat.tg_topic_id is not None:
        return False

    group: Group = group_chat.group
    return int(group.tg_group_id) == int(main_group_id)


def _is_reddit_enabled_by_default(group_chat: GroupChat) -> bool:
    """
    Check if the reddit posts are on for a chat when its settings are made. The posts were a feature
    of the general chat of the main group, which keeps what its feature said; no other chat had them,
    so they are off until its admins turn them on
    :param group_chat: The chat
    :return: True if they are on
    """

    if not is_main_general_chat(group_chat):
        return False

    feature = Feature.REDDIT_POST
    changed = GroupChatEnabledDisabledFeature.get_or_none(
        (GroupChatEnabledDisabledFeature.group_chat == group_chat)
        & (GroupChatEnabledDisabledFeature.feature == feature)
    )
    return feature.is_enabled_by_default() != (changed is not None)


def _remember_old_posts(group_chat: GroupChat, now: datetime.datetime) -> None:
    """
    Make the posts that the bot sent to the main group before every chat had its own memory of them
    (the table that was for the whole bot) known to the chat, so that the posts that are hot are not
    sent again. They are only remembered: the messages are not touched
    :param group_chat: The chat
    :param now: The time
    :return: None
    """

    for old_post in RedditGroupPost.select(RedditGroupPost.short_link):
        GroupChatRedditPost.create(
            group_chat=group_chat,
            short_link=old_post.short_link,
            source=int(RedditPostSource.SEEN),
            sent_date=now,
        )


def _create_default_subreddits(settings: GroupChatReddit) -> None:
    """
    Give a chat the subreddits that it starts with
    :param settings: The settings of the chat
    :return: None
    """

    for slot, (name, is_enabled) in enumerate(DEFAULT_SUBREDDITS):
        GroupChatRedditSubreddit.create(
            reddit=settings, slot=slot, name=name, is_enabled=is_enabled
        )


def get_settings_or_none(group_chat: GroupChat) -> GroupChatReddit | None:
    """
    Get the settings of a chat, without making them
    :param group_chat: The chat
    :return: The settings, None if the chat has none
    """

    return GroupChatReddit.get_or_none(GroupChatReddit.group_chat == group_chat)


def get_settings(group_chat: GroupChat, now: datetime.datetime | None = None) -> GroupChatReddit:
    """
    Get the settings of a chat. They are made, with the ones that every chat starts with, the first
    time that they are asked for
    :param group_chat: The chat
    :param now: The time
    :return: The settings
    """

    settings = get_settings_or_none(group_chat)
    if settings is not None:
        return settings

    now = now or utc_now()
    try:
        with db_obj.get_db().atomic():
            settings = GroupChatReddit()
            settings.group_chat = group_chat
            settings.is_enabled = _is_reddit_enabled_by_default(group_chat)
            settings.save()
            _create_default_subreddits(settings)
            if is_main_general_chat(group_chat):
                _remember_old_posts(group_chat, now)

            if settings.is_enabled:
                reschedule(settings, now)
    except IntegrityError:
        # Made by someone else at the same time
        settings = get_settings_or_none(group_chat)
        if settings is None:
            raise

    return settings


def get_main_group_settings(now: datetime.datetime | None = None) -> GroupChatReddit | None:
    """
    Get the settings of the general chat of the main group, which are made if they are not yet from
    what its reddit posts feature said (they are made the first time that they are needed otherwise)
    :param now: The time
    :return: The settings. None if the main group is not set or the bot has never been in it
    """

    main_group_id = Env.MAIN_GROUP_ID.get()
    if not main_group_id:
        return None

    group = Group.get_or_none(Group.tg_group_id == str(int(main_group_id)))
    if group is None:
        return None

    group_chat = GroupChat.get_or_none(
        (GroupChat.group == group) & (GroupChat.tg_topic_id.is_null(True))
    )
    if group_chat is None:
        return None

    return get_settings(group_chat, now)


# -------------------------------------------------------------------------------------------------
# The subreddits of a chat
# -------------------------------------------------------------------------------------------------


def get_subreddits(settings: GroupChatReddit) -> list[GroupChatRedditSubreddit]:
    """
    Get the subreddits of a chat
    :param settings: The settings of the chat
    :return: The subreddits, in the order of their slots
    """

    return list(
        GroupChatRedditSubreddit.select()
        .where(GroupChatRedditSubreddit.reddit == settings)
        .order_by(GroupChatRedditSubreddit.slot)
    )


def get_enabled_subreddit_names(settings: GroupChatReddit) -> list[str]:
    """
    Get the names of the subreddits of a chat that are enabled
    :param settings: The settings of the chat
    :return: The names, in the order of their slots
    """

    return [subreddit.name for subreddit in get_subreddits(settings) if subreddit.is_enabled]


def get_turn_order(
    subreddits: list[GroupChatRedditSubreddit], last_slot: int
) -> list[GroupChatRedditSubreddit]:
    """
    Get the order that the subreddits of a chat are looked at for its next post: the enabled ones, from
    the one after the subreddit of the last post, and around to the first. When there is no post in the
    one that has the turn the next is looked at, and so on until one has a post; the ones that were
    skipped wait for their turn to come again
    :param subreddits: The subreddits of the chat
    :param last_slot: The slot of the subreddit that the last post was from, -1 if there was none
    :return: The enabled subreddits, in the order that they are looked at
    """

    enabled = sorted(
        (subreddit for subreddit in subreddits if subreddit.is_enabled), key=_get_slot
    )
    return [s for s in enabled if s.slot > last_slot] + [s for s in enabled if s.slot <= last_slot]


def _get_slot(subreddit: GroupChatRedditSubreddit) -> int:
    return subreddit.slot


def check_subreddit_change(
    settings: GroupChatReddit, text: str, slot: int | None = None
) -> tuple[SubredditChange, str | None]:
    """
    Check if a subreddit can be added to a chat (no slot), or can take the place of the one of a
    slot, without changing anything
    :param settings: The settings of the chat
    :param text: What was written for its name
    :param slot: The slot of the subreddit that it would replace, None if it would be added
    :return: DONE if it can, otherwise why not, and the name that was written (None if it is not a
    name of a subreddit)
    """

    name = normalize_subreddit_name(text)
    if name is None:
        return SubredditChange.INVALID_NAME, None

    subreddits = get_subreddits(settings)
    if slot is not None and not any(subreddit.slot == slot for subreddit in subreddits):
        return SubredditChange.NOT_FOUND, name

    if any(s.slot != slot and s.name.lower() == name.lower() for s in subreddits):
        return SubredditChange.ALREADY_THERE, name

    if slot is None and len(subreddits) >= MAX_SUBREDDITS:
        return SubredditChange.FULL, name

    return SubredditChange.DONE, name


def add_subreddit(settings: GroupChatReddit, text: str) -> SubredditChange:
    """
    Add a subreddit to a chat, in the first slot that is free. It is enabled
    :param settings: The settings of the chat
    :param text: What was written for its name
    :return: What happened
    """

    change, name = check_subreddit_change(settings, text)
    if change is not SubredditChange.DONE:
        return change

    used_slots = {subreddit.slot for subreddit in get_subreddits(settings)}
    free_slots = sorted(set(range(MAX_SUBREDDITS)) - used_slots)
    if not free_slots:
        return SubredditChange.FULL

    GroupChatRedditSubreddit.create(
        reddit=settings, slot=free_slots[0], name=name, is_enabled=True
    )
    return SubredditChange.DONE


def rename_subreddit(settings: GroupChatReddit, slot: int, text: str) -> SubredditChange:
    """
    Change the subreddit of a slot of a chat (it stays enabled or disabled as it was)
    :param settings: The settings of the chat
    :param slot: The slot
    :param text: What was written for the new name
    :return: What happened
    """

    change, name = check_subreddit_change(settings, text, slot)
    if change is not SubredditChange.DONE:
        return change

    target = GroupChatRedditSubreddit.get(
        (GroupChatRedditSubreddit.reddit == settings) & (GroupChatRedditSubreddit.slot == slot)
    )
    target.name = name
    target.save()
    return SubredditChange.DONE


def remove_subreddit(settings: GroupChatReddit, slot: int) -> bool:
    """
    Remove the subreddit of a slot of a chat
    :param settings: The settings of the chat
    :param slot: The slot
    :return: True if it was there
    """

    return (
        GroupChatRedditSubreddit.delete()
        .where(
            (GroupChatRedditSubreddit.reddit == settings) & (GroupChatRedditSubreddit.slot == slot)
        )
        .execute()
        > 0
    )


def toggle_subreddit(settings: GroupChatReddit, slot: int) -> bool | None:
    """
    Enable the subreddit of a slot of a chat if it is disabled, and disable it if it is enabled
    :param settings: The settings of the chat
    :param slot: The slot
    :return: Whether it is enabled now. None if the slot has no subreddit
    """

    subreddit = GroupChatRedditSubreddit.get_or_none(
        (GroupChatRedditSubreddit.reddit == settings) & (GroupChatRedditSubreddit.slot == slot)
    )
    if subreddit is None:
        return None

    subreddit.is_enabled = not subreddit.is_enabled
    subreddit.save()
    return subreddit.is_enabled


def set_subreddit_enabled(settings: GroupChatReddit, slot: int, enabled: bool) -> bool:
    """
    Enable or disable the subreddit of a slot of a chat
    :param settings: The settings of the chat
    :param slot: The slot
    :param enabled: True to enable it
    :return: True if the slot has a subreddit
    """

    subreddit = GroupChatRedditSubreddit.get_or_none(
        (GroupChatRedditSubreddit.reddit == settings) & (GroupChatRedditSubreddit.slot == slot)
    )
    if subreddit is None:
        return False

    if subreddit.is_enabled != enabled:
        subreddit.is_enabled = enabled
        subreddit.save()

    return True


def reset_subreddits(settings: GroupChatReddit) -> None:
    """
    Give a chat the subreddits that every chat starts with again, and start the turns over
    :param settings: The settings of the chat
    :return: None
    """

    with db_obj.get_db().atomic():
        GroupChatRedditSubreddit.delete().where(
            GroupChatRedditSubreddit.reddit == settings
        ).execute()
        _create_default_subreddits(settings)
        settings.last_subreddit_slot = -1
        settings.save()


# -------------------------------------------------------------------------------------------------
# The schedule of a chat
# -------------------------------------------------------------------------------------------------


def is_schedule_active(settings: GroupChatReddit) -> bool:
    """
    Check if a chat gets a post on a schedule
    :param settings: The settings of the chat
    :return: True if it does: reddit is on, and so is the frequency, and not the new posts, which
    are sent as soon as they are posted
    """

    return settings.is_enabled and settings.frequency_enabled and not settings.instant_enabled


def reschedule(settings: GroupChatReddit, now: datetime.datetime | None = None) -> None:
    """
    Find when the next post of a chat is due from what its settings are now, and save it
    :param settings: The settings of the chat
    :param now: The time
    :return: None
    """

    now = now or utc_now()
    settings.failed_attempts = 0
    if is_schedule_active(settings):
        settings.next_post_date = get_next_post_date(
            now,
            settings.frequency_hours,
            settings.timezone if settings.timezone_enabled else None,
        )
    else:
        settings.next_post_date = None

    settings.save()


def set_reddit_enabled(
    settings: GroupChatReddit, enabled: bool, now: datetime.datetime | None = None
) -> None:
    """
    Turn the reddit posts of a chat on or off. The first post comes at the next time of the schedule,
    and the new posts that are sent as soon as they are posted start from now
    :param settings: The settings of the chat
    :param enabled: True to turn them on
    :param now: The time
    :return: None
    """

    now = now or utc_now()
    settings.is_enabled = enabled
    if settings.instant_enabled:
        settings.instant_since = now

    reschedule(settings, now)


def set_frequency_enabled(
    settings: GroupChatReddit, enabled: bool, now: datetime.datetime | None = None
) -> bool:
    """
    Turn the frequency of a chat on or off (without it there are no posts on a schedule)
    :param settings: The settings of the chat
    :param enabled: True to turn it on
    :param now: The time
    :return: False if it was not changed: it is off while the new posts are on, and does not change
    """

    if settings.instant_enabled:
        return False

    settings.frequency_enabled = enabled
    reschedule(settings, now)
    return True


def set_frequency_hours(
    settings: GroupChatReddit, hours: int, now: datetime.datetime | None = None
) -> bool:
    """
    Change how often a chat gets a post
    :param settings: The settings of the chat
    :param hours: How many hours (one of FREQUENCY_HOURS_VALUES)
    :param now: The time
    :return: False if it was not changed: the number is not one of the values, or the new posts
    are on
    """

    if settings.instant_enabled or hours not in FREQUENCY_HOURS_VALUES:
        return False

    settings.frequency_hours = hours
    reschedule(settings, now)
    return True


def set_timezone_enabled(
    settings: GroupChatReddit, enabled: bool, now: datetime.datetime | None = None
) -> bool:
    """
    Turn the timezone of a chat on or off (without it the posts are not at whole hours: one comes
    every so many hours after the last)
    :param settings: The settings of the chat
    :param enabled: True to turn it on
    :param now: The time
    :return: False if it was not changed: it is off while the new posts are on, and does not change
    """

    if settings.instant_enabled:
        return False

    settings.timezone_enabled = enabled
    reschedule(settings, now)
    return True


def set_timezone(
    settings: GroupChatReddit, timezone_name: str, now: datetime.datetime | None = None
) -> bool:
    """
    Change the timezone of a chat
    :param settings: The settings of the chat
    :param timezone_name: The name of the timezone (Asia/Kolkata)
    :param now: The time
    :return: False if it was not changed: the name is not a timezone
    """

    if not is_valid_timezone(timezone_name):
        return False

    settings.timezone = timezone_name
    reschedule(settings, now)
    return True


def set_instant_enabled(
    settings: GroupChatReddit, enabled: bool, now: datetime.datetime | None = None
) -> None:
    """
    Turn the posts that are sent as soon as they are posted on or off. While they are on the frequency
    and the timezone are off: turning them on turns off the ones of the two that are on, and turning
    them off turns on the ones that it turned off (and not the ones that were off before)
    :param settings: The settings of the chat
    :param enabled: True to turn them on
    :param now: The time
    :return: None
    """

    now = now or utc_now()
    if enabled == settings.instant_enabled:
        return

    if enabled:
        settings.frequency_auto_disabled = settings.frequency_enabled
        settings.timezone_auto_disabled = settings.timezone_enabled
        settings.frequency_enabled = False
        settings.timezone_enabled = False
        settings.instant_enabled = True
        settings.instant_since = now
    else:
        if settings.frequency_auto_disabled:
            settings.frequency_enabled = True
        if settings.timezone_auto_disabled:
            settings.timezone_enabled = True
        settings.frequency_auto_disabled = False
        settings.timezone_auto_disabled = False
        settings.instant_enabled = False
        settings.instant_since = None

    reschedule(settings, now)


def schedule_after_post(
    settings: GroupChatReddit, now: datetime.datetime, should_try_again: bool
) -> None:
    """
    Set when the next post of a chat is due after the one of the schedule was looked for
    :param settings: The settings of the chat
    :param now: The time
    :param should_try_again: True if it was not sent for a reason that goes away by itself: it is tried
    again in a few minutes, up to MAX_FAILED_ATTEMPTS times in a row
    :return: None
    """

    if should_try_again and settings.failed_attempts + 1 < MAX_FAILED_ATTEMPTS:
        settings.failed_attempts += 1
        settings.next_post_date = now + datetime.timedelta(minutes=RETRY_MINUTES)
        settings.save()
        return

    reschedule(settings, now)


# -------------------------------------------------------------------------------------------------
# What the bot waits for in a chat
# -------------------------------------------------------------------------------------------------


def set_pending(
    settings: GroupChatReddit,
    action: str,
    message_id: int,
    slot: int | None = None,
    now: datetime.datetime | None = None,
) -> None:
    """
    Say that the bot waits for the answer to a message that it sent
    :param settings: The settings of the chat
    :param action: What is asked (PENDING_*)
    :param message_id: The message that asks, which the answer is a reply to
    :param slot: The slot of the subreddit that is changed, if it is that
    :param now: The time
    :return: None
    """

    settings.pending_action = action
    settings.pending_message_id = message_id
    settings.pending_slot = slot
    settings.pending_date = now or utc_now()
    settings.save()


def clear_pending(settings: GroupChatReddit) -> None:
    """
    Say that the bot is not waiting for an answer
    :param settings: The settings of the chat
    :return: None
    """

    if settings.pending_action is None and settings.pending_message_id is None:
        return

    settings.pending_action = None
    settings.pending_message_id = None
    settings.pending_slot = None
    settings.pending_date = None
    settings.save()


def get_pending_action(
    settings: GroupChatReddit | None, now: datetime.datetime | None = None
) -> str | None:
    """
    Get what the bot waits for in a chat. What it has waited for too long is forgotten
    :param settings: The settings of the chat (None if it has none)
    :param now: The time
    :return: PENDING_*, None if it is not waiting for anything
    """

    if settings is None or settings.pending_action is None:
        return None

    now = now or utc_now()
    if (
        settings.pending_date is None
        or settings.pending_date + datetime.timedelta(minutes=PENDING_MINUTES) < now
    ):
        clear_pending(settings)
        return None

    return settings.pending_action


# -------------------------------------------------------------------------------------------------
# The posts that a chat remembers
# -------------------------------------------------------------------------------------------------


def get_remembered_links(group_chat: GroupChat) -> set[str]:
    """
    Get the posts that a chat remembers: the ones that were sent to it, and the ones that were given up
    on
    :param group_chat: The chat
    :return: The links of the posts
    """

    return {
        post.short_link
        for post in GroupChatRedditPost.select(GroupChatRedditPost.short_link).where(
            GroupChatRedditPost.group_chat == group_chat
        )
    }


def remember_post(
    group_chat: GroupChat,
    short_link: str,
    message_id: int | None,
    source: RedditPostSource,
    subreddit_name: str | None,
    now: datetime.datetime | None = None,
    prune: bool = True,
) -> GroupChatRedditPost | None:
    """
    Remember a post that was sent to a chat (or that was given up on, which has no message). A post
    that the chat remembers already is updated: the one that someone asks for again is sent again
    :param group_chat: The chat
    :param short_link: The link of the post
    :param message_id: The message that has it, None if it was not sent
    :param source: How the post got to the chat
    :param subreddit_name: The subreddit of the post, if it is known
    :param now: The time that it was sent
    :param prune: True to forget the posts that are too old to matter
    :return: The post that is remembered, None if it could not be saved (what is logged: it must not
    stop what the bot is doing)
    """

    now = now or utc_now()
    try:
        post = GroupChatRedditPost.get_or_none(
            (GroupChatRedditPost.group_chat == group_chat)
            & (GroupChatRedditPost.short_link == short_link)
        )
        if post is None:
            post = GroupChatRedditPost()
            post.group_chat = group_chat
            post.short_link = short_link
        elif message_id is None and post.message_id is not None and not post.is_deleted:
            # A post that was sent and is given up on afterwards (a link that can't be sent again)
            # keeps its message: the chat has to be able to delete it
            return post

        post.subreddit = subreddit_name
        post.message_id = message_id
        post.source = int(source)
        post.sent_date = now
        post.is_deleted = False
        # A post that is sent again is a new message: what an admin kept was the one before
        post.is_kept = False
        post.keep_until = None

        try:
            post.save()
        except IntegrityError:
            # Remembered by someone else at the same time: this is what is left
            post = GroupChatRedditPost.get(
                (GroupChatRedditPost.group_chat == group_chat)
                & (GroupChatRedditPost.short_link == short_link)
            )
            post.subreddit = subreddit_name
            post.message_id = message_id
            post.source = int(source)
            post.sent_date = now
            post.is_deleted = False
            post.is_kept = False
            post.keep_until = None
            post.save()
    except Exception as e:
        logging.error(f"Error saving reddit post {short_link} of a chat: {e}")
        return None

    if prune:
        forget_old_posts(group_chat, now)

    return post


def forget_old_posts(group_chat: GroupChat, now: datetime.datetime | None = None) -> None:
    """
    Forget the posts that a chat remembers that are not among the last REMEMBERED_POSTS, unless they
    can still be deleted and are not older than KEEP_DELETABLE_POSTS_DAYS. The posts that an admin
    kept (see keep_post) are not forgotten while their message is there: one that has a time must
    still be found when the time is up
    :param group_chat: The chat
    :param now: The time
    :return: None
    """

    now = now or utc_now()
    try:
        # The oldest of the posts that are kept: the last of the newest ones
        last_kept = list(
            GroupChatRedditPost.select(GroupChatRedditPost.id)
            .where(GroupChatRedditPost.group_chat == group_chat)
            .order_by(GroupChatRedditPost.id.desc())
            .offset(REMEMBERED_POSTS - 1)
            .limit(1)
        )
        if not last_kept:
            return

        oldest_kept = last_kept[0]
        (
            GroupChatRedditPost.delete()
            .where(
                (GroupChatRedditPost.group_chat == group_chat)
                & (GroupChatRedditPost.id < oldest_kept.id)
                & (
                    (GroupChatRedditPost.is_deleted == True)
                    | (GroupChatRedditPost.message_id.is_null(True))
                    | (
                        GroupChatRedditPost.sent_date
                        < now - datetime.timedelta(days=KEEP_DELETABLE_POSTS_DAYS)
                    )
                )
                # (written out: with is_kept empty, NOT (is_kept AND ...) would not be true)
                & (
                    (GroupChatRedditPost.is_kept.is_null(True))
                    | (GroupChatRedditPost.is_kept == False)
                    | (GroupChatRedditPost.is_deleted == True)
                )
            )
            .execute()
        )
    except Exception as e:
        logging.error(f"Error forgetting the old reddit posts of a chat: {e}")


# -------------------------------------------------------------------------------------------------
# The posts that are deleted
# -------------------------------------------------------------------------------------------------


def set_auto_delete_minutes(settings: GroupChatReddit, minutes: int) -> bool:
    """
    Pick after how long the posts that were sent to a chat are deleted. It turns the auto delete
    on, if it was off
    :param settings: The settings of the chat
    :param minutes: How many minutes (one of AUTO_DELETE_MINUTES_VALUES)
    :return: False if it was not changed: the number is not one of the values
    """

    if minutes not in AUTO_DELETE_MINUTES_VALUES:
        return False

    settings.auto_delete_minutes = minutes
    settings.save()
    return True


def set_auto_delete_enabled(settings: GroupChatReddit, enabled: bool) -> None:
    """
    Turn the auto delete of a chat on or off with its switch. Turning it off keeps its time, and
    turning it on brings that time back. If there is none (or it is not one of the times that can
    be picked any more, like the 2 hours that a chat could pick before) it is turned on with
    DEFAULT_AUTO_DELETE_MINUTES
    :param settings: The settings of the chat
    :param enabled: True to turn it on
    :return: None
    """

    if enabled:
        if settings.auto_delete_minutes is not None:
            return

        last_minutes = settings.auto_delete_last_minutes
        settings.auto_delete_minutes = (
            last_minutes
            if last_minutes in AUTO_DELETE_MINUTES_VALUES
            else DEFAULT_AUTO_DELETE_MINUTES
        )
    else:
        if settings.auto_delete_minutes is None:
            return

        settings.auto_delete_last_minutes = settings.auto_delete_minutes
        settings.auto_delete_minutes = None

    settings.save()


def select_posts_to_delete(
    posts: list[GroupChatRedditPost],
    now: datetime.datetime,
    auto_delete_minutes: int | None,
    capacity: int | None,
    delete_previous: bool,
) -> list[GroupChatRedditPost]:
    """
    Choose which of the posts that were sent to a chat are deleted
    :param posts: The posts of the chat. The ones that have no message, or whose message was
    deleted, are not looked at, and neither are the ones that an admin kept (see keep_post): they are
    not deleted by any of the three, and they are not counted among the latest posts either
    :param now: The time
    :param auto_delete_minutes: The posts that are this old (sent this many minutes ago, or before) are
    deleted. None for no limit
    :param capacity: Only this many posts are kept, the latest ones: the others are deleted. None for no
    limit
    :param delete_previous: True to keep only the latest of the posts that the bot chose (the ones of
    the schedule and the new ones): the one before it is deleted when a new one is sent. The posts that
    people asked for with a link are not touched by it
    :return: The posts to delete, the oldest first
    """

    live = sorted(
        (
            post
            for post in posts
            if post.message_id is not None and not post.is_deleted and not post.is_kept
        ),
        key=_get_post_order,
        reverse=True,
    )
    selected: dict[int, GroupChatRedditPost] = {}

    if auto_delete_minutes:
        age = datetime.timedelta(minutes=min(auto_delete_minutes, MAX_AUTO_DELETE_MINUTES))
        for post in live:
            if post.sent_date + age <= now:
                selected[post.id] = post

    if capacity:
        for post in live[capacity:]:
            selected[post.id] = post

    if delete_previous:
        chosen_by_the_bot = [
            post for post in live if RedditPostSource(post.source).is_chosen_by_the_bot()
        ]
        for post in chosen_by_the_bot[1:]:
            selected[post.id] = post

    return sorted(selected.values(), key=_get_post_order)


def _get_post_order(post: GroupChatRedditPost) -> tuple[datetime.datetime, int]:
    return post.sent_date, post.id


def get_posts_to_delete(
    settings: GroupChatReddit, now: datetime.datetime | None = None
) -> list[GroupChatRedditPost]:
    """
    Get the posts of a chat that its settings say are to be deleted
    :param settings: The settings of the chat
    :param now: The time
    :return: The posts, the oldest first
    """

    if (
        settings.auto_delete_minutes is None
        and settings.capacity is None
        and not settings.delete_previous
    ):
        return []

    posts = list(
        GroupChatRedditPost.select().where(
            (GroupChatRedditPost.group_chat == settings.group_chat_id)
            & (GroupChatRedditPost.is_deleted == False)
            & (GroupChatRedditPost.message_id.is_null(False))
        )
    )
    return select_posts_to_delete(
        posts,
        now or utc_now(),
        settings.auto_delete_minutes,
        settings.capacity,
        settings.delete_previous,
    )


def mark_post_deleted(post: GroupChatRedditPost) -> None:
    """
    Say that the message of a post is gone (the post is still remembered)
    :param post: The post
    :return: None
    """

    post.is_deleted = True
    post.save()


def get_settings_that_delete_posts() -> list[GroupChatReddit]:
    """
    Get the settings of the chats that delete the posts that were sent to them (whether their reddit
    posts are on or not: what was sent is deleted all the same)
    :return: The settings, with their chat and group
    """

    return list(
        GroupChatReddit.select(GroupChatReddit, GroupChat, Group)
        .join(GroupChat)
        .join(Group)
        .where(
            (
                GroupChatReddit.auto_delete_minutes.is_null(False)
                | GroupChatReddit.capacity.is_null(False)
                | (GroupChatReddit.delete_previous == True)
            )
            & (GroupChat.is_active == True)
            & (Group.is_active == True)
        )
    )


# -------------------------------------------------------------------------------------------------
# The posts that an admin keeps
# -------------------------------------------------------------------------------------------------


class KeepTimeError(Enum):
    """Why the time that an admin wrote after /keep is refused"""

    INVALID = 1  # Not a whole number and m, h or d (or a zero)
    TOO_LONG = 2  # More than MAX_KEEP_DAYS


# The time of /keep: a whole number and a unit, minutes (m), hours (h) or days (d), short or long, in
# capitals or not, with or without a space between them. The digits of any script are numbers (an
# admin that writes in Persian can write them in Persian)
_KEEP_TIME_PATTERN = re.compile(
    r"(\d{1,9})\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)", re.IGNORECASE
)
_KEEP_UNITS = {
    "m": datetime.timedelta(minutes=1),
    "h": datetime.timedelta(hours=1),
    "d": datetime.timedelta(days=1),
}


def parse_keep_time(text: str | None) -> datetime.timedelta | KeepTimeError:
    """
    Read the time that an admin wrote after /keep: 30m, 1h, 3d (a unit is needed: 30 alone could be
    anything, and a post that is deleted by mistake is not coming back)
    :param text: What was written after the command
    :return: How long, or what is wrong with it
    """

    match = _KEEP_TIME_PATTERN.fullmatch((text or "").strip())
    if match is None:
        return KeepTimeError.INVALID

    amount = int(match.group(1))
    if amount == 0:
        return KeepTimeError.INVALID

    duration = _KEEP_UNITS[match.group(2)[0].lower()] * amount
    if duration > datetime.timedelta(days=MAX_KEEP_DAYS):
        return KeepTimeError.TOO_LONG

    return duration


def get_post_by_message_id(group_chat: GroupChat, message_id: int) -> GroupChatRedditPost | None:
    """
    Get the post that a message of a chat is: what an admin replies to with /keep
    :param group_chat: The chat
    :param message_id: The id of the message
    :return: The post. None if the message is not a reddit post that the bot sent to the chat, or if it
    is gone
    """

    return GroupChatRedditPost.get_or_none(
        (GroupChatRedditPost.group_chat == group_chat)
        & (GroupChatRedditPost.message_id == message_id)
        & (GroupChatRedditPost.is_deleted == False)
    )


def keep_post(
    post: GroupChatRedditPost,
    duration: datetime.timedelta | None,
    now: datetime.datetime | None = None,
) -> datetime.datetime | None:
    """
    Keep a post, which is what an admin asks for with /keep in reply to it. The auto delete, the keep
    latest and the delete previous leave it alone. Without a time they leave it alone for good (and so
    does the bot); with one it is deleted when the time is up, not before and not later, whatever the chat
    deletes. A post that was kept already gets the new time (or none) instead of the one it had
    :param post: The post
    :param duration: For how long, None for good
    :param now: The time
    :return: When the post is deleted, None if it is kept for good
    """

    now = (now or utc_now()).replace(microsecond=0)
    post.is_kept = True
    post.keep_until = None if duration is None else now + duration
    post.save()
    return post.keep_until


def get_kept_posts_due_by(
    limit: datetime.datetime, max_posts: int = MAX_KEEP_ENDS_PER_LOOK
) -> list[GroupChatRedditPost]:
    """
    Get the kept posts that have a time, and whose time is this one or before it: the ones to be deleted
    now, and the ones that will be in a moment. Only the posts of the chats that the bot is in (it can't
    delete in the others)
    :param limit: The time
    :param max_posts: How many posts at most
    :return: The posts, with their chat and group, the first to be deleted first
    """

    return list(
        GroupChatRedditPost.select(GroupChatRedditPost, GroupChat, Group)
        .join(GroupChat)
        .join(Group)
        .where(
            (GroupChatRedditPost.is_kept == True)
            & (GroupChatRedditPost.keep_until.is_null(False))
            & (GroupChatRedditPost.keep_until <= limit)
            & (GroupChatRedditPost.is_deleted == False)
            & (GroupChatRedditPost.message_id.is_null(False))
            & (GroupChat.is_active == True)
            & (Group.is_active == True)
        )
        .order_by(GroupChatRedditPost.keep_until, GroupChatRedditPost.id)
        .limit(max_posts)
    )


def get_post_by_id(post_id: int) -> GroupChatRedditPost | None:
    """
    Get a post as it is now, with its chat and group: what it says may have changed since it was found
    (an admin gave it another time, or kept it for good)
    :param post_id: The id of the post
    :return: The post, None if it is gone
    """

    return (
        GroupChatRedditPost.select(GroupChatRedditPost, GroupChat, Group)
        .join(GroupChat)
        .join(Group)
        .where(GroupChatRedditPost.id == post_id)
        .get_or_none()
    )


# -------------------------------------------------------------------------------------------------
# What is due
# -------------------------------------------------------------------------------------------------


def _get_due_query(now: datetime.datetime):
    return (
        GroupChatReddit.select(GroupChatReddit, GroupChat, Group)
        .join(GroupChat)
        .join(Group)
        .where(
            (GroupChatReddit.is_enabled == True)
            & (GroupChatReddit.frequency_enabled == True)
            & (GroupChatReddit.instant_enabled == False)
            & (GroupChatReddit.next_post_date.is_null(False))
            & (GroupChatReddit.next_post_date <= now)
            & (GroupChat.is_active == True)
            & (Group.is_active == True)
        )
    )


def get_due_settings(
    now: datetime.datetime, excluded_ids: set[int] | None = None, limit: int = 20
) -> list[GroupChatReddit]:
    """
    Get the chats whose post of the schedule is due
    :param now: The time
    :param excluded_ids: The ids of the settings that are not wanted (the ones that were done)
    :param limit: How many chats at most
    :return: The settings, with their chat and group, the ones that have waited the longest first
    """

    query = _get_due_query(now).order_by(GroupChatReddit.next_post_date).limit(limit)
    if excluded_ids:
        query = query.where(GroupChatReddit.id.not_in(list(excluded_ids)))

    return list(query)


def get_settings_by_id(settings_id: int) -> GroupChatReddit | None:
    """
    Get the settings of a chat as they are now, with its chat and group
    :param settings_id: The id of the settings
    :return: The settings, None if they are gone
    """

    return (
        GroupChatReddit.select(GroupChatReddit, GroupChat, Group)
        .join(GroupChat)
        .join(Group)
        .where(GroupChatReddit.id == settings_id)
        .get_or_none()
    )


def get_settings_if_due(settings_id: int, now: datetime.datetime) -> GroupChatReddit | None:
    """
    Get the settings of a chat if its post of the schedule is still due: what the chat has set may have
    changed since it was found due (a run does the chats a few at a time, and each can take long)
    :param settings_id: The id of the settings
    :param now: The time
    :return: The settings, with their chat and group. None if the chat is not due any more
    """

    return _get_due_query(now).where(GroupChatReddit.id == settings_id).get_or_none()


def schedule_unscheduled(now: datetime.datetime | None = None) -> int:
    """
    Find the next post of the chats that are due a post on a schedule and have no time for it (it
    can't be left empty: the chat would never get a post)
    :param now: The time
    :return: How many chats were scheduled
    """

    now = now or utc_now()
    unscheduled = list(
        GroupChatReddit.select().where(
            (GroupChatReddit.is_enabled == True)
            & (GroupChatReddit.frequency_enabled == True)
            & (GroupChatReddit.instant_enabled == False)
            & (GroupChatReddit.next_post_date.is_null(True))
        )
    )
    for settings in unscheduled:
        reschedule(settings, now)

    return len(unscheduled)


def get_instant_settings() -> list[GroupChatReddit]:
    """
    Get the chats that get the posts as soon as they are posted
    :return: The settings, with their chat and group
    """

    return list(
        GroupChatReddit.select(GroupChatReddit, GroupChat, Group)
        .join(GroupChat)
        .join(Group)
        .where(
            (GroupChatReddit.is_enabled == True)
            & (GroupChatReddit.instant_enabled == True)
            & (GroupChat.is_active == True)
            & (Group.is_active == True)
        )
    )


def select_new_posts(
    posts: list[NewPost],
    since: datetime.datetime,
    now: datetime.datetime,
    remembered_links: set[str],
    limit: int = INSTANT_MAX_POSTS_PER_LOOK,
) -> list[NewPost]:
    """
    Choose which of the latest posts of a subreddit are sent as soon as they are posted
    :param posts: The latest posts of the subreddit
    :param since: The time that the chat started to get them: older posts are not sent
    :param now: The time
    :param remembered_links: The posts that the chat remembers
    :param limit: How many at most
    :return: The posts, the oldest first. Not the ones that were posted before the chat started to get
    them, that are too new (INSTANT_MIN_AGE_SECONDS) or too old (INSTANT_MAX_AGE_SECONDS), or that the
    chat remembers
    """

    since_timestamp = since.replace(tzinfo=datetime.timezone.utc).timestamp()
    now_timestamp = now.replace(tzinfo=datetime.timezone.utc).timestamp()

    chosen = [
        post
        for post in posts
        if post.created_utc > since_timestamp
        and INSTANT_MIN_AGE_SECONDS <= now_timestamp - post.created_utc <= INSTANT_MAX_AGE_SECONDS
        and post.short_link not in remembered_links
    ]
    chosen.sort(key=_get_created)
    return chosen[:limit]


def _get_created(post: NewPost) -> float:
    return post.created_utc
