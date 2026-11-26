import asyncio
import dataclasses
import functools
import itertools
import logging
import os
import re
import threading
import time
import unicodedata

from confusable_homoglyphs import confusables
from PIL import Image, ImageDraw, ImageFont
from PIL import features as pil_features
from src.tg_compat import Update
from unidecode import unidecode
from wantedposter.wantedposter import (
    WantedPoster,
    VerticalAlignment,
    CaptureCondition,
    Effect,
    Stamp,
    BOUNTY_POSTER_NAME_TEXTURE_PATH,
    BOUNTY_POSTER_NAME_FONT_SIZE,
    BOUNTY_POSTER_NAME_MAX_W,
    BOUNTY_POSTER_NAME_H,
    BOUNTY_POSTER_NAME_START_Y,
)

import constants as c
from src.model.Leaderboard import Leaderboard
from src.model.LeaderboardUser import LeaderboardUser
from src.model.User import User
from src.model.enums.BossType import BossType
from src.model.enums.LeaderboardRank import LeaderboardRank, get_rank_by_index
from src.service.devil_fruit_service import user_has_eaten_devil_fruit
from src.utils.download_utils import generate_temp_file_path

# Native-script rendering (see NATIVE_SCRIPT_FONT_MAP below) needs Pillow's raqm text layout
# engine for correct shaping/direction (e.g. Arabic letter joining). Not every environment's
# Pillow build/system libraries have it available -- when it's missing, Pillow doesn't fail
# gracefully, it raises a hard error the moment a direction/shaping argument is used. Checked
# once here so native-script rendering can be skipped safely (falling back to the existing
# transliteration pipeline) on environments where it's not supported, instead of crashing
RAQM_AVAILABLE = pil_features.check("raqm")

# Fallback name used in the extremely rare case where, after sanitization, nothing
# usable is left of a player's name (e.g. it was made up entirely of emoji/symbols)
BOUNTY_POSTER_FALLBACK_NAME = "Unknown"

# A poster that took this many seconds (or more) to get ready is logged on INFO with where the
# time went (the style, the profile photo, the drawing), the quicker ones only on DEBUG
SLOW_POSTER_LOG_SECONDS = 1.5

# Scripts a player's name can be shown in as-is, instead of being transliterated to English.
# Each entry maps the Unicode script name (the prefix of unicodedata.name() for a character in
# that script, e.g. "ARABIC LETTER SEEN" -> "ARABIC") to a font file that supports it and its
# writing direction. The poster's own font (Playfair Display) only covers Latin, so showing any
# of these scripts as-is means bypassing the poster library's name rendering for a custom one
# (see _build_mixed_script_name_component). Not exhaustive -- add an entry here (and the
# matching font file under assets/fonts) to support more scripts
NATIVE_SCRIPT_FONT_MAP = {
    "ARABIC": (os.path.join(c.ASSETS_FONTS_DIR, "NotoSansArabic-Bold.ttf"), "rtl"),
    "DEVANAGARI": (os.path.join(c.ASSETS_FONTS_DIR, "NotoSansDevanagari-Bold.ttf"), "ltr"),
}

# Used for the Latin/neutral portions of a name that also contains native-script text (see
# _build_mixed_script_name_component), so that e.g. "apple سیب FARZIN" shows "apple"/"FARZIN" as
# actual Latin glyphs instead of unsupported-glyph placeholder boxes (NotoSansArabic/Devanagari
# don't cover Latin). Matches the poster library's own name font. It doesn't have every
# character: one it has no glyph for is drawn as a blank gap (see _segment_by_script)
LATIN_NAME_FONT_PATH = os.path.join(c.ASSETS_FONTS_DIR, "Blogger_Sans-Bold.otf")

# Whether a font has a glyph for a character is found out by drawing the character with it (see
# _font_can_draw), on a small canvas of this size, and comparing it with what the font draws for a
# character that no font has: for that, the Latin font above draws nothing at all, and the native
# script fonts draw an empty box
_GLYPH_PROBE_FONT_SIZE = 48
_GLYPH_PROBE_CANVAS_SIZE = (240, 240)
_GLYPH_PROBE_ORIGIN = (80, 160)
_MISSING_GLYPH_PROBE_CHAR = "\U0010ffff"
_glyph_probe_lock = threading.Lock()


# "Fancy font" generators (common for Discord/Telegram display names) often reuse characters
# from completely unrelated scripts purely because they look like Latin letters (e.g. Canadian
# Aboriginal Syllabics, Cherokee). unidecode has no way to know this -- it transliterates based
# on the character's real phonetic meaning, not its visual shape, so these end up turning into
# unrelated syllables (e.g. "ᖇ" looks like "R" but unidecode reads it as the Cree syllable
# "tlhi", "Ꮿ" looks like "W" but unidecode reads it as the Cherokee syllable "ya"). This map
# catches reported cases by mapping the visual look-alike directly to the Latin letter it's
# actually being used to represent, bypassing unidecode for these characters. Not exhaustive --
# there are many different "fancy font" styles in the wild -- but can be extended here whenever
# a new one is reported
FANCY_FONT_LOOKALIKE_CHAR_MAP = {
    "ᖇ": "R",  # Canadian Syllabics Tlhi, used to look like "R"
    "ᑢ": "C",  # Canadian Syllabics West-Cree Twa, used to look like "C"
    "ᒪ": "L",  # Canadian Syllabics Ma, used to look like "L"
    "ᘿ": "E",  # Canadian Syllabics Carrier Tla, used to look like "E"
    "Ꮋ": "H",  # Cherokee Letter Mi, used to look like "H"
    "Ꮿ": "W",  # Cherokee Letter Ya, used to look like "W"
    "Ꮇ": "M",  # Cherokee Letter Lu, used to look like "M"
    # The rest of the alphabet that the "ᗩᗷᑕᗪᗴᖴᘜᕼ..." style of the fancy text generators is
    # written with (the ones that unidecode read right already, like "ᗷ" or "ᕼ", aren't here)
    "ᗩ": "A",  # Canadian Syllabics Carrier Po
    "ᑕ": "C",  # Canadian Syllabics Ta
    "ᗴ": "E",  # Canadian Syllabics Carrier Ga
    "ᘜ": "G",  # Canadian Syllabics Carrier Jju
    "ᓰ": "I",  # Canadian Syllabics Sii
    "ᛕ": "K",  # Runic Letter Open-P
    "ᑎ": "N",  # Canadian Syllabics Ti
    "ᗝ": "O",  # Canadian Syllabics Carrier Tho
    "ᑫ": "Q",  # Canadian Syllabics Ke
    "ᔕ": "S",  # Canadian Syllabics Sha
    "ᖶ": "T",  # Canadian Syllabics Blackfoot Wo
    "ᗯ": "W",  # Canadian Syllabics Carrier Gu
    "ᖻ": "Y",  # Canadian Syllabics Blackfoot Na
    "ᘔ": "Z",  # Canadian Syllabics Carrier Ju
}

