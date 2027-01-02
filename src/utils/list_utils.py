def chunked(items: list, size: int):
    """
    Split a list in lists of at most the given size, for the database statements that change many
    rows at once (a statement with too many values is refused by some databases)
    :param items: The list
    :param size: The biggest size of a part
    :return: The parts, in order
    """

    for start in range(0, len(items), size):
        yield items[start : start + size]
