import datetime

from peewee import *

from src.model.BaseModel import BaseModel
from src.model.GroupChat import GroupChat

# The timezone that a chat posts in until it picks another one (the posts are sent at whole hours
# of it)
DEFAULT_TIMEZONE = "Asia/Kolkata"

# How often a chat gets a reddit post until it picks another time, in hours
DEFAULT_FREQUENCY_HOURS = 2


class GroupChatReddit(BaseModel):
    """
    Group Chat Reddit class: the reddit settings of a chat of a group (the chat of the group, or one
    of its topics). The row of a chat is made the first time that the settings of it are asked for.
    Every date of it is in UTC, without a timezone
    """

    group_chat: GroupChat | ForeignKeyField = ForeignKeyField(
        GroupChat, backref="reddit_settings", on_delete="CASCADE", unique=True
    )

    # Reddit: the posts that the bot sends to the chat
    is_enabled: bool | BooleanField = BooleanField(default=False)

    # The posts of the links that people send
    links_enabled: bool | BooleanField = BooleanField(default=True)
    links_admins_only: bool | BooleanField = BooleanField(default=False)  # False: everyone
    links_only_enabled_subreddits: bool | BooleanField = BooleanField(default=True)
    links_delete_message: bool | BooleanField = BooleanField(default=False)

    # The posts that the bot chooses, one for every time of the frequency
    frequency_enabled: bool | BooleanField = BooleanField(default=True)
    frequency_hours: int | SmallIntegerField = SmallIntegerField(default=DEFAULT_FREQUENCY_HOURS)
    timezone_enabled: bool | BooleanField = BooleanField(default=True)
    timezone: str | CharField = CharField(max_length=64, default=DEFAULT_TIMEZONE)
    next_post_date: datetime.datetime | DateTimeField = DateTimeField(null=True)
    # The slot (see GroupChatRedditSubreddit) of the subreddit that the last post was from, -1 if there
    # is none. The turn of the next post is the one of the subreddit that comes after it
    last_subreddit_slot: int | SmallIntegerField = SmallIntegerField(default=-1)
    # How many times in a row the post of the schedule could not be sent for a reason that goes away
    # by itself (Telegram or reddit are failing)
    failed_attempts: int | SmallIntegerField = SmallIntegerField(default=0)

    # The posts that are sent as soon as they are posted on the subreddits. While it is on, the
    # frequency and the timezone are off, and the two *_auto_disabled say which of them it turned
    # off (and will turn on again)
    instant_enabled: bool | BooleanField = BooleanField(default=False)
    instant_since: datetime.datetime | DateTimeField = DateTimeField(null=True)
    frequency_auto_disabled: bool | BooleanField = BooleanField(default=False)
    timezone_auto_disabled: bool | BooleanField = BooleanField(default=False)

    # What happens to the posts that were sent
    auto_delete_minutes: int | IntegerField = IntegerField(null=True)  # None: never
    # The time that the auto delete had when its switch turned it off, which the switch brings back
    # when it turns it on again (None: the switch did not turn it off)
    auto_delete_last_minutes: int | IntegerField = IntegerField(null=True)
    delete_previous: bool | BooleanField = BooleanField(default=False)
    capacity: int | SmallIntegerField = SmallIntegerField(null=True)  # None: no limit

    # What the bot waits for in this chat: the answer to a message of it (a subreddit, a place for the
    # timezone), from the admin that was asked
    pending_action: str | CharField = CharField(max_length=16, null=True)
    pending_message_id: int | BigIntegerField = BigIntegerField(null=True)
    pending_slot: int | SmallIntegerField = SmallIntegerField(null=True)
    pending_date: datetime.datetime | DateTimeField = DateTimeField(null=True)

    class Meta:
        db_table = "group_chat_reddit"


GroupChatReddit.create_table()

# Auto-migrate: add the column of the time that the switch of the auto delete brings back
try:
    from playhouse.migrate import SchemaMigrator, migrate as pw_migrate
    from src.model.BaseModel import db_obj

    _migrator = SchemaMigrator.from_database(db_obj.get_db())
    pw_migrate(
        _migrator.add_column(
            "group_chat_reddit", "auto_delete_last_minutes", IntegerField(null=True)
        ),
    )
except Exception:
    pass  # Column already exists
