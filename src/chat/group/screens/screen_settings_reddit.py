"""
The Reddit settings of a group chat (/settings -> Reddit): the main screen, and the screens that open
from it (subreddits, links, frequency, time zone, auto delete and capacity).

The buttons of the screens carry their data in these keys of the callback data (every screen reads
only the keys it needs: the Back button copies the keys of the button that was pressed to the screen
it goes back to, so they must not make that screen change anything)
"""

import asyncio
import datetime
import logging
from enum import StrEnum
from zoneinfo import ZoneInfo

from geopy.exc import GeopyError

from src.tg_compat import Update
from src.tg_compat.ext import ContextTypes

import resources.phrases as phrases
from src.model.GroupChat import GroupChat
from src.model.GroupChatReddit import GroupChatReddit, DEFAULT_TIMEZONE
from src.model.GroupChatRedditSubreddit import GroupChatRedditSubreddit
from src.model.User import User
from src.model.enums.BotAdminRight import BotAdminRight
from src.model.enums.ButtonStyle import ButtonStyle
from src.model.enums.Emoji import Emoji
from src.model.enums.MessageSource import MessageSource
from src.model.enums.ReservedKeyboardKeys import ReservedKeyboardKeys
from src.model.enums.Screen import Screen
from src.model.pojo.Keyboard import Keyboard
from src.service import reddit_group_service, reddit_service
from src.service.date_service import get_timezone_from_location, get_utc_offset
from src.service.group_service import get_bot_delete_right
from src.service.message_service import (
    delete_message,
    escape_valid_markdown_chars,
    full_message_send,
    message_is_reply,
)
from src.service.reddit_group_service import SubredditChange, SubredditCheck


class RedditKeys(StrEnum):
    """
    The keys of the buttons of the Reddit settings screens
    """

    OPTION = "a"  # What a button of the main screen or of the links screen changes
    VALUE = "b"  # The value that a button of a list picks
    SLOT = "c"  # The slot of a subreddit
    ACTION = "d"  # What a button of the subreddits screen or of the time zone screen does
    EDIT_MODE = "m"  # The subreddits screen is showing the buttons that edit the list


class RedditOption(StrEnum):
    """
    What a button of the main, links, frequency, time zone and auto delete screens changes
    """

    # Main screen
    SWITCH = "on"
    INSTANT = "inst"
    DELETE_PREVIOUS = "prev"
    # Links screen
    LINKS = "ln"
    LINKS_WHO = "who"
    LINKS_SOURCE = "src"
    LINKS_DELETE = "dl"
    # Frequency, time zone and auto delete screens
    FREQUENCY = "fq"
    TIMEZONE = "tz"
    AUTO_DELETE = "ad"


class RedditAction(StrEnum):
    """
    What a button of the subreddits screen or of the time zone screen does
    """

    ADD = "add"
    EDIT = "edit"
    DONE = "done"
    RENAME = "ren"
    REMOVE = "rm"
    DEFAULTS = "def"
    CANCEL = "cnl"
    CHANGE = "chg"


# The values of the list that can be turned off (Off is None)
CAPACITY_VALUES = [None, *reddit_group_service.CAPACITY_VALUES]

LIST_ROW_SIZE = 4
TIME_FORMAT = "%Y-%m-%d %H:%M"

# The screens that open from the main one go back to it
_MAIN = Screen.GRP_SETTINGS_REDDIT


async def manage(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    inbound_keyboard: Keyboard,
    group_chat: GroupChat,
    screen: Screen,
) -> None:
    """
    Manage the Reddit settings screens
    :param update: The update object
    :param context: The context object
    :param inbound_keyboard: The inbound keyboard
    :param group_chat: The group chat
    :param screen: The screen
    :return: None
    """

    settings = reddit_group_service.get_settings(group_chat)
    match screen:
        case Screen.GRP_SETTINGS_REDDIT:
            await manage_main(update, context, inbound_keyboard, group_chat, settings)
        case Screen.GRP_SETTINGS_REDDIT_SUBREDDITS:
            await manage_subreddits(update, context, inbound_keyboard, group_chat, settings)
        case Screen.GRP_SETTINGS_REDDIT_LINKS:
            await manage_links(update, context, inbound_keyboard, group_chat, settings)
        case Screen.GRP_SETTINGS_REDDIT_FREQUENCY:
            await manage_frequency(update, context, inbound_keyboard, group_chat, settings)
        case Screen.GRP_SETTINGS_REDDIT_TIMEZONE:
            await manage_timezone(update, context, inbound_keyboard, group_chat, settings)
        case Screen.GRP_SETTINGS_REDDIT_AUTO_DELETE:
            await manage_auto_delete(update, context, inbound_keyboard, group_chat, settings)
        case Screen.GRP_SETTINGS_REDDIT_CAPACITY:
            await manage_capacity(update, context, inbound_keyboard, group_chat, settings)


# -------------------------------------------------------------------------------------------------
# Main screen
# -------------------------------------------------------------------------------------------------


async def manage_main(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    inbound_keyboard: Keyboard,
    group_chat: GroupChat,
    settings: GroupChatReddit,
) -> None:
    """
    Manage the main screen: the switches of Reddit, of the instant posts and of the deletion of the
    previous post, and the buttons that open the other screens
    """

    reddit_group_service.clear_pending(settings)

    info = _get_info(inbound_keyboard)
    # A switch has both keys. The Back button of the other screens brings the option of the button
    # that was pressed there, but never the toggle
    if ReservedKeyboardKeys.TOGGLE in info and RedditKeys.OPTION in info:
        value = bool(info[ReservedKeyboardKeys.TOGGLE])
        match info[RedditKeys.OPTION]:
            case RedditOption.SWITCH:
                reddit_group_service.set_reddit_enabled(settings, value)
            case RedditOption.INSTANT:
                reddit_group_service.set_instant_enabled(settings, value)
            case RedditOption.DELETE_PREVIOUS:
                settings.delete_previous = value
                settings.save()

    subreddits = reddit_group_service.get_subreddits(settings)
    await _show(
        update,
        context,
        inbound_keyboard,
        get_main_text(settings, subreddits),
        get_main_keyboard(settings, subreddits),
    )


