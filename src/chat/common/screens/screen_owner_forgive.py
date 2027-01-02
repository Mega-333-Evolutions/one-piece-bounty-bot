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
from src.model.BountyLoan import BountyLoan
from src.model.User import User
from src.model.enums.BountyLoanSource import BountyLoanSource
from src.model.enums.BountyLoanStatus import BountyLoanStatus
from src.model.enums.Emoji import Emoji
from src.model.enums.Language import Language
from src.model.enums.MessageSource import MessageSource
from src.model.enums.Notification import BountyLoanForgivenNotification
from src.model.enums.ReservedKeyboardKeys import ReservedKeyboardKeys
from src.model.enums.Screen import Screen
from src.model.pojo.Keyboard import Keyboard
from src.service.bounty_loan_service import (
    count_expired_loans,
    count_expired_loans_and_borrowers,
    forgive_expired_loans,
    get_expired_loans,
    get_loan_forgive_stats,
    send_loans_forgiven_notifications,
)
from src.service.date_service import default_datetime_format, get_elapsed_duration
from src.service.language_service import using_language
from src.service.message_service import (
    full_message_send,
    get_message_source,
    get_yes_no_keyboard,
    mention_markdown_user,
)
from src.service.notification_service import send_notification
from src.utils.string_utils import get_belly_formatted

# The most loans of a player shown as buttons (a message has a limit of buttons)
MAX_LOANS_IN_LIST = 20


class ForgiveReservedKeys(StrEnum):
    """
    Reserved keys for the owner's /forgive
    """

    ACTION = ReservedKeyboardKeys.DEFAULT_PRIMARY_KEY
    LOAN = ReservedKeyboardKeys.DEFAULT_SECONDARY_KEY
    KIND = "c"


class ForgiveAction(StrEnum):
    """
    What a button of /forgive does
    """

    VIEW_LOAN = "v"  # Show a loan and ask to forgive it
    FORGIVE_LOAN = "f"  # Yes (forgive it) or No (back to the list of the player) on that question
    CHOOSE_KIND = "k"  # The owner chose plunder or regular loans, for everyone
    CONFIRM_ALL = "a"  # Yes (ask for the reason) or No, on the question for everyone
    CANCEL = "x"


class ForgiveKind(StrEnum):
    """
    The loans to forgive for everyone
    """

    PLUNDER = "p"
    REGULAR = "r"

    def get_source(self) -> BountyLoanSource:
        return BountyLoanSource.PLUNDER if self is ForgiveKind.PLUNDER else BountyLoanSource.USER


# private_screen_in_edit_id while the bot waits for the reason (what the owner chose)
EDIT_ID_BY_KIND = {ForgiveKind.PLUNDER: 1, ForgiveKind.REGULAR: 2}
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
    Manage the owner-only /forgive command: forgive expired loans, of one player (a reply, a
    username or a Telegram user ID) or, in the private chat, of everyone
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
        return Screen.GRP_OWNER_FORGIVE

    return Screen.PVT_OWNER_FORGIVE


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
        # A new /forgive ends the request for a reason that was left waiting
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

        await show_player_loans(update, context, owner, player)
        return

    if is_group(update):
        await send(
            update,
            context,
            "Reply to a player's message, or send their username or Telegram user ID, to forgive "
            "their expired loans. To forgive the loans of everyone, use /forgive in the private "
            "chat with the bot.",
        )
        return

    await show_choice(update, context, owner)


