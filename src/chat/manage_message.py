import asyncio
import json
import logging
import time
from datetime import datetime, timedelta
from typing import Tuple, Callable

from peewee import DoesNotExist
from src.tg_compat import Update, Chat
from src.tg_compat.error import (
    RetryAfter,
    Forbidden,
    CHAT_NOT_ACCESSIBLE_MESSAGE,
    MESSAGE_TO_EDIT_NOT_FOUND_MESSAGE,
)
from src.tg_compat.ext import ContextTypes

import constants as c
from resources import phrases as phrases, Environment as Env
from src.service.language_service import set_current_language
from src.model.Game import Game
from src.model.GroupChat import GroupChat
from src.model.User import User
from src.model.enums.ContextDataKey import ContextDataKey
from src.model.enums.Emoji import Emoji
from src.model.enums.GameStatus import GameStatus
from src.model.enums.Notification import GameTurnNotification, GameOutcomeNotification
from src.model.enums.ReservedKeyboardKeys import ReservedKeyboardKeys
from src.model.enums.SavedMedia import SavedMedia
from src.model.enums.SavedMediaType import SavedMediaType
from src.model.enums.Screen import Screen
from src.model.enums.devil_fruit.DevilFruitAbilityType import DevilFruitAbilityType
from src.model.enums.income_tax.IncomeTaxEventType import IncomeTaxEventType
from src.model.error.CommonChatError import CommonChatException
from src.model.game.GameBoard import GameBoard
from src.model.game.GameOutcome import GameOutcome
from src.model.game.GameTurn import GameTurn
from src.model.game.GameType import GameType
from src.model.game.punkrecords.PunkRecords import PunkRecords
from src.model.game.shambles.Shambles import Shambles
from src.model.game.whoswho.WhosWho import WhosWho
from src.model.pojo.ContextDataValue import ContextDataValue
from src.model.pojo.Keyboard import Keyboard
from src.model.wiki.Character import Character
from src.model.wiki.SupabaseRest import SupabaseRest
from src.model.wiki.Terminology import Terminology
from src.service.bounty_service import add_or_remove_bounty, validate_amount
from src.service.date_service import (
    convert_seconds_to_duration,
    get_remaining_duration,
    get_elapsed_duration,
    get_datetime_in_future_seconds,
)
from src.service.devil_fruit_service import get_ability_adjusted_datetime
from src.service.message_service import (
    mention_markdown_user,
    delete_message,
    delete_command_message,
    get_linked_command_message_id,
    full_media_send,
    get_message_url,
    full_message_send,
    full_message_or_media_send_or_edit,
    get_deeplink,
)
from src.service.notification_service import send_notification
from src.utils.context_utils import (
    get_bot_context_data,
    set_bot_context_data,
    get_random_user_context_inner_query_key,
)
from src.utils.phrase_utils import get_outcome_text
from src.utils.reddit_post_utils import get_flair_answer
from src.utils.string_utils import get_belly_formatted
import base64
import traceback

from peewee import MySQLDatabase
from src.tg_compat import User as TelegramUser
from src.tg_compat.error import BadRequest, TimedOut, NetworkError

import src.model.enums.Command as Command
from resources.Database import Database
from src.chat.group.group_chat_manager import manage as manage_group_chat
from src.chat.inline_query.inline_query_manager import manage as manage_inline_query
from src.chat.private.private_chat_manager import manage as manage_private_chat
from src.chat.tgrest.tgrest_chat_manager import manage as manage_tgrest_chat
from src.model.Group import Group
from src.model.GroupUser import GroupUser
from src.model.enums.CommandName import CommandName
from src.model.enums.ContextDataKey import ContextDataType
from src.model.enums.Feature import Feature
from src.model.enums.MessageSource import MessageSource
from src.model.error.ChatWarning import ChatWarning
from src.model.error.CustomException import (
    CommandValidationException,
    NavigationLimitReachedException,
    AnonymousAdminException,
)
from src.model.error.GroupChatError import GroupChatException
from src.model.error.PrivateChatError import PrivateChatException
from src.service.group_service import (
    feature_is_enabled,
    get_group_or_topic_text,
    is_main_group,
    is_text_message_bounty_group,
)
from src.service.message_service import (
    is_command,
    get_message_source,
    message_is_reply,
    message_is_from_bot,
    message_is_from_anonymous_sender,
    message_is_from_anonymous_admin,
    escape_valid_markdown_chars,
)
from src.service.user_service import user_is_boss, user_is_muted, get_effective_tg_user_id
from src.utils.context_utils import (
    get_context_data,
    set_context_data,
    get_user_context_data,
    set_user_context_data,
    remove_user_context_data,
)


def init() -> MySQLDatabase:
    """
    Initializes the group chat manager
    :return: Database connection
    :rtype: MySQLDatabase
    """
    db_obj = Database()
    db = db_obj.get_db()

    return db


def end(db: MySQLDatabase) -> None:
    """
    Ends the group chat manager
    :param db: Database connection
    :return: None
    """
    db.close()


# The same unexpected error is sent to ERROR_LOG_CHAT_ID once per this many seconds, not on every tap:
# a command that fails for everybody would otherwise flood the chat (and Telegram's flood limit)
REPORT_SAME_ERROR_EVERY_SECONDS = 600
_reported_errors: dict[str, float] = {}

# An anonymous admin who uses a command is told once per this many seconds in a chat that they
# can't: one who keeps trying would otherwise flood the chat with the same warning
ANONYMOUS_ADMIN_WARNING_EVERY_SECONDS = 15
_anonymous_admin_warnings: dict[int, float] = {}