def get_main_text(
    settings: GroupChatReddit,
    subreddits: list[GroupChatRedditSubreddit],
    now: datetime.datetime | None = None,
) -> str:
    """
    Get the text of the main screen
    :param settings: The settings of the chat
    :param subreddits: The subreddits of the chat
    :param now: The time
    :return: The text
    """

    enabled_names = [subreddit.name for subreddit in subreddits if subreddit.is_enabled]
    lines = [
        phrases.GRP_TXT_SETTINGS_REDDIT_STATUS.format(_get_on_off_text(settings.is_enabled)),
        phrases.GRP_TXT_SETTINGS_REDDIT_SUBREDDITS.format(
            escape_valid_markdown_chars(", ".join(f"r/{name}" for name in enabled_names))
            if enabled_names
            else phrases.GRP_REDDIT_NONE
        ),
    ]

    if settings.instant_enabled:
        lines.append(phrases.GRP_TXT_SETTINGS_REDDIT_POSTS_INSTANT)
    elif not settings.frequency_enabled:
        lines.append(phrases.GRP_TXT_SETTINGS_REDDIT_POSTS_NONE)
    elif settings.timezone_enabled:
        lines.append(
            phrases.GRP_TXT_SETTINGS_REDDIT_POSTS_EVERY.format(
                get_hours_text(settings.frequency_hours),
                escape_valid_markdown_chars(_get_valid_timezone(settings)),
            )
        )
    else:
        lines.append(
            phrases.GRP_TXT_SETTINGS_REDDIT_POSTS_EVERY_NO_TIMEZONE.format(
                get_hours_text(settings.frequency_hours)
            )
        )

    next_post_time = _get_next_post_time(settings)
    if next_post_time is not None:
        lines.append(phrases.GRP_TXT_SETTINGS_REDDIT_NEXT_POST.format(next_post_time))

    lines.append(phrases.GRP_TXT_SETTINGS_REDDIT_LINKS.format(_get_links_summary(settings)))

    if settings.is_enabled and not enabled_names:
        lines.append(phrases.GRP_TXT_SETTINGS_REDDIT_NO_SUBREDDITS)

    return phrases.GRP_TXT_SETTINGS_REDDIT.format("\n".join(lines))


def get_main_keyboard(
    settings: GroupChatReddit, subreddits: list[GroupChatRedditSubreddit]
) -> list[list[Keyboard]]:
    """
    Get the keyboard of the main screen. The ones that turn something on or off are green when it
    is on and red when it is off, the ones that open a screen are too if what they open is on or off
    :param settings: The settings of the chat
    :param subreddits: The subreddits of the chat
    :return: The keyboard
    """

    enabled_count = sum(1 for subreddit in subreddits if subreddit.is_enabled)
    return [
        [
            _get_toggle_button(
                phrases.GRP_KEY_REDDIT_SWITCH,
                settings.is_enabled,
                {RedditKeys.OPTION: RedditOption.SWITCH},
                _MAIN,
            )
        ],
        [
            # The list is not on or off: some of its subreddits are
            Keyboard(
                phrases.GRP_KEY_REDDIT_SUBREDDITS.format(enabled_count, len(subreddits)),
                screen=Screen.GRP_SETTINGS_REDDIT_SUBREDDITS,
                previous_screen_list=[_MAIN],
                style=ButtonStyle.NONE,
            ),
            _get_opener_button(
                phrases.GRP_KEY_REDDIT_LINKS,
                settings.links_enabled,
                Screen.GRP_SETTINGS_REDDIT_LINKS,
            ),
        ],
        [
            _get_opener_button(
                phrases.GRP_KEY_REDDIT_FREQUENCY.format(get_hours_text(settings.frequency_hours)),
                settings.frequency_enabled,
                Screen.GRP_SETTINGS_REDDIT_FREQUENCY,
            ),
            _get_opener_button(
                phrases.GRP_KEY_REDDIT_TIMEZONE,
                settings.timezone_enabled,
                Screen.GRP_SETTINGS_REDDIT_TIMEZONE,
            ),
        ],
        [
            _get_toggle_button(
                phrases.GRP_KEY_REDDIT_INSTANT,
                settings.instant_enabled,
                {RedditKeys.OPTION: RedditOption.INSTANT},
                _MAIN,
            ),
            _get_toggle_button(
                phrases.GRP_KEY_REDDIT_DELETE_PREVIOUS,
                settings.delete_previous,
                {RedditKeys.OPTION: RedditOption.DELETE_PREVIOUS},
                _MAIN,
            ),
        ],
        [
            _get_opener_button(
                phrases.GRP_KEY_REDDIT_AUTO_DELETE.format(
                    _get_minutes_or_off_text(settings.auto_delete_minutes)
                ),
                settings.auto_delete_minutes is not None,
                Screen.GRP_SETTINGS_REDDIT_AUTO_DELETE,
            ),
            _get_opener_button(
                phrases.GRP_KEY_REDDIT_CAPACITY.format(
                    phrases.GRP_REDDIT_OFF if settings.capacity is None else settings.capacity
                ),
                settings.capacity is not None,
                Screen.GRP_SETTINGS_REDDIT_CAPACITY,
            ),
        ],
    ]


# -------------------------------------------------------------------------------------------------
# Subreddits
# -------------------------------------------------------------------------------------------------