async def show_choice(update: Update, context: ContextTypes.DEFAULT_TYPE, owner: User) -> None:
    """
    Ask which loans to forgive for everyone
    """

    screen = get_screen(update)
    keyboard = [
        [
            Keyboard(
                "Plunder loans",
                info={
                    ForgiveReservedKeys.ACTION: ForgiveAction.CHOOSE_KIND,
                    ForgiveReservedKeys.KIND: ForgiveKind.PLUNDER,
                },
                screen=screen,
            ),
            Keyboard(
                "Regular loans",
                info={
                    ForgiveReservedKeys.ACTION: ForgiveAction.CHOOSE_KIND,
                    ForgiveReservedKeys.KIND: ForgiveKind.REGULAR,
                },
                screen=screen,
            ),
        ],
        [
            Keyboard(
                "Cancel",
                info={ForgiveReservedKeys.ACTION: ForgiveAction.CANCEL},
                screen=screen,
            )
        ],
    ]

    await send(
        update,
        context,
        "*Forgive loans for everyone*\n\n"
        "Which expired loans do you want to forgive?\n\n"
        "• *Plunder loans*: the loans of the players that lost a plunder\n"
        "• *Regular loans*: the loans that expired after they were asked with the /loan command\n\n"
        "To forgive the loans of one player, use /forgive in reply to them, or with their "
        "username or Telegram user ID.",
        keyboard,
    )


def get_loan_label(loan: BountyLoan, owner: User) -> str:
    """
    Get the text of the button of a loan
    """

    source = "Plunder" if loan.source == BountyLoanSource.PLUNDER.value else "/loan"

    return "฿{} • {} • {}".format(
        get_belly_formatted(loan.amount),
        source,
        default_datetime_format(loan.date, owner, time_format="%d %b %Y"),
    )


async def show_player_loans(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    owner: User,
    player: User,
    result_text: str = None,
) -> None:
    """
    Show the expired loans of a player, a button for each one
    :param result_text: What was just done, if anything, to show above the list
    """

    prefix = "" if result_text is None else result_text + "\n\n"
    loans = get_expired_loans(borrower=player, limit=MAX_LOANS_IN_LIST)

    if len(loans) == 0:
        await send(
            update,
            context,
            prefix + "{} has no expired loans.".format(mention_markdown_user(player)),
        )
        return

    total = len(loans)
    if total == MAX_LOANS_IN_LIST:
        total = count_expired_loans(borrower=player)

    screen = get_screen(update)
    keyboard = [
        [
            Keyboard(
                get_loan_label(loan, owner),
                info={
                    ForgiveReservedKeys.ACTION: ForgiveAction.VIEW_LOAN,
                    ForgiveReservedKeys.LOAN: loan.id,
                },
                screen=screen,
            )
        ]
        for loan in loans
    ]

    text = (
        prefix + "*Expired loans*\n\n"
        "Player: {}\n\n"
        "{} expired {}. Choose a loan to see its details and forgive it.".format(
            mention_markdown_user(player), total, "loan" if total == 1 else "loans"
        )
    )
    if total > len(loans):
        text += " Showing the newest {}.".format(len(loans))

    await send(update, context, text, keyboard)


def get_loan_details_text(loan: BountyLoan, owner: User) -> str:
    """
    Get the details of a loan: who, how the player got it, the amounts and the dates
    """

    borrower: User = loan.borrower
    loaner: User = loan.loaner
    is_plunder = loan.source == BountyLoanSource.PLUNDER.value

    if is_plunder:
        how = "Lost a plunder against {}".format(mention_markdown_user(loaner))
        try:
            how += " \\([see the plunder]({})\\)".format(loan.get_source_deeplink())
        except Exception:  # No link to the plunder is not a reason not to show the loan
            logging.warning(f"No link to the plunder of the loan {loan.id}", exc_info=True)
    else:
        how = "Asked with the /loan command"

    text = "*Expired loan*\n\n"
    text += "• Borrower: {}\n".format(mention_markdown_user(borrower))
    text += "• Loaner: {}\n".format(mention_markdown_user(loaner))
    text += "• How they got it: {}\n\n".format(how)

    text += "• Amount: ฿{}\n".format(get_belly_formatted(loan.amount))
    if not is_plunder:
        text += "• To repay \\(with the tax\\): ฿{}\n".format(
            get_belly_formatted(loan.repay_amount)
        )
    text += "• Repaid: ฿{}\n".format(get_belly_formatted(loan.amount_repaid))
    text += "• Still to repay: ฿{}\n\n".format(get_belly_formatted(loan.get_remaining_amount()))

    text += "• Date: {}\n".format(default_datetime_format(loan.date, owner))
    if not is_plunder:
        text += "• Deadline: {} \\({} ago\\)\n".format(
            default_datetime_format(loan.deadline_date, owner),
            get_elapsed_duration(loan.deadline_date),
        )
    text += "• Status: {}\n\n".format(BountyLoanStatus(loan.status).name.capitalize())

    text += "Do you want to forgive this loan? {} will get the loan forgiven notification.".format(
        mention_markdown_user(borrower)
    )

    return text