async def report_unexpected_error(
    update: Update, context: ContextTypes.DEFAULT_TYPE, error: Exception
) -> None:
    """
    Send an unexpected error (the one being handled) with its full traceback to ERROR_LOG_CHAT_ID,
    unless the same error was already sent in the last REPORT_SAME_ERROR_EVERY_SECONDS seconds
    :param update: The update that was being handled
    :param context: The context
    :param error: The error
    :return: None
    """

    frames = traceback.extract_tb(error.__traceback__)
    where = f"{frames[-1].filename}:{frames[-1].lineno}" if frames else ""
    message_first_line = (str(error).splitlines() or [""])[0]
    key = f"{type(error).__name__}|{message_first_line}|{where}"

    now = time.monotonic()
    last_reported = _reported_errors.get(key)
    if last_reported is not None and now - last_reported < REPORT_SAME_ERROR_EVERY_SECONDS:
        return

    if len(_reported_errors) > 500:
        _reported_errors.clear()
    _reported_errors[key] = now

    try:
        await context.bot.report_error(
            f"Error handling update:\n{update}\n\n{traceback.format_exc()}"
        )
    except Exception:
        # Reporting an error must never become another one: it runs inside the handlers of the commands
        logging.exception("Could not send the error to ERROR_LOG_CHAT_ID")


def is_command_of_this_bot(text: str | None) -> bool:
    """
    Check if a message sent in a group is a command of this bot, the way manage_after_db
    recognizes it: a command the bot knows, with or without the @username of this bot. A command
    addressed to another bot (/status@another_bot) or one that does not exist is not
    :param text: The text of the message
    :return: True if the text is a command of this bot
    """

    if not is_command(text):
        return False

    command_name = (text.split(" ")[0])[1:].lower()
    command_name = command_name.replace("@" + Env.BOT_USERNAME.get().lower(), "")

    # Just the prefix (or the prefix and the bot's username)
    if command_name.strip() == "":
        return False

    # Answered in groups too, with the button to start the bot in DM
    if command_name == "start":
        return True

    try:
        Command.get_by_name(command_name, MessageSource.GROUP)
    except ValueError:
        return False

    return True


async def manage_anonymous_admin_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Manage a message sent by an anonymous admin in a group.

    Anonymous admins can't use the bot: Telegram does not say which admin sent the message, so
    there is no player to give the bounty, rewards or games of a command to. Messages that aren't
    commands of the bot are ignored. A command is answered with how to use the bot (turn off
    "Remain Anonymous" and send it again), with a Delete button that any admin of the group can
    use, since there is no telling which one sent it. Nothing is saved for the admin.
    :param update: The update
    :param context: The context
    :return: None
    """

    message = update.effective_message
    chat = update.effective_chat

    if not is_command_of_this_bot(message.text):
        return

    # Not a group the bot is allowed in: it leaves with the next message of a real user, no
    # point in answering here
    if (
        Env.LIMIT_TO_AUTHORIZED_GROUPS.get_bool()
        and str(chat.id) not in Env.AUTHORIZED_GROUPS.get_list()
    ):
        return

    # Already warned a moment ago
    now = time.monotonic()
    last_warning = _anonymous_admin_warnings.get(chat.id)
    if last_warning is not None and now - last_warning < ANONYMOUS_ADMIN_WARNING_EVERY_SECONDS:
        return

    if len(_anonymous_admin_warnings) > 500:
        _anonymous_admin_warnings.clear()
    _anonymous_admin_warnings[chat.id] = now

    group: Group = await add_or_update_group(update, None)
    set_current_language(group.get_language())
    group_chat: GroupChat = add_or_update_group_chat(update, group)

    # Any admin can delete it: there are no authorized users, as nobody knows who the anonymous
    # admin is (checked in validate())
    delete_button = Keyboard(
        phrases.KEYBOARD_OPTION_DELETE,
        info={ReservedKeyboardKeys.DELETE_BY_ADMINS: True},
        only_authorized_users_can_interact=False,
    )
    await full_message_send(
        context,
        phrases.ANONYMOUS_ADMIN_COMMAND_ERROR,
        update=update,
        keyboard=[[delete_button]],
        force_auto_delete=True,
        group_chat=group_chat,
    )


async def answer_callback_without_message(update: Update) -> None:
    """
    Answer the tap of a button whose message is no longer available (typically deleted, by the
    auto delete for example, just before the button was tapped). With no message there is no
    chat to work in and nothing to do for the button, the user can only be told to ask again
    :param update: The callback update
    :return: None
    """

    if update.effective_user is not None:
        user: User | None = User.get_or_none(User.tg_user_id == str(update.effective_user.id))
        if user is not None:
            set_current_language(user.get_language())

    try:
        await update.callback_query.answer(phrases.CALLBACK_MESSAGE_NOT_AVAILABLE, show_alert=True)
    except BadRequest:  # Query too old or already answered
        pass


def is_message_to_edit_not_found(error: BadRequest) -> bool:
    """
    Whether a BadRequest is Telegram saying that the message to edit is not there (anymore). The
    message was deleted - by the auto delete, by the player who cancelled a challenge, by an admin
    - between the moment a button was tapped and the moment the bot edited the message. There is
    nothing to edit then, however it is tried: the text, the caption and the keyboard of a message
    are all edited with the same request
    :param error: The BadRequest
    :return: True if it is that error
    """

    return MESSAGE_TO_EDIT_NOT_FOUND_MESSAGE.lower() in str(error).lower()


async def handle_message_gone(
    update: Update, error: BadRequest, answer_callback: bool = False
) -> None:
    """
    Take the bot not being able to edit a message because it is gone (see
    is_message_to_edit_not_found) as what it is, an expected occurrence of a chat, not a bug
    :param update: The update
    :param error: The BadRequest
    :param answer_callback: True to tell the user of the button that the message is no longer
    available. For when the bot had something to say on that message (an error), and with the
    message gone an alert is the only place left to say it
    :return: None
    """

    chat_id = update.effective_chat.id if update.effective_chat is not None else None
    logging.warning(f"The message to edit in chat {chat_id} is gone: {error}")

    if answer_callback and update.callback_query is not None:
        await answer_callback_without_message(update)


async def manage_regular(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Manage a regular message
    :param update: The update
    :param context: The context
    :return: None
    """

    context.application.create_task(manage(update, context, False))