async def manage_subreddits(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    inbound_keyboard: Keyboard,
    group_chat: GroupChat,
    settings: GroupChatReddit,
) -> None:
    """
    Manage the subreddits screen: the list of them, which are on or off, and the buttons that add,
    change and remove them. The name of the one that is added or changed is asked for in a reply to
    the message (see manage_pending_reply)
    """

    reddit_group_service.clear_pending(settings)

    info = _get_info(inbound_keyboard)
    action = info.get(RedditKeys.ACTION)
    slot = _get_int(info.get(RedditKeys.SLOT))
    edit_mode = bool(info.get(RedditKeys.EDIT_MODE))

    if action is None:
        if slot is not None and ReservedKeyboardKeys.TOGGLE in info:
            reddit_group_service.set_subreddit_enabled(
                settings, slot, bool(info[ReservedKeyboardKeys.TOGGLE])
            )
    elif action == RedditAction.EDIT:
        edit_mode = True
    elif action == RedditAction.DONE:
        edit_mode = False
    elif action == RedditAction.REMOVE and slot is not None:
        reddit_group_service.remove_subreddit(settings, slot)
    elif action == RedditAction.DEFAULTS:
        reddit_group_service.reset_subreddits(settings)
        edit_mode = False
    elif action in (RedditAction.ADD, RedditAction.RENAME):
        subreddits = reddit_group_service.get_subreddits(settings)
        if action == RedditAction.ADD and len(subreddits) < reddit_group_service.MAX_SUBREDDITS:
            reddit_group_service.set_pending(
                settings,
                reddit_group_service.PENDING_ADD_SUBREDDIT,
                update.effective_message.message_id,
            )
            await _show_subreddit_prompt(update, context, inbound_keyboard, settings)
            return
        if action == RedditAction.RENAME and any(s.slot == slot for s in subreddits):
            reddit_group_service.set_pending(
                settings,
                reddit_group_service.PENDING_EDIT_SUBREDDIT,
                update.effective_message.message_id,
                slot=slot,
            )
            await _show_subreddit_prompt(update, context, inbound_keyboard, settings)
            return

    subreddits = reddit_group_service.get_subreddits(settings)
    await _show(
        update,
        context,
        inbound_keyboard,
        get_subreddits_text(edit_mode),
        get_subreddits_keyboard(subreddits, edit_mode),
    )


def get_subreddits_text(edit_mode: bool) -> str:
    """
    Get the text of the subreddits screen
    :param edit_mode: True if the buttons that edit the list are shown
    :return: The text
    """

    if edit_mode:
        return phrases.GRP_TXT_REDDIT_SUBREDDITS_EDIT

    return phrases.GRP_TXT_REDDIT_SUBREDDITS.format(reddit_group_service.MAX_SUBREDDITS)


def get_subreddits_keyboard(
    subreddits: list[GroupChatRedditSubreddit], edit_mode: bool
) -> list[list[Keyboard]]:
    """
    Get the keyboard of the subreddits screen
    :param subreddits: The subreddits of the chat
    :param edit_mode: True to show the buttons that change and remove them instead of the ones that
    turn them on and off
    :return: The keyboard
    """

    screen = Screen.GRP_SETTINGS_REDDIT_SUBREDDITS
    keyboard: list[list[Keyboard]] = []
    can_add = len(subreddits) < reddit_group_service.MAX_SUBREDDITS
    add_button = Keyboard(
        phrases.GRP_KEY_REDDIT_SUBREDDIT_ADD,
        info={RedditKeys.ACTION: RedditAction.ADD}
        | ({RedditKeys.EDIT_MODE: 1} if edit_mode else {}),
        screen=screen,
        style=ButtonStyle.NONE,
    )

    if edit_mode:
        for subreddit in subreddits:
            keyboard.append(
                [
                    Keyboard(
                        f"{Emoji.EDIT} r/{subreddit.name}",
                        info={
                            RedditKeys.ACTION: RedditAction.RENAME,
                            RedditKeys.SLOT: subreddit.slot,
                            RedditKeys.EDIT_MODE: 1,
                        },
                        screen=screen,
                        style=ButtonStyle.NONE,
                    ),
                    Keyboard(
                        Emoji.DELETE,
                        info={
                            RedditKeys.ACTION: RedditAction.REMOVE,
                            RedditKeys.SLOT: subreddit.slot,
                            RedditKeys.EDIT_MODE: 1,
                        },
                        screen=screen,
                        style=ButtonStyle.DANGER,
                    ),
                ]
            )

        if can_add:
            keyboard.append([add_button])

        keyboard.append(
            [
                Keyboard(
                    phrases.GRP_KEY_REDDIT_SUBREDDIT_DEFAULTS,
                    info={RedditKeys.ACTION: RedditAction.DEFAULTS, RedditKeys.EDIT_MODE: 1},
                    screen=screen,
                    style=ButtonStyle.NONE,
                ),
                Keyboard(
                    phrases.GRP_KEY_REDDIT_SUBREDDIT_DONE,
                    info={RedditKeys.ACTION: RedditAction.DONE},
                    screen=screen,
                    style=ButtonStyle.NONE,
                ),
            ]
        )
        return keyboard

    for subreddit in subreddits:
        keyboard.append(
            [
                _get_toggle_button(
                    f"r/{subreddit.name}",
                    subreddit.is_enabled,
                    {RedditKeys.SLOT: subreddit.slot},
                    screen,
                )
            ]
        )

    last_row = []
    if can_add:
        last_row.append(add_button)
    if subreddits:
        last_row.append(
            Keyboard(
                phrases.GRP_KEY_REDDIT_SUBREDDIT_EDIT,
                info={RedditKeys.ACTION: RedditAction.EDIT},
                screen=screen,
                style=ButtonStyle.NONE,
            )
        )
    if last_row:
        keyboard.append(last_row)

    return keyboard


def get_subreddit_prompt_text(settings: GroupChatReddit, error: str | None = None) -> str:
    """
    Get the text that asks for the name of the subreddit to add or to change
    :param settings: The settings of the chat, with what the bot waits for
    :param error: Why the last answer was not taken, if it was not
    :return: The text
    """

    error_text = phrases.GRP_REDDIT_ERROR.format(error) if error else ""
    if settings.pending_action == reddit_group_service.PENDING_EDIT_SUBREDDIT:
        subreddit = next(
            (
                s
                for s in reddit_group_service.get_subreddits(settings)
                if s.slot == settings.pending_slot
            ),
            None,
        )
        name = "" if subreddit is None else subreddit.name
        return error_text + phrases.GRP_TXT_REDDIT_SUBREDDIT_EDIT_PROMPT.format(
            escape_valid_markdown_chars(name)
        )

    return error_text + phrases.GRP_TXT_REDDIT_SUBREDDIT_ADD_PROMPT