async def show_loan(
    update: Update, context: ContextTypes.DEFAULT_TYPE, owner: User, loan_id: int
) -> None:
    """
    Show a loan and ask to forgive it
    """

    loan = BountyLoan.get_or_none(BountyLoan.id == loan_id)
    if loan is None:
        await send(update, context, "That loan doesn't exist any more.")
        return

    if loan.status != BountyLoanStatus.EXPIRED:
        await show_player_loans(
            update,
            context,
            owner,
            loan.borrower,
            "That loan is not expired any more \\({}\\), so it can't be forgiven.".format(
                BountyLoanStatus(loan.status).name.lower()
            ),
        )
        return

    keyboard = [
        get_yes_no_keyboard(
            owner,
            screen=get_screen(update),
            yes_text=Emoji.YES + " Yes, forgive",
            extra_keys={
                ForgiveReservedKeys.ACTION: ForgiveAction.FORGIVE_LOAN,
                ForgiveReservedKeys.LOAN: loan.id,
            },
        )
    ]

    await send(update, context, get_loan_details_text(loan, owner), keyboard)


async def forgive_loan(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    owner: User,
    loan_id: int,
    confirmed: bool,
) -> None:
    """
    The answer to the question to forgive a loan: forgive it and tell the borrower, or go back to
    the list of the loans of the player
    """

    loan = BountyLoan.get_or_none(BountyLoan.id == loan_id)
    if loan is None:
        await send(update, context, "That loan doesn't exist any more.")
        return

    borrower: User = loan.borrower

    if not confirmed:
        await show_player_loans(update, context, owner, borrower)
        return

    if loan.status != BountyLoanStatus.EXPIRED:
        result = "That loan is not expired any more \\({}\\), so nothing was forgiven.".format(
            BountyLoanStatus(loan.status).name.lower()
        )
    else:
        amount = get_belly_formatted(loan.amount)
        forgiven = forgive_expired_loans([loan])
        if len(forgiven) == 0:
            result = "That loan is not expired any more, so nothing was forgiven."
        else:
            await send_notification(context, borrower, BountyLoanForgivenNotification(loan))
            result = (
                "Forgave the loan of ฿{} of {}. They got the loan forgiven notification.".format(
                    amount, mention_markdown_user(borrower)
                )
            )

    await show_player_loans(update, context, owner, borrower, result)


