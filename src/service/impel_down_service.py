from dataclasses import dataclass
from datetime import datetime

from peewee import Update
from src.tg_compat.ext import ContextTypes

from resources import phrases
from src.model.ImpelDownLog import ImpelDownLog
from src.model.User import User
from src.model.enums.Notification import (
    ImpelDownNotificationRestrictionPlaced,
    ImpelDownNotificationRestrictionRemoved,
    ImpelDownBailPostedNotification,
)
from src.model.enums.ReservedKeyboardKeys import ReservedKeyboardKeys
from src.model.enums.Screen import Screen
from src.model.enums.impel_down.ImpelDownBountyAction import ImpelDownBountyAction
from src.model.enums.impel_down.ImpelDownPrisonerKind import ImpelDownPrisonerKind
from src.model.enums.impel_down.ImpelDownSentenceType import ImpelDownSentenceType
from src.model.enums.impel_down.ImpelDownSource import ImpelDownSource
from src.model.pojo.Keyboard import Keyboard
from src.service.notification_service import send_notification, send_notifications_batch
from src.utils.list_utils import chunked

# Players in one database statement, when many are freed at once
DATABASE_BATCH_SIZE = 500


async def add_sentence(
    context: ContextTypes.DEFAULT_TYPE,
    user: User,
    sentence_type: ImpelDownSentenceType,
    bounty_action: ImpelDownBountyAction,
    release_date: datetime,
    reason: str,
    source: ImpelDownSource,
    external_id: int = None,
    should_send_notification: bool = True,
) -> None:
    """
    Save impel down status
    :param context: Telegram context
    :param user: User
    :param sentence_type: Sentence type
    :param bounty_action: Bounty action
    :param release_date: Release date
    :param reason: Reason
    :param source: Source
    :param external_id: External id
    :param should_send_notification: If a notification should be sent
    :return:
    """

    impel_down_log = ImpelDownLog()
    impel_down_log.user = user
    impel_down_log.sentence_type = sentence_type
    impel_down_log.bounty_action = bounty_action
    impel_down_log.previous_bounty = user.bounty
    impel_down_log.reason = reason
    impel_down_log.source = source
    impel_down_log.external_id = external_id

    user.impel_down_is_permanent = sentence_type is ImpelDownSentenceType.PERMANENT
    user.impel_down_release_date = (
        None
        if sentence_type in [ImpelDownSentenceType.NONE, ImpelDownSentenceType.PERMANENT]
        else release_date
    )
    impel_down_log.is_permanent = sentence_type is ImpelDownSentenceType.PERMANENT
    impel_down_log.release_date_time = user.impel_down_release_date

    if bounty_action is ImpelDownBountyAction.HALVE:
        user.bounty //= 2
    elif bounty_action is ImpelDownBountyAction.ERASE:
        user.bounty = 0

    impel_down_log.new_bounty = user.bounty

    if should_send_notification:
        notification = ImpelDownNotificationRestrictionPlaced(
            sentence_type, release_date, bounty_action, reason, impel_down_log
        )
        await send_notification(context, user, notification)

    impel_down_log.save()


async def post_bail(
    context: ContextTypes.DEFAULT_TYPE,
    update: Update,
    impel_down_log: ImpelDownLog,
    payer: User,
    should_save_payer: bool = False,
) -> None:
    """
    Post bail
    :param context: The context
    :param update: The update
    :param impel_down_log: The impel down log
    :param payer: The user posting bail
    :param should_save_payer: If the payer should be saved
    :return: None
    """
    from src.service.bounty_service import add_or_remove_bounty

    bail = impel_down_log.get_bail()
    prisoner: User = impel_down_log.user

    # Remove from payer
    await add_or_remove_bounty(
        payer, bail, add=False, update=update, should_save=should_save_payer
    )

    prisoner.impel_down_release_date = datetime.now()
    impel_down_log.bail_payer = payer
    impel_down_log.bail_amount = bail
    impel_down_log.bail_date = datetime.now()

    # Send notification to the prisoner if they did not pay
    if prisoner != payer:
        await send_notification(
            context, prisoner, ImpelDownBailPostedNotification(impel_down_log), update=update
        )

    prisoner.save()
    impel_down_log.save()


def get_post_bail_deeplink_button(impel_down_log: ImpelDownLog) -> Keyboard | None:
    """
    Get the post bail deeplink
    :param impel_down_log: The impel down log
    :return: The deeplink
    """

    if impel_down_log is None:
        return None

    if impel_down_log.sentence_type != ImpelDownSentenceType.TEMPORARY:
        return None

    return Keyboard(
        text=phrases.KEY_POST_BAIL,
        info={ReservedKeyboardKeys.DEFAULT_PRIMARY_KEY: impel_down_log.user.id},
        screen=Screen.PVT_POST_BAIL,
        is_deeplink=True,
    )


def get_arrested_condition():
    """
    Get the condition of the players that are in Impel Down, the same that User.is_arrested()
    checks on one player
    :return: The condition
    """

    return (User.impel_down_is_permanent == True) | (  # noqa: E712
        User.impel_down_release_date > datetime.now()
    )


@dataclass
class Prisoner:
    """
    A player that is in Impel Down, with the log of the sentence that keeps them there
    """

    user: User
    log: ImpelDownLog | None

    @property
    def kind(self) -> ImpelDownPrisonerKind:
        """
        How the prisoner got to Impel Down: by losing a plunder, or else by the dashboard (the
        dashboard doesn't write where a sentence comes from, so it is every sentence that the
        bot didn't write because of a plunder)
        """

        if self.log is not None and self.log.source == ImpelDownSource.PLUNDER.value:
            return ImpelDownPrisonerKind.PLUNDER

        return ImpelDownPrisonerKind.RULES_BREAK

    @property
    def is_permanent(self) -> bool:
        return bool(self.user.impel_down_is_permanent)