async def _show_subreddit_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    inbound_keyboard: Keyboard | None,
    settings: GroupChatReddit,
    error: str | None = None,
    group_chat: GroupChat | None = None,
    edit_message_id: int | None = None,
) -> None:
    """
    Show the message that asks for the name of a subreddit
    """

    await _show(
        update,
        context,
        inbound_keyboard,
        get_subreddit_prompt_text(settings, error),
        _get_cancel_keyboard(Screen.GRP_SETTINGS_REDDIT_SUBREDDITS),
        group_chat=group_chat,
        edit_message_id=edit_message_id,
    )


# -------------------------------------------------------------------------------------------------
# Links
# -------------------------------------------------------------------------------------------------


async def manage_links(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    inbound_keyboard: Keyboard,
    group_chat: GroupChat,
    settings: GroupChatReddit,
) -> None:
    """
    Manage the links screen: whether the posts of the links that people send are uploaded, who can
    send them, from which subreddits, and whether the link is deleted after
    """

    reddit_group_service.clear_pending(settings)

    info = _get_info(inbound_keyboard)
    toggle = info.get(ReservedKeyboardKeys.TOGGLE)
    value = info.get(RedditKeys.VALUE)
    popup = None
    match info.get(RedditKeys.OPTION):
        case RedditOption.LINKS if toggle is not None:
            settings.links_enabled = bool(toggle)
            settings.save()
        case RedditOption.LINKS_WHO if value is not None:
            settings.links_admins_only = bool(value)
            settings.save()
        case RedditOption.LINKS_SOURCE if value is not None:
            settings.links_only_enabled_subreddits = bool(value)
            settings.save()
        case RedditOption.LINKS_DELETE if toggle is not None:
            settings.links_delete_message = bool(toggle)
            settings.save()
            # It is turned on whatever the bot is allowed to do, and the user is told if it can't
            # delete the links: it deletes only what it is allowed to
            if toggle:
                popup = get_delete_links_not_available_text(
                    await get_bot_delete_right(context, group_chat)
                )

    if popup is not None:
        await _popup(update, context, popup)

    await _show(
        update,
        context,
        inbound_keyboard,
        phrases.GRP_TXT_REDDIT_LINKS,
        get_links_keyboard(settings),
    )


def get_delete_links_not_available_text(delete_right: BotAdminRight) -> str | None:
    """
    Get the text that tells that the bot can't delete the links that people send
    :param delete_right: Whether the bot can delete messages of others in the chat
    :return: The text. None if it can (or Telegram could not tell)
    """

    match delete_right:
        case BotAdminRight.NOT_ADMIN:
            return phrases.GRP_REDDIT_LINKS_DELETE_NOT_ADMIN
        case BotAdminRight.NOT_GRANTED:
            return phrases.GRP_REDDIT_LINKS_DELETE_NOT_GRANTED
        case _:
            return None


def get_links_keyboard(settings: GroupChatReddit) -> list[list[Keyboard]]:
    """
    Get the keyboard of the links screen. The switches are green when on and red when off. Of the
    two buttons of the others the one that is picked is green, the other has no colour
    :param settings: The settings of the chat
    :return: The keyboard
    """

    screen = Screen.GRP_SETTINGS_REDDIT_LINKS
    return [
        [
            _get_toggle_button(
                phrases.GRP_KEY_REDDIT_LINKS_SWITCH,
                settings.links_enabled,
                {RedditKeys.OPTION: RedditOption.LINKS},
                screen,
            )
        ],
        [
            _get_choice_button(
                phrases.GRP_KEY_REDDIT_LINKS_ADMINS,
                settings.links_admins_only,
                {RedditKeys.OPTION: RedditOption.LINKS_WHO, RedditKeys.VALUE: 1},
                screen,
            ),
            _get_choice_button(
                phrases.GRP_KEY_REDDIT_LINKS_EVERYONE,
                not settings.links_admins_only,
                {RedditKeys.OPTION: RedditOption.LINKS_WHO, RedditKeys.VALUE: 0},
                screen,
            ),
        ],
        [
            _get_choice_button(
                phrases.GRP_KEY_REDDIT_LINKS_ENABLED_SUBREDDITS,
                settings.links_only_enabled_subreddits,
                {RedditKeys.OPTION: RedditOption.LINKS_SOURCE, RedditKeys.VALUE: 1},
                screen,
            ),
            _get_choice_button(
                phrases.GRP_KEY_REDDIT_LINKS_ALL_SUBREDDITS,
                not settings.links_only_enabled_subreddits,
                {RedditKeys.OPTION: RedditOption.LINKS_SOURCE, RedditKeys.VALUE: 0},
                screen,
            ),
        ],
        [
            _get_toggle_button(
                phrases.GRP_KEY_REDDIT_LINKS_DELETE,
                settings.links_delete_message,
                {RedditKeys.OPTION: RedditOption.LINKS_DELETE},
                screen,
            )
        ],
    ]


# -------------------------------------------------------------------------------------------------
# Frequency
# -------------------------------------------------------------------------------------------------