async def show_confirmation_for_everyone(
    update: Update, context: ContextTypes.DEFAULT_TYPE, owner: User, kind: ForgiveKind
) -> None:
    """
    Ask if the owner is sure to forgive the expired loans of a kind, for everyone
    """

    loans, borrowers = count_expired_loans_and_borrowers(kind.get_source())

    if kind is ForgiveKind.PLUNDER:
        question = "Do you want to forgive all expired plunder loans for everyone?"
        nothing = "There are no expired plunder loans."
    else:
        question = (
            "Do you want to forgive all loans for everyone? \\(The loans expired by /loan cmd\\)"
        )
        nothing = "There are no expired loans of the /loan command."

    if loans == 0:
        await send(update, context, nothing)
        return

    keyboard = [
        get_yes_no_keyboard(
            owner,
            screen=get_screen(update),
            extra_keys={
                ForgiveReservedKeys.ACTION: ForgiveAction.CONFIRM_ALL,
                ForgiveReservedKeys.KIND: kind,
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
        "{}\n\n{} expired {} of {} {}.".format(
            question,
            loans,
            "loan" if loans == 1 else "loans",
            borrowers,
            "player" if borrowers == 1 else "players",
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

    action = inbound_keyboard.get(ForgiveReservedKeys.ACTION)
    confirmed = inbound_keyboard.get_bool(ReservedKeyboardKeys.CONFIRM)

    match action:
        case ForgiveAction.VIEW_LOAN:
            await show_loan(
                update, context, owner, inbound_keyboard.get_int(ForgiveReservedKeys.LOAN)
            )

        case ForgiveAction.FORGIVE_LOAN:
            await forgive_loan(
                update,
                context,
                owner,
                inbound_keyboard.get_int(ForgiveReservedKeys.LOAN),
                confirmed,
            )

        case ForgiveAction.CHOOSE_KIND:
            if is_group(update):
                return

            await show_confirmation_for_everyone(
                update, context, owner, ForgiveKind(inbound_keyboard.get(ForgiveReservedKeys.KIND))
            )

        case ForgiveAction.CONFIRM_ALL:
            if is_group(update):
                return

            if not confirmed:
                stop_waiting_for_reason(owner)
                await send(update, context, "Cancelled. No loan was forgiven.")
                return

            start_waiting_for_reason(owner)
            await send(
                update,
                context,
                "Send the reason, as text. It is shown to each player in the loan forgiven "
                "notification.",
                [
                    [
                        Keyboard(
                            "Cancel",
                            info={ForgiveReservedKeys.ACTION: ForgiveAction.CANCEL},
                            screen=get_screen(update),
                        )
                    ]
                ],
            )

        case ForgiveAction.CANCEL:
            stop_waiting_for_reason(owner)
            await send(update, context, "Cancelled. No loan was forgiven.")


async def manage_reason(update: Update, context: ContextTypes.DEFAULT_TYPE, owner: User) -> None:
    """
    The owner sent the text that was asked for: the reason. Forgive the loans, show the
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
            "That request has expired, so no loan was forgiven. Use /forgive to start again.",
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

    loans = get_expired_loans(source=kind.get_source())
    forgiven = forgive_expired_loans(loans)
    if len(forgiven) == 0:
        await send(update, context, "There are no expired loans to forgive any more.")
        return

    stats = get_loan_forgive_stats(forgiven)

    await send(
        update,
        context,
        "*Loans forgiven*\n\n"
        "• Loans forgiven: {}\n"
        "• Players whose loans were forgiven: {}\n"
        "• Players that were owed: {}\n"
        "• Total forgiven: ฿{}\n\n"
        "The loan forgiven notification, with your reason, is being sent to the {} "
        "players.".format(
            stats.loans,
            stats.borrowers,
            stats.loaners,
            get_belly_formatted(stats.amount),
            stats.borrowers,
        ),
    )

    context.application.create_task(
        send_notifications_and_report(context, owner.tg_user_id, forgiven, reason)
    )


async def send_notifications_and_report(
    context: ContextTypes.DEFAULT_TYPE, owner_chat_id, loans: list[BountyLoan], reason: str
) -> None:
    """
    Send the notifications of the loans that were forgiven, and tell the owner when it is done
    """

    try:
        handled, failed = await send_loans_forgiven_notifications(context, loans, reason)
        text = "Loan forgiven notifications done: {} handled".format(handled)
        if failed > 0:
            text += ", {} could not be sent".format(failed)
        text += ". A player that blocked the bot, or turned this notification off, doesn't get it."

        with using_language(Language.ENGLISH):
            await full_message_send(context, text, chat_id=owner_chat_id)
    except Exception:
        logging.error("Error sending the loan forgiven notifications", exc_info=True)
