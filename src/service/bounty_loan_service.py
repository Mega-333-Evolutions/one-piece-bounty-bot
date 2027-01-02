import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from peewee import fn
from src.tg_compat.ext import ContextTypes

from src.model.BountyLoan import BountyLoan
from src.model.GroupChat import GroupChat
from src.model.User import User
from src.model.enums.BountyLoanSource import BountyLoanSource
from src.model.enums.BountyLoanStatus import BountyLoanStatus
from src.model.enums.Notification import (
    BountyLoanExpiredNotification,
    BountyLoanForgivenNotification,
)
from src.service.notification_service import send_notification, send_notifications_batch
from src.utils.list_utils import chunked

# Loans or players in one database statement, when many are changed at once
DATABASE_BATCH_SIZE = 500


async def set_expired_bounty_loans(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Set expired bounty loans
    :param context: The context
    :return: None
    """
    # Get all expired bounty loans
    expired_bounty_loans: list[BountyLoan] = BountyLoan.select().where(
        (BountyLoan.status == BountyLoanStatus.ACTIVE)
        & (BountyLoan.deadline_date < datetime.now())
    )

    for expired_bounty_loan in expired_bounty_loans:
        # Set expired
        expired_bounty_loan.status = BountyLoanStatus.EXPIRED
        expired_bounty_loan.save()

        # Send notification to the borrower
        await send_notification(
            context,
            expired_bounty_loan.borrower,
            BountyLoanExpiredNotification(expired_bounty_loan),
        )


def add_loan(
    loaner: User,
    borrower: User,
    amount: int,
    group_chat: GroupChat,
    source: BountyLoanSource,
    message_id: int = None,
    tax_percentage: float = 0,
    repay_amount: int = None,
    duration: int = 0,
    status: BountyLoanStatus = BountyLoanStatus.ACTIVE,
    external_id: int = None,
) -> BountyLoan:
    """
    Create a bounty loan
    :param loaner: The loaner
    :param borrower: The borrower
    :param amount: The amount
    :param group_chat: The group chat
    :param source: The source
    :param message_id: The message id
    :param tax_percentage: The tax percentage
    :param repay_amount: The repay amount
    :param duration: The duration in seconds. If 0, will set status to EXPIRED
    :param status: The status
    :param external_id: The external id
    :return: The bounty loan
    """
    if duration == 0:
        status = BountyLoanStatus.EXPIRED

    if source is not BountyLoanSource.USER and external_id is None:
        raise ValueError("External id is required for non-user source")

    if repay_amount is None:
        repay_amount = amount

    loan: BountyLoan = BountyLoan()
    loan.loaner = loaner
    loan.borrower = borrower
    loan.amount = amount
    loan.tax_percentage = tax_percentage
    loan.repay_amount = repay_amount
    loan.duration = duration
    loan.deadline_date = datetime.now() + timedelta(seconds=duration)
    loan.status = status
    loan.group_chat = group_chat
    loan.message_id = message_id
    loan.source = source.value
    loan.external_id = external_id
    loan.save()

    return loan


def get_expired_loans_condition(source: BountyLoanSource = None, borrower: User = None):
    """
    Get the condition of the expired loans
    :param source: Only the loans that come from the source: PLUNDER for the loans of a lost
    plunder, USER for the ones of the /loan command (a loan saved before the source existed has
    none and is one of those). None for all of them
    :param borrower: Only the loans of this player. None for all of them
    :return: The condition
    """

    condition = BountyLoan.status == BountyLoanStatus.EXPIRED

    if source is BountyLoanSource.PLUNDER:
        condition &= BountyLoan.source == BountyLoanSource.PLUNDER.value
    elif source is BountyLoanSource.USER:
        condition &= BountyLoan.source.is_null() | (
            BountyLoan.source != BountyLoanSource.PLUNDER.value
        )

    if borrower is not None:
        condition &= BountyLoan.borrower == borrower

    return condition


def get_expired_loans(
    source: BountyLoanSource = None, borrower: User = None, limit: int = None
) -> list[BountyLoan]:
    """
    Get the expired loans, the newest first, for the owner's /forgive
    :param source: See get_expired_loans_condition
    :param borrower: See get_expired_loans_condition
    :param limit: The most loans to get. None for all of them
    :return: The loans
    """

    query = (
        BountyLoan.select()
        .where(get_expired_loans_condition(source, borrower))
        .order_by(BountyLoan.date.desc(), BountyLoan.id.desc())
    )
    if limit is not None:
        query = query.limit(limit)

    return list(query)


def count_expired_loans(source: BountyLoanSource = None, borrower: User = None) -> int:
    """
    Count the expired loans
    :param source: See get_expired_loans_condition
    :param borrower: See get_expired_loans_condition
    :return: The number of loans
    """

    return BountyLoan.select().where(get_expired_loans_condition(source, borrower)).count()


def count_expired_loans_and_borrowers(source: BountyLoanSource = None) -> tuple[int, int]:
    """
    Count the expired loans and the players that have them
    :param source: See get_expired_loans_condition
    :return: The number of loans and the number of players
    """

    loans, borrowers = (
        BountyLoan.select(fn.COUNT(BountyLoan.id), fn.COUNT(fn.DISTINCT(BountyLoan.borrower)))
        .where(get_expired_loans_condition(source))
        .scalar(as_tuple=True)
    )

    return loans or 0, borrowers or 0


def forgive_expired_loans(loans: list[BountyLoan]) -> list[BountyLoan]:
    """
    Forgive loans for the owner's /forgive, many at a time. It doesn't send the notifications
    (see send_loans_forgiven_notifications). A loan that is not expired any more (the borrower
    paid it, or somebody forgave it, since the list was made) is left as it is
    :param loans: The loans to forgive
    :return: The loans that were forgiven
    """

    now = datetime.now()
    forgiven: list[BountyLoan] = []

    for chunk in chunked(loans, DATABASE_BATCH_SIZE):
        ids = [loan.id for loan in chunk]

        with BountyLoan._meta.database.atomic():
            still_expired = {
                row.id
                for row in BountyLoan.select(BountyLoan.id).where(
                    BountyLoan.id.in_(ids) & (BountyLoan.status == BountyLoanStatus.EXPIRED)
                )
            }

            if len(still_expired) == 0:
                continue

            updated = (
                BountyLoan.update(status=BountyLoanStatus.FORGIVEN, forgiven_date=now)
                .where(
                    BountyLoan.id.in_(list(still_expired))
                    & (BountyLoan.status == BountyLoanStatus.EXPIRED)
                )
                .execute()
            )

        if updated != len(still_expired):
            logging.warning(
                f"Forgave {updated} loans but {len(still_expired)} were expired: a loan changed "
                f"while the loans were being forgiven"
            )

        for loan in chunk:
            if loan.id in still_expired:
                loan.status = BountyLoanStatus.FORGIVEN
                loan.forgiven_date = now
                forgiven.append(loan)

    return forgiven


@dataclass
class LoanForgiveStats:
    """
    What a /forgive for everyone did
    """

    loans: int  # Loans forgiven
    borrowers: int  # Players whose loans were forgiven
    loaners: int  # Players that were owed what was forgiven
    amount: int  # What was still to be paid on the loans, so what was forgiven


def get_loan_forgive_stats(loans: list[BountyLoan]) -> LoanForgiveStats:
    """
    Get the statistics of the loans that were forgiven
    :param loans: The loans
    :return: The statistics
    """

    return LoanForgiveStats(
        loans=len(loans),
        borrowers=len({loan.borrower_id for loan in loans}),
        loaners=len({loan.loaner_id for loan in loans}),
        amount=sum(max(loan.repay_amount - loan.amount_repaid, 0) for loan in loans),
    )


async def send_loans_forgiven_notifications(
    context: ContextTypes.DEFAULT_TYPE, loans: list[BountyLoan], reason: str = None
) -> tuple[int, int]:
    """
    Send the loan forgiven notification to the borrower of each loan, one after the other
    :param context: The context
    :param loans: The loans that were forgiven
    :param reason: The reason typed by the owner, if any
    :return: The number of notifications handled and the number that raised an error
    """

    items = []
    for chunk in chunked(loans, DATABASE_BATCH_SIZE):
        # Read the players of a part at once, and not each one when its notification is built
        player_ids = {loan.borrower_id for loan in chunk} | {loan.loaner_id for loan in chunk}
        players = {
            player.id: player for player in User.select().where(User.id.in_(list(player_ids)))
        }

        for loan in chunk:
            borrower = players.get(loan.borrower_id)
            if borrower is None or loan.loaner_id not in players:
                continue

            loan.borrower = borrower
            loan.loaner = players[loan.loaner_id]
            items.append((borrower, BountyLoanForgivenNotification(loan, reason=reason)))

    return await send_notifications_batch(context, items)
