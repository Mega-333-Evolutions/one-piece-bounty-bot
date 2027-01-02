from enum import StrEnum


class ImpelDownPrisonerKind(StrEnum):
    """
    How a prisoner got to Impel Down, for the owner's /free
    """

    # Sent to Impel Down by losing a plunder
    PLUNDER = "plunder"
    # Sent to Impel Down by breaking the rules of the bot: by the dashboard. Every prisoner that
    # was not sent by a plunder (the dashboard doesn't write where a sentence comes from)
    RULES_BREAK = "rules"