# Some stylised names spell a letter of the Latin alphabet with a character that isn't one:
# "$ÂИʖĪ" is "SANJI" -- the "$" is an "S", the Russian "И" is a mirrored "N" and the phonetic
# symbol "ʖ" is a "J". unidecode can't tell: it drops the "$" and the "ʖ" (it has no letter for
# either of them) and reads the "И" as what it is in Russian, an "I", so the poster said "AII".
# They aren't in FANCY_FONT_LOOKALIKE_CHAR_MAP, which is applied to every name, because each of
# them has a meaning of its own that has to stay when the name isn't written with Latin letters:
# a "$" is a dollar sign ("$100"), "И"/"и" are the letter I of Russian names ("Иван" -> "Ivan") and
# "ʖ" is the nose of the "( ͡° ͜ʖ ͡°)" face. So they're read as these letters only inside a run of
# letters that has a Latin letter in it (see _read_stylised_letters). Not exhaustive -- add here
# whatever other look-alike gets reported
STYLISED_LETTER_CHAR_MAP = {
    "$": "S",  # Dollar sign, used as an "S"
    "И": "N",  # Cyrillic Capital Letter I, used as a mirrored "N"
    "и": "n",  # Cyrillic Small Letter I, used as a mirrored "n"
    "ʖ": "J",  # Latin Letter Inverted Glottal Stop, used as a "J"
    # The small capitals of the fancy text generators ("ʟᴜғғʏ") are written with the Cyrillic "ғ"
    # for the "F" (Unicode has a real small capital F, "ꜰ", but few generators use it), and the
    # capital "Ғ" is a common stand-in for an "F" as well. unidecode reads them as the "g'" of
    # the Kazakh letter, which isn't a word, so the "F" of "ʟᴜғғʏ" was left out ("LUY")
    "ғ": "F",  # Cyrillic Small Letter Ghe With Stroke, used as a small capital "F"
    "Ғ": "F",  # Cyrillic Capital Letter Ghe With Stroke, used as an "F"
}

# The same generators write the small capital "Q" ("ǫ") with the "o" with an ogonek, as there was
# no small capital Q in Unicode for a long time (there is now: "ꞯ"). A real "ǫ" is an "o" (the
# Navajo and the Old Norse ones), which is how unidecode reads it, so it is only read as the "Q"
# inside a run of letters that has a small capital in it ("ǫᴜᴇᴇɴ"), where a letter that is none
# of those can only be a stand-in. (See _read_stylised_letters)
SMALL_CAPITAL_STAND_IN_CHAR_MAP = {
    "ǫ": "Q",  # Latin Small Letter O With Ogonek, used as a small capital "Q"
}

# The Unicode name of a letter that is a stylised "A"-"Z" and nothing else, for the ones that
# unidecode has no letter for (it gives nothing, or the letter between brackets): the ones that
# are named after the letter they are ("NEGATIVE SQUARED LATIN CAPITAL LETTER A", "LATIN LETTER
# SMALL CAPITAL F", "MODIFIER LETTER SMALL C"), so the letter is not a guess. The regional
# indicator letters aren't here: two of them together are the flag of a country, which is
# what they nearly always are in a name, and a flag is not a part of a name
_NAMED_LATIN_LETTER = re.compile(
    r"(?:(?:NEGATIVE )?(?:CIRCLED|SQUARED|PARENTHESIZED) LATIN|MODIFIER LETTER)"
    r" (?P<case>CAPITAL|SMALL)(?: LETTER)? (?P<letter>[A-Z])"
    r"|LATIN LETTER SMALL CAPITAL (?P<small_capital>[A-Z])"
)

# What a letter's Unicode name says it is a letter of the Latin alphabet, as opposed to the ones of
# the other scripts: "LATIN ..." (the small capitals and the fullwidth letters are named like
# that too), the mathematical ones ("MATHEMATICAL BOLD CAPITAL A", but not the Greek ones that are
# named "MATHEMATICAL BOLD CAPITAL ALPHA") and the superscript ones ("MODIFIER LETTER SMALL C")
_LATIN_LETTER_NAME = re.compile(
    r".*\bLATIN\b.*"
    r"|MATHEMATICAL .* (?:CAPITAL|SMALL) [A-Z]"
    r"|MODIFIER LETTER (?:CAPITAL|SMALL) [A-Z]"
)

# The scripts that the poster has no font for and that names are decorated with ("ツ" is the
# smiley of "Luffy ツ", the Chinese characters are the "kanji" of a username, and so on):
# the kana, the Chinese characters, the Hangul, the Bopomofo and the Yi syllables, and the
# marks that go with them ("ー", "々"), by their Unicode name. The enclosed and half width ones are
# named after them too ("HALFWIDTH KATAKANA LETTER TU", "CIRCLED IDEOGRAPH ONE")
_EAST_ASIAN_CHAR_NAME = re.compile(
    r"(?:(?:HALFWIDTH|CIRCLED|PARENTHESIZED) )?"
    r"(?:CJK|HIRAGANA|KATAKANA|HANGUL|BOPOMOFO|YI|KANGXI|IDEOGRAPH|IDEOGRAPHIC"
    r"|TANGUT|NUSHU|KHITAN)"
    r"\b"
)


def _is_part_of_letters(char: str) -> bool:
    """
    Whether a character belongs to a run of letters (see _read_stylised_letters): a letter, a
    combining mark (they stay with the letter they are on) or one of the characters of
    STYLISED_LETTER_CHAR_MAP, which includes the "$" that isn't a letter at all
    :param char: A single character
    :return: True if it does
    """

    return (
        char.isalpha()
        or char in STYLISED_LETTER_CHAR_MAP
        or unicodedata.category(char).startswith("M")
    )


