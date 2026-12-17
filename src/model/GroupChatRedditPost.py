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

    class Meta:
        db_table = "group_chat_reddit_post"
        indexes = (
            (("group_chat", "short_link"), True),
            (("group_chat", "is_deleted", "sent_date"), False),
        )


GroupChatRedditPost.create_table()