async def manage_frequency(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    inbound_keyboard: Keyboard,
    group_chat: GroupChat,
    settings: GroupChatReddit,
) -> None:
    """
    Manage the frequency screen: whether the bot sends a post every so many hours, and how many. It
    is off while the instant posts are on, and can't be changed
    """

    reddit_group_service.clear_pending(settings)

    info = _get_info(inbound_keyboard)
    toggle = info.get(ReservedKeyboardKeys.TOGGLE)
    value = _get_int(info.get(RedditKeys.VALUE))
    is_change = (info.get(RedditKeys.OPTION) == RedditOption.FREQUENCY and toggle is not None) or (
        value is not None
    )
    if is_change and settings.instant_enabled:
        await _popup(update, context, phrases.GRP_REDDIT_LOCKED)
        return

    if info.get(RedditKeys.OPTION) == RedditOption.FREQUENCY and toggle is not None:
        reddit_group_service.set_frequency_enabled(settings, bool(toggle))
    elif value is not None:
        reddit_group_service.set_frequency_hours(settings, value)

    await _show(
        update,
        context,
        inbound_keyboard,
        phrases.GRP_TXT_REDDIT_FREQUENCY.format(
            get_hours_text(settings.frequency_hours), _get_schedule_tail(settings)
        ),
        get_frequency_keyboard(settings),
    )


def get_frequency_keyboard(settings: GroupChatReddit) -> list[list[Keyboard]]:
    """
    Get the keyboard of the frequency screen
    :param settings: The settings of the chat
    :return: The keyboard
    """

    screen = Screen.GRP_SETTINGS_REDDIT_FREQUENCY
    keyboard = [
        [
            _get_toggle_button(
                phrases.GRP_KEY_REDDIT_FREQUENCY.format(get_hours_text(settings.frequency_hours)),
                settings.frequency_enabled,
                {RedditKeys.OPTION: RedditOption.FREQUENCY},
                screen,
            )
        ]
    ]
    keyboard += _get_list_keyboard(
        screen,
        list(reddit_group_service.FREQUENCY_HOURS_VALUES),
        settings.frequency_hours,
        get_hours_text,
        # The value is green only if the frequency is on: it is the one that will be used then
        is_selected_green=settings.frequency_enabled,
    )
    return keyboard


# -------------------------------------------------------------------------------------------------
# Time zone
# -------------------------------------------------------------------------------------------------


async def manage_timezone(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    inbound_keyboard: Keyboard,
    group_chat: GroupChat,
    settings: GroupChatReddit,
) -> None:
    """
    Manage the time zone screen: whether the posts are sent at the start of the hour of a time zone,
    which one, and the buttons to change it (a location name is asked for in a reply to the
    message, see manage_pending_reply). It is off while the instant posts are on, and can't be
    changed
    """

    reddit_group_service.clear_pending(settings)

    info = _get_info(inbound_keyboard)
    toggle = info.get(ReservedKeyboardKeys.TOGGLE)
    action = info.get(RedditKeys.ACTION)
    is_switch = info.get(RedditKeys.OPTION) == RedditOption.TIMEZONE and toggle is not None
    if (
        is_switch or action in (RedditAction.CHANGE, RedditAction.DEFAULTS)
    ) and settings.instant_enabled:
        await _popup(update, context, phrases.GRP_REDDIT_LOCKED)
        return

    if is_switch:
        reddit_group_service.set_timezone_enabled(settings, bool(toggle))
    elif action == RedditAction.DEFAULTS:
        reddit_group_service.set_timezone(settings, DEFAULT_TIMEZONE)
    elif action == RedditAction.CHANGE:
        reddit_group_service.set_pending(
            settings,
            reddit_group_service.PENDING_TIMEZONE,
            update.effective_message.message_id,
        )
        await _show(
            update,
            context,
            inbound_keyboard,
            phrases.GRP_TXT_REDDIT_TIMEZONE_PROMPT,
            _get_cancel_keyboard(Screen.GRP_SETTINGS_REDDIT_TIMEZONE),
        )
        return

    await _show(
        update,
        context,
        inbound_keyboard,
        get_timezone_text(settings),
        get_timezone_keyboard(settings),
    )


def get_timezone_text(settings: GroupChatReddit, now: datetime.datetime | None = None) -> str:
    """
    Get the text of the time zone screen
    :param settings: The settings of the chat
    :param now: The time
    :return: The text
    """

    timezone_name = _get_valid_timezone(settings)
    now = now or reddit_group_service.utc_now()
    local_time = now.replace(tzinfo=datetime.timezone.utc).astimezone(ZoneInfo(timezone_name))
    return phrases.GRP_TXT_REDDIT_TIMEZONE.format(
        local_time.strftime(TIME_FORMAT),
        escape_valid_markdown_chars(timezone_name),
        get_utc_offset(timezone_name),
        _get_schedule_tail(settings),
    )


def get_timezone_keyboard(settings: GroupChatReddit) -> list[list[Keyboard]]:
    """
    Get the keyboard of the time zone screen
    :param settings: The settings of the chat
    :return: The keyboard
    """

    screen = Screen.GRP_SETTINGS_REDDIT_TIMEZONE
    return [
        [
            _get_toggle_button(
                phrases.GRP_KEY_REDDIT_TIMEZONE,
                settings.timezone_enabled,
                {RedditKeys.OPTION: RedditOption.TIMEZONE},
                screen,
            )
        ],
        [
            Keyboard(
                phrases.GRP_KEY_REDDIT_TIMEZONE_CHANGE,
                info={RedditKeys.ACTION: RedditAction.CHANGE},
                screen=screen,
                style=ButtonStyle.NONE,
            )
        ],
        [
            Keyboard(
                phrases.GRP_KEY_REDDIT_TIMEZONE_DEFAULT.format(DEFAULT_TIMEZONE),
                info={RedditKeys.ACTION: RedditAction.DEFAULTS},
                screen=screen,
                style=ButtonStyle.NONE,
            )
        ],
    ]


# -------------------------------------------------------------------------------------------------
# Auto delete and capacity
# -------------------------------------------------------------------------------------------------


