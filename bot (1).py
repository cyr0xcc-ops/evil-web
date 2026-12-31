#!/usr/bin/env python3
"""Discord webhook watcher bot.

What it does:
  * Detects Discord webhook URLs posted in any channel it can read, looks them
    up against the Discord API and stores their details (name, target channel,
    creation date, avatar, first-seen info).
  * Captures every message that comes through a webhook in channels it can
    read: the plain text, the full embeds (titles, descriptions, fields,
    footers, colours) and attachment links.
  * Lets you search everything it saved and re-post matching saved messages.

Commands (prefix defaults to "!"):
  !webhookinfo <url-or-id>  show saved webhook details, refreshed live when the
                            webhook token is known and still valid
  !websearch <text>         search saved webhook names, message text, embeds
                            and attachments; matching saved messages are
                            re-posted in full (up to 3 per search)
  !weblist [n]              list the most recently seen webhooks (default 10)
  !webforget <webhook-id>   delete one webhook and its saved messages
                            (requires Manage Messages)

Environment:
  DISCORD_TOKEN   required, bot token from the Discord developer portal
  COMMAND_PREFIX  optional, defaults to "!"
  WEBHOOK_DB      optional sqlite file path, defaults to webhooks.db

Setup notes:
  * Python 3.9+ (runs on Python 3.14) and `pip install -r requirements.txt`
  * Enable "Message Content Intent" for the bot in the developer portal
    (Bot -> Privileged Gateway Intents), or it cannot read message text.
  * Invite it with View Channels + Read Message History; Manage Webhooks is
    optional and only lets it resolve webhook names in real time.
"""

import datetime as dt
import json
import os
import re
import sqlite3

import aiohttp
import discord
from discord.ext import commands

WEBHOOK_URL_RE = re.compile(
    r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/(\d+)/([A-Za-z0-9_\-.]+)"
)

DISCORD_EPOCH_MS = 1420070400000
DB_PATH = os.environ.get("WEBHOOK_DB", "webhooks.db")
TOKEN = os.environ["DISCORD_TOKEN"]
PREFIX = os.environ.get("COMMAND_PREFIX", "!")

MAX_RESENDS = 3  # full re-posts per !websearch; older matches stay as snippets

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)


# ---------------------------------------------------------------- database --

