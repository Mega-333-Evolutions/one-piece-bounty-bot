import datetime

from peewee import *

from src.model.BaseModel import BaseModel
from src.model.GroupChat import GroupChat
from src.model.enums.RedditPostSource import RedditPostSource


class GroupChatRedditPost(BaseModel):
    """
    Group Chat Reddit Post class: a reddit post that was sent to a chat of a group (or that is only
    remembered, so that it is not sent: message_id is None). The chat has one row for each post, and
    it keeps the row after the message was deleted, because the post must not be sent again while
    it is still among the hot ones of its subreddit. The sent_date is in UTC, without a timezone
    """

    group_chat: GroupChat | ForeignKeyField = ForeignKeyField(
        GroupChat, backref="reddit_posts", on_delete="CASCADE"
    )
    short_link: str | CharField = CharField(max_length=99)
    subreddit: str | CharField = CharField(max_length=32, null=True)
    message_id: int | BigIntegerField = BigIntegerField(null=True)
    source: int | SmallIntegerField = SmallIntegerField(default=int(RedditPostSource.INTERVAL))
    sent_date: datetime.datetime | DateTimeField = DateTimeField()
    is_deleted: bool | BooleanField = BooleanField(default=False)

    # An admin of the chat kept the post (/keep, in reply to it): the auto delete, the keep latest and
    # the delete previous leave it alone, and it is not counted among the latest posts. Without
    # keep_until the bot never deletes it. With it, the bot deletes it at that time (in UTC, without a
    # timezone) and not before, whatever the chat deletes, also a chat that deletes nothing.
    # is_kept may be empty, which is the same as False: the rows that were there before /keep have
    # no value, and so a row saved by the code from before /keep (a rollback of the bot) is not refused
    # by PostgreSQL for a NOT NULL column that this code did not know
    is_kept: bool | BooleanField = BooleanField(default=False, null=True)
    keep_until: datetime.datetime | DateTimeField = DateTimeField(null=True)

    class Meta:
        db_table = "group_chat_reddit_post"
        indexes = (
            (("group_chat", "short_link"), True),
            (("group_chat", "is_deleted", "sent_date"), False),
        )


GroupChatRedditPost.create_table()

# Auto-migrate: the two columns of /keep. Each in a try of its own, so that a column that is there
# already does not stop the other one from being added
try:
    from playhouse.migrate import SchemaMigrator, migrate as pw_migrate
    from src.model.BaseModel import db_obj

    _migrator = SchemaMigrator.from_database(db_obj.get_db())
    pw_migrate(
        _migrator.add_column(
            "group_chat_reddit_post", "is_kept", BooleanField(default=False, null=True)
        ),
    )
except Exception:
    pass  # Column already exists

try:
    from playhouse.migrate import SchemaMigrator, migrate as pw_migrate
    from src.model.BaseModel import db_obj

    _migrator = SchemaMigrator.from_database(db_obj.get_db())
    pw_migrate(
        _migrator.add_column("group_chat_reddit_post", "keep_until", DateTimeField(null=True)),
    )
except Exception:
    pass  # Column already exists

# Auto-migrate: index on keep_until. The posts whose time is up are looked for every minute
try:
    from playhouse.migrate import SchemaMigrator, migrate as pw_migrate
    from src.model.BaseModel import db_obj

    _migrator = SchemaMigrator.from_database(db_obj.get_db())
    pw_migrate(
        _migrator.add_index("group_chat_reddit_post", ("keep_until",), unique=False),
    )
except Exception:
    pass  # Index already exists