def _is_latin_letter(char: str) -> bool:
    """
    Whether a character is a letter of the Latin alphabet, by its Unicode name ("LATIN CAPITAL
    LETTER A WITH CIRCUMFLEX"; the small capitals and the fullwidth letters are named like that
    too, and so are the mathematical ones and the superscript ones, see _LATIN_LETTER_NAME), as
    opposed to the ones of the other scripts (a Cyrillic one, ...). The characters of
    STYLISED_LETTER_CHAR_MAP never count, not even the "ʖ" ("LATIN LETTER INVERTED GLOTTAL STOP"):
    they are what is being decided on
    :param char: A single character
    :return: True if it is one
    """

    return (
        char not in STYLISED_LETTER_CHAR_MAP
        and char.isalpha()
        and _LATIN_LETTER_NAME.fullmatch(unicodedata.name(char, "")) is not None
    )


def _is_small_capital(char: str) -> bool:
    """
    Whether a character is one of the small capitals of the fancy text generators ("ʟ", "ᴜ", "ᴀ")
    :param char: A single character
    :return: True if it is one
    """

    return "SMALL CAPITAL" in unicodedata.name(char, "")


def _get_named_latin_letter(char: str) -> str | None:
    """
    Gets the letter of the Latin alphabet that a character is the stylised version of, when its
    Unicode name says it (see _NAMED_LATIN_LETTER): "🅵" (NEGATIVE SQUARED LATIN CAPITAL LETTER F)
    -> "F", "ꜰ" (LATIN LETTER SMALL CAPITAL F) -> "F", "ᶜ" (MODIFIER LETTER SMALL C) -> "c"
    :param char: A single character
    :return: The letter, or None if the name of the character doesn't say it
    """

    match = _NAMED_LATIN_LETTER.fullmatch(unicodedata.name(char, ""))
    if match is None:
        return None

    if match["small_capital"]:
        return match["small_capital"]

    return match["letter"].lower() if match["case"] == "SMALL" else match["letter"]


@functools.lru_cache(maxsize=8192)
def _is_east_asian_char(char: str) -> bool:
    """
    Whether a character is one of the kana, the Chinese characters, the Hangul or the other
    East Asian scripts (see _EAST_ASIAN_CHAR_NAME). The poster can't print them, and what
    unidecode makes of them is only the sound they have in Japanese, Chinese or Korean ("ツ" ->
    "tsu"), which isn't what they are in a name that has them as a decoration
    :param char: A single character
    :return: True if it is one
    """

    return _EAST_ASIAN_CHAR_NAME.match(unicodedata.name(char, "")) is not None


def _read_stylised_letters(name: str) -> str:
    """
    Replaces the characters a stylised name spells its letters with (see STYLISED_LETTER_CHAR_MAP)
    by those letters, wherever the name is written with Latin letters: "$ÂИʖĪ" -> "SÂNJĪ", "Ca$h"
    -> "CaSh", "ИARUTO" -> "NARUTO". The rest of the name is left as it is, for
    get_bounty_poster_name to transliterate

    It is decided for each run of letters of the name on its own (a word, or what is between the
    symbols inside one: "Иван_Ivanov" is the Russian "Иван" and the Latin "Ivanov"). A run that has
    no Latin letter in it is left alone, so the real use of these characters stays what it was:
    "Иван" is a Russian name ("Ivan"), "$100" a price and the "ʖ" of "(͡°͜ʖ͡°)" a nose. (The
    ones in a name that isn't written with Latin letters at all, like "$" or "ʖ" among Arabic
    ones, are ignored as before)

    A run that starts and ends with a dollar sign ("$Zoro$") is wrapped in them as a decoration,
    like the hearts or the stars of other names, so those two are left alone, to be ignored
    :param name: The raw name, as it is on Telegram
    :return: The name, with those characters replaced where they are letters
    """

    parts: list[str] = []
    for is_letters, chars in itertools.groupby(name, key=_is_part_of_letters):
        part = "".join(chars)

        if is_letters and any(_is_latin_letter(char) for char in part):
            leading, body, trailing = re.fullmatch(r"(\$*)(.*?)(\$*)", part).groups()
            if not (leading and trailing):
                leading, body, trailing = "", part, ""

            # A letter that is a stand-in for one of the small capitals is one only when the run
            # has small capitals of its own (SMALL_CAPITAL_STAND_IN_CHAR_MAP)
            stand_ins = dict(STYLISED_LETTER_CHAR_MAP)
            if any(_is_small_capital(char) for char in part):
                stand_ins.update(SMALL_CAPITAL_STAND_IN_CHAR_MAP)

            part = leading + "".join(stand_ins.get(char, char) for char in body) + trailing

        parts.append(part)

    return "".join(parts)


def get_native_script(name: str) -> str | None:
    """
    Detects whether a name is written in a script we can show as-is on the poster (see
    NATIVE_SCRIPT_FONT_MAP), by checking each character's Unicode name (e.g. a character named
    "ARABIC LETTER SEEN" belongs to the "ARABIC" script)
    :param name: The raw name, as it is on Telegram
    :return: The script name (a key of NATIVE_SCRIPT_FONT_MAP) if found, otherwise None
    """

    for char in name:
        if char.isspace() or not char.isalpha():
            continue

        try:
            char_name = unicodedata.name(char)
        except ValueError:
            continue

        for script in NATIVE_SCRIPT_FONT_MAP:
            if char_name.startswith(script):
                return script

    return None


def _load_name_font(script: str | None, size: int) -> tuple[ImageFont.FreeTypeFont, str]:
    """
    Loads the font a script's text is drawn with on the poster
    :param script: A key of NATIVE_SCRIPT_FONT_MAP, or None for Latin/neutral text
    (LATIN_NAME_FONT_PATH)
    :param size: The font size
    :return: The font, and the direction its text is written in
    """

    if script is None:
        return ImageFont.truetype(LATIN_NAME_FONT_PATH, size), "ltr"

    font_path, direction = NATIVE_SCRIPT_FONT_MAP[script]
    return (
        ImageFont.truetype(font_path, size, layout_engine=ImageFont.Layout.RAQM),
        direction,
    )


