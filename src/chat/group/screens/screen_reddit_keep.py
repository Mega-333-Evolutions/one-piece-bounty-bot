import datetime

from src.tg_compat import Update
from src.tg_compat.ext import ContextTypes

import resources.phrases as phrases
from src.model.GroupChat import GroupChat
from src.service import reddit_group_service
from src.service.message_service import full_message_send
from src.service.reddit_group_service import KeepTimeError

MINUTES_IN_HOUR = 60
MINUTES_IN_DAY = 24 * MINUTES_IN_HOUR


async def manage(
    update: Update, context: ContextTypes.DEFAULT_TYPE, group_chat: GroupChat
) -> None:
    """
    Manage the keep command: an admin of the chat replies to a Reddit post that I sent with /keep
    (the post is kept for good) or /keep 1h (the post is kept for that time, and I delete it when the
    time is up). Whether it is an admin, and a reply, was checked before this (see Command.py)
    :param update: The update object
    :param context: The context object
    :param group_chat: The group chat
    :return: None
    """

    message = update.effective_message

    # What is written after the command is read here, from the message: the command object is shared
    # by all the messages that come at the same time
    parts = (message.text or "").split(maxsplit=1)
    time_text = parts[1] if len(parts) > 1 else ""

    replied_message = message.reply_to_message
    post = (
        None
        if replied_message is None
        else reddit_group_service.get_post_by_message_id(group_chat, replied_message.message_id)
    )
    if post is None:
        await full_message_send(
            context, phrases.GRP_REDDIT_KEEP_NOT_A_POST, update=update, add_delete_button=True
        )
        return

    duration = None
    if time_text.strip():
        duration = reddit_group_service.parse_keep_time(time_text)

        if duration is KeepTimeError.INVALID:
            await full_message_send(
                context,
                phrases.GRP_REDDIT_KEEP_INVALID_TIME,
                update=update,
                add_delete_button=True,
            )
            return

        if duration is KeepTimeError.TOO_LONG:
            await full_message_send(
                context,
                phrases.GRP_REDDIT_KEEP_TOO_LONG.format(reddit_group_service.MAX_KEEP_DAYS),
                update=update,
                add_delete_button=True,
            )
            return

    reddit_group_service.keep_post(post, duration)

    if duration is None:
        text = phrases.GRP_REDDIT_KEEP_FOREVER
    else:
        text = phrases.GRP_REDDIT_KEEP_TIMED.format(get_duration_text(duration))

    await full_message_send(context, text, update=update, add_delete_button=True)


def get_duration_text(duration: datetime.timedelta) -> str:
    """
    Get a time as it is shown: in days if it is whole days, in hours if it is whole hours, in minutes
    otherwise
    :param duration: The time (whole minutes)
    :return: The text
    """

    minutes = int(duration.total_seconds() // 60)

    if minutes % MINUTES_IN_DAY == 0:
        return phrases.GRP_REDDIT_DAYS.format(minutes // MINUTES_IN_DAY)

    if minutes % MINUTES_IN_HOUR == 0:
        return phrases.GRP_REDDIT_HOURS.format(minutes // MINUTES_IN_HOUR)

    return phrases.GRP_REDDIT_MINUTES.format(minutes)