async def manage_auto_delete(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    inbound_keyboard: Keyboard,
    group_chat: GroupChat,
    settings: GroupChatReddit,
) -> None:
    """
    Manage the auto delete screen: the switch that turns it on or off, and how long the posts of
    the bot stay in the chat (picking a time turns it on). The bot deletes its own messages, so it
    needs no right for it
    """

    reddit_group_service.clear_pending(settings)

    info = _get_info(inbound_keyboard)
    toggle = info.get(ReservedKeyboardKeys.TOGGLE)
    if info.get(RedditKeys.OPTION) == RedditOption.AUTO_DELETE and toggle is not None:
        reddit_group_service.set_auto_delete_enabled(settings, bool(toggle))
    elif RedditKeys.VALUE in info:
        if info[RedditKeys.VALUE] is None:
            # The Off button that the list of this screen had before it had a switch: a message of
            # then can still be open
            reddit_group_service.set_auto_delete_enabled(settings, False)
        else:
            minutes = _get_int(info[RedditKeys.VALUE])
            if minutes is not None:
                reddit_group_service.set_auto_delete_minutes(settings, minutes)

    await _show(
        update,
        context,
        inbound_keyboard,
        phrases.GRP_TXT_REDDIT_AUTO_DELETE.format(
            _get_minutes_or_off_text(settings.auto_delete_minutes)
        ),
        get_auto_delete_keyboard(settings),
    )


def get_auto_delete_keyboard(settings: GroupChatReddit) -> list[list[Keyboard]]:
    """
    Get the keyboard of the auto delete screen: its switch in the first row, then the times to pick
    from, four in a row. The time that is picked is green (no time is while it is off)
    :param settings: The settings of the chat
    :return: The keyboard
    """

    screen = Screen.GRP_SETTINGS_REDDIT_AUTO_DELETE
    keyboard = [
        [
            _get_toggle_button(
                phrases.GRP_KEY_REDDIT_AUTO_DELETE.format(
                    _get_minutes_or_off_text(settings.auto_delete_minutes)
                ),
                settings.auto_delete_minutes is not None,
                {RedditKeys.OPTION: RedditOption.AUTO_DELETE},
                screen,
            )
        ]
    ]
    keyboard += _get_list_keyboard(
        screen,
        list(reddit_group_service.AUTO_DELETE_MINUTES_VALUES),
        settings.auto_delete_minutes,
        _get_minutes_or_off_text,
    )
    return keyboard


async def manage_capacity(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    inbound_keyboard: Keyboard,
    group_chat: GroupChat,
    settings: GroupChatReddit,
) -> None:
    """
    Manage the capacity screen: how many of the latest posts of the bot stay in the chat
    """

    reddit_group_service.clear_pending(settings)

    info = _get_info(inbound_keyboard)
    if RedditKeys.VALUE in info and info[RedditKeys.VALUE] in CAPACITY_VALUES:
        settings.capacity = info[RedditKeys.VALUE]
        settings.save()

    await _show(
        update,
        context,
        inbound_keyboard,
        phrases.GRP_TXT_REDDIT_CAPACITY.format(
            phrases.GRP_REDDIT_OFF if settings.capacity is None else settings.capacity
        ),
        _get_list_keyboard(
            Screen.GRP_SETTINGS_REDDIT_CAPACITY,
            CAPACITY_VALUES,
            settings.capacity,
            lambda value: phrases.GRP_REDDIT_OFF if value is None else str(value),
        ),
    )


# -------------------------------------------------------------------------------------------------
# The answers to the messages that ask for a name
# -------------------------------------------------------------------------------------------------


async def manage_pending_reply(
    update: Update, context: ContextTypes.DEFAULT_TYPE, user: User, group_chat: GroupChat
) -> bool:
    """
    Take the message of an admin of the chat if it is the answer to what the bot asked in the
    Reddit settings: the name of a subreddit to add or to change, or a location for the time zone.
    It has to be a reply to the message that asks, and not too late
    :param update: The update
    :param context: The context
    :param user: The user that sent the message
    :param group_chat: The group chat
    :return: True if the message was the answer: it is not for anything else
    """

    if not message_is_reply(update):
        return False

    message = update.effective_message
    text = (getattr(message, "text", None) or "").strip()
    if not text:
        return False

    settings = reddit_group_service.get_settings_or_none(group_chat)
    action = reddit_group_service.get_pending_action(settings)
    if action is None or message.reply_to_message.message_id != settings.pending_message_id:
        return False

    if user is None or not await user.is_chat_admin(update):
        return False

    if action == reddit_group_service.PENDING_TIMEZONE:
        await _answer_timezone(update, context, group_chat, settings, text)
    else:
        await _answer_subreddit(update, context, group_chat, settings, text, action)

    # The answer is not left in the chat, if the bot is allowed to delete it
    try:
        await delete_message(update=update, context=context)
    except Exception as e:  # Best effort
        logging.debug(f"The answer to the Reddit settings was not deleted: {e}")

    return True


async def _answer_subreddit(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    group_chat: GroupChat,
    settings: GroupChatReddit,
    text: str,
    action: str,
) -> None:
    """
    Add the subreddit that was written, or put it in the place of the one that is changed, if it can
    be and it is one that the bot can use. If it can't the message that asks for it says why
    """

    message_id = settings.pending_message_id
    slot = settings.pending_slot if action == reddit_group_service.PENDING_EDIT_SUBREDDIT else None
    change, name = reddit_group_service.check_subreddit_change(settings, text, slot)

    error = _get_subreddit_change_error(change, name)
    if error is None and change is SubredditChange.DONE:
        check, display_name = await reddit_service.check_subreddit(name)
        error = _get_subreddit_check_error(check, name)
        if error is None:
            name = display_name or name
            if slot is None:
                change = reddit_group_service.add_subreddit(settings, name)
            else:
                change = reddit_group_service.rename_subreddit(settings, slot, name)
            error = _get_subreddit_change_error(change, name)

    if error is None:
        reddit_group_service.clear_pending(settings)
        subreddits = reddit_group_service.get_subreddits(settings)
        await _show(
            update,
            context,
            _get_synthetic_keyboard(Screen.GRP_SETTINGS_REDDIT_SUBREDDITS),
            get_subreddits_text(False),
            get_subreddits_keyboard(subreddits, False),
            group_chat=group_chat,
            edit_message_id=message_id,
        )
        return

    # Asked again: the time to answer starts over
    reddit_group_service.set_pending(settings, action, message_id, slot=slot)
    await _show_subreddit_prompt(
        update,
        context,
        _get_synthetic_keyboard(Screen.GRP_SETTINGS_REDDIT_SUBREDDITS),
        settings,
        error=error,
        group_chat=group_chat,
        edit_message_id=message_id,
    )