@functools.lru_cache(maxsize=None)
def _get_glyph_probe_font(script: str | None) -> ImageFont.FreeTypeFont:
    """
    Gets the font used to find out which characters the font of a script has a glyph for
    :param script: A key of NATIVE_SCRIPT_FONT_MAP, or None for the Latin font
    :return: The font
    """

    return _load_name_font(script, _GLYPH_PROBE_FONT_SIZE)[0]


def _draw_glyph_probe(script: str | None, char: str) -> Image.Image:
    """
    Draws a character with the font of a script, on its own
    :param script: A key of NATIVE_SCRIPT_FONT_MAP, or None for the Latin font
    :param char: The character
    :return: The image it was drawn on
    """

    probe = Image.new("L", _GLYPH_PROBE_CANVAS_SIZE)
    ImageDraw.Draw(probe).text(
        _GLYPH_PROBE_ORIGIN, char, font=_get_glyph_probe_font(script), fill=255, anchor="ls"
    )
    return probe


@functools.lru_cache(maxsize=None)
def _get_missing_glyph_pixels(script: str | None) -> bytes:
    """
    Gets what the font of a script draws for a character it has no glyph for
    :param script: A key of NATIVE_SCRIPT_FONT_MAP, or None for the Latin font
    :return: The pixels of the probe image (blank, or an empty box, depending on the font)
    """

    return _draw_glyph_probe(script, _MISSING_GLYPH_PROBE_CHAR).tobytes()


@functools.lru_cache(maxsize=4096)
def _font_can_draw(script: str | None, char: str) -> bool:
    """
    Whether the font of a script has a glyph for a character. A character it doesn't have isn't
    an error for the font: it draws nothing for it (the Latin font) or an empty box (the native
    script fonts), but still leaves the room of a character for it, so the name shows a blank gap
    :param script: A key of NATIVE_SCRIPT_FONT_MAP, or None for the Latin font
    :param char: A single character
    :return: True if the font draws the character
    """

    # The font objects are shared by the threads the posters are generated in
    with _glyph_probe_lock:
        probe = _draw_glyph_probe(script, char)
        return probe.getbbox() is not None and probe.tobytes() != _get_missing_glyph_pixels(script)


def _get_native_script_with_glyph(char: str) -> str | None:
    """
    Looks for the native script a character that isn't a letter (a digit, a punctuation mark ...)
    belongs to, by its Unicode name (e.g. "ARABIC-INDIC DIGIT EIGHT" -> "ARABIC", "DEVANAGARI
    DANDA" -> "DEVANAGARI"), among the ones whose font has a glyph for it
    :param char: A single character
    :return: The script (a key of NATIVE_SCRIPT_FONT_MAP), or None if there is none
    """

    try:
        # The Persian digits are named "EXTENDED ARABIC-INDIC DIGIT ..."
        char_name = unicodedata.name(char).removeprefix("EXTENDED ")
    except ValueError:
        return None

    for script in NATIVE_SCRIPT_FONT_MAP:
        if char_name.startswith(script) and _font_can_draw(script, char):
            return script

    return None


def _get_drawable_replacement(char: str) -> str:
    """
    Gets what to draw on the poster instead of a character the Latin font has no glyph for: the
    Latin letters/digits the name would get on any other poster (see get_bounty_poster_name, e.g.
    the small capital "ɴ" -> "N"), or nothing at all if there are none (decorative symbols, emoji
    ...). The East Asian characters ("ツ") are left out: a name that is drawn like this has
    letters of its own to show, so they are a decoration of it
    :param char: A single character
    :return: The replacement, which can be empty
    """

    replacement = get_bounty_poster_name(char, spell_out_east_asian=False)

    # unidecode turns some of the small capitals into a lowercase letter ("ɴ" -> "n"), but a small
    # capital is meant to look like a capital letter. (On the other posters it makes no difference,
    # as the poster library writes the whole name in capital letters)
    if "SMALL CAPITAL" in unicodedata.name(char, ""):
        replacement = replacement.upper()

    return replacement


def _remove_extra_spaces(runs: list[tuple[str, str | None]]) -> list[tuple[str, str | None]]:
    """
    Tidies the spaces of a name after characters were ignored (see _segment_by_script): the ones
    that ended up next to each other ("سیب ★ FARZIN" has two between the words once the star is
    gone) are made one, and the ones left at the start or the end of the name are removed, the same
    as for the names of the other posters (see get_bounty_poster_name)
    :param runs: The runs of the name, as _segment_by_script makes them
    :return: The runs, without the runs that were only spaces
    """

    tidied = [
        (re.sub(r"\s+", " ", run_text) if script is None else run_text, script)
        for run_text, script in runs
    ]

    if tidied and tidied[0][1] is None:
        tidied[0] = (tidied[0][0].lstrip(), None)

    if tidied and tidied[-1][1] is None:
        tidied[-1] = (tidied[-1][0].rstrip(), None)

    return [(run_text, script) for run_text, script in tidied if run_text]