async def answer_reddit_flair_button(update: Update) -> bool:
    """
    Answer the button of the flair of a reddit post (the small coloured button under the title of a
    post, like the "new" and "beta" ones of a menu) when it is tapped: the bot says, at the top of the
    chat, what kind of post it is. It is not a screen of the bot, so it has nothing to do with the
    users, the groups or the database, and it is answered at once
    :param update: The update
    :return: True if the button was the one of a flair (and it was answered)
    """

    query = update.callback_query
    answer = get_flair_answer(query.data) if query is not None else None
    if answer is None:
        return False

    try:
        # (a short message that is not an alert: it goes away by itself, like the one of the menu)
        await query.answer(answer, show_alert=False)
    except Exception as e:  # An old query, or Telegram failing: it is only a message
        logging.debug(f"Could not answer the button of a flair: {e}")

    return True


async def manage_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Manage a callback message
    :param update: The update
    :param context: The context
    :return: None
    """

    if await answer_reddit_flair_button(update):
        return

    context.application.create_task(manage(update, context, True))


async def manage(update: Update, context: ContextTypes.DEFAULT_TYPE, is_callback: bool) -> None:
    """
    Manage a regular message
    :param update: The update
    :param context: The context
    :param is_callback: True if the message is a callback
    :return: None
    """
    now = datetime.now()
    current_tg_user_id = (
        str(update.effective_user.id) if update.effective_user is not None else None
    )

    # Sending message disguised as channel, ignore
    if current_tg_user_id == "777000":
        return

    if current_tg_user_id is not None:
        if not await check_current_requests(context):
            return

        set_user_context_data(context, ContextDataKey.LAST_REQUEST, now)

    db = init()
    try:
        await manage_after_db(update, context, is_callback)
    except AnonymousAdminException:  # Wasn't able to infer the user
        pass
    except Exception as e:
        logging.error(update)
        logging.error(e, exc_info=True)
        # For functions called asynchronously, since the full stacktrace is not printed
        logging.error(traceback.format_stack())
        await report_unexpected_error(update, context, e)
    finally:
        end(db)

    if is_callback:
        try:
            await update.callback_query.answer()
        except BadRequest:
            pass

    if current_tg_user_id is not None:
        remove_current_request(context, now)


async def manage_after_db(
    update: Update, context: ContextTypes.DEFAULT_TYPE, is_callback: bool
) -> None:
    """
    Manage a regular message after the database is initialized
    :param update: The update
    :param context: The context
    :param is_callback: True if the message is a callback
    :return: None
    """
    # A button of a message that is no longer available: no chat to work in
    if is_callback and update.effective_chat is None:
        await answer_callback_without_message(update)
        return

    # Recast necessary for match case to work, don't ask me why

    message_source: MessageSource = MessageSource(get_message_source(update))

    # Message sent by a chat instead of a user: an anonymous admin (the group itself) or a channel
    # posting in the group. There is no user behind it, and no way to tell which admin it was
    if (
        message_source is MessageSource.GROUP
        and not is_callback
        and update.effective_message is not None
        and update.effective_message.sender_chat is not None
    ):
        if message_is_from_anonymous_admin(update.effective_message):
            await manage_anonymous_admin_message(update, context)
        return

    user = User()
    if update.effective_user is not None:
        try:
            tg_user_id = await get_effective_tg_user_id(
                update.effective_user, update.effective_message
            )
        except AnonymousAdminException:
            # Safely abort if the message is from an anonymous admin or linked channel
            return

        user: User = await get_user(tg_user_id, update.effective_user, should_save=False)
        set_current_language(user.get_language())

        # Check if the user is authorized
        if (
            Env.LIMIT_TO_AUTHORIZED_USERS.get_bool()
            and user.tg_user_id not in Env.AUTHORIZED_USERS.get_list()
        ):
            return

        # Check if user in authorized groups
        if Env.LIMIT_TO_AUTHORIZED_GROUPS.get_bool():
            group_ids = Env.AUTHORIZED_GROUPS.get_list()

            # Group not authorized
            if (
                message_source is MessageSource.GROUP
                and str(update.effective_chat.id) not in group_ids
            ):
                # Leave chat
                logging.error(f"Unauthorized group {update.effective_chat.id}: Leaving chat")
                await update.effective_chat.leave()
                return

            # User not a member of an authorized group
            if message_source is MessageSource.PRIVATE and not await user.in_authorized_groups(
                context
            ):
                return

        user.private_screen_previous_step = user.private_screen_step
        user.save()

    # Leave chat if not recognized
    if message_source is MessageSource.ND:
        if str(update.effective_chat.id) != Env.UPDATES_CHAT_ID.get():
            logging.error(f"Unknown message source for {update.effective_chat.id}: Leaving chat")
            await update.effective_chat.leave()
        return

    # Group
    # noinspection PyTypeChecker
    group_chat = None
    if message_source is MessageSource.GROUP:
        group: Group = await add_or_update_group(
            update, (user if update.effective_user is not None else None)
        )
        set_current_language(group.get_language())
        group_chat: GroupChat = add_or_update_group_chat(update, group)
        await add_text_message_bounty(update, context, user, group_chat, is_callback)

    command: Command.Command = Command.ND
    keyboard = None

    # Check for /start command in groups before command parsing
    if (
        update.message is not None
        and update.message.text is not None
        and is_command(update.message.text)
        and message_source is MessageSource.GROUP
        and update.message.text.startswith("/start")
    ):
        bot_username = Env.BOT_USERNAME.get()
        start_url = f"https://t.me/{bot_username}?start=start"
        inline_keyboard = [
            [
                Keyboard(
                    phrases.COMMAND_START_IN_GROUP_BUTTON,
                    url=start_url,
                )
            ]
        ]
        await full_message_send(
            context,
            phrases.COMMAND_START_IN_GROUP_ERROR,
            update=update,
            keyboard=inline_keyboard,
            force_auto_delete=True,
            group_chat=group_chat,
        )
        return

    try:
        try:
            if is_command(update.message.text):
                if "/start " in update.message.text:  # Start with parameter
                    start_parameter = update.message.text.replace("/start ", "")
                    try:
                        parameter_decoded = base64.b64decode(start_parameter).decode()
                        keyboard = Keyboard.get_from_callback_query_or_info(
                            context,
                            message_source,
                            info_str=str(parameter_decoded),
                            from_deeplink=True,
                        )
                        command = Command.get_by_screen(keyboard.screen)
                        command_name = command.name
                    except (UnicodeDecodeError, ValueError):
                        command_name = start_parameter
                else:
                    command_name = (update.message.text.split(" ")[0])[1:].lower()
                    # .lower() above already lowercased everything, including
                    # any "@BotUsername" suffix - so this strip has to compare
                    # against a lowercased copy of the username too, or it
                    # silently fails to match whenever the registered username
                    # has any uppercase letters (the normal case for Telegram
                    # usernames, e.g. "OnePiece_BountyBot") and a command was
                    # sent as "/command@BotUsername" - which then fails to
                    # match any known command name and is just ignored.
                    command_name = command_name.replace("@" + Env.BOT_USERNAME.get().lower(), "")

                if keyboard is None:
                    if command_name.strip() != "":
                        command = Command.get_by_name(command_name, message_source)

                    try:
                        command.parameters = update.message.text.split(" ")[1:]
                    except IndexError:
                        pass

        except (AttributeError, ValueError):
            if is_callback:
                keyboard = Keyboard.get_from_callback_query_or_info(
                    context, message_source, update.callback_query
                )

                if not keyboard.info:
                    # No provided info, do nothing
                    return

                if keyboard.screen is not None:
                    try:
                        command = Command.get_by_screen(keyboard.screen)
                    except ValueError:
                        # For commands without screen, example "delete"
                        command = Command.Command(None, keyboard.screen)

        target_user: User | None = None
        if keyboard is None:
            try:
                # In groups a bot, an anonymous admin or a channel is never a target user: no
                # command can be used on them (see validate()), so no User row is saved for them
                if message_is_reply(update) and not (
                    message_source is MessageSource.GROUP
                    and (
                        message_is_from_bot(update.effective_message.reply_to_message)
                        or message_is_from_anonymous_sender(
                            update.effective_message.reply_to_message
                        )
                    )
                ):  # REPLY_TO_MESSAGE_BUG_FIX
                    tg_user_id = await get_effective_tg_user_id(
                        update.effective_message.reply_to_message.from_user,
                        update.effective_message.reply_to_message,
                    )
                    target_user: User = await get_user(
                        tg_user_id, update.effective_message.reply_to_message.from_user
                    )
            except AttributeError:
                pass
            except AnonymousAdminException:
                pass

        # Start command, reset private screen
        if command is Command.PVT_START:
            user.private_screen_list = None
            user.reset_private_screen()

        # Owner-only maintenance commands should be completely silent for everyone else.
        if is_owner_only_command(command) and not user_is_owner(user):
            return

        # Check for spam only if a valid command or private chat
        if command != Command.ND or message_source is MessageSource.PRIVATE:
            if await is_spam(update, context, message_source, command, user):
                logging.warning(
                    f"Spam detected for chat {update.effective_chat.id}: Ignoring message"
                )
                return

        if command != Command.ND or is_callback:
            if not await validate(
                update,
                context,
                command,
                user,
                keyboard,
                target_user,
                is_callback,
                message_source,
                group_chat,
            ):
                return

        if command != Command.ND:
            command.message_source = message_source

        match message_source:
            case MessageSource.PRIVATE:
                await manage_private_chat(update, context, command, user, keyboard)
            case MessageSource.GROUP:
                await manage_group_chat(
                    update, context, command, user, keyboard, target_user, is_callback, group_chat
                )
            case MessageSource.TG_REST:
                await manage_tgrest_chat(update, context)
            case MessageSource.INLINE_QUERY:
                await manage_inline_query(update, context)
            case _:
                raise ValueError("Invalid message source")
    except DoesNotExist as dne:
        try:
            await full_message_or_media_send_or_edit(
                context, phrases.ITEM_NOT_FOUND, update=update
            )
        except BadRequest as display_error:
            # Raised inside this handler, the sibling "except BadRequest" below never sees it
            if not is_message_to_edit_not_found(display_error):
                raise
            await handle_message_gone(update, display_error, answer_callback=True)
        logging.warning(update)
        logging.exception(dne)
    except (TimedOut, NetworkError) as ne:
        logging.warning("Network error")
        logging.exception(ne)
    except (PrivateChatException, GroupChatException, CommonChatException) as ce:
        # Manages system errors
        user.should_update_model = False
        previous_screens = (
            user.get_private_screen_list()[:-1]
            if message_source is MessageSource.PRIVATE
            else None
        )
        # The error is shown the first way that works: as the text of a message, as the caption of
        # a media message (trying to edit a media caption) and, as a last resort, without any
        # formatting
        error_text = str(ce)
        attempts = (
            (full_message_send, error_text),
            (full_message_or_media_send_or_edit, error_text),
            (full_message_or_media_send_or_edit, escape_valid_markdown_chars(error_text)),
        )
        for attempt, (send, text) in enumerate(attempts, start=1):
            try:
                await send(
                    context,
                    text,
                    update=update,
                    previous_screens=previous_screens,
                    from_exception=True,
                )
                break
            except BadRequest as display_error:
                # Raised inside this handler, the sibling "except BadRequest" below never sees it
                if is_message_to_edit_not_found(display_error):
                    # The message the error was to be shown on is gone (a button was tapped just as
                    # the message was deleted), and the other ways would fail the same: all that
                    # is left is telling the user of the button
                    await handle_message_gone(update, display_error, answer_callback=True)
                    break
                if attempt == len(attempts):
                    raise
    except BadRequest as bre:
        error_str = str(bre).lower()
        if "message is not modified" in error_str:
            logging.error(f"Updated message same as previous in chat {update.effective_chat.id}")
        elif "query is too old" in error_str or "query id is invalid" in error_str:
            logging.warning("Ignored stale callback query (Query is too old).")
        elif CHAT_NOT_ACCESSIBLE_MESSAGE.lower() in error_str:
            # Same expected, non-bug occurrence as the Forbidden handler below (bot kicked/banned
            # from the group, or the group went private - e.g. right after being added): Bot API
            # reports it as a Forbidden, MTProto as a BadRequest (see _errors.py).
            chat_id = update.effective_chat.id if update.effective_chat is not None else None
            logging.warning(f"Chat {chat_id} is not accessible: {bre}")
        elif is_message_to_edit_not_found(bre):
            # Also an expected occurrence, not a bug: the message was deleted just before the bot
            # edited it (the other player cancelled the challenge, the auto delete, an admin...).
            # The user can't be told anything on a message that is gone, and it may not be the
            # message of the button
            await handle_message_gone(update, bre)
        else:
            raise bre
    except NavigationLimitReachedException:
        await full_message_send(
            context,
            phrases.NAVIGATION_LIMIT_REACHED,
            update=update,
            answer_callback=True,
            show_alert=True,
        )
    except ChatWarning as cw:
        await full_message_or_media_send_or_edit(
            context,
            escape_valid_markdown_chars(str(cw)),
            update=update,
            inbound_keyboard=keyboard,
            from_exception=True,
            show_alert=True,
        )
    except Forbidden as fe:
        # Common, expected occurrence (bot kicked from a group, blocked by a user, etc.), not
        # an actual bug. Log it concisely instead of dumping the full update object and a
        # redundant stack trace (exc_info on the generic handler below already covers real bugs).
        chat_id = update.effective_chat.id if update.effective_chat is not None else None
        logging.warning(f"Forbidden in chat {chat_id}: {fe}")
    except Exception as e:
        logging.error(update)
        logging.error(e, exc_info=True)
        # For functions called asynchronously, since the full stacktrace is not printed
        logging.error(traceback.format_stack())
        # Also to ERROR_LOG_CHAT_ID: this handler catches nearly every error of a command or a button,
        # so none of them ever reached the report in manage()
        await report_unexpected_error(update, context, e)

    if user.should_update_model and user.tg_user_id is not None:
        user.save()


def get_triggering_command_message(update: Update):
    """
    Guess the command message that triggered the bot message whose Delete/Close button was just
    tapped from the message itself - if, and only if, it is safe to delete it together with the
    bot message. This is only the fallback for bot messages the bot has no record of having
    answered a command with (see message_service.link_message_to_command), which in practice
    means messages sent before its last restart.

    In a group the bot answers a command by replying to it, so the command is the bot message's
    reply_to_message. But the bot also replies to messages that are NOT the command that
    triggered it (e.g. /status used in reply to another player's message answers that player's
    message), so a reply is only ever treated as the triggering command when it really is a
    command (not any other message), sent by the very user who tapped the button: a user's own
    command is removed together with the bot's answer to it, never somebody else's message.

    :param update: The callback update of the Delete/Close button tap
    :return: The command message to delete, or None if there isn't one
    """

    bot_message = update.effective_message
    tapping_user = update.effective_user
    if bot_message is None or tapping_user is None:
        return None

    # In private chats the bot doesn't quote the user's command, so there's nothing to link to
    if bot_message.chat is None or bot_message.chat.type == Chat.PRIVATE:
        return None

    command_message = bot_message.reply_to_message
    if (
        command_message is None
        or command_message.forum_topic_created is not None  # Topic header, not a real reply
        or command_message.from_user is None
        or command_message.from_user.is_bot
        or command_message.from_user.id != tapping_user.id
        or not is_command(command_message.text)
    ):
        return None

    return command_message


async def delete_message_and_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Delete the bot message a Delete/Close button was tapped on and, best effort, the command
    the user sent to trigger it: the one recorded when the bot sent that message, whatever message
    it replied to and whichever authorized user taps the button (the bot may have answered a
    command used in reply to somebody else's message by replying to *that* message instead), else
    the reply-based guess of get_triggering_command_message
    :param update: The callback update of the Delete/Close button tap
    :param context: The context
    :return: None
    """

    bot_message = update.effective_message
    chat = update.effective_chat

    linked_command_message_id = None
    if bot_message is not None and chat is not None and chat.type != Chat.PRIVATE:
        linked_command_message_id = get_linked_command_message_id(
            chat.id, bot_message.message_id, pop=True
        )

    # Looked up before the deletion below, which takes the message (and so its reply) away
    reply_based_command_message = (
        None if linked_command_message_id is not None else get_triggering_command_message(update)
    )

    await delete_message(update)

    if linked_command_message_id is not None:
        await delete_command_message(context, chat.id, linked_command_message_id)
        return

    if reply_based_command_message is None:
        return

    try:
        await reply_based_command_message.delete()
    except Exception as e:
        # Best effort: deleting another user's message needs the "delete messages" admin right
        # in a group, which the bot doesn't always have. Not worth more than a debug line, and it
        # must never get in the way of the bot message itself having been deleted above.
        logging.debug(
            f"Could not delete command message {reply_based_command_message.message_id}: {e}"
        )


