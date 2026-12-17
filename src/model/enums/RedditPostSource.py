from enum import IntEnum


class RedditPostSource(IntEnum):
    """
    How a reddit post got to a chat of a group (what the settings of the chat do with it: "delete
    the previous post" only replaces the posts that the bot chose, not the ones that people asked for)
    """

    INTERVAL = 1  # The post of the turn of a subreddit, sent on the schedule of the chat
    INSTANT = 2  # A new post of a subreddit, sent as soon as it was posted
    LINK = 3  # The post of a link that someone sent in the chat
    SEEN = 4  # Not sent to the chat: it is only remembered, so that it is not sent

    def is_chosen_by_the_bot(self) -> bool:
        """
        :return: True if the bot chose the post (the ones of the schedule and the new ones)
        """
        return self in (RedditPostSource.INTERVAL, RedditPostSource.INSTANT)
