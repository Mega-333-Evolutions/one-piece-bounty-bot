from datetime import datetime, timedelta
from enum import IntEnum

from src.tg_compat import Update
from src.tg_compat.ext import ContextTypes

import src.model.enums.Command as Command
from src.chat.common.screens.screen_owner_bounty import get_target_user
from src.model.User import User
from src.model.enums.MessageSource import MessageSource
from src.model.pojo.Keyboard import Keyboard
from src.service.message_service import full_message_or_media_send_or_edit, get_message_source

# The longest reason the owner can give for /forgive and /free for everyone, in characters. It is
# written in the notification of every player (a message is 4096 characters at most)
REASON_MAX_LENGTH = 300

# How long the owner has, in minutes, to send the reason after pressing Yes. It is a safety for a
# change that is for everyone: a text that the owner sends much later, having forgotten the
# question, is not taken as the reason
REASON_WAIT_MINUTES = 30

# When each owner was asked for the reason, by Telegram user ID. It is kept in memory: after a
# restart of the bot the owner is asked again
_reason_asked_at: dict[str, datetime] = {}


class OwnerStep(IntEnum):
    """
    The steps of the owner commands that wait for a text (private_screen_step)
    """

    REASON = 1


def get_command_parameters(command: Command.Command | None) -> list[str]:
    """
    Get the parameters of a command. The parameters are copied: the command is an object that is
    shared by every message, so they are read before anything is awaited
    :param command: The command, or None for a message that is not a command
    :return: The parameters, without the empty ones that a double space leaves
    """

    if command is None or not command.parameters:
        return []

    return [parameter.strip() for parameter in command.parameters if parameter.strip() != ""]


def resolve_target(parameters: list[str], target_user: User | None) -> tuple[User | None, bool]:
    """
    Get the player that an owner command is about: the author of the message the command is in
    reply to (groups) or else the player named by the first parameter: username or Telegram user ID
    :param parameters: The parameters of the command
    :param target_user: The author of the message the command is in reply to, if any
    :return: The player, and whether the owner pointed at somebody (so that a player that can't
    be found can be told apart from a command that names nobody)
    """

    if target_user is not None:
        return target_user, True

    if len(parameters) > 0:
        return get_target_user(parameters[0]), True

    return None, False


def clean_reason(text: str | None) -> tuple[str | None, str | None]:
    """
    Check the reason that the owner typed
    :param text: The text of the message
    :return: The reason and None, or None and the error to tell the owner
    """

    if text is None or text.strip() == "":
        return None, "Please send the reason as text."

    reason = text.strip()
    if len(reason) > REASON_MAX_LENGTH:
        return None, (
            "That reason is too long: it is {} characters and the most is {}. "
            "Please send a shorter one.".format(len(reason), REASON_MAX_LENGTH)
        )

    return reason, None


def start_waiting_for_reason(owner: User) -> None:
    """
    The owner was asked for the reason
    """

    _reason_asked_at[str(owner.tg_user_id)] = datetime.now()


def stop_waiting_for_reason(owner: User) -> None:
    """
    The owner is not asked for the reason any more (it was sent, or the request was cancelled)
    """

    _reason_asked_at.pop(str(owner.tg_user_id), None)


def is_waiting_for_reason(owner: User) -> bool:
    """
    Whether the owner was asked for the reason, not too long ago
    """

    asked_at = _reason_asked_at.get(str(owner.tg_user_id))

    return asked_at is not None and datetime.now() - asked_at <= timedelta(
        minutes=REASON_WAIT_MINUTES
    )


def is_group(update: Update) -> bool:
    """
    Whether the message is in a group
    """

    return get_message_source(update) is MessageSource.GROUP


async def send(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    keyboard: list[list[Keyboard]] = None,
) -> None:
    """
    Send the text as a new message or, for a button, in place of the message of the button. In
    a group the message has the Delete button
    """

    await full_message_or_media_send_or_edit(
        context,
        text,
        update=update,
        keyboard=keyboard,
        add_delete_button=is_group(update),
    )