async def validate(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    command: Command.Command,
    user: User,
    inbound_keyboard: Keyboard,
    target_user: User,
    is_callback: bool,
    message_source: MessageSource,
    group_chat: GroupChat,
) -> bool:
    """
    Validate the command
    :param update: Telegram update
    :param context: Telegram context
    :param command: The command
    :param user: The user
    :param inbound_keyboard: The keyboard
    :param target_user: The target user in case of a reply
    :param is_callback: True if the message is a callback
    :param message_source: The message source
    :param group_chat: The group chat
    :return: True if the command is valid
    """

    # Delete button of the warning sent to an anonymous admin. Nobody knows which admin it is for,
    # so it can't be limited to one user: any admin of the group can use it
    if (
        is_callback
        and inbound_keyboard is not None
        and ReservedKeyboardKeys.DELETE_BY_ADMINS in inbound_keyboard.info
    ):
        if message_source is MessageSource.GROUP and await user.is_chat_admin(update):
            await delete_message_and_command(update, context)
        else:
            await full_message_send(
                context,
                phrases.KEYBOARD_DELETE_ONLY_BY_ADMINS,
                update,
                answer_callback=True,
                show_alert=True,
            )
        return False

    # Validate keyboard interaction
    if is_callback and ReservedKeyboardKeys.AUTHORIZED_USERS in inbound_keyboard.info:
        if (
            int(user.id) not in inbound_keyboard.info[ReservedKeyboardKeys.AUTHORIZED_USERS]
        ):  # Unauthorized
            await full_message_send(
                context,
                phrases.KEYBOARD_USE_UNAUTHORIZED,
                update,
                answer_callback=True,
                show_alert=True,
            )
            return False

        # Delete request, best effort
        if ReservedKeyboardKeys.DELETE in inbound_keyboard.info:
            await delete_message_and_command(update, context)
            return False

    # Always accept delete request in private chat
    if (
        is_callback
        and message_source is MessageSource.PRIVATE
        and ReservedKeyboardKeys.DELETE in inbound_keyboard.info
    ):
        await delete_message(update)
        return False

    _message_is_reply = message_is_reply(update)
    _is_main_group = group_chat is not None and is_main_group(group_chat)
    is_restricted_feature_error = False

    inline_keyboard: list[list[Keyboard]] = []
    try:
        # Is active
        if command is None:
            return True

        if not command.active:
            if command.replaced_by is not None:
                raise CommandValidationException(
                    phrases.COMMAND_NOT_ACTIVE_WITH_REPLACEMENT_ERROR.format(
                        command.get_replaced_by_formatted()
                    )
                )

            raise CommandValidationException(phrases.COMMAND_NOT_ACTIVE_ERROR)

        # Feature not allowed in group_chat
        if command.feature is not None and message_source is MessageSource.GROUP:
            if not feature_is_enabled(group_chat, command.feature):
                raise CommandValidationException(
                    phrases.COMMAND_FEATURE_DISABLED_ERROR.format(
                        get_group_or_topic_text(group_chat)
                    )
                )

        # Cannot be used while arrested
        if not command.allow_while_arrested:
            if (
                user.is_arrested()
                and not (command.allow_while_arrested_temporary and user.is_arrested_temporary())
                and not (command.allow_reply_to_arrested and is_callback)
            ):
                raise CommandValidationException(phrases.COMMAND_WHILE_ARRESTED_ERROR)

        # Required location
        if command.required_location is not None:
            if user.location_level < command.required_location.level:
                if command.required_location.is_first_new_world():
                    raise CommandValidationException(phrases.COMMAND_FOR_NEW_WORLD_USERS_ERROR)

                text = phrases.COMMAND_FOR_USERS_AFTER_LOCATION_ERROR.format(
                    escape_valid_markdown_chars(command.required_location.name),
                    escape_valid_markdown_chars(user.get_location_name()),
                )
                if user.bounty < command.required_location.required_bounty:
                    text += phrases.COMMAND_FOR_USERS_AFTER_LOCATION_BOUNTY_ERROR.format(
                        get_belly_formatted(user.bounty),
                        get_belly_formatted(command.required_location.required_bounty),
                        get_belly_formatted(
                            command.required_location.required_bounty - user.bounty
                        ),
                    )

                if not user.is_crew_member() and user.can_join_crew:
                    text += phrases.COMMAND_FOR_USERS_AFTER_LOCATION_ERROR_JOIN_CREW

                    # Add Find Crew button
                    inline_keyboard.append(
                        [
                            Keyboard(
                                phrases.KEY_JOIN_A_CREW,
                                screen=Screen.PVT_CREW_SEARCH,
                                is_deeplink=True,
                            )
                        ]
                    )

                raise CommandValidationException(text)

        # Can only be used in reply to a message - gated to the original
        # command message only (and not is_callback), matching the same,
        # already-established pattern the allow_reply_to_bot check just
        # below this one uses for the same reason: whether a command was
        # used in reply is a fact about how it was originally invoked, not
        # something to keep re-deriving from every later update tied to it -
        # e.g. the callback query from pressing a Yes/No confirmation
        # button, whose own "message" is the confirmation prompt, not the
        # original command.
        if command.only_in_reply and not is_callback:
            try:
                if (
                    not _message_is_reply or update.message.reply_to_message is None
                ):  # REPLY_TO_MESSAGE_BUG_FIX
                    raise CommandValidationException(phrases.COMMAND_NOT_IN_REPLY_ERROR)
            except AttributeError:
                pass

        # Cannot be in reply to yourself
        if not command.allow_self_reply:
            try:
                if (
                    _message_is_reply
                    and update.message.reply_to_message.from_user.id == update.message.from_user.id
                ):
                    raise CommandValidationException(phrases.COMMAND_IN_REPLY_TO_ERROR)
            except AttributeError:
                pass

        # Cannot be in reply to a bot, an anonymous admin or a channel. Groups only: there the
        # author of the replied message is the target of the command, while in a private chat
        # replying to the bot's own messages is normal. Commands with allow_reply_to_bot (the
        # prediction ones, used in reply to the bot's own prediction message) are exempt
        if (
            not command.allow_reply_to_bot
            and not is_callback
            and message_source is MessageSource.GROUP
            and _message_is_reply  # REPLY_TO_MESSAGE_BUG_FIX
        ):
            replied_message = update.effective_message.reply_to_message

            if message_is_from_anonymous_sender(replied_message):
                raise CommandValidationException(phrases.COMMAND_IN_REPLY_TO_ANONYMOUS_ERROR)

            if message_is_from_bot(replied_message):
                raise CommandValidationException(phrases.COMMAND_IN_REPLY_TO_BOT_ERROR)

        # Cannot be in reply to an arrested user
        if not command.allow_reply_to_arrested:
            try:
                if target_user.is_arrested():
                    raise CommandValidationException(phrases.COMMAND_IN_REPLY_TO_ARRESTED_ERROR)
            except AttributeError:
                pass

        # Can only be used by a Crew Captain
        if command.only_by_crew_captain:
            if not user.is_crew_captain():
                raise CommandValidationException(phrases.COMMAND_ONLY_BY_CREW_CAPTAIN_ERROR)

        # Can only be used by a Crew Captain or First Mate
        if command.only_by_crew_captain_or_first_mate:
            # Can be used by other users too if it's a callback
            if not (is_callback and not command.only_by_crew_captain_or_first_mate_keyboard):
                if not user.is_crew_captain_or_first_mate():
                    raise CommandValidationException(
                        phrases.COMMAND_ONLY_BY_CREW_CAPTAIN_OR_FIRST_MATE_ERROR
                    )

        # Can only be used by a boss
        if command.only_by_boss:
            if not user_is_boss(user):
                raise CommandValidationException(phrases.COMMAND_ONLY_BY_BOSS_ERROR)

        # Can only be used by a chat admin
        if command.only_by_chat_admin:
            if not await user.is_chat_admin(update):
                raise CommandValidationException(phrases.COMMAND_ONLY_BY_CHAT_ADMIN_ERROR)

        if not is_callback:
            # Can only be used in reply to a message from a Crew Member
            if command.only_in_reply_to_crew_member:
                # AttributeError not managed because it's already managed by only_in_reply
                if not target_user.is_crew_member():
                    raise CommandValidationException(
                        phrases.COMMAND_NOT_IN_REPLY_TO_CREW_MEMBER_ERROR
                    )

        # Can only be used in main group_chat
        if command.feature is not None and message_source is MessageSource.GROUP:
            feature: Feature = command.feature
            if feature.is_restricted() and not _is_main_group:
                is_restricted_feature_error = True
                raise CommandValidationException("")

        # Keyboard from deep link to a screen that doesn't allow it
        if inbound_keyboard is not None and inbound_keyboard.from_deeplink:
            if not command.allow_deeplink:
                raise CommandValidationException(phrases.COMMAND_NOT_ALLOWED_FROM_DEEPLINK_ERROR)

    except CommandValidationException as cve:
        if is_restricted_feature_error:  # Restricted feature in group_chat, no error message
            return False
        if not command.answer_callback and user_is_muted(user, group_chat):
            await delete_message(update)
        else:
            if (command.answer_callback and is_callback) or command.send_message_if_error:
                await full_message_or_media_send_or_edit(
                    context,
                    str(cve),
                    update=update,
                    add_delete_button=(inbound_keyboard is None),
                    answer_callback=command.answer_callback,
                    show_alert=command.show_alert,
                    inbound_keyboard=inbound_keyboard,
                    keyboard=inline_keyboard,
                )
        return False

    return True