def _segment_by_script(text: str) -> list[tuple[str, str | None]]:
    """
    Segments text into contiguous runs of a single native script (see NATIVE_SCRIPT_FONT_MAP) or
    plain Latin/neutral characters (Latin letters, digits, punctuation, spaces), so a name that
    mixes scripts (e.g. "apple سیب FARZIN") can have each part rendered with a font that actually
    supports it, instead of forcing the whole string through a single script's font.

    A character that the font it would be drawn with has no glyph for isn't left in the text,
    where it would be drawn as a blank gap (e.g. the small capitals of "Mɪɴᴀᴛᴏ" in a name that also
    has Arabic decorations show only the "M"): it is drawn with the font of the native script it
    belongs to when that has it (the Arabic-Indic digits, for instance), otherwise it is replaced
    by what it would be on any other poster (see _get_drawable_replacement: "ɪɴᴀᴛᴏ" -> "INATO"),
    or ignored if that is nothing
    :param text: The text to segment
    :return: A list of (segment_text, script) tuples in original order. script is a key of
    NATIVE_SCRIPT_FONT_MAP for a native-script run, or None for a Latin/neutral run
    """

    runs: list[tuple[str, str | None]] = []
    current_text = ""
    current_script: str | None = None
    ignored_chars = False

    for char in text:
        char_text = char
        char_script = None

        if unicodedata.category(char).startswith("M"):
            # Combining mark (e.g. a Devanagari vowel sign) - not alphabetic on its own, but
            # belongs with whatever script precedes it, not a separate "neutral" character.
            # Otherwise it would be wrongly split into its own run and rendered with the Latin
            # font (which doesn't have it), breaking the conjunct/shaping and showing a
            # placeholder box instead
            char_script = current_script

            if char_script is None and not _font_can_draw(None, char):
                # A mark of Latin/neutral text that the Latin font has no glyph for (like the
                # Ethiopic and Hebrew ones that fancy names are decorated with). Nothing would
                # be drawn for it. Most of them take no room, but the spacing and enclosing ones
                # would leave a blank gap, as any other character the font doesn't have does
                if unicodedata.category(char) in ("Mc", "Me"):
                    ignored_chars = True

                continue
        elif char.isalpha():
            try:
                char_name = unicodedata.name(char)
            except ValueError:
                char_name = ""

            for script in NATIVE_SCRIPT_FONT_MAP:
                if char_name.startswith(script):
                    char_script = script
                    break

            if char_script is None and not _font_can_draw(None, char):
                # A letter of another script, or a "fancy font" one like the small capitals
                char_text = _get_drawable_replacement(char)
        elif (
            not char.isspace()
            and unicodedata.category(char) not in ("Cc", "Cf")
            and not _font_can_draw(None, char)
        ):
            # A digit, a punctuation mark or a symbol
            char_script = _get_native_script_with_glyph(char)
            if char_script is None:
                char_text = _get_drawable_replacement(char)

        if not char_text:
            ignored_chars = True
            continue

        if char_script == current_script:
            current_text += char_text
        else:
            if current_text:
                runs.append((current_text, current_script))
            current_text = char_text
            current_script = char_script

    if current_text:
        runs.append((current_text, current_script))

    # Names where nothing was ignored are left exactly as they are
    if ignored_chars:
        runs = _remove_extra_spaces(runs)

    return runs


def _build_mixed_script_name_component(text: str) -> Image.Image:
    """
    Builds the name texture component for a name that mixes native-script text (see
    NATIVE_SCRIPT_FONT_MAP) with Latin/neutral text (e.g. "apple سیب FARZIN"), rendering each
    part with a font that actually supports it, positioned side by side in their original
    order. Without this, the whole string would be forced through a single native-script font
    (e.g. NotoSansArabic), which doesn't cover Latin characters -- those would show up as
    unsupported-glyph placeholder boxes instead of actual letters.

    Uses a texture + alpha mask, auto-scaling if the combined text is too wide, but draws each
    script run with its own font/direction instead of a single one for the whole string.

    Characters that the font they'd be drawn with has no glyph for aren't drawn as blank gaps:
    they're replaced, or ignored (see _segment_by_script). The characters that stylised names
    spell their letters with are read as those letters, as on the other posters (see
    _read_stylised_letters: "$ÂИʖĪ" is drawn as "SÂNJĪ", where it would have been "$ÂИĪ")
    :param text: The full name text, in its original (possibly mixed) script
    :return: The name component image, ready to paste over the poster at
    (0, BOUNTY_POSTER_NAME_START_Y)
    """

    runs = _segment_by_script(_read_stylised_letters(text))

    fonts_and_directions: dict[str | None, tuple[ImageFont.FreeTypeFont, str]] = {}
    for _, script in runs:
        if script not in fonts_and_directions:
            fonts_and_directions[script] = _load_name_font(script, BOUNTY_POSTER_NAME_FONT_SIZE)

    texture_background = Image.open(BOUNTY_POSTER_NAME_TEXTURE_PATH)
    texture_background_w, texture_background_h = texture_background.size

    # Measure every run first (on a throwaway draw context) so the combined line can be
    # centered/scaled as a single block, same as the single-script version
    measuring_alpha = Image.new("L", (texture_background_w, texture_background_h))
    measuring_draw = ImageDraw.Draw(measuring_alpha)
    run_widths = [
        measuring_draw.textlength(
            run_text,
            font=fonts_and_directions[script][0],
            direction=fonts_and_directions[script][1],
        )
        for run_text, script in runs
    ]
    total_w = sum(run_widths)

    should_scale = False
    if total_w > BOUNTY_POSTER_NAME_MAX_W:
        new_w = int((total_w * texture_background_w) / BOUNTY_POSTER_NAME_MAX_W)
        alpha = Image.new("L", (new_w, texture_background_h))
        should_scale = True
    else:
        alpha = Image.new("L", (texture_background_w, texture_background_h))

    draw = ImageDraw.Draw(alpha)

    current_x = (alpha.size[0] - total_w) / 2
    for (run_text, script), run_w in zip(runs, run_widths):
        font, direction = fonts_and_directions[script]
        draw.text(
            (current_x + run_w / 2, BOUNTY_POSTER_NAME_H),
            run_text,
            font=font,
            fill="white",
            anchor="ms",
            direction=direction,
        )
        current_x += run_w

    if should_scale:
        alpha = alpha.resize((texture_background_w, texture_background_h))

    texture_background.putalpha(alpha)
    return texture_background


def _get_homoglyph_latin_letter(char: str) -> str | None:
    """
    General-purpose fallback for FANCY_FONT_LOOKALIKE_CHAR_MAP, for "fancy font" look-alike
    characters that haven't been reported/added there yet. Looks up Unicode's own official
    "confusables" data (the same dataset used for anti-phishing/anti-spoofing detection, listing
    characters from any script that are visually confusable with one another) for a plain ASCII
    letter/digit that this character could be mistaken for. Only called for non-ASCII characters,
    since otherwise this would find characters that look like an existing ASCII letter and
    "correct" the letter into a different one (e.g. it considers "l" a look-alike of "1", which
    would wrongly replace a legitimate "1" with "l")
    :param char: A single non-ASCII character
    :return: A single ASCII letter/digit if a confident look-alike is found, otherwise None
    """

    matches = confusables.is_confusable(char, greedy=True)
    if not matches:
        return None

    for match in matches:
        for homoglyph in match.get("homoglyphs", []):
            candidate = homoglyph.get("c", "")
            if len(candidate) == 1 and candidate.isascii() and candidate.isalnum():
                return candidate

    return None