def get_current_logs(user_ids: list[int]) -> dict[int, ImpelDownLog]:
    """
    Get the current log of each of the players that is in Impel Down: the one that
    ImpelDownLog.get_current_for_user gives (the latest one that is in effect, not reversed and
    not bailed), for many players with few statements
    :param user_ids: The ids of the players
    :return: The log by the id of the player. A player without one is not in it
    """

    logs: dict[int, ImpelDownLog] = {}

    for chunk in chunked(user_ids, DATABASE_BATCH_SIZE):
        query = (
            ImpelDownLog.select()
            .where(
                ImpelDownLog.user.in_(chunk)
                & (ImpelDownLog.is_reversed == False)  # noqa: E712
                & (
                    (ImpelDownLog.is_permanent == True)  # noqa: E712
                    | (ImpelDownLog.release_date_time > datetime.now())
                )
                & ImpelDownLog.bail_date.is_null()
            )
            .order_by(ImpelDownLog.id.desc())
        )

        for log in query:
            # The newest comes first
            logs.setdefault(log.user_id, log)

    return logs


def get_prisoner(user: User) -> Prisoner | None:
    """
    Get a player as a prisoner
    :param user: The player
    :return: The prisoner, or None if the player is not in Impel Down
    """

    if not user.is_arrested():
        return None

    return Prisoner(user, ImpelDownLog.get_current_for_user(user))


def get_prisoners(kind: ImpelDownPrisonerKind = None) -> list[Prisoner]:
    """
    Get the players that are in Impel Down, for the owner's /free
    :param kind: Only the ones that got there this way. None for all of them
    :return: The prisoners
    """

    users = list(User.select().where(get_arrested_condition()).order_by(User.id))
    logs = get_current_logs([user.id for user in users])
    prisoners = [Prisoner(user, logs.get(user.id)) for user in users]

    if kind is not None:
        prisoners = [prisoner for prisoner in prisoners if prisoner.kind is kind]

    return prisoners


def free_prisoners(prisoners: list[Prisoner], reason: str = None) -> list[Prisoner]:
    """
    Free prisoners for the owner's /free, many at a time, as the dashboard does it: the sentence
    of the player ends and a line with no sentence is added to the logs of Impel Down (with the
    reason, if any). It doesn't send the notifications (see send_restriction_removed_notifications).
    A player that is not in Impel Down any more (paid the bail, or served the sentence, since the
    list was made) is left as it is
    :param prisoners: The prisoners to free
    :param reason: The reason typed by the owner, if any
    :return: The prisoners that were freed. The players in them are as they were before
    """

    freed: list[Prisoner] = []

    for chunk in chunked(prisoners, DATABASE_BATCH_SIZE):
        ids = [prisoner.user.id for prisoner in chunk]

        with User._meta.database.atomic():
            bounties = {
                row.id: row.bounty
                for row in User.select(User.id, User.bounty).where(
                    User.id.in_(ids) & get_arrested_condition()
                )
            }

            if len(bounties) == 0:
                continue

            User.update(impel_down_is_permanent=False, impel_down_release_date=None).where(
                User.id.in_(list(bounties))
            ).execute()

            now = datetime.now()
            ImpelDownLog.insert_many(
                [
                    {
                        ImpelDownLog.user: user_id,
                        ImpelDownLog.sentence_type: None,
                        ImpelDownLog.source: ImpelDownSource.ADMIN.value,
                        ImpelDownLog.release_date_time: None,
                        ImpelDownLog.is_permanent: False,
                        ImpelDownLog.bounty_action: None,
                        ImpelDownLog.reason: reason or None,
                        ImpelDownLog.previous_bounty: bounty,
                        ImpelDownLog.new_bounty: bounty,
                        ImpelDownLog.message_sent: True,
                        ImpelDownLog.is_reversed: False,
                        ImpelDownLog.date: now,
                    }
                    for user_id, bounty in bounties.items()
                ]
            ).execute()

        freed += [prisoner for prisoner in chunk if prisoner.user.id in bounties]

    return freed


@dataclass
class FreeStats:
    """
    What a /free for everyone did
    """

    prisoners: int  # Players that were freed
    temporary: int  # Of them, the ones with a sentence that had an end
    permanent: int  # Of them, the ones with a permanent sentence


def get_free_stats(prisoners: list[Prisoner]) -> FreeStats:
    """
    Get the statistics of the prisoners that were freed
    :param prisoners: The prisoners
    :return: The statistics
    """

    permanent = len([prisoner for prisoner in prisoners if prisoner.is_permanent])

    return FreeStats(
        prisoners=len(prisoners),
        temporary=len(prisoners) - permanent,
        permanent=permanent,
    )


async def send_restriction_removed_notifications(
    context: ContextTypes.DEFAULT_TYPE, prisoners: list[Prisoner], reason: str = None
) -> tuple[int, int]:
    """
    Send the restriction removed notification to each of the prisoners that were freed, one after
    the other
    :param context: The context
    :param prisoners: The prisoners that were freed
    :param reason: The reason typed by the owner, if any
    :return: The number of notifications handled and the number that raised an error
    """

    items = [
        (prisoner.user, ImpelDownNotificationRestrictionRemoved(reason=reason))
        for prisoner in prisoners
    ]

    return await send_notifications_batch(context, items)