def is_owner_only_command(command: Command.Command) -> bool:
    """
    Check if the command is an owner-only maintenance/broadcast command.
    :param command: The command
    :return: True if owner-only command
    """

    return command is not None and command.name in (
        CommandName.ADD_BOUNTY,
        CommandName.TAKE_BOUNTY,
        CommandName.REVERT_PENDING_BOUNTY,
        CommandName.REVERT_PENDING_BOUNTY_ALL,
        CommandName.GCAST,
        CommandName.PCAST,
        CommandName.FORGIVE,
        CommandName.FREE,
    )


def user_is_owner(user: User) -> bool:
    """
    Check if the user matches OWNER_ID.
    :param user: The user
    :return: True if owner
    """

    owner_id = Env.OWNER_ID.get_or_none()
    return owner_id is not None and str(user.tg_user_id) == str(owner_id)


async def get_user(
    tg_user_id: str, effective_user: TelegramUser, should_save: bool = True
) -> User:
    """
    Create or update the user
    :param tg_user_id: The Telegram user ID
    :param effective_user: The Telegram user
    :param should_save: True if the user should be saved
    :return: The user
    """

    # Insert or update user
    user = User.get_or_none(User.tg_user_id == tg_user_id)
    if user is None:
        user = User()
        user.tg_user_id = tg_user_id

    # Update name only if not anonymous
    if effective_user.id == int(tg_user_id):
        user.tg_first_name = effective_user.first_name
        user.tg_last_name = effective_user.last_name or ""
        user.tg_username = effective_user.username or ""

    user.last_message_date = datetime.now()
    user.is_active = True

    if should_save:
        user.save()

    return user


