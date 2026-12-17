from peewee import *

from src.model.BaseModel import BaseModel
from src.model.GroupChatReddit import GroupChatReddit


class GroupChatRedditSubreddit(BaseModel):
    """
    Group Chat Reddit Subreddit class: a subreddit that a chat of a group posts from. A chat has up to
    five. The slot (0 to 4) is what a subreddit is known by, and the order of the turns: the one of
    the next post is the next slot that has an enabled subreddit
    """

    reddit: GroupChatReddit | ForeignKeyField = ForeignKeyField(
        GroupChatReddit, backref="subreddits", on_delete="CASCADE"
    )
    slot: int | SmallIntegerField = SmallIntegerField()
    name: str | CharField = CharField(max_length=32)  # Without the r/
    is_enabled: bool | BooleanField = BooleanField(default=True)

    class Meta:
        db_table = "group_chat_reddit_subreddit"
        indexes = ((("reddit", "slot"), True),)


GroupChatRedditSubreddit.create_table()
