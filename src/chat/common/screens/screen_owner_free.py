import logging
from enum import StrEnum

from src.tg_compat import Update
from src.tg_compat.ext import ContextTypes

import src.model.enums.Command as Command
from src.chat.common.screens.owner_common import (
    OwnerStep,
    clean_reason,
    get_command_parameters,
    is_group,
    is_waiting_for_reason,
    resolve_target,
    send,
    start_waiting_for_reason,
    stop_waiting_for_reason,
)
from src.model.User import User
from src.model.enums.Emoji import Emoji
from src.model.enums.Language import Language
from src.model.enums.Log import Log
from src.model.enums.LogType import LogType
from src.model.enums.MessageSource import MessageSource
from src.model.enums.Notification import ImpelDownNotificationRestrictionRemoved
from src.model.enums.ReservedKeyboardKeys import ReservedKeyboardKeys
from src.model.enums.Screen import Screen
from src.model.enums.impel_down.ImpelDownBountyAction import ImpelDownBountyAction
from src.model.enums.impel_down.ImpelDownPrisonerKind import ImpelDownPrisonerKind
from src.model.pojo.Keyboard import Keyboard
from src.service.date_service import default_datetime_format, get_remaining_duration
from src.service.impel_down_service import (
    Prisoner,
    free_prisoners,
    get_free_stats,
    get_prisoner,
    get_prisoners,
    send_restriction_removed_notifications,
)
from src.service.language_service import using_language
from src.service.message_service import (
    escape_all_markdown_chars,
    full_message_send,
    get_message_source,
    get_yes_no_keyboard,
    mention_markdown_user,
)
from src.service.notification_service import send_notification
from src.utils.string_utils import get_belly_formatted


class FreeReservedKeys(StrEnum):
    """
    Reserved keys for the owner's /free
    """

    ACTION = ReservedKeyboardKeys.DEFAULT_PRIMARY_KEY
    PLAYER = ReservedKeyboardKeys.DEFAULT_SECONDARY_KEY
    KIND = "c"


class FreeAction(StrEnum):
    """
    What a button of /free does
    """

    FREE_ONE = "o"  # Yes (free them) or No, on the details of a prisoner
    CHOOSE_KIND = "k"  # The owner chose plunder or rules break prisoners, for everyone
    CONFIRM_ALL = "a"  # Yes (ask for the reason) or No, on the question for everyone
    CANCEL = "x"


# private_screen_in_edit_id while the bot waits for the reason (what the owner chose). They are
# not the ones of /forgive, so that what was left waiting by one command can't be used by the other
EDIT_ID_BY_KIND = {ImpelDownPrisonerKind.PLUNDER: 3, ImpelDownPrisonerKind.RULES_BREAK: 4}
KIND_BY_EDIT_ID = {edit_id: kind for kind, edit_id in EDIT_ID_BY_KIND.items()}


async def manage(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    command: Command.Command | None,
    user: User,
    inbound_keyboard: Keyboard = None,
    target_user: User = None,
) -> None:
    """
    Manage the owner-only /free command: free a player that is in Impel Down (a reply, a username
    or a Telegram user ID) or, in the private chat, a kind of prisoners, everyone of them
    :param update: The update
    :param context: The context
    :param command: The command. None for a message that is not a command: the reason that the
    owner was asked for
    :param user: The owner
    :param inbound_keyboard: The button that was pressed, if any
    :param target_user: The author of the message the command is in reply to, if any
    :return: None
    """

    # The command is shared by every message: its parameters are read before awaiting anything
    parameters = get_command_parameters(command)

    # The owner's commands are written in English
    with using_language(Language.ENGLISH):
        if inbound_keyboard is not None:
            await manage_keyboard(update, context, user, inbound_keyboard)
        elif command is None:
            await manage_reason(update, context, user)
        else:
            await manage_command(update, context, user, parameters, target_user)


def get_screen(update: Update) -> Screen:
    """
    Get the screen of the buttons: the one of the chat where the message is
    """

    if get_message_source(update) is MessageSource.GROUP:
        return Screen.GRP_OWNER_FREE

    return Screen.PVT_OWNER_FREE