async def add_or_update_group(update, user: User) -> Group:
    """
    Adds or updates a group_chat
    :param update: Telegram update
    :param user: User object
    :return: Group object
    """
    group = Group.get_or_none(Group.tg_group_id == update.effective_chat.id)

    if group is None:
        group = Group()
        group.tg_group_id = update.effective_chat.id

    # If the group chat has been migrated, update the ID
    try:
        if update.message.migrate_to_chat_id is not None:
            group.tg_group_id = update.message.migrate_to_chat_id
    except AttributeError:
        pass

    group.tg_group_name = update.effective_chat.title
    group.tg_group_username = update.effective_chat.username
    group.is_forum = update.effective_chat.is_forum is not None and update.effective_chat.is_forum
    group.last_message_date = datetime.now()
    group.is_active = True
    group.save()

    # Add or update the group user
    if user is not None:
        group_user = GroupUser.get_or_none((GroupUser.group == group) & (GroupUser.user == user))
        if group_user is None:
            group_user = GroupUser()
            group_user.group = group
            group_user.user = user

        group_user.last_message_date = datetime.now()
        group_user.is_active = True
        group_user.is_admin = await user.is_chat_admin(update)
        group_user.save()

    return group


def add_or_update_group_chat(update, group: Group) -> GroupChat:
    """
    Adds or updates a group_chat
    :param update: Telegram update
    :param group: Group object
    :return: GroupChat object
    """

    tg_topic_id = None
    if update.effective_chat.is_forum and update.effective_message.is_topic_message:
        tg_topic_id = update.effective_message.message_thread_id

    group_chat = GroupChat.get_or_none(
        (GroupChat.group == group) & (GroupChat.tg_topic_id == tg_topic_id)
    )

    if group_chat is None:
        group_chat = GroupChat()
        group_chat.group = group
        group_chat.tg_topic_id = tg_topic_id

    try:
        group_chat.tg_topic_name = update.message.reply_to_message.forum_topic_created.name
    except AttributeError:
        pass

    group_chat.last_message_date = datetime.now()
    group_chat.is_active = True
    group_chat.save()

    return group_chat