def _get_subreddit_change_error(change: SubredditChange, name: str | None) -> str | None:
    """
    Get why a subreddit could not be added or changed
    :return: The text. None if it could, or if the subreddit to change is not there anymore
    """

    safe_name = escape_valid_markdown_chars(name or "")
    match change:
        case SubredditChange.INVALID_NAME:
            return phrases.GRP_REDDIT_SUBREDDIT_INVALID
        case SubredditChange.ALREADY_THERE:
            return phrases.GRP_REDDIT_SUBREDDIT_ALREADY.format(safe_name)
        case SubredditChange.FULL:
            return phrases.GRP_REDDIT_SUBREDDIT_FULL.format(reddit_group_service.MAX_SUBREDDITS)
        case _:
            return None


def _get_subreddit_check_error(check: SubredditCheck, name: str) -> str | None:
    """
    Get why a subreddit can't be used, from what Reddit says about it
    :return: The text. None if it can
    """

    safe_name = escape_valid_markdown_chars(name)
    match check:
        case SubredditCheck.NOT_FOUND:
            return phrases.GRP_REDDIT_SUBREDDIT_NOT_FOUND.format(safe_name)
        case SubredditCheck.PRIVATE:
            return phrases.GRP_REDDIT_SUBREDDIT_PRIVATE.format(safe_name)
        case SubredditCheck.NSFW:
            return phrases.GRP_REDDIT_SUBREDDIT_NSFW.format(safe_name)
        case SubredditCheck.UNAVAILABLE:
            return phrases.GRP_REDDIT_SUBREDDIT_UNAVAILABLE
        case _:
            return None


async def _answer_timezone(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    group_chat: GroupChat,
    settings: GroupChatReddit,
    text: str,
) -> None:
    """
    Set the time zone of the location that was written, if it is one. If it is not the message that
    asks for it says so
    """

    message_id = settings.pending_message_id
    error = None
    timezone_name = None
    try:
        # It asks a web service, which takes a while: the bot goes on meanwhile
        timezone_name = await asyncio.to_thread(get_timezone_from_location, text)
    except (GeopyError, OSError, TimeoutError) as e:
        logging.warning(f"The location of a Reddit time zone could not be looked up: {e}")
        error = phrases.GRP_REDDIT_TIMEZONE_UNAVAILABLE
    except Exception as e:  # The lookup does not fail the way it says (it raises KeyError too)
        logging.info(f"The location of a Reddit time zone was not found: {e!r}")

    if error is None and not reddit_group_service.set_timezone(settings, timezone_name or ""):
        error = phrases.GRP_REDDIT_TIMEZONE_INVALID

    if error is None:
        reddit_group_service.clear_pending(settings)
        await _show(
            update,
            context,
            _get_synthetic_keyboard(Screen.GRP_SETTINGS_REDDIT_TIMEZONE),
            get_timezone_text(settings),
            get_timezone_keyboard(settings),
            group_chat=group_chat,
            edit_message_id=message_id,
        )
        return

    # Asked again: the time to answer starts over
    reddit_group_service.set_pending(settings, reddit_group_service.PENDING_TIMEZONE, message_id)
    await _show(
        update,
        context,
        _get_synthetic_keyboard(Screen.GRP_SETTINGS_REDDIT_TIMEZONE),
        phrases.GRP_REDDIT_ERROR.format(error) + phrases.GRP_TXT_REDDIT_TIMEZONE_PROMPT,
        _get_cancel_keyboard(Screen.GRP_SETTINGS_REDDIT_TIMEZONE),
        group_chat=group_chat,
        edit_message_id=message_id,
    )


# -------------------------------------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------------------------------------


async def _show(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    inbound_keyboard: Keyboard | None,
    text: str,
    keyboard: list[list[Keyboard]],
    group_chat: GroupChat | None = None,
    edit_message_id: int | None = None,
) -> None:
    """
    Show a screen: edit the message of the button that was pressed, or the one given (to answer a
    message that is not a button press)
    """

    try:
        await full_message_send(
            context,
            text,
            update=update,
            keyboard=keyboard,
            add_delete_button=True,
            use_close_delete=True,
            inbound_keyboard=inbound_keyboard,
            should_auto_delete=False,
            # The Back button takes the previous screens of the one that is open from the keys of
            # the button that was pressed, which would send it back to the screen that is open
            excluded_keys_from_back_button=[ReservedKeyboardKeys.PREVIOUS_SCREEN],
            edit_message_id=edit_message_id,
            group_chat=group_chat if edit_message_id is not None else None,
            ignore_bad_request_exception=edit_message_id is not None,
        )
    except Exception as e:
        if edit_message_id is None:
            raise

        # The message that asked was deleted, or can't be edited: the answer was taken anyway
        logging.warning(f"The Reddit settings message could not be edited: {e}")