async def manage_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    owner: User,
    parameters: list[str],
    target_user: User | None,
) -> None:
    """
    Manage the command itself
    """

    if not is_group(update):
        # A new /free ends the request for a reason that was left waiting
        stop_waiting_for_reason(owner)
        owner.private_screen_step = None
        owner.private_screen_in_edit_id = None

    player, named = resolve_target(parameters, target_user)

    if named:
        if player is None:
            await send(
                update,
                context,
                "I couldn't find that player. Reply to one of their messages, or send their "
                "username or Telegram user ID.",
            )
            return

        await show_prisoner(update, context, owner, player)
        return

    if is_group(update):
        await send(
            update,
            context,
            "Reply to a player's message, or send their username or Telegram user ID, to free "
            "them from Impel Down. To free prisoners for everyone, use /free in the private "
            "chat with the bot.",
        )
        return

    await show_choice(update, context)


async def show_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Ask which prisoners to free, for everyone
    """

    screen = get_screen(update)
    keyboard = [
        [
            Keyboard(
                "Plunder prisoners",
                info={
                    FreeReservedKeys.ACTION: FreeAction.CHOOSE_KIND,
                    FreeReservedKeys.KIND: ImpelDownPrisonerKind.PLUNDER,
                },
                screen=screen,
            ),
            Keyboard(
                "Rules break prisoners",
                info={
                    FreeReservedKeys.ACTION: FreeAction.CHOOSE_KIND,
                    FreeReservedKeys.KIND: ImpelDownPrisonerKind.RULES_BREAK,
                },
                screen=screen,
            ),
        ],
        [
            Keyboard(
                "Cancel",
                info={FreeReservedKeys.ACTION: FreeAction.CANCEL},
                screen=screen,
            )
        ],
    ]

    await send(
        update,
        context,
        "*Free prisoners for everyone*\n\n"
        "Which prisoners do you want to free?\n\n"
        "• *Plunder prisoners*: the ones that lost a plunder\n"
        "• *Rules break prisoners*: the ones that were sent to Impel Down from the dashboard\n\n"
        "To free one player, use /free in reply to them, or with their username or Telegram "
        "user ID.",
        keyboard,
    )


def get_prisoner_details_text(prisoner: Prisoner, owner: User) -> str:
    """
    Get the details of a prisoner: how they got to Impel Down, the sentence and what is left of it
    """

    player = prisoner.user
    log = prisoner.log
    is_plunder = prisoner.kind is ImpelDownPrisonerKind.PLUNDER

    if is_plunder:
        how = "Lost a plunder"
        if log is not None and log.external_id is not None:
            try:
                how += " \\([see the plunder]({})\\)".format(
                    Log.get_deeplink_by_type(LogType.PLUNDER, log.external_id)
                )
            except Exception:  # No link to the plunder is not a reason not to show the prisoner
                logging.warning(f"No link to the plunder of the log {log.id}", exc_info=True)
    else:
        how = "Sent to Impel Down from the dashboard \\(rules break\\)"

    text = "*Impel Down prisoner*\n\n"
    text += "• Player: {}\n".format(mention_markdown_user(player))
    text += "• How they got there: {}\n".format(how)
    if log is not None and log.reason:
        text += "• Reason: {}\n".format(escape_all_markdown_chars(log.reason))
    text += "\n"

    if prisoner.is_permanent:
        text += "• Sentence: Permanent\n"
    else:
        text += "• Sentence: Temporary\n"
    if log is not None:
        text += "• Started: {}\n".format(default_datetime_format(log.date, owner))
    if prisoner.is_permanent:
        text += "• Remaining sentence: Permanent, it has no end\n"
    else:
        text += "• Ends: {}\n".format(
            default_datetime_format(player.impel_down_release_date, owner)
        )
        text += "• Remaining sentence: {}\n".format(
            get_remaining_duration(player.impel_down_release_date)
        )

    if log is not None and log.bounty_action in (
        ImpelDownBountyAction.HALVE.value,
        ImpelDownBountyAction.ERASE.value,
    ):
        action = "Halved" if log.bounty_action == ImpelDownBountyAction.HALVE.value else "Erased"
        text += "• Bounty action: {}".format(action)
        if log.previous_bounty is not None and log.new_bounty is not None:
            text += " \\(฿{} to ฿{}\\)".format(
                get_belly_formatted(log.previous_bounty), get_belly_formatted(log.new_bounty)
            )
        text += "\n"

    text += "• Current bounty: ฿{}\n\n".format(get_belly_formatted(player.bounty))

    text += (
        "Do you want to free them and end their sentence? They will get the restriction "
        "removed notification."
    )

    return text


async def show_prisoner(
    update: Update, context: ContextTypes.DEFAULT_TYPE, owner: User, player: User
) -> None:
    """
    Show a player that is in Impel Down and ask to free them
    """

    prisoner = get_prisoner(player)
    if prisoner is None:
        await send(
            update, context, "{} is not in Impel Down.".format(mention_markdown_user(player))
        )
        return

    keyboard = [
        get_yes_no_keyboard(
            owner,
            screen=get_screen(update),
            yes_text=Emoji.YES + " Yes, free them",
            extra_keys={
                FreeReservedKeys.ACTION: FreeAction.FREE_ONE,
                FreeReservedKeys.PLAYER: player.id,
            },
        )
    ]

    await send(update, context, get_prisoner_details_text(prisoner, owner), keyboard)


async def free_one(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    player_id: int,
    confirmed: bool,
) -> None:
    """
    The answer to the question to free a prisoner: free them and tell them, or leave them
    """

    player = User.get_or_none(User.id == player_id)
    if player is None:
        await send(update, context, "That player doesn't exist any more.")
        return

    mention = mention_markdown_user(player)

    if not confirmed:
        await send(update, context, "Cancelled. {} was not freed.".format(mention))
        return

    prisoner = get_prisoner(player)
    if prisoner is None or len(free_prisoners([prisoner])) == 0:
        await send(
            update,
            context,
            "{} is not in Impel Down any more, so nothing was changed.".format(mention),
        )
        return

    await send_notification(context, player, ImpelDownNotificationRestrictionRemoved())

    await send(
        update,
        context,
        "Freed {}. Their sentence ended and they got the restriction removed notification.".format(
            mention
        ),
    )


async def show_confirmation_for_everyone(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    owner: User,
    kind: ImpelDownPrisonerKind,
) -> None:
    """
    Ask if the owner is sure to free a kind of prisoners, for everyone
    """

    prisoners = get_prisoners(kind)

    if kind is ImpelDownPrisonerKind.PLUNDER:
        question = "Do you want to free every prisoner who lost plunders?"
        nothing = "There are no prisoners who lost plunders."
    else:
        question = "Do you want to free every prisoner who is sent to Impel Down by the dashboard?"
        nothing = "There are no prisoners that were sent to Impel Down by the dashboard."

    if len(prisoners) == 0:
        await send(update, context, nothing)
        return

    stats = get_free_stats(prisoners)

    keyboard = [
        get_yes_no_keyboard(
            owner,
            screen=get_screen(update),
            extra_keys={
                FreeReservedKeys.ACTION: FreeAction.CONFIRM_ALL,
                FreeReservedKeys.KIND: kind,
            },
            # Yes: the next message of the owner is the reason
            yes_extra_keys={
                ReservedKeyboardKeys.SCREEN_STEP: OwnerStep.REASON,
                ReservedKeyboardKeys.IN_EDIT_ID: EDIT_ID_BY_KIND[kind],
            },
        )
    ]

    await send(
        update,
        context,
        "{}\n\n{} {} in Impel Down now: {} temporary, {} permanent.".format(
            question,
            stats.prisoners,
            "player is" if stats.prisoners == 1 else "players are",
            stats.temporary,
            stats.permanent,
        ),
        keyboard,
    )


async def manage_keyboard(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    owner: User,
    inbound_keyboard: Keyboard,
) -> None:
    """
    Manage the buttons
    """

    action = inbound_keyboard.get(FreeReservedKeys.ACTION)
    confirmed = inbound_keyboard.get_bool(ReservedKeyboardKeys.CONFIRM)

    match action:
        case FreeAction.FREE_ONE:
            await free_one(
                update, context, inbound_keyboard.get_int(FreeReservedKeys.PLAYER), confirmed
            )

        case FreeAction.CHOOSE_KIND:
            if is_group(update):
                return

            await show_confirmation_for_everyone(
                update,
                context,
                owner,
                ImpelDownPrisonerKind(inbound_keyboard.get(FreeReservedKeys.KIND)),
            )

        case FreeAction.CONFIRM_ALL:
            if is_group(update):
                return

            if not confirmed:
                stop_waiting_for_reason(owner)
                await send(update, context, "Cancelled. Nobody was freed.")
                return

            start_waiting_for_reason(owner)
            await send(
                update,
                context,
                "Send the reason, as text. It is shown to each player in the restriction removed "
                "notification.",
                [
                    [
                        Keyboard(
                            "Cancel",
                            info={FreeReservedKeys.ACTION: FreeAction.CANCEL},
                            screen=get_screen(update),
                        )
                    ]
                ],
            )

        case FreeAction.CANCEL:
            stop_waiting_for_reason(owner)
            await send(update, context, "Cancelled. Nobody was freed.")


async def manage_reason(update: Update, context: ContextTypes.DEFAULT_TYPE, owner: User) -> None:
    """
    The owner sent the text that was asked for: the reason. Free the prisoners, show the
    statistics and send the notifications
    """

    from src.chat.manage_message import user_is_owner

    kind = KIND_BY_EDIT_ID.get(owner.private_screen_in_edit_id)
    if (
        not user_is_owner(owner)
        or get_message_source(update) is not MessageSource.PRIVATE
        or kind is None
        or owner.private_screen_step != OwnerStep.REASON
    ):
        return

    if not is_waiting_for_reason(owner):
        # Asked too long ago, or before the bot was restarted: the text is not taken as the reason
        owner.reset_private_screen()
        await send(
            update,
            context,
            "That request has expired, so nobody was freed. Use /free to start again.",
        )
        return

    text = update.effective_message.text if update.effective_message is not None else None
    reason, error = clean_reason(text)
    if error is not None:
        await send(update, context, error)
        return

    # Nothing more is waited for, whatever happens next
    stop_waiting_for_reason(owner)
    owner.reset_private_screen()

    freed = free_prisoners(get_prisoners(kind), reason)
    if len(freed) == 0:
        await send(update, context, "There are no prisoners to free any more.")
        return

    stats = get_free_stats(freed)

    await send(
        update,
        context,
        "*Prisoners freed*\n\n"
        "• Prisoners freed: {}\n"
        "• With a temporary sentence: {}\n"
        "• With a permanent sentence: {}\n\n"
        "The restriction removed notification, with your reason, is being sent to the {} "
        "players.".format(stats.prisoners, stats.temporary, stats.permanent, stats.prisoners),
    )

    context.application.create_task(
        send_notifications_and_report(context, owner.tg_user_id, freed, reason)
    )


async def send_notifications_and_report(
    context: ContextTypes.DEFAULT_TYPE, owner_chat_id, prisoners: list[Prisoner], reason: str
) -> None:
    """
    Send the notifications of the prisoners that were freed, and tell the owner when it is done
    """

    try:
        handled, failed = await send_restriction_removed_notifications(context, prisoners, reason)
        text = "Restriction removed notifications done: {} handled".format(handled)
        if failed > 0:
            text += ", {} could not be sent".format(failed)
        text += ". A player that blocked the bot, or turned this notification off, doesn't get it."

        with using_language(Language.ENGLISH):
            await full_message_send(context, text, chat_id=owner_chat_id)
    except Exception:
        logging.error("Error sending the restriction removed notifications", exc_info=True)