async def add_text_message_bounty(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user: User,
    group_chat: GroupChat,
    is_callback: bool,
) -> None:
    """
    Award taxable bounty for regular text messages sent by players in the group of the text message
    bounty (TEXT_MESSAGE_BOUNTY_GROUP_ID, which is not the main group).
    """

    if is_callback or user is None or user.tg_user_id is None:
        return

    if update.message is None or update.message.text is None:
        return

    if update.message.text.startswith(("/", ".", "!")):
        return

    if update.message.forward_origin is not None:
        return

    if len(update.message.text.split()) <= 3:
        return

    if update.effective_user is not None and update.effective_user.is_bot:
        return

    if not is_text_message_bounty_group(group_chat) or user.is_arrested():
        return

    await add_or_remove_bounty(
        user,
        Env.MAIN_GROUP_TEXT_MESSAGE_BOUNTY_REWARD.get_int(),
        context=context,
        update=update,
    )


async def is_spam(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    message_source: MessageSource,
    command: Command,
    user: User,
) -> bool:
    """
    Check if the message is spam, which would cause flooding
    :param update: Telegram update
    :param context: Telegram context
    :param message_source: The message source
    :param command: The command
    :param user: The user
    :return: True if the message is spam
    """

    if message_source is MessageSource.PRIVATE:
        context_data_type = ContextDataType.USER
        inner_key = None
    elif message_source is MessageSource.GROUP:
        context_data_type = ContextDataType.BOT
        inner_key = str(update.effective_chat.id)
    else:
        return False  # Not managing spam for other message sources

    # Game input, don't check for spam
    if user is not None and user.get_current_private_screen() is Screen.PVT_GAME_GUESS_INPUT:
        return False

    # Russian roulette, don't check for spam
    if command is not None and command.screen is Screen.GRP_RUSSIAN_ROULETTE_GAME:
        return False

    # Get past messages date list
    try:
        past_messages_date_list: list[datetime] = get_context_data(
            context, context_data_type, ContextDataKey.PAST_MESSAGES_DATE, inner_key=inner_key
        )
    except CommonChatException:
        past_messages_date_list = []

    # Remove old messages
    now = datetime.now()
    past_messages_date_list = [
        x
        for x in past_messages_date_list
        if now
        < get_datetime_in_future_seconds(
            Env.ANTI_SPAM_TIME_INTERVAL_SECONDS.get_int(), start_time=x
        )
    ]

    # Check if the message is spam
    spam_limit = (
        Env.ANTI_SPAM_PRIVATE_CHAT_MESSAGE_LIMIT.get_int()
        if message_source is MessageSource.PRIVATE
        else Env.ANTI_SPAM_GROUP_CHAT_MESSAGE_LIMIT.get_int()
    )

    if len(past_messages_date_list) >= spam_limit:
        # In case spam limit was just reached, send warning message just in private chat
        if len(past_messages_date_list) == spam_limit and message_source is MessageSource.PRIVATE:
            past_messages_date_list.append(now)
            set_context_data(
                context,
                context_data_type,
                ContextDataKey.PAST_MESSAGES_DATE,
                past_messages_date_list,
                inner_key=inner_key,
            )
            await full_message_send(
                context,
                phrases.ANTI_SPAM_WARNING,
                update=update,
                quote_if_group=False,
                new_message=True,
            )
        return True

    # Add the message to the list
    past_messages_date_list.append(now)
    set_context_data(
        context,
        context_data_type,
        ContextDataKey.PAST_MESSAGES_DATE,
        past_messages_date_list,
        inner_key=inner_key,
    )

    return False


async def check_current_requests(context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    Make sure that there are no request currently being processed for a user before processing
    the next one
    If there is, and it is being processed for less than 10 seconds, drop the incoming request
    :param context: The context
    :return: None
    """
    try:
        # Request being processed for more than 10 seconds, go ahead and process next one
        if (
            datetime.now()
            - get_user_context_data(
                context, ContextDataKey.LAST_REQUEST, tolerate_key_exception=False
            )
        ).total_seconds() > 10:
            return True

        # Request not yet stale, drop the incoming request
        return False
    except KeyError:
        # No saved requests
        return True


def remove_current_request(context: ContextTypes.DEFAULT_TYPE, inserted_time: datetime) -> None:
    """
    Remove a request from the dictionary, if it's of the given datetime
    :param context: The context
    :param inserted_time: The datetime
    :return: None
    """

    try:
        value = get_user_context_data(
            context, ContextDataKey.LAST_REQUEST, tolerate_key_exception=False
        )
        if value == inserted_time:
            remove_user_context_data(context, ContextDataKey.LAST_REQUEST)
    except KeyError:
        pass