def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db() -> None:
    with db() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS webhooks (
                webhook_id  TEXT PRIMARY KEY,
                token       TEXT,
                name        TEXT,
                channel_id  TEXT,
                guild_id    TEXT,
                avatar_url  TEXT,
                created_at  TEXT,
                first_seen  TEXT,
                first_seen_by TEXT,
                last_check  TEXT
            );
            CREATE TABLE IF NOT EXISTS webhook_messages (
                message_id  TEXT PRIMARY KEY,
                webhook_id  TEXT,
                channel_id  TEXT,
                guild_id    TEXT,
                author_name TEXT,
                content     TEXT,
                embeds      TEXT,
                attachments TEXT,
                posted_at   TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_msgs_webhook
                ON webhook_messages (webhook_id);
            """
        )
        # Older databases created before embed/attachment capture: add columns.
        cols = {r[1] for r in con.execute("PRAGMA table_info(webhook_messages)")}
        if "embeds" not in cols:
            con.execute("ALTER TABLE webhook_messages ADD COLUMN embeds TEXT")
        if "attachments" not in cols:
            con.execute("ALTER TABLE webhook_messages ADD COLUMN attachments TEXT")


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def snowflake_to_utc(snowflake: str) -> str:
    ms = (int(snowflake) >> 22) + DISCORD_EPOCH_MS
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).isoformat(
        timespec="seconds"
    )


def upsert_webhook(con, info: dict) -> None:
    con.execute(
        """
        INSERT INTO webhooks
              (webhook_id, token, name, channel_id, guild_id, avatar_url,
               created_at, first_seen, first_seen_by, last_check)
        VALUES (?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(webhook_id) DO UPDATE SET
            token      = COALESCE(excluded.token,      token),
            name       = COALESCE(excluded.name,       name),
            channel_id = COALESCE(excluded.channel_id, channel_id),
            guild_id   = COALESCE(excluded.guild_id,   guild_id),
            avatar_url = COALESCE(excluded.avatar_url, avatar_url),
            created_at = COALESCE(excluded.created_at, created_at),
            last_check = excluded.last_check
        """,
        (
            info["webhook_id"],
            info.get("token"),
            info.get("name"),
            info.get("channel_id"),
            info.get("guild_id"),
            info.get("avatar_url"),
            info.get("created_at"),
            info.get("first_seen"),
            info.get("first_seen_by"),
            info.get("last_check"),
        ),
    )


# ------------------------------------------------------------ webhook fetch --

async def fetch_webhook_info(session: aiohttp.ClientSession, url: str) -> dict | None:
    """GET the webhook endpoint. Public info only, no bot auth involved."""
    try:
        async with session.get(url) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return None
    webhook_id = str(data.get("id", ""))
    avatar = data.get("avatar")
    return {
        "webhook_id": webhook_id,
        "token": data.get("token"),
        "name": data.get("name"),
        "channel_id": str(data.get("channel_id", "")) or None,
        "guild_id": str(data.get("guild_id", "")) or None,
        "avatar_url": (
            f"https://cdn.discordapp.com/avatars/{webhook_id}/{avatar}.png"
            if avatar
            else None
        ),
        "created_at": snowflake_to_utc(webhook_id),
    }


# ---------------------------------------------------------------- formatting --

def fmt_dt(value: str | None) -> str:
    if not value:
        return "unknown"
    try:
        return dt.datetime.fromisoformat(value).strftime("%d %b %Y %H:%M UTC")
    except ValueError:
        return value


def channel_label(channel_id: str | None) -> str:
    if not channel_id:
        return "unknown channel"
    ch = bot.get_channel(int(channel_id))
    return f"#{ch.name}" if ch else f"channel id {channel_id}"


def webhook_embed(info: sqlite3.Row | dict, live_note: str = "") -> discord.Embed:
    e = discord.Embed(
        title=info["name"] or "unnamed webhook",
        color=0x5865F2,
        description=live_note,
    )
    e.set_thumbnail(url=info["avatar_url"])
    e.add_field(name="Webhook ID", value=f"`{info['webhook_id']}`")
    e.add_field(name="Posts to", value=channel_label(info["channel_id"]))
    e.add_field(name="Created", value=fmt_dt(info["created_at"]))
    e.add_field(
        name="First seen by us",
        value=f"{fmt_dt(info['first_seen'])} (via {info['first_seen_by'] or '?'})",
    )
    e.add_field(name="Token known", value="yes" if info["token"] else "no")
    e.add_field(name="Last checked", value=fmt_dt(info["last_check"]))
    with db() as con:
        (count,) = con.execute(
            "SELECT COUNT(*) FROM webhook_messages WHERE webhook_id = ?",
            (info["webhook_id"],),
        ).fetchone()
    e.add_field(name="Messages captured", value=str(count))
    return e


# --------------------------------------------------------------- capture -----

def serialise_message(message: discord.Message) -> tuple[str, str]:
    """Return (embeds_json, attachments_json) for everything a webhook posted."""
    embed_dicts = [e.to_dict() for e in message.embeds]
    attach_dicts = [
        {"url": a.url, "filename": a.filename, "content_type": a.content_type}
        for a in message.attachments
    ]
    return json.dumps(embed_dicts), json.dumps(attach_dicts)


def rebuild_embeds(row) -> list[discord.Embed]:
    try:
        stored = json.loads(row["embeds"]) if row["embeds"] else []
        return [discord.Embed.from_dict(d) for d in stored]
    except (ValueError, TypeError, KeyError):
        return []


# ------------------------------------------------------------------- events --

@bot.event
async def on_ready():
    print(f"logged in as {bot.user} (id {bot.user.id})")


@bot.event
async def on_message(message: discord.Message):
    if message.author == bot.user:
        return

    content = message.content or ""

    # 1. A webhook URL pasted in chat: record the webhook itself.
    seen_ids: set[str] = set()
    for match in WEBHOOK_URL_RE.finditer(content):
        webhook_id, token = match.groups()
        if webhook_id in seen_ids:
            continue
        seen_ids.add(webhook_id)
        await record_webhook_from_url(message, webhook_id, token)

    # 2. A message that arrived through a webhook: capture its contents.
    if message.webhook_id:
        await record_webhook_message(message)

    await bot.process_commands(message)


async def record_webhook_from_url(
    message: discord.Message, webhook_id: str, token: str
) -> None:
    url = f"https://discord.com/api/webhooks/{webhook_id}/{token}"
    async with aiohttp.ClientSession() as session:
        info = await fetch_webhook_info(session, url)

    first_seen = now_utc()
    if info:
        info.update(first_seen=first_seen, first_seen_by=str(message.author),
                    last_check=now_utc())
    else:
        # URL posted but the endpoint would not answer; keep what we can.
        info = {
            "webhook_id": webhook_id,
            "token": token,
            "name": None,
            "channel_id": None,
            "guild_id": str(message.guild.id) if message.guild else None,
            "avatar_url": None,
            "created_at": snowflake_to_utc(webhook_id),
            "first_seen": first_seen,
            "first_seen_by": str(message.author),
            "last_check": now_utc(),
        }

    with db() as con:
        was_known = con.execute(
            "SELECT 1 FROM webhooks WHERE webhook_id = ?", (webhook_id,)
        ).fetchone() is not None
        upsert_webhook(con, info)

    if not was_known:
        note = "New webhook recorded."
    elif info["name"]:
        note = "Webhook already known; details refreshed."
    else:
        note = "Webhook endpoint did not respond; saved the ID only."
    await message.channel.send(embed=webhook_embed(info, note))


async def record_webhook_message(message: discord.Message) -> None:
    webhook_id = str(message.webhook_id)
    author_name = message.author.name if message.author else "webhook"

    # Real-time name lookup only works if we hold Manage Webhooks; fall back
    # to the stored name so nothing is lost either way.
    display_name = author_name
    if isinstance(message.channel, discord.TextChannel):
        try:
            hooks = await message.channel.webhooks()
            for hook in hooks:
                if str(hook.id) == webhook_id:
                    display_name = hook.name or author_name
                    break
        except discord.Forbidden:
            pass

    embeds_json, attachments_json = serialise_message(message)

    with db() as con:
        con.execute(
            """
            INSERT OR IGNORE INTO webhook_messages
                  (message_id, webhook_id, channel_id, guild_id,
                   author_name, content, embeds, attachments, posted_at)
            VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (
                str(message.id),
                webhook_id,
                str(message.channel.id),
                str(message.guild.id) if message.guild else None,
                display_name,
                message.content or "",
                embeds_json,
                attachments_json,
                message.created_at.isoformat(timespec="seconds"),
            ),
        )
        known = con.execute(
            "SELECT name FROM webhooks WHERE webhook_id = ?", (webhook_id,)
        ).fetchone()
        if known is None:
            con.execute(
                """
                INSERT OR IGNORE INTO webhooks
                      (webhook_id, name, channel_id, guild_id,
                       created_at, first_seen, first_seen_by, last_check)
                VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    webhook_id,
                    display_name,
                    str(message.channel.id),
                    str(message.guild.id) if message.guild else None,
                    snowflake_to_utc(webhook_id),
                    now_utc(),
                    "captured from its messages",
                    now_utc(),
                ),
            )


# -------------------------------------------------------------- resend -------

async def resend_saved_message(ctx: commands.Context, row) -> None:
    """Re-post one saved webhook message: text, rebuilt embeds, attachments."""
    embeds = rebuild_embeds(row)
    attachments = json.loads(row["attachments"]) if row["attachments"] else []

    header = (
        f"saved copy · {row['webhook_name'] or row['author_name'] or 'webhook'} · "
        f"{channel_label(row['channel_id'])} · {fmt_dt(row['posted_at'])}"
    )
    body = row["content"] or ""
    await ctx.send(
        content=f"{header}\n{body}" if body else header,
        embeds=embeds[:10],  # Discord allows at most 10 embeds per message
    )
    if attachments:
        links = "\n".join(a["url"] for a in attachments)
        await ctx.send(f"attachments from the original message:\n{links}")


# ----------------------------------------------------------------- commands --

@bot.command(name="webhookinfo")
async def webhookinfo(ctx: commands.Context, *, ref: str = ""):
    """Show details for a webhook by URL, ID, or name."""
    if not ref:
        await ctx.send(f"usage: `{PREFIX}webhookinfo <url | id | name>`")
        return

    with db() as con:
        row = None
        url_match = WEBHOOK_URL_RE.search(ref)
        if url_match:
            row = con.execute(
                "SELECT * FROM webhooks WHERE webhook_id = ?", (url_match.group(1),)
            ).fetchone()
        if row is None:
            row = con.execute(
                "SELECT * FROM webhooks WHERE webhook_id = ? OR name = ?",
                (ref.strip(), ref.strip()),
            ).fetchone()
        if row is None:
            await ctx.send(f"nothing saved for `{ref}` yet.")
            return
        info = dict(row)

    live_note = ""
    if info.get("token"):
        url = f"https://discord.com/api/webhooks/{info['webhook_id']}/{info['token']}"
        async with aiohttp.ClientSession() as session:
            live = await fetch_webhook_info(session, url)
        if live:
            live.update(
                first_seen=info.get("first_seen"),
                first_seen_by=info.get("first_seen_by"),
                last_check=now_utc(),
            )
            with db() as con:
                upsert_webhook(con, live)
            info = live
            live_note = "Refreshed from Discord just now."
        else:
            live_note = "Could not reach the webhook endpoint; showing the last saved details."

    await ctx.send(embed=webhook_embed(info, live_note))


@bot.command(name="websearch")
async def websearch(ctx: commands.Context, *, query: str = ""):
    """Search everything saved (text, embeds, attachments, names) and re-post
    matching messages in full."""
    if not query:
        await ctx.send(f"usage: `{PREFIX}websearch <text>`")
        return

    pattern = f"%{query}%"
    with db() as con:
        rows = con.execute(
            """
            SELECT m.*, w.name AS webhook_name
              FROM webhook_messages m
              LEFT JOIN webhooks w ON w.webhook_id = m.webhook_id
             WHERE m.content LIKE ?
                OR m.embeds LIKE ?
                OR m.attachments LIKE ?
                OR w.name LIKE ?
                OR m.author_name LIKE ?
             ORDER BY m.posted_at DESC
             LIMIT 25
            """,
            (pattern, pattern, pattern, pattern, pattern),
        ).fetchall()

    if not rows:
        await ctx.send(f"nothing saved matches `{query}`.")
        return

    resends = rows[:MAX_RESENDS]
    for r in resends:
        await resend_saved_message(ctx, r)

    if len(rows) > len(resends):
        lines = []
        for r in rows[len(resends):]:
            snippet = (r["content"] or "(no text)").strip().replace("\n", " ")
            if len(snippet) > 90:
                snippet = snippet[:87] + "..."
            lines.append(
                f"{r['webhook_name'] or r['author_name'] or 'webhook'} · "
                f"{channel_label(r['channel_id'])} · {fmt_dt(r['posted_at'])} · {snippet}"
            )
        e = discord.Embed(
            title=f"{len(rows) - len(resends)} more match(es)",
            description="\n".join(lines[:10]),
            color=0x57F287,
        )
        await ctx.send(embed=e)


@bot.command(name="weblist")
async def weblist(ctx: commands.Context, limit: int = 10):
    """List the most recently seen webhooks with their capture counts."""
    limit = max(1, min(limit, 25))
    with db() as con:
        rows = con.execute(
            """
            SELECT w.*, (SELECT COUNT(*) FROM webhook_messages m
                          WHERE m.webhook_id = w.webhook_id) AS msg_count
              FROM webhooks w
             ORDER BY w.last_check DESC
             LIMIT ?
            """,
            (limit,),
        ).fetchall()

    if not rows:
        await ctx.send("no webhooks recorded yet. Post a webhook URL in a channel I can read.")
        return

    e = discord.Embed(title=f"{len(rows)} webhook(s) on record", color=0xFEE75C)
    for r in rows:
        e.add_field(
            name=f"{r['name'] or 'unnamed webhook'} · {r['msg_count']} message(s)",
            value=f"ID `{r['webhook_id']}` · {channel_label(r['channel_id'])} · "
                  f"first seen {fmt_dt(r['first_seen'])}",
            inline=False,
        )
    await ctx.send(embed=e)


@bot.command(name="webforget")
@commands.has_permissions(manage_messages=True)
async def webforget(ctx: commands.Context, webhook_id: str = ""):
    """Delete one webhook and all its captured messages."""
    if not webhook_id.isdigit():
        await ctx.send(f"usage: `{PREFIX}webforget <webhook-id>`")
        return
    with db() as con:
        gone = con.execute("DELETE FROM webhooks WHERE webhook_id = ?", (webhook_id,)).rowcount
        con.execute("DELETE FROM webhook_messages WHERE webhook_id = ?", (webhook_id,))
    if gone:
        await ctx.send(f"deleted webhook `{webhook_id}` and its saved messages.")
    else:
        await ctx.send(f"no webhook `{webhook_id}` on record.")


@webforget.error
async def webforget_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("you need the Manage Messages permission to do that.")
    else:
        raise error


@bot.command(name="help")
async def help_cmd(ctx: commands.Context):
    e = discord.Embed(
        title="Webhook watcher",
        description=(
            "I record webhook details whenever a webhook URL is posted, capture "
            "every message that comes through those webhooks (text, embeds, "
            "attachments), and search it all.\n\n"
            f"`{PREFIX}webhookinfo <url | id | name>` - details for one webhook\n"
            f"`{PREFIX}websearch <text>` - search everything; matches get "
            "re-posted in full\n"
            f"`{PREFIX}weblist [n]` - recently seen webhooks\n"
            f"`{PREFIX}webforget <id>` - delete one webhook's records"
        ),
        color=0xEB459E,
    )
    await ctx.send(embed=e)


if __name__ == "__main__":
    init_db()
    bot.run(TOKEN)
