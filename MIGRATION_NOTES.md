# Migration notes: python-telegram-bot &rarr Telethon

This codebase has been fully converted from `python-telegram-bot` (PTB) to
[Telethon](https://docs.telethon.dev/). `python-telegram-bot` is no longer a
dependency anywhere in the project - every Telegram API call, from sending a
message to checking whether someone is a group admin, now goes through
Telethon's `TelegramClient`.

## Why a compatibility layer, not a line-by-line rewrite

This is a large codebase: 288 Python files, ~54,000 lines, and PTB's
`Update` / `CallbackContext` objects are threaded through nearly all of it -
not just the top-level handlers, but deep into ~150 screen files and every
service module, via a central `src/service/message_service.py` that all
message sending funnels through.

Rewriting every one of those 288 files to use Telethon's native idioms
(`events.NewMessage.Event`, `client.send_message()`, etc.) directly would
mean touching business logic (crews, devil fruits, bounties, predictions,
games...) in every single file, with no way to test-run the result against a
real bot token in this environment. That's a lot of surface area for
something that has nothing to do with *what the bot does* and everything to
do with *which library it talks through*.

Instead, `src/tg_compat/` is a compatibility layer: it implements the same
`Update`, `CallbackContext`, `InlineKeyboardMarkup`, error classes, etc. that
PTB provided, but every one of them is backed entirely by Telethon under the
hood - `python-telegram-bot` is not installed, not imported, and not
referenced anywhere in the final code. All 138 files that used to
`from telegram import ...` now `from src.tg_compat import ...` instead (a
mechanical, one-line-per-import change - see `git diff` on any screen file
for what that looks like). The business logic inside those files - the part
that actually implements the game - is untouched.

This is the same "adapter/strangler-fig" approach a human engineering team
would use to migrate a codebase this size safely, and it has a real
advantage over a full rewrite beyond just risk: it was possible to audit
*every* `telegram.*` symbol, every `context.bot.*` call, and every
`update.*`/`.effective_*` attribute access across the whole codebase (see
"How this was verified" below) and confirm each one is handled, which
wouldn't have been feasible to do with equal confidence across 288
independently-rewritten files.

## What's new / what you need to do

### 1. Get a Telegram API id/hash pair

Telethon talks to Telegram's MTProto API directly, rather than going through
the Bot API's HTTP layer like PTB did. That means it needs the same
`api_id`/`api_hash` pair any Telegram client uses, in addition to the bot
token:

1. Go to <https://my.telegram.org>, log in, and open "API Development
   tools".
2. Create an application (any name/platform is fine) and copy the `App
   api_id` and `App api_hash`.
3. Add them to your `.env`:
   ```
   API_ID=12345
   API_HASH=0123456789abcdef0123456789abcdef
   ```

`environment/env.example` and `README.md` have been updated to mention
these.

### 2. Install the new dependency

`requirements.txt` now has `Telethon>=1.40,<2.0` instead of
`python-telegram-bot[rate-limiter]==22.7`. Everything else is unchanged.

### 3. Session file

On first run, Telethon will create a `one_piece_bot.session` file (SQLite)
next to `main.py` to persist your login so it doesn't need to re-authenticate
every restart. `.gitignore` has been updated to exclude `*.session` /
`*.session-journal`. Treat this file like a credential (anyone with it can
act as your bot) - back it up if you care about not re-creating it, but it's
not required for the bot to work (a fresh one is created automatically).

### 4. Test before deploying

I was not able to run this bot against a live Telegram connection or install
Telethon in this environment to test it end-to-end (no network access here) -
everything below was verified statically (syntax, real imports against a
hand-written Telethon stub matching its documented API, and a full audit of
every Telegram API touchpoint in the codebase - see the next section). I'd
recommend running it against a test bot/group before pointing it at
production, in particular exercising: sending/editing messages with
keyboards in both private chats and groups, a full game flow (e.g. `/fight`),
crew creation/invites, and whatever forum-topic groups you use if any.

## How this was verified

Since Telethon couldn't be installed in this environment, correctness was
checked without execution, in three layers:

1. **Every file compiles.** `python -m py_compile` across all 302 files
   (288 original + 14 new in `src/tg_compat/`) - catches syntax errors.
2. **Every file actually imports.** A hand-written stub package mirroring
   Telethon's and APScheduler's real API surface (classes, method
   signatures) was used to import all 302 files for real, catching
   `ImportError`/`NameError`/`AttributeError` - e.g. a typo in what
   `src/tg_compat/__init__.py` exports vs. what a screen file imports would
   show up here. All 302 import cleanly.
3. **Every `context.bot.*` call site was cross-checked.** Every call to a
   `Bot` method anywhere in the codebase was extracted (via AST, not regex)
   and its keyword arguments were checked against `Bot`'s actual method
   signatures in `src/tg_compat/_bot.py`. The only mismatches found were
   `read_timeout`/`write_timeout` (PTB-specific HTTP transport tuning that
   doesn't apply to Telethon's persistent MTProto connection - see below),
   which are intentionally accepted-and-ignored.

What this *can't* catch: whether my understanding of Telethon's actual
method signatures and behavior (`send_file`, `edit_message`,
`get_permissions`, error class names, etc.) is 100% correct, since there's
no real Telethon install here to check against. I'm reasonably confident in
these (they're stable, well-documented, long-standing parts of the library),
but this is the main reason to test against a real bot token before
deploying.

## Architecture of `src/tg_compat/`

| File | Mirrors | Purpose |
|---|---|---|
| `__init__.py` | `telegram` | `Update`, `Message`, `Chat`, `User`, keyboard/media/inline-query classes |
| `ext.py` | `telegram.ext` | `ContextTypes`, `CallbackContext`, `Application`, `Job`, `JobQueue` |
| `error.py` | `telegram.error` | `BadRequest`, `Forbidden`, `TimedOut`, `NetworkError`, `RetryAfter`, `ChatMigrated` |
| `constants.py` | `telegram.constants` | `ChatMemberStatus` |
| `helpers.py` | `telegram.helpers` | `mention_markdown` |
| `_types.py` | - | `Chat`/`User`/`PhotoSize`/`ChatMember`/etc. implementations |
| `_message.py` | - | `Message`/`Update`/`CallbackQuery`/`InlineQuery` implementations, built from real Telethon events |
| `_bot.py` | - | The `Bot` class - all 14 `context.bot.*` methods used in the codebase, implemented via Telethon |
| `_keyboard.py` | - | `InlineKeyboardButton`/`Markup`, `InputMedia*`, `InlineQueryResult*` |
| `_markdown.py` | - | Converts this codebase's MarkdownV2 into HTML for Telethon's own parser - see "Hyperlinks and user mentions" below |
| `_mentions.py` | - | Pre-resolves user mentions before sending, degrading gracefully to plain text if a user can't be resolved - see below |
| `_jobqueue.py` | - | `Job`/`JobQueue`, a thin wrapper directly around APScheduler (already a project dependency) |
| `_errors.py` | - | Translates Telethon/MTProto errors into `telegram.error` equivalents |
| `_inline.py` | - | Answering inline queries |
| `runtime.py` | - | `Application`/`Context`, and the code that turns real Telethon events into `Update`/`Context` objects |

`main.py` is the only "business logic" file that changed substantially -
it now builds a Telethon `TelegramClient` instead of a PTB `Application`,
but `pre_init()`, `post_init()`, logging, and Sentry setup are all unchanged.

## MarkdownV2 rendering

The codebase formats all its text in Bot API's MarkdownV2 dialect (see
`constants.TG_DEFAULT_PARSE_MODE`, and the `escape_valid_markdown_chars` /
`escape_invalid_markdown_chars` helpers in `message_service.py`). Telethon
ships its own markdown dialect with different escaping rules, so feeding
already-Bot-API-escaped text into Telethon's own markdown parser would leave
stray backslashes visible to users - `src/tg_compat/_markdown.py` instead
converts Bot API's exact MarkdownV2 dialect into HTML, and sends with
`parse_mode='html'`. See "Hyperlinks and user mentions" below for the full
detail on this (it went through a couple of iterations - that section
explains the current, working approach and why it replaced an earlier one).

## Bugs found after the first real deployment (now fixed)

The first version of this conversion was written and validated entirely
statically (no Telethon install, no live bot) - see "How this was verified"
above for why. After deploying it against a real bot token, several real
bugs turned up. All are now fixed; each is documented here because they're
genuine gaps in my original reasoning, not hypothetical edge cases, and
knowing the mechanism matters if something similar turns up later.

- **Images/videos/animations were sending as generic "unnamed" file
  attachments instead of rendering inline.** Root cause: Telethon decides
  whether an upload is a photo or a generic document by looking at the
  *file name extension* (`telethon.utils.is_image()` just checks the
  extension, it doesn't inspect the bytes) - and the freshly-uploaded-bytes
  case in `Bot._resolve_media_input()` was wrapping raw bytes in a bare
  `io.BytesIO` with no `.name` set at all. Fixed by giving that `BytesIO` a
  synthetic name with the right extension (`.jpg` for photos, `.mp4` for
  video/animation) before handing it to `send_file()`.
- **`/status` (and anything else that downloads a replied-to user's profile
  photo for the bounty poster) crashed with `PIL.UnidentifiedImageError`.**
  Root cause: handing a bare `Photo` object (as returned by
  `get_profile_photos()`) directly to `download_media()` is a
  [known Telethon rough edge](https://github.com/LonamiWebs/Telethon/issues/1519) -
  it can end up downloading a tiny/placeholder thumbnail representation
  instead of the full photo, which isn't a file PIL can open. Fixed by
  switching to `client.download_profile_photo(user, file=path,
  download_big=True)` - Telethon's purpose-built method for exactly this -
  instead of the more manual `get_profile_photos()` + `download_media()`
  chain.
- **Edited messages (captions specifically) were losing all MarkdownV2
  formatting** - showing up with literal backslashes, asterisks, and raw
  `tg://user?id=` link syntax instead of rendering bold/links/mentions (the
  Doc Q screenshot). Root cause: python-telegram-bot has an
  Application-wide default parse mode (`Defaults(parse_mode=...)`, configured
  in the original `main.py`) that silently kicks in for any call that
  doesn't explicitly pass `parse_mode`. `Bot.edit_message_caption()`'s one
  call site in `message_service.py` was relying on exactly that fallback and
  never passed `parse_mode` explicitly - which worked fine under PTB, but my
  compat `Bot` class had no equivalent fallback and defaulted to `None` (no
  parsing) instead. Fixed by giving `parse_mode` the same
  `"MarkdownV2"` default PTB effectively had, everywhere text is sent or
  edited (`send_message`, `edit_message_text`, `edit_message_caption`,
  `send_photo`, `send_video`, `send_animation`, and `InputMedia`'s own
  default for the `edit_message_media` path) - so any current or future call
  site that omits `parse_mode` now behaves the way it did under PTB, instead
  of silently sending raw markup.
- **`reward.message_id = message.id` crashed with `AttributeError`** (daily
  reward screens), which also explains the follow-up "chat_id and message_id
  must be specified to delete message" error a minute later in the same
  log - that reward's message_id was never saved because of the crash, so
  the later attempt to delete/edit that message had nothing to work with.
  PTB added `Message.id` as an alias for `Message.message_id` (for
  consistency with `Chat.id`/`User.id`) at some point, and several newer
  screens in this codebase (daily reward, devil fruit trade, RPS/RR games)
  use `.id` rather than `.message_id`. Fixed by adding `.id` as a property
  alias on the compat `Message` class.
- **Colored buttons still wouldn't show up even after the Bot API 9.4
  support was added.** This one was my own bug, not a Telethon gap: real
  PTB's `InlineKeyboardButton(text, api_kwargs={"style": "success"})` nests
  the style *inside* an `api_kwargs` dict (that's literally what
  `api_kwargs` is - a bucket of extra fields merged into the Bot API JSON
  request), but my style-lookup code was checking for a top-level `style`
  key instead of `extra["api_kwargs"]["style"]`, so it silently never found
  a style to apply. Fixed the lookup to check inside `api_kwargs` first.
- **Most group commands (`/settings`, `/add`, and effectively anything
  requiring a response from `group_chat_manager.py`) silently did nothing,
  and the "thanks for adding me" welcome message never sent.** This was the
  big one. `group_chat_manager.py`'s very first step on *every* group
  message checks whether it's a join/leave event via
  `update.message.new_chat_members[0].id == ...`, wrapped in
  `except (AttributeError, IndexError)` - which only makes sense (and only
  ever worked) because PTB guarantees `Message.new_chat_members` is always
  at least an empty tuple, never `None`, so indexing `[0]` on an ordinary
  message raises `IndexError` (caught) rather than crashing. My compat
  `Message` defaulted it to `None` instead (unlike `.photo`, which I did
  correctly default to `[]`) - so on every regular group message, that same
  line raised `TypeError: 'NoneType' object is not subscriptable`, which
  *isn't* one of the caught exception types. That exception then propagated
  up to `manage_after_db`'s catch-all `except Exception`, got logged, and
  the message was dropped with no response - before command dispatch, the
  admin check, or anything else ever ran. Every group interaction that
  needed `group_chat_manager.py` to actually respond was affected; things
  that don't touch it (or that you tested in private chat) were fine, which
  is why it looked like only specific commands were broken rather than
  groups being broken outright. Fixed by defaulting `new_chat_members` to
  `()`, matching what PTB actually guarantees.
- **Games (Guess or Life, Who's Who, Punk Records, Shambles) sent no
  initial hint, and no follow-up hints after their interval (30s/60s
  depending on the game).** These games run their hint loop entirely via
  `context.application.create_task(...)` - an initial send, then
  `await asyncio.sleep(hint_wait_seconds)`, then the function calls itself
  again to repeat. My `Application.create_task()` wrapped the coroutine in
  `asyncio.ensure_future()` and returned it, same as every call site in the
  codebase does - discarding the return value, since none of them need to
  await or track it themselves. That's the exact pattern
  [Python's own asyncio docs warn against](https://docs.python.org/3/library/asyncio-task.html#asyncio.create_task):
  a task with nothing holding a strong reference to it can be garbage
  collected before it finishes, "even before it's done" - and the longer a
  task stays suspended, the bigger that window gets. A quick fire-and-send
  task might survive by luck; a task suspended in `asyncio.sleep(30)` or
  `asyncio.sleep(60)` had a much larger window to get swept away mid-wait,
  which matches exactly what was reported (the recursive nature of the hint
  loop meant that once one iteration got collected, every hint after it
  silently stopped too). Fixed by having `Application` hold a strong
  reference to every task it creates in a set, removing it via
  `add_done_callback` once it completes - the standard fix for this,
  confirmed with a test that forces a GC pass mid-`asyncio.sleep()` and
  checks the task is still tracked and still completes.
- **Scheduled jobs and the game hint loop crashed with `ValueError: Cannot
  get entity by phone number as a bot`, and the games issue turned out to
  have a second cause on top of the task GC one above.** `User.tg_user_id`
  (and `Group.tg_group_id`) are stored as `CharField` - plain strings - and
  this codebase passes them as `chat_id` more or less interchangeably with
  actual ints throughout (`full_message_send`'s `chat_id` parameter is
  explicitly typed `int | str`). Bot API's HTTP/JSON transport never cared
  either way, but Telethon's entity resolution does: given a bare numeric
  *string* rather than an int, it doesn't recognize "this is just an ID" -
  it tries to resolve it the way a real user account would (username, phone
  number, ...), and a bot account is forbidden from doing that kind of
  lookup at all, so it fails with `BotMethodInvalidError` wrapped in a
  confusing `ValueError`. This hit every `context.bot.*` call anywhere a
  string id was passed - including the games' `chat_id=u.tg_user_id` in
  their hint loop, which explains why fixing the task-GC issue alone didn't
  fully fix them: the very first send in the chain was throwing before ever
  reaching the sleep-and-recurse step, so the chain never got anywhere,
  independent of whether the task itself survived. Fixed with a
  `coerce_peer()` helper, applied everywhere a chat/user id reaches
  Telethon (`Bot`'s methods, `Message.forward()`, chat-member lookups) -
  any string that's actually just a plain (optionally negative) integer
  gets converted to a real `int`; anything else (usernames, already-resolved
  entities) passes through unchanged. Verified end-to-end with a test that
  calls `Bot.send_message(chat_id='1001484109', ...)` (a string, exactly how
  the game code calls it) and confirms Telethon's own `send_message`
  receives a real `int`.

If you deploy this and hit something that looks similarly "off," the most
useful thing to send back is the exact command/action plus the traceback or
a screenshot - that's what made all of these findable.

## Correction: button colors are real, and now implemented

My first pass of this migration said the `style` field
`src/utils/button_style_utils.py` attaches to buttons (`api_kwargs={"style":
...}`) had no real effect, on the assumption that Bot API has no per-button
color field. That assumption was wrong, and post-dates my training data
either way: **Bot API 9.4 (February 9, 2026) added a real `style` field to
`InlineKeyboardButton`**, letting bots color buttons red/green/blue
(danger/success/primary) - which is exactly what `api_kwargs={"style":
...}` was already doing under python-telegram-bot (PTB hadn't added a typed
parameter for it yet, so `api_kwargs` - PTB's escape hatch for
not-yet-wrapped Bot API fields - was the correct way to reach it even in
the original bot).

This is now properly implemented in `src/tg_compat/_keyboard.py`: buttons
are sent using the raw MTProto `KeyboardButtonStyle` type
(`bg_success`/`bg_danger`/`bg_primary`) Telegram introduced alongside the
Bot API field. If your installed Telethon version's bundled schema doesn't
have this field yet, it's caught and the button is sent without a color
rather than failing the whole send - check your logs for a
`tg_compat: this Telethon version doesn't support colored buttons` warning
if colors don't show up; that means it's worth updating Telethon.

## Hyperlinks and user mentions - architectural change

Two previous rounds of fixes here (sorting entities, normalizing URLs) did
not resolve reports that hyperlinks still weren't rendering. Rather than
continue hypothesis-by-hypothesis against the earlier approach - hand-
constructing raw `telethon.tl.types.MessageEntity*` objects and passing them
via `formatting_entities=`, bypassing Telethon's own parser entirely - this
round replaces that approach altogether.

**What changed:** `src/tg_compat/_markdown.py` now converts this codebase's
MarkdownV2 into HTML, and every send/edit call uses `parse_mode='html'`
instead of hand-built entities. Telethon ships its own HTML parser
(`telethon/extensions/html.py`) - the same code every other Telethon-based
bot relies on - which handles the actual entity construction, including the
access-hash resolution mentions need. This removes an entire class of "did I
build the exact right binary protocol object" bugs that hand-rolling raw TL
entities was exposed to, in favor of generating a string (HTML) that's
trivial to read and verify correctness of directly, and letting mature,
widely-used library code do the rest.

Every construct maps onto a plain HTML tag: `*bold*` → `<b>`, `_italic_` →
`<i>`, `__underline__` → `<u>`, `~strike~` → `<s>`, `` `code` `` → `<code>`,
` ```lang ` blocks → `<pre><code class="language-lang">`, spoilers →
`<tg-spoiler>`, and `>quoted` blocks → `<blockquote>` (or
`<blockquote expandable>` for this codebase's `||`-suffixed expandable-quote
convention). Links and mentions both become `<a href="...">` - a regular
`https://` URL for links, `tg://user?id=X` for mentions - exactly the
mechanism confirmed in Telethon's own changelog ("Support
`<a href="tg://user?id=123">` mentions in HTML parse mode"), and exactly
the syntax you pointed me to. Nesting (a link inside a blockquote, bold
inside a link, etc.) falls out naturally from properly nested tags instead
of needing manual offset/length bookkeeping, which is also what made the
earlier approach hard to get fully right.

Tested directly against every construct this codebase actually uses,
including the full real `SHOW_USER_STATUS` message reconstructed field-for-
field (mention, bold bounty figures, an emoji-containing rank, a crew
deeplink, and an expandable-quoted location) - the HTML output is correct
and, unlike the old entity-offset approach, is something you can just read
to confirm: `User: <a href="tg://user?id=1001484109">Bharath</a>` /
`Crew: <a href="https://t.me/OnePieceBot?start=abc123">Jolly Pirates</a>` /
`<blockquote expandable>Location: Sabaody Archipelago</blockquote>`.

**Mentions specifically - the access-hash problem you flagged is real, and
now has two layers of defense:**

Constructing a working inline mention requires the sending account to know
the target user's access_hash, which Telegram only ever provides once the
bot has "encountered" that user somehow (a message, a shared chat, a
callback query - an ID alone is never enough; see
https://docs.telethon.dev/en/stable/concepts/entities.html). This is true
regardless of markdown vs. HTML vs. raw entities - it's a property of how
Telegram's API works, not something either parsing approach can bypass.
Two things now address it:

1. **`src/tg_compat/_types.py` now maintains its own access-hash cache**,
   fed by `remember_access_hash()` - called from `TelegramUser.from_entity()`,
   which is the single choke point through which every user entity observed
   anywhere in this codebase already passes (every incoming message, every
   callback query, every chat-member lookup). This is a durable, whole-bot
   cache of every user this bot has ever seen, independent of - and
   potentially more complete than - relying solely on Telethon's own
   internal session cache.
2. **`src/tg_compat/_mentions.py`** scans outgoing text for
   `[name](tg://user?id=X)` mentions before it's converted to HTML. For each,
   it checks the cache above first, then falls back to an explicit
   `get_entity()` call. If the user turns out to be genuinely unresolvable
   (never encountered by this bot in any capacity), the mention is rewritten
   from a link into plain `*bold*` text - so the person's name still shows
   and the rest of the message sends normally, rather than the mention
   silently failing or (worse) risking the whole send. Verified directly: a
   resolvable user's mention is left as a working link; an unresolvable
   one's is rewritten to bold; and a second mention of the same resolvable
   user reuses the cache without another network call.

This means a mention can still legitimately show as plain text rather than
a link - not because of a bug, but because Telegram itself has no way to
let a bot construct a clickable reference to someone it has never actually
encountered. If that happens for someone you'd expect to be resolvable
(e.g. they've definitely messaged the bot or share a group with it before),
that's worth flagging, since it would mean this fallback is triggering more
broadly than it should.

## Correction: hyperlinks were still not rendering, and are now actually fixed

Despite the "tested directly... the HTML output is correct" claim in the
section above, a live deployment showed every hyperlink in the bot -
Support Group, Global Challenge deeplinks, crew invites, all of it -
rendering as plain, non-clickable text. Bold text and blockquotes were
unaffected, which was the key clue that this was link-specific rather than
a general parsing failure.

**Root cause:** `message_service.py`'s `escape_invalid_markdown_chars()`
(unchanged from the original PTB codebase) runs over the *entire* outgoing
message, including any `[text](url)` link already built into it, and
backslash-escapes `# + - = { } . !` wherever they occur - so
`[Support Group](https://t.me/OnePieceSupportGroup)` actually reaches
`_prepare_text` as `[Support Group](https://t\.me/OnePieceSupportGroup)`,
and a deeplink's base64 payload (routinely ending in `=` padding) picks up
its own escapes on top of that. Real Bot API MarkdownV2 - what PTB relies
on, since Telegram's own servers do the parsing - unescapes `\X` to `X`
uniformly everywhere in a message, including inside a link's URL. That's
why PTB was never affected: this was never an "escaping is wrong" bug, it
was this compat layer's reimplementation not replicating that unescaping
for the one piece of a message it takes as a raw slice (a link's URL, and
`code`/`pre` content) instead of recursively re-parsing. Every other
construct recurses through `_to_html()`, which already unescapes correctly.

**Fix:** `_markdown.py` now has an `_unescape()` helper, applied to a
link's URL before it goes into the `href` attribute (and to `code`/`pre`
content, which had the identical gap - a code-formatted
`/challenge 10.000.000` example was showing literal backslashes before
each period). The closing `)` of a link is now located with the same
escape-aware scan already used for the closing `]`, rather than a plain
`str.find(")")`, so a URL containing an escaped `\)` works too.

A second instance of the same gap was in `_mentions.py`: its fast-path
check (`"tg://user?id=" not in text`) and its matching regex both expected
an unescaped `=`, so once `id=` became `id\=`, mentions were silently never
detected - meaning the access-hash resolvability check (and its bold-text
fallback for unresolvable users, above) never ran for *any* mention. The
mention still rendered as a link either way (via the `_markdown.py` fix),
but the fallback safety net for genuinely unresolvable users was quietly
bypassed rather than protecting anything. Both checks now tolerate the
escaped form.

**How this was actually verified:** by running the real
`escape_invalid_markdown_chars` together with the real
`markdown_v2_to_html`/`resolve_mentions` against realistic message text -
including a reconstruction of `SHOW_USER_STATUS` with a resolvable mention,
an unresolvable one, a bold bounty figure, and a crew deeplink - and
asserting on the resulting HTML, rather than reasoning about the code and
reading the output for plausibility. That's the difference from the
previous round: the reasoning about Telethon's HTML parser itself wasn't
wrong, it just was never actually exercised against what
`escape_invalid_markdown_chars` really does to a URL. Recommend testing
against a real bot token before fully trusting this too, for the same
reason as everything else in this document (no live Telegram/Telethon
connection in this environment) - though this round's testing at least
exercises the actual escaping + conversion code paths together, not just
one in isolation.

## Second correction: a link nested inside bold/italic/etc. could lose its URL entirely

Reported as: a Reddit repost's attribution line showed the poster's u/username
correctly (underscore intact) as the link *text*, but the underlying link
*target* was missing the underscore - and, more generally, any link nested
inside this codebase's `_..._`-wrapped caption lines (see
`reddit_service.py`'s `"_Posted by [u/{}]({}) on [r/{}]({})_"`) could fail to
render as a link at all, leaking raw `[brackets](and parens)` into the sent
message instead.

**Root cause:** `reddit_service.py` builds `author_url` by concatenating a
prefix with `post.author.name` - Reddit's own username, never escaped,
because escaping it would corrupt the URL. That's correct as far as it
goes. The problem is what the URL sits next to: the whole line is wrapped
in `_..._` for italics, and `_to_html()`'s delimiter search
(`_find_unescaped`, used by `consume_wrapped`) was a plain left-to-right
scan for the next unescaped `_` - with no awareness that it might be
scanning *through* a URL nested inside that italic span. A username like
"Ok_Direction3138" put a raw, unescaped `_` right in the middle of the URL,
and the scan latched onto that as the italic span's closing delimiter -
truncating it mid-URL. The link's own closing `)` was now past the point
where parsing had already stopped looking, so the link-forming branch never
found one, and the truncated fragment fell back to literal, broken-looking
markdown syntax. The swallowed `_` (consumed as a delimiter, the same way
the asterisks around `*bold*` never appear in the rendered output) is
exactly why the leaked URL text was missing its underscore - and the
"link" the report describes seeing was Telegram's own plain-text
URL auto-detection picking up that leaked fragment, not the compat layer
producing a real link entity.

This is a different mechanism from the first correction above (that one was
about characters *inside* a URL being wrongly escaped; this one is about a
raw character inside a URL being read as formatting syntax for something
entirely unrelated to that URL) - both happen to involve a link's URL, but
neither fix stands in for the other.

**Fix:** added `_atomic_span_end()`, which recognizes a
`[text](url)`/`` `code` ``/```` ```pre``` ```` construct starting at a given
position and returns where it ends without interpreting its interior, and
`_find_closing_delim()`, which uses it to skip over such constructs whole
while scanning for an outer delimiter - the same way a real MarkdownV2
parser treats them as opaque rather than rescanning their contents.
`consume_wrapped()` (bold/italic/underline/strikethrough/spoiler) now uses
`_find_closing_delim()` instead of the plain scan. Verified directly against
the real `CREW_JOIN_REQUEST_CAPTION` template too (an italic line wrapping
two more `[Captain]/[First Mate]` deeplinks), plus constructed cases with a
link-in-bold and a link-in-underline, and two genuinely separate italic
spans in one message (to confirm the new skip logic doesn't over-skip when
there's nothing to skip).

**Audit for the same failure mode elsewhere:** grepped for every place a URL
is built by concatenating a prefix with free-form dynamic text (as opposed
to `get_deeplink()`'s own base64-encoded-JSON URLs, whose alphabet can't
contain `_`/`*`/`~`/etc. and so was never at risk here) - `reddit_service.py`
is the only place that does this; Reddit is also the only external content
source in the codebase (no Twitter/Instagram/YouTube integration to check).
Everywhere else that puts dynamic text in a link's *display* text (crew
names via `Crew.get_name_escaped()`, item names, etc.) already runs it
through `escape_valid_markdown_chars()` first, which was always sufficient
on its own regardless of this bug - an escaped `\_` was never a candidate
delimiter match even before this fix. The gap was specifically "raw,
unescaped dynamic text in a URL, nested inside outer formatting," and
`reddit_service.py` was the only place with both halves of that.

## Ctrl+C / SIGTERM produced a raw traceback instead of shutting down cleanly

Reported as: pressing Ctrl+C printed a `CancelledError` from
`runtime.py`'s `run()` (at `await self._client.run_until_disconnected()`),
immediately followed by "During handling of the above exception, another
exception occurred" and a re-raised `KeyboardInterrupt` from
`asyncio/runners.py`.

**Root cause:** PTB's own `run_polling()`/`run_webhook()` install signal
handlers - by default for `SIGINT`, `SIGTERM`, and `SIGABRT` on non-Windows
platforms, per its own documentation - that stop the `Application` cleanly
(log a message, stop, return) - this codebase's `main.py`/`runtime.py` had
no equivalent, so Ctrl+C fell through to `asyncio.run()`'s own default
handling instead: on `KeyboardInterrupt`, it cancels the running task,
waits for that cancellation to finish propagating (the `CancelledError`
half of the traceback), and then re-raises the original
`KeyboardInterrupt` (the second half) once the task has actually stopped -
undocumented as a "bug" anywhere, it's just `asyncio.run()`'s documented
behavior, with nothing in this codebase catching it. Confirmed this was
the exact mechanism by reproducing an identical-shaped
`CancelledError`-into-`KeyboardInterrupt` traceback with a minimal
stand-in client and a real, self-delivered `SIGINT` - and separately
confirmed that `SIGTERM` (sent by whatever is supervising the process -
`systemctl stop` on a plain VPS, a container platform stopping/restarting
the container, etc. - the signal and the gap are identical regardless of
where this runs) was actually worse: Python has no default handler for it
at all, so the process was killed immediately with no graceful shutdown
opportunity whatsoever, not even a traceback.

**Fix:** `Application.run()` (`src/tg_compat/runtime.py`) now installs
handlers for `SIGINT`, `SIGTERM`, and `SIGABRT` via
`loop.add_signal_handler()` before awaiting `run_until_disconnected()` -
the same three signals, via the same mechanism, that PTB's own
`stop_signals` default handles (PTB's docs note the identical
`add_signal_handler`-not-implemented-on-Windows limitation too, which is
why this keeps the same `NotImplementedError` fallback). All three call
`client.disconnect()` (via the existing `create_task` tracking, so it
can't be garbage-collected mid-call) rather than doing nothing and letting
the signal fall through to Python's default behavior - `disconnect()`
resolves `client.disconnected` on its own (confirmed directly from this
bug report's own traceback, which showed `_run_until_disconnected` as
literally `await self.disconnected` in the installed Telethon version), so
`run_until_disconnected()` then returns normally with no cancellation
involved, and `run()` logs a clean "Bot stopped." instead. `main.py` also
keeps a `try/except KeyboardInterrupt` around the top-level
`asyncio.run(async_main())` as a fallback, for a signal arriving before
those handlers are registered (e.g. mid-`client.start()`) or on a platform
where `add_signal_handler` isn't available (it's POSIX-only).

**How this was verified:** by actually sending real `SIGINT`, `SIGTERM`,
and `SIGABRT` (via `os.kill` on itself, not a simulated call) to a minimal
stand-in process built around the exact same shape this report's
traceback revealed about the real client, both before and after the fix -
confirming the unfixed version reproduces the identical `CancelledError`-
into-`KeyboardInterrupt` traceback (for `SIGINT`) and an instant, ungraceful kill
with exit code 143 (for `SIGTERM`), and the fixed version exits 0 with a
clean "Received SIG.../Bot stopped." log and no traceback either way.

## Three bugs from live production logs: a missing import, an empty keyboard, and unresolvable notification recipients

**`NameError: name 'get_current_language' is not defined`** in
`game_service.py`'s `end_text_based_game`. Plain missing import, dropped
during the PTB-to-Telethon migration: `game_service.py` imported only
`set_current_language`, not `get_current_language`, from
`language_service.py` (which is itself unchanged/identical between both
versions - this was purely an import-list mistake, not a logic gap).
Checked every other call site of `get_current_language()` in the codebase;
all of them already import it correctly, so this was the one place it got
dropped. Fixed by restoring the import.

**`ReplyMarkupInvalidError: The provided reply markup is invalid`** from
`end_text_based_game` sending a global game's result message.
`get_keyboard()` in `message_service.py` unconditionally builds
`InlineKeyboardMarkup(keyboard_list)` whenever its `keyboard` argument
isn't `None` - including when it's an empty list, which is exactly what
`end_text_based_game` passes for a global game (`game.is_global()` means
there's no "go to message in group" button to add, so
`outbound_keyboard` stays `[]`). PTB/real Telegram's Bot API silently
treats an empty `inline_keyboard` array as no markup at all, but
`_keyboard.py`'s `convert_markup_to_buttons()` was turning that into an
actual, empty `buttons=[]` list handed to Telethon - which builds a real
(if empty) `ReplyInlineMarkup` for a non-`None`, non-empty-vs-missing
argument, and Telegram's raw MTProto layer rejects that outright, unlike
the Bot API layer which normalizes it away first. Fixed by having
`convert_markup_to_buttons()` return `None` whenever the result would have
no actual buttons in it (covers both an empty top-level list and a
markup whose rows are all individually empty). Verified directly: an
`InlineKeyboardMarkup([])` and an `InlineKeyboardMarkup([[]])` both now
convert to `None`; a normal one-button markup is unaffected.

**`PeerIdInvalidError` / `"bots cannot start conversations"`** from
`notification_service.py` sending a proactive notification. This one
isn't really a bug so much as a real architectural gap between the two
libraries, the same shape as the access-hash problem already documented
above for mentions - just hitting a different code path. Bot API lets a
bot message any user who has ever `/start`-ed it, indefinitely, with no
extra requirement; MTProto (what Telethon actually speaks) requires the
sending account to already have that specific user's access_hash, which
Telegram only ever provides once the bot has "encountered" them somehow
since the current session was established. A user who interacted with the
bot before this migration (or just hasn't messaged it again since) can be
a perfectly valid, long-time user - sitting right there in this
codebase's own database - and still be unreachable by direct send, purely
because Telethon's session has never independently observed their entity.
There is no way to retroactively obtain an access_hash for such a user;
this is a hard protocol constraint, not a missing feature.

Two changes, matching the two things already done for the mention case:
1. **`_types.py` gained `ensure_resolvable_peer()`**, mirroring
   `resolve_mentions()`'s cache-then-`get_entity()` pattern, called from
   every "new message to a user" method in `_bot.py`
   (`send_message`/`send_photo`/`send_video`/`send_animation`/
   `copy_message`, gated on the chat_id being a positive int - group/channel
   ids are negative in this codebase's numbering and don't have this
   problem, since the bot resolves those via its own membership) right
   after `coerce_peer()`. Unlike the mention case, there's no graceful
   in-message fallback for a message send, so this deliberately swallows
   every exception - it's a best-effort cache warm-up before the real
   send, not a gate, and the actual send raises its own correctly-typed
   error regardless of whether this ran.
2. **`notification_service.py`'s existing `except BadRequest` handler**
   (which already tolerated `bot_to_bot` sends as a non-fatal, expected
   outcome) now also tolerates this - logging and moving on instead of
   crashing the background task - since it belongs in exactly the same
   category: a legitimate reason a specific recipient can't be reached
   right now, not a bug to surface as an unhandled exception. Verified the
   classification logic directly against the real error string from this
   report's own traceback.

If notifications to specific long-time users keep failing this way, that's
this protocol constraint doing exactly what it's documented to do, not a
regression - the same as an unresolvable mention correctly falling back to
bold text isn't a bug either. The only real mitigation available is the one
already in place: the more places in the codebase a user's entity gets
observed (which happens automatically any time they interact with the bot
again), the more of them stay reachable for future proactive sends.

## Every "only usable in reply" command rejected its own Yes/No confirmation

Reported as: `.gift` (and, per the report, several other commands like
`.loan`) correctly accepted the initial command when sent in reply to the
target user's message, showing its confirmation prompt - but pressing
either Yes or No on that confirmation immediately popped
`COMMAND_NOT_IN_REPLY_ERROR` ("This command can only be used in a reply to
a message"), even though the command had, in fact, been used correctly in
reply.

**Root cause:** `manage_message.py` (shared, unchanged from PTB) re-checks
`command.only_in_reply` against `update.effective_message.reply_to_message`
on *every* update for a command, including the callback query generated by
pressing a confirmation button - not just the original message. For a
callback query, `effective_message` is the message the button is attached
to (the confirmation prompt itself), not the original command. In a group
chat, that confirmation message is itself sent as a reply to the original
command (`full_message_send`'s `quote_if_group` default) - so the real
reply chain needed to pass validation was always there, right up until
`runtime.py`'s callback query handler built the `Message` object with
`fetch_reply=False` explicitly, which unconditionally leaves
`reply_to_message` as `None` regardless of whether a real reply relationship
exists. The regular incoming-message handler uses `from_telethon`'s default
(`fetch_reply=True`), which is exactly why the *first* half of the flow (the
initial command) validated correctly and only the confirmation step broke.

This explains the report's own observation that it wasn't specific to
`.gift` - the bug is in the one, shared callback-query dispatch path every
button press goes through, not in any individual command's code, so it hit
every `only_in_reply` command that confirms via a callback button the same
way.

**Fix:** dropped the `fetch_reply=False` override in the callback query
handler, so it uses `from_telethon`'s default (`True`) - matching the
regular message handler. `from_telethon` only does the extra
`get_messages()` fetch when the message actually has a `reply_to` at all,
so this doesn't add cost to callback queries on messages that aren't
replies to begin with (e.g. most private-chat interactions).

**Verified:** isolated the exact conditional branch from `_message.py`
that decides whether to fetch the reply, and confirmed directly that
`fetch_reply=False` always produces `None` regardless of the real reply
chain, while `fetch_reply=True` correctly resolves it.

## Commands sent as /command@BotUsername were silently ignored

Reported as: `/reward` works, `/reward@ActualBotUsername` doesn't respond
at all - and this wasn't specific to one command, every command behaved
the same way with a username suffix attached.

**Root cause:** this one turned out to be in `manage_message.py` - shared,
unchanged code, not something the migration touched. Its command-name
extraction lowercases the whole first token of the message
(`(text.split(" ")[0])[1:].lower()`) - including any `@BotUsername` suffix
- and then tries to strip that suffix by removing `"@" + Env.BOT_USERNAME.get()`,
which is never itself lowercased anywhere in `Environment.py`. So the
strip silently does nothing whenever the registered username has any
uppercase letters in it - the normal case for Telegram usernames (e.g.
"OnePiece_BountyBot") - leaving `command_name` as e.g.
`"reward@onepiece_bountybot"`, which doesn't match any registered command
name and is just ignored. Reproduced directly with a realistic mixed-case
username before touching anything, and confirmed the fix (lowercasing the
username for this one comparison, since `command_name` is already
lowercase by that point) resolves it without affecting the plain
`/command` case.

Worth flagging: since this line is identical in the PTB codebase too, it's
very likely broken there in exactly the same way, not something specific
to this migration - the report just happened to surface it while testing
Telethon. Worth checking `/reward@YourActualUsername` against the PTB bot
too if you want that one fixed as well; the same one-line fix applies
there.

## Bot joining a group didn't send the usual "thanks for adding me" setup message

Reported as: PTB sends a welcome message with a feature-toggle keyboard
whenever it's added to a new group; Telethon sends nothing.

**Root cause, with appropriately less certainty than the fixes above** (this
one can't be fully confirmed without a live Telegram connection, which
isn't available in this environment): `group_chat_manager.py` (shared,
unchanged) detects "the bot was just added" by checking whether
`new_chat_members[0].id` matches the bot's own id. `_message.py`'s
`from_chat_action` builds that list by calling `client.get_entity(uid)`
for every user in the underlying `MessageActionChatAddUser` action -
including, when the bot itself is who got added, the bot's own id. A
fresh, first-ever-seen entity in a chat the client has no prior history
with is a documented Telethon rough edge (see e.g. the upstream issue
where a freshly-observed user in a `ChatAction` event comes back as a
"min" object with `access_hash=None`) - so this lookup failing (or
returning something that doesn't behave as expected) for the bot's *own*
id in a brand new chat would silently drop it out of `new_chat_members`
entirely, making `new_chat_members[0]` raise `IndexError` one level up
(already caught there, so no crash - just silent failure to detect the
join at all).

**Fix:** the bot's own id no longer needs any lookup - it's already known
from `get_me()` at startup (`runtime.py`), so `from_chat_action` now
constructs that one entry directly instead of resolving it, while other
newly-added users (real group members) still resolve normally via
`get_entity()` as before. This is a safe change regardless of whether it's
the *exact* mechanism at play - there's no scenario where trusting
already-known information about the bot's own identity over a fresh
network lookup for it could make anything worse - but flagging the
uncertainty rather than presenting this as a confirmed root cause, unlike
the fixes elsewhere in this document that were reproduced directly.
Verified the resolution logic itself in isolation: the bot now always
ends up in `new_chat_members` even when `get_entity()` is made to fail for
every id, while other users still go through the normal lookup path
unaffected.

If this doesn't fully resolve it, the next thing worth checking is
whether `event.get_chat()` (resolving the chat/group itself, earlier in
the same function) has a similar issue for a brand new chat - that one
was left alone here because, unlike the bot's own identity, there's no
safe way to construct a fallback without already knowing the chat's type
(private/group/supergroup/channel), and it seemed like the less likely of
the two given Telethon needs that info just to know which chat an update
even belongs to.

## "Thanks for adding me" progressed further, then hit a new crash: "No authorized users provided for delete button"

The bot-added-to-group fix above got the welcome-message flow actually
running (confirmed by the traceback showing `screen_settings_features.py`
being reached, which wasn't happening before) - but it now crashed one
step further in, in `get_keyboard()`'s validation that a delete button
must have at least one authorized user.

**Root cause:** the same fresh-entity fragility as the bot's own identity
fix above, just for the *other* side of that event. `get_keyboard()`
defaults `authorized_users` to whoever triggered the current update
(`update.effective_user`) when no explicit list is passed - which is what
`screen_settings_features.py` relies on here. But `effective_user` for
this event depends on `from_chat_action` resolving the *sender* of the
`MessageActionChatAddUser` action - the admin who did the adding - via
`event.get_sender()`, a full, network-resolved entity lookup. If that
admin has no prior history with the bot either (plausible - whoever adds
a bot to a *new* group isn't necessarily someone who's messaged it
directly before), that resolution can fail the same way, leaving
`from_user` (and so `effective_user`) as `None` - and everywhere that
lookup failure was already caught by a blanket `except Exception: pass`,
so it never crashed there, it just silently produced an empty
`authorized_users` list two layers away.

**Fix:** fall back to `event.sender_id` when full resolution fails -
confirmed via Telethon's own docs that, unlike `get_sender()`, this is a
local property with no network call involved, so it's available
regardless of whether the full entity is. A minimal `TelegramUser` built
from just that id is enough for everything downstream actually needs (the
id, not a display name). Verified in isolation: `effective_user` is never
`None` now even when full resolution is made to fail outright, and the
normal case (resolution succeeds) is unaffected.

## The only_in_reply check now runs once, not on every update for a command

Per explicit request: rather than making the callback-query re-check of
`command.only_in_reply` keep working reliably (the previous fix, above),
skip the re-check entirely - a command's reply-validity is a fact about
how it was originally invoked, not something to keep re-deriving from
every later update tied to it.

Turns out there was already a precedent for exactly this, one check below
it: `allow_reply_to_bot` already has `and not is_callback` in its
condition, under the same `REPLY_TO_MESSAGE_BUG_FIX` comment - this looks
like the same fix, just never finished being applied to the check right
above it. `only_in_reply` now has the identical `and not is_callback`
added to match.

The earlier fix (making `fetch_reply` actually populate
`reply_to_message` for callback queries) stays - it's not made redundant
by this, since `allow_self_reply`'s check a few lines down still reads
`reply_to_message` on every update, callbacks included, with no
`is_callback` gate of its own.

Since `manage_message.py` is shared, unchanged code, this applies equally
well on the PTB side - not fixing a bug there (PTB's `reply_to_message`
was always populated correctly), just removing a redundant re-check that
never had any reason to run twice in the first place.

## Note: "Server closed the connection: [Errno 104] Connection reset by peer"

This is Telethon's own logger (`telethon.network.connection.connection`),
not an exception from this codebase, and nothing crashed after it in the
logs that prompted this section - normal, periodic connection resets from
Telegram's servers are expected over a long-running connection, and
reconnecting from them is something Telethon already handles on its own.
Not treating this as something to fix; flagging it here so it's not
mistaken for an unaddressed item next time these logs come up.

## "No authorized users" again after the previous fix - this needed a different kind of fix, not another guess

The previous entry's fix (falling back to `event.sender_id`) did not resolve
this in practice - the exact same crash recurred after deploying it. Worth
being honest about that rather than describing this as confirmed-fixed
again, the same way the previous entry already had to walk back the one
before it.

Two changes this time, for two different reasons:

**Better resolution, on a best-effort basis:** added `event.get_added_by()`
as another attempt between the existing `get_sender()` and `sender_id`
fallbacks. This is Telethon's own purpose-built method for "who added this
user" specifically (confirmed from Telethon's own docs, not assumed) -
distinct from the generic `get_sender()`, and worth trying because it may
succeed via an internal strategy `get_sender()` doesn't use, particularly
for plain (non-supergroup) chats where a service message's sender isn't
necessarily populated the same way a regular message's is. This still isn't
verified against a live connection, so treat it the same way as the
previous attempt: plausible, not confirmed.

**A fix that doesn't depend on any of that working:** this is the actual
reason to expect this resolved now. `screen_settings_features.py` no
longer unconditionally asks for a delete button - it only does when
`update.effective_user` actually resolved to something, and skips the
button entirely otherwise. `get_keyboard()`'s authorized-users check can
only ever fire when a delete button was requested in the first place, so
this makes the crash structurally impossible for this message regardless
of whether entity resolution behaves the way the paragraph above expects
it to. Confirmed directly against `get_keyboard()`'s own validation code
that `add_delete_button=False` cannot raise this exception no matter what
`authorized_users` contains, and that the same code does raise it under
the old unconditional `True` - so this isn't a no-op change standing in
for a real fix, it removes the failure mode's only trigger.

Net effect: the group setup message should now send either way - with a
delete/close button when whoever added the bot could be identified, without
one when they couldn't. If it's still not sending after this, the crash
has moved somewhere other than this specific exception, and the next logs
would need to show a different error for that to be diagnosable.

## Unresolvable-peer crashes were only handled for notifications - generalized to every background task

A new unhandled `PeerIdInvalidError`/`BadRequest` crash showed up from a
`full_message_send` call that wasn't going through
`notification_service.py`'s `send_notification_execute` - meaning it didn't
benefit from that function's existing tolerance for this condition. A
search turned up dozens of other places in this codebase that also fire a
message to a specific user as a background task
(`context.application.create_task(...)`) - game results, location-change
DMs, etc. - none of which have their own handling for this.

Rather than patching each one individually, the fix went into
`runtime.py`'s `create_task()` wrapper itself - the one place every one of
those calls already funnels through. It now recognizes the same
"cannot start conversations"/"invalid peer" condition as benign and logs
it at info level, consistent with how `notification_service.py` already
treats it, instead of logging every occurrence as a scary unhandled
exception. Genuinely unexpected exceptions are unaffected - still logged
in full, as before.

## Local leaderboards regressed to the exact pattern PTB's history already moved away from

Reported as: local leaderboards not sending in groups (falling back to
showing global ranks instead), despite the feature being enabled and the
group having enough active players.

**Root cause:** confirmed directly against PTB's source - `leaderboard_service.py`
is not shared code between the two versions (unusual for this codebase; almost
everything else is), and it had genuinely diverged. PTB sends local
leaderboards to each group *sequentially*, one at a time, awaited, wrapped
in its own try/except - with a comment explaining this replaced an earlier
approach that spawned a concurrent task per group, which held every
group's leaderboard data (DB results, formatted images, pending Telegram
requests) in memory simultaneously and caused a RAM spike severe enough to
get the whole process killed. The Telethon version had exactly that
earlier, abandoned approach - firing all groups as concurrent
`create_task()` calls with no error handling of their own.

This lines up with the reported symptom well: the global leaderboard sends
first, synchronously, and completes before the concurrent local burst even
starts - so it always goes out. If that burst is what's crashing the
process (matching PTB's own documented history for this exact pattern),
every local leaderboard silently never arrives, and whatever a group falls
back to showing in its place would naturally look like "global ranks
instead."

**Fix:** replaced the Telethon version's loop with PTB's exact sequential
version, comment included. `leaderboard_service.py` is now identical
between both codebases apart from the usual import lines.

## Two other reports investigated - found to be shared code working as designed, not Telethon-specific bugs

**Sabaody location DM sent alongside the New World move confirmation:**
traced the full decision path (`location_service.py`'s `update_location()`,
`screen_change_region.py`'s `send_proposal()`, `notification_service.py`'s
`send_notification()`, and the `/reward` screen that triggers all of it) -
every one of these files is identical between PTB and Telethon, including
the exact conditions that decide whether to send the location-reached
notification versus the New World proposal. I couldn't find a compat-layer
difference that would explain PTB and Telethon behaving differently here
given genuinely identical logic. Two things worth checking on your end
that wouldn't be a code bug at all: whether `SEND_MESSAGE_LOCATION_UPDATE`
is set the same way in both deployments' environments, and whether the
specific test account has a different DM history with the PTB bot token
versus the Telethon bot token (they're presumably separate bot accounts,
so "has this player ever DMed *this specific* bot" can genuinely differ
between them even for the same person) - either would produce exactly this
kind of difference without any code being at fault. Flagging this rather
than guessing at a fix for code that's already identical between both
versions.

**Errors not appearing in `ERROR_LOG_CHAT_ID`:** checked this against PTB
directly rather than assume - forwarding to the error log chat
(`log_error()` in `message_service.py`) is called from exactly one place
in *both* codebases (`devil_fruit_service.py`), identically. The specific
example raised (the reddit image resize retry) was never wired to forward
in either version - it's a local, handled-retry diagnostic log, unrelated
to `log_error()`. Nor does the top-level exception handler in
`manage_message.py` (which catches essentially all command-processing
errors) call `log_error()` in either version - it only logs locally. So
this is accurately described as "the bot barely forwards anything to the
error log chat," but that's how the codebase has always worked in PTB too,
not something the migration changed. If the actual want is broader
error-log-chat coverage, that's a real, worthwhile feature to add - just a
different kind of task than "fix a Telethon regression," and one that
would change PTB's behavior too since the relevant code is shared.

## Local leaderboards: reverted back to concurrent sending, by explicit request

The sequential-sending fix two entries up (restoring PTB's approach, added
because of the RAM-spike/OOM-kill history PTB's own comment describes) was
explicitly reverted back to concurrent `create_task()` calls per direct
request - this is now an intentional, deliberate divergence from PTB, not
an oversight. If the OOM issue resurfaces, this is the first place to look;
PTB's sequential version (with its explanatory comment) is still sitting
in the PTB codebase unchanged if reverting back is ever wanted again.

Also lowered `LEADERBOARD_MIN_ACTIVE_USERS`'s default from 20 to 10 (also
explicit) - PTB's default is unchanged at 20, so this is now an
intentional difference between the two as well, not just this file's
sending strategy.

## New feature: all errors now forward to ERROR_LOG_CHAT_ID, not just the one devil-fruit case

**Follow-up refinement, same feature:** `report_error()` now sends as one or
more MarkdownV2 code blocks (```` ```python ... ``` ````) instead of plain
text, so Telegram renders it with syntax highlighting and a one-tap copy
button. And it no longer truncates - long text is split across as many
messages as it takes (on line boundaries, so a line is never cut mid-way),
so the complete traceback always gets through regardless of length.

Escaping is minimal by design: inside a MarkdownV2 code block, only `\` and
`` ` `` need escaping (per Bot API's own spec) - so `report_error()` escapes
just those two, per chunk, before wrapping it in the fence. Verified this
directly against the real `markdown_v2_to_html()` converter: a traceback
containing literal backslashes and backticks round-trips exactly, and
regular code content with underscores/asterisks (e.g. `player_language`,
`a*b`) renders as plain text inside the block rather than being
misinterpreted as italic/bold - confirming code blocks are treated as
literal content, not reprocessed as further markdown, exactly as intended.
Also verified a ~20,000-character traceback splits into multiple chunks
with the full content reproduced exactly when reassembled - nothing lost
to the old truncation.

Explicit request, and an explicit divergence from PTB (which only ever
forwarded that one specific error) - this Telethon bot now forwards every
unhandled exception it catches, with the full traceback, not just that one
case.

Added `Bot.report_error(text)` in `_bot.py`: sends `text` straight to
`Env.ERROR_LOG_CHAT_ID` as plain text (`parse_mode=None` - arbitrary
traceback content should never go through markdown/HTML parsing, which
could itself fail on unpredictable characters in the error text), never
raises itself (a failure while reporting an error shouldn't mask the
original one or crash whatever's already mid-failure), and truncates to
Telegram's message-length limit by keeping the *end* of long text, since
that's where the actually-relevant stack frame is.

Deliberately doesn't reuse `message_service.py`'s existing `log_error()`
(the one PTB-shared function that already forwards the devil-fruit case) -
that needs a full `context`/`update` and pulls in the whole markdown
pipeline, which several of the places below don't have or don't want for
raw traceback text. Left `log_error()` and its one existing call site
alone; `report_error()` is a separate, parallel path.

Wired into every place in the Telethon-specific layer that was catching
exceptions and only logging them locally:
- `manage_message.py`'s top-level per-update handler (catches essentially
  all command/message-processing errors) - *correction: not the errors of commands and buttons;
  the handler at the end of `manage_after_db` caught those first and only logged them, so they
  were never forwarded until "PostgreSQL: some commands and buttons did nothing" below*
- `runtime.py`'s `create_task()` wrapper (every background "fire and
  forget" task - game results, notifications, etc.)
- `runtime.py`'s three event handlers' own `except` blocks, for when
  building the compat `Message` object itself fails (`NewMessage`,
  `ChatAction`, and the callback-query handler)
- `_jobqueue.py`'s job runner (every scheduled APScheduler job) and
  `Job.run()` (manually-triggered jobs)

Not wired in: genuinely expected, non-fatal conditions that already get
their own quieter handling on purpose - the peer-resolution-failed case in
`create_task()`'s wrapper (logged at info level, not treated as an error at
all - see above), and anywhere already deliberately catching a *specific*
exception type to degrade gracefully (`Forbidden`, `bot_to_bot`, etc. in
`notification_service.py`) rather than treat it as unexpected.

A literal Python `SyntaxError` at import time (before the bot can connect
to Telegram at all) obviously can't be forwarded this way - there's no
bot connection yet for it to send through - so "all kinds of errors" here
means everything that can happen once the bot is actually running.

Verified `report_error()`'s properties directly: no-op when
`ERROR_LOG_CHAT_ID` isn't set, truncates long text while preserving the
end, and never raises even when the underlying send itself fails.

## Correction: the New World cap/confirmation WAS broken - just not for the reason first suspected

An earlier round of investigation (mentions of "PTB doesn't DM about
reaching Sabaody" a few entries back) traced this same general area,
concluded the shared cap-and-propose logic was correct, and even verified
that conclusion by simulating a Paradise -> deep-New-World jump in
isolation - which did cap correctly. That simulation just tested the wrong
starting condition. A screenshot of the real bot skipping the confirmation
outright (straight to "You are now on Fish-Man Island", no prompt) made
clear something was still wrong, and the user's own guess - "something to
do with the location before claiming the reward" - pointed at the right
place.

**Actual root cause:** `location_level` defaults to `0` in the database
(`SmallIntegerField(default=0)`) for any account that has never had a
location assigned through normal play. Level `0` isn't undefined, though -
it's a real, defined location: `ND = Location(0, "None", Region.ND, 0, "")`
- literally named "None", which is exactly what the `/status` screenshot
showed for this account before the fateful `/reward`. `Region.ND` is a
*third* region, distinct from both `Region.PARADISE` and
`Region.NEW_WORLD`.

The cap condition only checked `is_paradise_by_level(user.location_level)`
- true for an account already somewhere in Paradise, but false for one
still at ND, since `Region.ND != Region.PARADISE`. So an account whose
bounty reaches New World tier before its location has ever been set even
once (a gift, an admin grant, or - as in this whole conversation - a lot
of rapid test-bounty changes, all before the first `/reward` or command
that triggers a location check) skips the cap entirely: `is_paradise_by_level(0)`
is `False`, the whole condition is `False`, and `effective_location` stays
the raw, uncapped, straight-to-New-World location with no confirmation
ever shown - exactly the screenshot.

**Fix:** changed the condition to check `not is_new_world_by_level(user.location_level)`
instead of `is_paradise_by_level(...)` - "not already in New World" covers
both starting states (ND and Paradise) that should still cap on the way
into New World, while leaving already-New-World accounts free to keep
moving without re-triggering it. `is_new_world_by_level(0)` is also
correctly `False` (ND isn't New World either), so this doesn't
inadvertently cap accounts that are already progressing normally.

**Verified two ways:** first with simulated data across all five relevant
transitions (ND->Paradise, ND->New World, Paradise->Paradise,
Paradise->New World, New World->deeper New World) to confirm no
regressions - then directly against the real `Location.py` module and its
real data (with the minimal env vars needed just to import it), confirming
`ND.name` is literally `"None"`, `get_last_paradise()` returns Sabaody
Archipelago at level 20, Fish-Man Island is level 21 in `Region.NEW_WORLD`,
and the exact old-vs-new condition evaluates to `False`/`True`
respectively for this exact scenario using the bot's own real data, not
stand-ins.

This is shared, unchanged code (`location_service.py` and `Location.py`
are both identical to PTB), so it's a pre-existing gap, not something the
migration introduced - and it doesn't depend on which chat type the
triggering command came from, so it applies the same way in groups as in
DMs.

## Reddit job crashing on a transient Reddit API error (HTTP 500)

This one is different in kind from everything else in this document: the
traceback (`asyncprawcore.exceptions.ServerError: received 500 HTTP
response`, from `async for post in hot_posts:` in `reddit_service.py`) is
Reddit's own servers having a momentary problem, not a bug in this
codebase - nothing here talks to Telethon or PTB at all, it's the
`reddit_post_one_piece`/`reddit_post_meme_piece` timer fetching posts via
`asyncpraw`. The fact that this surfaced as a clean, readable traceback in
the error log chat rather than silently vanishing is the new error-reporting
feature (a few entries up) working as intended, for a different, unrelated
kind of error than it was built for.

**Fix:** wrapped the one call site (`timer_service.py`'s dispatch of
`Timer.REDDIT_POST_ONE_PIECE`/`REDDIT_POST_MEME_PIECE` - confirmed the only
caller of `reddit_service.py`'s `manage()`, imported there as
`send_reddit_post`) in a try/except for
`asyncprawcore.exceptions.AsyncPrawcoreException` - the base class covering
both `RequestException` (network/connection-level issues) and
`ResponseException` and its subclasses like `ServerError` (HTTP error
responses of any status). Logs a warning and moves on instead of raising -
the next scheduled run of the same timer just tries again, which is
already how APScheduler jobs behave here every few minutes/hours. Chose
this call site specifically (rather than wrapping the fetch loop inside
`reddit_service.py` itself, which would need re-indenting ~130 lines for
the same effect) since it's the only place this function is ever invoked
from, so the two are equivalent in what they protect.

**On verification:** couldn't pip-install `asyncpraw`/`asyncprawcore` in
this environment to test directly (repeated attempts returned "no matching
distribution found" even for the base package, seemingly a sandbox/network
issue rather than anything about these specific packages, which are
ordinary, actively-maintained PyPI packages). Confirmed the exception
class and hierarchy via two independent sources instead: the official
asyncpraw FAQ documentation, which names
`asyncprawcore.AsyncPrawcoreException` directly as the base to catch, and
the actual `asyncprawcore/exceptions.py` source, whose `ResponseException.__init__`
formats its message as `f"received {response.status_code} HTTP response"` -
matching the reported traceback's text exactly, which is what gives this
confidence despite not being able to execute it directly. Also verified the
try/except control-flow logic itself (catches the right category, doesn't
swallow an unrelated exception type) against a simulation built from that
same confirmed hierarchy.

## Blocked users, kicked-from-group and deleted-message errors were reported as bugs; Delete now also removes the user's command

Three separate error-log reports, one shared cause. A notification to a user
who had blocked the bot (`UserIsBlockedError`), an edit of a message that
had been deleted in the meantime (`MessageIdInvalidError`, "Message to edit
not found") and a "thanks for adding me" message in a group the bot had
been kicked/banned from (`ChannelPrivateError`) all surfaced as "Unhandled
exception in background task" / "Error handling update". The code that
copes with those situations (`except Forbidden` in
`notification_service.py`, the DM sends in `game_service.py`,
`broadcast_service.py`'s `_is_permanent_failure`, ...) was written for Bot
API, which reports "the user blocked the bot" and "the user's account was
deleted" as a **403 Forbidden**. MTProto reports the very same conditions
as **400**s, so `translate_errors()` turned them into a plain `BadRequest`
and they slipped past every one of those handlers.

**Fix:**
- `_errors.py` now maps `UserIsBlockedError` and `InputUserDeactivatedError`
  to `Forbidden` (with Bot API's own wording, "bot was blocked by the user" /
  "user is deactivated"). `ChannelPrivateError` deliberately stays a
  `BadRequest`: `_types._get_chat_member` and the `ignore_bad_request_exception=True`
  group edits in `game_service.py` already depend on it being one, so
  changing its type could turn a quietly-tolerated situation into a new crash.
  It only gets a stable text (`CHAT_NOT_ACCESSIBLE_MESSAGE`) to be recognised by.
  The four texts live in `error.py` so the code raising them and the code
  matching them can't drift apart.
- `runtime.py`'s `create_task()` wrapper (the same one extended for unresolvable
  peers in an earlier entry) now treats all four conditions - blocked, deactivated,
  message to edit gone, bot lost access to the chat - as expected outcomes
  and logs them at info level. Anything else is still logged in full and
  reported to `ERROR_LOG_CHAT_ID`, exactly as before.
- `manage_message.py`'s `manage_after_db` handles the "chat not accessible"
  `BadRequest` the same way it already handled `Forbidden` (a warning, not an
  "Error handling update" report).

**Delete also deletes the command that triggered the message.** Tapping a
Delete/Close button (group settings, any `add_delete_button=True` message,
a Yes/No confirmation whose button is a delete button, ...) now removes the
bot message and, in a group, the command the user sent to get it. In a group the bot quotes the
command it answers, so that command is the bot message's `reply_to_message`.
It is only deleted when it really is a command (starts with one of
`COMMAND_PREFIX_ALIASES`), was sent by the very user who tapped the button,
and isn't a forum-topic header - so a reply to *another* player's message
(e.g. `/status` on someone else's message) never deletes that player's
message. Deleting someone's message needs the bot's "delete messages" admin
right, so it's best effort: if the bot lacks it the bot message is still
deleted and nothing is raised. Not applicable in private chats, where the
bot doesn't quote the command. (This reply-based guess is now only the fallback:
the next entry covers commands used in reply to someone else's message and
group auto delete.)

**On verification:** ran the real code with real Telethon (1.45) error objects
and a fake client: the original code reproduces all three reported errors,
the fixed code doesn't; the pre-existing mappings (`FloodWaitError` ->
`RetryAfter`, "message is not modified", 403s, `PeerIdInvalidError`,
`UserNotParticipantError`, timeouts) and the reporting of genuine bugs are
unchanged; the Delete button's authorization check is unchanged, and the
command is left alone for a different user, a non-command, a bot/anonymous
sender, a topic header and private chats.

## Auto delete and Delete now remove the user's command wherever it was sent; two more background-task errors

Four reports from the error log / from use, fixed together.

**1. Group auto delete only deleted the bot's message, not the command.**
`auto_delete_process` (the minute job behind /settings' auto delete) only
knew the id of the bot message it had queued, and nothing linked that
message to the command it answered.

**2. Delete didn't remove some commands - the ones used in reply to another
message.** The previous entry found the command through the bot message's
`reply_to_message`. But some screens (`/status`, for one) answer the message the
command was *replying to* instead of the command, so the reply pointed at
somebody else's message, which is (rightly) never deleted.

**Fix for 1 and 2:** `message_service.py` now remembers, at the moment the bot
answers a command in a group, which command message each answer belongs to
(`link_message_to_command`, called by `full_message_send` and `full_media_send`
right after the send; it never raises, so it can't break a send). The link is
made only when the update is a message (not a button tap) whose text is a
command, in a group, and the answer went to that same chat; it doesn't matter
which message the bot replied to. The registry is bounded (20,000 links, oldest
dropped first). Then:
- Tapping Delete (`manage_message.delete_message_and_command`) deletes the bot
  message and the linked command. Any user the button authorizes can tap it, as
  before; the linked command is the one that triggered the message, whoever sent
  it. A tap by an unauthorized user changes nothing and keeps the link. Without
  a link (see below) it falls back to the previous entry's reply-based guess,
  with all its safety conditions.
- Auto delete (`auto_delete_process`) deletes the linked command right after the
  bot message. Nothing is deleted while the message is deferred because of an
  active challenge, and the link is kept for when it is finally deleted.
Limits: the registry lives in memory, so after a restart messages sent before it
have no link (Delete falls back to the reply-based guess; auto delete only
removes the bot message). Deleting somebody else's message needs the bot's
"delete messages" admin right: without it the bot message is still deleted and
nothing is raised. Flows that delete their own messages (fight/plunder retreat,
game rejection, ...) don't go through either path and are unchanged.

**3. `Could not find the input entity for PeerUser(user_id=...)` reported as an
unhandled background-task error.** Telethon can only message a user whose
access hash it has seen. For a user id the bot has never encountered it raises a
bare `ValueError`, which `translate_errors` turned into a generic
`TelegramError` - nothing treated that as a "recipient can't be reached" case.
`ensure_resolvable_peer` used to swallow the failed lookup and let the send
raise the same error. Now `ensure_resolvable_peer` returns False for exactly
that error (and True for anything else, e.g. a network hiccup, which the send
itself will report), and `Bot._warm_user_peer` raises
`BadRequest("Invalid peer: the bot has never encountered this user, so it cannot
message them")` before the doomed send (send_message, copy_message, send_photo,
send_video, send_animation). The text contains "invalid peer", which
`notification_service.py` and the `create_task` wrapper in `runtime.py` already
treat as expected, and deliberately none of the snippets `broadcast_service.py`
takes as "permanent" - the player isn't deactivated, since they can still become
reachable by messaging the bot. Any other `ValueError` still ends up as the
generic `TelegramError`.

**4. `Failed to generate a valid game board after multiple attempts` (C0) from
`restart_hint_thread_if_down`.** Punk Records, Shambles and Who's Who build
their board the first time it's needed. A game with no board therefore never
started - the players got that C0 message when they tried - but the periodic
hint-thread restarter kept trying to build it for every such game, every hint
interval: a burst of downloads that fail the same way, reported as an unhandled
background-task error each time. `restart_hint_thread_if_down` now skips games
whose board is missing (in a global game, also the opponent's). Starting the
game again from its Play button is what retries. Guess or Life builds its board
locally and is unaffected. Why the boards couldn't be built is the next entry.

**On verification:** the real functions against fake Telethon clients/bots and an
in-memory database: the previous code reproduces each report (auto delete
deleting `[bot message]` only, Delete leaving the command in the chat, the
unhandled `TelegramError` with Telethon's text, the `CommonChatException` from
the restarter), the new code doesn't, and the Round 1 behaviours (private chats,
unauthorized taps, the reply-based fallback, Forbidden/ChannelPrivate handling)
still pass. Not testable here: a live group - in particular whether the bot has
the "delete messages" right there.

## Who's Who: it can't start a game when the image host refuses the bot's downloads - the images can now ship with the bot

Every Who's Who game downloads the character's image when it starts, from
Fandom's image server (`static.wikia.nocookie.net`: all 678 `anime_image_url`s of
`assets/items/character.json`). If a download fails the game picks another
character, up to 10 times; if all 10 fail the player gets "Error C0: Failed to
generate a valid game board ... due to missing resources", and the restarter of
the previous entry used to repeat the failure in the background.

The download function is `download_temp_file()` in `src/utils/download_utils.py`
(not in `game_service.py`), and it was **already sending a browser User-Agent**
before any of this. So a User-Agent is not what's missing, and I can't tell you
which of the possible causes applies: Fandom's CDN couldn't be reached from where
this was built. The log says it, per attempt: `Dead image link for <name>: HTTP
Error 403: Forbidden` (the CDN refuses your server - the most likely one: CDNs
often distrust the addresses of cloud hosts, and some tell a script from a
browser by the TLS handshake whatever the User-Agent says), `HTTP Error 404`
(that image is gone from the wiki), `<urlopen error ...>` (network/DNS),
`Failed to process image` (what came back isn't an image).

**What changed**
- *The cause is no longer lost.* The `ValueError` of a failed image now carries
  it (`Image unavailable for Zoro (HTTP Error 403: Forbidden)`), and
  `get_generic_boards_for_guess_game` logs one ERROR with the last cause and the
  game id when it gives up. The player's message is unchanged.
- *Bundled images (the fix that doesn't depend on the CDN letting the server
  in).* `WhosWho` looks for `assets/images/characters/<name>.jpg` first and uses
  it - a copy in the temp folder, like a download - with no network at all; only
  characters without a bundled image are downloaded. `<name>` comes from the image
  url (`.../Abdullah_Anime_Infobox.png/revision/latest?cb=...` ->
  `Abdullah_Anime_Infobox.jpg`, `get_bundled_image_file_name`). A bundled file that
  can't be used (an empty file, or a Git LFS pointer deployed instead of the
  image) is ignored with a warning and the image is downloaded instead.
  `scripts/download_character_images.py` makes the bundle: run it on any machine
  that CAN download the images (your computer: if they open in your browser it
  works), then commit `assets/images/characters` and deploy. It downloads
  4 at a time, converts each image the way the bot already does (RGB, shrunk if
  longer than 1200 px, JPEG), skips what is already there (so stopping and
  re-running is fine), and ends with a summary by reason - including the dead
  links, whose characters Who's Who can't use (it moves on to another when it
  hits one). The files are `.jpg` on purpose, like the rest of the images in
  `assets/`: this repo's `.gitattributes` treats `*.jpg` specially (Git LFS), so
  they are committed exactly as `assets/images/saved_media/*.jpg` are.
- *A sturdier download, for the characters that aren't bundled.* The new
  `src/utils/image_fetch.py` (it imports nothing from the bot, so the script uses
  it too) sends everything a browser loading an image sends (Referer = the wiki's
  own page, Sec-Fetch-*, client hints; no `image/avif`, which Pillow 10 can't
  open) and, when that fails, tries other ways before giving up: **curl_cffi**
  (new in `requirements.txt`, optional: the bot runs without it), which does a
  real Chrome's TLS/HTTP2 handshake, and an **image proxy** if the
  `IMAGE_PROXY_URL` environment variable is set, e.g.
  `https://wsrv.nl/?url={url}&output=jpg` (the proxy downloads the image instead
  of your server, which is the way around a CDN that blocks its address). A dead
  link (400/404/410) is final: no other way is tried. A host that answers a web
  page with 200 instead of an error is now a failure (found by the file's
  signature), where it used to crash later with `PIL.UnidentifiedImageError` -
  which the retry loop didn't catch. Truncated and oversized images are refused the same
  way, and a WebP/other format is converted to JPEG (Telegram doesn't take every
  format as a photo; the old code saved WebP bytes under a `.jpg` name).
- The requests for a Who's Who image wait at most 15 s each (they waited 30).

**Not changed, worth knowing:** board creation and downloads still run on the bot's
event loop, so the bot doesn't answer anybody while one waits (bounded now, and
gone for bundled images); `cleanup_temp_dir()` still deletes *every* temp file on
each run (`or True`), which `WhosWho` was already written to survive by getting its
image again - from the bundle now, without the network.

**On verification:** the real `WhosWho`, `get_generic_boards_for_guess_game` (with a
real `Game` row) and the script (as a subprocess) against a local HTTP server
that behaves like the ways a CDN can refuse: 403 to scripts, a stand-in for TLS
fingerprinting, a 200 web page, a dead link, WebP, a truncated image, an oversized
one, 429s and a timeout. The previous code fails or crashes in most of them
(`Image unavailable`, `PIL.UnidentifiedImageError`, `OSError: image file is
truncated`); the new code works or fails cleanly with the cause. The names the
script writes are the ones `WhosWho` reads (checked with the CDN refusing
everything), and all 678 real urls get unique, filesystem-safe names. **What I
could not verify:** a download from the real Fandom CDN, and curl_cffi's TLS
handshake against a real TLS server (locally it's plain HTTP, so the code path
is exercised but the handshake isn't). That's why the bundle is the
recommended fix: it doesn't depend on either.

## Messaging another bot was reported as an unhandled exception

Error-log report: `Unhandled exception in background task <unnamed>`, ending in
`BadRequest: Bots can't send messages to other bots (caused by
SendMessageRequest)`, raised from `send_notification_execute` - a notification
addressed to a player that is a bot.

`notification_service.py` already skips that case quietly: its `except
BadRequest` looks for `"bot_to_bot"` in the error text. But the real MTProto
error for it is `USER_IS_BOT` (Telethon's `UserIsBotError`), whose text -
"Bots can't send messages to other bots" - has no such marker. So
`translate_errors()` made it a plain `BadRequest`, the check didn't match, the
handler re-raised it and the background-task wrapper reported it.

**Fix:**
- `_errors.py` maps `UserIsBotError` to a `BadRequest` whose text is
  `BOT_TO_BOT_MESSAGE` (`error.py`): "Bots can't send messages to other bots
  (bot_to_bot)". It is still a `BadRequest` - that is what the existing handler
  is written for - with the marker it looks for, and it still says what
  happened. (It has to be matched before the generic `BadRequestError` branch,
  which `UserIsBotError` is a subclass of.)
- `runtime.py`'s `create_task()` wrapper treats the marker as an expected outcome
  too (info log, no report), for the other background tasks that message a
  player without a handler of their own (game DMs, ...).

**On verification:** the real `send_notification` -> `create_task` ->
`send_notification_execute` -> `full_message_send` -> `Bot.send_message` ->
`translate_errors` chain with a real Telethon `UserIsBotError`. The previous code
reports exactly the traceback from the log; the new code reports nothing, and a
genuine `BadRequest` is still reported. **What I could not verify:** a real
Telegram server (the error object is built the way Telethon builds it).

## Predictions: lost bets stayed pending, "wagers refunded" winners weren't paid, deleting a prediction didn't return the wagers

Three bounty bugs in `prediction_service.py`. The code involved is identical in
the PTB source, so they are old game-logic bugs, not migration regressions.

1. **A lost bet stayed in the pending bounty after the result was set** ("the
   player who bet on a losing option still has the bounty he used to bet as
   pending"). Placing a bet moves the wager from `bounty` to `pending_bounty`.
   `set_results` released it for winning bets and for refunded bets, but skipped
   a lost bet that isn't refunded - the normal case - so the wager stayed pending
   until the next bounty reset, which turns pending back into bounty (the loser
   got the lost wager back as free bounty). `set_results` now releases it; the
   player doesn't get it back.
2. **On a prediction with "wagers refunded" the winners weren't paid their
   winnings.** Every bet - winners' too - went through a win/loss step and then a
   refund step, and `add_or_remove_bounty` reloads the user's bounty from the
   database on every call, so the second call discarded the first: the winner was
   left with the capped refund only (3 000 staked on a 4 000 pool: 7 400 instead of
   11 000, less than the 10 000 he started with). Each bet now gets exactly one call
   - winners their winnings, losing bets the refund (capped, or in full when no
   option is correct) - and the result notification only says "(Your wager was
   refunded)" to players who have a losing bet.
3. **Deleting a prediction that had bets didn't return the wagers.** The delete
   confirmation promises "they will be refunded", but `delete_prediction` called
   `add_or_remove_bounty` on the bettors without saving them (and they aren't the
   user whose update is being handled, who is the one that gets saved), so the
   wagers stayed in their pending bounty until the next reset. They are saved now.
   A *finished* prediction still pays nothing back when it is deleted - its result
   was already paid out, and returning the wagers on top would give everybody,
   losers included, a free refund - which is now explicit instead of a side effect
   of the missing save.

**Not changed, worth knowing:** nothing is repaired for what already happened:
players whose lost wager is still pending (a bounty reset that happened since
returned it to them as bounty, so the amount can't be worked out from the
database alone), winners of "wagers refunded" predictions who were paid the refund
only, and bettors of predictions deleted before this fix.

**On verification:** the real `save_prediction_option_user`, `close_bets`,
`set_results` and `delete_prediction` against an in-memory database with the
project's real tables (only the Telegram edge - sending notifications and
refreshing the group messages - is replaced). Each problem was reproduced on the
previous code first (loser: bounty 9 000, pending 1 000; "wagers refunded" winner:
7 400 where the same bets without the refund pay 11 000; a deleted prediction's
bettors: pending still 1 000 / 2 000), then checked on the new code: a loser, a
loser with pending bounty from elsewhere, a player with a winning and a losing bet,
a player with two losing bets, nobody on the correct option, no correct option at
all, a withdrawn bet, the "wagers refunded" variants of all of those, deleting
open, closed and finished predictions, and a creator who bet on his own prediction
(the save at the end of his own update doesn't undo the refund).

## The bot leaving a chat it had already left was reported as "Error handling update"

Error-log report: `Error handling update: <src.tg_compat._message.Update object at
0x...>`, ending in `UserNotParticipantError: The target user is not a member of the
specified megagroup or channel (caused by LeaveChannelRequest)`, raised from
`manage_message.py`'s `await update.effective_chat.leave()` and shown as a `BadRequest`.

When an update comes from a chat the bot isn't meant to be in - a broadcast channel
(other than the `TG_REST_CHANNEL_ID` and `UPDATES_CHAT_ID` ones), or, with
`LIMIT_TO_AUTHORIZED_GROUPS`, a group that isn't authorized - `manage_after_db` makes
the bot leave it and stops handling the update. That code is identical in the PTB
source. Here Telegram answered that the bot was no longer a member, so there was nothing
left to leave, but the error went up to `manage()`, which reports every exception: a
leave that had already happened was reported as a failure. (Most likely a second update
from the same channel was still being handled after the first one had made the bot
leave, or the bot had been removed from it in the meantime - the report can't tell
which.)

**Fix:**
- `Chat.leave()` (`_types.py`) now treats "the bot isn't in that chat (any more)" as done:
  Telegram's `USER_NOT_PARTICIPANT` (not a member) and `CHANNEL_PRIVATE` (kicked/banned, or
  the chat went private) - the two answers that mean exactly that - are logged at info level
  and nothing is raised. `is_not_in_chat_error()` (`_errors.py`) recognises them from the
  Telethon error the translated `BadRequest` was raised from. Any other failure to leave
  (flood wait, timeout, 403, any other `BadRequest`, ...) is raised as before, so it is still
  reported. Both `leave()` calls in `manage_after_db` are followed by a `return`, so nothing
  else changes for those updates.

**Found while checking this - the compat `Update` couldn't describe itself:**
- The report starts with `<... Update object at 0x...>` where PTB prints the update as JSON:
  the compat `Update` had no `__repr__`, so error reports and `logging.error(update)` said
  nothing about the chat, user or message involved. It now prints `Update({...})` with the
  chat, the sender and the text (or the callback data / the inline query), and can't raise.
- It also had no `to_dict()`, which `bounty_service.add_or_remove_bounty` calls when it logs a
  player who doesn't have enough bounty, and when a pending bounty goes negative (it was clamped
  to 0 there until Nov 5, see Round 3, 9). Whenever the caller passed the update (gift, loan,
  Devil Fruit purchase, Doc Q, fights and plunders, wager games, Impel Down bail), that line raised
  `AttributeError: 'Update' object has no attribute 'to_dict'` instead of the "not enough bounty"
  answer, and the player got an error report instead of an answer. Rare - most of those flows check the
  balance first - but the wrong failure. `to_dict()` now exists on `Update` and its parts
  (`Message`, `CallbackQuery`, `InlineQuery`, `TelegramUser`, `Chat`), as in PTB: only the
  fields that are set, media only marked as present.

**On verification:** the real `manage()` with an update from a channel whose client raises
Telethon's `UserNotParticipantError(LeaveChannelRequest)` on `delete_dialog`: the previous
code reports exactly the traceback from the log, the new code reports nothing. Also
checked: a normal leave still leaves once, the updates chat is still never left, and flood
wait / timeout / 403 / an unrelated `BadRequest` / any other error while leaving all still
surface and are reported. The real `add_or_remove_bounty` against an in-memory database
with the project's real tables, with an update passed: not enough bounty, and a pending
bounty clamped to 0 (it isn't any more, see Round 3, 9) - `AttributeError` before, the "not enough
bounty" answer (`CommonChatException`) and a clean clamp then. **What I could not verify:** a real Telegram
server (the error object is built the way Telethon builds it), and why the bot was already
out of that channel.

## Global challenges: an expired challenge returned only half the wager, and it now lasts 24 hours, not 12

**How it works.** "Start as global" makes the challenger pay the wager at once
(`collect_game_wagers_and_set_in_progress`: bounty -> pending bounty) and puts the challenge
in the global list. If nobody accepts it, the cleanup job `end_inactive_games` (cron
`CRON_END_INACTIVE_GAMES`, every 5 minutes by default) ends it as a forced end once
`GAME_GLOBAL_INACTIVE_HOURS` hours have passed since the challenger started it (and it has been
idle for the usual 10 minutes). The default was 12 hours; it is now **24**. The setting is only
defined in `resources/Environment.py` and only read by `end_inactive_games`; an environment
variable of the same name overrides the default, so if `GAME_GLOBAL_INACTIVE_HOURS` is set
where the bot is deployed, change it there too (or delete it).

**The bug.** `end_game` assumed `game.wager` is a pot of two stakes - it is, once an opponent
has joined, because `collect_game_wagers_and_set_in_progress` doubles it - and so returned and
released `wager / 2` per player. An unaccepted global challenge has no opponent, so its
`wager` is only the challenger's own stake and half of it was returned: with a 4 000 wager
the challenger went from 10 000 to bounty 8 000 / pending 2 000, and the other half sat in
the pending bounty until the next bounty reset moved pending back into bounty. The code is
identical in the PTB source, so this is old game logic, not a migration regression.

**Fix:** `end_game` now works out what each player put in from the refreshed row, after the
atomic claim: half the pot when there is an opponent (exactly as before), the whole wager
when there isn't one. This also fixes a rare race found while testing: the cleanup job picks a
batch of games and ends them one at a time, so a challenge accepted in between used to be
handled with the stale, un-doubled wager and each player got half of what they had paid.

**Not changed, worth knowing:** nothing is repaired for challenges that already expired. The
other half of those wagers is still in the challengers' pending bounty; the next bounty reset
returns it, or `/rpending` returns one player's pending bounty right away (all of it - also
what is held by an open game or a prediction bet, so only use it on a player who has none).

**On verification:** the real `collect_game_wagers_and_set_in_progress` (a challenge opened and
accepted exactly as the two screens do it), `end_inactive_games` and `end_game`, against an
in-memory database with the project's real tables, moving the dates stored on the game back
to let time pass. Previous code: a 4 000 challenge came back as 8 000 / 2 000 (every wager
tried, odd ones too, and every game type); new code: 10 000 / 0, a player's pending bounty
from elsewhere is left alone, running the cleanup twice doesn't refund twice, a challenge
10 minutes under the limit is still open and 10 minutes over it is ended. The payouts of
games that do have an opponent - won, lost, drawn, and accepted-then-expired - were compared
to the previous code for several wagers and are identical. **What I could not verify:** the
real clock and Telegram (the dates were moved in the database).

## Crews are disbanded when the Captain misses 4 global leaderboards in a row - it had been switched off

**The rule.** A Crew is disbanded when its Captain was in none of the latest 4 global
leaderboards. The Captain gets a warning after missing the 3rd one in a row ("You have not
appeared in the last 3 global leaderboards. If you do not appear in the next leaderboard, your
Crew will be disbanded.", linking the latest global leaderboard, in English and Persian), so
there is one leaderboard in between to do something about it. Being in one leaderboard starts
the count over. "Appearing" is the same measure the Devil Fruit revocation uses: a row of the
Captain in the global leaderboard (the one without a group). The 4 is the new setting
`CREW_MAINTAIN_MIN_LATEST_LEADERBOARD_APPEARANCE` (default 4; the warning is always one
less).

**When it runs.** `manage_inactive_crews` (crew_service.py) runs after every weekly global
leaderboard: first it disbands, then it warns, so a Captain who has just lost the Crew is not
warned about it. The leaderboard job (`send_leaderboard`) starts it after the leaderboard is
created. On the leaderboard that resets the bounties, `reset_bounty` starts it at its end
instead (as it already did for the old disbanding): `reset_bounty` sets `can_create_crew` back
to true for everybody, and the Captain of a Crew disbanded now must not get that back - as
with any disbanding, he can't create a new Crew until the next reset.

**What it does to a Crew.** `disband_crew` (unchanged): every member is taken out of the Crew,
the Crew is marked inactive and everybody, the Captain included, gets "Your Crew has been
disbanded". A Crew in a Davy Back Fight or serving its penalty can't be disbanded
(`disband_crew` refuses): it is skipped and looked at again at the next leaderboard, and its
Captain keeps getting the warning until then. One Crew failing for another reason doesn't stop
the others: they are disbanded and warned first, then the first failure is raised so it
reaches `ERROR_LOG_CHAT_ID`.

**Who is never disbanded.** Admins, users exempt from the global leaderboard requirements,
active Warlords and active Legendary Pirates (the same exemptions as the Devil Fruit
revocation); first mates and conscripts are not Captains, so they don't count. A Captain who
created the Crew, or was promoted to Captain, after the oldest of the leaderboards being looked
at only counts the leaderboards since then: a new Crew isn't disbanded in its first week (the
date is the later of the Captain's `crew_join_date` and `crew_promotion_date`; a Captain with
neither recorded is treated as an old one). Nothing is disbanded while there are fewer than 4
global leaderboards, or when any of the 4 has nobody in it (such a leaderboard did not
complete, and everybody would have "missed" it).

**Why it was off.** `get_inactive_captains()` was a bare `return []` under the FIXME "To
encourage more Crews, do not currently disband any Crews", with the real query commented out
below it (the PTB source is the same). So nothing was ever warned or disbanded. That
function now takes the number of leaderboards and implements the rule above. The
activity-based version I delivered earlier in this round (Captains who hadn't used the bot
during the bounty season) is gone completely, including the optional argument it had added to
`get_previous_bounty_reset_time`, which is back to what it was.

**Check this before deploying: who appears in the global leaderboard.** Only about 20
ordinary players do: the Pirate King (at most 1), the Emperors (4) and First Mates (4) of the
New World, 11 Supernovas of Paradise, plus the active Warlords and Legendary Pirates. Every
Captain outside that list never appears, so with this rule most Captains will be warned
and then lose their Crew after 4 leaderboards - it is the same rule as the Devil Fruit
revocation, but it affects far more people. If that is not the intent, raise
`CREW_MAINTAIN_MIN_LATEST_LEADERBOARD_APPEARANCE` (an environment setting, read when the bot
starts), or say what else should count as appearing.

**The warning on startup was temporary and is now removed.** The leaderboard job only warns a
Captain right after the leaderboard in which he missed the 3rd one, so the Captains who were
already there when disbanding went live would have lost the Crew without any notice. For that,
every start of the bot sent the warning to the Captains who were in none of the latest 3 global
leaderboards (`send_crew_disband_startup_warning`, started by `post_init` in `main.py`). At your
word that it was done, it is gone: the function, its import and call in `main.py`, and the
`CREW_DISBAND_STARTUP_WARNING` setting. Starting the bot warns nobody now. The warning that the
weekly leaderboard job sends after the 3rd missed leaderboard is unchanged. If
`CREW_DISBAND_STARTUP_WARNING` is still set where the bot runs, it is ignored and can be
deleted.

**On verification:** the real `get_inactive_captains`, `disband_inactive_crews`,
`warn_inactive_captains`, `manage_inactive_crews`, `disband_crew`, `send_leaderboard`,
`reset_bounty` and `main.post_init`, and the real notification classes in English and Persian,
against an in-memory database with the project's real tables (SQLite, with MySQL's `IF()` added
for one raw query `reset_bounty` runs); only the Telegram send was replaced, and the clock where
the leaderboard job reads it. 100 checks, in 9 server time zones: who is returned for every N from 1 to 7 over the same leaderboards; fewer
leaderboards than N; admin / exempt / Warlord / Legendary Pirate (active and expired); first
mates and conscripts; new and newly promoted Captains; an empty leaderboard; the order of the
leaderboards across the year (2026 has a week 53); group leaderboards not counting; week by
week from the 3rd miss to the disbanding (the warning on the 3rd, the disbanding and the
disband notifications on the 4th, the count starting over after an appearance); Crews in a
Davy Back Fight or penalty skipped without stopping the others; one Crew failing without
blocking the others or the warnings; the setting changed to 1, 2 and 6; the startup warning
being gone (function, setting and every mention) and starting the bot, with Captains who
missed 3 and 5 leaderboards in the database, warning nobody while the weekly warning still
works; and the weekly job at Oct 18, Oct 25 (the real bounty reset
runs, then the Crew management, and the disbanded Captain can't create a Crew while everybody
else can), Nov 1 and Nov 8. Before this change `get_inactive_captains()` returned `[]`, and a
Captain who missed 6 leaderboards was neither warned nor disbanded. **What I could not verify:**
Telegram, the real clock, MySQL (the tests ran on SQLite), and your data - how many Captains
this will affect.

## Bounty reset: the leaderboard on the 1st of a month reset the bounties a second time

**What was happening.** The weekly leaderboard job decides whether it is a bounty reset with
`should_reset_bounty(now)`. Bounties are meant to reset only on the last leaderboard of every
even month (Oct 25, 2026); the next leaderboard (Nov 1) is the first of the new season. The
check flagged that one too, so `reset_bounty` - bounties halved (capped), open games ended,
bets removed, locations reset - would have run a second time, a week later. The code is the
same in the PTB source, so the same applied to Mar 1, 2026, a week after the Feb 22 reset.
Two separate causes:
- The job runs at Sunday 00:00 in the bot's time zone (`TZ`, Asia/Kolkata by default -
  `main.py` sets it) but passes `now` in UTC, and the month was read from that UTC time. The
  Nov 1 leaderboard, 00:00 IST, is Oct 31 18:30 in UTC: October, an even month, with the next
  leaderboard in November - "the last leaderboard of October".
- An extra rule - "or today is the first, and the month before was even" - flagged any
  leaderboard on the 1st of an odd month: Nov 1 on a server in UTC. With the mismatch above it
  also fired on the 2nd, which is still the 1st in UTC: May 2 2027, Jan 2 2028 and Jul 2 2028
  would each have reset the bounties a second time as well.

**Fix:** `should_reset_bounty` compares the months in the time zone the leaderboard is scheduled
in (that of the next run) and the extra rule is gone: the bounties reset on the last
leaderboard of Feb / Apr / Jun / Aug / Oct / Dec, by the date in the bot's time zone, and
on no other. Oct 25 and every other real reset are unchanged; the only leaderboards that
change are the extra ones above (Mar 1 and Nov 1, 2026; May 2, 2027; Jan 2 and Jul 2, 2028).
Everything that asks the same function follows: the "next bounty reset" countdown and the Devil
Fruit cooldown that ends at it - after Oct 25 the next reset is now Dec 27, where it used to
say Nov 1.

**Not changed, worth knowing:** nothing is repaired for resets that already ran, and
`reset_bounty` itself still has no guard against running twice in a row - the calendar is what
prevents it.

**On verification:** the real `should_reset_bounty`, `get_next_bounty_reset_time`,
`get_previous_bounty_reset_time` and `send_leaderboard` (Telegram sending replaced, the clock
moved), at the real run time of each of the 157 Sunday leaderboards from Jan 2026 to Dec
2028, against an independent calendar (the last Sunday, by local date, of an even month), in 9
server time zones (UTC, Asia/Kolkata, Asia/Kathmandu, Rome, Auckland, Kiritimati, Los
Angeles, Honolulu, São Paulo). Previous code (run in IST and UTC): `send_leaderboard` calls
`reset_bounty` on Nov 1 and on Mar 1, and the check flags the Sundays listed above. New code:
it matches the calendar on every leaderboard in every zone, Oct 25 resets and Nov 1 doesn't,
and the next reset after Oct 25 is Dec 27. **What I could not verify:** the real clock and Telegram; other time zones
were simulated by changing the process's `TZ`.

## New: the bot can run on PostgreSQL (e.g. Supabase) instead of MySQL / TiDB

**Why.** TiDB Starter stops working when its monthly request units run out. The bot's data is
small (the database measured 5.2 MB) and the server is in US East (Virginia), so what is needed
is a free database in that region that doesn't have a request-unit meter: PostgreSQL on
Supabase's free plan, created in the region "East US (North Virginia)" (`us-east-1`). A NoSQL
database would not suit the bot better: it is built on relational queries (joins, sums, ranks,
76 foreign keys over 41 tables) and moving to NoSQL means rewriting about 57 files. PostgreSQL
needed the small changes listed below.

**Nothing changes until you switch.** `DB_TYPE` defaults to `mysql`, and the MySQL / TiDB path
behaves as before (the old and the new code were run on the same data on MariaDB and give the
same results). The bot talks to PostgreSQL only when `DB_TYPE=postgres`.

**New settings** (`resources/Environment.py`):
- `DB_TYPE` - `mysql` (default: MySQL, MariaDB, TiDB) or `postgres` (PostgreSQL, Supabase).
- `DB_SSL_MODE` - only used with `postgres`; default `require` (encrypted connection).
- `DB_NAME`, `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD` - the same variables as before, with
  the values of whichever database `DB_TYPE` points to.

**Setting up Supabase** (free plan):
1. Create a project at supabase.com. For the region choose **East US (North Virginia)** from the
   list of specific regions, not the automatic ("smart") choice, which can pick another one.
   Choose a database password and keep it: it is the `DB_PASSWORD`.
2. In the project click **Connect** and copy the **Session pooler** connection string. Don't use
   "Direct connection": it only works over IPv6 (unless you buy the IPv4 add-on) and many hosts
   have no IPv6. The Session pooler works over IPv4 on port 5432. The string looks like
   `postgresql://postgres.<project-ref>:<password>@<host>:5432/postgres`.
3. From it: `DB_HOST` = `<host>`, `DB_PORT` = `5432`, `DB_USER` = `postgres.<project-ref>` (with
   the project reference, not just `postgres`), `DB_PASSWORD` = the password, `DB_NAME` =
   `postgres`, and `DB_TYPE` = `postgres`. Leave `DB_SSL_MODE` alone.

**Moving the existing data** with `scripts/copy_mysql_to_postgres.py`, once:
1. On a computer with Python 3.11, in the project folder: `pip install -r requirements.txt`.
2. Make a file, e.g. `.env.postgres`, with `DB_TYPE` and the `DB_*` variables of the **new**
   database (step 3 above) and, for the **old** database, `SRC_DB_HOST`, `SRC_DB_PORT`,
   `SRC_DB_USER`, `SRC_DB_PASSWORD`, `SRC_DB_NAME` (today's `DB_*` values of TiDB). The script
   loads the bot's code, which refuses to start without `BOT_TOKEN`, `BOT_ID`, `BOT_USERNAME`,
   `API_ID` and `API_HASH`: put them in the file too (the script doesn't connect to Telegram, so
   placeholders are fine).
3. Stop the bot: what it writes to the old database after the copy would be lost.
4. Run `python scripts/copy_mysql_to_postgres.py --env-file .env.postgres` and type `copy`.
5. When it prints `Done: ... rows in 41 tables copied and checked`, set `DB_TYPE=postgres` and the
   new `DB_*` values wherever the bot runs (Render's environment variables) and start the bot.

What the script does: it only reads the old database; creates the tables in the new one the way
the bot does; copies every row with its id; sets the id counters so new rows continue after the
copied ones; then checks every table (row count and the sum of every number column) against the
old one. All of it is one transaction: if anything is wrong nothing is written to the new
database, and the message says what to do. PostgreSQL can't store the NUL character in a text, so
it is removed if one exists (the script says how many). It refuses to run when the new database
already has rows; `--wipe-target` empties the bot's tables there first to copy again. (Real data
turned out to hold things that generated rows don't: see "Copying from TiDB stopped on a
`0000-00-00` date" further down, for what the script does about them now.)
**Going back** is `DB_TYPE=mysql` and the old `DB_*` values: the old database is untouched, as it
was when the bot was stopped (what happened on PostgreSQL after that is not in it).

**Supabase free plan: what to know.**
- 500 MB database (the bot's is about 5 MB) and 5 GB of traffic a month.
- A project with too little database activity for a week is paused. A bot that queries it all
  day doesn't qualify; if it ever happens, press Resume in the dashboard (data is kept).
- **There are no automatic backups on the free plan.** Export the database from time to time,
  e.g. with `pg_dump` and the Session pooler connection string (needs the PostgreSQL client
  tools; I did not test this one). Keeping the old TiDB cluster for a while is a backup of the
  data as it was on the day of the switch.
- Text comparisons with `=` / `LIKE` are case-sensitive on both TiDB's default collation and
  PostgreSQL, so searches behave the same. Sorting a text column (names with capital letters or
  accents) can come out in a slightly different order on PostgreSQL.

**What changed in the code** (everything else is untouched):
- `resources/Database.py` picks MySQL or PostgreSQL from `DB_TYPE` (anything else raises a clear
  error naming the accepted values). The PostgreSQL connection has a 10 second connect timeout
  and TCP keepalives so that a silently dropped connection is noticed in about a minute, and
  it reconnects by itself when the server closes the connection (peewee only recognizes MySQL's
  messages for that, so the PostgreSQL ones were added). `requirements.txt` gets
  `psycopg2-binary`; `resources/Environment.py` gets the two settings.
- **Dividing by two.** The bounty reset halves bounties (`User.bounty / 2`, 3 places in
  `bounty_service.py`) and `Crew.reset_level` halves levels. MySQL divides with decimals and
  rounds when it saves (5 / 2 gives 3); PostgreSQL divides whole numbers and rounds down (5 / 2
  gives 2), so every reset would have left people a little lower than on MySQL. The divisor is
  now `DIVIDE_BY_TWO` (`SQL("2.0")`, in `BaseModel.py`), which gives the same results on both.
  Writing `2.0` as a number doesn't work: peewee turns it into the integer 2 for an integer
  column, which is why it is written as SQL.
- `Crew.set_is_full_for_all_crews` was a hand-written MySQL query (`IF(...)`, and the table name
  `user` without quotes, a reserved word on PostgreSQL). It is now a normal peewee update.
- `ensure_legendary_pirate_schema` (`LegendaryPirate.py`) wrote MySQL column types (`DATETIME`,
  `TINYINT`) in its `ALTER TABLE`; it now writes the types of the database in use.
- 10 startup migrations (6 in `User.py`, one each in `Group.py`, `Game.py`, `BountyLoan.py`,
  `GroupChatAutoDelete.py`) used `MySQLMigrator` directly. On PostgreSQL its add-column and
  drop-not-null steps fail (they use MySQL's `DESCRIBE`) and the `try/except: pass` around them
  would have hidden it, so a column added by a future update would never be created. They use
  `SchemaMigrator.from_database(...)`, which gives the right migrator for the database in use.
  (Creating an index worked on both.)
- `scripts/copy_mysql_to_postgres.py` is new, as described above.

**On verification.** On a real PostgreSQL 16.2 and a real MariaDB 10.11 (the sandbox has no
TiDB, so MariaDB stands in for MySQL), through the bot's own `Database.py`:
- The 6 test suites that touch the real tables: 233 of 233 checks pass on each. All the older
  suites (525 checks, on SQLite) still pass.
- A smoke test filled all 41 tables with generated rows in every column (unicode, NULLs, big
  numbers, self links), then called every plain method of every model on several rows and the
  query-heavy service functions: 562 query calls, 0 SQL errors on PostgreSQL. As a control, the
  old hand-written query of `set_is_full_for_all_crews` is flagged by the same harness.
- Results of the halving, rounding and the rest of the changed expressions are identical on
  PostgreSQL and MariaDB.
- Copy script: 32 checks (from a SQLite copy of the tables, with generated data in every column
  of every table), then the actual command, MariaDB to PostgreSQL: 1,230 rows in 41 tables came
  across identical, row by row; the id counters continue after the last row; answering `no`
  writes nothing; a second run is refused; `--wipe-target` copies again.

**What I could not verify:** Supabase itself and TiDB (no access from here), Telegram, your real
data (the tests used generated rows), and the speed of the bot against Supabase from your host.
The code paths that need a live Telegram chat were not run on PostgreSQL; the database calls
they make were, through the models and services they use.

## Crew settings: four of the five ✅/❌ buttons showed the opposite of the setting; the emoji now comes after the text

**What was happening.** On the Crew settings screen, "Allow search", "Allow join", "Auto-accept
join" and "Allow Davy Back Fight request" showed ✅ when the setting was disabled and ❌ when it
was enabled (a Crew with the default settings, the first four on, showed four ❌). Only
"Auto-accept Davy Back Fight request" showed the real value. The "Current setting: ..." lines of
the message were right, so the screen contradicted itself. `screen_crew_modify.py` built the
emoji of those four with `get_enabled_emoji(not crew.<setting>)`; the `not` is in the PTB source
too (the same lines), so it is not a Telethon-specific bug.

**Fix:** the `not` is gone, so every button shows the value its setting has now, and pressing it
shows the new value. The emoji of the five buttons also comes after the text now ("Allow search
✅"), in English and in Persian (`PVT_KEY_CREW_EDIT_*` in `phrases_en.py` and `phrases_fa.py`, with
the `{}` moved to the end). The colors of the buttons are not affected: they are chosen from the
words of the button without the emoji, and these five have no color. **Not changed:** the
"Current setting: ✅ Enabled / ❌ Disabled" lines of the message, because that emoji belongs to the
"Enabled" / "Disabled" phrases that other screens share.

**On verification:** the real `screen_crew_modify.manage` on an in-memory SQLite database with the
project's real tables and real Crew / User rows, for all 32 combinations of the five settings in
English and in Persian (160 buttons each). Each button ends with the emoji of the stored value and
doesn't start with one; the "Current setting" lines show the stored values; pressing each of the
five buttons, from enabled and from disabled, changes only that setting and only that button; a
plain member sees the same buttons but gets the "only the Captain or First Mate" warning when
pressing one, and a First Mate can change a setting. On the previous code 26 of the test's 93
checks fail, as reported; now all 93 pass. **What I could not verify:** how Telegram draws it on
your phone, mainly the Persian text (right to left) with the emoji at the end.

## Commands can no longer be used in reply to a bot, an anonymous admin or a channel (the prediction commands still can)

**What was happening.** In a group, `/gift`, `/fight`, `/steal`, `/challenge`, `/status` and the
other commands that act on the person you reply to worked when the message they were sent in reply
to had been written by a bot, by an anonymous admin (an admin posting as the group) or by a channel
(a channel's post shown in the group's discussion). The bot treated that author as a player and
even saved a database row for it. `validate()` already had a "Cannot be in reply to a Bot" check,
but it could not fire: it only refused when no target user had been found (`target_user is None`),
and by then a row had always been created for the bot; for an anonymous admin or a channel there is
no sender user at all (`from_user` is `None`, the author is `sender_chat`), so the check ran into an
`AttributeError` that it swallowed, and the command went through. The same lines are in the PTB
source, so this is not a Telethon-specific bug.

**New rule (group chats only).** When the replied message was written by

- **a bot** (this bot included), the command is refused with "This command can't be used in reply
  to a bot" (Persian: "این دستور را نمی‌توان در پاسخ به یک ربات استفاده کرد");
- **an anonymous admin, a channel, or an author Telegram doesn't name**, the command is refused
  with "This command can't be used in reply to an anonymous admin or a channel" (Persian: "این
  دستور را نمی‌توان در پاسخ به یک ادمین ناشناس یا یک کانال استفاده کرد").

The refusal is a normal message of the bot, in the language of the group, with the usual **Delete**
button: when the person who sent the command taps it, the refusal and their command are both
deleted (somebody else's tap deletes nothing). The command stops there, before any handler runs,
and no database row is saved for the bot / anonymous admin / channel any more (`manage_after_db`
skips the target lookup for them). The two texts are in `resources/phrases_en.py` and
`phrases_fa.py` (`COMMAND_IN_REPLY_TO_BOT_ERROR`, which already existed, and the new
`COMMAND_IN_REPLY_TO_ANONYMOUS_ERROR`), so they are easy to reword.

**Which commands.** Refused: `/status`, `/fight`, `/challenge`, `/join`, `/invite`, `/speak`,
`/gift`, `/loan`, `/dfsell`, `/steal` and the owner commands `/add`, `/take`, `/rpending`,
`/rpendingall` - everything that treats the author of the replied message as the target. **Still
allowed in reply to a bot**, as asked: the prediction commands `/bet`, `/bremove` and `/bstatus`
(they are used in reply to the bot's own prediction message). Also left alone, because they ignore
the replied message altogether: `/docq`, `/newworld`, `/paradise`, `/silence`, `/silenceend`,
`/settings` and `/reward`. These are the commands with `allow_reply_to_bot=True` in
`src/model/enums/Command.py` (the flag already existed and was only set for the two private
broadcast commands and the predictions; its comment now says exactly what it does). Whether a
command is refused is a one-word change per command there.

**Not affected:** private chats (replying to the bot's own messages is how its screens work there),
button presses (they aren't replies, so a Delete / Back / confirm button on a bot message works as
before), and commands sent *by* an anonymous admin (they were not touched by that change; the entry
"Anonymous admins can no longer use the bot" further down is what happens to them now). Rows of
bots that earlier versions saved in the `user` table stay where they are; nothing uses them now.

**On verification:** the real `manage_after_db()` / `validate()` with real compat `Update` /
`Message` / `Chat` objects and the project's real tables and message-sending code, only the network
calls, the spam check, the admin lookup and the command handlers replaced (the test records whether
a command reached its handler). 760 checks: all 14 refused commands, in reply to another bot, to
this bot, to an anonymous admin (with and without a signature), to a channel post and to a message
with no author, in English and in Persian (text, Delete button, nothing reached the handler, no row
saved for the bot); the three prediction commands and the seven commands that ignore the reply
still reach their handlers; replies to normal users and commands that aren't replies are unchanged;
private chats unchanged; every group command is checked by its flag so a command added later can't
slip through unnoticed; the Delete button, tapped by the sender and by somebody else. All pass on
in-memory SQLite, on a real PostgreSQL 16 server and on a real MariaDB 10.11 server in strict mode.
The same scenarios against the previous code: 72 of the 84 refused-command scenarios (14 commands
by 6 authors) reached the handler; the other 12 (`/join` and `/invite`) were already stopped by
their own Crew rules. **What I could not verify:** a real Telegram group (for instance how a given
client shows the author of an anonymous admin's or a channel's message: the rule goes by what
Telegram puts in the update, `sender_chat` or no sender user).

## PostgreSQL: a brand-new user could not be saved (`user.private_screen_list` was NOT NULL)

**What was happening.** On a fresh PostgreSQL database (the support added in "New: the bot can run
on PostgreSQL" above), the first message of somebody the bot had never seen failed while saving that
person with `null value in column "private_screen_list" of relation "user" violates not-null
constraint`. The column was declared `NOT NULL` with no default, and a new user is saved without a
value for it. MySQL without strict mode quietly stores an empty string in that situation, so
nothing ever showed on MySQL / TiDB; PostgreSQL refuses. In a chat the error is caught, logged and
reported ("Error handling update") by the handler that calls `manage_after_db`, so on PostgreSQL
every person new to the bot would have got no answer, while players copied over by the copy script
(who already have a row) would have been fine. Found while testing the rule above, when the bot's
own user row could not be created in a private chat.

**Fix** (`src/model/User.py`): `private_screen_list` is now nullable. An empty list was already
`None` or `""` everywhere it is read, so nothing else changes. A PostgreSQL database that was
already created with the old definition (for instance the one the copy script filled before this
version) is repaired at startup: `User.py` drops the NOT NULL when, and only when, the database is
PostgreSQL and the column is still NOT NULL, so it does nothing on the following starts. MySQL /
TiDB are not touched (their column stays as it is and a new user is saved exactly as before). A
static scan of every place that creates a row was thought to have found no other NOT NULL column
left without a value; it had missed some (`/reward`, taxed winnings, the weekly leaderboard), see
"PostgreSQL: some commands and buttons did nothing" below.

**On verification:** on a real PostgreSQL 16 server, a new user could not be saved before and is
saved now, on a fresh schema; with the column put back to NOT NULL to imitate an old database, the
startup repairs it and the second startup does nothing; on a real MariaDB 10.11 server in strict
mode a new user is saved; and the copy script, run for real from a MariaDB whose column is still
NOT NULL to the new PostgreSQL schema, copied 1,230 rows in 41 tables with 0 differences, as before.
**What I could not verify:** Supabase itself (no access from here), so the first start of the bot
against it is worth watching in the logs.

## Copying from TiDB stopped on a `0000-00-00` date: the copy script now handles MySQL's "empty" dates, and lists every other row it can't copy in one go

**What was happening.** The first run of `scripts/copy_mysql_to_postgres.py --wipe-target` on the
real data (TiDB to Supabase) copied 13 tables (crew, user, group, group_chat, bounty_gift,
bounty_loan, crew_ability, crew_chest_spending_record, crew_join_request,
crew_member_chest_contribution, daily_reward, davy_back_fight, davy_back_fight_participant: about
20,000 rows) and then stopped on the next one, `devil_fruit`, with `date/time field value out of
range: "0000-00-00 00:00:00"`. MySQL and TiDB can hold an "empty" date, `0000-00-00 00:00:00`,
which is not a day of the calendar; PostgreSQL has no such date and refuses it. The bot's MySQL
driver (`pymysql`) hands such a value over as a piece of text instead of a date, and the script
passed it on as it was. The generated rows the script had been tested with had no such value; real
data does. Nothing was written to Supabase by that run: the script copies in one transaction, so the
13 tables it had already copied were rolled back with the rest (this was tested on a real
PostgreSQL; your Supabase could not be looked at from here), and the old database is only ever read.

**What the script does now**, on top of what it did before:
- **Empty dates** (`0000-00-00 00:00:00`, or a date with month or day `00` such as `2020-00-10`),
  in any date column of any table: where the column can be empty they become NULL; where it can't
  (like `devil_fruit.date`, which no code of the bot reads) they become `1970-01-01 00:00:00`. That
  is older than any real date, as the empty date was, so "is it before ..." comparisons and sorting
  by date keep their answer. A text that is not a date at all gets the same treatment. The old
  database is not changed.
- **Links to a row that doesn't exist.** TiDB doesn't enforce foreign keys unless it is asked to,
  so the old data can hold, for example, a row of a crew that was deleted. A link that can be
  empty (like `user.crew_id`) is cleared (NULL). A link that can't be empty means the row can't be
  copied: the script stops and lists every such row by table and column (the ids of the rows, the
  table they point to and the id that doesn't exist), counts the rows that only belong to those
  ones, and writes nothing. `--drop-orphans` leaves them out instead (they stay in the old database
  and the summary lists them). Without that option nothing is ever left out silently.
- **Any other row PostgreSQL refuses** (a text longer than its column, a number too big for its
  column, ...): when a batch of rows is refused the script splits it in halves again and again
  until it has found the rows, then stops with one report: table, the ids (up to 100 rows per table,
  the others are counted) and the reason PostgreSQL gave. Fix them in the old database and run it
  again; `--drop-orphans` does not apply to these.
- **A summary at the end** of a successful copy lists every change (per table and column) and every
  row left out. The line of a table that was concerned says "values changed, see below".

**Unchanged:** one transaction (a stop at any point leaves the new database as it was), the old
database only read, every table checked before the commit against what was inserted (number of
rows and the total of every number column). To run it again: the same command as before, with
`--wipe-target`.

**On verification** (a real MariaDB 10.11 to a real PostgreSQL 16, through the bot's own
`Database.py`; there is no TiDB in the sandbox):
- The error of the report was reproduced first, with the same message, from a `devil_fruit` row
  holding a zero date; with the new script the copy works (1,230 rows in 41 tables).
- Four empty or partly empty dates planted in each of the 96 date columns of the 41 tables (NOT
  NULL and nullable ones): every table of the new database equals a result computed separately from
  the script, row by row and column by column, and the number reported for every column is exact.
  The same when the driver returns None instead of text (what `mysqlclient` does).
- Rows that point to rows that don't exist (a crew, two predictions and a devil fruit deleted with
  foreign key checks off, plus rows that belong to rows that then can't be copied): the result
  equals a separate computation that repeats until nothing changes; without the option the copy stops
  with the full list and the new database is left exactly as it was.
- Rows PostgreSQL refuses (names too long, a 64-bit number in a 32-bit column): one report with all
  of them and nothing written; the limit of the search works.
- A bigger database (6,000 users, 12,000 daily rewards, zero dates and refused rows among them):
  19,170 rows in about 4 seconds on the same machine (against Supabase it takes longer: the first
  real run copied about 20,000 rows in less than two minutes).
- 70 checks of the new real-database tests and the 32 of the earlier copy-script tests pass. The
  command itself was run three ways: with zero dates (1,230 rows, exit code 0), with rows that
  point to missing rows and no option (stops, exit code 1, the new database untouched), and with
  `--drop-orphans` (1,214 rows; the 13 rows that were left out are listed).

**What I could not verify:** your real data, TiDB and Supabase (no access from here). The real data
may hold other kinds of problem than the ones above; the script now reports all that PostgreSQL
refuses at once instead of one per run, so the next run shows what is left.

## PostgreSQL: some commands and buttons did nothing (`/reward`, Loan, ...): MySQL had been quietly fixing what PostgreSQL refuses, and the errors never reached the error chat

**What was happening.** After the switch to PostgreSQL (Supabase), `/start` worked but `/reward` got
no answer, the Loan button did nothing, and so did a number of other commands and buttons, while the
rest kept working, and nothing showed up in the error chat. Two separate things were behind it.

*Why they failed.* The connection peewee opens to MySQL / TiDB is not in strict mode (it only sets
`sql_mode` to `PIPES_AS_CONCAT`), so MySQL has always "fixed" a value it can't store instead of
refusing it: it puts `''` or `0` in a NOT NULL column that an INSERT leaves out, cuts a text that is
too long, clips a number that is too big, turns a text saved in a number column into 0, sorts an
empty value (NULL) as the smallest one and accepts a `LIMIT` of any size. The bot came to depend on
every one of these, and PostgreSQL refuses or does differently on each, so the command or button
that did one of them stopped half-way (an error inside a command is caught and logged, so the person
just gets no answer). What I found, each one reproduced on a real PostgreSQL 16 with the bot's data
copied into it:

- **Every list screen** (Devil Fruit, Predictions, Loan, Crew > Members, Crew > Davy Back Fight,
  Crew > Search and the ten lists under Logs: bounty gifts, challenges, Doc Q, fights, global
  leaderboard ranks, Legendary Pirates, New World pirates, plunders, tax breakdown, Warlords): "no
  limit" was `constants.MAX_LIMIT = 18446744073709551610`, sent as `LIMIT 18446744073709551610`. The
  biggest number PostgreSQL takes there is 9223372036854775807: `bigint out of range`.
- **NOT NULL columns left out when the row is created**: `DailyReward.limitation` (this is
  **`/reward`**: `null value in column "limitation" of relation "daily_reward" violates not-null
  constraint`), `IncomeTaxEvent.contribution_list` (every winning that is taxed) and
  `Leaderboard.message_id` (the weekly leaderboard, which is saved first and gets the id of its
  message after it is sent). The entry above about `user.private_screen_list` says a scan of every
  place that creates a row found no other NOT NULL column left without a value; that was wrong, the
  scan missed columns that are filled in later or only under a condition.
- **Activating a crew ability** (the "Yes" of every ability, and the random one):
  `CrewAbility.acquired_method` is a number column but was given the texts `"chosen"` / `"random"`.
  MySQL stored 0 for them; PostgreSQL: `invalid input syntax for type smallint: "chosen"`.
- **"Highest first" over a column that can be empty**: the biggest game / fight / plunder / Doc Q won
  or lost, the longest plunder sentence, and the choice of plunder opponents. MySQL sorts NULL as the
  smallest value, PostgreSQL as the biggest, so on PostgreSQL a row *without* an amount came first.
  No error, just the wrong row.
- **Texts too long for their column** (the text of an error saved in `SystemUpdateUser.error` or
  `GroupChat.last_error_message`, an epithet, ...): `value too long for type character varying(255)`.
- **Whole numbers outside the range of their column**, e.g. a 25 digit "Required bounty" typed for a
  crew: `bigint out of range`.

*Why nothing showed.* The handler at the end of `manage_after_db` catches nearly every error of a
command or a button, writes it to the bot's log and carries on (the PTB bot does the same). Only an
error that got past it reached `report_error()` and `ERROR_LOG_CHAT_ID`. The entry "New feature: all
errors now forward to ERROR_LOG_CHAT_ID" says the handler in `manage()` catches "essentially all
command/message-processing errors"; that was wrong for commands and buttons, because this inner
handler catches them first, so none of them was ever forwarded.

**Fix.** No schema change: there is nothing to run on the database.
- `constants.py`: `MAX_LIMIT` is `1_000_000_000`: more rows than the bot will ever have, and a number
  every database takes.
- `src/model/BaseModel.py`: `BaseModel.save()` gives PostgreSQL the forgiving behaviour MySQL had
  (on both databases; on MySQL it stores what MySQL would have stored itself, so nothing changes
  there). A new row gets `''` for a NOT NULL text column, `0` for a NOT NULL number and `False` for
  a NOT NULL yes/no column it has no value for (not keys, which MySQL can't fill in either, and not
  dates, because MySQL's "zero date" can't be stored in PostgreSQL). A text longer than its column is
  cut to it, and a whole number outside the range of its column is set to the nearest end of the
  range; both are logged as a warning, so they can be found. This covers rows saved with `save()`,
  which is what the typed inputs and the commands use; `Model.update(...)` and raw SQL don't go
  through it (none of them failed in the tests below).
- `src/model/enums/crew/CrewAbilityAcquiredMethod.py`: the values are the numbers 1 (chosen) and 2
  (random). Nothing reads the value back; rows already in the database keep their 0.
- NULL ordering: `Game.py`, `Fight.py`, `Plunder.py` and `DocQGame.py` sort with
  `.desc(nulls="last")` and `fight_plunder_service.py` with `.asc(nulls="first")`. peewee writes
  `NULLS LAST` / `NULLS FIRST` on PostgreSQL and an expression that does the same on MySQL, so both
  give the order MySQL always gave.
- `src/chat/manage_message.py`: both handlers now call the new `report_unexpected_error()`, which
  sends the error, with the update and the full traceback, to `ERROR_LOG_CHAT_ID`. The same error
  (same type, same first line, same place in the code) is sent at most once every 10 minutes
  (`REPORT_SAME_ERROR_EVERY_SECONDS`), so a command that fails for everybody doesn't flood the chat.
  The errors that are expected (the bot blocked, a deleted message, ...) have their own handlers
  before this one and are still not reported. A failure while sending the report is logged and goes
  no further, so reporting can't break the command that is being handled. `ERROR_LOG_CHAT_ID` has to
  be set, as before.
- `src/chat/private/screens/screen_crew_modify.py` and `screen_crew_disband.py`: one small thing the
  new reports would have shown straight away. After the Disband button, or after Back from the Name /
  Description / Required bounty buttons of Crew > Modify, the bot still counts the player as typing,
  so a text typed there reached a screen that only reads buttons: `'NoneType' object has no
  attribute 'info'`, no answer, on MySQL as well. These two screens now ignore typed text, which is
  what the player got before, without the error.

**On verification:** all on a real PostgreSQL 16 and a real MariaDB 10.11 (the stand-in for MySQL /
TiDB, opened the way the bot opens it, without strict mode), with the same 1,260 rows in 41 tables
(users, crews, loans, games, predictions, devil fruits, fights, ...) copied from one to the other
with the copy script (compared row by row afterwards: 0 differences), and the bot's own code driven
with only Telegram replaced.
- A crawl through the bot's own code on both databases from the same data: every button reachable
  from `/start` in the private chat (1,668 presses), every screen that waits for typed text probed
  with 4,251 inputs (names, amounts, 25 digit numbers, 300 characters, emoji, quotes, negative
  numbers, a poll) and the group commands and their buttons (329 actions), 6,249 actions in all.
  With the code as it was in the last files I sent, PostgreSQL got through only 873 of them (the
  rest sit behind a screen that failed) and 40 of those ended in a database error that MariaDB
  doesn't have: 26 `bigint out of range` (the list screens above), 13 `invalid input syntax for type
  smallint` (crew abilities) and 1 `/reward`. With the changes both databases get through all 6,249,
  answer 6,088 of them each, and there is not one difference between them: not in what was answered,
  the texts, the buttons, the alerts or the errors. A second crawl of the private chat alone (1,692
  presses) agrees: 0 differences.
- `/reward` in 11 states (a free player, a capped one, in the New World, arrested for a while and for
  good, already collected, and the streaks: yesterday, 6 days, older, today): before, PostgreSQL gave
  no answer in the 5 that pay out (the first reward and every streak), now the 9 states the test
  data can reach answer exactly as MariaDB does (the other 2 are New World players whose location
  doesn't exist in the test data, which fails the same way on both).
- All 16 scheduled jobs (every one but the Reddit one, which needs the network), twice each, with
  loans to expire, games to time out, predictions to send and close, fruits to release, a Davy Back
  Fight to end and so on: no error on either database. Compared after they had run, the two databases
  held the same rows, except for things that were never defined: which of two players with exactly
  the same bounty gets which place on a leaderboard (equal values, and rows without an `ORDER BY`,
  come back in another order on PostgreSQL) and the random time of a fruit's next release.
- The safety nets, tried on every model: 45 text columns saved with a text longer than the column
  (PostgreSQL refused 37 of them before, now all 45 are cut and stored, as on MariaDB); 440 column /
  number combinations (222 refused before, 436 stored now; the other 4 are `CHECK` constraints on
  negative totals that MariaDB refuses as well); all 41 models saved with only the values the bot
  usually sets (28 refused before); the taxed winnings and the weekly leaderboard through the bot's
  own functions; the NULL-order lookups (same rows on both); and the error reports (a plain error,
  the same one again, a different one, ten minutes later, a real database error, the expected errors,
  and a report that itself fails).
- The earlier suites (crew revoke, global challenge expiry, predictions, reset calendar, update
  description, `/reply` to a bot, the copy script's 102 checks) pass on real PostgreSQL and real
  MariaDB, and the smoke test of the aggregate queries has 0 SQL errors.

**What I could not verify:** your real data and Supabase itself (no access from here). The test data
is realistic but it is mine: very old rows, or values somebody typed that I didn't think of, may hit
something else. On both databases alike, 21 of the 6,249 actions still end in an error, so they are
not database differences: 18 are the address lookup of Settings > Time zone, which needs the
internet that the test machine doesn't have, and 3 come from the test data (a bet on a prediction
that was never sent, and the Delete button of a message the test machine doesn't hold). Only the
code that is reached through the buttons, typed text and group commands was exercised; a path that
needs a real Telegram event I couldn't produce (a photo, a forwarded message, ...) was not. If a
command or a button still does nothing, press it once: the error is now in the error chat (set
`ERROR_LOG_CHAT_ID`), and that text, or just the name of the command or button, is what is needed to
find it.

## Anonymous admins can no longer use the bot; a button on a deleted message and a game type swapped mid-game no longer crash

Three errors from the error chat (Oct 31), each reproduced first on the code as received and then
fixed. They have nothing in common except that all three were already in the PTB source or came
from a state the compat layer left half-filled.

### 1. `/status@one_piece_bountybot` from an anonymous admin: `TypeError: expected string or bytes-like object, got 'NoneType'`

**What was happening.** Telethon reports no sender at all for a message an anonymous admin posted
as the group (only their custom title, which the logs show as `"author_signature": "God"`). The compat
layer (`Message.from_telethon`) left both `from_user` *and* `sender_chat` empty for it, so the
update looked like it came from nobody. The bot went on with an empty `User()` that has no name,
and the first thing that needs the name (`/status` mentions the user) crashed. In PTB the same
message has `sender_chat` = the group itself, and that is how the original code told anonymous
admins apart; the compat layer had lost that.

**What changed.**
- `src/tg_compat/_message.py`: a message in a group (supergroup or old-style group) that has no
  sender and isn't the bot's own now gets `sender_chat` = the group, as in the Bot API. (If
  Telegram does send the group as the sender but Telethon can't resolve it, the same result.)
  Channels posting in a group already had `sender_chat` = the channel, unchanged.
- `manage_after_db()` (`src/chat/manage_message.py`): a group message sent by a *chat* instead of a
  user is stopped before anything is saved or run. **A channel's** message is ignored silently
  (what the original did through `AnonymousAdminException`). **An anonymous admin's** message is
  ignored too, unless it is a command of this bot: then the bot answers with the warning below.
  "A command of this bot" is decided the way the normal flow does: a known group command with
  `/ . , !`, with or without this bot's `@username`; a command for another bot
  (`/status@another_bot`), a command nobody knows, and normal messages get no answer.
- `message_service.message_is_from_anonymous_admin()` is the one place that says "this is an
  anonymous admin" (the sender chat is the chat the message is in).

**The warning** (`ANONYMOUS_ADMIN_COMMAND_ERROR`, in `resources/phrases_en.py` and `phrases_fa.py`,
in the language of the group, as a reply to the command, in the same topic of a forum):

> ⚠ **Anonymous admins can't use this bot**
>
> Messages sent as an anonymous admin come from the group itself, so I can't tell who is behind them.
>
> To use commands, turn off **Remain Anonymous** in your admin permissions, then send the command again.
> _Group info → Administrators → your name_

It has a **Delete** button. Nobody can tell which admin the message was from, so **any admin of the
group** can use it: it deletes the warning and, best effort (the bot needs the "delete messages"
right), the command that caused it. Anybody else gets the alert "Only an admin of this group can
delete this message" (`KEYBOARD_DELETE_ONLY_BY_ADMINS`). The button carries `{"dla":1}`
(`ReservedKeyboardKeys.DELETE_BY_ADMINS`, checked at the top of `validate()`), not a list of users.
An admin who keeps trying gets **one warning per chat per 15 seconds**
(`ANONYMOUS_ADMIN_WARNING_EVERY_SECONDS`), and it is deleted by the group's auto delete like the
bot's other messages when that is on. Nothing is saved for the admin (no user row, no bounty).

**Things worth knowing.** The bot now ignores *everything* an anonymous admin sends, not only
commands: the main group's message filter and Silence mode no longer act on their messages (they
can't be matched to a player). No warning is sent in a group the bot isn't allowed in
(`LIMIT_TO_AUTHORIZED_GROUPS`). Players who are admins but not anonymous are not affected.

### 2. A button pressed on a message the bot can't fetch: `AttributeError: 'NoneType' object has no attribute 'type'` / `'query'`

**What was happening.** When the message a button belongs to is gone (typically deleted by auto
delete just before the button was tapped) Telethon can't fetch it, so the update has a button press
but no message and therefore no chat. `get_message_source()` looked at the chat, failed, then
looked at `update.inline_query.query` of an update that has no inline query, and failed again.

**What changed.** `manage_after_db()` answers such a button press right away with an alert, in the
language of the user when the bot knows them, "This message is no longer available. Please send the
command again" (`CALLBACK_MESSAGE_NOT_AVAILABLE`), and stops: there is no chat to work in. Also,
`get_message_source()` returns "no source" for an update that has neither a chat nor an inline
query instead of raising. Inline queries are unchanged (the bot has no buttons on inline results
that call back, only links).

### 3. Background task: `ValueError: Unsupported game type: 1` (Guess or Life hint loop)

**What was happening.** The buttons that pick a game (Guess or Life, Rock Paper Scissors, ...)
could be tapped again after the game had been picked: twice quickly, a second button, or a button
of a game already accepted and running. `screen_game_selection` then set the game's type and put
its status back to "waiting for the opponent" unconditionally, because `validate_game()` only
refuses *finished* games. The hint loop of a running Guess or Life game woke up, found type 1
(Rock Paper Scissors) and had no waiting time for it: the error. (The timeout started by that
second tap would also have treated the running game as an unaccepted request and removed it.) The
same lines are in the PTB source.

**What changed.**
- `screen_game_selection.py`: a game type is only accepted while the game is waiting for it
  (status "awaiting selection"). Later taps are ignored (one `INFO` line in the log). Cancel still
  works whatever the status.
- The hint loops of Guess or Life, Punk Records and Shambles / Who's Who stop quietly if the game
  is no longer of their type when they wake up, instead of crashing on the next round. Unchanged
  games loop exactly as before.

### On verification

`test_anon_admin.py` (88 checks) drives the real `manage()` / `manage_after_db()` / `validate()`,
the real compat `Message.from_telethon` / `Update` / `Chat` / `CallbackQuery`, the project's real
tables on in-memory SQLite, the real message-sending code and the real game screens and loops;
only the network calls, the admin lookup, the spam check, the sleeps of the loops and the
terminology download are replaced. The three updates of the report are rebuilt as they are logged.
On the code as received **35 checks fail, with the three errors of the report**: the `TypeError` of
`/status`, the `AttributeError ... 'query'` of the button, and `ValueError: Unsupported game type: 1`
from `guess_game_countdown_to_start` -> `run_game` (also from the Punk Records and Shambles / Who's
Who loops). On this version all 88 pass: the anonymous admin's `/status@one_piece_bountybot` (and
12 other commands and spellings, with and without the bot name; the warning also in Persian) gets exactly one warning
with a Delete button and no handler runs and no row is saved; normal messages, commands for another
bot, unknown commands, a lone `/`, and a channel's messages get nothing; one warning per 15
seconds per chat and not across chats; forum topics; unauthorized groups; an admin's tap on Delete
removes the warning and the command, a member's tap only gets the alert; the button without a
message gets the alert (English and Persian) and no error is reported; a second tap on the game
buttons changes nothing, a first tap works, Cancel works, and the three hint loops end quietly when
the type was swapped and keep looping when it wasn't. The 15 older test suites that fit
the current code (1,279 checks) give the same results on the code as received and on this version
(one more, for the Crew disband job, was written for an earlier version of that function and fails
the same way on both). **What I could not
verify:** a real Telegram group (I rely on Telethon's documented behaviour that an anonymous
admin's message has no sender, and the code also copes with the group itself being the sender), and
whether the bot has the "delete messages" right in your group (without it the command stays and
only the warning is deleted).

## Round 3 (Nov 1 to Nov 7): Who's Who results, Admiral / Legendary Pirate privileges, two players pressing Accept together, Smile ability cap, errors from the logs, Telegram's internal errors, the two rare game-start cases, a negative pending bounty is no longer clamped to 0, symbols in the poster name are ignored, a poster name with Arabic decorations showed only its first letter, a button pressed on a message that had just been deleted was reported as a bug, messages written in the language of the player who caused them instead of the language of the chat they go to

Fifteen things from your messages, each reproduced first on the code of the previous delivery and then
fixed. Two of them (1 and 2) turned out to be the same bug, and so did the two errors of Nov 3 and 4
(7). The two rare cases left over from 4 are fixed in 8, the pending bounty that is no longer
clamped to 0 is 9, the poster name without spelled-out symbols is 10, the poster name that showed
only its first letter is 11, the error about a message that had already been deleted is 12, and the messages that came out
in the wrong language are 13.

### 1. Who's Who global challenge: the winner got no "you won", the loser no "you lost"

**What was happening.** A player who typed the right answer ("Caribou") had the game saved as won,
and then the bot went on to build the final picture for the result message. That picture is a file
in the temp folder, and by the time a global challenge is answered it can be gone (the temp folder
is emptied by the `TEMP_DIR_CLEANUP` timer, every 12 hours by default, and a global challenge waits
for its opponent for hours). To get the picture again the game needs the
character, and `get_guess_game_final_image_path()` handed it the plain `dict` the board is stored
as (`WhosWho(**json_dict)`), so it crashed with `'dict' object has no attribute 'anime_image_url'`
before one message was sent. The game was already won, so the second "Caribou" got "This game has
ended". The loser's "you lost" depended on the winner's message having worked (private games) or
was written in the language of the winner (global games: the footer of the notification).

**What changed (`src/service/game_service.py`).**
- `get_guess_game_final_image_path()` builds the board the way the game itself does (a real
  `Character` / `Terminology` object), for Who's Who and Shambles.
- `guess_game_validate_answer()`: the winner's message, the loser's message and the edit of the
  group message are independent now. A failure in one (the picture, a photo Telegram refuses, a
  player who blocked the bot) no longer stops the next one; the first problem is raised when
  everything else was done, so that it is still reported. A player who blocked the bot is not an
  error (`is_unreachable_recipient_error`).
- `send_guess_game_result_message()` (new): the result goes with the final picture, and without
  it (as plain text) if the picture can't be built or sent. The player always gets the result.
- Every text is written in the language of the player who reads it: the winner's, the loser's and
  the group's (`end_game`, `end_text_based_game` and the new helper set it per recipient and put the
  caller's language back afterwards). Before, the loser's message and the footer of the notification
  came out in the language of the player who finished the game.

### 2. `FileNotFoundError: '/app/temp/....jpg'` then `'dict' object has no attribute 'anime_image_url'` (Nov 3, "Zeo")

The same bug as 1, as it appears in the log: `WhosWho.__init__` looks for the image, it is not in
`/app/temp` any more, the fall-back to the images that ship with the bot gets a `dict` instead of
the character. Fixed by 1. (The other places that rebuild a board from its JSON,
`get_generic_boards_for_guess_game()`, `Game.get_terminology()` and `get_board_object_from_json()`,
already build the real objects.) Nothing in `cleanup_temp_dir()` was changed: it removes every file
of the temp folder whatever its age (`... or True`, as in the PTB source), so a game image does not
survive a cleanup; it is simply made again now.

### 3. Admirals and Legendary Pirates

- **Combat losses and income tax: Admirals** (the Admin rank, `User.is_admin`) are immune to losing
  fights and plunders (no loan, nothing owed) and pay no income tax. **Legendary Pirates no longer
  are**: they lose and pay like everybody else. (`user_has_combat_loss_immunity()` in
  `user_service.py`, `get_tax_deductions()` in `income_tax_service.py`. The enum value
  `IncomeTaxDeductionType.LEGENDARY_PIRATE` stays so that income tax events saved before can still be
  read.)
- **Tax on gifts and loans (`get_transaction_tax()` in `bounty_service.py`): 0 whenever an Admiral
  or a Legendary Pirate is the sender or the receiver**, whatever the rank of the other side is. It
  used to let the sender's own rank decide when the sender was a boss himself, so a Pirate King or a
  Warlord sending to an Admiral or a Legendary Pirate still paid (with his discount); for a regular
  player sending to them, or them sending to anybody, it was already 0. Pirate Kings and Warlords
  keep their discount when they send to a regular player; the crew discount and the Devil Fruit
  ability apply as before to everybody else.
- Texts: the Legendary Pirate appointment notification lists the new privileges ("No tax on gifts
  and loans, whether you send or receive them"), and the "you were caught robbing but were protected"
  message says Admiral (English and Persian).

### 4. Two players pressing Accept on the same global challenge

**What was happening.** The Accept button stays on every screen until the bot has edited the
message, which takes a moment after the first press. A second press in that moment read the same
challenge, took the wager again or answered "Item in wrong status", and the two raced to edit the
message (the flicker, the errors). Worse, a Cancel by the challenger in that moment deleted the game
that had just started.

**What changed.**
- `screen_game_opponent_confirmation.py` (the Accept / Cancel buttons under the challenge): only a
  challenge still waiting for its opponent reacts. Any other press is ignored completely: nothing is
  sent or edited or deleted, one `INFO` line is logged, the button just gets its empty answer. The
  press that gets the game does so with one conditional `UPDATE ... WHERE status = awaiting`, so two
  presses at the very same time can't both start it. If starting the game fails (the player has less
  bounty than the wager now, for example) the claim is given back and the challenge can be accepted
  again.
- `screen_game_global_start_opponent.py` (the Accept that goes through the private chat) already had
  the claim; it now gives it back the same way when starting fails, so a player does not stay the
  opponent of a game he did not pay for.

The two rare cases that were left out of this first fix (the challenger's own "Start as global"
button pressed at the same moment, and an error after both wagers were taken) are fixed now, see 8.

### 5. Smiles: the ability is 1 to 99%, never 100

`create_smile()` (the only place a Smile is made: the daily reward) drew the ability from 1 to 100;
it is `SMILE_ABILITY_MIN_VALUE` (1) to `SMILE_ABILITY_MAX_VALUE` (99) now, evenly. **Smiles that
already exist are not changed.** To bring the ones with 100% down to 99% (optional, run it once on
the database):

```sql
UPDATE devil_fruit_ability SET value = 99
WHERE value = 100 AND devil_fruit_id IN (SELECT id FROM devil_fruit WHERE category = 6);
```

### 6. `/status` crashed on `FloodWaitError ... (caused by GetUserPhotosRequest)` (Nov 3)

Telegram limits how often a bot may look up profile photos and answers the ones over the limit with
a flood wait (3 seconds here); the compat layer turns it into `RetryAfter`, and the bounty poster
(which only wants the photo as its portrait) let it take the whole command down.
`get_user_profile_photo()` in `user_service.py` now:
- waits the flood wait out **once** when it is up to 5 seconds (`PROFILE_PHOTO_MAX_FLOOD_WAIT_SECONDS`)
  and tries again, so the player normally still gets his own photo on the poster;
- remembers the flood wait for the whole bot: lookups that start while it is on don't hit Telegram
  again (they wait for it, or skip the photo when it is longer than 5 seconds);
- on anything else Telegram refuses (timeout, network, bad request...) or if it still fails after
  the wait: no photo, and the poster is made with the default portrait, exactly as for a player who
  has no profile photo. A warning is logged, nothing is raised.

### 7. `ValueError: Request was unsuccessful 6 time(s)` from the Reddit job and from `/reward` (Nov 3 and 4)

**What was happening.** Both reports (`Error running job reddit_post_one_piece` and
`Error handling update: /reward@one_piece_bountybot`) are the same failure. Telegram's own servers
answered a request (sending a picture) with an internal error (`RPC_CALL_FAIL` and its relatives)
six times in a row. Telethon retries those itself, 2 seconds apart, and then gives up with a bare
`ValueError: Request was unsuccessful 6 time(s)` that doesn't say what Telegram answered. The compat
layer made that a plain `TelegramError`, which the job runner and the update handler report as a bug
of the bot. **That Telegram failed is not something the bot can cure, and the traces don't show why**
(an outage, the picture, the data centre that holds it); what the bot did about it was wrong in
several places:

- `_errors.py`: Telegram's internal errors (Telethon's `ServerError` family, and the
  `Request was unsuccessful` text) become a `NetworkError` whose text says "Telegram is having internal
  issues" and names the error; Telegram's 503 `TimedOutError` becomes `TimedOut`. Every other error
  keeps the class it had. The update handler already logs `NetworkError` / `TimedOut` as a warning
  instead of reporting it, so the `/reward` report stops by itself.
- `runtime.py`: the Telethon client is built with `raise_last_call_error=True`, so what is raised is
  the last error Telegram sent (`RpcCallFailError`, `InterdcCallErrorError`...) instead of the bare
  `ValueError`; next time the log says what Telegram answered.
- `screen_daily_reward.py` (`/reward`): the reward is paid *before* the picture is sent, so a picture
  that failed raised the error, nobody was told about the reward and the prize day offer after it
  was skipped. Now, when the picture can't be sent for any Telegram reason (internal errors, a
  timeout, a refused picture - the text of the reward with the shop and challenge lists is long), the
  same text goes out as a plain message with the Delete button, its message id is kept as the reward's
  and the prize day offer is made as always. If not even the text can be sent the error is raised as
  before (a network error: a warning in the log).
- `reddit_service.py` (the Reddit job): Telegram fetches the picture from Reddit by itself. Whether it
  refuses it (`BadRequest`, as before) or fails trying (internal errors, a timeout), the bot now
  downloads the picture itself, resizes it and uploads it (that fallback already existed for
  `BadRequest`; the download now runs in a thread so the bot doesn't stand still while Reddit is slow,
  and the temporary file is deleted also when the upload fails). A post that still can't be sent
  because Telegram fails is **not** marked as seen, so a later run sends it, and the job goes on to the
  next post; after 2 posts failing in one run (`MAX_TELEGRAM_FAILURES_PER_RUN`) the run stops. Nothing is
  reported for that, a warning is logged. A post Telegram refuses twice is marked as seen and skipped
  as before, and anything that isn't Telegram failing is still raised and reported.
- `_jobqueue.py` and `runtime.py`: a job or a background task that fails with Telegram's internal errors
  (`NetworkError`) is logged as a warning, not reported, like the updates. Timeouts (`TimedOut`) are
  reported there exactly as before.

If it keeps happening for the same picture, the warning now carries the name of Telegram's error, which
is what to look at (`raise_last_call_error` also makes Telethon's own warning name the request).

### 8. The two rare game-start cases left over from 4 (Nov 4)

**8a. The challenger's "Start as global" pressed at the same moment as an Accept in the group, or
pressed twice.** `screen_game_global_start_challenger.py` now claims the start with one conditional
`UPDATE ... WHERE status = awaiting`, as the Accept does. The press that loses does nothing at all
(it doesn't even save the player), so the challenger's wager is taken once and the game is started
once. Before, both took the challenger's wager and saved their own version of the game over each
other's: the game ended up with an opponent or as a global challenge depending on who saved last, and
the stake of the player who accepted could be lost. If the start fails the claim is given back, as for
the Accept.

**8b. An error after both wagers were taken, while a game accepted in the group is starting.**
- `collect_game_wagers_and_set_in_progress()` saves the players and the game in one transaction
  (nothing waits inside it, so no other handler can run in the middle).
- The group Accept now saves the game together with the wagers. Before, the opponent and the doubled
  wager reached the database only when the first board was saved, so a game that failed before that
  was left started with a single wager and no opponent in its row. The refund of a game that is ended
  later is worked out from the row, so the timer of inactive games returned the challenger's stake
  only and the stake of the player who had accepted was lost.
- If starting the game fails before it has a board (the board of a guess game could not be built, the
  first board of Rock Paper Scissors / Russian Roulette could not be made), nobody can play it and no
  button leads to it (the challenge was accepted, so Accept does nothing). It is now ended at once as a
  forced end and both players get their stake back, instead of waiting for the inactivity timer
  (`end_game_that_did_not_start()` in `screen_game_manage.py`); the error then goes on as before. A game
  that already has its board is kept whatever else failed: it can be played, and the inactivity timer
  now returns both stakes if nobody does. The player who pressed Accept is not saved by the handler
  afterwards, or the bounty from before the refund would have been written over it.
- Not done on purpose: the challenger's start and the opponent's start of a global challenge (private
  chat) are not ended like that. Their row is complete and the player can press Play again, which builds
  the board. And the challenger's cooldown entry that the start counted stays counted when a start fails
  and the stakes are refunded, as it does for a game ended by the inactivity timer.

### 9. A negative pending bounty is no longer clamped to 0 (Nov 5)

"I want the bot to stop clamping negative pending bounty to 0." There was one clamp, in
`add_or_remove_bounty()` (`bounty_service.py`), and it is gone. Releasing a wager from the pending
bounty (a game that ends, a prediction that is settled, a bet that is refunded) that would take it
below 0 used to set it to 0, while the bounty was credited in full. A player whose pending bounty had
already been given back - by a bounty reset, by the owner's revert, by an old bug that left a stake out
- was therefore paid the stake a second time and nothing ever took it back: bounty plus pending
bounty grew by the missing amount. (The clamp also only acted the first time the pending bounty crossed
0; from then on every further release took it lower anyway.)

The pending bounty is now left as it is. Example: 10M bounty and 2M pending, a game ends and 5M is
released: 15M bounty and -3M pending (it used to be 0), so bounty plus pending bounty is 12M, as before
the release. The next bounty reset settles it like any other pending bounty (`bounty + pending`, then
the usual halving; anything below 0 ends as 0, so a reset never leaves a negative bounty - checked with
the real `reset_bounty()`).

The log changed with it: when the pending bounty first goes negative there is now one warning (it was
an error that said "CLAMPED") with the user, the amounts, the event and the stack, to find where the
extra release comes from. It is not repeated for the releases after that. The stack is also printed
as lines now, not as a Python list.

What it looks like: `/status` shows the pending bounty line whenever it is not 0, so a negative one
reads `Pending bounty: ฿-3,000,000`. The bounty-gain limit (`User.has_bounty_gain_limitations()` and the
same condition in SQL) adds the pending bounty to the bounty, so a negative one counts against the player
there. The other places that read the pending bounty (the owner's revert commands and the reset) already
worked with signed values. One thing to know: the owner's revert of a negative pending bounty takes it off
the bounty, and if the bounty is smaller than that, the bounty is negative until the next reset turns it
into 0.

Not changed: what is already in the database. Nothing is recalculated.

### 10. Symbols in the bounty poster name are ignored, not spelled out (Nov 5)

"Why the hell bot says heart in bounty poster name - if it can't print a special character then just
ignore it." A player whose name was a "Shakky" with hearts around it got a poster that said
HEARTSSHAKKYHEARTS (reproduced with the real `get_bounty_poster()`; the exact decoration characters
can't be read off the screenshot, so I used stand-ins that give the same text on the previous delivery).

Cause: `get_bounty_poster_name()` (`bounty_poster_service.py`) turns the characters the poster font can't
print into Latin letters with `unidecode`, and keeps the result if it is one clean word. But a symbol is
not transliterated by `unidecode`, it is NAMED: `♡` and `♥` are "hearts", `♠` "spades", `♣` "clubs", `♦`
"diamonds", `€` "EUR", `£` "PS", `°` "deg", `§` "SS", `℃` "degC" ... - each one clean word, so they passed
and were printed as part of the name.

Now a symbol or a punctuation mark (Unicode category S or P) is never turned into a word: it is ignored,
like every other character the poster can't print. 381 characters changed (checked over every character
of the first three Unicode planes: nothing else changed - not the letters, digits and marks of any
script, and not the symbols that stand for ONE letter or digit, which were kept before: `Ⓐ` -> A, `₦` -> N,
`×` -> x, `①` -> 1). A name made only of such symbols is the fallback name UNKNOWN, as a name made only of
emoji already was.

The `•` between the words of a long name is not touched, as you asked. It does not come from the bot but
from the poster library (`one-piece-wanted-poster`), which replaces the spaces of a name of 14
characters or more, or with a "D.", by a bullet: `MONKEY•D•LUFFY`. (It is a bullet, drawn as a round dot
in the middle of the line, which is why it can look like a full stop.) Removing a symbol can change
whether a name reaches the 14 characters: `Zoro ♠ Sanji ♥ Nami` is now ZORO•SANJI•NAMI, where it was
ZORO•SPADES•SANJI•HEARTS•NAMI.

Not changed: names in Arabic, Persian, Hindi and the like are drawn as they are with their own fonts, and
a symbol in them is drawn if the font has it (a heart is drawn as a heart). The name plates of the posters
of such names that I rendered come out pixel for pixel as before. A symbol the font does not have is a blank
gap there, not a word (that changed the next day, see 11: it is ignored there too).

### 11. A poster name with Arabic decorations showed only its first letter: "Mɪ፝֟ɴᴀᴛᴏـــــــــﮩ٨" (Nov 6)

"Why it shows only M, where is inato?" The name, as you sent it as text: `M`, a small capital `ɪ`, two
marks (one Ethiopic, one Hebrew), small capitals `ɴ ᴀ ᴛ ᴏ`, nine Arabic tatweels (the long bar), an Arabic
heh (`ﮩ`) and the Arabic-Indic digit eight (`٨`), 19 characters. Reproduced with the real
`get_bounty_poster()` on the previous delivery: the poster shows the M, a blank gap as wide as five
letters, and the bar.

Cause: the tatweels and the heh are Arabic-script characters, so `get_native_script()` says the name is
Arabic and the poster draws it with its own native-script code instead of the poster library's font (which
only has Latin). There every run of one script is drawn with the font of that script, and everything else -
Latin letters, digits, punctuation, spaces - with the Latin name font (`Blogger_Sans-Bold.otf`). That font
has all of ASCII, the accented letters and the hearts, but no glyph for the small capitals. A font does not
fail for a character it doesn't have: it draws nothing and still leaves the room of one (114 px at the size
of the name on the poster; the Arabic and Devanagari fonts draw an empty box). Five missing letters, then,
and the bar. Without any Arabic or Devanagari character a name never goes through this code: `Mɪɴᴀᴛᴏ` alone
was always MINATO. The same blank gaps were there for anything else the Latin font doesn't have in such a
name: the Arabic-Indic digits and the Arabic punctuation (`علی ٢٠٢٤` showed `علی`), the Devanagari digits and
danda, symbols like ★ ✿, emoji, Chinese letters, the small capitals after a real Arabic word (`سیب ᴘɪʀᴀᴛᴇ`).

Now `_segment_by_script()` looks at every character before it is drawn, against the font it would be drawn
with (`_font_can_draw()`: it draws the character small and compares it with what the font draws for a
character no font has; the answer is kept, so a new character costs about 0.2 ms once):

- A letter the Latin font doesn't have is written the way the other posters write it
  (`get_bounty_poster_name()`): `ɪɴᴀᴛᴏ` is `INATO`, `ᴘɪʀᴀᴛᴇ` is `PIRATE`, `你好` is `NiHao`. A small capital is
  always a capital letter (`unidecode` makes some of them lowercase, `ɴ` -> `n`, and the name would read
  `MInATO`); everything else keeps the case `unidecode` gives it.
- A digit, a punctuation mark or a symbol the Latin font doesn't have is drawn with the font of its own script
  when its Unicode name says it belongs to one and that font has it: the Arabic-Indic and Persian digits, the
  Arabic comma and question mark, the Devanagari digits and danda. Otherwise it is ignored (★ ✿ emoji), or
  written the way the other posters write it (`①` is `1`).
- A mark the Latin font doesn't have (the Ethiopic and Hebrew ones of your name) is dropped. Most take no
  room, but the spacing and enclosing ones took the width of a letter.
- When something was ignored, the spaces that end up next to each other become one and the ones left at the
  ends of the name are removed, as on the other posters (`سیب ★ FARZIN` has one space between the words, not
  two). A name where nothing was ignored is left exactly as it is.

The reported name now reads `MINATO`, then the Arabic part: the digit `٨`, the heh and the bar, in the order
Telegram shows them (that part is read right to left, so the digit is next to the O and the bar is at the right
end). The poster is pixel for pixel the poster of `MINATOـــــــــﮩ٨` (the same name with plain capitals), and
reading the name plate back with tesseract says MINATO (it read nothing sensible before).

If looking at a font ever fails (the file can't be opened), the poster is still made: the existing fallback
for a native-script name that can't be drawn gives it the Latin name of the other posters instead.

Not changed:
- Which names are drawn this way. A name with only Arabic decorations among Latin letters (tatweels, a heh)
  is still drawn natively, so the decoration shows on the poster as it does in Telegram. The alternative is to
  not count a tatweel or a presentation-form letter as Arabic text, which would put such a name through the
  other posters' code: MINATO8 in the poster's serif letters, with no bar. That is a rule in
  `get_native_script()`; say if you would rather have it.
- Whatever was drawn before. The names I compared pixel for pixel with the previous delivery (135: real
  Arabic, Persian and Hindi names, mixed ones, names with hearts, accents, zero width non-joiners, vowel signs
  and diacritics) come out identical, and so does every character of the first three Unicode planes that the
  Latin font has, or that is a space, a control, a zero width character or a letter of a native script.
- The Latin letters of such a name are drawn in the sans-serif Blogger Sans, not in the serif of the other
  posters (that is how the native-script code was written).

### 12. A button pressed on a message that had just been deleted: "Message to edit not found" was reported as a bug (Nov 7)

The report: a button press (`"data": "{\"a\":5612880,\"v\":0,\"u\":[294],\"sc\":7}"`) on a photo message of
the group "One Piece Chat" ("... you have been challenged by ... to play Who's Who with a wager of ... If the
challenge is not accepted within 60 seconds, it will be automatically rejected."), and the traceback
`manage()` -> `manage_after_db()` line 648 -> `full_message_or_media_send_or_edit()` -> `full_media_send()` ->
`edit_message_caption()` -> `BadRequest: Message to edit not found` (Telethon's `MessageIdInvalidError`).

Reading the button: `sc: 7` is the screen of the Accept / Reject buttons of a challenge, `v: 0` is the "No" one,
`u` the only player who may press it (the challenged one), `a` the game. The challenged player rejected a
Who's Who challenge.

Cause: line 648 is the last of the three ways the bot shows an error to a player when a command or a button
raises a chat error (`CommonChatException`, `GroupChatException`, `PrivateChatException`, like "Game not
found"): it edits the message the button is on, as text, then as the caption of a media message, then
without any formatting. All three failed with "Message to edit not found": the message was no longer there. It
had been deleted between the moment the button was tapped (the bot had fetched the message by then, the
report has its whole text) and the moment the bot edited it. An exception raised inside an `except` block
is not caught by the `except BadRequest` next to it, so the last failure went straight to the catch-all of
`manage()` and was reported as "Error handling update". Nothing can be done about a message that is gone, so
this was never a bug of the bot, only a report of something that happens in a chat. The traceback only has
the last exception, not the chat error that was being shown; the one I can find on the path of that button
is "Game not found" (the game of a challenge that was cancelled, timed out or answered a moment before, and
whose message went with it), but I can't confirm it from the report, and it does not matter for the fix.

Reproduced with the real chain (`manage()` -> the group chat manager -> the real screen of that button -> the
real message sending code) and a Telegram that answers "Message to edit not found" for the messages that were
deleted: on the previous delivery the bot makes five edits of the deleted message (the three ways, two of
them with a second try as a caption) and reports the error, as in your report. When the game is still there
the same press fails earlier, in the edit that says "... has rejected the challenge", and is reported too;
the game was not deleted then either, and stayed open until its 60 seconds ran out.

Now:
- `manage_after_db()` (`manage_message.py`): when showing a chat error, or "Item not found", on the message of
  a button fails with "Message to edit not found", the bot stops there (the other ways would fail the same: one
  edit, not five), writes a warning in the log and tells the player with an alert, the one a button on a message
  the bot can't fetch already got: "This message is no longer available. Please send the command again". On a
  message that is gone there is no other place left to tell them. Any other BadRequest while showing the error
  is handled exactly as before: the three ways are all tried and then it is reported.
- The `except BadRequest` of `manage_after_db()`: a "Message to edit not found" that comes from the edit of a
  screen itself is now an expected occurrence like the ones already listed there (message is not modified, query
  too old, chat not accessible): a warning in the log, not an "Error handling update". The player is not told
  anything then, as the message that was deleted may not even be the message of the button. Every other
  BadRequest is still reported.
- The "No" of a challenge (`screen_game_opponent_confirmation.py`): the edit that says the challenge was
  rejected now ignores a BadRequest, as the edit of the same message when the 60 seconds run out already did, so
  the game is deleted even when its message is gone. Before, the error left before the game was deleted.
  Nothing is held for a challenge that is waiting for its opponent, so no money moves.
- `is_message_to_edit_not_found()` and `handle_message_gone()` are the two helpers for that, next to
  `answer_callback_without_message()`.

Not changed:
- A message that is there: the error is shown on it as before, the same text and the same keyboard (checked in
  a group and in a private chat), and "No" on a challenge that is there says it was rejected as before.
- A game that fails to start because its message is gone is still ended and both players are refunded, as
  before (that code runs before the error leaves); only the report is gone.
- What happens to the jobs and the background tasks: they already took this error as expected.
- If you would rather the player see nothing at all instead of the alert, it is one argument
  (`answer_callback=True`) in two places of `manage_after_db()`.

### 13. Language conflicts: a message was written in the language of the player who caused it, not of the chat it goes to (Nov 7 and 8)

The report: a group that set Persian, a player whose private chat with the bot is English plays a challenge
and wins it in the group, and the challenge message in the group is edited in English instead of Persian;
a captain / first mate whose private chat is English gets a join request from a player whose language is
Persian, and the request they get is in Persian; "these are just examples, there are many more places".

What "right" means here (the rule I applied everywhere): **a message in a group is in the language of the
group, whoever caused it; a message in a private chat is in the language of the player it is sent to,
whoever caused it.**

How the languages work: every update is handled in a task of its own, the handler sets the language of that
task (the player's, then the group's when it came from a group), and every `phrases.X` is read in the
language of the task at the moment it is used. So a text comes out in the wrong language when it is built in
the task of somebody else (one player's action writing to the group or to another player), when it is built
once and sent to several chats, or when it is built when the file is imported (always English).

How I looked for them: not by reading alone. A checker puts an invisible mark on every phrase with the
language it was written in, and compares every message the bot would send (text, caption and every button)
with the language stored for the chat it goes to (the player's for a private chat, the group's for a group).
Then I drove the bot through its own handlers, with players and groups of different languages: `/start` and
every button of every message it sends (a button on a message sent to another player is pressed by that
player), the group commands and every button, and every scheduled job once. Two runs, with the languages
swapped. On the previous delivery that found 1,744 messages in 41 places in the wrong language; the 26
existing test suites run with random languages found 52 more.

What was wrong, and is now fixed:
- **The Back, Yes and No buttons were English in every chat that is not English**
  (`message_service.py`: `get_back_button()` and `get_yes_no_keyboard()`). Their default texts were default
  arguments, which Python evaluates once, when the file is imported, in English. Every screen that builds one
  of these buttons without a text of its own (nearly all of them) showed "Back" / "Yes" / "No" in English
  in a Persian chat. This was by far the most frequent. They are read when the button is built now.
- **The global challenge - your first example** (`screen_game_global_start_challenger.py`,
  `screen_game_global_start_opponent.py`). When the challenger starts a challenge as global (a button of the
  group message, answered in his private chat) and when another player accepts it (private chat too), the
  bot edits the message of the challenge in the group - and it wrote it in the language of the player in the
  private chat, buttons included (Accept / Play / Delete). It is now in the language of the group. In the
  accept screen the same text was also used to edit the opponent's own message of a guess game: that one is
  now in the opponent's language and the group's in the group's.
- **Guess games played from a group** (`screen_game_gol.py`, `screen_game_pr.py`,
  `screen_game_shambles_ww.py`, `game_service.py`). The first message of Guess or Life, Punk Records and
  Who's Who was built once in the language of the player who pressed the button and sent to both players:
  each player gets it in his own language now. The "go to the game message" button of the result messages was
  built once, in the language of the winner, and given to the loser too: one each now. The message in the group
  at the end of a text based game is in the language of the group.
- **Predictions** (`group_service.py`, `prediction_service.py`,
  `screen_prediction_detail_send_to_group_chat.py`). A prediction sent to the groups, "bets are closed", the
  results, the removal of the bets, and the refresh of the message after a bet were written once, in the
  language of whoever caused it (a player in a private chat, or English for the jobs), and sent to every
  group. Each group gets them in its own language now, button included.
  `broadcast_to_chats_with_feature_enabled()` accepts a function that builds the text (and the keyboard) once
  per language. The button of the prediction sent to a group by its owner was in the owner's language.
- **A notification sent in the middle of a handler** (`notification_service.py`: the one for a message
  deleted because the player is arrested, muted or in the wrong location). It changed the language of the
  handler to the one of the player and left it there, so what the handler wrote next went out in his language.
  It is put back.
- **`using_language()`** (`language_service.py`): sets the language for a block and puts the previous one back
  when it is left, even when the block fails. All of the above use it. The two places that did the same by
  hand - the join request and the Davy Back Fight request to a captain (`screen_crew_search_detail_join.py`,
  `screen_crew_davy_back_fight_request.py`) - use it too: they set the captain's language, sent, and restored
  it, which any error other than a Telegram one in between would have skipped. What they send is unchanged.

**Your second example, the join request: I could not reproduce it.** I tried every way a captain or a first
mate is asked: in private chat, the request to the captain from the crew search (manual and automatic
acceptance, through the real buttons: Join, the confirmation, the captain's Accept) and the same for a Davy
Back Fight; in a group, `/join` in reply to a member, and the first mate's Accept. With an English captain and
first mate and a Persian player the request in private chat reaches the captain in English, and the one in a
group is written in the language of the group, whoever asks and whoever has to accept. That is the same on the
previous delivery (that part of the code was already there in the version you uploaded), so it is not
something these changes fixed. What I did find in that flow on the previous delivery is that the player who
asks saw the confirmation and the answer with English Yes / Back buttons in a Persian chat (the first item).
If what you saw is the request in the group: it is the group's message, so it follows the language of the
group, not the private language of the people who have to press it (the same rule as the challenge message).
If you want the captain and the first mate to also get it in private, in their own language, that is a new
message, tell me. If it is something else, tell me which message and where it was, and I will trace it.

Not changed:
- Texts that are not phrases stay as they are: the data from the wiki (names, affiliations, descriptions) is
  English in every language, error texts written directly in the code (like "Could not get the board, try
  again"), and the "Posted by" line of the Reddit pictures.
- A message of a group is in the language of the group even when the person it is meant for chose another
  for the private chat; there is only one language per message.
- A text that a player is shown in his own handler (an alert, the answer to his own button) is in his language,
  as before.

### On verification

New test files, all driven through the real functions and screens on in-memory SQLite with the
project's real tables; only the Telegram edge, the dice, the clock and the sleeps are replaced.
Checks that fail on the previous delivery / total checks, and all of them pass on this version:
`test_round3_ww.py` 18 / 62 (including the `'dict'` error and the loser's message in the right
language); `test_round3_tax.py` 26 / 70; `test_round3_accept.py` 62 / 295 (two accepts at the same
time, a Cancel right after an accept, a failing start in the group and in private, a direct
challenge); `test_round3_photo.py` 23 / 34 (through the real `send_bounty_poster()` and the real
poster generator, with 3 s, lasting and 120 s flood waits, and a burst of players); `test_round3_smile.py`
5 / 14 (30,000 Smiles: 275 had 100% before); `test_round3_telegram_errors.py` 50 / 100 (every
Telethon server error class, Telethon's own `_call` driven with a sender that always answers an internal
error, `/reward` and the Reddit job with Telegram failing, the job runner and the background tasks);
`test_round3_start_race.py` 28 / 61 (the challenger's start against an Accept in both orders, the
button pressed twice, a game failing to start before and after its board, the refund after the failure
and by the inactivity timer, a failing save); `test_round3_pending_negative.py` 10 / 31 (the real
`add_or_remove_bounty`, two real games ended by `end_game`, the real `reset_bounty`);
`test_round3_poster_name.py` 20 / 37 (through the real `get_bounty_poster()` and poster generator, then
every character of the first three Unicode planes against the previous delivery, and the `•` unchanged);
`test_round3_poster_native_gaps.py` 25 / 43 (through the real `get_bounty_poster()` and poster generator
with the name you sent: its poster is pixel for pixel the poster of the same name with plain capitals, and
tesseract reads MINATO on it; what is drawn with which font for 24 names; every character of the first
three Unicode planes in the middle of a Latin word and at the end of an Arabic and of a Devanagari name
(below U+3000 all of them, above it one in 13), against the previous delivery and against the font
files; 135 native-script names compared pixel for pixel with the previous delivery; 240 names drawn on 8
threads at once; the font check failing); `test_round3_gone_message.py` 10 / 28 (the real chain from
`manage()` through the group chat manager and the real screen of the "No" button, with a Telegram that
answers "Message to edit not found" for the deleted messages: the report as it came, the game still there,
an item that is not found, a screen whose own edit finds the message gone, a button of the private chat,
what must not change - the error on a message that is there, the caption fallback, every other BadRequest -
and the helpers); `test_round3_language.py` 39 / 148 (every phrase marked with the language it was written
in and every message checked against the language of the chat it goes to, with explicit languages: a global
challenge of a Persian group between English players - the challenger starting it, the opponent accepting
it, a Who's Who won in private chat by the English player -, a challenge won in private chat by one player
and lost by the other with a different language, the first message of the three guess games, a prediction
sent to a Persian and an English group and its refresh and "bets are closed" from a private chat and from a
job, a prediction sent to a group by its owner, the join request in private chat and in a group with an
English captain and first mate and a Persian player - through the real buttons -, the Davy Back Fight request,
the default Yes / No / Back buttons, and a notification sent in the middle of a handler). The crawl above
on this version: 0 of 2,772 checked messages in the wrong language (`/start` and every button, the group
commands and every button, and every job), in both runs; and the 26 suites with random
languages: the 52 messages are down to 2 kinds, both of them the test's own doing (a test that calls a screen
without setting the language the handler would have set, and a test that builds an error in English before
sending it into a Persian group).
The 15 older suites, `test_anon_admin.py` and the tests of this round above give the same results as before (the
Crew disband suite was written for an older version of that function and fails on both; one check of
`test_update_describe.py` that expected the clamp now expects the negative value). **What I could not
verify:** the real Telegram - why it
answered with internal errors, whether the `/reward` picture or the Reddit ones are what it didn't like,
how long its flood waits really are and whether 5 seconds is the right point to stop waiting (one
constant) - only that the bot copes when it does; and what the live database holds (see the SQL in 5
for Smiles that already exist; for 9, which players have a pending bounty that is out of step and how
often a release is bigger than what is held - the new warning in the log will show it; for 10, the
exact decoration characters of the name in your screenshot; for 11, that the name in your Telegram
profile is exactly the text you sent me - I rendered it from that text; for 12, which chat error was being
shown on the message that was gone and why the message was gone: the report doesn't say, so what I checked is
that whatever the error and whatever deleted the message, the bot no longer reports it; for 13, which message
of a crew join request you saw in Persian - I could not make one appear, in private chat or in a group, with
the code as it is - and, as everywhere here, the real Telegram: the tests and the crawl check the language of
what the bot hands to Telegram, not what Telegram shows).

## Round 4 (Nov 9): the difficulty of a challenge now follows the stake of each player, also in a global challenge (`/challenge 26m` in the private chat was Easy)

The rule you gave: the challenger challenging up to 25m (25,000,000) is **easy**, more than 25m and up to
100m (100,000,000) is **medium**, more than 100m is **hard**; it has to hold in Shambles, Who's Who, Guess or
Life and Punk Records, in global and in non global challenges. Then, after the first look: "I just did
`/challenge 26m` in the bot's private chat, selected Guess or Life and it showed Easy, but above 25m and
below 100,000,001 it should be Medium".

### What was wrong

Every game takes its difficulty from one place, `Game.get_difficulty()` (the "Difficulty:" line of the text,
the size of the Shambles grid, the character of Who's Who and of Punk Records, the word of Guess or Life -
nothing else in the code reads the amount). It compared `game.wager` with two limits, `GAME_MAX_TOTAL_WAGER_EASY`
(50,000,000) and `GAME_MAX_TOTAL_WAGER_MEDIUM` (200,000,000): limits of the **total** wager, the money of
both players, which is 25m and 100m for each player, so your rule exactly.

But `game.wager` is the total only after the opponent has paid. Until then it is the stake of one player: a
challenge waiting for its opponent, and a **global challenge**, which the challenger plays before there is an
opponent (everything done in the private chat is global). So in a global challenge the stake of the
challenger was compared with the limits of the total, as if the other player had put in nothing:

| stake of each player | the rule | global challenge before this change | non global |
|---|---|---|---|
| up to 25,000,000 | Easy | Easy | Easy |
| 25,000,001 to 50,000,000 | **Medium** | **Easy** | Medium |
| 50,000,001 to 100,000,000 | Medium | Medium | Medium |
| 100,000,001 to 200,000,000 | **Hard** | **Medium** | Hard |
| more than 200,000,000 | Hard | Hard | Hard |

It was not only the text. The board of a global challenge is built when the challenger starts it and is the
same one for both players, so the challenger's stake decided the board that both of them played (an Easy
word, character or grid for a 26m challenge). And when another player accepted, the wager became the total,
the text started saying Medium, and the board stayed Easy: the text and the game did not agree. The same
numbers were wrong in the four games, and the same since the original PTB code (the PTB code has the same
two lines). Non global challenges were already right: the opponent has paid before the board is built.

### The fix (`src/model/Game.py`, one method added, one changed)

`Game.get_total_wager()` says what both players have put in: the wager doubled while the opponent has not
paid (no opponent yet, or the status says no wager was collected, which is also the case of a challenge
to a chosen player that was not accepted yet), the wager as it is afterwards. `get_difficulty()` uses it. So
the difficulty is the one of the stake of each player at every moment of the game, before and after the
opponent joins, and the text always agrees with the board.

The limits are still the two variables `GAME_MAX_TOTAL_WAGER_EASY` and `GAME_MAX_TOTAL_WAGER_MEDIUM`; with
their defaults (50,000,000 and 200,000,000, twice 25m and 100m) it is your rule to the unit: 25,000,000 is
Easy, 25,000,001 is Medium, 100,000,000 is Medium, 100,000,001 is Hard. If you set either variable on the
server to another number, the rule follows that number, not the one above (I can't see the server's
variables).

Not changed: the wager the text shows is still what the winner takes (both stakes once the opponent has
joined, the stake of the challenger before: a 26m global challenge says 26,000,000 and, once accepted,
52,000,000); and a global challenge that was started before this version and has not been accepted yet keeps
the board it was built with (the old rule) while its text now shows the new difficulty, until it is accepted
or it expires.

### Verification (`test_round4_difficulty.py`, 98 checks; 33 fail on the previous delivery, all pass now)

Driven through the real chain (`manage()`, the group and private chat managers, the real screens of the
Accept button, "Start as global", the opponent's Accept and the selection of the game, the real building of
each board from the bundled wiki files, real peewee models on SQLite); only Telegram, the download of the
Who's Who picture and the part of the game that runs for minutes after the board exists are replaced:
- every game (Who's Who, Punk Records, Shambles, Guess or Life) x 10 stakes (5m, 25m, 25,000,001, 30m, 50m,
  100m, 100,000,001, 150m, 200m, 250m) x four ways of making a challenge (open challenge accepted in a
  group, challenge to a chosen player, global from a group, global from the private chat): the difficulty the
  board was really built with (the character's difficulty, the grid size, the number of different letters of
  the word), the "Difficulty:" of the game's text, and every "Difficulty:" sent to Telegram, compared with
  the rule written separately in the test. On the previous delivery 20 of these checks fail, all of them
  in the two kinds of global challenge, in every game, and only at the six stakes that are in the two ranges
  of the table (25,000,001, 30m, 50m, 100,000,001, 150m, 200m): the board was wrong both when the challenger
  started the game and after the opponent had accepted (it is never rebuilt), and the text was wrong until
  the opponent accepted. The two non global kinds pass on the previous delivery as well.
- `Game.get_difficulty()` on 272 rows (17 stakes x 8 statuses x with and without opponent, the wager stored
  as the game stores it in each state): 70 wrong before (all of them rows where the wager is one stake), all
  right now.
- the case you reported, typed as you did (`/challenge 26m` in the private chat, then the Guess or Life
  button of the list the bot sends): Easy and an Easy word before, Medium now, and still Medium after another
  player accepts; also 25m (Easy), 25,000,001 (Medium), 100m, `0.1b` (Medium), 101m and 100,000,001 (Hard),
  500m (Hard).
- the amounts `25m`, `25,000,000`, `100m`, `0.1b`, `0.025b`, `1.5b`... become exactly those numbers.

The 16 older suites, the 10 tests of round 3 and the language test of the previous delivery give the same
results as before. **What I could not verify:** the real Telegram and the live database - the tests check
what the bot builds and sends, with the project's word and character files; and the value of
`GAME_MAX_TOTAL_WAGER_EASY` / `GAME_MAX_TOTAL_WAGER_MEDIUM` on your server (the sentence above).

## Round 5 (Nov 10): a global Rock Paper Scissors / Russian Roulette ended with "This game has ended" when the second player was slower than the first one

What you reported, only for **global** challenges (the non global ones were fine): Player A starts a Rock
Paper Scissors or Russian Roulette challenge in the bot's private chat and finishes his turn; Player B
accepts it in his private chat; when B makes his move (a choice, a chamber) the bot sometimes says "This game
has ended". The logs then show B as the loser and A as the winner, the challenge message is not updated, the
chamber is not revealed (bullet or not) and A gets no notification. It did not happen every time. You never
let the minute of the automatic move pass. You saw it when B was about to win, and also when A had 3/7 points
and B was about to get his first point. Then you found it yourself: it happens when the second player takes
longer than the first player took.

### What was wrong

The four guess games (Shambles, Who's Who, Guess or Life, Punk Records) are played against the clock: when the
challenger has finished, the opponent has as much time as the challenger took, and if he is still playing
when it runs out the challenger wins. That limit is started in two places. When the challenger finishes
(`end_global_game_player`) it is started for the guess games only. When the opponent presses Accept
(`dispatch_game`) it was started for **every** type of game, and the two functions of the limit
(`timeout_opponent_guess_game`, `enqueue_timeout_opponent_guess_game`) did not look at the type either. So in
Rock Paper Scissors and Russian Roulette the Accept of B started a timer of "the time A took", where A's time
is from the start of his game to his last move: one tap in Rock Paper Scissors, all the shots up to the bullet
in Russian Roulette.

When it ran out, the game was ended in the database as a win of the challenger and nothing else happened:
the pot went to A (B lost his stake), and nothing was sent - no change of B's message, no reveal, and no
notification for A (the outcome notification of that path is only sent for the guess games). B's next tap
then met a finished game: "This game has ended". On the previous delivery, in my test (A took 2 seconds, B
had not moved 3 seconds after accepting), the game was already a win of A: A +10,000,000, B -10,000,000, and
no message to anybody.

That is why it was not every time, and why it looked as if it depended on B being about to win. In Rock Paper
Scissors B has to tap within the seconds A needed for his one tap. In Russian Roulette B has to do all his
shots in the time A needed for his, and to win he needs more safe chambers than A, so when he is about to win
he is almost always slower than A. It also hits B's first shot when A was fast (your second example). It has
nothing to do with the move itself or with the automatic move of one minute. It is the same in the original
PTB code (`dispatch_game` has the same call there; `restart_hint_thread_if_down`, called right after it,
already skips the games that are not guess games).

### The fix (`src/service/game_service.py`, `src/chat/common/screens/screen_game_manage.py`)

- `timeout_opponent_guess_game` returns False and `enqueue_timeout_opponent_guess_game` returns at once for a
  game that is not a guess game;
- `dispatch_game` does not start the limit for it any more (the repeated `if game.is_opponent(user)` inside
  the condition is gone).

Now Rock Paper Scissors is decided by the two choices and Russian Roulette by the points, with no timer, as you
said. The guess games keep their rule exactly as it was. What is left for a player who goes away is what was
already there and is not changed: after one minute without a choice the worst move is made automatically
(`GAME_TURN_AUTO_MOVE_TIME_SECONDS`), and the job that ends the inactive games.

### Games that this bug had already ended

They stay as they are: A got the pot and B lost his stake, without a message. If you want to look at them
(whether to give anything back is your decision), these are the global Rock Paper Scissors / Russian Roulette
games that A won and in which B never finished his turn - which is what the time limit left behind, a normal
loss of B always records the end of his turn:

```sql
SELECT id, challenger_id, opponent_id, type, wager, global_opponent_start_date
FROM game
WHERE type IN (1, 2) AND status = 1 AND opponent_id IS NOT NULL
  AND global_challenger_start_date IS NOT NULL AND global_opponent_end_date IS NULL;
```

(`type` 1 = Rock Paper Scissors, 2 = Russian Roulette; `status` 1 = won by the challenger; `wager` is the pot of
both players, so B lost half of it.) In the test database it finds exactly the games the time limit ended and
none of the games B lost with a move. **I could not run it on your database**: the column names are those of
the model, nothing more.

### Verification (`test_round5_global_rps_rr.py`, 82 checks; 42 fail on the previous delivery, all pass now)

The real chain of round 4 (`manage()`, the private chat manager, the real screens of the game selection, the
challenger's start, the opponent's Accept, Rock Paper Scissors and Russian Roulette, real peewee models on
SQLite) with the **real timers** (real seconds); only Telegram is replaced. A takes 2 seconds, B moves 0.5
seconds after accepting (inside A's time) or 3 seconds after (after it):
- Rock Paper Scissors: B faster and wins; B slower and wins, loses, draws; A very fast (under one second); the
  challenge started in a group with "Start as global"; B accepts and does nothing for 3.5 seconds (the game
  must stay in progress).
- Russian Roulette: your second example (A has 3/7, B's first shot comes after A's time); B wins 3 to 2 with
  the last shot after A's time; B shoots the bullet after A's time; a draw; B quick; B does nothing.
- For every game that ends: the right result, B is not told "This game has ended", B sees what he chose or
  the chamber ("You've survived another round" / "You've died"), B's message shows the result, A gets exactly
  one notification, nothing fails.
- On the previous delivery everything with a slow B fails in the way you describe (the game is a win of A,
  B's tap is answered "This game has ended", no change of the message, no notification); with a quick B it
  passes. Now all pass. The four guess games are in the same test: B still has time while A's time has not
  run out, and A wins on time after it, with A notified - unchanged.

The 16 older suites, the 10 tests of round 3, the language test and the difficulty test of the previous
delivery give the same results as before (only the old `test_crew_disband` fails, as before).
**What I could not verify:** the real Telegram and your database (the tests check what the bot saves and sends,
and use short times - A = 2 seconds - with the real timers). A global Rock Paper Scissors / Russian Roulette
that is in progress when you update does not keep its timer: the timers live in the bot's memory and are gone
when it restarts.

## Round 6 (Nov 11): button colours on the group settings, the language screens, the crew screen and the crew members

What you asked (Telegram's button colours: success = green, danger = red, primary = blue, "colourless" = none):

- Group `/settings` > Features: an enabled feature green, a disabled feature red. The 📌 button next to a
  pinnable feature: green when the pin is enabled, red when it is not.
- Group `/settings` > Auto delete: the selected button green (e.g. "Never" when that is the setting), the others
  colourless.
- Language: the selected language green, the others colourless.
- Crew: Members blue, Power-up green, Modify blue, Search green. Davy Back Fight stays red and Back stays blue.
- Crew > Members (the numbers): MVP crew members green; players inactive for more than 2 days red; a conscripted
  member red; an active member who is not MVP blue.

### How the colour of a button is decided

`Keyboard(..., style=ButtonStyle.X)` sets it. Without `style`, `Keyboard` guesses it from the **text** of the
button (`src/utils/button_style_utils.py`: words such as Fight, Plunder, Close are red, Back is blue, Yes and
Accept are green). That is why, before this change, the features "Fight" and "Plunder" were red even when they
were enabled: nobody had given the feature buttons a colour, so their names decided. Now the state decides.
"Colourless" is `style=None` (= guess from the text), which is no colour for the texts of these screens (Never,
1 ... 360, English, فارسی); the test checks it in both languages.

### The change

- `src/chat/group/screens/screen_settings_features.py`: the feature button is green when the feature is enabled
  and red when it is disabled; the pin button is green when the pin is enabled and red when it is not.
- `src/service/list_service.py`, `src/chat/group/screens/screen_settings_auto_delete.py`: `get_options_keyboard`
  has a new optional `current_selected_style`. It is empty by default, so the Davy Back Fight request screen,
  which uses the same function, is exactly as before. The auto delete screen passes green; the "Never" button
  (built in the screen) is green when it is the setting.
- `src/chat/group/screens/screen_settings_language.py`, `src/chat/private/screens/screen_settings_language.py`:
  the selected language is green. You showed the group screen; the language screen of the private chat is the
  same screen, so it follows the same rule.
- `src/chat/private/screens/screen_crew.py`: Members blue, Power-up green, Modify blue, Search green. Davy Back
  Fight and Back are not touched (red and blue, as before). "Leave" (members who are not the captain) and
  "Create" (players without a crew) were not in your list and stay colourless. Search is green also for a
  player without a crew (it is the same button).
- `src/chat/private/screens/screen_crew_member.py`: the number buttons. `CrewMemberListPage` now has
  `get_item_button_style()` (the hook that the list screens already had for the Log pages): red when the member
  is a conscript or is inactive, else green when the member has the Crew MVP bonus, else blue.

### Decisions on what your list did not say

- **"MVP" is the bot's own rule** (`has_crew_mvp_bonus()`, the same one the member's detail shows as MVP Yes/No):
  a bounty above the crew's average and no bounty gain limitation. A member who is above the average but whose
  bounty gain is limited is not an MVP, so he is blue.
- **A member who is both red and green** (an inactive MVP, a conscripted MVP) is **red**: the point of the red
  is to see who is inactive or conscripted, and a high bounty is the usual reason for an MVP to be green. If you
  prefer green to win, swap the two checks in `get_item_button_style` (4 lines).
- **"Inactive for more than 2 days"**: the member's last activity (`last_system_interaction_date`, the date that
  the detail screen shows) is older than 2 days (`CREW_MEMBER_INACTIVE_AFTER_DAYS` at the top of the file), or
  there is no date at all. No date counts as inactive because that is how the bot itself reads it
  (`get_active_interactive_users` does not return a player without a date). The player who is looking at the
  list counts as active: he is using the bot at that very moment, while his own date is saved only after the
  screen is built and could still be from his previous visit.
- The numbers of the second page and later get their colours like the first one (tested with 12 members).

### Tested

`test_round6_button_colours.py` (not delivered), through the real chain (`manage()`, the group and private chat
managers, the real screens, real peewee models on SQLite): every button of the message that the screen sends is
read twice - the compat button that goes to the Telegram layer and the Telethon button that
`src/tg_compat/_keyboard.py` builds from it - and both must say the same.
- Features: a new group (all enabled), then Challenge, Fight and Plunder disabled with the real buttons, Fight
  enabled again; both pin buttons switched on and off. After every press the whole keyboard is checked (the
  oracle is the ✅ / ☑ and the 🔘 that the player sees): enabled green, disabled red, pin on green, pin off red.
  "Fight" and "Plunder" are green when enabled and red when disabled.
- Auto delete: each of the 10 settings in English and in Persian (one green, nine colourless), and pressing
  another option moves the green. `get_options_keyboard` without the new argument: no colour at all.
- Language: both languages selected in turn, in the group and in the private chat; pressing the other language
  moves the green.
- Crew: captain, first mate, conscript and a player without a crew, in English and in Persian, and reached from
  /start (Back blue, Davy Back Fight red, Leave and Create unchanged).
- Members: a crew of 12 with every case (MVP active, MVP inactive, MVP conscript, conscript, inactive 3 days,
  last seen 1 day 23 h 55 min ago and 2 days 5 min ago, no date at all, the looking player inactive, second
  page), seen by the captain and by the first mate; a member above the average whose bounty gain is limited.
- On the previous delivery 99 of its 245 checks fail (no colour on any of the five screens; "Fight" and
  "Plunder" red when enabled); now all pass.

The 16 older suites, the 10 tests of round 3, the language test, the difficulty test and the Rock Paper
Scissors / Russian Roulette test of the previous delivery give the same results as before (only the old
`test_crew_disband` fails, as before).
**What I could not verify:** how the colours look in your Telegram app. They reach Telegram through the same
`_with_style` as the colours that were already in the bot; if the Telethon of the server does not know button
colours it logs a warning and sends the buttons without colour, as it always did.

## Round 7 (Nov 11): a stylised name shows as the name it spells on the poster (`$ÂИʖĪ` is SANJI; it showed "A I I")

What you asked: the player called `$ÂИʖĪ` has to show **SANJI** on the bounty poster (your screenshot showed
"A I I").

### Why it said "A I I"

The poster font has only Latin letters, so a name is turned into Latin letters, one character at a time, before it
is drawn. For this name: `$` is a symbol, and symbols are ignored (round 3); `Â` becomes A; `И` is the Russian
letter I, so it becomes I; `ʖ` (a phonetic symbol, "inverted glottal stop") has no Latin letter, so it is dropped;
`Ī` becomes I. What is left is A, I, I. The name is written with look-alikes: `$` is an S, `И` is a mirrored N and
`ʖ` is a J.

### The change (only `src/service/bounty_poster_service.py`)

- `STYLISED_LETTER_CHAR_MAP`: `$` is S, `И` is N, `и` is n, `ʖ` is J. It sits next to
  `FANCY_FONT_LOOKALIKE_CHAR_MAP`, which is applied to every name; this one is applied only inside names written
  with Latin letters (next section). To support another look-alike that you see, add one line to it.
- `_read_stylised_letters(name)` applies it. `get_bounty_poster_name` calls it first, so every poster made through
  it gets it, also the fallback poster. `_build_mixed_script_name_component` calls it too, for the names that have
  Arabic or Devanagari letters (the native-script code draws them): `$ÂИʖĪ سیب` is now drawn as `SÂNJĪ سیب`, where
  it was `$ÂИĪ سیب`. The accents stay there, as for every other name on that path, because that path draws the
  letters its font has as they are.

### When a character is read as a letter

Each of the four has a real use of its own: `$` is a price (`$100`), `И` is the Russian letter I (`Иван` is Ivan)
and `ʖ` is the nose of the ( ͡° ͜ʖ ͡°) face. So they are read as S, N, J only inside a *run of letters* (a word, or
the part of it between symbols, digits and spaces) that has at least one Latin letter in it. Anything else is as it
was:

| name | before | now |
|---|---|---|
| `$ÂИʖĪ` | AII | **SANJI** |
| `Ca$h`, `$hadow`, `Bo$$` | CAH, HADOW, BO | CASH, SHADOW, BOSS |
| `ИARUTO`, `KAИEKI` | IARUTO, KAIEKI | NARUTO, KANEKI |
| `Иван Иванов`, `Dmitri Иванов`, `Иван_Ivanov` | IVAN IVANOV, DMITRI IVANOV, IVANIVANOV | the same |
| `$100`, `Zoro $ Luffy`, `Zoro( ͡° ͜ʖ ͡°)` | 100, ZORO LUFFY, ZORO | the same |
| `$Zoro$`, `$$Zoro$$`, `$ Zoro $` | ZORO | the same |

### Decisions on what your request did not say

- **A `$` at the end of a word is an S too**: `Pirate$` is now PIRATES (it was PIRATE), `Rich$` is RICHS. If you
  would rather ignore a `$` at the end of a word, say so (it is a two-line change).
- **A name wrapped in `$` on both sides is decorated with it**, like with hearts or stars, so those two are ignored
  as before (`$Zoro$` is ZORO). Consequence: `$ÂИʖĪ$` would be ANJI, not SANJI.
- **A Russian word with a Latin letter in the same word** (`Иgor`) reads the И as N. Words that are only Cyrillic,
  or that are next to a Latin word (`Иван Ivanov`, `Иван_Ivanov`), are as before.
- **Not added:** other look-alikes (for example `Я` for R). You reported these; one line each when you see another.

### Tested

`test_round7_poster_sanji.py` (not delivered), through the real `get_bounty_poster()` and the real poster generator
(only the Telegram profile photo is replaced): 80 checks; on the previous delivery 35 of them fail, now all pass.
- The poster says SANJI for `$ÂИʖĪ`: alone, with hearts or stars around it, written with combining accents, in lower
  case, with a last name, split over the first and the last name, and in a long name (bullets as for "Monkey D.
  Sanji"). Other stylised names: `$ANJI`, `Sanʖi`, `SaИji`, `ИARUTO`, `Ca$h`, `Bo$$` ...
- 217 Russian and Ukrainian names (as written, in capitals and in small letters), the prices, the face and the `$`
  decorations: the same as before.
- Every Unicode character (198,623 of them) on its own gives exactly what it gave; in the middle of a Latin word
  (`Ab?cD`) only `$`, `И`, `и` and `ʖ` change, and into S, N, n, J.
- 140,000 random names: with no Latin letter, or with Latin letters but none of the four, they are unchanged; with
  both, only the four characters change, one for one.
- Arabic and Devanagari names, compared pixel for pixel: `$ÂИʖĪ سیب` is drawn as `SÂNJĪ سیب`; `سیب $100`,
  `سیب Иван`, `سیب ♡ FARZIN` and 10 more are drawn exactly as before; the whole poster too; and when the native-script
  drawing fails, the fallback poster says SANJI.
- I rendered the real posters before and after and looked at them: before "A I I", now SANJI, the tail of the J is
  complete; the posters of `Иван Иванов`, `$Zoro$` and `Zoro( ͡° ͜ʖ ͡°)` are the same pictures, byte for byte.

The two poster tests of round 3, the 16 older suites and the tests of rounds 3 to 6 give the same results as before
(only the old `test_crew_disband` fails, as before).
**What I could not verify:** the poster on your server and in Telegram (here it is made with the same poster library
and fonts, with "portrait not available" instead of the profile photo), and the real account: I worked from the name
as it is in your message. Its characters give exactly the "A I I" of your screenshot, which says they are the same.

## Round 8 (Nov 12, corrected Nov 14): "Logs > Global Leaderboard Ranks" said "You are not authorized to view this item" to a former Legendary Pirate who is an Admiral now

**This section replaces the one of the previous delivery, which was wrong.** I had added Admiral and Rookie to the
log (their lines were listed, counted, and Rookie was the lowest rank in "Max rank"). You told me that the log is
only for ranks that appear in the leaderboard, and that an Admiral or a Rookie only has to be able to read the ranks
he had *before* he became one. Nothing of the previous change is left in the code: the Admiral and Rookie groups
of the log's legend and the `CASE` ordering in `LeaderboardUser.get_max_rank_attained` are gone.

What you asked: you were a Legendary Pirate and are an Admiral now, and since then the Global Leaderboard Ranks log
says "You are not authorized to view this item". An Admiral has to be able to see his previous global leaderboard
ranks, even though he cannot appear in the leaderboard any more.

### Why it refused

The list has one line for each global leaderboard you were in. For every line it first finds out which rank group the
line belongs to (the groups behind the "Only Pirate King", "Only Emperor" ... buttons), and a line that belongs to
none of them is answered with "You are not authorized to view this item". The check is made for every line of the
list, so one such line is enough to refuse the whole list, also the lines that are fine.

The log knows six groups: Pirate King, Emperor, First Mate, Supernova, Warlord and Legendary Pirate. The bot itself
writes a line that is none of them: when a Legendary Pirate or a Warlord loses the status (revoked through TgRest,
or its time ended, `reset_expired_special_rank_for_user`), his line in the *current* global leaderboard is turned into
**Rookie** at once, instead of waiting for the next leaderboard. For a Legendary Pirate who is made an Admiral and
whose status is revoked, the newest line becomes Rookie, and from then on the whole list refused. So it is not really
that Admirals are not in the leaderboard: it is that line. A Warlord whose term ended was refused the same way. The
original bot has the same six groups, so this does not come from the migration.

### The change

- `src/model/enums/Log.py`, `LeaderboardRankLog`: `LEADERBOARD_RANK_INDEXES` lists the six ranks that appear in the
  global leaderboard. `get_items()` only takes the lines with one of those ranks, so a Rookie or an Admiral line is
  not listed, not counted ("Total appearances" is the number of lines listed), and cannot refuse anything. The list
  has the lines the player had as Pirate King, Emperor, First Mate, Supernova, Warlord and Legendary Pirate, whatever
  he is now. A player who has only Rookie / Admiral lines gets the empty list and no Stats button (the Stats button
  is only there when the list has a line).
- `src/model/LeaderboardUser.py`: `get_max_rank_attained()` and `get_max_bounty_attained()` take an optional list of
  ranks, and the Stats page passes the same six, so "Max rank" and "Max bounty" are about the lines of the list.
  Without the argument they are exactly as in the original.

### Decisions on what your request did not say

- **The week in which a status ended is not in the log.** The line that the bot turned into Rookie is a Rookie line,
  so it is not listed, and that week is missing from the history (the weeks before it, as Legendary Pirate or
  Warlord, are there). The bot overwrites the rank of that line, so I cannot tell afterwards what it was. If you want
  that week to stay as Legendary Pirate / Warlord in the log, the bot has to remember the old rank when it turns the
  line into Rookie (a new column): say so.
- **"Max rank" is as before:** the lowest stored rank number wins, so the order is Pirate King, Emperor, First Mate,
  Supernova, Legendary Pirate, Warlord (also in the original bot).
- **The Stats page still has no line for Legendary Pirate** (only "Total appearances" counts it). As in the original.

### Tested

`test_round8_leaderboard_log.py` (not delivered), through the real handlers and log screens and the real models and
tables (in-memory SQLite; only Telegram is replaced), 26 checks. Players whose history is made the way the bot makes
it (the Rookie line comes from the real `reset_expired_special_rank_for_user`): a former Legendary Pirate who is an
Admiral, a Warlord whose term ended, a regular player with Rookie and Admiral lines only, and a player with no line.
They press Global Leaderboard Ranks, every numbered line, Stats and every "Only ..." button: the list opens, there is
no Rookie or Admiral line in it, every line opens with its week and rank, "Stats" gives a "Total appearances" that
matches the list and a "Max rank" and "Max bounty" taken from the listed lines, and no error is reported. Run on the
previous delivery (the wrong one) 10 of the 26 checks fail: it lists the Rookie and Admiral lines. Run on the one
before it, the list answers "You are not authorized to view this item", which is your message, and the suite stops
there.

**What I could not verify:** your real database. I cannot see which ranks your lines have; I reproduced the way the
bot makes the lines that the list refused (the Rookie that a lost status leaves). If the list still refuses after
this, tell me what you see. Not run either: MySQL and PostgreSQL (the tests use SQLite with the same tables; the new
condition is a plain `IN` list).

## Round 9 (Nov 14): button colours, Pirate King for a Warlord / Legendary Pirate who lost the title, and the group settings that need the bot's rights

What you asked, in the order of your message:

1. A Warlord or a Legendary Pirate who appeared in the last leaderboard and lost the title before the next one can
   become Pirate King directly, if the bounty is high enough, without being an Emperor first. For **one** upcoming
   leaderboard: if he is not Pirate King or Emperor in it, he loses the privilege in the next one.
2. Crew > Power-up: Level green, Abilities red; Level up green; Activate green.
3. Davy Back Fight list: a fight the crew won green, a lost one red.
4. Devil Fruit: Discard red, Shop green.
5. Predictions: won green, lost red; "+ Create" green.
6. Loans: a loan we gave green, a loan we got red, forgiven loans blue.
7. New World Pirates log: green for the pirates who can become Pirate King in the upcoming leaderboard.
8. Notification settings: Enable green, Disable red; and the three red category buttons (Davy Back Fight, Fight,
   Plunder, in your screenshot) colourless like the others.
9. The 📌 pin of the Leaderboard and Prediction features is turned on only if the bot can pin; if it cannot, the pin
   stays red and a popup says that the bot is not an admin / has no permission.
10. Auto delete: it is turned on in any case (a timer you pick is saved and green), and when the bot cannot delete
    messages a notice says that it will only delete its own messages, not the messages that triggered it.

### 1. Pirate King: a former Warlord / Legendary Pirate (`src/service/leaderboard_service.py`)

**Before:** the Pirate King is the highest-bounty New World player among those who were Pirate King or Emperor in the
previous leaderboard. A Warlord or a Legendary Pirate is not in the ranking while he holds the title (the leaderboard
shows him as Warlord / Legendary Pirate), so when the title ended he was no Emperor and could not be Pirate King
before he had been Emperor for one leaderboard.

**Now:** `get_pirate_king_candidates()` is the list of the players who can become Pirate King in a leaderboard made
at a given moment. In the **global** leaderboard it has, besides the Pirate King and the Emperors of the previous
leaderboard, the Warlords and Legendary Pirates of the previous leaderboard who are not one any more at that moment
(the term ended or was revoked). The usual requirements stay: New World, active, not arrested, not an Admiral,
bounty above 0, and the Pirate King is still the highest bounty among the candidates.

- **One leaderboard only, without any counter.** The next leaderboard is made from this one, where the player is
  First Mate, Supernova... (what he ranked as). Unless he became Pirate King or Emperor, he is no candidate any more.
  If he became Emperor he is one by the normal rule; if Pirate King, he is the "previous Pirate King".
- **How the bot knows that he appeared as Warlord / Legendary Pirate:** the line of the previous leaderboard says
  Warlord or Legendary Pirate, or Rookie (the line that `reset_expired_special_rank_for_user` leaves when the term
  ended after the leaderboard was made; no other code writes a Rookie line into a leaderboard).
- **A Warlord / Legendary Pirate whose term is still running when the leaderboard is made** is not a candidate (he is
  shown as Warlord / Legendary Pirate, as before), also if he was Emperor before.
- **Local (group) leaderboards are as before:** Warlords and Legendary Pirates exist only in the global one.
- `Warlord.get_active()` / `get_active_user_ids()` and `LegendaryPirate.get_active()` / `get_active_user_ids()` have
  an optional `at` (a moment). Without it they are exactly as before; with it they say who is still a Warlord /
  Legendary Pirate at that moment.

Decisions on what you did not say: a player who was made Warlord *after* the last leaderboard, and whose term ended
before the next one, has no privilege (he did not appear as Warlord in the last leaderboard, as you wrote); a
revoked title counts as lost; if the former Warlord is not the highest bounty among the candidates he is an
Emperor / First Mate by his bounty as usual.

### 2-6, 8. Colours

How a colour is chosen is explained in round 6 (`Keyboard(..., style=...)`; without `style` the button text decides).
New: `ButtonStyle.NONE` = no colour at all, not even the one the text would give. It is used only for the notification
categories: *Davy Back Fight*, *Fight* and *Plunder* were red because their **words** are on the bot's list of red
words (`button_style_utils.py`), not because somebody chose red; now every category button is colourless, in English
and in Persian.

| screen | change |
|---|---|
| Crew > Power-up (`screen_crew_powerup.py`) | Level green, Abilities red |
| Crew > Power-up > Level (`screen_crew_level.py`) | Level up green |
| Crew > Power-up > Abilities (`screen_crew_ability.py`) | Activate green |
| Crew > Davy Back Fight (`screen_crew_davy_back_fight.py`) | numbers: won green, lost red (from the crew's side, the same status as the line's emoji); not finished: colourless |
| Devil Fruit (`screen_devil_fruit.py`, `screen_devil_fruit_detail.py`) | Shop green (list and detail), Discard red |
| Predictions (`screen_prediction.py`) | numbers: won green, lost red (the lines that carry the won / lost emoji); "+ Create" green |
| Loans (`screen_bounty_loan.py`) | numbers: forgiven blue (either side), else a loan you gave green, a loan you got red |
| Settings > Notifications (`settings_service.get_toggle_keyboard`, `screen_settings_notifications.py`) | ✅ Enable green, ❌ Disable red; categories colourless |

### 7. New World Pirates log: who is green (`Log.py`, `leaderboard_service.py`)

A number is green when the pirate **can become Pirate King in the next leaderboard**, which is decided by the same
`get_pirate_king_candidates()` as above, for the moment the next leaderboard is made (`get_next_leaderboard_date()`,
from `CRON_SEND_LEADERBOARD`, as the time left from now so that it agrees with the bot's clock):

- the Pirate King and the 4 Emperors of the current leaderboard;
- the Warlords / Legendary Pirates of the current leaderboard whose term has already ended, **or ends before the next
  leaderboard is made** (the end date is known, so they are green at once, not when it ends);
- **not** a Warlord / Legendary Pirate whose term is still running then (he will be in the leaderboard as such), a
  permanent Legendary Pirate, an Admiral, an arrested or inactive player, or a player with no bounty.

Green means *can*, not *will*: the Pirate King is the highest bounty among the green ones. With no leaderboard in the
database nobody is green. The forecast cannot know about a term that somebody extends before the leaderboard.

### 9, 10. The bot's rights in the group settings

`src/service/group_service.py`: `get_bot_pin_right()` and `get_bot_delete_right()` ask Telegram what the bot is in the
chat and answer with the new `BotAdminRight`: GRANTED, NOT_ADMIN, NOT_GRANTED (an admin without that right) or
UNKNOWN (Telegram did not answer). `src/tg_compat/_types.py`: `ChatMember` has `can_pin_messages` and
`can_delete_messages`, filled from Telethon's `ParticipantPermissions` (the owner and the admins of a basic group
have both).

- **Pin** (`screen_settings_features.py`): turning a pin **on** needs GRANTED. Otherwise nothing is saved, the 📌
  button stays red and a popup (the kind you have to close) says which case it is: not an admin, an admin without the
  "Pin messages" right, or "I couldn't check my permissions right now" (UNKNOWN). Turning a pin **off** needs nothing
  and does not ask Telegram.
- **Auto delete** (`screen_settings_auto_delete.py`): a timer is always saved and shown green. If the bot is not an
  admin or has no "Delete messages" right a popup says that it deletes only its own messages, not the messages that
  triggered them, and what to give it. No popup when it has the right, when it is UNKNOWN (a wrong warning is worse
  than none), when you pick "Never", or when you only open the screen. Every pick without the right warns again.
- The popups are in English and Persian (`GRP_FEATURES_PIN_*`, `AUTO_DELETE_NOT_*`), each below Telegram's limit of
  200 characters.

Things to know: a bot has to be an **admin** to pin, even if the group lets every member pin, so "not an admin" is
"cannot pin". The Leaderboard pin is on by default (as before), so it is green in a group that never touched it
whatever the bot can do; the check is made when somebody turns a pin **on**. The wording is mine; change the five
texts if you prefer others.

### Tested

All through the real chain (`manage()`, the real screens and services, the real models on SQLite), only Telegram is
fake. 212 checks in 5 suites (not delivered), and a crawl:

- `test_round9_group_settings.py`, 91 checks: a group admin sends `/settings`, opens Features and Auto delete and
  presses the buttons the bot put there, with the bot as admin with the right, admin without it, not an admin, and
  Telegram not answering; the saved records, the colours, the popups (text, "alert", exactly one) in English and
  Persian, the pin that was turned off and on again, and that nothing asks Telegram when a feature is switched.
- `test_round9_bot_rights.py`, 24 checks: Telethon's real permission objects (admin with / without the right, owner,
  basic-group admin, member, not in the chat) through the real `_get_chat_member`, and the answers of the service.
- `test_round9_pirate_king.py`, 49 checks: the real `create_leaderboard_users` on real rows: a former Warlord and a
  former Legendary Pirate become Pirate King (also when the line says Rookie); a Warlord whose term runs and a
  permanent Legendary Pirate do not; the privilege is gone one leaderboard later; Emperors keep the old rule;
  arrested / Admiral excluded; local leaderboards unchanged. Then the real New World Pirates log as a boss: who is
  green (including a term ending a minute before / after the next leaderboard), and a **cross-check**: every pirate
  is given the top bounty and the leaderboard is made; those who become Pirate King are exactly the green ones.
- `test_round9_colours.py`, 22 checks: every colour of the table, read from the buttons the screens send.
- `test_round8_leaderboard_log.py`, 26 checks (see above).
- **Crawl** (not delivered): every screen reachable from /start (191, with a crew, fights, fruits, predictions, loans,
  leaderboards, a Warlord and a Legendary Pirate) for a captain, an Admiral and a plain player, before and after the
  change: no screen differs in text (apart from clock readings), in buttons or in errors; 32 button colours differ,
  all of them the ones above.
- **The same suites on the previous delivery** (zip 26), to see that they can fail: the colour suite fails 19 of its 22
  checks. The Pirate King suite fails 5 of the 22 checks that run before it stops, all of them results of the new
  rule (the former Warlord / Legendary Pirate is not made Pirate King, so the previous Pirate King stays one), passes
  the other 17, and then stops, because `get_pirate_king_candidates` does not exist there. The group
  settings suite (with the five popup texts read from the new files, since the old ones do not have them) fails 28
  checks: the pin is turned on without the right and there is no popup; it stops at the first auto delete popup, since
  there is none. The bot-rights suite tests code that did not exist, so it cannot start. Nothing is claimed here for
  the New World Pirates log, whose green numbers are new.

**What I could not verify:**
- How the colours look in your Telegram app (same `_with_style` as the colours that were already in the bot).
- The rights of the bot in a real group: I tested with Telethon's own permission objects, not with a live chat. It
  uses `get_permissions()`, like the other admin checks (see "Chat admin/membership checks" below).
- The 16 older suites and the tests of rounds 3 to 7 **could not be re-run**: they were lost when the sandbox was
  reset, and I did not rewrite them from memory. The crawl above is what I used instead to look for something that
  broke elsewhere; it found nothing.
- MySQL and PostgreSQL (SQLite with the same tables here).

## Round 10 (Nov 15): button colours, the Fight / Plunder statistics, Legendary Pirate in the leaderboard statistics, Warlord / Legendary Pirate from the moment of the appointment, and the loan legends

What you asked, in the order of your messages:

1. Crew: the **Leave** button is red (danger).
2. Every **📊 Stats** button is blue (primary).
3. Every **⬅** and **➡** page button is blue (primary). You first wrote ▶ for the right arrow and corrected it to ➡️
   (and the left one to ⬅️): the bot's buttons keep their glyphs, only the colour changes.
4. Fight and Plunder logs: the statistics said "Not enough data to generate statistics for this log" for players who
   have enough logs.
5. Global Leaderboard Ranks statistics: add "Appearances as Legendary Pirate".
6. Warlord and Legendary Pirate privileges apply **at once** when somebody is appointed (you: /status in a group showed
   no Warlord rank and no Warlord poster until the next global leaderboard had you in it).
7. In a group that has a local leaderboard, the Warlord / Legendary Pirate rank is shown over the local rank.
8. When the title ends: groups with a local leaderboard follow the local leaderboard rank; the bot's private chat (which
   shows the global leaderboard rank) shows Rookie.
9. Loan log: remove the 🟢 "Re-paid" and 🔵 "Forgiven" legends and their filters, add 🟡 Re-paid by you, 🟢 Re-paid to
   you, 🟣 Forgiven by you, 🔵 Forgiven by others, each with its filter.

### 1-3. Colours

| button | change | where |
|---|---|---|
| Crew > Leave | red | `screen_crew.py` |
| 📊 Stats (the one button of every log) | blue | `screen_logs_type.py` |
| ⬅ / ➡ at the bottom of every list (logs, loans, Devil Fruit, predictions, ...) | blue | `list_service.py` (`get_navigation_buttons`) |
| ⬅ / ➡ between the items, in the detail of an item | blue | `ListPage.py` (`get_previous_and_next_object_keyboard`) |

The page arrows are the one piece of code that every list uses, so "all" is all. Both arrows are on every page as before
(the pages go round).

### 4. Fight and Plunder statistics (`Fight.py`, `Plunder.py`, `Log.py`, `phrases_en.py`, `phrases_fa.py`)

**Why it said "Not enough data":** the statistics page is made from helper methods that return the most fought user,
the fight with the max belly won, and so on, each looking at the player **as attacker** and **as defender**. A player who
was never attacked, never attacked anybody, never won or never lost has nothing on one of the sides; the helpers then
returned `None` and the page crashed with an `AttributeError`. `screen_logs_type_stats` turns any `AttributeError` into
"Not enough data", so a bug looked like a lack of data. (This is also how the PTB original behaves.) Any player with an
empty side saw the message.

**Plunder was worse:** the "Max Impel Down sentence" line was built from an empty `Plunder()` (`sentence_duration` is
`None`) and crashed with a `TypeError`, which is not caught: the Stats button of the Plunder log failed for **every**
player, whatever he had.

**Now:** a side with nothing counts as 0, a line with nothing to show says **—** (a dash) and the rest of the page is
shown. The lines are filled by `Log.get_stats_item_belly()` and `Log.get_stats_name_count()`; the pieces of the lines are
the new `LOG_STATS_*` phrases (English and Persian). For a player who has everything the text is character for
character the one of the previous delivery (compared for four players). `Plunder.get_max_sentence` also ignores lost
plunders without a sentence. **Correction (round 11):** the "Max belly won / lost / stolen" lines of those pages have a
link inside a link, in the previous delivery as well as here, and they showed the address of the item as text: see
Round 11 for the cause and the fix.

The same flaw was in the statistics of **Challenges** (`Game.py`), **Doc Q** (`DocQGame.py`) and **Bounty Gift**
(`BountyGift.py`; a player who only gave or only received got "Not enough data"). Not on your list, same cause, same
fix.

### 5. Appearances as Legendary Pirate (`Log.py`, the two phrase files)

One line after the Warlord one, with the count and the percentage like the others. The total always counted the
Legendary Pirate appearances, so before this line the lines did not add up to the total.

### 6-8. Warlord / Legendary Pirate from the moment of the appointment

**Before:** the rank of /status was the **higher** of the appointment and the rank of the leaderboard line, and the poster
looked at the Pirate King line **before** the Warlord appointment. The Pirate King is the only rank that was above a
Warlord (the Legendary Pirate and the Admiral were above it already), so the code failed in exactly one case: **a
Warlord who is the Pirate King of a leaderboard at that moment**. He kept the Pirate King rank and poster until a
global leaderboard was made that had him as Warlord, and in a group with a local leaderboard (which lists Warlords with
a normal rank) the local Pirate King line stayed over the Warlord rank. That is what you described. The fight odds had
a gap of their own: the cap of the rank came only from the leaderboard line, so a Warlord / Legendary Pirate appointed
after the last leaderboard fought with the cap of a Rookie until the next one.

**Now:**

| the player is | rank shown (also for the poster, which is the player's own) | cap of the fight odds |
|---|---|---|
| Admiral | Admiral | his line's (as before) |
| Legendary Pirate (appointed) | Legendary Pirate | Legendary Pirate |
| Warlord (appointed) | Warlord | Warlord |
| none of them | the rank of his line: the local leaderboard of the group if it has one (Rookie if he is not in it), else the global one | his global line's |

The appointment wins over **any** line, global or local, Pirate King included. `get_highest_active_rank()` is now "the
special rank, else the leaderboard rank"; `get_boss_type()` asks for the Warlord before the Pirate King line;
`fight_get_odds()` takes the special rank over the line (not for an Admiral).

**When the title ends** (the end date passes, or it is revoked):

- a group with a local leaderboard follows the **local** line;
- the private chat and a group without a local leaderboard follow the **global** line. If that line still says Warlord /
  Legendary Pirate (it was made while he was one), it counts as **Rookie**. `reset_expired_special_rank_for_user` already
  relabelled such a line when the end came; `get_current_leaderboard_rank()` now gives the same answer if that job did not
  run (a restart, or an end while the bot was down);
- a line of another rank stays what it is. A Warlord appointed **after** the last leaderboard was made, who was an
  Emperor in it, is an Emperor again when the title ends, until the next leaderboard.

Decisions on what you did not say:

- The cap of the fight odds follows the rank, from the same moment (each rank has its minimum and maximum win
  probability). With the default settings a Warlord has 95 % and a Legendary Pirate 99 %, a Rookie 80 %. A Warlord who
  was Pirate King in the leaderboard (99 %) has 95 % at once, which is what the next leaderboard would give him. If you
  want the odds left out of this, say so and I put that part back.
- An Admiral who is also a Warlord / Legendary Pirate stays Admiral, and a player who is both a Legendary Pirate and a
  Warlord is a Legendary Pirate (as before).
- Nothing about the Pirate King who was **not** appointed, nor about local leaderboards (they still list Warlords and
  Legendary Pirates with a normal rank) has changed.

### 9. Loan log: legends and filters (`screen_bounty_loan.py`, the two phrase files)

The legend is now ⚪ Active, 🟡 **Re-paid by you**, 🟢 **Re-paid to you**, 🔴 Expired, 🟣 **Forgiven by you**, 🔵 **Forgiven
by others**. "Re-paid by you" is a loan you borrowed, "Re-paid to you" one you gave; "Forgiven by you" is a loan you
gave and forgave, "Forgiven by others" one you borrowed and was forgiven. Every legend is also a filter ("Only ..."), the
old 🟢 / 🔵 legends and their filters are gone, and a legend with no loans has no filter (as in every log). The emoji is
also the one in the line and in the detail of the loan. The colours of the numbers are the ones of round 9 (forgiven
blue, a loan you gave green, a loan you got red). The Persian wording is mine ("بازپرداخت‌شده توسط شما", ...): change
`BOUNTY_LOAN_LEGEND_*` if you prefer others.

### Noticed, not changed

These are in the PTB original and are not part of what you asked; say so and I change them:

- Challenges statistics: "Belly won" and "Max belly won" count the pot of the game (the stake of both players), "Max belly
  lost" counts half of it; "Draws" counts only the draws of the games you started.
- "Most fought user", "most plundered user", "most challenged user" and "most played game" use the biggest count in one
  role (as attacker, or as defender), not the total of both roles.
- The label of the Plunder statistics is "Belly stole".
- A Persian list header has an English "a": "انتخاب کنید a *وام* را از لیست زیر" (`determine_article` is asked for the
  English article of a Persian word in `list_service.py`).

### Tested

All through the real chain (`manage()`, the real screens and services, the real models on SQLite), only Telegram is fake.

- `test_round10.py`, **387 checks** (not delivered): the colours read from the buttons the bot sends (also on page 2 and
  3 of a 25-item log and in the detail of an item); the Fight and Plunder statistics for seven players with every kind of
  history (only attacker, only attacked, both, only wins, only losses, one single item), each page compared line by
  line with values worked out in the test from the rows (and a few by hand); the same for Challenges, Doc Q and
  Bounty Gift, and in Persian; the Legendary Pirate line (English and Persian); a Warlord and a Legendary Pirate
  who are Pirate King / Emperor in the global leaderboard, in the private chat, in a group without and with a local
  leaderboard (also with a local Pirate King), the rank text and the poster (frost + Warlord stamp / lightning + "do not
  engage"); the Admiral and the Pirate King that was not appointed, unchanged; titles that ended (global line Warlord,
  Legendary Pirate, Emperor, the expiry job); the fight odds for each case; the loan list for the lender and the
  borrower, in English and Persian: the emoji of each line, the legend, every filter one after the other and each loan
  opened.
- **The same test on the previous delivery (zip 27):** 264 of its 383 checks that run fail (the statistics pages show
  "Not enough data", or for Plunder crash; the Warlord who is Pirate King shows Pirate King; the fight odds; the old
  loan legends; the colours). The checks of the things that were **not** to change pass there too (the Admiral, the
  Pirate King that was not appointed). The four statistics pages the old code could make (players with both sides)
  are the same text on the new code.
- The 5 older suites, 212 checks: all pass. **Crawl** of the 191 screens reachable from /start (a captain, an Admiral, a
  plain player), before and after: the text differs only in the loan list (the legends and emojis) and in the Global
  Leaderboard Ranks statistics (one line more); the button colours differ on 20 screens (the arrows and Stats); no
  screen changed its error state (the crawl shows 2 errors, on the old code too, from the crawl's own invented data: a loan without a
  source and a Davy Back Fight without players).
- Python 3.11, 3.12 and 3.13 compile all the changed files; pyflakes shows nothing new; black (99 columns) finds no
  difference in the lines of this round and there is no new line over 99 characters.

**What I could not verify:**
- Your own case. I do not have your data, so I could not look at your account: the explanation above (you were the
  Pirate King of the leaderboard when you were appointed) fits all three things you saw, and it is the only case
  where the old code showed the wrong rank, but if your account was not a Pirate King at that time it is something
  else, and I need the rank you had and the date of the appointment.
- The appointments are made by your dashboard. I created the rows the way the bot reads them (`Warlord` /
  `LegendaryPirate` with an end date) and did not change `is_warlord()` / `is_legendary_pirate()`. A title that ends
  while the bot runs was tested through its state after the end and through `reset_expired_special_rank_for_user`, not
  by waiting for the scheduler.
- How the colours look in your Telegram app (the same `_with_style` as the colours that were already in the bot), and a
  real Telegram, MySQL or PostgreSQL (SQLite with the same tables here).
- As in round 9, the suites of rounds 3 to 7 are gone since the sandbox reset, and I did not rewrite them from memory.

## Round 11 (Nov 17): the Fight and Plunder statistics printed the address of the link and lost the name of the player; the names of players the bot can not mention were plain text

What you reported on Nov 16, with three screenshots (Fight, Plunder and Challenge statistics after round 10):

1. The links in the Fight and Plunder statistics do not render like the ones in the Challenge statistics.
2. The link has the username "@Onepiecebountybot" when the bot is @one_piece_bountybot.
3. "Most fought user" and "Most plundered user" are not a mention, "Most challenged user" is.

The first is a mistake of mine in round 10. The second is the same mistake seen from another side (nothing is wrong with the username). The third has a different cause, found while looking at the first.

### 1. A link inside a link (`Log.py`, `phrases_en.py`, `phrases_fa.py`)

**What you saw:** `Max belly won: ฿360,857,202 ([Amir)](https://t.me/onepiecebountybot?start=eyJh...)`: the amount cut in the
wrong place, a closing bracket, and the address of the item printed as text.

**Why:** the line was `[฿{amount} \({mention}\)]({address})`: "amount (player)" as **one link** to the item, and the player
inside it is a **mention, which is a link too** (`[Amir](tg://user?id=...)`). A link inside a link does not exist in
Telegram (the Bot API documentation says that entities other than bold, italic, underline, strikethrough and spoiler can
not contain each other). The compat layer's converter takes the first `]` as the end of the text of a link, so the link
became "฿360,857,202 ([Amir" (pointing to Amir), and what was left, `)](https://t.me/...)`, was printed as text. The
upstream PTB lines are built the same way; nobody saw it because those pages mostly said "Not enough data" (round 10, item
4). When round 10 made them work, **every Fight and Plunder page with a "Max belly" line had it**, in English and Persian.
(Challenges did not: the name there is a game, plain text, and a plain text can be inside a link.)

**The username:** nothing was wrong with it. The address of the item is `https://t.me/one_piece_bountybot?start=...` and
it was printed as text. In the markup of the bot's messages `_..._` is italics, so the two underscores were taken as
italic marks: Telegram showed "onepiecebountybot" with "piece" in italics (it is in your screenshot). The Challenge line
is a normal link: its address is hidden under the text, no underscore is ever read as markup.

**Now:** the link is on the amount only and the mention of the player follows it, outside the link:

| line | now |
|---|---|
| Fight: Max belly won / lost; Plunder: Max belly stolen / lost | `[฿amount](item)` then `(mention of the opponent)`: **changed** |
| Challenges, Doc Q, Bounty Gift: Max belly won / lost, Highest given / received | unchanged: a plain name (the game, the name of the user) stays inside the one link |
| Max Impel Down sentence, Max rank, Max bounty | unchanged |

`Log.get_stats_item_belly()` has a new parameter `mention` next to `name` (`name` is plain text and goes inside the link, a
`mention` goes after it). New phrase `LOG_STATS_ITEM_BELLY_MENTION` (English and Persian).

### 2. Players the bot can not mention (`src/tg_compat/_types.py`)

"Most challenged user: Soul" was blue and "Most fought user: ..." was black: the two lines are built by the same
`get_markdown_mention()`; the difference is the player.

**What happened for the players who showed as plain text:** `resolve_mentions()` believed the bot knew them and left their
mention in the text; Telethon, when it builds the message, could not build a mention for them and **silently deletes** a
mention it can not build (`_replace_with_mention`: `del msg_entities[i]`), so the name stayed plain: not blue, and not bold
either. The fallback `_mentions.py` was written for (the name in bold) never ran for them.

**Why it believed it:** `remember_access_hash()` stored the access hash of every user entity it saw, "min" users too.
Telegram sends some users as "min" (typically in the updates of groups): their hash is valid only inside the message they
were seen in, and Telethon itself refuses it (`utils.get_input_peer` does not accept a min user; neither the session nor
its entity cache keep one). It was in our cache and could not be used.

**Now:** `remember_access_hash()` ignores min users. A player the bot has only seen as a min user is treated like one it
has never seen: `resolve_mentions()` tries a live lookup and, if it fails, writes the name in **bold**, as `_mentions.py`
always said. `ensure_resolvable_peer()` (the check before a private message) stops counting such a hash too: a message to
such a player is stopped before the send as "can not be reached" (the case the callers already handle), instead of
failing in the send.

**What this does not do: it does not make those players clickable.** A mention needs an access hash that Telethon can
use, and the bot has none for them. They show in **bold** until the bot sees them again as a full user. A player who has
written to the bot privately can be found by id (Telethon has a fallback for bots, `users.getUsers` with hash 0, see
`get_input_entity`), so asking such a player to open the bot and press Start is the thing that is expected to work; I could
not test it against the real Telegram.

**What changes everywhere:** the same `resolve_mentions()` runs for every message, so those players are now bold where they
were plain text, in leaderboards, logs, notifications, all of them.

**An option I did not take:** for a player who has a public @username, a link `t.me/username` is clickable without any
hash. But the username in the database can be old (a username that was released can belong to somebody else), and the link
would open the wrong person. Say so if you want it.

### Why round 10 did not catch it

`test_round10.py` compared the MarkdownV2 text of the page with an expectation made with the same structure: it checked
that the page was what the code said, not what Telegram shows. The sentence of round 10, "for a player who has everything
the text is character for character the one of the previous delivery", was true and no comfort: the previous text had the
same flaw. (Section 4 of round 10 has a pointer to this one.)

The new `test_round11.py` (not delivered, 163 checks) sends every statistics page through the **real** compat layer
(`Bot._prepare_text`: `resolve_mentions` and the markdown to HTML conversion) and **Telethon's own message parser** (the
one `send_message` / `edit_message_text` use, with the step that drops a mention). Only the lookup of users is fake. It
checks what is shown (no `](`, no square bracket, no address, no backslash, nothing italic), what each entity covers (the
amount is **one** link to the item, with the underscores of `one_piece_bountybot` in its address; the player is a mention
or bold, never plain), in English and Persian, with players of every kind (one the bot can mention, one it has only a min
hash of, one never seen) and names with `_`, `.`, `-`, brackets and letters outside the BMP.

### Tested

- `test_round11.py`: 163 checks pass. **On the previous delivery (zip 28), 75 of the 163 fail**: the garbled text, the
  italic "piece", the swallowed mention, the plain name of a min player. It reproduces your screenshots: `฿360,857,202
  ([Amir)](https://t.me/onepiecebountybot?start=…)`, "piece" in italics, a black "Most fought user".
- All 34 statistics pages of the round 10 test (both languages) through the same path: on the previous delivery the 16
  Fight and Plunder pages show the broken text, now none does.
- The crawl of the 191 screens (a captain, an Admiral, a plain player), before and after: no difference in any text, button
  or colour. Through the real renderer, none of the 191 screens shows markdown syntax or an address as text, even with every
  mention kept.
- `test_round10.py` (387 checks, the expectation of the Fight and Plunder lines changed to the new form) and the 5 older
  suites (212 checks): all pass. Smoke test passes. Python 3.11, 3.12 and 3.13 compile the changed files; pyflakes and black
  show nothing new, and there is no new line over 99 characters.

**What I could not verify:**

- How it looks in your Telegram app: the test goes up to the message Telegram receives (text and entities), and only the
  real Telegram can show the picture.
- Why the bot has no usable hash for the players of your screenshot (Amir, HesamUNT and the two "most" players). The min
  user explanation reproduces your screenshot exactly (same visible text, same entities) and is the only one I found in
  Telethon's code, but I can not see the session of your bot. If, after this, a player who has written to the bot privately
  is still bold, tell me which one: the bot logs `tg_compat: user <id> is not resolvable` for it.

## Round 12 (Nov 17 to Nov 20): the Reddit posts as rich messages, a Reddit Post setting, posts from other subreddits when there is nothing new, videos with sound and subtitles, spoilers, and posts from a link

> **Round 13 changed parts of this section (see Round 13 below).** The posts are sent over MTProto with Telethon, not over the
> HTTP Bot API (so part 5 and `TELEGRAM_BOT_API_URL` no longer apply). The description is in a "Show Description" block that
> closes, not in a quote with the subreddit as its author, and it can have 32,768 characters, not 3000 (so the layout and what is
> said of the description here are the old ones). The button says "Reddit Post Link" and its colour (primary or danger) changes with every post. There is no #Reddit line any more.
> Everything is uploaded from files (the media "by address" is not used any more), and a Telegram timeout no longer marks a post
> as seen. The pictures and videos of a post are one under the other, each whole, not a slideshow; the subtitles of a video are written on its
> picture, not a separate track; a GIF is sent as a GIF; a post that shares a YouTube video is sent as the video; and the flair of the post is a
> button under the title (all in Round 13). The rest of this section (the setting, the other subreddits, the spoilers and the posts from a link) holds.

What you asked, in the order of your messages (Nov 17 with the screen recording, Nov 18 with the two later ones):

1. A **Reddit Post** on / off option in the Features settings of the support group.
2. When r/onepiece and r/memepiece have no new post at the time of a Reddit post, post one from r/OnePiecePowerScaling or
   r/onepiecetheories (you corrected the second name: it is **r/onepiecetheories**).
3. Videos that arrive as GIFs: send them as videos.
4. The videos have no audio track and no subtitle tracks; on Reddit they have both.
5. Text, images, media or description hidden by a spoiler on Reddit: hide them with Telegram's own spoiler.
6. Send the description / caption of the post too (the bot sent only the title and the media).
7. Send the post as a **rich message**: the title in H1 and bold, no link; the media below it (several: a slideshow that you
   swipe, like the Robin and Boa pictures of your video); below the media the description in a quote; `#Reddit`; one
   centred button, "Reddit post link", that opens the post. A post with no media is posted without media.
8. The button is the plain one of your screenshot (no colour, no icon).
9. When somebody sends a link to a post of the four subreddits in the support group and the Reddit Post setting is on, the
   bot downloads the post and posts it.
10. The author of the quote is the **subreddit**, linked to it, and not the user who posted (this replaces the
    `u/<username>` of your first message).

### What a post looks like now

```
# **Title of the post**                  heading 1, bold, not a link

[ photo / video / GIF ]                  several of them: one slideshow
                                         (covered by a spoiler when Reddit says so)

 | Description of the post               in a quote (all under a spoiler when Reddit's is)
 | r/onepiece                            the author of the quote: the subreddit, linked to it

#Reddit

          [ Reddit post link ]           centred, opens the post
```

- The title is the one thing that is never hidden: Reddit shows the title of a spoiler post as well.
- A post with no description has no quote (a quote needs a text, and I could not check that Telegram takes an empty one).
  The linked subreddit is then in a line of its own, where the author of the quote would be.
- A post that shares a page (a link post) shows the address of the page in the quote. A cross-post has the media and the
  text of the original post (the cross-post itself has only a title).
- A description longer than **3000** characters (`REDDIT_POST_MAX_DESCRIPTION_LENGTH`) is cut at the end of a paragraph, a
  sentence or a word, with `…`; the button is how to read the rest.
- The button opens the address of the post on reddit.com (before, the title was a link to the short `redd.it/...` one).
- The description is Reddit's markdown turned into Telegram's formatting: bold, italic, strikethrough, code, links,
  superscript, headings (bold), bullet and numbered lists, quotes (italic), code blocks, simple tables (as text).

### 1. The Reddit Post setting (`Feature.py`, `group_service.py`, `screen_settings_features.py`, the two phrase files)

**Where:** Group settings > Features of the main group (`MAIN_GROUP_ID`), in its general chat. It is a *restricted* feature
like Message Filter: no other group shows it, and the topics of the main group do not either (the posts go to the general
chat, so a switch in a topic would change nothing). **Look:** "Reddit Post" (English), "پست ردیت" (Persian), green when on
and red when off like the other buttons.

**Default: on**, so nothing changes until somebody turns it off. Like every feature it is stored only when it differs from
the default (a `GroupChatEnabledDisabledFeature` row means "off"), so there is nothing to migrate.

**What it turns off:** the two Reddit post timers (`REDDIT_POST_ONE_PIECE`, `REDDIT_POST_MEME_PIECE`): they run at their
times as before and return at once, without even connecting to Reddit. And the posts from a link (section 6). Turning it on
again needs nothing else. `main_group_feature_is_enabled()` reads it (a main group that the bot has never been in has the
default of the feature).

### 2. When there is nothing new (`reddit_service.py`, `Environment.py`)

**Order:** the subreddit of the timer, then the other of the two main ones, then the fallback ones, r/OnePiecePowerScaling
and r/onepiecetheories, **in a random order every time**. In each subreddit: the first of its 10 hot posts that is not
stickied, not NSFW, not taken down and not posted already. The first one found is posted and the run ends.

- `REDDIT_FALLBACK_SUBREDDITS` (default `OnePiecePowerScaling|onepiecetheories`, names separated by `|`, an `r/` in front is
  taken away). The two main ones keep their variables (`REDDIT_ONE_PIECE_SUBREDDIT`, `REDDIT_MEME_PIECE_SUBREDDIT`).
- **My reading of "the two subreddits":** r/onepiece and r/memepiece together. A timer looks in its own subreddit, then in
  the other one, and only then in the two fallback ones. If you want each timer to go to the fallback ones straight away,
  say so: it is one line.
- **The bot now remembers the last 200 posts it posted (it was 20).** With four subreddits looked through in turn, their hot
  posts are about 40, and 20 would let old ones come back as new.
- A post that a moderator or the user took down is skipped (new; NSFW and stickied were skipped before).
- If Reddit fails for one subreddit (a wrong name, a ban, Reddit down), the next one is tried. If nothing was posted and
  Reddit did fail, the first error is raised as before.
- If a subreddit has nothing new (all its hot posts were posted) and the others neither, nothing is posted, as before.

### 3. Videos: why there was no sound, and why some were GIFs (`reddit_media_utils.py`)

**Why:** Reddit keeps a video in **separate files**: the one the bot downloaded (`fallback_url`, `DASH_720.mp4`) is only the
picture; the sound and the subtitles are other files. So the file the bot sent had one video track and nothing else: no
audio track, no subtitle track. That is the cause of what you saw in the tracks, and it also fits the GIFs: Telegram plays
a video with no sound like a GIF (I could not look at Telegram's side of it from here).

**Now**, for a video (not a Reddit GIF), `prepare_reddit_video()` makes one mp4 with ffmpeg, **copying** the streams (no
re-encoding: a few seconds, no CPU), in this order:

1. **The playlist of the video** (`HLSPlaylist.m3u8`): the best quality that fits in Telegram's limit, its default audio,
   and **every subtitle** of the playlist, each as a soft subtitle track (`mov_text`) with its language. (Reddit lists the
   subtitles in the playlist only when the address has `f=subsAll`; the bot adds it.)
2. If that does not work, **the files next to the video**: `DASH_<height>.mp4`, the audio (`DASH_AUDIO_128.mp4`,
   `DASH_AUDIO_64.mp4`, `DASH_audio.mp4`, `audio`) and the captions (`wh_ben_en.vtt`), lower qualities when the first is too big.
3. If neither works, or there is no ffmpeg: the picture alone, **as before**, with a WARNING in the log that says what failed.

The file has `faststart` (it plays while it downloads). If ffmpeg cannot take the subtitles, the video goes with sound and
without them (WARNING). Reddit GIF loops (`is_gif`) and real `.gif` files go as animations; they have no sound to put in.

- **Limit:** Telegram takes 50 MB from a bot (the bot works with 48). The qualities that fit are tried (3 at most); a video
  that is too big in all of them, or that Reddit no longer has (403 / 404 / 410), is left out of the post and **the rest of
  the post is sent** (title, description, button). A temporary failure (Reddit or Telegram not answering) does not mark the
  post as seen, so it is tried again at the next run (at most 2 failures per run).
- Videos are always **uploaded** (Telegram can not take the sound and the subtitles from an address); pictures and GIFs go
  by address when Telegram can take them from Reddit, and uploaded when it can not (see section 5). A picture that is
  uploaded is shrunk first if it is over 9 MB, or if its width and height add up to more than 9800 (Telegram's limits).
- **New dependency: `imageio-ffmpeg`** (in `requirements.txt`). The bot uses the `ffmpeg` of the system when there is one,
  and the one of this package when there is not (`IMAGEIO_FFMPEG_EXE` points it to another binary). The Dockerfile of the
  project has no ffmpeg; the package fetches one for the platform it is installed on. **Size:** the wheel is about 65 MB and
  the installed binary about 165 MB (what I tested). If that is too much for your host, `apt-get install -y ffmpeg` in the
  Dockerfile does the same (and `imageio-ffmpeg` can then be taken out of `requirements.txt`).

### 4. Spoilers

A post marked as a spoiler on Reddit (also when it is the original post of a cross-post) goes out like this:

- every photo, video and GIF has Telegram's spoiler cover (`has_spoiler`), in a slideshow too;
- the **whole description** is under one spoiler, and so are the caption of a gallery picture and the address of a link post;
- the title stays in the open (above).

And a spoiler **inside** a description (`>!hidden!<` of Reddit) becomes Telegram's spoiler on exactly that text. A spoiler
must never be shown by mistake, so: one that Reddit's text opens and does not close, or one that goes over a blank line
(which Reddit would not take as a spoiler), is hidden up to its end; and a description that is cut in the middle of a
spoiler is cut with the spoiler closed. If the whole post is a spoiler, one cover is enough and there are no spoilers
inside spoilers.

### 5. How the message is sent (`rich_message_utils.py`, `reddit_service.py`)

> **Replaced in Round 13:** the posts go over MTProto (Round 13, parts 1 and 2). This is how it was in zip 30.

**Rich messages can only be sent through the HTTP Bot API** (`sendRichMessage`); Telethon, which the rest of the bot uses
(MTProto), has no way to send them. So this part of the bot calls the Bot API with `requests` in a thread (the bot does not
stand still while a video is uploaded) with the `BOT_TOKEN` it already has. Replies and topics (`reply_parameters`,
`message_thread_id`) are supported, since the link feature needs them.

- `TELEGRAM_BOT_API_URL` (default `https://api.telegram.org`): only change it to use a Bot API server of your own. It has to
  be a **Bot API 10.3 or newer**: rich messages came with 10.1, the blocks that are sent here with 10.2 and the button block
  ("Reddit post link") with 10.3. api.telegram.org is 10.4 (Nov 9, 2026).
- **The bot token is never logged or kept.** The Bot API address has it in it, and `urllib3` writes that address to the log
  at DEBUG level, so its logger is kept at WARNING; every error is cleaned of the token and raised without the original
  one. (A test with the log at DEBUG found the token in it before this was done.)
- Errors become the bot's usual ones: 429 > `RetryAfter`, 403 > `Forbidden`, 400 / 404 > `BadRequest`, 5xx and a connection
  that fails > `NetworkError`, a read timeout > `TimedOut` (Telegram may have sent it: the post is marked as seen, not
  sent twice).

**Three ways to send a post**, each one only if Telegram refused the one before (`BadRequest`):

1. The rich message, pictures and GIFs **by address** (Telegram takes them from Reddit), videos uploaded. (A post with
   nothing to take by address, like a post with no media or only videos, starts at the next one.) A refusal is a WARNING.
2. The rich message with **everything uploaded** (the pictures downloaded, shrunk if needed).
3. **The old form**, as before the rich messages: the title as a link, `Posted by u/<user> on r/<subreddit>`, the first
   media, and no description. A spoiler post goes without media in this form, which cannot hide it. So if Telegram refuses
   the rich message in every way (a block it does not take, a Bot API too old), the post is still sent rather than lost,
   and the log shows an ERROR with the reason (it reaches Sentry).

What happens to a post that fails: Telegram says no for a reason that will not change (`BadRequest`) > marked as seen, so it
does not come back at every run; a network failure or Reddit not answering > not marked, tried again next time (2 failures
stop the run); `RetryAfter` stops the run; anything else Telegram says (the bot was removed from the group...) is raised as
before. The post is remembered with its `message_id` as before (`RedditGroupPost`).

### 6. Posts from a link (`manage_message_links` in `reddit_service.py`, called from `group_chat_manager.py`)

When somebody sends in the **main group** a text message with a link to a post of the **four subreddits** (r/onepiece,
r/memepiece, r/OnePiecePowerScaling, r/onepiecetheories), and the Reddit Post setting is on (and `ENABLE_REDDIT_POSTS`, the
variable that already switches the Reddit features), the bot gets the post from Reddit and posts it as the rich message above
**as a reply to the message with the link** (in the same topic).

- **Links it understands:** `reddit.com/r/<sub>/comments/<id>/...` (any `www`, `old`, `np`, `m`), `reddit.com/comments/<id>`,
  `reddit.com/gallery/<id>`, `redd.it/<id>`, and the share links of the apps (`reddit.com/r/<sub>/s/<code>`, which Reddit
  turns into the post). Links hidden behind words are found too. A link to a **comment**, to a subreddit, a user, a picture
  or a look-alike address is not a post link and is left alone.
- **Silent when there is nothing to do:** a link of another subreddit, a dead, private or banned post, an NSFW or taken-down
  post, a link in a command, a message of a bot, a Reddit Post setting that is off: no answer and nothing in the log above
  DEBUG (a link that people send by mistake must not fill the log or Sentry). A Reddit failure that is not a dead link is a
  WARNING; missing Reddit credentials an ERROR.
- **Limits:** 3 links per message (more are ignored, and a message with several links gets its posts one after the other);
  the same post asked twice at once is fetched once; the messages are served 2 at a time, and 10 at most are being served or
  waiting in total (the links of the ones after that are ignored until there is room). The work runs in the background, so
  a long video does not hold up the messages of the group.
- **A post that the timer posted already is posted again** when somebody sends its link (they asked for it); a stickied post
  is fine (the timers skip those). A post posted from a link is remembered like the others, so the timers do not repeat it.
- **Not looked at:** the caption of a photo or a video (only text messages), and the messages of an anonymous admin or of a
  channel (the message handler of the bot stops those before this: nobody knows who sent them).
- A bug in this hook can not stop the message from being handled: it is caught and logged as an ERROR, and the message goes
  on as it did before.

### Files

| file | what |
|---|---|
| `src/service/reddit_service.py` | the timer flow (setting, subreddits, fallback, remembered posts), the three ways to send, the error policy, the link feature |
| `src/utils/reddit_post_utils.py` (new) | reads a post (title, media, description, spoiler, cross-post, link post), builds the blocks of the message, finds the post links in a text |
| `src/utils/reddit_markdown_utils.py` (new) | Reddit markdown to rich text, spoilers kept closed, the cut of a long description |
| `src/utils/reddit_media_utils.py` (new) | the video (playlist or files + ffmpeg), pictures, GIFs, the ffmpeg to use |
| `src/utils/rich_message_utils.py` (new) | the blocks and the rich text, `sendRichMessage` over HTTP, errors, the token |
| `src/utils/image_fetch.py` | `fetch_to_file(quiet=True)`: a file that may not be there is a debug message, not a WARNING |
| `src/model/enums/Feature.py` | `REDDIT_POST = 17`, restricted |
| `src/service/group_service.py` | `main_group_feature_is_enabled()` |
| `src/chat/group/screens/screen_settings_features.py` | the button is not in the topics |
| `src/chat/group/group_chat_manager.py` | calls the link feature for the main group |
| `resources/phrases_en.py`, `resources/phrases_fa.py` | `FEATURE_REDDIT_POST` |
| `resources/Environment.py` | `REDDIT_FALLBACK_SUBREDDITS`, `REDDIT_POST_MAX_DESCRIPTION_LENGTH`, `TELEGRAM_BOT_API_URL` |
| `constants.py` | `REDDIT_BASE_URL` |
| `requirements.txt` | `imageio-ffmpeg>=0.5.1` |

Nothing changes in the database (no new table or column). New environment variables are all optional (defaults above).

### Tested

Five new test files (not delivered, **506 checks**), and every message they build is also checked field by field against
the types of Bot API 10.4 (Telegram's own description of the API: required fields, types, allowed values):

- `test_r12_pure` (140): Reddit markdown to rich text (every kind of text above, spoilers open, unclosed and cut), the layout
  of the message for every kind of post, the parser of links, the reading of posts (galleries, cross-posts, link posts).
- `test_r12_botapi_client` (34): the sender against a fake Bot API server (form fields, uploads, reply and topic, every
  error code, the token never in a log, an error or a variable, also with the log at DEBUG).
- `test_r12_service` (90): the bot's real models on SQLite, a fake Reddit (real `asyncpraw` objects) and a fake Bot API: the
  setting (the Features screen, colours, the row only when off), the order of the subreddits and the fallback, the
  remembered posts, skipped posts, Reddit failing, the three ways to send, the error policy.
- `test_r12_links` (94): the link feature through the real handler of the group: every kind of link, groups and topics,
  replies, the setting off, commands, bots, the limits, share links, dead links and the level they are logged at.
- `test_r12_media` (148): **real ffmpeg** (the system one 6.1.1, and also the one of `imageio-ffmpeg`, 9.0.2) with a fake
  `v.redd.it` that serves real HLS and DASH files: the mp4 that comes out has the video, the audio and every subtitle
  track with its language (read back with ffprobe); and every failure (no ffmpeg, no playlist, a missing piece of the video,
  no audio, no subtitles, too big, gone, a failure that goes away), pictures that need shrinking, GIFs.
- **Mutation testing** of the link code (25 deliberate bugs) and of the media code (27): all were caught except one that is
  not a bug (the explicit `aac_adtstoasc` filter, which ffmpeg adds by itself).
- **Bugs the tests found in my own code, before delivery:** the bot token in the DEBUG log of `urllib3`; ffmpeg skipping
  a missing piece of the playlist **without failing** (a video with a hole in it, now detected and sent another way); a
  wrong count of subtitle tracks after a retry; and probes of optional files that would have flooded the log and Sentry.
- The crawl of the 191 screens, before (zip 29) and after: no difference in any text, button, colour or error. (The same 2
  screens fail in both: rows that the crawl invents with a field missing, a loan without a source and a Davy Back Fight
  without a player. Not touched by this round.)
- `test_round10.py` (387), `test_round11.py` (163), the 5 older suites (212) and the smoke test: all pass, in the same
  final run as the new ones (13 suites, 0 failures). Python 3.11, 3.12 and 3.13 compile the changed files; black and
  pyflakes show nothing new, and there is no new line over 99 characters.

**What I could not verify:**

- **Real Telegram.** The messages follow the documented fields of Bot API 10.4 and a fake server took them, but I could not
  send one to Telegram from here. So I do not know for sure that Telegram accepts every message (a quote with only a credit,
  a slideshow with many pictures, a spoiler cover inside a slideshow, a reply inside a topic), nor how it looks in the apps
  (the H1, the centred button, the linked author of the quote). If Telegram refuses a message, the ways of section 5 send
  the post anyway (in the old form at worst) and the log says why: please send me that log line if you ever see it.
- **Real Reddit.** The names it uses (the playlist, the `DASH_*` and audio files, the `f=subsAll` parameter, the `wh_ben_en.vtt`
  captions, the fields of a post) are the ones that Reddit and `asyncpraw` use, but I could not reach Reddit from here. If
  Reddit serves a video differently, it falls back to the picture alone with a WARNING that says what failed.
- **Subtitles in Telegram's player.** The mp4 has the subtitle tracks (checked with ffprobe), as Reddit's video has. I do not
  know if Telegram's apps show a way to turn them on: as far as I know their player has none for the tracks of an mp4. If you
  see the sound but no subtitles, that is why, and the alternative (burning the subtitles into the picture) costs time and
  CPU, so I did not do it without asking.
- **A video that has no sound on Reddit** has no audio track after this either, so Telegram may still show it as a GIF. (A
  silent audio track would change that; say so if you see it.)
- **ffmpeg of `imageio-ffmpeg`** was run on Linux x86-64 only. On another platform pip installs another binary that I did not
  test.
- A video that is over 48 MB in every quality is left out of the post (the rest is sent).

## Round 13 (Nov 20 to Dec 2): the Reddit posts over MTProto with a "Show Description" block, FastTelethon + cryptg + uvloop, a faster /status, the poster names, and the media of the Reddit posts

This is zip 32: **all the files that changed against zip 30**, so it replaces zip 31 (it has everything that zip 31 had, and what you asked after it: items 6 to 16 below). **It changes parts of Round 12**: see the note at the top of Round 12. **Round 14 (zip 33) undoes or changes parts of it**: 7, 10, 11, 12, 13 and 14 say so where they are.

What you asked, in the order of your messages:

1. (Nov 20, with the log lines `Timed out calling sendRichMessage of the Bot API`) The Reddit posts were not arriving, not even the
   ones of the timer. "Why use the Bot API when Telethon uses MTProto?" (and Telethon 1.46 is out).
2. (Nov 21) A rich message can have 32,768 characters: why 3000, and why a cut description? Remove the quote and the subreddit name
   (it isn't a quote, so it has no author), use a **Show Description** block, make the description look as good as it can inside it,
   and change the colour of the button with every post.
3. (Nov 21) Use cryptg, FastTelethon and uvloop wherever possible (the bounty poster upload and more); uvloop for the speed of the messages.
4. (Nov 22) What I called a "fast upload" was not what you asked for: it is **FastTelethon, the gist of painor**. And /status takes
   5 to 8 seconds while the other commands answer in 2.
5. (Nov 22) The poster name "𝙼𝙾𝙽𝙺𝙴𝚈 .D ʟᴜғғʏ ツ": show a character if the poster can draw it, otherwise leave it out completely (the
   ツ was spelled out), and where is the F of LUFFY?
6. (Nov 26, after zip 31 was sent) No #Reddit line in the post: removed.
7. (Nov 26) /status: the wanted poster is cut at the top and bottom in a private chat (screenshot) and fine in groups: "mind explaining?".
   (Nov 27) "I see, then try if anything is possible to make it display correctly even with the daily reward quote."
8. (Nov 26) A Reddit post with 5 pictures: the bot sent 4. (Nov 27) A post with 2 pictures was sent with no media at all, and the log
   has `HTTP Error 404` for each of its pictures.
9. (Nov 26) A post that shares a YouTube link, which Reddit shows as a video: the bot sent the link. Download the video and upload it instead.
10. (Nov 26) A "GIF" on Reddit that the bot sent as a video: send it as a GIF.
11. (Nov 26) A screen recording that is stuck after a few seconds. And the subtitles must be hard (written on the picture), not soft.
12. (Nov 26) The pictures and videos are not shown whole in the message, only when they are opened, so the text of a subtitle can't be read.
13. (Nov 26) The button with the link of the post had the colour `success`: you only said primary and danger.
14. (Nov 26) The tag of the post (its flair) below the title, if Reddit gives it; as a button like the New and Beta ones of your video, with
    the name of the tag (Discussion); pressing it says "this is a discussion post"; any of primary, success and danger, never colourless.
15. (Nov 26) A video of 1 minute 12 seconds that the bot uploaded with only 4 seconds.
16. (Nov 27) "Why didn't these errors come in my error log chat?"

### What a post looks like now

```
# **Title of the post**              heading 1, bold, not a link

[ Discussion ]                       the flair of the post, if it has one (see 14): a small coloured button.
                                     Tapping it says "this is a discussion post" at the top of the chat

[ picture / video / GIF ]            each one whole, one under the other (see 12); all under Telegram's spoiler
                                     when the Reddit post has one

> Show Description                   a block that opens and closes; it arrives closed. The description is
                                     inside it, formatted like on Reddit (see 3)

          [ Reddit Post Link ]       centred, opens the post on Reddit; primary or danger, changing with every post
```

- No quote, no subreddit name, no username: it is not a quote, so there is no author. No #Reddit line either (Round 12 had it).
- A post without a description has no "Show Description" block. A post without media is title, block and button.
- A post that only shares a page (a link post) has the address of the page between the media and the block, not inside the block,
  where it would be hidden. When it shares a video that the bot downloaded (see 11) the video is in the message and the address is not.
- A post with a spoiler: its media, its description and the address of its page are under Telegram's spoiler. The title is not.
- The button says **Reddit Post Link** (it said "Reddit post link").

### 1. The posts go over MTProto, with Telethon (`rich.py`, `_bot.py`, `rich_message_utils.py`, `reddit_service.py`, `requirements.txt`)

You were right: Telethon 1.45 and later has the rich message in its own TL types (`InputRichMessage` in `messages.SendMessage`, the
`PageBlock*` and `RichText*` ones), so Round 12 did not need the HTTP Bot API.

- `rich_message_utils.py` and `reddit_post_utils.py` still write the message as the same list of blocks (dicts; only the way of writing
  them down is the one of the Bot API documentation). `src/tg_compat/rich.py` turns them into Telethon's TL objects and sends them
  with the connection the bot already has. No HTTP call to the Bot API is made any more (the `requests` call that carried the bot token
  is gone), and `TELEGRAM_BOT_API_URL` is removed (it is not read: take it out of your environment if you set it).
- **Everything is uploaded from files**, pictures, videos and GIFs (the "media by address", where Telegram is asked to fetch from
  Reddit, is gone). A video needs its size and duration with MTProto: `probe_video` in `reddit_media_utils.py` gets them with
  ffmpeg (no ffprobe needed). A video of more than 48 MiB is still left out, as in Round 12.
- The uploads go through the FastTelethon client (section 4). The request that sends the message waits 120 s and is made twice
  with the same random id, which Telegram does not send twice.
- `requirements.txt`: `Telethon>=1.45,<2.0` (1.45 is the first with the block of buttons). pip takes the newest below 2.0, which
  is 1.46.0 today. With an older Telethon the bot still starts: `check_telethon_supports_rich_messages()` makes the rich message
  fail as a BadRequest and the posts go the old way (see 2).

### 2. Why the posts of the timer did not arrive, and what is done now (`reddit_service.py`)

What your log shows: three posts, one after the other, `Timed out calling sendRichMessage of the Bot API`. **In zip 30 a Telegram
timeout counted as a failure and also marked the post as seen** (so that a post that Telegram may have sent is not sent twice). So
each of the three posts was lost for good, the next run took the next post, and it timed out the same way: no post of the timer
arrived. Why the Bot API timed out from your host I cannot tell from here. Over MTProto that way is not used any more, and the
policy is changed so that one timeout does not lose a post:

- The ladder for a post: the rich message (the whole description, then 8000 characters of it, then 3000, if Telegram refuses the
  longer one; the files that were uploaded are used again) -> if Telegram refuses it, the post as the bot sent it before the rich
  messages (media with a caption, or text; **a post with a spoiler is never sent with its media that way**) -> if that is refused too,
  the post is marked as seen, so it is not tried on every run.
- Telegram not answering: the post is **not** marked as seen. It is tried again in the next run, and given up after
  `MAX_TIMEOUTS_PER_POST = 2` timeouts. The price is that a post that Telegram got but did not answer for could be sent twice;
  I chose that over losing the posts of the timer.
- `MAX_TELEGRAM_FAILURES_PER_RUN = 2`: after two failures in a run (Telegram or Reddit not answering, counted together, as before) the
  run stops. A flood wait stops it at once. A Forbidden (the bot cannot write in the group) is raised, as before.

### 3. "Show Description" and the 32,768 characters (`reddit_markdown_utils.py`, `reddit_post_utils.py`, `rich_message_utils.py`)

- A message can have 32,768 characters and the description gets what the rest of the message leaves of them (title, page address,
  the button and a reserve of 500 take some). `REDDIT_POST_MAX_DESCRIPTION_LENGTH` is 32768 now (it was 3000); a smaller
  number cuts the descriptions shorter. A description that does not fit keeps what comes first, the block that does not fit is cut at the end of
  a word, what comes after it is left out, and a "…" says that it was cut.
  I could not send to Telegram from here, so I do not know whether it takes every message of that size: that is what the versions
  of 8000 and 3000 characters are for.
- The description is no longer one text with Telegram's formatting: it is **blocks**, so that it looks like on Reddit: paragraphs
  with bold, italic, bold italic (`***x***`), strikethrough, spoiler (`>!...!<`), superscript, inline code and links (also `u/name`
  and `r/name`); headings; bullet and numbered lists, with lists inside lists; quotes, with quotes inside quotes; blocks of code with
  their language; tables (more than 12 columns or 60 rows are shown as code, as they are written); dividers. Lists and quotes
  deeper than 3 are shown at the third level, and only the first 50,000 characters of a text are read.
- What the Reddit post hides with `>!...!<` is hidden with Telegram's spoiler inside the block, and a post that is a spoiler hides it all.
- **Bugs that the tests found in the converter and that are fixed:** `***bold italic***` was not understood; thousands of `>` in a row
  (a quote of a quote of a quote...) made Python raise a RecursionError; a spoiler inside `^(...)` leaked out of it; `>!` inside a
  code span or escaped (`\>!`) was taken as a spoiler; a spoiler inside a spoiler in a post that is all hidden leaked.
- **A guard:** if the converter raises an error with any text, the log says `Could not format the description of reddit post <url>`
  and the description is sent as plain paragraphs (under the spoiler if the post has one), so a strange text does not stop the post.

The colour of the button with the link: see 13.

### 4. cryptg, uvloop and FastTelethon (`speedups.py`, `fast_telethon.py`, `runtime.py`, `main.py`, `Environment.py`)

- **cryptg:** in `requirements.txt` (`cryptg>=0.5`). Telethon uses it by itself when it is installed: the encryption of everything that
  the bot sends and receives is then done in compiled code, not in Python.
- **uvloop:** in `requirements.txt` (not for Windows). `main.py` runs the bot with it (`speedups.run`); `ENABLE_UVLOOP=False` goes
  back to the loop of Python. How much faster the messages are I could not measure.
- At startup the log says what the bot runs with, and what is missing: `Event loop: uvloop 0.23.0`, `Encryption: cryptg 0.6.1`,
  `Uploads: FastTelethon, with up to 20 connections`. Without cryptg it says `Encryption: libssl` or `pyaes` as a WARNING
  (`pyaes` is Python code, and slow).
- **FastTelethon** is the upload of the gist of painor, written again for this bot, in `fast_telethon.py` (the client class of the
  bot is now a `FastTelegramClient`, so **every** upload of the bot goes through it: the posters, the pictures of the games, the pictures and
  videos of the Reddit posts):
  - The parts are of 512 KB, the biggest that Telegram takes. A file of up to 5 MiB (a poster is around 250 KB) is **one request through
    the connection of the bot**, with no new connection. A bigger file gets one new connection for each 5 MiB, up to
    `FAST_UPLOAD_MAX_CONNECTIONS` (20, as in the gist), and the parts go through all of them at the same time.
  - The new connections are only a help: one that cannot connect, fails or goes silent does not fail the upload (the part goes through
    another connection, the bot's own the last, and an error is the same one that Telethon would give). A flood wait is passed on as
    it is. After 3 uploads in a row in which the new connections did nothing they are left out for 10 minutes. A cancelled upload closes
    its connections.
  - `ENABLE_FAST_UPLOAD=False` uploads the way Telethon does. The download half of the gist is not used: the files that the bot downloads
    are small (a profile photo is one request, see 5).

### 5. /status: where the time went (`bounty_poster_service.py`, `screen_status.py`, `user_service.py`, `profile_photo_cache.py`, `_types.py`)

I could not time /status on your server. What I found by reading the code and what is changed:

- **The poster decided what it looked like in the thread that draws it**: four database queries (capture condition, effects, stamp) on
  a connection of its own that nothing keeps alive between two posters, so the first /status after a quiet while paid for a new
  connection, or for the failure of the one that the database had closed. Now `get_poster_style` decides it on the thread of the update,
  which has the connection, and the drawing thread makes no query (`PosterStyle`).
- **The profile photo** was asked for as a list of the photos of the user and then downloaded in small parts, one after the other,
  for every poster. Now, when Telegram's user says which photo it has (`TelegramUser.profile_photo_id`), the photo is downloaded in
  **one request** without asking for the list, and kept on disk (`PROFILE_PHOTO_CACHE_SIZE`, 200 photos; a new photo is a new id, so it
  is downloaded again). The second poster of a user makes no request. If the direct download fails, or the user does not say it, the photo is
  asked for the way it always was.
- **The upload** of the poster is one request (section 4).
- **A line in the log says where the time went** (the numbers here are only an example): `Bounty poster of user <id> drawn in 2.31s:
  style 0.01s, profile photo 0.84s, drawing 1.46s` and `Bounty poster of user <id> sent in 3.02s: poster 2.31s, upload and send
  0.71s (243 KB)`. They are INFO when the poster took 1.5 s or more, DEBUG otherwise. **If /status is still slow, send me those two
  lines of a slow one.**

### 6. Poster names (`bounty_poster_service.py`)

- **ツ and the other East Asian characters** (kana, Chinese characters, Hangul, Bopomofo...) cannot be printed on the poster, and
  unidecode only gives the sound they have in Japanese, Chinese or Korean ("ツ" became "tsu"). They are now **left out**, like the
  symbols are. Only when a user's two names have nothing else to show ("田中", "ルフィ") are they spelled out, so that the poster is not
  an "Unknown" pirate. The decision is for the two names together ("ツ" as a first name and "Luffy" as a last one is a Luffy).
- **"ғ" and "Ғ"** (the Cyrillic letter that the small-capital fonts use for F) read as **F**: "ʟᴜғғʏ" is LUFFY (it was "LUY").
- More letters of the fancy text generators read as the letters they are: the Canadian Syllabics ones ("ᗩᗷᑕᗪᗴᖴᘜᕼ..."), the squared,
  circled and superscript ones (by their Unicode name), and the "ǫ" that stands in for the small capital Q, only inside a run of letters
  that has small capitals of its own. Names in other scripts are still transliterated as they were.
- Tell me if you want other scripts (Arabic, Hebrew, Thai, Devanagari...) treated like ツ, or the pure East Asian names left out as well.

### 7. /status in a private chat: why the poster was cut, and why groups were fine (`phrases_en.py`, `phrases_fa.py`)

> **Undone in Round 14 (zip 33):** you asked for the quote to be as it was, so it is again in the line that the game had (Round 14, 3). The poster can be cut in a private chat again.

What you saw: in a private chat the wanted poster of /status had its top and bottom cut off, in a group it was whole.

Why, as far as I can tell (I can't open Telegram from here: this is how your screenshots read, and what the code puts under the poster,
not something I measured): when a user has a daily reward, the caption under the poster ends with a quote about it, and it was **one
long line**. Telegram makes a message with a picture as wide as the widest line of its text, and when that line is wider than the
poster it stretches the poster to the width of the message; the height stays the same, so the top and the bottom are cut. A private
chat has room for the line to be that long; the bubbles of a group are narrower, so the line was wrapped inside the width of the
poster and nothing was stretched. That is why groups looked right.

What is changed: the quote is written in **short lines** (4 in English, 5 in Persian; none has more than 30 characters, and the poster
fits about 33 characters of that text), so no line is wider than the poster whatever the width of the chat. It is still one quote with the same
words. `/reward` is in it once and never at the start of a line (every Persian line starts with a Persian word, so Telegram lays it out right
to left). Nothing else of the caption is changed.

Tested with the real markdown conversion and a real /status in a private chat with a real poster (the caption that Telegram gets has the quote in
lines of 30 characters or fewer, and after the reward was taken it has no quote). **Not verified: how it looks in the Telegram apps.** If a poster
is still cut with some other caption, send me the screenshot and the rank of that user: it would be another long line.

### 8. Pictures that are not where Reddit says (`reddit_post_utils.py`, `reddit_media_utils.py`, `reddit_service.py`)

What your logs showed: `Could not download https://i.redd.it/<id>.jpg - urllib: HTTP Error 404` and then "sent without it: the photo is gone",
first for the 5th picture of a post (4 of 5 were sent), then for both pictures of the Sanji post (none was sent).

What the code did: for a gallery Reddit says what each picture is (`image/jpg`...) and gives an address in its own preview host
(`preview.redd.it/...`, with a signature), but not where the file is. The bot made up `https://i.redd.it/<id>.<extension of the type>` and
that was the only place it looked at: a 404 there meant "the picture is gone", and the picture was left out. **I can't reach Reddit from
here, so I can't tell why that file is a 404 for your two posts**; what I know is that Reddit's own data has other places for the same
picture, and the bot did not try any of them.

What it does now: every picture has up to 8 places (`MAX_MEDIA_CANDIDATES`), tried in this order until one has it:

1. `i.redd.it/<id>` with the extension of the signed address that Reddit gives, then with the one of the type that Reddit says;
2. the signed address itself (it has the picture whatever its file is called);
3. `i.redd.it/<id>` with `jpg`, `png`, `jpeg` and `webp`;
4. the smaller copies that Reddit made of the picture, the biggest first.

A picture that a link post shares (i.redd.it, i.imgur.com) has the previews that Reddit made of it as its other places, and a GIF has its
file and the video that Reddit made of it (see 10). When a picture is got from another place the log says `... was got from another
address, ...`.

- A picture is left out only when it is gone or not usable in **every** place (400, 403, 404, 410, not a picture, too big even made smaller).
  The post is sent without it, and the reason of each place is in the log and in the error chat (see 15).
- A place that fails for a reason that can go away (the network, Reddit not answering, 429, 5xx) does not mean "gone": the post is tried
  again in the next run, up to `MAX_MEDIA_FAILURES_PER_POST = 3` times, and only then sent without that media.

### 9. Videos that were cut, and hard subtitles (`image_fetch.py`, `reddit_media_utils.py`, `reddit_service.py`, `Environment.py`)

**The 1:12 video that had 4 seconds, and the recording that was stuck.** I found three ways for a video to come out shorter than it is,
and closed each of them. I can't tell from here which of them happened to your two videos, only that each one gives exactly what you described:

1. **The host closes the connection before it has sent the whole file.** Python's `urllib` says nothing about it (the read just ends),
   so the cut file was taken for a complete one, and its header says the length of the whole video: Telegram shows "1:12" and plays
   4 seconds. `image_fetch.py` now compares what was received with what the host said it would send (`Content-Length`); if it is less it
   asks for the rest with a `Range` request (up to `MAX_RESUMES = 3` times), and if the rest can't be got the download fails
   (`IncompleteDownloadError`), which is a failure that can go away: the post is tried again in the next run. This is in the download that
   every file of the bot goes through, not only the Reddit ones. (It covers the ways that download with Python: the files of the video
   and the picture alone. The playlist is read by ffmpeg itself: that is 2 and 3.)
2. **ffmpeg leaves out a piece of a playlist that it can't get**, and makes the video without it (a picture that stops while the sound goes
   on, or the other way round), saying only "Failed to open segment" as a warning, with a normal exit. `run_ffmpeg` now fails when it sees
   that warning, so the bot goes on to the next way: the playlist, then the files of the video (picture, sound and captions as separate
   files), then the picture alone (no sound, no subtitles; the error chat is told).
3. **A last check of every video that is put together**: `check_video_length` measures how long the picture and the sound really last
   (ffmpeg reads the stream to its end without decoding it, under a second) and refuses a video whose picture or sound is shorter than 90 %
   of what Reddit says, less a margin of up to 2 seconds. A refused video is a failure that can go away, like 1.

A video that fails 3 times (`MAX_MEDIA_FAILURES_PER_POST`) is left out of the post, and the error chat says why (15).

**Hard subtitles** (`REDDIT_VIDEO_HARD_SUBTITLES`, True):

- The subtitles that Reddit gives the video (the English ones if there are, otherwise the default ones, otherwise the first) are read by ffmpeg,
  made into a script with the style of the bot (the font of the posters, white letters with a black edge, at the bottom in the middle, sized by the
  shorter side of the picture) and **written on the picture**. The soft subtitle track that Round 12 added is not added any more.
- Writing them means encoding the picture again (libx264, `veryfast`, crf 23, with a top for the bitrate so that the file fits in the 48 MiB that
  Telegram takes). A video without subtitles is still only copied, in seconds.
- So that a small host does not get stuck: only videos of up to **240 seconds** get their subtitles written (`BURN_IN_MAX_SECONDS`); of a video
  that has subtitles only the qualities of up to 1280x720 are used; ffmpeg may take up to 420 seconds (`BURN_IN_TIMEOUT_SECONDS`). A longer
  video is sent without subtitles. If writing them fails or takes too long, the video is made again without them, and the error chat says
  `no subtitles: ...`.
- `REDDIT_VIDEO_HARD_SUBTITLES=False` sends every video without subtitles (and without encoding).
- The letters come from the fonts of the bot (`assets/fonts`: the one of the posters, and the Arabic and Devanagari ones); ffmpeg is told to use
  no other, so it does not depend on the fonts of the host. Letters that none of them has (Japanese, for example) would probably show as boxes:
  **not tested**.
- It works with the ffmpeg of the system and with the one of `imageio-ffmpeg` (the one the bot uses when the host has none): the media tests ran
  with ffmpeg 6.1.1 and with 9.0.2 (the one of the package), and both have what the subtitles need (libx264 and libass).
- **How long the encoding takes on your host I could not measure** (here it is a few seconds for a short video). If a post with a subtitled
  video takes too long, lower the limit or turn it off.

### 10. GIFs are sent as GIFs (`reddit_post_utils.py`, `reddit_media_utils.py`, `reddit_service.py`, `rich.py`)

> **Changed in Round 14:** more videos are GIFs (the short ones that have no sound, the `.gifv` links), a GIF is made no bigger than 1280 pixels, and it has a thumbnail (Round 14, 4 and 6).

What Reddit calls a GIF can arrive in several forms. Zip 31 treated three of them as GIFs: a `.gif` link, a gallery picture of the type
`AnimatedImage`, and a Reddit video that says `is_gif` (what Reddit makes of the GIFs that are uploaded to it: a video without sound). It did **not**
treat as one:

- the video that Reddit makes of a GIF that a post links to in another site (`reddit_video_preview`: imgur's .gifv, RedGIFs...), which went as a
  normal video;
- a gallery picture that is a GIF but is not marked `AnimatedImage` (its type is `image/gif`, or its address ends in .gif), which went as a photo;
- and the file that was downloaded was never looked at: whether it was a GIF was decided by how its address ended, so a host that sends an mp4
  for a .gif address, or a web page, was not noticed.

I can't tell which of these your post was (I don't have its data); all of them are GIFs now.

- Every form is a **GIF block**: a video without sound that has Telegram's "animated" mark and `autoplay` + `loop` in the block (that is what MTProto
  has for what the Bot API calls an animation).
- What a downloaded file is is decided by **its first bytes**, not by its address: a GIF is made a video without sound with ffmpeg (a GIF is heavy, and the
  rich messages show videos; it is sent as it is if ffmpeg can't), an mp4 (what Reddit's preview host gives) is sent as it is, and anything else (a picture
  that doesn't move, a web page of a host that blocks the bot) is "not a GIF": the next place is tried (8).
- A GIF has its places too (8): its file, then the GIF and the video that Reddit made of it.
- **Not verified: how the Telegram apps play it** (by itself, on a loop, or with a play button). That is the app's decision.

### 11. The video of a YouTube link (and the other sites) (`reddit_media_utils.py`, `reddit_post_utils.py`, `reddit_service.py`, `requirements.txt`, `Environment.py`)

> **Changed in Round 14:** 1080 pixels first (1080, 720, 480, 360), files of up to 150 MB (not 48), three ways of connecting before it gives up, and the new `YTDLP_COOKIES` (Round 14, 8 and 9).

- A link post that shares a video of YouTube, Streamable, Vimeo, Dailymotion, Twitch or RedGIFs, and that Reddit shows as a video (its hint is
  `rich:video`, or its oEmbed is a video; a channel or a playlist is a link), is now sent as **the video**, not as the link. The list of sites
  is a fixed one (`VIDEO_LINK_HOSTS`), so that the address that goes to the downloader is always one of those sites and never a page that
  someone made.
- **yt-dlp** downloads it. It runs as a program of its own, so that it can be killed with everything it started if it hangs. The picture is
  asked for as H.264 and the sound as AAC, up to 720 p; if the file is bigger than the 48 MiB that Telegram takes the next try is 480 p and then
  360 p; the three together may take 420 seconds. A video that already is H.264 + AAC is only copied; any other is encoded again. Live streams and
  videos of more than 600 seconds are not downloaded (`EXTERNAL_VIDEO_MAX_SECONDS`).
- **If the video can't be downloaded** (it is gone or private, too long, too big, or the site does not let the bot) the post is sent with the
  link, as before, and the error chat says why (15). It is not tried again later: it would fail the same.
- **YouTube answers "Sign in to confirm you're not a bot" to many servers of hosting companies.** If your host is one of them the log and the
  error chat say so, and the bot needs one of two settings: `YTDLP_COOKIES_FILE` (the path of a file with the cookies of an account, in the
  Netscape format that yt-dlp reads; the bot uses a copy of it) or `YTDLP_PROXY` (the address of a proxy that YouTube does not block). I did not
  test with the real YouTube, so I can't say whether your host needs them.
- `requirements.txt`: `yt-dlp==2026.11.23` (pinned: the sites change often, so update it when YouTube stops working), `yt-dlp-ejs==0.8.0` and
  `deno>=2.9.8` (YouTube needs a JavaScript runtime to be read; the `deno` package brings it, about 96 MB, and it is only used for YouTube). yt-dlp
  and yt-dlp-ejs are changed together.
- Tested with the real yt-dlp and the real ffmpeg against a fake site of videos here (qualities, sizes, errors, the cookies and the proxy
  reaching yt-dlp, the folder it works in being removed), and the pip packages install together in this machine (Linux x86_64, Python 3.11).

### 12. The media is shown whole (`reddit_post_utils.py`, `reddit_service.py`, `Environment.py`)

> **Undone in Round 14 (zip 33):** `REDDIT_POST_MEDIA_LAYOUT` is `slideshow` by default again, and each picture of a slideshow is put whole in a box that has the shape of its frame (Round 14, 1). `stacked` is still there, and is the default of the posts that are a spoiler.

- My reading of your screenshots (I can't see the app): a **slideshow** shows all its pages in a box of one size, and what does not fit it is cut
  off until the picture is opened. The bot sent a post with more than one picture or video as a slideshow.
- Now the default is `REDDIT_POST_MEDIA_LAYOUT=stacked`: every picture, video and GIF is a block of its own, **one under the other**, each at its
  own size. `slideshow` goes back to the old way.
- **A post with one picture or video was never a slideshow**, so nothing is different in how its message is built: it is one block. If a single
  picture is still cut in your Telegram, tell me which app and the size of the picture: that would be how the app draws a block, which I can't
  see or change from here. **Not verified in the apps** either way.

### 13. The colour of the button with the link (`reddit_service.py`, `Environment.py`)

> **Undone in Round 14 (zip 33):** `success` is back, and `default` was added: the default of the setting is `default|primary|danger|success` (Round 14, 2).

In zip 31 I had added `success` to the colours of this button (the default of the setting was `primary|danger|success`); you only asked for primary
and danger. Now `REDDIT_POST_BUTTON_STYLES` is `primary|danger` by default and **`success` is ignored** if it is in the setting (a setting with neither of
the two is logged as an ERROR and both are used). The colour still changes with every post: the next colour of the setting, by the number of posts
that were remembered (so it goes on after a restart), and never the colour of the post before. A single colour in the setting makes all of them that
colour.

### 14. The flair of the post, as a button (`reddit_post_utils.py`, `reddit_service.py`, `manage_message.py`, `Environment.py`)

> **Changed in Round 14:** its colours are `default|primary|danger|success` now, so "never colourless" below is no longer true: `default` is a button that is sent with no style (Round 14, 2).

- **Yes, Reddit gives it**: the flair of a post is in what the API sends (`link_flair_richtext`, in parts, or `link_flair_text`). The bot reads its text (the
  emojis that a subreddit puts in it, written `:name:`, are left out). A post without a flair has no button.
- It is the first thing under the title: a **small coloured button inside the message**, with the flair as its text (cut at 40 characters), like the New
  and Beta buttons of your video. Its colour is one of `REDDIT_POST_FLAIR_STYLES` (`primary|danger|success` by default), chosen at random for each post,
  and **never colourless** (a setting with none of the three is logged as an ERROR and all three are used).
- **When it is tapped** the bot answers at once with a short message at the top of the chat, "this is a discussion post" (the flair in lower case; "this is a
  post with a flair" if the text is empty), which goes away by itself, like the "New function - enjoy" of the menus (it is not an alert you have to close).
- The button carries `rflair:<flair>` (cut at 64 bytes, which is what a button can have, never in the middle of a letter), so **nothing is kept**: it works after
  a restart, in any chat where the message is, for anyone. `manage_callback` answers it before the bot looks at users, groups or the database, so it can't
  be confused with a screen of the bot. Posts sent before this zip have no flair button.
- **Not verified: that Telegram takes a button with data between the blocks of a rich message** (the other button of the message is a link; this is the first
  one that the bot has to answer), how the button looks, and the message when it is tapped.

### 15. Why these errors did not reach the error chat (`reddit_service.py`)

The pictures that could not be downloaded were **warnings** in the log, and the post was still sent (without them). Nothing raised an error, and the error
chat only gets errors: that is why the 404s were in your log and never in the chat.

Now, when a post is sent with something left out (a picture or a video that could not be got, the subtitles of a video, the link instead of the video of
YouTube) the bot sends **one message** to the error chat for that post, the same `report_error` that the other errors use:
`Reddit post <short link> is sent with problems with its media:` and a line for each one, such as `photo 5 of 5 (<address without its query>): <what each place
said>`, `video: no subtitles: ...`. The same post is not reported again for 24 hours (`REPORT_MEDIA_PROBLEMS_EVERY_SECONDS`), because it can be tried again
in the next run, and a failure to report never stops the post. Tested with a fake bot; **not with your real error chat**.

### Files

| File | What |
|---|---|
| `src/tg_compat/rich.py` (new) | Blocks -> Telethon TL, upload and sending of a rich message, the Telethon version check, GIF blocks |
| `src/tg_compat/fast_telethon.py` (new) | FastTelethon: the upload of the gist, with the fallbacks |
| `src/tg_compat/speedups.py` (new) | uvloop (`run`) and the startup line about the loop, cryptg and the uploads |
| `src/utils/profile_photo_cache.py` (new) | The profile photos kept on disk |
| `src/tg_compat/runtime.py`, `_bot.py`, `_types.py` | FastTelegramClient in use; sending of rich messages; the photo id and the direct download of a profile photo |
| `main.py`, `resources/Environment.py`, `requirements.txt` | uvloop, the new settings, Telethon 1.45+, cryptg, uvloop, yt-dlp, yt-dlp-ejs, deno |
| `src/service/reddit_service.py` | The ladder, the timeouts, the colours of the buttons, the description limit, the media policy (places, tries, hard subtitles, YouTube), the layout, the report to the error chat |
| `src/utils/reddit_post_utils.py`, `reddit_markdown_utils.py`, `rich_message_utils.py` | The layout, the converter, the blocks and the 32,768 limit, the flair button, the places of the pictures, the GIFs and the videos of other sites |
| `src/utils/reddit_media_utils.py` | `probe_video`, hard subtitles, the real length of a video, the places of a picture, GIFs by their first bytes, yt-dlp videos |
| `src/utils/image_fetch.py` | A download that stops early is noticed, and the rest of the file is asked for |
| `resources/phrases_en.py`, `resources/phrases_fa.py` | The daily-reward quote of /status in short lines |
| `src/chat/manage_message.py` | The tap on the flair button is answered first |
| `src/service/bounty_poster_service.py`, `src/chat/common/screens/screen_status.py`, `src/service/user_service.py` | Poster names, the style decided on the thread of the update, the timing lines, the photo from the cache |

New settings (all optional): `ENABLE_FAST_UPLOAD` (True), `FAST_UPLOAD_MAX_CONNECTIONS` (20), `ENABLE_UVLOOP` (True),
`PROFILE_PHOTO_CACHE_SIZE` (200), `REDDIT_POST_BUTTON_STYLES` (`primary|danger`), `REDDIT_POST_FLAIR_STYLES` (`primary|danger|success`),
`REDDIT_POST_MEDIA_LAYOUT` (`stacked`), `REDDIT_VIDEO_HARD_SUBTITLES` (True), `YTDLP_COOKIES_FILE` and `YTDLP_PROXY` (both empty).
Changed default: `REDDIT_POST_MAX_DESCRIPTION_LENGTH` 3000 -> 32768. Removed: `TELEGRAM_BOT_API_URL`.

**Deploy:** `pip install -r requirements.txt` (Telethon 1.45+, cryptg, uvloop, yt-dlp, yt-dlp-ejs, deno). For `python:3.11-slim` of the Dockerfile pip has ready-made
wheels of cryptg and uvloop (checked for x86_64 and aarch64), so nothing has to be compiled. yt-dlp and yt-dlp-ejs are plain Python; `deno` has a wheel with
its program (installed here on x86_64). The Dockerfile has no ffmpeg of its own: the bot then uses the one that `imageio-ffmpeg` brings (tested, see 9).

### Tested

Everything runs with the code of the project; only Telegram, Reddit, YouTube and the clock are fake (ffmpeg and yt-dlp are the real ones). Tests are not in the zip.

- Reddit post: the layout and the limits (186 checks), the sending ladder and the media policy with a fake Telegram that fails in every way (287), the conversion
  to Telethon's TL objects and the sending (199: the blocks are checked against the shapes of the specification, and the TL objects are serialized and read
  back with Telethon's own code), the converter (196, and a fuzz test with fixed seeds), the posts from a link (102), the whole send of a post with real files
  (114), the downloads (27), the media with real ffmpeg, the real yt-dlp and a fake v.redd.it and a fake site of videos (154 + 368: cut files, the playlist
  with a piece that is missing, the subtitles on the picture, the 5th picture that is a 404, GIFs, the video of a link).
- /status: the poster names (171), the profile photo and its cache (79), the poster on the real code with only Telegram fake (48), the caption under the poster (26).
- FastTelethon and the speed-ups: 52 + 151 with a fake Telegram, and 68 + 68 (asyncio and uvloop) against Telethon's **real**
  `MTProtoSender` and a fake Telegram that speaks real encrypted MTProto packets, in memory.
- Older suites (rounds 8 to 11, group settings, bot rights, Pirate King, smoke test): all pass. **3060 checks in the last full run (25 suites), 0 failed.**
- The suites that touch Telethon (rich 199, service 287, links 102, photo 79, speed-ups 52, FastTelethon 151, loopback 68 + 68) were run again with
  **Telethon 1.46.0** in front of 1.45.0: all pass.
- **Mutation checks:** I broke the code on purpose (in a copy) in 435 places and the tests must fail each time: all were caught. Two more changes of
  that kind do not change what the code does (the name of a temporary file that is renamed at once, and a test that is repeated by the next line of code), and
  are written down as such. The last formatting pass changed the text of 3 of the places, which were run again: caught. That pass left the code the
  same (the syntax tree is identical in the 4 files it touched).
- The 191 screens of the crawl, before and after: the same texts, buttons, colours and errors (the same 2 screens fail in both, because of the
  data of the test), except the daily-reward quote of /status, which is in short lines, and one line of a screen that says "0 seconds" or "1 second" by the
  time of the run.
- black: it reports nothing in the new code (the only hunks it reports are ones that zip 30 already had; the black of this machine is not the one of the
  project, so only the files that were clean are reformatted); pyflakes: nothing new; the files compile with Python 3.11, 3.12 and 3.13.

### What I could not verify

- **Nothing was sent to the real Telegram.** That the rich message in the form of Telethon's TL objects is accepted (with the block that closes, the
  stacked media, the GIF blocks, the spoilers, the coloured buttons, **the button with data of the flair**, and a message of 32,768 characters), and how it looks
  (the poster of /status in a private chat, the media shown whole, the flair button and the message when it is tapped, a GIF), is not checked. The two shorter
  versions and the old form are for what Telegram refuses; the log says which one was used (`Telegram did not take the rich message ...`).
- **FastTelethon with Telegram's real data centres** (the connections that Telegram takes for a bot, and its flood waits for 20 of them). If you see
  flood waits in the log on big uploads, put `FAST_UPLOAD_MAX_CONNECTIONS` lower. A poster or a picture never opens a new connection.
- **How fast /status is on your host**, and what uvloop and cryptg add: not measured. Send the two timing lines if it is still slow.
- **Reddit:** there is no network from here, so the posts, the galleries, the 404s, the videos with sound and subtitles, and the spoilers were tested with fake
  Reddit data. **I can't tell why the files of your two posts were a 404**; the bot now tries every other place that Reddit gives.
- **YouTube:** not tested for real. If it asks the bot to sign in, set `YTDLP_COOKIES_FILE` or `YTDLP_PROXY` (11).
- **How long the hard subtitles take to encode on your host**, and the letters that the fonts of the bot don't have (9).
- The Render build itself: the Dockerfile was not built (the wheels of cryptg, uvloop and deno for Python 3.11 exist).

## Round 14 (Dec 2 to Dec 6): the slideshow again with every picture whole, GIFs as GIFs, videos with their sound and a thumbnail, the best quality of every media, the spoiler gallery, and the default colour

This is zip 33: **all the files that changed against zip 32** (7 files of the code and these notes), so it replaces zip 32. **It undoes parts of Round 13**
because you asked for that: its items 7 (the quote of /status in short lines), 12 (the media one under the other) and 13 (no `success` on the button with the link).
Each of them says so where it is, in Round 13.

What you asked, in the order of your messages:

1. (Dec 2) "Why didn't it show like a slideshow, and shows like a collage?": the media of a post with more than one are a slideshow again, and are shown whole.
2. (Dec 2) `success` back in the colours of the button with the link of the post.
3. (Dec 2) The new way of showing the whole wanted poster of /status "sucks": back to how it was.
4. (Dec 2) A post that shares a YouTube link is still sent as the link, and not as the video.
5. (Dec 2) A Reddit post that is a GIF ("SICK Entrance") was sent as a video: it must be a GIF block, like the ones of your test bot.
6. (Dec 2) The media and the subtitles are still cut until they are opened.
7. (Dec 2, Dec 3) The video plays and has hard subtitles but **has no audio track** (VLC shows none either).
8. (Dec 2) A good thumbnail for a video, not a blank block.
9. (Dec 3) Always download the media of Reddit in the highest quality that it has.
10. (Dec 4) A post of r/OnePiece with three pictures and a description under a spoiler tag was sent with no media and with its description **not** under the spoiler
    (a post with one media and a spoiler was right).
11. (Dec 4) Add the default colour to the colours of the flair button and of the button with the link. (Dec 5, with the screenshot of "Telegram Button Types Demo":
    "I meant this colour has default. Don't assume colourless has default".)

### What a post looks like now

```
# **Title of the post**              heading 1, bold, not a link

[ Discussion ]                       the flair of the post, if it has one: default, primary, danger or success, at random

[ picture ][ picture ][ picture ]    more than one media: a slideshow, swiped sideways, each picture whole inside its frame (see 1)
                                     a post that is a spoiler: one under the other, each under Telegram's spoiler (see 1)
[ video, with its first frame ]      a video has a thumbnail (see 6) and its sound (see 5); a GIF is a GIF block (see 4)

> Show Description                   a block that opens and closes; it arrives closed

          [ Reddit Post Link ]       centred; default, primary, danger or success, a different one in each post
```

Everything else is as in Round 13 (no quote, no subreddit name, no #Reddit, the address of the page of a link post, a spoiler covers the media, the description
and the address; the post without a description has no block).

### 1. A slideshow again, with every picture whole (`reddit_media_utils.py`, `reddit_service.py`, `Environment.py`)

- Round 13 (12) put the media one under the other, which is what you called a collage. `REDDIT_POST_MEDIA_LAYOUT` is `slideshow` by default again (`stacked` goes back
  to the other one).
- **Why the pictures were cut in a slideshow** (my reading of your screenshots; I can't see the app): Telegram shows every page of a slideshow in a frame that is as wide
  as the message and of one height (about 290 x 310 dp in a phone of 360 dp), fills the frame with the picture and cuts what goes out of it: the sides of a wide
  picture, the top and the bottom of a tall one, until it is opened.
- **What the bot does now** (`fit_photo_to_slideshow`, only for the photos of a slideshow): the picture is put in the middle of a box that has the shape of that frame
  (`SLIDESHOW_FRAME_ASPECT = 0.935`) and takes at most 94 % of it (`SLIDESHOW_SAFE_SHARE`), so that a phone that cuts a little more than another one cuts what is around
  the picture, and not the picture. What is around it is a very small copy of the same picture, made as big as the box, blurred and a little darker
  (`SLIDESHOW_BACKGROUND_BRIGHTNESS = 0.8`). **The picture keeps all of its pixels.** One that is about the shape of the box already (0.9 to 1.0) is sent as it is. One that is very long is first made smaller so that its
  box is not over what Telegram takes of a photo (the two sides together 9,800 pixels).
- **A video and a GIF in a slideshow are not put in a box**, only the photos: the one that has not the shape of the frame can be cut by it.
- A post with one media is what it was (one block, the media as it is).
- **A post that is a spoiler** has its own setting, `REDDIT_POST_SPOILER_MEDIA_LAYOUT` (new, `stacked` by default): each picture is a block of its own under Telegram's
  spoiler, one under the other. It is `stacked` because **I don't know that Telegram draws the cover of a spoiler on the pictures inside a slideshow**; if it does,
  put `slideshow`. A spoiler post with one media follows the normal setting (there is nothing to stack).
- **Not verified in the apps**: that the box has the shape of your frame (a phone with another width cuts a little of the box, which is only what is around), and
  how the spoiler is drawn in a slideshow. If a picture is cut in a phone, tell me the app and the size of the picture.

### 2. The colours of the buttons: `success` is back, and `default` (`reddit_service.py`, `Environment.py`)

- `REDDIT_POST_BUTTON_STYLES` is `default|primary|danger|success` (it was `primary|danger`): the button with the link has the next one of them in each post (by the
  number of posts remembered, so it goes on after a restart), never the one of the post before.
- `REDDIT_POST_FLAIR_STYLES` is `default|primary|danger|success` (it was `primary|danger|success`, and Round 13 said "never colourless"): one at random for each post.
- **What `default` sends.** Telegram has **no** style that is called default. The Bot API says of the style of a button: "danger, success or primary" (a button of a rich message
  can also have "link", which it describes as "shown as a regular link without borders", only for callback buttons) and "if omitted, an app-specific style is used". So `default`
  is **a button that is sent with no style at all**: the one that the app draws when it is not told one. `link` is never sent (it is the one without borders, which is
  not what the bot calls default). The style is left out; the bot does not send an empty style object.
- **Not verified: that this is the circled pill of your demo.** From your screenshot it is a button with a light blue tint, and a button with no style is what a bot has to
  send to get the one that the app draws by itself, but I can't see your phone. If it is not the one, tell me what the demo bot sends for that button and I change it.
  **This was wrong, and Round 15 (2) corrects it:** on the rows of buttons that the link had, a button with no style is grey, and the blue one is the button inside a line of text, which is what `default` is for the link now.
- Other words in the settings: `default`, `primary`, `danger`, `success`, in any case, separated by `|`; any other word is ignored, and a setting with none of them is logged
  as an ERROR and all four are used.

### 3. /status: the daily-reward quote is not wrapped any more (`phrases_en.py`, `phrases_fa.py`)

The two files are the same, byte for byte, as in zip 31 (the quote of the reward in the line that the game had). The caption of the poster is longer again, so **in a private chat the
poster of /status can be cut at the top and the bottom again, as in your screenshot of Nov 26** (groups were fine: Round 13, 7). You said to revert it, so I did, and I
did not look for another way.

### 4. GIFs (`reddit_post_utils.py`, `reddit_media_utils.py`, `reddit_service.py`, `rich.py`)

- **I don't have the data of your post, so I can't say why it was a video.** What I changed is every way in which a GIF of Reddit can be taken for a video, and the log
  now says what Reddit sent: `Reddit post <link>: reddit says post_hint=..., is_video=True, spoiler=False, ..., media.reddit_video(is_gif=False, has_audio=False, 480x270, 3s),
  variants=gif+mp4; sent as animation (video of reddit, no sound)` (no address is in it, only the host and the kind of page). If a GIF is a video again, send me that line.
- **What is a GIF.** As in Round 13: a `.gif` link, a picture of a gallery that is animated, and a video of Reddit that says `is_gif`. **New in this round**: a video of Reddit that says
  it has **no sound** and lasts **30 seconds or less** (`SILENT_GIF_MAX_SECONDS`) is one **whatever Reddit calls it**; the video that Reddit made of a link (`reddit_video_preview`) is
  one when Reddit says so, **or** when it made a GIF or an mp4 of it (`variants`), **or** when it is that short (before, only when it said so); a link to a **`.gifv`** (imgur) is one: the
  `.mp4` of the same address, then the copies that Reddit made of it, then the `.gif`; and a link to a GIF in a site that the bot doesn't download from (giphy, tenor) is one, from the copies
  that Reddit made of it.
- A file that was taken for a GIF and has **sound** is a video (it is changed when the file is made).
- It is sent as a **GIF block**: a video without sound, with the "animated" mark in the file and `autoplay` + `loop` in the block (as in Round 13, 10).
- **`fit_animation`: a GIF is made no bigger than 1280 pixels on its longest side** (`ANIMATION_MAX_SIDE`, even sides, no sound, its shape kept; one that is smaller is not touched).
  This is **my assumption** that the apps of Telegram show as a GIF only a video that is not bigger, and one that is bigger as a video; **I could not check it against a source**. It is the
  one media that is sent smaller than Reddit has it (see 8): if you want the full size, raise the constant.
- **Not verified: how the apps draw it** (the centred "GIF" mark, autoplay, loop), and whether any of this is what was wrong with your post.

### 5. Videos with their sound (`reddit_media_utils.py`)

What I know: your recording had the picture and the hard subtitles and no audio track, in VLC too, so the file that was sent had none. **I can't tell from here why**: I can't reach
Reddit, and the video I tried it with is not yours. What I changed:

- **The files of the video come first, the playlist second** (`_get_video_ways`), and the picture alone is the last. The files are the picture and the sound that the
  manifest of the video (DASH) names, `DASH_*` and `CMAF_*` alike, and the subtitles; the manifest is what says where the sound is, and **it is believed over the `has_audio`
  that the post says** (a video that is sent without the sound that it has is the one that is noticed).
- **A way that can't place the sound that the video has does not send a video without it**: the files way says "the sound of the video was not found" and the playlist is tried; and every
  video that was put together is checked for an audio track (`_check_sound`), and refused if it was told to have one and has none.
- The picture alone is sent only when both ways fail, and it says so: `sent without sound and subtitles (<why>)` in the error chat, and a WARNING in the log.
- **One WARNING for each video that had a problem, not one for each way**: either "the way that comes first failed, it was made through its playlist (<why>)" or
  "goes without sound and subtitles (<why>)". What goes right is INFO.
- **The manifest** (`parse_dash_manifest`, `_read_dash_manifest`): it is the page `DASHPlaylist.mpd` of the video (the address that the post gives, or the one made from the id of the video). It lists
  the picture in each quality, the sound and the captions, each by the name that it has. The bot takes from it where the sound is, which qualities there are (a quality that it lists is tried even
  when the file that the post gives is gone), and the captions (the English ones first, then the name that they have always had). A text that has definitions in it (`<!DOCTYPE`, `<!ENTITY`) is refused,
  only the first MiB of it is read, and a manifest that can't be got or can't be read is one line of INFO in the log and the names that the sound has had are tried, as before this round.
- **Not verified: that this gives sound to your video.** Tested with real ffmpeg on videos that have the structure of Reddit's (manifest, DASH and CMAF names, a playlist with its sound
  and its captions, files that are missing), and against a fake server whose manifest names the sound and the pictures with names that nothing would have guessed. **The manifests of the tests are ones
  that I made in the shape that Reddit's have as I know it: I could not get a real one from here.**

### 6. The thumbnail of a video and of a GIF (`reddit_media_utils.py`, `reddit_service.py`, `rich.py`)

- `make_video_thumbnail` takes a frame at 10, 30, 50 and 70 % of the video, leaves out the ones that are dark (brightness under 25) or white (over 235) and uses the one with the most
  contrast. If all of them are dark or white, the first frame that could be taken is the thumbnail, and not none. It is a JPEG of 320 pixels at most and 200 KB at most (what Telegram takes).
- `rich.py` uploads it after the video and gives it as the `thumb` of the media that Telegram is asked to make of the video, for the videos and for the GIFs (not for the photos).
- **A thumbnail that can't be made or uploaded is not a reason to lose the post**: the video is sent as it was (a blank block until it plays) and the log says so (WARNING).
  A thumbnail that never gets uploaded gives up after the time of a request.
- **Not verified: how the apps show it.**

### 7. Media that was not read, and posts that are not whole (`reddit_post_utils.py`, `reddit_service.py`)

Your post of three pictures under a spoiler (10): no media, and the description not covered. A post that has **neither its pictures nor its spoiler flag** is one that reddit sent
without all of its data, which is what a list of posts can do. I can't see the post, so **this is my best explanation, not a finding**; it fits both of the things that you saw, and a
post with one media was right. What changed:

- **The post of a timer is read again from its own page before it is sent** (`_reload_post`, as the posts of a link were), and the two are compared; **what the list and the page
  say differently is in the log** (`the list said 0 media and its page says 3, spoiler, the page is used (the list: ...)`). If the page can't be got, the list is used.
- A post is a spoiler if the page **or** the list says so, or if reddit gave it the thumbnail `spoiler` (`_is_spoiler`).
- **A gallery whose data is not whole**: a picture that reddit sent no data of is sent from `i.redd.it/<id>` (a picture that has failed or was taken down is left out); a gallery
  with no list of its pictures has the ones that reddit sent the data of; the pictures that are in the text of a post (`![img](id)`, `![gif](id)`, up to 10) are its media when it has
  no other.
- **A post that reddit says has media and none could be read** (`a gallery of 3 pictures`, `a video of reddit`) is no longer sent without it in silence: it is **not sent yet**, the error
  chat is told what reddit sent (`media_shape`, with no addresses), and it is tried again in the next runs, up to `MAX_MEDIA_FAILURES_PER_POST = 3`, and then sent without the media.
- **Not verified: that this is what happened to your post.** The line `Reddit post <link>: reddit says ...; sent as ...` and the report of the error chat are what say it, if it happens again.

### 8. The best quality of every media (`reddit_media_utils.py`, `Environment.py`)

- **Pictures**: the biggest copy that Reddit has; saved as a JPEG at quality 95 first (`PHOTO_SHRINK_STEPS`), with the colours of every pixel from quality 90 on (before they were of one pixel in
  four), and made smaller **only** if Telegram would not take it (10 MB, or the two sides together over 10,000 pixels), and then in steps that lose the least.
  A grainy photo made the best encoder fail (`broken data stream`: it needs a buffer of its own guess): `_save_jpeg` saves it with the plain encoder then (a file a little bigger) and not
  with a failure. That would have lost such pictures in production; it was found by a test with a picture of noise.
- **Videos**: the best quality of the video that fits in what Telegram takes; `MAX_VIDEO_BYTES` is 150 MB (it was 48). Subtitles are written on the picture by encoding it again, at CRF 18
  (it was 23) and up to **1080p for a video of 150 seconds or less** (`BURN_IN_MAX_PIXELS`); a longer one is encoded at 720p at most (`BURN_IN_LONG_VIDEO_PIXELS`), so that a small host does it in
  the time that it has. A video with no subtitles is not encoded again.
- **Videos of other sites** (YouTube...): 1080, 720, 480 and 360 pixels (`EXTERNAL_VIDEO_HEIGHTS`, it was 720, 480, 360), the next one if the file is too big.
- **The one exception is the GIF** (4): at most 1280 pixels.
- **Not verified: how long the encoding takes at 1080p on your host.** If it is too slow, `REDDIT_VIDEO_HARD_SUBTITLES=False` sends the video as it is.

### 9. The video of a YouTube link (`reddit_media_utils.py`, `reddit_service.py`, `Environment.py`)

- Your log had `SSL: UNEXPECTED_EOF_WHILE_READING` for the video of YouTube: the connection was cut while it was being made, which is what a **network that blocks the site** does, and not what the bot
  can go around. What it does now before it gives up: **three ways of connecting, one after the other** (`EXTERNAL_CONNECTION_WAYS`): the default one; IPv4 only (a host whose IPv6 goes nowhere);
  and the way a browser connects (`--impersonate chrome`, which needs `curl_cffi`, optional in `requirements.txt`). The way that works is the one that the next qualities use. What counts as
  "the connection was cut" is wide on purpose: SSL, reset, refused, timed out, 403, 429 and 5xx.
- If every one of them is cut the error chat says it plainly: `the connection to the site was cut every time that it was made (<ways>), which is what a network that blocks the site does
  ... set YTDLP_PROXY to a proxy that the site lets through, or run the bot where it is not blocked`, and the post is sent with the link (as in Round 13, 11: it is not tried again).
- **New: `YTDLP_COOKIES`**, the text of the file of cookies (Netscape format), **for a host where a file can't be put** (Hugging Face Spaces: put it in a secret). It is used when there is
  no `YTDLP_COOKIES_FILE` or the file can't be read; it is written to a file that only the bot can read, in the folder of the download, which is removed at its end; **it is never written to
  the log, the error chat or these notes**. A text with its lines joined with `\n` or its tabs made spaces is put back in the shape that yt-dlp reads.
- **Not verified: that YouTube lets your host through** (with a way that is not cut, or with cookies or a proxy). Only a proxy can help a network that blocks it.

### Files

| File | What |
|---|---|
| `src/utils/reddit_media_utils.py` | The slideshow box, `_save_jpeg`, the quality (JPEG, CRF, 1080p), the GIF size, the thumbnails, the video ways (files first, with the manifest of the video), the check of the sound, one warning for each video, the ways of connecting of yt-dlp, `YTDLP_COOKIES` |
| `src/utils/reddit_post_utils.py` | Which video is a GIF, `.gifv`, the pictures that are in the text, the galleries that are not whole, the spoiler by its thumbnail, `unread_media` and `media_shape`, the log line of what Reddit says |
| `src/service/reddit_service.py` | The layout (and the one of the spoilers), the colours with `default`, the post read again from its page, the media that was not read, `_fit_media` and `_make_thumbnails` |
| `src/tg_compat/rich.py` | The thumbnail of a video and of a GIF: uploaded after it and given as its `thumb`, without it if it fails |
| `resources/Environment.py` | The new settings and the new defaults (below) |
| `resources/phrases_en.py`, `resources/phrases_fa.py` | The daily-reward quote of /status, as in zip 31 |

Settings: **new** `REDDIT_POST_SPOILER_MEDIA_LAYOUT` (`stacked`) and `YTDLP_COOKIES` (empty). **Changed defaults**: `REDDIT_POST_MEDIA_LAYOUT` `stacked` -> `slideshow`,
`REDDIT_POST_BUTTON_STYLES` `primary|danger` -> `default|primary|danger|success`, `REDDIT_POST_FLAIR_STYLES` `primary|danger|success` -> `default|primary|danger|success`.
No new package: `requirements.txt` is as in zip 32.

### Tested

Everything runs with the code of the project; only Telegram, Reddit, YouTube and the clock are fake (ffmpeg, yt-dlp and Pillow are the real ones). Tests are not in the zip.

- **The last full run: 30 runs (28 suites, and the loopback one in asyncio and in uvloop), 3,590 checks, 0 failed.** Its first try had one failed check, in my test of the colours of the flair
  and not in the bot: the test looked at the first 10 posts of a list (that is all that a run looks at) and expected each of the four colours in them, which chance gives only 78 times in 100.
  Now the draw goes through the colours one after the other in the test, and the real draw is checked on its own with 160 draws; that suite ran 6 times in a row after it, 0 failed.
- New in this round: the saving of the pictures, the box of the slideshow, the thumbnails, the GIF size, the check of the sound, `_fit_media` and `_make_thumbnails` (132 checks);
  the thumbnail in the rich message, with the fake Telegram that checks the TL objects (25); the spoiler, the galleries that are not whole, the media that was not read, the
  re-reading of the post, the layout of the spoilers, also for a message that is sent with none asked for (119); **the manifest of a video** (103): its parser (in several shapes, with the names
  that are relative to each level, the heights, the order, what is refused), its reading, and the video put together from the files that it names, against a fake server; **the last lines
  that no test ran** (58): the video that Reddit says a post has and that could not be read, a post with no id, a GIF whose video has sound, a picture that can't be fitted to a slideshow,
  a video that ends before the place where its thumbnail is taken, frames that are too big or are not made, a GIF that ffmpeg makes into nothing. The media suites (167 + 394) were changed for
  the order of the ways, the 1080p, the heights of yt-dlp, the single warning and the cookies of a setting.
- Colours: the `default` button is checked **on the wire**: the TL object of the button has no style (and never an empty one), for the link and for the flair, with the settings in every case.
- The 9 suites that touch Telethon, and the loopback one in asyncio and in uvloop, were run again with **Telethon 1.46.0** (the run of the project is with 1.45.0; `requirements.txt` still says
  `>=1.45,<2.0`): 11 runs, 1,328 checks, 0 failed.
- **Coverage** (`coverage` with branches, the 17 suites that exercise the changed code): of the 672 statements that this round changed in the 5 files of code, **94 were run by no test** when I first looked,
  and nearly all of them were the reading of the manifest: a whole path that **had no test at all**. The same was true of `YTDLP_COOKIES` (the cookies kept in a setting), which my first lists of
  breakages had not noticed. Both have tests now, and so do the last 20 lines (the "almost never" cases): **every changed statement is run by a test, and so is every branch of the changed lines.**
- **Mutation checks:** 18 lists, **623 deliberate breakages of the code** (a condition turned off, a limit changed, a line left out, two things swapped), each one checked to apply exactly once and
  to compile. **All of them are noticed by the tests**, except 2 that no test can tell and that are written in the list with their reason (the name of a temporary file that is renamed at once, and a
  line that leaves out the same two files as the next one). Several were missed the first time and made me add checks, never change the bot: the manifest list missed 2 (a `.vtt` name that the type of its
  group hid, and a size that the check after it hid: the test now counts how often a video is put together), the cookies of a setting missed 5, and one breakage had silently moved to another
  function when code was inserted above it (found by scanning where each one lands).
- Lint: **pyflakes** says the same 5 things as for zip 32 (f-strings without a placeholder in `phrases_*`, which this round did not touch); **black** (24.4.2) leaves the 4 other changed files
  as they are, and wants the same 15 lines of `Environment.py` changed as it did for zip 32 (none of them is something this round wrote); **compile** is fine on Python 3.11, 3.12 and 3.13.

### What I could not verify

- **Nothing was sent to the real Telegram, Reddit or YouTube** (the sandbox has no network to them). So **not verified**: how the slideshow, the box around each picture, the GIF block,
  the thumbnails and the buttons (the `default` one above all) look in your app; whether Telegram shows the cover of a spoiler on the pictures of a slideshow; that a style-less button is
  the circled pill of your demo.
- **The real data of your two posts** (the GIF of "SICK Entrance", the gallery under a spoiler): I don't have them. What I changed covers every way I found for each of the two things that you saw,
  but I can't say which one happened. The log line `reddit says ...; sent as ...` and the report to the error chat tell it the next time.
- **Whether the sound comes now**, on your host and with your videos (5; the manifest of a real video of Reddit was never read by the bot or by me: only manifests that I made), and whether 1280 pixels is what the apps want for a GIF (4).
- **Whether YouTube lets your host through** (9), how long the encoding at 1080p takes there (8), and the timing of the subtitles at that size.
- **A single picture with its subtitles cut** (the Nami and Akainu one of your 4th screenshot): I can't explain it, and the bot sends a single picture as it is, in one block. How the app draws
  a block is not something that the bot controls.
- The poster of /status in a private chat can be cut again (3).

## Round 15 (Dec 8 to Dec 10): the leaderboards that were not sent on Sunday, the link button with the tint of the flair, the Delete button of /join and /invite in primary, and the spoiler gallery as a slideshow

This is zip 34: **all the files that changed against zip 33** (8 files of the code and these notes), so it replaces zip 33. It corrects one thing of Round 14 (item 2: what the `default`
colour of the button with the link is) and changes one default of it (item 4).

What you asked, in the order of your messages:

1. (Dec 8) The global and the local leaderboards were not sent at 00:00 IST on Sunday: find why and fix it.
2. (Dec 8, twice) The button with the link of the Reddit post is colourless; it must have the colour of the flair button ("I don't want colourless buttons"), as
   `<tg-button type="url" url="...">Reddit Post Link</tg-button>`.
3. (Dec 8, with a recording) Reddit says "GIF", the media that the bot sent says "Video" when it is opened, and the media of Nico Robin says "GIF": why can't the bot say it too, is it not
   possible to know with Reddit's API that a media is a GIF?
4. (Dec 8) The Delete button of the two messages of the crews (the invitation of /invite and the request of /join) in primary, in English and in Persian.
5. (Dec 8) A post with a YouTube link still has the problem with its media (the message of the error chat that you pasted).
6. (Dec 9) The default of `REDDIT_POST_SPOILER_MEDIA_LAYOUT` is `slideshow`.

### 1. Why the leaderboards were not sent (`_jobqueue.py`)

- **What your log shows.** At Sunday 6 Dec, 00:00 IST, seven jobs have the same line, `Run time of job "..." was missed by 0:00:01.09...` (they differ by about a millisecond, so they all started together): `timer_send_leaderboard`,
  `reset_can_change_region`, `reddit_post_one_piece`, `end_inactive_games`, `send_scheduled_predictions`, `refresh_active_predictions_group_message` and `FIGHT_PLUNDER_SCOUT_COUNT_DECREASE`. The leaderboard was one of them.
  That line is the scheduler's own (APScheduler): **a job that starts more than `misfire_grace_time` after its time is skipped, and it is not tried again until its next time**, which is a week
  later for the leaderboard. The bot did not set it, so it was APScheduler's own value: **1 second**.
- **Why a job started late.** The jobs start one after the other on the event loop, and the jobs of the bot work with the database without giving the loop back. At Sunday 00:00:00 **14 jobs are due
  at the same moment**, so the last ones started more than a second late. Your log fits that: all seven started together, 1.09 seconds after their time, as if something had held the loop for that long just before them.
  **What held it is not known**: the log does not say it, and any job that works with the database in the loop does the same (my guess is the first job that opens the connection to the database,
  but it is a guess). The old line was also **not reported**: `main.py` sets `propagate = False` on that scheduler logger, so it came out of the console with no time and never reached the error chat. That is why nothing told you.
- **Reproduced** with the job queue of the bot and the 14 jobs that it really has at that time, with a first job that holds the loop for 1.2 seconds (a stand-in for the unknown one): **the old queue ran 1 job and skipped 13, the leaderboard among them;
  the new one runs all 14** (`tests/r15/repro_skipped_jobs.py`, not in the zip).
- **What changed** (only `JobQueue`, so every timer of the bot gets it):
  - `MISFIRE_GRACE_SECONDS = 3600`: a job that is late up to an hour still runs. `coalesce` is on: a job that was due several times while the loop was busy runs **once**, not once for each time.
  - A job that is skipped anyway (more than an hour late) is now **logged as an ERROR with its name, the time it was due, how late it was and when it runs next, and sent to the error chat**.
- **The leaderboard of 6 Dec was not sent, and nothing sends it now.** The next one is Sunday 13 Dec, 00:00 IST. To send the missed one: set `SHOULD_RUN_ON_STARTUP_SEND_LEADERBOARD=True` for **one** start (the timer runs once when the bot starts) and
  take it off after. I did not turn it on: it posts to every group at once. The same for `reset_can_change_region`, which was skipped too (`SHOULD_RUN_ON_STARTUP_RESET_CAN_CHANGE_REGION`). The Reddit post of 00:00 was skipped as well; the next one came at 02:00.
- **What this does not cover.** (a) If the bot is **not running** at 00:00 (a restart or a new deploy at that time), the job is lost as before: the schedule is kept in memory only. (b) The loop is still held for about a second at
  that moment, by something that I did not find; it makes every message of that second wait. (c) **Not verified on your host**: only the next Sunday shows it. If a job is skipped anyway, the error chat tells it now.

### 2. The button with the link has the tint of the flair (`rich_message_utils.py`, `reddit_post_utils.py`, `Environment.py`)

**Replaced in Round 16 (1): the `default` colour of the link button is gone, because it can't be centred. What is below is what zip 34 did.**

- **What I got wrong in Round 14 (2).** I took "default" to be a button with no style, and sent it as a **block of buttons** (the rows that are centred); with no style that kind of button is **grey**, which is the
  colourless one you saw. The tint of the flair button is not that: the flair is a **button inside a line of text** (`<tg-button ...>`), and with no style the app draws that one with the light blue tint. Your screenshot and your
  `<tg-button type="url" ...>` say the same.
- **What it is now.** When the colour of the post is `default`, the link is **that** kind of button: a button inside a line of text, with the URL, with no style (so the app's own tint, the one of the flair). Its text is still `Reddit Post Link`.
  It is under the description block, like before.
- **What did not change.** `primary`, `danger` and `success` are the rows that are centred, with their colours, as they were. `REDDIT_POST_BUTTON_STYLES` is `default|primary|danger|success`: the next one for each post, never the one before.
- **A difference that you will see.** A button inside a line of text **cannot be centred** (a text block of a rich message has no alignment), so in the posts where the colour is `default` the button is at the left, like the flair, and in the others it is in the middle.
  If you want the four colours all as buttons inside a line of text (all at the left), or `default` out of the list, say it: it is one line.
- **Not verified in the apps**: that the tint is the one of the flair in your phone. What I checked is the object that is sent: the same kind as the flair's (a button of the type URL inside a text block, with no `style`).

### 3. The Delete button of /invite and /join is primary (`message_service.py`, `screen_crew_join.py`, `screen_crew_invite.py`)

- The Delete text is `danger` (red) in every language, by `button_style_utils.py`. `get_delete_button`, `get_keyboard` and `full_media_send` take a new `delete_button_style`, and the two screens pass `DELETE_BUTTON_STYLE = ButtonStyle.PRIMARY`
  (a constant at the top of `screen_crew_join.py`, used by `screen_crew_invite.py` too). Every other Delete button of the bot is red as before; Accept stays green and Reject red.
- It is in **the request and in the messages that replace it** (accepted, rejected, and the invitation that can no longer be accepted), in English and in Persian (the style does not depend on the language of the text).
  The messages that are errors for someone else, with no keyboard, are not touched.

### 4. The spoiler gallery is a slideshow by default (`Environment.py`)

- `REDDIT_POST_SPOILER_MEDIA_LAYOUT` is `slideshow` (it was `stacked`): a post that is a spoiler and has more than one media is a slideshow, **with the spoiler on each picture**, as the other posts. `stacked` puts them one under
  the other, each whole, as it was in Round 14. A spoiler post with one media is what it was.
- **Not verified**: Round 14 had `stacked` because I do not know that Telegram draws the cover of the spoiler on the pictures inside a slideshow. The spoiler is set on every picture of the slideshow as the Bot API says, but I can't see
  your app. **If the pictures of a spoiler post show with no cover, put `stacked` back.**

### 5. "GIF" or "Video" when the media is opened: no change (`reddit_post_utils.py`, `reddit_media_utils.py`, `rich.py`, from Round 14)

- **It is possible to know that a post is a GIF, and the bot does it.** Reddit says it in several places (`is_gif` of its video, the `gif` and `mp4` copies that it makes of a picture, a link to `.gif` or `.gifv`) and Round 14 (4) reads all of
  them; a video that Reddit says has no sound and lasts 30 seconds or less is also taken for a GIF. A media that is a GIF is sent as a **GIF block** (no sound, `autoplay`, `loop`, the file marked as animated, 1280 pixels at most). It is the one that
  plays by itself in the message, with its mark in the lower corner.
- **The word at the top of the viewer ("GIF" or "Video") is written by the Telegram app**, from what it knows of the media; the bot has no field for that word. What the bot controls is what the file is: it is marked as animated, with no sound,
  1280 pixels or less, `video/mp4`, which is, as far as I know, what the apps look at to call a file in a normal message a GIF (I could not check it against their source; it is the assumption of Round 14, 4). My guess is that the viewer of the blocks of a **rich message** calls every video a "Video" (if the GIF of Nico Robin is a normal
  message, that would be the difference), but **I can't see your app, so it is a guess**, and nothing was changed. If that GIF is also **inside a rich message**, show me how that bot sends it (its code, or the JSON of its message, no token) and I will send ours the same.
- If a post that is a GIF is sent as a plain video, the log line `Reddit post <link>: reddit says ...; sent as ...` (Round 14, 4) says what Reddit sent for it and what the bot made of it: send me that line.

### 6. The video of YouTube: no change, and it can't be changed in the code (`reddit_media_utils.py`, from Round 14)

- The message of the error chat says what it is: `Sign in to confirm you're not a bot`. **YouTube refuses to give the video to the address where the bot runs** (the address of a server). The code can't go around it: it needs the **cookies of a
  YouTube account** (`YTDLP_COOKIES_FILE`, or `YTDLP_COOKIES` with the text of the file, Netscape format) or a **proxy** that YouTube lets through (`YTDLP_PROXY`). Round 14 (9) has the details.
- Use the cookies of an account that you can lose (YouTube can lock an account that a server uses), exported from your own browser into the host's secret, **never into a chat, and not into the code**. I can't try it from here.
- Until then every post with a YouTube video is sent with its link and one report to the error chat, which is what you see. **Changed in Round 16 (2): with none of the three settings such a post is not sent at all** (a timer goes on to the next one).

### Files

| File | What |
|---|---|
| `src/tg_compat/_jobqueue.py` | `MISFIRE_GRACE_SECONDS`, `coalesce`, the report of a skipped job |
| `src/utils/rich_message_utils.py` | `inline_link_button` (a URL button inside a line of text); **Round 16 (1) took it out again** |
| `src/utils/reddit_post_utils.py` | The footer: `default` is the button inside a line of text, the others the centred rows; **Round 16 (1): no `default` any more, always a centred row** |
| `src/service/reddit_service.py` | Only the comment at the top (the layout of the spoilers) |
| `resources/Environment.py` | `REDDIT_POST_SPOILER_MEDIA_LAYOUT` is `slideshow`; the comment of `REDDIT_POST_BUTTON_STYLES` |
| `src/service/message_service.py` | `delete_button_style` in `get_delete_button`, `get_keyboard`, `full_media_send` |
| `src/chat/group/screens/screen_crew_join.py`, `screen_crew_invite.py` | The Delete button is primary |

Settings: **changed default** `REDDIT_POST_SPOILER_MEDIA_LAYOUT` `stacked` -> `slideshow`. No new setting, no new package.

### Tested

Everything runs with the code of the project; only Telegram, Reddit, YouTube and the clock are fake. Tests are not in the zip.

- **Every suite of the project, together: 33 suites, 3,805 checks, 0 failed** (30 that run two at a time, and 3 that run one after the other because they depend on time: the job queue and the two loopback tests of the upload).
  **The 13 suites that touch Telethon itself were also run against Telethon 1.46.0** (the one of the project is 1.45.0): 1,489 checks, 0 failed.
- **New this round** (`tests/r15`, not in the zip):
  - `test_r15_jobqueue` (51 checks): the jobs that the bot really has at Sunday 00:00 with a first job that holds the loop for 1.4 seconds, and 15 jobs of 0.15 seconds each (all run, the leaderboard too);
    an every-minute job that runs once for the times it missed; a job with a grace time of its own; a job that is skipped anyway (more than an hour late) is logged and sent to the error chat with its name, due time, lateness and next time,
    through the real application; the report can't break the scheduler; the jobs that the queue keeps for the report are not kept for ever.
  - `test_r15_link_button` (81; **rewritten in Round 16 (1)**): the default colour is a small URL button inside a text, with no style, like the flair; the other three are the rows in the centre with their colour; the objects that Telegram gets
    (checked through Telethon's own serializer); the colours of the posts through the real service, with the next one never the same as the one before.
  - `test_r15_delete_button` (75): `/invite` and `/join`, in English and Persian, in a group: the request, the Accept and Reject that replace it, and the answer that can't be accepted: the Delete button is primary and Accept (green) and
    Reject (red) are as before; every other Delete button is still red; `get_delete_button` with and without a style. **16 of its checks fail on the code of zip 33.**
  - The suites of Rounds 13 and 14 that knew the old footer (the link as a centred row of the default colour) and the old default of the spoilers (one under the other) were rewritten for the new ones, with a variant that sets `stacked`.
- **Mutation tests**: I changed the code on purpose, one place at a time, in the way that would bring each problem back, and each time a test failed: **the job queue 29 of 29, the button with the link 19 of 19, the Delete button 17 of 17**, and the older lists
  that go through the same code (spoilers 28, layout of the media 3, pure functions 14, service 25 and 60, media of a post 63, links 23, markdown 39, last lines 35): all caught. Two entries had to change: one of the Delete list was in the code that
  this round did not touch (dropped), and one of the layout (an empty setting falls back to its default) became the same code when both layouts have the same default, so it was replaced by one that can be caught.
- **Coverage**: the 58 statements that this round changed or added are all run by the tests (20 suites under the coverage tool).
- **Crawl of the screens** (191 screens, as a Captain and as an Admiral, zip 33 against this one): **no difference** in any text, button, button colour or error. It shows the same two errors as in every crawl since Round 13 (a loan with no source and a Davy Back Fight with
  no players, which are data that the crawl made and the bot does not).
- Lint: pyflakes finds nothing in the 8 files; black (24.4.2, line length 99) leaves 5 of them as they are and wants in the other 3 (`Environment.py`, `message_service.py`, `screen_crew_invite.py`) the same lines as for zip 33, none of them one that this round wrote;
  compile is fine in Python 3.11, 3.12 and 3.13.
- Secret scan of the zip (file:line only): **3 lines look like a secret to the scanner and are not**: the example `API_HASH=0123456789abcdef...` and the example address of the database (with `<password>` where the password goes) of the setup steps in these notes, and the address of the public gist of
  FastTelethon in a comment of `Environment.py`. All three are in zip 33 too; nothing new matched. No password, token or cookie is in the code, the tests or the notes.

### What I could not verify

- **Nothing was sent to the real Telegram, Reddit or YouTube** (the sandbox has no network to them). So **not verified**: that the leaderboard is sent next Sunday on your host; how the button with the link and
  its place at the left look in your app; whether Telegram draws the cover of the spoiler on the pictures of a slideshow; the word at the top of the viewer of a GIF (5); YouTube (6).
- **What held the loop at 00:00 on Sunday** (1): the log does not tell it. The fix does not need to know, but the cause is still there.
- A job is lost when the bot is **not running** at its time (1, a): not changed.

## Round 16 (Dec 10 to Dec 12): the button with the link is centred and has no blue tint, the posts with a YouTube video, and the posts that were taken down

This round is pushed straight to `main` of the repository, one commit for each thing that you asked, so it is not a zip. Zip 34 is the commit `89f2e2e` (Round 15). Item 1 is the commit `a6aba37`; items 2 and 3 are the commit after it. The files that a commit changes are in its **Files** list.

What you asked, in the order of your messages:

1. (Dec 10, with a screenshot) "Why the reddit post link button is not in center?" Then: "If it can't be centred then remove that blue tint colour", and "From reddit post link button url alone not from flair".
2. (Dec 10) "If the bot detects any post with yt link when this necessary yt envs are not set then it avoids choosing that post to auto post on reddit time", and "If the user sends a reddit link which has a yt preview then the bot says I can't upload reddit posts which contains yt links".
3. (Dec 10) "If the user shared reddit post link and the reddit post was deleted/removed by the moderator of the subreddit then the bot says this reddit post was removed/deleted". For 2 and 3: "Ofcourse you can make the wordings better".
4. (Dec 10 to Dec 13) The JSON of the GIF of the Nico Robin bot, the JSON of one of our own messages, and the log of the bot when the same post was sent again, to make our GIFs the same (Round 15, 5): see 4 below. **Solved in the code in two commits: the second one has the cause (a flag of the upload).**

### 1. The button with the link is always centred, with a colour (`reddit_post_utils.py`, `reddit_service.py`, `Environment.py`, `rich_message_utils.py`)

- **Why it was not in the centre.** It could not be: Round 15 (2) sent the `default` colour as a button inside a line of text, and a line of text of a rich message has no alignment (Round 15 (2) said so). Only a row of buttons can be centred, and a row with no colour is grey.
- **What changed.** `default` is not a colour of the link button any more. The button is always the centred row, in `primary`, `danger` or `success`: the next one for each post, never the one before. `REDDIT_POST_BUTTON_STYLES` is `primary|danger|success`.
  If your setting still has the old value (`default|primary|danger|success`), the `default` in it is skipped with no error. A setting with none of the three colours in it (only `default`, or a typo) uses the three and logs an ERROR line, as a setting with a typo always did.
- **Only the button with the link.** The button of the **flair** is as it was: `REDDIT_POST_FLAIR_STYLES` is `default|primary|danger|success`, and its `default` is still the button with the light blue tint.
- **The code that goes away.** `inline_link_button` of `rich_message_utils.py` (Round 15) is out again, because nothing uses it: the file is the same as in zip 33. `DEFAULT_LINK_BUTTON_STYLE = "primary"` in `reddit_post_utils.py` is the colour of a link that is built with no colour
  (nothing in the bot does that; a row with no colour would be grey, which is what you did not want).
- **Not verified in the apps.** In your screenshot the green row (`success`) is in the centre. `primary` and `danger` are the same kind of block with another colour, but I have not seen them in your app.

### 2. A post with a video of YouTube, when the bot can't download from YouTube (`reddit_media_utils.py`, `reddit_post_utils.py`, `reddit_service.py`, `phrases_en.py`, `phrases_fa.py`, `Environment.py`)

- **When it applies.** The bot is "set up for YouTube" when **at least one** of `YTDLP_COOKIES_FILE`, `YTDLP_COOKIES` and `YTDLP_PROXY` has a value (a value of only spaces is no value). **This is how I read "when these envs are not set": none of the three.**
  With one of them set the bot downloads the video as before; and when YouTube still refuses, the post goes with its link and the error chat is told, as before. If you meant that **all three** are needed, it is one word (`any` -> `all` in `_can_download_from_youtube`).
- **What a "post with a YouTube link" is.** A post whose preview is a **video of YouTube**: a link post that Reddit shows as a video (`rich:video`), also a crosspost of one. A link to YouTube that Reddit does **not** show as a video, and a text that has a YouTube address inside, are sent as they always were
  (the bot has no video to download for them). The videos of the other sites (Vimeo, Streamable...) are downloaded as before, with none of the three set.
- **The timers.** A post with a video of YouTube is passed over: the next hot post is tried (then the fallback subreddits, as for a subreddit that has nothing new). **It is not remembered as seen**, so if you set one of the three later it is sent in a later run, as long as it is among the hot posts.
  The log has one `INFO` line for it (`Reddit post <link> has a video of YouTube and none of YTDLP_COOKIES_FILE, YTDLP_COOKIES and YTDLP_PROXY is set: not sending it`); it is not a warning, and the error chat is not told (it is not a fault). The check is made after the post is read again from its own page (Round 14, 7), because a list of hot posts may not say everything that a post has.
- **The links.** Whoever sends the link of such a post (or a message with up to three links, as always) gets this as a **reply to the message with the link**:
  - English: `❌ Sorry, I can't upload Reddit posts that contain YouTube links.`
  - Persian: `❌ متأسفم، نمی‌توانم پست‌های ردیتی که لینک یوتیوب دارند را آپلود کنم.`
  The language is the one of the group. If the bot can't write in the group, the error is logged (and does not stop the other links).
- **Changed behaviour.** With none of the three settings, a post with a YouTube video **used to be sent with its link and one report to the error chat**; now it is not sent. That is what you asked for.

### 3. A post that was taken down: the link says so (`reddit_post_utils.py`, `reddit_service.py`, `phrases_en.py`, `phrases_fa.py`)

- **What the bot says.** When someone sends the link of a post of one of the four subreddits of the bot that was taken down, the bot replies to the message with the link:

  | Taken down by | English | Persian |
  |---|---|---|
  | its author | `🗑 This Reddit post was deleted by its author.` | `🗑 این پست ردیت توسط نویسنده‌اش حذف شده است.` |
  | the moderators of the subreddit | `🗑 This Reddit post was removed by the moderators of r/<subreddit>.` | `🗑 این پست ردیت توسط مدیران ساب‌ردیت r/<subreddit> حذف شده است.` |
  | anyone else (Reddit, its spam filter, a legal request...) | `🗑 This Reddit post was removed.` | `🗑 این پست ردیت حذف شده است.` |

- **How the bot knows.** From `removed_by_category` of the post: `deleted` and `author` are the author; `moderator` and `automod_filtered` are the moderators (AutoModerator is theirs); **anything else that is not empty** is "removed". When Reddit says nothing there, the text of the post is looked at:
  a text that is exactly `[deleted]` is the author, `[removed]` is "removed". (Only an exact text: a post that has `[removed]` inside a longer text is a post.)
- **What is not said.** The link of a post of **another** subreddit is not answered (as always: the link may be anything). A post for adults is not answered either, unless it was taken down (then it is said, as it is not a post that the bot would have sent anyway). A post that is fine is sent as always.
  The timers skip a post that was taken down with no word, as before: nobody asked for it.
- **Not looked at:** if the post that a **crosspost** came from was taken down (the crosspost itself is fine for Reddit, and the bot sends what Reddit gives it).
- There is no pause between these answers: a message with three links of posts that were taken down gets three answers (it is the most that the bot looks at in a message).

### 4. The GIF showed "Video": the cause was one flag of the upload (`rich.py`, `reddit_media_utils.py`; the log and a rule in `reddit_post_utils.py`, `reddit_service.py`)

- **Nico Robin's JSON (Dec 10)**: a `heading`; a `buttons` block with **one** button (`cosply`, style `primary`, disabled: the flair of the post); and an **`animation`** block (`video/mp4`, 9 s, 640x360, 313,951 bytes, a thumbnail of 320x180, `need_autoplay: true`).
  The Bot API says `animation` (and not `video`) when Telegram has the file **marked as animated**.
- **The JSON of our message** (Dec 12; the message is of Dec 8, 07:22 IST) and **the one of the same post sent again on Dec 13** (15:11 IST) are the same: the media is a **`video`** block (`video/mp4`, 8 s, 800x450, 2,428,117 bytes) with no `need_autoplay`.
  The rest is the same kind of message as Nico's (the flair as a disabled button, "Show Description", the centred button of the link).
- **The log of Dec 13** says what happened, in order:
  - `reddit says post_hint=image, is_video=False, ... link=i.redd.it.gif, variants=gif+mp4; sent as animation (i.redd.it, 2 more places)`: the post is a GIF of i.redd.it, and **the bot took it for a GIF**;
  - `GIF downloaded, 2371 KB`: it is the size of the file that was uploaded (2,428,117 bytes): the mp4 copy that Reddit has of its GIF, which the bot sends as it is;
  - `the message goes with animation`: what the bot gave to Telegram is a GIF;
  - `WARNING ... Telegram kept no mark of a GIF in the animation that was uploaded, it shows it as a video (mime type video/mp4, 2428117 bytes, attributes: DocumentAttributeVideo, DocumentAttributeFilename)`:
    the bot did send the mark of a GIF, and **what Telegram made of the upload has none**.
- **The cause**: the upload told Telegram `nosound_video = true` for every GIF (since Round 13/14), as if it said "this video has no sound". **It does not say that.** The documentation of Telegram for `inputMediaUploadedDocument` says of it
  "Whether to send the file as a video even if it doesn't have an audio track", and that with it the attribute of animation is **not applied, even to a video that has no sound**. The docstring of `send_file` in Telethon says the same: "If set to True, the video will be displayed in Telegram as a video".
  So the bot asked Telegram to show each GIF as a video, and Telegram did it. (It was written from the old description of the flag, "the document is a video file with no audio tracks".)
- **What changed**:
  - **What Telegram is told of a GIF** (`_get_document_media`): the file name, the **mark of a GIF**, and the attribute of video with its duration and its size, which is what TDLib (the Bot API) tells. **No `nosound_video`**, and no `nosound` or `supports_streaming` on the attribute of video. What is told of a video is as before.
  - **The file of a GIF** (`fit_animation`): the documentation of Telegram says that its GIFs are "MPEG4 (h264) videos without sound". The file of this post was the mp4 of Reddit, sent as it came, and **I can't know if it has a sound track** (a file that has one is a video for Telegram, silent or not).
    Now a GIF whose file has a sound track **loses the track** (the picture is copied, not made again: it is fast and loses nothing), one that is not H.264 is made H.264, and one with a side longer than 1280 is made smaller (as before).
    There is an `INFO` line when it does one of them: `A GIF was fitted for Telegram: its sound track (aac) was taken out`.
  - The `WARNING` of the commit before stays: if Telegram still takes the mark off, the log says so, and says what it has instead.
- **The rule of the commit before** (a video whose finished file has no sound and lasts 30 seconds or less is a GIF, whatever Reddit calls it, see Files (3)) was written when the cause was thought to be the classification.
  **It was not the cause for this post** (the bot had taken it for a GIF). It stays: it is the same idea as the rule that was already there for a video that Reddit says has no sound, and it also covers the videos that Reddit says nothing of and the ones of other sites (RedGIFs...).
- **To see it**: send the link of the same post in the group again, and forward the new message to the same JSON bot: the media should say `animation`, with `need_autoplay: true`, like Nico's. If it still says `video`, send me the line `WARNING ... Telegram kept no mark of a GIF`
  of that post, and the line `A GIF was fitted for Telegram` if there is one.

### Files (1)

| File | What |
|---|---|
| `src/utils/reddit_post_utils.py` | `DEFAULT_LINK_BUTTON_STYLE`; the link is always a centred row |
| `src/service/reddit_service.py` | `_get_styles(setting, can_be_default)`: the link colours have no `default`; `_get_button_style` never gives `None` |
| `src/utils/rich_message_utils.py` | `inline_link_button` out (the file is the one of zip 33) |
| `resources/Environment.py` | `REDDIT_POST_BUTTON_STYLES` is `primary\|danger\|success`, and its comment |

No new setting, no new package. **Changed default**: `REDDIT_POST_BUTTON_STYLES` `default|primary|danger|success` -> `primary|danger|success`.

### Tested (1)

Everything runs with the code of the project; only Telegram, Reddit, YouTube and the clock are fake. The tests are not in the repository.

- **Every suite of the project, together, on exactly the files of this commit: 33 suites, 3,876 checks, 0 failed** (30 that run two at a time, and 3 that run one after the other because they depend on time).
  **The 13 suites that touch Telethon itself were also run against Telethon 1.46.0** (the one of the project is 1.45.0): 1,560 checks, 0 failed.
- `test_r15_link_button` was rewritten (**148 checks**): the link is a centred row with a colour in every post, never the colour of the post before; the three colours and nothing else; the old value of the setting; `default` alone; the objects that Telegram gets (checked through Telethon's own serializer);
  the flair keeps `default` and its tint. The suites of Round 13 that knew the old footer were changed to the new one.
- **Mutation tests** (I changed the code on purpose, one place at a time, in the way that would bring each problem back, and each time a test failed): the link button 14 of 14, the service 25 of 25 and 62 of 62, the pure functions 14 of 14, the media of a post 63 of 63, the links 23 of 23: all caught.
- Lint: pyflakes finds nothing in the 4 files; black (24.4.2, line length 99) leaves 3 of them as they are and wants in `Environment.py` the same 5 places as for zip 33, none of them one that this round wrote; the 4 files compile in Python 3.11, 3.12 and 3.13.
- Secret scan of the repository files (file:line only): the same **3 lines** as in Round 15 look like a secret to the scanner and are not (the example `API_HASH=0123456789abcdef...` and the example address of the database of the setup steps in these notes, and the address of the public gist of FastTelethon in a comment of `Environment.py`). Nothing new matched.

### What I could not verify (1)

- Nothing was sent to the real Telegram (the sandbox has no network to it). So **not verified**: how the `primary` and `danger` rows look in your app, and that the row is in the centre in every app (the `success` one is in your screenshot).

### Files (2)

| File | What |
|---|---|
| `src/utils/reddit_media_utils.py` | `YOUTUBE_HOSTS`, `is_youtube_link`; `is_video_link` and it share `_is_link_of` |
| `src/utils/reddit_post_utils.py` | `has_youtube_video`, `get_post_removal` and what it says (`POST_DELETED`, `POST_REMOVED_BY_MODERATORS`, `POST_REMOVED`) |
| `src/service/reddit_service.py` | `_can_download_from_youtube`, `_tell_user`, the check of YouTube in `_send_submission`, the check of a post that was taken down in `_post_link`, `_get_removal_text` |
| `resources/phrases_en.py`, `resources/phrases_fa.py` | 4 phrases: `REDDIT_POST_YOUTUBE_NOT_UPLOADED`, `REDDIT_POST_DELETED`, `REDDIT_POST_REMOVED_BY_MODERATORS`, `REDDIT_POST_REMOVED` |
| `resources/Environment.py` | the comment of `YTDLP_COOKIES_FILE`, `YTDLP_COOKIES` and `YTDLP_PROXY` says what the bot does when none of them has a value |

No new setting, no new package. **Changed behaviour**: with none of `YTDLP_COOKIES_FILE`, `YTDLP_COOKIES` and `YTDLP_PROXY` set, a post with a video of YouTube is not sent (before: sent with its link and an error report).

### Tested (2)

Everything runs with the code of the project; only Telegram, Reddit, YouTube and the clock are fake. The tests are not in the repository.

- **Every suite of the project, together, on exactly the files of this commit: 34 suites, 4,138 checks, 0 failed** (31 that run two at a time, and 3 that run one after the other because they depend on time).
  **The 14 suites that touch Telethon itself were also run against Telethon 1.46.0** (the one of the project is 1.45.0): 1,822 checks, 0 failed.
- `test_r16_youtube_removed` is new (**262 checks**). The addresses of YouTube (`youtu.be`, `youtube.com` and its subdomains; not `notyoutube.com`, not `youtube.com.example.test`, not another scheme) and the posts that have a video of YouTube (a link post that Reddit shows as a video, a crosspost of one; not a link with no preview, not a text that has the address in it, not a video of Reddit, a picture or a gallery);
  each of the three settings alone, all together, none, and a value of only spaces; the timer (the post is passed over and the next hot one is sent, it is not remembered, one `INFO` line, the error chat is not told, the fallback subreddit is tried, a video that is only seen when the page of the post is read again; with a setting, the video is downloaded as before);
  the links (the reply, in English and Persian, in a topic, with each setting, three links in a message, and a notice that can't be sent: `Forbidden`, `NetworkError`, `RetryAfter` and an error that nobody expected, none of them stops the other links);
  the posts that were taken down (each value of `removed_by_category`, the texts `[removed]` and `[deleted]`, the name of the subreddit, a post for adults, a post of another subreddit reached by a link that does not name it, a post that is fine, one that doesn't exist, the timers); and the four phrases in both languages.
- `test_r13_service` (its YouTube cases) sets a proxy now: with none of the three settings the bot no longer sends a post with a YouTube video, which is the change of this commit.
- **Mutation tests** (I changed the code on purpose, one place at a time, in the way that would bring each problem back, and each time a test failed): the new code **82 of 82** (81 the first time; the one that nobody noticed was a gap of my test, a post that was taken down in another subreddit reached by a link that does not name it, and it is noticed now),
  the links 23 of 23, the service 25 of 25 and 62 of 62, the pure functions 14 of 14, the media of a post 63 of 63, and the 2 entries about the sites of videos that this round moved 2 of 2.
- Lint: pyflakes finds nothing new in the 6 files (what it says of the two phrases files is what the repository already had); black (24.4.2, line length 99) wants no new place in any of them (`Environment.py` 5, `phrases_en.py` 6, `phrases_fa.py` 49: the same as before); the 6 files compile in Python 3.11, 3.12 and 3.13.
- Secret scan of the files of this commit (file:line only): the same **3 lines** as before look like a secret to the scanner and are not (the example `API_HASH=0123456789abcdef...` and the example address of the database of the setup steps in these notes, and the address of the public gist of FastTelethon in a comment of `Environment.py`). Nothing new matched.

### What I could not verify (2)

- **Nothing was sent to the real Telegram, Reddit or YouTube** (the sandbox has no network to them), so **not verified**: what `removed_by_category` has for each way of taking a post down **today** (the values that I used are the ones that I know: `deleted`, `author`, `moderator`, `automod_filtered`, and for the rest
  `reddit`, `anti_evil_ops`, `community_ops`, `legal_operations`, `copyright_takedown`, `content_takedown`; any other value is also "removed"); that the preview of a YouTube link of your subreddits is always `rich:video` (it is in my tests, which are built like the posts that I have seen);
  how the notices (the emoji, the Persian words) look in your app. **The wording is mine: tell me the words that you want** and it is a change in 4 lines of each phrases file.
- That a post that was **removed** by moderators still gives its `removed_by_category` to the account of the bot (Reddit hides the text and the media of it; the field is the one that the timers have used since Round 12 to skip these posts, so I expect it).

### Files (3)

| File | What |
|---|---|
| `src/utils/reddit_post_utils.py` | `get_made_video_kind`: what a video is once its file is made (sound -> video; no sound and 30 seconds or less -> GIF; else what it was) |
| `src/service/reddit_service.py` | `_set_kind_of_made_video` (used by `_prepare_videos`, where the old "has sound -> video" lines were, and by `_download_external_video`); the `INFO` line `the message goes with ...` in `_send_rich_message`; the line of the video of another site says if it has sound |
| `src/tg_compat/rich.py` | `_check_animation_mark`: a `WARNING` when Telegram's answer to the upload of a GIF has no mark of a GIF |

No new setting, no new package. **Changed behaviour**: a video whose finished file has no sound and lasts 30 seconds or less is sent as a GIF (autoplay, loop, "GIF" in the viewer) even when Reddit does not say that it is one; before, only when Reddit said `is_gif`, or said that it has no sound.
The same for the videos of other sites that have no sound (RedGIFs...).

### Tested (3)

Everything runs with the code of the project; only Telegram, Reddit, YouTube and the clock are fake (the downloads of the files are replaced by files that are said to have sound or not). The test is not in the repository.

- **The 34 suites of the earlier rounds were not run again for this commit**: they were in my work area, which was replaced, and they are not in the repository (they were last run on the commit before this one: 34 suites, 4,138 checks, 0 failed). What this commit changes is the few lines that decide GIF or video of a video that was made, and one check of what Telegram answers.
  I wrote **one new test of them, `test_r16_gif_kind` (80 checks)**, with the real modules of the project and a throwaway database in memory.
- `test_r16_gif_kind`: the rule (13 cases, with the limit of 30 seconds, the length that is not known, a length of 0, a GIF that Reddit says is one and lasts 45 seconds); `_prepare_videos` and `_download_external_video` (a video of Reddit with the sound not said and a silent file; with a sound in the file; taken for a GIF but with a sound in the file; Reddit's GIF, for which the sound is not even asked for;
  a silent video of 45 seconds; RedGIFs and YouTube; the second of two media of a post, named in the log); the way from what Reddit sends to the block and to the `PageBlockVideo` of Telethon (7 posts: `is_gif` false or missing, the sound said or not, a silent file or one with sound: `animation` with autoplay and loop only for the silent ones, and the `INFO` line of what the message goes with);
  and what Telegram answers to an upload (the mark kept, the mark lost, no attribute at all, a video that has no mark to lose; the text of the warning; the message still goes).
- **Mutation tests** (I changed the code on purpose, one place at a time, in the way that would bring each problem back, and each time the test failed): **16 of 16** (the rule without the promotion, the limit one second short, the sound not making a video, a length of 0 or not known counting, the call missing in `_prepare_videos` or in `_download_external_video`, the kind not replaced, the logs, the check of the mark missing, inverted, or for videos too).
- Lint: black (24.4.2, line length 99) wants no place in the 3 files (none of them had one); pyflakes finds nothing; the 3 files compile in Python 3.13 (this time only that version: they also parse for 3.10 to 3.12).
- Secret scan of the files of this commit (file:line only): **nothing new**. In the 3 code files nothing matched. In these notes the scanner still flags what it always did, and none of it is a secret: the placeholder of the `API_HASH` example near the top, the example database address with `<password>` in the setup steps, and the lines of the earlier rounds that talk about those two.

### What I could not verify (3)

- **Nothing was sent to the real Telegram, Reddit or YouTube.** So **not verified**: that your app says "GIF" for the message that the bot sends now (it should: it is the same kind of block as Nico's `animation`, with the mark of a GIF on the file); what Reddit says (`is_gif`, `has_audio`) for the post of Dec 8;
  and whether the cause of your "Video" was the classification (what this commit fixes when the file is silent) or Telegram not keeping the mark (what the new `WARNING` would show). **If it is still "Video", the lines of the log of that post tell which one.**
- A video that has a **sound track that is silent** (the file has sound, but nobody can hear it) is still a video: only a file with no sound at all is taken for a GIF.

### Files (4)

| File | What |
|---|---|
| `src/tg_compat/rich.py` | `_get_document_media`: a GIF is told to Telegram as TDLib tells it (file name, mark of a GIF, video with duration and size), with **no `nosound_video`**, no `nosound` and no `supports_streaming`; a video is told as before |
| `src/utils/reddit_media_utils.py` | `fit_animation`: a GIF whose file has a sound track loses it (the picture is copied), one that is not H.264 is made H.264, one that is too big is made smaller (as before); `INFO` line of what it did |

No new setting, no new package. **Changed behaviour**: the GIFs of the posts are uploaded as GIFs (Telegram keeps the mark), and their file has no sound track.

### Tested (4)

Everything runs with the code of the project and a real ffmpeg; only Telegram and Reddit are fake. The tests are not in the repository.

- **The 34 suites of the earlier rounds were not run again for this commit either** (see Tested (3)); the last time was on `4499ca3`.
- `test_r16_gif_upload` (**51 checks**): what is told to Telegram of a GIF (no `nosound_video`, the mark of a GIF, the attribute of video with its duration and size, none of `nosound` or `supports_streaming`, the thumbnail, the request can be made into bytes), of a video (as before), and of a GIF that stayed a `.gif` file;
  `fit_animation` with real files made by ffmpeg: H.264 with no sound (the same file, nothing said), with a sound track (the track is gone, the picture is the same **frame by frame**, the first file is removed, the log says it), with a **silent** track (it goes too), MPEG-4 part 2 (made H.264), 1920x1080 with sound (1280x720, H.264, no sound),
  the limit (1280x720 is left, 1290x720 is made smaller with even sides), a `.gif` file (left; too big: made a video), a file that ffmpeg can't read (left, nothing said), no ffmpeg (left), ffmpeg that fails or makes an empty file (left, a warning, the file is not removed); and through `_fit_media` of the service (a GIF with sound loses it, a video keeps its sound).
- `test_r16_gif_kind` (80 checks, of the commit before) passes again.
- **Mutation tests**: **20 of 20** (`nosound_video` back for GIFs, or for every video; no mark of a GIF, or on videos too; `supports_streaming` or `nosound` on a GIF; the sound, the codec or the size not looked at; a `.gif` file or a file that can't be read taken for not H.264; the limit at 1280 exclusive;
  the picture always made again instead of copied; the sound kept; the first file not removed, or the wrong one; an empty file accepted; no log; the service not fitting GIFs).
- Lint: black (line length 99) wants no place in the 2 files; pyflakes finds nothing; they compile in Python 3.13 (this time only that version) and parse for 3.10 to 3.12. Secret scan of the 3 files of this commit (file:line only): nothing matched in the 2 code files; in these notes only what it always flags (see Tested (3)).

### What I could not verify (4)

- **Nothing was sent to the real Telegram.** So **not verified**: that Telegram keeps the mark of a GIF now and your app says "GIF". What says that it should: the documentation of Telegram and the docstring of Telethon about `nosound_video`, and the log of Dec 13, in which the mark was gone with that flag and nothing else was found.
- **Whether the mp4 of Reddit for this post has a sound track** (I can't download it from here). The code takes the track out if there is one, and says so in the log, so the next log tells.
- If it still says "Video" after this, **the cause is not this one only**, and the `WARNING` and the line of the fit say what the file and Telegram's answer were.

## Round 17 (Dec 13 to Dec 18): Reddit in the /settings of every group: its own screens, up to 5 subreddits, posts at the whole hours of a time zone, instant posts, the posts of links with rules, and the deletion of the posts of the bot

This round is pushed straight to `main` of the repository, as a commit (`6831f46`) on top of `4e37d46` (the GIF commit of Round 16), so it is not a zip. The new name of one setting (see 10) is a second, small commit after it. The files that it changes are in **Files**.

What you asked (Dec 13, one message), in its order:

1. A separate **Reddit** option in the `/settings` of a group, with a switch to turn Reddit on and off, and the old Reddit toggle taken out of **Features**.
2. Up to **5 subreddits** that a group can set. The 5 that it starts with are r/OnePiece, r/MemePiece, r/OnePieceTheories, r/OnePiecePowerScaling and r/OnePieceSpoilers, with **One Piece and Meme Piece on** when Reddit is turned on.
3. A switch to **upload the posts of the links that people send**, with the choice of **admins only or everyone**, the choice of the links of **the subreddits that are on only, or of all subreddits**, and a switch to **delete the link** after the bot uploaded its post.
4. A **frequency**, 2 hours by default: a post of the 1st subreddit, 2 hours later one of the 2nd, and so on through the subreddits that are on, then the 1st again.
5. A **time zone** (the code of the time zone of the private /settings is reused), IST by default; the posts are sent at the **whole hours** of it (00:00, 01:00, 02:00 ... minutes 00).
6. **Instant posts**: a post is sent as soon as a new post is made on a subreddit that is on. While it is on, the frequency and the time zone are off; turning it off turns on again the ones that it turned off.
7. **Auto delete** with 15m, 30m, 1h, 2h, 6h, 12h and 48h, off by default (since Dec 19: 3h instead of 2h, 24h added, and an on/off switch on its screen, see Round 20).
8. **Delete the previous post** when a new one is sent: for the posts that the bot sends by itself, not for the ones of the links.
9. A **capacity** of 2, 3, 4, 5, 10, 15 or 20: only that many of the latest posts of the bot are kept. (On Dec 17 you asked for another name for it: it is called **Keep latest** now, see 10.)
10. A subreddit that has nothing to post at its turn is **skipped** (your example with 4 subreddits at 2:00 am): the next one is tried, and so on. The skipped one waits for its turn again, and the next time starts after the one that posted.
11. **Persian** translations.
12. **Colours**: on is green (`success`), off is red (`danger`), as in the other group settings.
13. Every group gets it, not only the support group.

**How I read two of the words.** "Post episodes in that timezone" is read as "post the Reddit posts": nothing else in the bot is posted at the hours of a group. "The support group" is read as the main group (`MAIN_GROUP_ID`), which is the only one that had Reddit before.

### 1. The screens (`screen_settings_reddit.py`, `screen_settings.py`, `Screen.py`, `Command.py`, `Emoji.py`, `Feature.py`, `screen_settings_features.py`, `group_chat_manager.py`)

- The `/settings` of every chat of a group (the group, and each topic of a group with topics, each has its own settings) has a **Reddit** button under **Features**. **The Reddit toggle is gone from Features**: `Feature.REDDIT_POST` is not in `Feature.get_all()` any more, and its button in an old `/settings` message changes nothing.
  The value stays in the enum because the chats that changed it before are the starting point of the Reddit switch of the main group (see 6).
- Only an admin of the chat can use the 7 new screens (`only_by_chat_admin=True`, as the buttons of `/settings` are limited to the admin who opened it). **Back** goes one screen back, and from the main Reddit screen to `/settings`.
- **The main screen** says whether Reddit is on, the subreddits that are on, how often it posts (or "as soon as they are posted", or "none"), when the **next post** is (in the time zone of the group), and what the links do. Its buttons:

  | Row | Buttons |
  |---|---|
  | 1 | **Reddit** (switch) |
  | 2 | Subreddits (2/5) · Links |
  | 3 | Frequency: 2 hours · Time zone |
  | 4 | Instant posts (switch) · Delete previous (switch) |
  | 5 | Auto delete: off · Keep latest: off |

- **Colours.** A switch is green when on and red when off. A button that opens a screen has the colour of what it sets (Links, Frequency, Time zone, Auto delete and Keep latest: green if what they set is on, red if it is off). **Subreddits** has no colour: its list is not on or off, some of its subreddits are.
  On the screens that pick one value from a list (frequency, auto delete, keep latest) and the two-choice pairs of the links screen the picked one is green and the others have no colour, which is what the language and auto delete screens of `/settings` already do.
- **Subreddits.** One switch for each subreddit (green/red), `➕ Add` (only while there are fewer than 5) and `✏ Edit`. In Edit mode each subreddit has `✏ r/name` (change it) and a red `🗑` (remove it), and there are `➕ Add`, `🔄 Default subreddits` (the 5 of your list, One Piece and Meme Piece on) and `✅ Done`.
  **Add** and `✏ r/name` ask for the name in a **reply to the message of the bot** (`OnePiece`, `r/OnePiece` or the link of the subreddit all work). **Any admin of the chat** can answer, within 10 minutes, and the bot deletes the answer if it is allowed to. The bot asks Reddit about it first: a subreddit that doesn't exist, a private / banned / quarantined one and an **NSFW** one are refused with the reason, and so are one that is already in the list and a full list;
  when Reddit can't answer right now the bot says so and adds nothing. After a refusal the same message asks again (the 10 minutes start over).
- **Links.** `Upload posts from links` (switch) · `Admins only` / `Everyone` · `Enabled subreddits` / `All subreddits` · `Delete the link after posting` (switch). If the last is turned on and the bot can't delete messages there (it is not an admin, or has no "Delete messages" right) it is turned on anyway and a popup says what to give the bot.
- **Frequency**: a switch, and 1, 2, 3, 4, 6, 8, 12 and 24 hours. **Time zone**: a switch, `🔄 Change time zone` (the location is asked for in a reply, as for the subreddits; **the code of the private time zone screen is used**, `get_timezone_from_location`) and `🔄 Default (Asia/Kolkata)`; the screen says the time there now, the zone and its UTC offset.
  **Auto delete**: off, 15m, 30m, 1h, 2h, 6h, 12h, 48h (since Dec 19: off, 15m, 30m, 1h, 3h, 6h, 12h, 24h, 48h, with an on/off switch, see Round 20). **Keep latest**: off, 2, 3, 4, 5, 10, 15, 20.
- While **Instant posts** is on the Frequency and Time zone screens say so, and a change there is refused with a popup (they are off, see 3).
- The 7 screens are registered as commands, and `group_chat_manager.manage` looks at a message in this order: the reply of an admin to a question of the bot, then the links, then the commands.

### 2. How a post is chosen on the schedule (`reddit_group_service.py`, `reddit_service.py`)

- **When.** The frequency is one of the numbers of hours that divide the day (1, 2, 3, 4, 6, 8, 12, 24), so with the time zone on the posts are at the whole hours of it that the number goes into: every 2 hours is 00:00, 02:00, 04:00... in the time zone of the group (IST by default), and it is the same times every day, whenever Reddit was turned on.
  **The first post is at the next of those times, not at once.** With the time zone off the posts are every N hours counted from the last post.
- **Whose turn.** The chat remembers the subreddit that posted last. The next turn is the next subreddit that is **on** in the list order, starting after it and going round to the first again (3 on: 1, 2, 3, 1...).
- **Skipping (your 2:00 am example).** At the time the bot takes the 10 hot posts of the subreddit whose turn it is and sends the first one that the chat does not have yet. If there is none, that subreddit is skipped and the next one is tried, and so on round the list. The one that posts becomes the last one, so the next time starts after it: the skipped subreddits wait for their turn again.
  If **no** subreddit has a post, nothing is sent and the chat waits for its next time.
- **What counts as a post that can be sent**: one that is not stickied, not for adults (NSFW), not taken down, and not one that the chat already got: the bot remembers the last 300 posts of each chat (the deleted ones too, so a hot post is not sent twice), and the ones that it gave up on. A post that the bot can't send (for example a YouTube video that can't be downloaded, see Round 16) is passed over and the next of the 10 is tried. How a post is made and sent is what the earlier rounds made it.
- **When something fails.** If Reddit or Telegram fail (not "nothing to post") the chat is tried again after 5 minutes, 3 tries in all for each time (the first and two more), and then it waits for its next time. An error that nobody expected is reported to the error chat once for each time that a chat is due.
- **One timer for everything.** `CRON_REDDIT_GROUP_POSTS` (default every minute) starts a run in the background that sends what is due, looks at the new posts of the chats with instant posts, and deletes the posts that have to be deleted. It does not contact Reddit when nothing is due. 2 chats are sent their post at the same time (a post can be a video that is downloaded and put together), the hot posts of a subreddit are asked for once for all the chats of a run, and a chat that fails does not stop the others.

### 3. Instant posts (`reddit_group_service.set_instant_enabled`)

- Turning **Instant posts** on turns the frequency and the time zone **off** (if they were on) and remembers which of them it turned off. Turning it off turns on again **only those**: if an admin had turned the time zone off himself before, it stays off.
- With it on, a new post of a subreddit that is on is sent when it is at least about 90 seconds old (so that its video is ready and the moderators had time to take down what does not belong) and no older than 60 minutes, at most 3 posts for a chat each time that the bot looks (every minute), and **only the posts that were made after instant posts were turned on** (the posts that were already there are not sent). NSFW, stickied and removed posts are skipped, as are the ones that the chat already has.
- The frequency and the time zone can't be changed while it is on (a popup says why). The main screen says "as soon as they are posted".

### 4. The posts of links (`reddit_service.manage_message_links`, `reddit_group_service`)

- It works in **every group chat that has Reddit on and `Upload posts from links` on** (it was only the main group before). Reddit off means no posts of links either.
- **Admins only / Everyone** (default everyone); **Enabled subreddits / All subreddits** (default enabled subreddits: the link of a subreddit that is not on in the list is ignored without a word; with All subreddits a post of any subreddit is uploaded). A post for adults (NSFW) is still not uploaded and nothing is said, as in Round 16.
- **Delete the link after posting** (default off): the bot deletes the **whole message** of the person, also the other words that were in it, after it sent the posts of **all** its Reddit links. If a link of the message is not sent (a post that was taken down, one for adults, one that couldn't be got), or the message has a link that the chat doesn't take (another subreddit, with Enabled subreddits), or it has **more than 3 links** (the bot looks at the first 3), **the message stays**.
  The post is then **not a reply** to the message (it is going to be gone). Needs the right to delete messages: it is checked when the switch is turned on (see 1), and without it the message stays and nothing is said.
- The rest is as in Round 16: the bot looks at the first 3 different links of a message; a YouTube video that can't be downloaded and a post that was taken down get their notice as a reply, and for any other link that does not lead to a post nothing is said. The posts are sent in the topic of the message, in the language of the group.
- Not done: a message sent as the **anonymous admin** of the group is not handled. In a group that is not the main one the bot has to be an admin or have privacy mode off to see the plain messages that have the link.

### 5. Deleting the posts of the bot (`reddit_group_service.select_posts_to_delete`, `reddit_service._delete_posts`)

| Setting | What it does | Which posts |
|---|---|---|
| **Auto delete** (15m ... 48h, off by default) | a post is deleted that long after it was sent | **all** the posts of the bot in the chat, also the ones of links |
| **Delete previous** (off by default) | only the latest of them is kept: when the bot sends a new post, the one before it is deleted | only the posts that the bot chose (schedule and instant posts; I read "sent with intervals" as "chosen by the bot"), **not the ones of links** |
| **Keep latest** (2 ... 20, off by default; `capacity` in the code) | only the latest N posts are kept, the older ones are deleted | **all** the posts of the bot in the chat |

- They all work together, and a post is deleted when **any** of them says so. A setting that is turned on later is applied to the posts that are already there (Keep latest 5 with 12 posts in the chat: the 7 older ones are deleted; at most 25 deletions for a chat in a run, the rest in the next run). Since Dec 26 an admin can take a post out of all three with `/keep` in reply to it (see Round 21).
- **The 48 hours of Telegram.** A bot can't delete a message that is older than 48 hours, so 48h is done at **47 h 50 min** (`MAX_AUTO_DELETE_MINUTES`), and a post that can't be deleted any more (too old, or the message is already gone) is given up on and not tried again.
- The bot deletes its own messages, so none of these needs a right. The memory of a chat keeps the row of a deleted post, so it is not sent again.

### 6. What a group starts with, and the main group (`reddit_group_service.get_settings`)

- The settings of a chat are made the first time that they are needed, with: Reddit **off**, the 5 subreddits (One Piece and Meme Piece on), links on / everyone / enabled subreddits / do not delete, frequency 2 hours, time zone `Asia/Kolkata` on, instant off, auto delete, delete previous and keep latest off.
- **Reddit is off in every group except the general chat of the main group**, which had the posts before. Its switch starts as its old Reddit Post toggle was (on, unless its admins turned it off), the posts that the bot had sent to it (table `reddit_group_post`) are remembered so none of them is sent again, and its schedule starts at the next whole hour of IST.
- **Changed behaviour of the main group.** Before it got **one post every hour** in total (the One Piece timer at the even hours and the Meme Piece one at the odd hours, and 2 other subreddits when they had nothing). **Now it gets one every 2 hours** (your default), from the subreddits that are on in its list, in their order. For one an hour: Reddit -> Frequency -> 1 hour.
  Also gone: the random order of the fallback subreddits. The skipping of 2 above takes its place, and it goes through the list of the group.

### 7. Settings of the project and the database

- **New**: `CRON_REDDIT_GROUP_POSTS` (default `*/1 * * * *`), `ENABLE_TIMER_REDDIT_GROUP_POSTS` (True), `SHOULD_LOG_TIMER_REDDIT_GROUP_POSTS` (False: it would log every minute), `SHOULD_RUN_ON_STARTUP_REDDIT_GROUP_POSTS` (False). The timer is off when `ENABLE_REDDIT_POSTS` is False, as the old ones were.
- **Removed** (they are not read any more; if they are set in your deployment nothing happens): `CRON_REDDIT_POST_ONE_PIECE` and `CRON_REDDIT_POST_MEME_PIECE` with their `ENABLE_TIMER_`, `SHOULD_LOG_TIMER_` and `SHOULD_RUN_ON_STARTUP_` flags, `REDDIT_ONE_PIECE_SUBREDDIT`, `REDDIT_MEME_PIECE_SUBREDDIT` and `REDDIT_FALLBACK_SUBREDDITS`. The subreddits are the ones of the group now.
  The rest is as it was: `ENABLE_REDDIT_POSTS`, the Reddit keys, and all the settings of how a post looks.
- **3 new tables**, made by the code at the start like the other models, nothing to run by hand: `group_chat_reddit` (one row for each chat: the switches, the frequency, the time zone, the time of the next post, what is deleted, and what the bot waits for in a reply), `group_chat_reddit_subreddit` (the 5 places of a chat) and `group_chat_reddit_post` (each post that a chat got or remembers: link, subreddit, message id, how it came, when, if it was deleted).
  The old table `reddit_group_post` is not changed (it is only read once for the main group, see 6). A restart of the bot ends the posts that were being sent; the chats that are due are picked up by the next minute.

### 8. A bug that I found in the time zone texts and fixed (`date_service.get_utc_offset`)

- **Not caused by this round, it was in the repository.** `get_utc_offset` divided the offset in **seconds** and printed the remainder as if it was minutes: **India showed `+05:1800`** (and Nepal `+05:2700`), and a negative half-hour zone (Marquesas) showed the wrong hour (`-10:1800`). It showed up when I tested the time zone screen of the group, which has the same text.
- It now says `+05:30`, `+05:45`, `-09:30`... (the minutes of the offset). The function is shared, so **the private time zone screen and the texts of the predictions** that show an offset are also right now for the zones that are not on a whole hour; the zones on a whole hour (`+01:00`, `-05:00`) say the same as before.

### 9. Persian

- 67 new phrases in `phrases_en.py` and the same 67 in `phrases_fa.py` (the names of the screens, buttons, the notices and the questions of the bot). The same placeholders, bold marks and line breaks in both; every phrase that the new code uses exists in both languages; each screen was rendered in both and checked as MarkdownV2 (every `( ) _ [ ] ~ > |` escaped, the `*` even, the popups with no markup and 200 characters or less).
- **The Persian words are mine**, as the wording of the notices of Round 16 was: tell me the ones that you want and it is a change in `phrases_fa.py`.

### 10. The name of the capacity setting (Dec 18)

You said that the name capacity sounds awful. The setting is called **Keep latest** now: the button says `Keep latest: 5` (or `Keep latest: Off`), its screen is titled **Keep latest** and asks how many of the latest posts of the bot to keep, and in Persian it is **حفظ آخرین‌ها** (it was ظرفیت). I chose it because it says what the setting does: only the latest N posts stay and the older ones are deleted. If you want another word (`Max posts`, `Post limit`...) it is the 2 phrases of each language that carry it (`GRP_KEY_REDDIT_CAPACITY` and `GRP_TXT_REDDIT_CAPACITY`) and nothing else. The Persian word is mine, like the others.

Only the words that people see changed (`resources/phrases_en.py` and `resources/phrases_fa.py`). Inside, the setting is still `capacity` (the column of the table `group_chat_reddit`, `CAPACITY_VALUES`, `Screen.GRP_SETTINGS_REDDIT_CAPACITY`), so **nothing is migrated**. A settings message that is already open in a chat keeps the old word until someone presses a button on it; its buttons still work, because the name of the screen inside them did not change. In the sections above the name was changed too, wherever they say what is shown.

### Files

| File | What |
|---|---|
| `src/model/GroupChatReddit.py` (new) | the Reddit settings of a chat (table `group_chat_reddit`) |
| `src/model/GroupChatRedditSubreddit.py` (new) | the 5 places of subreddits of a chat |
| `src/model/GroupChatRedditPost.py` (new) | the posts that a chat got or remembers |
| `src/model/enums/RedditPostSource.py` (new) | how a post got to a chat: schedule, instant, link, only remembered |
| `src/service/reddit_group_service.py` (new) | the rules, with no Telegram or Reddit in them: the defaults, the turn order, the whole-hour times, the lock of the instant posts, what is due, what is deleted, what a subreddit name may be |
| `src/chat/group/screens/screen_settings_reddit.py` (new) | the 7 screens, and the reading of the replies of the admins |
| `src/service/reddit_service.py` | the timer is for the chats now (`manage`): the schedule, the instant posts, the deletion, the posts of links by the rules of the chat, `check_subreddit`; how a post is made and sent is what it was |
| `src/service/timer_service.py`, `src/model/enums/Timer.py`, `resources/Environment.py` | one timer (`REDDIT_GROUP_POSTS`) instead of two; the settings of 7 |
| `src/chat/group/group_chat_manager.py` | the reply of an admin, then the links of every chat, then the commands; the dispatch of the 7 screens |
| `src/chat/group/screens/screen_settings.py`, `screen_settings_features.py` | the **Reddit** button; Reddit out of **Features** |
| `src/model/enums/Screen.py`, `Command.py`, `Feature.py`, `Emoji.py` | the 7 screens `G30` to `G36` and their commands (admin only), `Feature.REDDIT_POST` out of the lists, the pencil `✏` |
| `src/service/date_service.py` | `get_utc_offset` (see 8) |
| `resources/phrases_en.py`, `resources/phrases_fa.py` | 67 phrases each |

**Changed behaviour** (in short): the main group gets a post every 2 hours and not every hour (it can be set back to 1 hour); the order of the subreddits is the one of the group and the fallback list and the random order are gone; the links work in every group that has Reddit on; the settings of the project in 7 above; the offset text of the zones that are not on a whole hour.

### Tested

Everything runs with the code of the project; only Telegram, Reddit and the clock are fake, and the database is a throwaway one in memory (SQLite). **The tests are not in the repository.**

- **The 34 suites of the earlier rounds were not run again.** They were in a work area that was replaced and they are not in the repository (last run on `4499ca3`: 34 suites, 4,138 checks, 0 failed). What I ran are the new suites below, and the two GIF suites of Round 16 (`test_r16_gif_kind`, 80 checks, and `test_r16_gif_upload`, 51 checks), which pass again.
- **New suites: 1,993 checks, 0 failed** (+ 131 of the GIF suites = 2,124). On **Python 3.13 and on Python 3.11.18, the version of your `Dockerfile`**, with the packages of `requirements.txt` (Telethon 1.46.0 in the test environment, the one of the project is the one in the file).
  - `test_reddit_group_service` (261) and `test_reddit_group_service_2` (72): the defaults and the main group (the old toggle, the old posts remembered), the subreddit rules (names, links, 5 at most, duplicates, rename, remove, defaults), the turn order, the whole-hour times (IST, New York with its summer time, a zone that is not on a whole hour, 24 hours, the time zone off), the lock and restore of the instant posts (also when the admin had turned one off himself), what is deleted (each of the three settings alone and together, the 48 hours, a chat with many posts) and what is due.
  - `test_reddit_scheduler` (211): the timer with a fake Reddit and a fake Telegram: your example of 4 subreddits at 2:00 and 4:00 am, 3 subreddits going round, nothing to post anywhere, the filters, topics, language, a failure of Reddit or of Telegram and its retries (every 5 minutes, 3 tries in all), two chats at once and a chat that fails, a chat that becomes due while the run goes on, the instant posts (age, how many, only the new ones), and the three deletions with the 48 hour limit.
  - `test_reddit_links` (128): Reddit off, links off, admins only / everyone, enabled / all subreddits, delete the link (and when it is not deleted, also with more than 3 links in the message), topics, replies in a group that has no topics, the limits of jobs, language.
  - `test_reddit_screens` (1,306): the real keyboards, taken through the real code of the callbacks: `/settings` and Features without the toggle, every button of the 7 screens, the colours (on green, off red, the pick-one lists), Back never loops, the length of the callback data (the longest is 57, the limit is 64), the replies (the wrong person, the wrong message, too late, an NSFW / private / unknown subreddit, two admins at the same time), each chat has its own settings, the commands are admin only, the order of `manage`, and the phrases of 9 in both languages, with a check that the old name of Keep latest is shown nowhere, in either language.
  - `test_date_offset` (15): `get_utc_offset` against an independent computation for **all the ~600 time zones** of the system, and known ones (India, Nepal, Marquesas, Newfoundland, New York).
- **Mutation tests** (I broke the code on purpose, one place at a time, in the way that would bring each problem back: the turn order, the retries, the whole-hour times, keep latest / auto delete / delete previous, the lists of values, the lock of the instant posts, the filters of the links, the colours, the Back keys, the commands, the phrases, the offset): **118 changes, 117 caught**. Five were not caught the first time and each got a test (the reply thread id in a group with no topics, a schedule with the instant posts and the frequency both on, an unescaped parenthesis in a phrase, a chat that becomes due during a run, the deleting of chats that don't delete);
  the one that is left changes nothing that can be seen (a second filter of the same posts in the database query, which the code does again in Python). For the new name in 10, 5 more changes were made and **all 5 were caught**: the old word back in the English button, in the English title, in the Persian button and in the Persian title, and the Persian title with no half-space in it.
- **A bug of my own that I found at the end and fixed**: with `Delete the link after posting` on, a message with more than 3 Reddit links got the posts of its first 3 and was then deleted whole, so the 4th link (never sent) was lost with it. Such a message stays now (`reddit_service`, `has_more_links`). `test_reddit_links` got 16 checks for it (what is sent for 3, 4 and 5 links, a link twice, wanted and unwanted links before and after the limit), and 4 more breaks of it are in the mutation count above.
- Lint: black (24.4.2, line length 99, preview) wants no new place in the 14 files that existed (one place that I made in `phrases_fa.py` was written again) and nothing in the 6 new ones; pyflakes finds nothing new (what it says of the phrases files was there, and the new models use `from peewee import *` like the others); the 20 files compile in Python 3.11, 3.12 and 3.13.
- Secret scan of the 20 files (file:line only): only `resources/Environment.py:123`, the address of the public gist of FastTelethon in a comment (the same false alarm as in the rounds before). Nothing new matched.

### What I could not verify

- **Nothing was sent to the real Telegram, Reddit or YouTube** (the sandbox has no network to them). So **not verified**: how the 7 screens look in your app (the colours, the rows of two buttons); that Telegram takes every keyboard and message (the callback data is within the limit in my tests); what Reddit really gives for `new` and `hot` (`created_utc`, `over_18`, `stickied`, `removed_by_category`: my fakes are built like the posts that I know of, as in the rounds before); and the lookup of the place for the time zone (it is the code of the private screen, but here it is replaced).
- **The database**: the tests use SQLite. The 3 tables are made like all the others of the project, but I have not run them on MySQL / TiDB / PostgreSQL.
- Many chats at once: the timer was tested with a few chats and fakes, not with real load.
- **How to try it**: in a group, `/settings` -> Reddit -> turn Reddit on: the screen says the time of the **next post**. Send the link of a post of r/OnePiece and the bot answers with the post. If something is wrong the log of the bot has the lines `Error sending the reddit post of chat ...` or `Telegram failed to take the reddit post of chat ...`: send me them.

## Round 18 (Dec 18): the permanent sentence said "0 seconds" in /status

This round is pushed straight to `main`, as one small commit on top of `939c229` (the new name of Keep latest, in Round 17). The file that it changes is in **Files**.

What you reported (Dec 18, with a screenshot of a status): the profile of a prisoner says `Remaining sentence: 0 seconds` for the users to whom you gave a **permanent** sentence, and you asked to fix it.

### 1. The cause (`screen_status.py`)

The line asked the wrong user. To say what is left of the sentence, the code looked at `user.impel_down_is_permanent`, and `user` is the one that **asked** for the status, not the one whose status is shown (`target_user`). When somebody checks his own status, the two are the same user and the line was right, which is why it did not show before. When you check **another** user (in reply to his message, as in your screenshot: `Requested by Bharath`), `user` is you, who is not in Impel Down for ever, so the code took the way of a sentence that has an end and wrote the time left of it. A permanent sentence has no release date, and the time left of no date is `0 seconds`.

The same line also went wrong the other way: a boss who is himself in Impel Down for ever saw `Permanent` for the sentence of another user that has an end (and not the time that is left).

### 2. The fix

One word: the line looks at `target_user.impel_down_is_permanent` now. A permanent sentence says **Remaining sentence: Permanent** (in Persian `مدت باقی‌مانده محکومیت: دائمی`) to whoever sees the line, and a sentence with an end keeps saying the time that is left. The two phrases were already in both languages (`SHOW_USER_STATUS_REMAINING_SENTENCE` and `SHOW_USER_STATUS_PERMANENT_IMPEL_DOWN`), so **no phrase was added or changed**. A status is built each time that it is asked, so **nothing is stored and nothing is migrated**: every status that is asked after the deploy is right, for the users that already have a permanent sentence too.

I looked at every other place that reads the flag or the date of a sentence: the Crew member screen already said `Permanent` for the right user, and the bail screens, the daily reward and the notifications are about a sentence with an end or take it from its own log. Who sees the line did not change (the user himself and the bosses).

### Files

| File | What |
|---|---|
| `src/chat/common/screens/screen_status.py` | `user.impel_down_is_permanent` -> `target_user.impel_down_is_permanent` in the line of the remaining sentence (with a comment that says why) |
| `MIGRATION_NOTES.md` | this section |

### Tested

As in Round 17: the code of the project, only Telegram is fake, a throwaway database in memory (SQLite), and **the tests are not in the repository**.

- `test_status_sentence` (146 checks) runs the real `/status` code (`screen_status.manage`) and looks at the text and the buttons that it sends, in English and in Persian, in a group and in the private chat:
  - a boss checks a **permanent** prisoner: it says Permanent, no `0 seconds`, no bail guide, no bail button. The sentence is given in 4 ways: with the code of the bot (`add_sentence`), a flag with no date, a flag with an old date and a flag with a date far away;
  - a boss checks a prisoner **with an end**: the time left (`1 day 6 hours`), the bail guide and the bail button;
  - the own status of a permanent, a temporary and a free user; a boss that is in Impel Down for ever checking a temporary, a permanent and a free user, and a free boss checking him;
  - a user that is not a boss does not see the line (as before); a boss checking a free user sees no sentence at all.
- **Before the fix 32 of the 146 checks failed** (the permanent prisoners with `Remaining sentence: 0 seconds` as in your screenshot, in both languages, and the boss that is in Impel Down himself) and all pass after it, on **Python 3.13 and on Python 3.11.18**.
- The suites of Round 17 and the two GIF suites were run again: 1,993 + 131 checks, 0 failed (Python 3.13 and 3.11). With this round: **2,139 + 131 = 2,270 checks, 0 failed**. The 34 suites of the earlier rounds are still not in the repository and were not run again (last run on `4499ca3`: 34 suites, 4,138 checks, 0 failed).
- Mutation tests (the line broken on purpose, on a copy): the old bug, never permanent, always permanent, either of the two is permanent, both have to be permanent, and three changes of the bail guide of the same screen: **8 changes, 8 caught**.
- Lint: black wants no new place; pyflakes says nothing new (of `screen_status.py` it says what it said before: imports that are not used); the secret scan finds nothing.

### What I could not verify

- **Nothing was sent to the real Telegram**: the test makes the same text with the same code, but I did not see it in your app.
- **How your permanent sentences are written.** The bot gives only the sentence with an end of a lost plunder: the code that gives a permanent one (source `admin`) is not in this repository, so I could not see what it writes in the database. The tests use 4 shapes of it and all say Permanent. If a user still shows a time, send me what his `/status` says and I will look at the row.
- **Not changed**: the time that is left of a sentence with an end is written with English words (`1 day 6 hours`) also in the Persian text, like the other durations of the project.

## Round 19 (Dec 18 to Dec 19): the group of the bounty for text messages has an env of its own

This round is pushed straight to `main`, as one small commit on top of `4491336` (your commit that changed the support group link). The files that it changes are in **Files**.

What you asked (Dec 18, evening): the group where the players get bounty for each message of 3 or more words is, you think, the support group; make it a separate env, with the default value `-1003882380501`.

### 1. How it was (`manage_message.add_text_message_bounty`)

For every text message sent in a group, the bot gave the player bounty if the chat was in the **main group**: the group of `MAIN_GROUP_ID` (`is_main_group()`), the one you call the support group, which is also the group of the old Reddit posts. So the group of the bounty was not a setting of its own, and with `MAIN_GROUP_ID` empty nobody was paid.

### 2. What it is now

- A new env **`TEXT_MESSAGE_BOUNTY_GROUP_ID`**, default **`-1003882380501`**. The players get the bounty for their text messages in that group (in any of its topics too) and in no other. Set it to another chat id to change the group. **Empty: no group gets it.** A value that is not a chat id gives it to nobody as well, and does not stop the messages of the groups (that is what a mistake in the secret would have done with `int()`).
- **`MAIN_GROUP_ID` has nothing to do with the bounty any more.** It stays as it was for everything else (the Reddit posts of the main group, its restricted settings...), but the members of the main group are **not paid for their messages any more**, unless `TEXT_MESSAGE_BOUNTY_GROUP_ID` is set to its id.
- The amount is still **`MAIN_GROUP_TEXT_MESSAGE_BOUNTY_REWARD`** (default `500000`): I kept its name so that what you have set in the deployment keeps working.
- The rest of the rule did not change: a text of **more than 3 words** (see below), not a command (`/`, `.` or `!` at the start), not forwarded, not from a bot, not a button, and not for a player that is in Impel Down. `is_main_group()` is still used by the other places that need the main group.

### Files

| File | What |
|---|---|
| `resources/Environment.py` | the env `TEXT_MESSAGE_BOUNTY_GROUP_ID` with its default; the comments of it and of the amount |
| `src/service/group_service.py` | `is_text_message_bounty_group()` |
| `src/chat/manage_message.py` | `add_text_message_bounty()` asks `is_text_message_bounty_group()` instead of `is_main_group()` |
| `MIGRATION_NOTES.md` | this section |

### Tested

As in Round 17: the code of the project, only Telegram (and the giving of the bounty) is fake, a throwaway database in memory (SQLite), and **the tests are not in the repository**.

- `test_text_message_bounty` (86 checks) runs the real `add_text_message_bounty()`, and the real `group_service`, with the giving of the bounty replaced by something that writes down who got how much: the default group (general chat and a topic, with the main group empty, another or the same) gets the bounty once and with the amount of its env; the main group, a topic of it and any other group get nothing; the env set to another group, to the main group, with blanks around the id; the amount from its own env; the env empty, only blanks, not a number, a link, a float: nobody gets it and nothing breaks; and the rest of the rule (1, 3 and 4 words, many blanks, an empty text, no text, `/` `.` `!`, forwarded, bot, button, a player in Impel Down for ever, no user, no message).
- Mutation tests (the code broken on purpose, on a copy): the old way (`is_main_group()`), the function reading `MAIN_GROUP_ID`, a wrong id that raises, `!=` for `==`, only the general chat and not the topics, 3 words enough, 4 words not enough, another default, no default, another name of the env, the amount env not used: **11 changes, 11 caught**. Two more changes do the same as the code (the check of an empty value, which the check of the number does too, and the `strip()`, since `int()` ignores blanks): they are kept because they say what is meant.
- All the other suites were run again on **Python 3.13 and 3.11.18** with the two GIF suites (3.11): 0 failed. With this round: **2,225 + 131 = 2,356 checks**. The 34 suites of the earlier rounds are still not in the repository and were not run again (last run on `4499ca3`: 34 suites, 4,138 checks, 0 failed).
- Lint: black wants no new place (it wants one in the line of the support group link, which is in your commit and which I did not touch); pyflakes says nothing about what I changed; the secret scan finds only the public gist id that it always finds.

### What to know

- **Nothing was sent to the real Telegram.** I could not look at the secrets of your deployment either: if there is no `TEXT_MESSAGE_BOUNTY_GROUP_ID` in them, the default `-1003882380501` is used (it is a chat id, not a secret).
- **You wrote "3 words or more" and "500m". The code says otherwise and I did not change it**: a text needs **more than 3 words** (4 or more; a text of exactly 3 words is not paid, it was so in the first commit of the project), and the default amount is `500000`, not 500 million (a `MAIN_GROUP_TEXT_MESSAGE_BOUNTY_REWARD` in your secrets would make it so). Tell me if you want either of them different.

## Round 20 (Dec 19): Auto delete has 3h and 24h instead of 2h, and its screen starts with an on/off switch

This round is pushed straight to `main`, as one commit on top of `af23a97` (Round 19). The files that it changes are in **Files**.

What you asked (Dec 19), in two messages:

1. With a screenshot of the Auto delete screen of a group: "Remove 2h and add 3h. Also add 24h."
2. After I told you that I had put the nine buttons (Off and the eight times) in three rows of three: "make it like this: 1st row on/off button, 2nd row 4 buttons, 3rd row 4 buttons." (The three rows of three were never pushed.)

### 1. The times

The list is now **15m, 30m, 1h, 3h, 6h, 12h, 24h, 48h** (`AUTO_DELETE_MINUTES_VALUES = (15, 30, 60, 180, 360, 720, 1440, 2880)`). 24h deletes a post once it is 24 hours old. 48h is still deleted 10 minutes early (47h50m), because Telegram does not let a bot delete its own message that is 48 hours old (`MAX_AUTO_DELETE_MINUTES`, as before).

**The chats that had 2h keep it.** Nothing is changed in the database for them, so they keep deleting after 2 hours (the job that deletes only looks at the number of minutes, not at the list). On their screens the main button says `Auto delete: 2h` in green, the Auto delete screen says `Current setting: 2h` and its switch is green with `Auto delete: 2h`, but none of the times is picked, because 2h is not one of them any more. A 2h button of a message that was still open does nothing. Their admins pick another time when they want.

I could not look at your database, so I do not know how many chats have 2h. If you want all of them moved to 3h it is one line (`UPDATE group_chat_reddit SET auto_delete_minutes = 180 WHERE auto_delete_minutes = 120`). I did not do it, because the time of a chat is the choice of its admins.

### 2. The screen

Like the Frequency screen: **the first row is a switch**, then the times, four in a row, then Back.

```
[ ☑ Auto delete: Off ]                       red when it is off; green (✅ Auto delete: 3h) when it is on
[ 15m ] [ 30m ] [ 1h ]  [ 3h ]
[ 6h ]  [ 12h ] [ 24h ] [ 48h ]
[ Back ]
```

- **The switch** turns the auto delete off and on. **Turning it off keeps its time and turning it on brings that time back.** When there is no time to bring back (it was never on) it turns on with **24h**. A kept time that is not one of the times any more (the 2h) is not brought back either: it turns on with 24h.
- **Picking a time turns the auto delete on with that time**, also when it was off, so that a time button always does what it says. The time that is picked has the mark and is green. While the auto delete is off none is picked.
- **The Off button is not in the list any more** (the switch is the way to turn it off). The Off button of a message that was open before the deploy still works and turns it off, so nobody is left with a button that does nothing.
- The text is the same in English and in Persian (`حذف خودکار: خاموش`, `حذف خودکار: 3 ساعت`). **No phrase was added or changed**: the text of the switch is the one of the button of the main screen.
- The Frequency and Keep latest screens did not change.

### 3. The new column

The switch needs a place to keep the time while the auto delete is off: **`group_chat_reddit.auto_delete_last_minutes`**, a number that may be empty. **The bot adds it by itself when it starts** (an `ALTER TABLE ... ADD COLUMN`, written like the other columns that were added later, for example the language of a group; on every start after the first, the error "the column is there already" is ignored).

- No row is touched: every chat has the new column empty. `auto_delete_minutes` means what it meant (empty: off), so the job that deletes, the scheduler and the main screen did not change.
- If the column could not be added, every query of the Reddit settings would fail until it is. If the Reddit settings do not open after the deploy, look at the log of the first start. Going back to the old code later leaves the column in the table and does no harm.

### Files

| File | What |
|---|---|
| `src/service/reddit_group_service.py` | the times (3h instead of 2h, 24h added), `DEFAULT_AUTO_DELETE_MINUTES` (24h), `set_auto_delete_minutes()` and `set_auto_delete_enabled()` (the switch keeps and brings back the time) |
| `src/chat/group/screens/screen_settings_reddit.py` | the Auto delete screen: its switch (`RedditOption.AUTO_DELETE`), the times from the list of the service, `get_auto_delete_keyboard()`; the Off of the list is not made any more (and the old one is still understood) |
| `src/model/GroupChatReddit.py` | the column `auto_delete_last_minutes` and the code that adds it to a table that is there already |
| `MIGRATION_NOTES.md` | this section, and a pointer to it in the lines of Round 17 that list the old times |

### Tested

As in Round 17: the code of the project, only Telegram is fake, a throwaway database in memory (SQLite), and **the tests are not in the repository**.

- `test_reddit_screens` (1,442 checks): the screen has the switch, four times, four times and Back, in English and in Persian; the colour and the text of the switch in each state; each of the eight times picked (the switch turns green and says it, only that time is green and marked); numbers that are not times (45, 120, 0, -15, 2881, text, 1.5, True) are not taken, and a number that is written as text is taken as the number (like the Frequency screen); the switch in every order (first time: 24h; off keeps the time; on brings it back; a time picked while it is off; a switch of an old message that asks for what it already is changes nothing and does not lose the kept time; a switch of any other option, or of none, is not this switch; the Off button of before); Back after the switch presses nothing on the main screen; a topic and its group do not share the switch; a chat that had 2h (main screen, the screen, an old 2h button, 3h picked, the switch off and on gives 24h, Persian); the button data of the Auto delete screen is 50 characters of the 64 that Telegram allows (the longest of all the screens is 57).
- `test_reddit_group_service` (325 checks): the times and the default; both functions with every time, with the numbers that are refused, with a kept time that is empty, is the old 2h or is junk; nothing is to be deleted while it is off, whatever time is kept.
- `test_reddit_scheduler` (221 checks): posts are deleted at 3h, 24h and 2h when their time comes and not before; with the switch off nothing is deleted (the kept time does not delete) and when it is on again the old post goes.
- `test_reddit_column_migration` (20 checks, new): the bot is started four times, each time as a program of its own, on one SQLite file. The first time with **the model of Round 19** (`af23a97`) to make the database of before (a chat with the auto delete on at 1h and 5 to keep, and a chat with Reddit off); then with the new code: the column is added, every row and column is kept and the switch works on them (off keeps 1h; on gives 24h to the chat that had nothing); then two more starts (every restart of the bot): no error, one column, the same data; and a new database has the column from its table.
- All of them on **Python 3.13 and 3.11.18**, with the other suites and the two GIF suites (3.11): **2,455 + 131 = 2,586 checks, 0 failed**. The 34 suites of the earlier rounds are still not in the repository and were not run again (last run on `4499ca3`: 34 suites, 4,138 checks, 0 failed).
- Mutation tests (the code broken on purpose, one change at a time, on a copy): **151 changes of the Reddit code, 150 caught**; 34 of them are of this round: the list of the times (a wrong time, 2h still there, no 24h), the setters (any time taken, not saved, the kept time lost or brought back wrongly, another default), the screen (the switch doing nothing, always on, always off, taking any option, the old Off button, a time that is not a number, the switch last, the colours, the kept time shown as picked) and the column (not added, wrong table, wrong name, not empty, missing in the model). Three of them were not caught the first time and each got a check (a switch of another option, a time written as text, two options with the same value). The one that is left is the one of Round 17 that changes nothing that can be seen (a second filter of the same posts in the database query, which the code does again in Python).
- Lint: black wants no new place; pyflakes says nothing new (the model file says what it said before: names that come from `from peewee import *`); the secret scan of the four files finds only the placeholders and examples of earlier rounds in this file (nothing in the new section and nothing in the code).

### What I could not verify

- **Nothing was sent to the real Telegram.** The buttons are the ones that the code builds (I printed them in both languages); I did not see them in your app.
- **The new column on your real database.** I could only try it on SQLite. On MySQL/TiDB and PostgreSQL it is the same call (`add_column` of an empty-able number) that the project already uses for its other columns, but if it fails there, the Reddit settings fail with it (see 3).
- **How many chats have 2h** (see 1).

## Round 21 (Dec 24 to Dec 26): `/keep` — an admin keeps a Reddit post that the bot sent, for good or for a time

This round is pushed straight to `main`, as one commit on top of `c877389` (the One Piece Deluxe logo removal). The files that it changes are in **Files**.

What you asked (Dec 24): when a group has the auto delete, "Keep latest" (what was called capacity) or "Delete previous" on for Reddit, an admin replies to a Reddit post that the bot sent with `/keep`, and that post becomes an exception from the deletion. The admin can also write a time (`/keep 1h`): the post stays for that time **no matter which deletion feature is on**, and is deleted after exactly that time. Minutes and days too (`1m`, `3d`). Only the admins of the chat can use it.

### 1. What the admins write

| In reply to a Reddit post of the bot | What happens |
|---|---|
| `/keep` | The post is kept **for good**: the auto delete, Keep latest and Delete previous never delete it, and nothing else of the bot does. The bot answers "Kept. I won't delete this post, whatever the Reddit settings say." |
| `/keep 30m`, `/keep 1h`, `/keep 3d` | The post is kept for that time and **deleted by the bot when the time is up**, at that second, whatever the chat deletes (also when the chat has no deletion on at all: "deletes it after exactly 1h"). The bot answers "Kept for *1h*. I'll delete this post then, whatever the Reddit settings say." The time is shown in days when it is whole days, in hours when it is whole hours, in minutes otherwise. |

- **What counts as a time:** a whole number and a unit. Minutes: `m`, `min`, `mins`, `minute`, `minutes`. Hours: `h`, `hr`, `hrs`, `hour`, `hours`. Days: `d`, `day`, `days`. Capitals and a space between the number and the unit do not matter (`/Keep 1H`, `/keep 2 hours`), and the digits of any script are numbers (`/keep ۲h` works for an admin that writes in Persian). The unit words are the Latin ones (`m`, `h`, `d`) in both languages; the answers of the bot are in the language of the chat.
- **No unit is refused** (`/keep 30`): it could be minutes or hours, and a post that is deleted by mistake does not come back. The same for `0`, a fraction (`1.5h`), a negative number, and anything else that is not a number and a unit: "I didn't understand that time. Write a number and then m for minutes, h for hours or d for days." with three examples, and "Without a time, the post is kept for good."
- **The longest is 365 days** (`/keep 366d` gets "That's too long. I can keep a post for 365 days at most."). The shortest is 1 minute.
- **`/keep` again on a post that is kept already replaces what it had**: kept for 3 days, then `/keep 1h`: it goes in one hour (counted from the second command). Kept for 1 hour, then `/keep`: it is kept for good. There is **no command to undo it** (`/unkeep`); it was not asked for. A post that is kept can't be put back under the rules: `/keep 1m` deletes it in a minute.
- **Who:** only the admins of the chat. A member gets the error that every admin-only command has ("This command can only be used by a chat admin"). An admin who is **anonymous** (Remain Anonymous) gets the message that the bot gives to every command of an anonymous admin (turn Remain Anonymous off), because Telegram does not tell the bot which admin it is; this is how it was for every command of the groups, and I did not try it again in this round. `/keep` is a command of **groups** only: in a private chat it is not a command, and the bot treats it like any other text that is not one.
- **A reply to something that is not a Reddit post of the bot** (a message of a member, another message of the bot, a post that was deleted already): "Use `/keep` in reply to a Reddit post that I sent." A `/keep` that is not a reply to any message gets the error of the other commands that need a reply ("This command can only be used in a reply to a message"). `/keep@botname 1h` is understood like the other commands with the name of the bot.
- All the answers have the Delete button, like the other replies of the bot in a group.

### 2. What a kept post does to the three rules

- **Auto delete:** the post is not deleted when its time (3h, 24h...) comes.
- **Keep latest (N):** **a kept post is not one of the N.** With Keep latest 5 and one kept post, the 5 latest posts that are not kept stay, and the kept one stays too (6 posts). It was this or deleting a newer post just because an older one is kept; this way the rule deletes *less*, never more.
- **Delete previous:** the kept post is not "the previous post". The latest post that is not kept stays, the older ones that are not kept go, and the kept one is left alone. Post 1 kept, post 2 sent: nothing is deleted; post 3 sent: post 2 goes and post 1 stays.
- What was kept is written on the post, not in the settings of the chat: turning a rule off or on, or changing its time, does not change it.
- **A kept post that has a time is deleted by the bot at that time**, whatever the chat has set. The admins can still delete it by hand before: when the time is up Telegram says that the message is gone, and the bot marks the post as deleted and does not try again.
- **A Reddit post that is sent again to the same chat is a new message**: the bot has one row for each Reddit post of a chat, and it is for the new message, so what was kept (the old message) is reset. The old message is not followed any more, which is how it is for the other rules too.

### 3. The deletion at the time

- A third job, `reddit-group-keeping`, starts every minute with the two that were there (`reddit-group-posts`, `reddit-group-deleting`). It finds the kept posts whose time comes within 75 seconds, and starts **a task for each one that waits for its time and deletes the post at that second**, so it is not up to a minute late (the other jobs work by the minute). The task looks at the post again every 15 seconds and when the wait is over: if the admin gave it another time in the meantime it follows the new time, and if the admin kept it for good, or it was deleted in another way, it does nothing.
- **If the bot was off** (or Telegram failed) when the time came, the post is deleted at the first minute after it is back.
- **Telegram failing** (`RetryAfter`, a timeout, a network error): the post is tried again by the next run, a minute later. A refusal (the bot is not an admin of the chat any more or has no right to delete, the message is already gone) is given up on: the post is marked as deleted and is not tried again (it is logged at the `info` level, "Telegram does not let the bot delete a reddit post of chat ... that was kept for a time").
- **At most 200 posts** are looked at in one run (`MAX_KEEP_ENDS_PER_LOOK`); the rest are done by the next one, a minute later.
- **The 48 hours.** The Telegram documentation of `deleteMessage` (https://core.telegram.org/bots/api#deletemessage) says that "a message can only be deleted if it was sent less than 48 hours ago" and, in the same page, that "if the bot is an administrator of a group, it can delete any message there". I could not try it on the real Telegram. So `/keep 3d` (or any time that ends more than 48 hours after the post was sent) is deleted at the end **if Telegram lets the bot do it** (the bot should be an admin of the group with the right to delete messages); if it refuses, the post stays in the chat and the bot stops trying. Times up to 48 hours are not affected.

### 4. The new columns

**`group_chat_reddit_post.is_kept`** (a flag that may be empty; empty is "not kept") and **`group_chat_reddit_post.keep_until`** (a date and time that may be empty: empty with `is_kept` on is "for good"), and an index on `keep_until` (not unique: two posts can end at the same second). **The bot adds them by itself when it starts**, written like the columns that were added later before (a `try` after `create_table()`; the second start gets "the column is there already" and goes on).

- No row is touched: every post that is there has both columns empty, so nothing is kept after the deploy.
- **Both columns may be empty on purpose** so that going back to the old code later is safe: the old code does not know them, and on PostgreSQL a column that is not empty-able and has no default would make every post it saves fail. This was tried (see Tested).
- The posts that are kept are **never forgotten** by the cleaning of the old posts (the bot remembers the last 300 posts of a chat, and the deletable ones of the last 3 days) while their message is there: a post that is kept for 365 days has to be found when its time is up.
- If the columns could not be added, every query on the Reddit posts would fail. If the Reddit posts stop after the deploy, look at the log of the first start.

### Files

| File | What |
|---|---|
| `src/chat/group/screens/screen_reddit_keep.py` | new: the screen of `/keep` (reads the time from the message, finds the post, keeps it, answers) |
| `src/service/reddit_group_service.py` | `parse_keep_time()`, `keep_post()`, `get_post_by_message_id()`, `get_kept_posts_due_by()`, `get_post_by_id()`; the three rules and the cleaning leave the kept posts alone; `remember_post()` resets what was kept |
| `src/service/reddit_service.py` | the job `reddit-group-keeping` (`_run_keeping`) and its tasks that delete a post at its time (`_wait_and_end_keep`, `_end_keep`) |
| `src/model/GroupChatRedditPost.py` | the columns `is_kept` and `keep_until`, the index, and the code that adds them to a table that is there already |
| `src/model/enums/Command.py`, `CommandName.py`, `Screen.py` | the command `/keep` (only in reply, only chat admins, also in reply to a message of the bot, also for an admin that is arrested in the game) and its screen `G37` |
| `src/chat/group/group_chat_manager.py` | the screen is managed |
| `resources/phrases_en.py`, `resources/phrases_fa.py` | the answers (English and Persian) |
| `MIGRATION_NOTES.md` | this section |

### Tested

As before: the code of the project, only Telegram is fake, and **the tests are not in the repository**.

- `test_reddit_keep` (855 checks, new): the time that is written (every unit in short and long form, capitals, spaces, Persian digits, zero, a negative number, fractions, no unit, junk, 365d and 366d, a number with too many digits, and 3,000 random texts that must never raise); keeping and finding a post (of another chat, deleted); the three rules with kept posts (also when the flag is empty in the database); the posts that are sent again, and the cleaning of the old ones (also the race of two sends of one post); the kept posts that are due; **the deletion at the exact second for 16 times from 1 minute to 365 days, each started at a different second, with a fake clock that jumps from one wake-up of the bot to the next: not one second early, not one late**; several posts and chats; a kept post that is safe from all three rules while it waits; a time that is changed while the task waits (longer, for good, shorter, far away); a post that is gone or not kept while it waits; a task that was cancelled before it began and is still in the list; the restart; every failure of Telegram (retried or given up); no task that can be made; the limit of 200; the jobs started by the minute; the screen in English and Persian (no reply, a message that is not a post, a deleted post, every kind of bad time, the answers, the name of the bot after the command); the command through the real checks of the bot (an admin in reply to a message of the bot or of a person, a member, a message that is not a reply, an admin and a member that are arrested in the game, in Persian too) and in the dispatcher (it gets to its screen, it is not a command of the private chat); the texts, as Telegram HTML and with the half-spaces of the Persian text.
- `test_reddit_keep_migration` (119 checks, new: 60 on SQLite and 59 on PostgreSQL): **the database of the code before** (`c877389`) is made by that code, then started with the new code, three times (every restart of the bot): the two columns and the index are added once, are empty-able, are a flag and a date and time, the index is not unique, every old row is kept as it was (not kept), the old code can still save and update posts on the migrated database, and the new code runs again after that; and a new database. On SQLite and on **PostgreSQL 16.15** (a real server in the sandbox).
- `test_reddit_scheduler` (the third job: three jobs are started now) and `test_reddit_screens` (the phrases) were changed for the new code; the other suites did not change.
- **13 suites with 3,655 checks and the import of the whole project, on each of Python 3.13 and 3.11.18: 0 failed.** The Reddit suites (rules, scheduler, links, screens, `/keep` and its migration) also on the real PostgreSQL 16.15: 3,256 checks, 0 failed. The suites of the rounds before 17 are still not in the repository and were not run again.
- Mutation tests (the code broken on purpose, one change at a time, on a copy): **102 changes of the `/keep` code, all caught** (and 2 more that change nothing that can be seen): the time (zero, the limit, every unit, capitals, spaces, digits), what is kept and how it is found, the due query (each of its conditions, the order, the limit), the three rules, the reset of a post that is sent again, the cleaning, the job and its tasks (the look ahead, the wait, every check of a post that changed, each failure of Telegram, the list of tasks, the coroutine of a task that can't be made), the screen, the flags of the command, its place in the dispatcher, the texts, and the columns (empty-able, default, type, index, unique). **Seven were not caught the first time** and each got a check: a task that was cancelled before it began, a row that is not kept but still has a time, a coroutine of a task that could not be made (left open), and for the columns: not empty-able on a new database, an index that is unique, a default that is on, a time that is a text. The 2 that change nothing that can be seen are the `is_null` filter of a time that is compared with a date anyway, and `parts[-1]` for `parts[1]` on a list of two.
- Lint: black wants no new place; pyflakes says nothing new (the names that come from `from peewee import *`, and the f-strings of the phrases that were there); the secret scan finds only what it found before (in this file: an example value near the top, and an example database address with a placeholder instead of the password, and the lines of earlier rounds that talk about them).

### What I could not verify

- **Nothing was sent to the real Telegram.** The answers are the ones that the code builds (I printed them in both languages and as Telegram HTML); I did not see them in your app, and I could not try the command as an admin of a real group.
- **The 48 hours** (see 3): whether Telegram lets the bot delete a post that is older than that.
- **The new columns on your real database** (Supabase, PostgreSQL). I tried the same code on SQLite and on a real PostgreSQL 16, with the database of the code before; it is the same `add_column` call that the project uses for its other columns, but if it fails on yours, the Reddit posts fail with it (see 4).
- **The Hugging Face Space:** I can see the result of the workflow after the push, not what runs inside the Space.

## Round 22 (Dec 28 to Dec 31): new Doc Q and Who's Who pictures, an admin who is a prisoner can use the settings of the group, a Crew younger than 4 weeks is safe, the whole Egghead picture in the link preview

### 1. The Doc Q and Who's Who pictures (`assets/images/saved_media/docq.jpg`, `game_whos_who.jpg`)

Both were made from the pictures that the owner sent, sent to him as files and approved by him on Dec 30 before they were committed.
`docq.jpg` is the real Doc Q and Stronger art (the owner's clean picture, cut out and put back on the same pirate-island background,
the background itself was not touched) with the title DOC Q in the upper left corner, clear of the character. `game_whos_who.jpg` is
the blurred Who's Who figure with the title WHO'S WHO. The bot keeps the `file_id` of a saved picture in memory, so the new pictures
are used from the first start after the deploy.

### 2. An admin who is a prisoner could not use Features in `/settings`

- **What happened.** In a group where he is an admin, a user who is arrested (a prisoner) could open `/settings`, but pressing
  Features answered "This command is not available while you are arrested".
- **Cause.** The command of a button is found by its screen (`get_by_screen` in `src/model/enums/Command.py`). `GRP_SETTINGS_FEATURES`
  is defined with `allow_while_arrested=True` and `only_by_chat_admin=True`, but the line after it added `GRP_SETTINGS` to the list a
  second time instead of it (a typo). With no command for the screen, `manage_message.py` falls back to a default command, and the
  default does not allow an arrested user. The Auto delete (G27) and Language (G29) screens had no command at all, so a prisoner who
  is an admin was stopped on them in the same way.
- **Fix.** `GRP_SETTINGS_FEATURES` is now the one added to the list, and Auto delete and Language have their own commands, the same
  as the Reddit screens of the settings have: allowed while arrested, only for an admin of the chat, the button press answered, no
  message to the chat. Now every button of `/settings` works for an admin of the chat whether he is a prisoner or not. A user who is
  not an admin of the chat is stopped because he is not an admin (before, a prisoner who was not an admin was told that he is a
  prisoner). The buttons of `/settings` were already limited to the admin who opened it.
- **Tested** (`test_settings_admin_prisoner.py`, the real `validate()` and the real command list): every screen of `/settings` (11
  screens: the main one, Features, Auto delete, Language and the 7 of Reddit) for an admin who is a prisoner, an admin who is free,
  a prisoner who is not an admin and a free member who is not an admin: 65 checks. On the code before, the admin who is a prisoner
  is stopped on Features, Auto delete and Language (the 3 screens that were missing).

### 3. A Crew that is younger than 4 weeks is not disbanded and its Captain is not warned

- **Asked.** A Crew that was created less than 4 weeks ago must not be revoked, and its Captain must not get the revoke warning
  message, until 4 weeks have passed since the Crew was created.
- **What the code did.** `get_inactive_captains(n)` in `crew_service.py` gives the Captains who did not appear in the latest `n` global
  leaderboards, for the disbanding (`n` = `CREW_MAINTAIN_MIN_LATEST_LEADERBOARD_APPEARANCE`, 4) and for the warning (`n - 1`, 3). A
  new Crew was only protected by the rule "the Captain became Captain after the oldest of those leaderboards". The leaderboards are
  weekly, so that protects a new Crew for 3 to 4 weeks against the disbanding and for 2 to 3 weeks against the warning (depends on
  the day), not for 4 weeks.
- **Fix.** New env `CREW_MAINTAIN_GRACE_PERIOD_DAYS` (default 28). `get_inactive_captains` only looks at the Crews with
  `Crew.date <= now - 28 days` (`Crew.date` is the day the Crew was created), so the disbanding and the warning both skip a younger
  Crew. The rule that was there stays as it was, on top of this one. A Crew that is exactly 28 days old is not protected any more.
  With the env at 0 the behaviour is the one before this change.
- **Consequences.** (a) After the 4 weeks the normal rule applies at once: a Captain who did not appear in any leaderboard since he
  created the Crew can be disbanded at the first run after the 4 weeks without having had a warning first, because no warning is sent
  during the 4 weeks (the warning goes out in the run before the disbanding, and that run is still inside the 4 weeks). (b) A Crew
  that was disbanded before is not brought back and a warning that was sent is not taken back.
- **Tested** (`test_crew_grace_period.py`, real tables, a clock that stands still, the notification is a recorder): Crews created
  10, 21, 25, 27.75 days, 28 days less a minute (all protected), 28 days and a minute, 40 days (disbanded and told), a Crew of 40 days
  whose Captain was promoted 5 days ago, whose Captain appeared, an admin and an exempt Captain (kept as before); the whole job
  (`manage_inactive_crews`: who is disbanded, who is told, who is warned); a week later (the Crews of 25 and 21 days are not
  protected any more, the one of 10 days still is); the env at 0 and at 42: 52 checks. On the code before, the Crews of 21, 25, 27.75
  and 27.99 days are disbanded or warned (the test fails).

### 4. The Egghead picture was cropped in the link preview

- **What happened.** The message of `/reward` that says "You are now in Egghead" shows the picture of the place as a link preview (the
  message has an invisible link, `get_image_preview(location.image_url)`). The picture of Egghead was the picture of the wiki, 228 x
  250 px (taller than wide). Telegram crops a picture that is taller than about 1.27 : 1 in a link preview (the card is about
  745 x 585 px), so the top and the bottom of Egghead were cut off. The other places use wide pictures, so they were not cut.
- **Fix.** New file `assets/images/locations/egghead.jpg`: 1200 x 800 px (3 : 2). It is the whole picture that the owner sent, enlarged
  2 times and sharpened a little, in the middle of a wider canvas whose two sides are the picture itself, mirrored and blurred, so
  that nothing of Egghead is cut and there are no black bars. The owner saw the picture and approved it on Dec 31 before it was
  committed. `LOCATION_EGGHEAD_IMAGE_URL` now points at that file in this repository, through GitHub
  (`https://raw.githubusercontent.com/Mega-333-Evolutions/one-piece-bounty-bot/main/assets/images/locations/egghead.jpg?v=1`),
  not at the wiki. If the file is changed some day, the number after `?v=` must be changed too (Telegram keeps the pictures of the
  links it has fetched). After the push the link was fetched from here: HTTP 200, `image/jpeg`, the same bytes as the file.
- **Things to know.** (a) Only the NEW messages of `/reward` show the new preview; a message that was sent before keeps what it has.
  (b) If `LOCATION_EGGHEAD_IMAGE_URL` was set in the settings of the Space, that value wins over the new default: remove it (or
  put the new link) to get the new picture. (c) The Imgur pictures of the other places were not touched; they are wide pictures.
  (d) The picture is served by GitHub, so the repository has to stay public for the link to work.
- **Tested** (`test_location_preview_image.py`): the url is a raw GitHub url of this repository with a number version, the path is
  a file of the repository that exists, is a real JPEG, is not ignored by git, is 1.3 to 2.0 times wider than tall and under 5 MB,
  no place uses the old wiki url any more, the invisible link of the notification carries the url, an env override still wins: 16
  checks (fails on the code before).

### Files

| File | Change |
|---|---|
| `assets/images/saved_media/docq.jpg`, `game_whos_who.jpg` | the approved pictures |
| `src/model/enums/Command.py` | `GRP_SETTINGS_FEATURES` in the list (typo), commands for Auto delete and Language |
| `resources/Environment.py` | `CREW_MAINTAIN_GRACE_PERIOD_DAYS` (28); `LOCATION_EGGHEAD_IMAGE_URL` points at the new file |
| `src/service/crew_service.py` | `get_inactive_captains` skips Crews younger than the grace period |
| `assets/images/locations/egghead.jpg` | new, the whole Egghead picture on a 3 : 2 canvas (approved) |

### Tested

- The 13 suites of the rounds before and the 3 new ones, on Python 3.13 and 3.11: all pass (smoke import included). The 2 database
  ones also on a real PostgreSQL 16.15.
- Not tested: nothing was sent to the real Telegram from here, so the Features button was not pressed by a real prisoner who is an
  admin. The deploy result is the only thing visible of the Hugging Face Space.

## Round 23 (Dec 28 to Jan 2): owner-only `/forgive` and `/free`

Both commands are for the owner only (`OWNER_ID`). Anybody else gets no answer at all (the same as the other owner commands, in a
chat and on a button). Both work on one player in the private chat and in a group, and on everybody in the private chat. The
owner's messages are in English, whatever the language of the chat; the notifications are in the language of each player.

### 1. `/forgive` (`screen_owner_forgive.py`, `bounty_loan_service.py`)

- **One player** (a reply to the player, or `/forgive @username`, or `/forgive <Telegram user ID>`): the bot shows the expired loans
  of the player, one button each ("฿5,000,000 • Plunder • 12 Dec 2026" or "... • /loan • ..."), the newest first, at most 20 (it says
  so when there are more). Pressing a loan shows its details: borrower, loaner, **how they got it** (lost a plunder, with a link to
  the plunder, or asked with the `/loan` command), the amounts (the loan, the tax, what was repaid, what is still to repay), the
  dates, the deadline (`/loan` loans) and the question "Do you want to forgive this loan?" with **Yes, forgive** / **No**. Yes
  forgives that loan only, sends the borrower the usual loan forgiven notification (the loaner is not told, the same as when a
  player forgives a loan himself) and shows the list again. A loan that is not expired any more (repaid, forgiven by somebody else)
  is not forgiven and nobody is told.
- **Everybody** (`/forgive` in the private chat, with nobody named): **Plunder loans** or **Regular loans** (or Cancel). Plunder:
  "Do you want to forgive all expired plunder loans for everyone?"; Regular: "Do you want to forgive all loans for everyone? (The
  loans expired by /loan cmd)". The question says how many loans of how many players. Yes: the bot asks for a text, the **reason**,
  that is added ("Reason: ...") to the loan forgiven notification of every player. Then it forgives the loans and shows the
  statistics (loans forgiven, players whose loans were forgiven, players that were owed, the total forgiven) and sends the
  notifications in the background; when it is done it tells the owner how many were handled and how many could not be sent.
- **What "plunder" and "regular" mean.** `BountyLoan.source`: `plunder` is a loan of a lost plunder; `user` is a loan of the `/loan`
  command, and a loan saved before the source existed (`NULL`) is one of those too.
- A forgiven loan gets the status `FORGIVEN` and the `forgiven_date`, the same as the player's own forgive.

### 2. `/free` (`screen_owner_free.py`, `impel_down_service.py`)

- **One player** (reply, username or ID): if the player is in Impel Down the bot shows the details: **how they got there** ("Lost a
  plunder", with the link to the plunder, or "Sent to Impel Down from the dashboard (rules break)"), the reason of the sentence, if it
  is temporary or permanent, when it started, when it ends and **how much is left of it**, what happened to the bounty (halved or
  erased, from what to what) and the bounty now. Then "Do you want to free them and end their sentence?" with **Yes, free them** /
  **No**. Yes ends the sentence, writes a line in the Impel Down log and sends the player the usual restriction removed
  notification. A player who is not in Impel Down (any more) is told so and nothing is changed or sent.
- **Everybody** (`/free` in the private chat, with nobody named): **Plunder prisoners** or **Rules break prisoners** (or Cancel).
  Plunder: "Do you want to free every prisoner who lost plunders?"; Rules break: "Do you want to free every prisoner who is sent to
  Impel Down by the dashboard?". Yes: the bot asks for the **reason**, frees them, shows the statistics (prisoners freed, and how many
  of them had a temporary and how many a permanent sentence) and sends each one the restriction removed notification with the
  reason, in the background, with a report at the end.
- **What "plunder" and "rules break" mean.** The dashboard does not write where a sentence comes from (`ImpelDownLog.source` stays
  empty), the plunder does (`plunder`). So a player is a *plunder prisoner* if the newest sentence that is in effect (not reversed,
  not bailed, not over) has the source `plunder`, and a *rules break prisoner* otherwise (the dashboard, or a player with no log at
  all). It is the same "current log" that `ImpelDownLog.get_current_for_user` uses.
- **What freeing does.** The same as the dashboard does: the permanent flag and the release date of the player are cleared and a log
  line is added (`source` = `admin`, no sentence, the bounty before and after is the same, the reason, if the owner gave one). **The
  bounty is not given back**: what the plunder halved or erased stays as it is (the dashboard does not give it back either).

### 3. The reason, and how the bot waits for it

- The reason is asked with a message that has a Cancel button; the owner's **next text** is the reason. At most 300 characters (so
  that the notification fits in a message), spaces around it are cut, a message that is not text (a photo, say) is asked for again.
  The reason is shown as typed: every character that means something in Telegram's markdown is escaped (`escape_all_markdown_chars`),
  so a reason with `*` or `_` or `[` cannot break or change the notification.
- The bot waits **30 minutes** (`REASON_WAIT_MINUTES` in `owner_common.py`). After that the text is not taken as the reason and the
  owner is told "That request has expired" (a change for everybody must not be made by a text that the owner sent much later,
  having forgotten the question). The time is kept in memory, so after a restart of the bot the owner is asked to start again.
- A new `/forgive` or `/free`, or Cancel, or No, ends the wait. A text in a group is never a reason, and a text of anybody who is not
  the owner is ignored. The wait of `/forgive` is not used by `/free` (different codes in `private_screen_in_edit_id`: 1 and 2 for
  `/forgive`, 3 and 4 for `/free`, with `private_screen_step` 1).

### 4. Many notifications at once (`notification_service.send_notifications_batch`)

`send_notification` starts each notification as a task that is not waited for, so hundreds of them together would run into
Telegram's flood control. For the "everybody" cases the notifications go one after the other, about 20 a second
(`NOTIFICATION_BATCH_DELAY`), each in the language of the player. If Telegram asks to wait (flood control) the bot waits (at most
60 seconds each time) and tries again, 3 tries at most; another error of one player does not stop the others. A player who blocked
the bot or turned the notification off is skipped, so the count at the end is "handled" (sent or skipped on purpose) and "could not
be sent".

### 5. What else changed

- `ImpelDownNotificationRestrictionRemoved(reason=None)` and `BountyLoanForgivenNotification(loan=None, reason=None)` add the new
  phrase `NOTIFICATION_OWNER_REASON` ("Reason: ...", in English and Persian) when there is a reason. Without one they are exactly as
  before (the dashboard and the players' own forgive did not change).
- New screens `PVT_OWNER_FORGIVE` (P83), `PVT_OWNER_FREE` (P84), `GRP_OWNER_FORGIVE` (G38), `GRP_OWNER_FREE` (G39) and the commands
  `forgive` and `free` (`Screen.py`, `CommandName.py`, `Command.py`, both chat managers). The two private screens are in
  `SCREENS_WITH_STEP`, for the text step.
- `message_service.escape_all_markdown_chars`, `list_utils.chunked`, `ImpelDownPrisonerKind`.
- The loans and the players are changed in parts of 500 in one transaction each, so 10 000 loans or prisoners are not one huge
  statement. Each part is read again just before it is changed, so a loan that was repaid, or a player who paid the bail, since the
  list was made is left as it is.

### Files

| File | Change |
|---|---|
| `src/chat/common/screens/screen_owner_forgive.py`, `screen_owner_free.py`, `owner_common.py` | new: the two screens and what they share (the target, the reason, the wait) |
| `src/service/bounty_loan_service.py` | expired loans (list, count, forgive, statistics, notifications) |
| `src/service/impel_down_service.py` | prisoners (kind, current logs, free, statistics, notifications) |
| `src/service/notification_service.py` | `send_notifications_batch` |
| `src/model/enums/Notification.py`, `resources/phrases_en.py`, `phrases_fa.py` | the reason in the two notifications, `NOTIFICATION_OWNER_REASON` |
| `src/model/enums/Screen.py`, `CommandName.py`, `Command.py`, `impel_down/ImpelDownPrisonerKind.py` | the screens, the commands, the kinds of prisoner |
| `src/chat/manage_message.py` | `forgive` and `free` are owner only |
| `src/chat/group/group_chat_manager.py`, `src/chat/private/private_chat_manager.py` | the two screens in the dispatchers |
| `src/service/message_service.py`, `src/utils/list_utils.py` | `escape_all_markdown_chars`, `chunked` |

### Tested

- `test_owner_forgive_free.py` (real tables, real dispatchers, real keyboards; Telegram is a recorder; every message is also run
  through the real markdown converter): 592 checks. The two commands in the private chat and in a group through the real
  dispatchers; the owner gate; the lists, the details and the buttons (every button fits in the 64 bytes of a callback); the
  username, the ID, the reply, an unknown player; a loan or prisoner that changed since the list was made; 1203 loans and 1203
  prisoners (parts of 500); the reason (empty, 300 and 301 characters, spaces, 8 hostile texts with markdown, the 30 minutes, after a
  restart, somebody else, in a group, the other command's state, a new command, Cancel, No); the notifications in English and
  Persian; the paced sender (pause, flood control, the cap, an error); 1250 loans in one go.
- The tests were also checked the other way: **57 deliberate mistakes** were put in the code one at a time (a wrong filter, a missing
  owner check, an unescaped reason, a command not wired into a dispatcher, the wait not ended, and so on) and each made the suite
  fail. The first rounds showed holes in the tests: the group version of the commands was not run through the real group
  dispatcher, a "No" or Cancel after a "Yes" was not checked to end the wait, a loan that changes between the check and the update,
  the bailed and the reversed logs, the buttons for everybody pressed in a group, and two checks of the wait that used a copy of
  the owner without the state and so tested nothing. All of these tests were added or fixed, and now all 57 make the suite fail.
- The suite and the 16 of the rounds before pass on Python 3.13 and 3.11; the new one also on a real PostgreSQL 16.15.
- Not tested: nothing was sent to the real Telegram from here (the screens, the paging of the notifications and what Telegram
  answers to a blocked bot were tested with a recorder and with errors made by hand). Whether a player gets the notification can only be
  seen on the real bot. The deploy result is the only thing visible of the Hugging Face Space.

### What to know

- The "everybody" commands work in the private chat only. In a group, `/forgive` or `/free` with nobody named answers with a note.
- Freeing does not restore a bounty that the plunder halved or erased, and a forgiven loan cannot be brought back by the bot.
- The loaner is not told that a loan was forgiven (the same as the player's own forgive).
- The count at the end of the notifications cannot tell a player who blocked the bot from a player who got it.
- `/smedia` (a start picture or GIF for the welcome message) is not in this round.

## Known limitations / things worth knowing

A few places where Telethon's model doesn't map 1:1 onto Bot API's, in order
of how likely they are to matter in practice:

- **Media re-use / "file_id" caching.** The original code uploads each
  static game image (bounty posters, etc.) once and caches the returned Bot
  API `file_id` string in `context.bot_data` to avoid re-uploading on every
  subsequent send (see `full_media_send` in `message_service.py`). Bot API
  `file_id`s are effectively long-lived. Telethon/MTProto's equivalent (a
  `Photo`/`Document` reference) expires after roughly an hour. The compat
  layer replicates the same caching pattern using an encoded reference
  string in place of a `file_id`, and if Telegram rejects a cached reference
  as stale, that specific send attempt will fail (visible in logs as a
  `BadRequest`) rather than silently succeeding - a restart clears the cache
  and the next send re-uploads fresh. In practice this means images sent
  very repeatedly (e.g. `/fight`) may occasionally need a fresh upload after
  the bot has been running for a while, rather than the near-100%-cached
  behavior PTB had. If this turns out to matter in practice, the fix would
  be extending `message_service.py` to pass the original file path through
  as an explicit fallback for re-upload.
- **DMing another bot.** Bot API rejects bot-to-bot private messages with a
  specific error (`notification_service.py` checks for `"bot_to_bot"` in the
  error text). MTProto's error for it is `USER_IS_BOT` (Telethon's
  `UserIsBotError`, "Bots can't send messages to other bots"), which
  `translate_errors()` turns into a `BadRequest` carrying that marker - see
  "Messaging another bot was reported as an unhandled exception" above. (An
  earlier version of this note said the real error couldn't be confirmed; an
  error-log report did.)
- **Inline query results are plain text.** `InlineQuery.answer()` (used by
  `src/chat/inline_query/inline_query_manager.py`) strips MarkdownV2
  formatting down to plain text rather than converting it to entities, since
  Telethon's inline-result builder is a narrower API than regular message
  sending. This is the smallest-usage part of the codebase (one 34-line
  file).
- **`protect_content` and `allow_sending_without_reply`** (Bot API
  parameters for disabling forwarding and for tolerating a reply-to-deleted
  message) are accepted but currently no-ops - Telethon doesn't expose a
  confirmed equivalent for these. Neither affects whether messages send
  successfully, only these two secondary behaviors.
- **Chat admin/membership checks** (`is_chat_admin`, `user_is_chat_member`)
  use Telethon's `get_permissions()`. This is Telethon's documented,
  standard way to do this, but wasn't testable against a live chat here.
- **Rich messages (the Reddit posts) are sent over MTProto with Telethon 1.45 or newer** (Round 13). With an older Telethon the
  rich message fails at once and the posts are sent the old way (media with a caption, or text). None of this was sent to the real
  Telegram from here: if the log shows `Telegram did not take the rich message of reddit post ...`, send me that line (the post
  itself is still sent, in a shorter version or the old form).
- **A scheduled job is only run by the process that is running at its time** (Round 15). The schedule is in memory: if the bot is down
  at 00:00 on Sunday (a restart, a new deploy) the leaderboard of that week is not sent when it comes back. The grace time of an hour
  covers a busy event loop, not a bot that is not running. For one start, `SHOULD_RUN_ON_STARTUP_SEND_LEADERBOARD=True` sends it.

None of these affect the core game loop (sending/editing messages and
keyboards, callback queries, commands, group admin actions, scheduled jobs) -
they're all narrower edge cases, called out here so they're easy to
recognize if they come up rather than being a surprise.