async def _popup(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """
    Answer a button press with a popup
    """

    await full_message_send(context, text, update=update, answer_callback=True, show_alert=True)


def _get_info(inbound_keyboard: Keyboard | None) -> dict:
    """
    Get the data of the button that was pressed
    """

    return inbound_keyboard.info if inbound_keyboard is not None else {}


def _get_int(value) -> int | None:
    """
    Get a whole number from the data of a button
    :return: The number. None if there is none
    """

    try:
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def _get_synthetic_keyboard(screen: Screen) -> Keyboard:
    """
    Make the keyboard of a screen that is shown without a button being pressed, so that its Back
    button goes where it would if it was
    """

    return Keyboard(
        "",
        screen=screen,
        previous_screen_list=[] if screen is _MAIN else [_MAIN],
        message_source=MessageSource.GROUP,
    )


def _get_toggle_button(text: str, is_on: bool, info: dict, screen: Screen) -> Keyboard:
    """
    Get a button that turns something on or off: green when it is on, red when it is off
    """

    return Keyboard(
        f"{Emoji.ENABLED if is_on else Emoji.DISABLED_EMPTY} {text}",
        info=info | {ReservedKeyboardKeys.TOGGLE: not is_on},
        screen=screen,
        style=ButtonStyle.SUCCESS if is_on else ButtonStyle.DANGER,
    )


def _get_opener_button(text: str, is_on: bool, screen: Screen) -> Keyboard:
    """
    Get a button that opens a screen, green if what is in it is on and red if it is off
    """

    return Keyboard(
        f"{Emoji.ENABLED if is_on else Emoji.DISABLED_EMPTY} {text}",
        screen=screen,
        previous_screen_list=[_MAIN],
        style=ButtonStyle.SUCCESS if is_on else ButtonStyle.DANGER,
    )


def _get_choice_button(text: str, is_picked: bool, info: dict, screen: Screen) -> Keyboard:
    """
    Get one of the buttons that pick one of a few: the one that is picked is green, the others have
    no colour
    """

    return Keyboard(
        f"{Emoji.RADIO_BUTTON} {text}" if is_picked else text,
        info=info,
        screen=screen,
        style=ButtonStyle.SUCCESS if is_picked else ButtonStyle.NONE,
    )


def _get_list_keyboard(
    screen: Screen,
    values: list,
    current,
    get_text,
    is_selected_green: bool = True,
) -> list[list[Keyboard]]:
    """
    Get the keyboard of a list of values to pick from: the one that is picked is green, the others
    have no colour
    :param screen: The screen
    :param values: The values (None is the one that turns it off)
    :param current: The value that is picked
    :param get_text: Gets the text of the button of a value
    :param is_selected_green: False to show the value that is picked without the colour
    :return: The keyboard
    """

    buttons = []
    for value in values:
        is_picked = value == current
        buttons.append(
            Keyboard(
                f"{Emoji.RADIO_BUTTON}{get_text(value)}" if is_picked else get_text(value),
                info={RedditKeys.VALUE: value},
                screen=screen,
                style=(
                    ButtonStyle.SUCCESS if is_picked and is_selected_green else ButtonStyle.NONE
                ),
            )
        )

    return [buttons[i : i + LIST_ROW_SIZE] for i in range(0, len(buttons), LIST_ROW_SIZE)]


def _get_cancel_keyboard(screen: Screen) -> list[list[Keyboard]]:
    """
    Get the keyboard of a message that asks for a name: the button that gives up
    """

    return [
        [
            Keyboard(
                phrases.KEYBOARD_OPTION_CANCEL,
                info={RedditKeys.ACTION: RedditAction.CANCEL},
                screen=screen,
            )
        ]
    ]


def get_hours_text(hours: int) -> str:
    """
    Get a number of hours as it is shown
    """

    return phrases.GRP_REDDIT_HOURS.format(hours)


def _get_minutes_or_off_text(minutes: int | None) -> str:
    """
    Get a duration in minutes as it is shown, with whole hours as hours
    :param minutes: The minutes. None is Off
    """

    if minutes is None:
        return phrases.GRP_REDDIT_OFF

    if minutes % 60 == 0:
        return phrases.GRP_REDDIT_HOURS.format(minutes // 60)

    return phrases.GRP_REDDIT_MINUTES.format(minutes)


def _get_on_off_text(is_on: bool) -> str:
    return phrases.GRP_REDDIT_ON if is_on else phrases.GRP_REDDIT_OFF


def _get_valid_timezone(settings: GroupChatReddit) -> str:
    """
    Get the time zone of a chat, or the one that every chat starts with if it has none that works
    """

    if reddit_group_service.is_valid_timezone(settings.timezone):
        return settings.timezone

    return DEFAULT_TIMEZONE


def _get_next_post_time(settings: GroupChatReddit) -> str | None:
    """
    Get when the next post of the schedule is, in the time zone of the chat
    :return: The time. None if there is no schedule or it has no time yet
    """

    if not reddit_group_service.is_schedule_active(settings) or settings.next_post_date is None:
        return None

    local_time = settings.next_post_date.replace(tzinfo=datetime.timezone.utc).astimezone(
        ZoneInfo(_get_valid_timezone(settings))
    )
    return local_time.strftime(TIME_FORMAT)


def _get_schedule_tail(settings: GroupChatReddit) -> str:
    """
    Get what ends the text of the frequency and time zone screens: why they are off, or when the
    next post is
    """

    if settings.instant_enabled:
        return phrases.GRP_TXT_REDDIT_LOCKED

    next_post_time = _get_next_post_time(settings)
    return (
        "" if next_post_time is None else phrases.GRP_TXT_REDDIT_NEXT_POST.format(next_post_time)
    )


def _get_links_summary(settings: GroupChatReddit) -> str:
    """
    Get what the settings of the links are, in a few words
    """

    if not settings.links_enabled:
        return phrases.GRP_REDDIT_OFF

    parts = [
        phrases.GRP_REDDIT_ON,
        (
            phrases.GRP_REDDIT_LINKS_ADMINS
            if settings.links_admins_only
            else phrases.GRP_REDDIT_LINKS_EVERYONE
        ),
        (
            phrases.GRP_REDDIT_LINKS_ENABLED_SUBREDDITS
            if settings.links_only_enabled_subreddits
            else phrases.GRP_REDDIT_LINKS_ALL_SUBREDDITS
        ),
    ]
    if settings.links_delete_message:
        parts.append(phrases.GRP_REDDIT_LINKS_DELETE)

    return ", ".join(parts)