def _is_symbol_or_punctuation(char: str) -> bool:
    """
    Whether a character is a symbol or a punctuation mark (a heart, a card suit, a star, a
    currency sign, "°", "§", a bracket ...) by its Unicode category, as opposed to a letter, a
    digit or a mark that belongs to a letter
    :param char: A single character
    :return: True if it is a symbol or a punctuation mark
    """

    return unicodedata.category(char)[0] in ("S", "P")


def get_bounty_poster_name(name: str, spell_out_east_asian: bool = True) -> str:
    """
    Sanitizes a name for use on a wanted poster, for scripts that aren't shown as-is (see
    NATIVE_SCRIPT_FONT_MAP / get_native_script).

    The poster font only supports latin characters, so names are normally transliterated
    with unidecode. The problem is that unidecode doesn't just transliterate, it also
    *describes* characters it has no real letter equivalent for (e.g. the chess piece "♚"
    becomes the phrase "black king", an emoji becomes a description, etc.). Those
    descriptions would otherwise be added to the name, making it longer than it should be
    and, in the worst case, pushing it past the point where it gets discarded entirely,
    resulting in a blank name on the poster.

    To support as many characters as possible while avoiding that, every character is
    transliterated individually and only kept if the result is a clean word with no
    spaces in it (e.g. "Ⓐ" -> "A", "Ω" -> "O", "你" -> "Ni", "Ⅷ" -> "VIII" are all kept).
    Characters whose transliteration is a description made up of multiple words (e.g.
    "♚" -> "black king") or that have no latin equivalent at all (most emoji) are
    discarded instead of being spelled out.

    Symbols and punctuation marks (hearts, card suits, currency signs, "°" ...) are never
    spelled out either, even when unidecode's description of them is a single word ("♡" ->
    "hearts", "♠" -> "spades", "€" -> "EUR", "°" -> "deg"): that is not a transliteration, it is
    the name of the symbol, and it would show on the poster as if it were part of the player's
    name. They are ignored. The exception is a symbol that stands for a single letter or digit,
    like "Ⓐ" -> "A" or "₦" -> "N", which is kept as before.

    Known "fancy font" look-alike characters (see FANCY_FONT_LOOKALIKE_CHAR_MAP) are mapped
    to their intended Latin letter directly, bypassing unidecode, since unidecode would
    otherwise transliterate them based on their unrelated real meaning instead of their
    intended visual appearance. Any other non-ASCII look-alike not in that map is checked
    against Unicode's official confusables data (see _get_homoglyph_latin_letter) as a general
    safety net, before finally falling back to unidecode.

    A few characters that stylised names spell their letters with ("$" for "S", "И" for "N", "ʖ"
    for "J": "$ÂИʖĪ" is "SANJI"; the "ғ" of "ʟᴜғғʏ" for the "F") are read as those letters
    first, but only in a name written with Latin letters (see STYLISED_LETTER_CHAR_MAP /
    _read_stylised_letters), so that real Russian names and the like keep being transliterated
    as they were. The squared, circled and superscript letters of the fancy text generators that
    unidecode has no letter for are read as the letter their Unicode name says they are (see
    _get_named_latin_letter)

    The kana, the Chinese characters and the Hangul can't be printed on the poster either, and
    unidecode can only give the sound they have in their languages, which is not what they are
    in a name that has them as a decoration ("Luffy ツ" is not "Luffy tsu"). So that the poster
    only shows what can be shown, they're left out like the symbols are, unless they are asked to
    be spelled out: a name made only of them has nothing else to show (see
    get_bounty_poster_names)
    :param name: The raw name to sanitize, as it is on Telegram
    :param spell_out_east_asian: False to leave the East Asian characters out of the name
    :return: The sanitized name, safe to pass to the poster generator
    """

    if not name:
        return ""

    name = _read_stylised_letters(name)

    kept_chars: list[str] = []
    for char in name:
        if char.isspace():
            kept_chars.append(" ")
            continue

        if not spell_out_east_asian and _is_east_asian_char(char):
            continue

        if char in FANCY_FONT_LOOKALIKE_CHAR_MAP:
            kept_chars.append(FANCY_FONT_LOOKALIKE_CHAR_MAP[char])
            continue

        transliterated = unidecode(char).strip()

        # unidecode reads the Cyrillic letters that have a stroke or a descender ("Ғ", "Қ", "Ң",
        # "Ґ" ...) and a few others as the Latin letter they sound like followed by an apostrophe
        # ("g'", "k'", "kh'"). The apostrophe marks the difference between them and the plain
        # letter, it isn't a part of the name: without it they're the letters of the name
        # (otherwise they were left out of it, like the "Ғ" of "Ғабит")
        if char.isalpha() and re.fullmatch(r"[A-Za-z]+'+", transliterated):
            transliterated = transliterated.rstrip("'")

        # If unidecode's transliteration is already a single clean letter/digit, trust it --
        # this is the common, correct case (accented letters, fullwidth forms, fancy
        # math/circled Latin letters, etc.). Checking confusables here too could backfire: e.g.
        # it lists "l" as a look-alike of fullwidth "I", which would wrongly override an
        # already-correct "I"
        if len(transliterated) == 1 and transliterated.isalnum():
            kept_chars.append(transliterated)
            continue

        # A stylised letter that unidecode gives nothing for (or only the letter between brackets:
        # "🅵" -> "[F]") but that is named after the letter it is
        named_letter = _get_named_latin_letter(char)
        if named_letter is not None:
            kept_chars.append(named_letter)
            continue

        # Otherwise the transliteration is either empty or multiple characters -- suspicious
        # for what's supposed to be a single visual character, and the telltale sign of a
        # "fancy font" character (e.g. Cherokee/Canadian Syllabics look-alikes) being read by
        # its real, unrelated phonetic meaning instead of its intended visual appearance. Check
        # Unicode's confusables data for a better single-letter look-alike before falling back
        if not char.isascii():
            homoglyph = _get_homoglyph_latin_letter(char)
            if homoglyph is not None:
                kept_chars.append(homoglyph)
                continue

        # Keep it only if it's a clean, single alphanumeric "word" - discard descriptive
        # multi-word transliterations as well as the bracket/punctuation placeholder-style
        # output unidecode produces for many decorative/exotic characters it has no real
        # letter equivalent for (e.g. "/XX/" for "༒", "(tm)" for "™", "[(" for "【"). Checking
        # only for the absence of spaces isn't enough - none of those examples contain a space,
        # but none of them are an actual transliteration either.
        # A symbol or a punctuation mark never becomes a word: for those unidecode doesn't
        # transliterate, it only gives the name of what they are, which is a single clean word
        # for some of them ("♡" -> "hearts", "♠" -> "spades", "€" -> "EUR", "°" -> "deg") and
        # would be printed on the poster as if it were part of the name. They are ignored. (A
        # symbol that stands for a single letter or digit, like "Ⓐ" -> "A" or "₦" -> "N", was
        # already kept above)
        if transliterated and transliterated.isalnum() and not _is_symbol_or_punctuation(char):
            kept_chars.append(transliterated)

    cleaned = re.sub(r"\s+", " ", "".join(kept_chars)).strip()

    # Strip leftover decorative punctuation often used to bracket/decorate fancy usernames
    # (e.g. "{}", "|", "*"), keeping common name punctuation (apostrophe, hyphen, period)
    cleaned = re.sub(r"[^A-Za-z0-9 '\-.]", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def get_bounty_poster_names(raw_first_name: str, raw_last_name: str) -> tuple[str, str]:
    """
    Sanitizes the first and the last name of a user for the wanted poster (see
    get_bounty_poster_name). The kana, the Chinese characters and the Hangul that are in them
    are left out, as the poster can't print them and their sound in Japanese, Chinese or Korean
    ("ツ" -> "tsu") isn't a part of the name when it's a decoration of it, as in "Luffy ツ". Only
    when there is nothing else to show on the poster of a user (a name that is "田中" or "ルフィ")
    they are spelled out, so that it isn't an "Unknown" pirate. The decision is made for the two
    names together: "ツ" as a first name and "Luffy" as the last one is a Luffy
    :param raw_first_name: The first name, as it is on Telegram
    :param raw_last_name: The last name, as it is on Telegram
    :return: The first and the last name, as they're written on the poster
    """

    first_name = get_bounty_poster_name(raw_first_name, spell_out_east_asian=False)
    last_name = get_bounty_poster_name(raw_last_name, spell_out_east_asian=False)

    if not first_name and not last_name:
        first_name = get_bounty_poster_name(raw_first_name)
        last_name = get_bounty_poster_name(raw_last_name)

    return first_name, last_name


async def get_bounty_poster(update: Update, user: User, telegram_user=None) -> str:
    """
    Gets the bounty poster of a user
    :param update: Telegram update
    :param user: The user to get the poster of
    :param telegram_user: Optional Telegram user to fetch the portrait for
    :return: The path to the poster
    """

    from src.service.user_service import get_user_profile_photo

    raw_first_name = (user.tg_first_name or "").strip()
    raw_last_name = (user.tg_last_name or "").strip()

    # If the name is written in a script we can show as-is (see NATIVE_SCRIPT_FONT_MAP), skip
    # the Latin sanitization/transliteration entirely. The poster is generated with a blank
    # placeholder name below, then the real name is drawn natively over it afterward.
    # Only attempted if this environment's Pillow build actually supports it (see RAQM_AVAILABLE)
    native_script = None
    if RAQM_AVAILABLE:
        native_script = get_native_script(raw_first_name) or get_native_script(raw_last_name)
    native_script_text = f"{raw_first_name} {raw_last_name}".strip() if native_script else None

    if native_script:
        poster_first_name = " "
        poster_last_name = " "
    else:
        # The underlying poster generator renders names as "LAST FIRST".
        # Swap inputs so the poster displays "FIRST LAST".
        poster_first_name, poster_last_name = get_bounty_poster_names(
            raw_first_name, raw_last_name
        )

        # If sanitization stripped everything (e.g. an emoji-only name), fall back to a
        # placeholder rather than showing a blank name on the poster
        if not poster_first_name and not poster_last_name:
            poster_first_name = BOUNTY_POSTER_FALLBACK_NAME

    # What the poster of the user looks like (the capture condition, the effects, the stamp) is
    # decided here, on the thread of the update, and not by the thread that draws the poster: it
    # takes the database (four queries), and the drawing thread has a connection of its own that
    # nothing keeps alive between two posters (the one of the update is opened and closed with
    # every update), which makes the first poster after a quiet while pay for a new connection,
    # or for the failure of the one that the database has closed on its own meanwhile
    started_at = time.perf_counter()
    style = get_poster_style(user)
    style_seconds = time.perf_counter() - started_at

    started_at = time.perf_counter()
    portrait = await get_user_profile_photo(update, telegram_user)
    photo_seconds = time.perf_counter() - started_at

    started_at = time.perf_counter()
    poster_path = await asyncio.to_thread(
        _generate_poster_sync,
        user,
        portrait,
        poster_first_name,
        poster_last_name,
        native_script,
        native_script_text,
        raw_first_name,
        raw_last_name,
        style,
    )
    draw_seconds = time.perf_counter() - started_at

    # Where the time of a slow /status went: shown when the whole poster took long, otherwise
    # only when the log is on debug
    total_seconds = style_seconds + photo_seconds + draw_seconds
    logging.log(
        logging.INFO if total_seconds >= SLOW_POSTER_LOG_SECONDS else logging.DEBUG,
        f"Bounty poster of user {user.tg_user_id} drawn in {total_seconds:.2f}s: "
        f"style {style_seconds:.2f}s, profile photo {photo_seconds:.2f}s"
        f"{' (none)' if portrait is None else ''}, drawing {draw_seconds:.2f}s",
    )

    return poster_path


@dataclasses.dataclass(frozen=True)
class PosterStyle:
    """
    What the poster of a user looks like because of what the user is: the capture condition
    ("dead or alive"), the effects over the portrait and the stamp
    """

    capture_condition: CaptureCondition = CaptureCondition.DEAD_OR_ALIVE
    effects: tuple[Effect, ...] = ()
    stamp: Stamp | None = None


def get_poster_style(user: User) -> PosterStyle:
    """
    Gets the capture condition, the effects and the stamp of the poster of a user: "only alive"
    for who ate a devil fruit, "only dead" and a lightning effect for the admins, the Pirate King
    and the Legendary Pirates, a frost effect and the warlord stamp for the warlords, and the stamp
    of the boss (there are four database queries in this: call it from the thread of the update,
    which is the one that has the connection to the database)
    :param user: The user to get the style of the poster of
    :return: The style
    """

    from src.service.user_service import get_boss_type

    capture_condition: CaptureCondition = CaptureCondition.DEAD_OR_ALIVE
    effects: list[Effect] = []
    stamp: Stamp | None = None

    if user_has_eaten_devil_fruit(user):
        capture_condition = CaptureCondition.ONLY_ALIVE

    boss_type: BossType = get_boss_type(user)
    if boss_type not in [None, BossType.WARLORD]:
        capture_condition = CaptureCondition.ONLY_DEAD

    # Warlord, add frost effect and warlord stamp
    match boss_type:
        # Warlord, add frost effect and warlord stamp
        case BossType.WARLORD:  # Frost effect and warlord stamp
            effects.append(Effect.FROST)
            stamp = Stamp.WARLORD

        # Admin, Pirate King or Legendary Pirate, add lightning effect
        case BossType.ADMIN | BossType.PIRATE_KING | BossType.LEGENDARY_PIRATE:
            effects.append(Effect.LIGHTNING)

            # Admin, add "Flee on sight" stamp
            if boss_type is BossType.ADMIN:
                stamp = Stamp.FLEE_ON_SIGHT
            # Pirate King and Legendary Pirate, add "Do not engage" stamp
            else:
                stamp = Stamp.DO_NOT_ENGAGE

    return PosterStyle(capture_condition=capture_condition, effects=tuple(effects), stamp=stamp)


def _generate_poster_sync(
    user: User,
    portrait,
    poster_first_name: str,
    poster_last_name: str,
    native_script: str | None,
    native_script_text: str | None,
    raw_first_name: str,
    raw_last_name: str,
    style: PosterStyle | None = None,
) -> str:
    """
    Does the actual CPU-bound poster generation (font loading/shaping, image compositing,
    resizing, disk I/O) synchronously. Only ever called through asyncio.to_thread from
    get_bounty_poster, so this blocking work runs on a separate thread instead of stalling the
    single-threaded event loop (and with it, every other scheduled task in the Bot - e.g. a
    game's start countdown - for however long generation takes) while it runs
    :param style: What the poster looks like because of what the user is, as get_poster_style
    gives it. Not given: it is decided here, on this thread, which takes a database connection
    of its own, so get_bounty_poster always gives it
    :return: The path to the generated poster
    """

    if style is None:
        style = get_poster_style(user)

    capture_condition: CaptureCondition = style.capture_condition
    effects: list[Effect] = list(style.effects)
    stamp: Stamp | None = style.stamp

    wanted_poster = WantedPoster(
        portrait=portrait,
        first_name=poster_last_name,
        last_name=poster_first_name,
        bounty=user.bounty,
    )

    poster_path = wanted_poster.generate(
        output_poster_path=generate_temp_file_path(c.BOUNTY_POSTER_EXTENSION),
        portrait_vertical_align=VerticalAlignment.TOP,
        capture_condition=capture_condition,
        effects=effects,
        stamp=stamp,
        # Removed the default 16 character cap: beyond it, the library's old fallback logic
        # could end up displaying a blank name (see get_bounty_poster_name above for why
        # names could exceed it unnecessarily). The poster's name plate already auto-scales
        # text that doesn't fit, so longer names just render smaller instead of disappearing
        full_name_max_length=None,
    )

    # Draw the real name in its original script over the placeholder used above
    if native_script:
        try:
            name_component = _build_mixed_script_name_component(native_script_text)
            poster_image = Image.open(poster_path).convert("RGB")
            poster_image.paste(name_component, (0, BOUNTY_POSTER_NAME_START_Y), name_component)
            poster_image.save(poster_path)
        except Exception as e:
            # Don't let a native-script rendering failure break the whole poster -- regenerate
            # it using the normal Latin transliteration fallback instead
            logging.error(f"Native script name rendering failed, falling back to Latin: {e}")

            fallback_first_name, fallback_last_name = get_bounty_poster_names(
                raw_first_name, raw_last_name
            )
            if not fallback_first_name and not fallback_last_name:
                fallback_first_name = BOUNTY_POSTER_FALLBACK_NAME

            fallback_poster = WantedPoster(
                portrait=wanted_poster.portrait,
                first_name=fallback_last_name,
                last_name=fallback_first_name,
                bounty=user.bounty,
            )
            poster_path = fallback_poster.generate(
                output_poster_path=poster_path,
                portrait_vertical_align=VerticalAlignment.TOP,
                capture_condition=capture_condition,
                effects=effects,
                stamp=stamp,
                full_name_max_length=None,
            )

    return poster_path


def get_bounty_poster_limit(leaderboard_user: LeaderboardUser) -> int:
    """
    Gets the bounty poster limit of a user by their leaderboard position
    :param leaderboard_user: The user to get the bounty poster limit of
    :return: The bounty poster limit of the user
    """

    leaderboard_rank: LeaderboardRank = get_rank_by_index(leaderboard_user.rank_index)
    return leaderboard_rank.bounty_poster_limit


async def reset_bounty_poster_limit(reset_previous_leaderboard: bool = False) -> None:
    """
    Resets the bounty poster limit

    :param reset_previous_leaderboard: If to reset the limit for users if the previous leaderboard
    """

    from src.service.leaderboard_service import get_leaderboard

    if reset_previous_leaderboard:
        # Reset the limit for users
        previous_leaderboard: Leaderboard = get_leaderboard(1)
        previous_leaderboard_users_id = LeaderboardUser.select(LeaderboardUser.user).where(
            LeaderboardUser.leaderboard == previous_leaderboard
        )
        if previous_leaderboard is not None:
            User.update(bounty_poster_limit=0).where(
                User.id.in_(previous_leaderboard_users_id)
            ).execute()

    # Reset the limit for the current leaderboard users
    current_leaderboard: Leaderboard = get_leaderboard()
    if current_leaderboard is not None:
        for leaderboard_user in current_leaderboard.leaderboard_users:
            leaderboard_user: LeaderboardUser = leaderboard_user

            User.update(bounty_poster_limit=get_bounty_poster_limit(leaderboard_user)).where(
                User.id == leaderboard_user.user
            ).execute()
