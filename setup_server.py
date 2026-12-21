#!/usr/bin/env python3
"""
setup_server.py - idempotent builder for a Twitch community Discord server.

Creates/updates: roles (+ hierarchy), categories, channels, permission
overwrites, native AutoMod rules, server safety settings, a Reels webhook,
and the welcome / rules / clips-guide messages.

Safe to re-run: everything is matched by name and only changed when it differs.
Things the script doesn't manage (other roles, channels, member overwrites)
are left alone.

Usage:
    set DISCORD_BOT_TOKEN and DISCORD_GUILD_ID, then
    python setup_server.py --dry-run     # show what would change, change nothing
    python setup_server.py               # apply

Optional env vars for the welcome message:
    STREAMER_NAME, TWITCH_URL, YOUTUBE_URL, INSTAGRAM_URL
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import traceback
from dataclasses import dataclass, field
from datetime import timedelta

import discord
from discord import Permissions

# =============================================================================
# CONFIG - edit names here. If you rename something in the Discord UI, rename
# it here too, or the next run will create a fresh copy under the old name.
# =============================================================================

BRAND = os.getenv("STREAMER_NAME", "White Shogun")
TWITCH_URL = os.getenv("TWITCH_URL", "https://www.twitch.tv/white_shoguun")
YOUTUBE_URL = os.getenv("YOUTUBE_URL", "https://www.youtube.com/@dynamic-0-1")
INSTAGRAM_URL = os.getenv("INSTAGRAM_URL", "https://www.instagram.com/huss_huss_master/")

REASON = "Server setup script"

# Give Server Boosters access to the sub lounge as well.
BOOSTERS_COUNT_AS_SUBS = True


def perms(*names: str) -> Permissions:
    return Permissions(**{n: True for n in names})


# @everyone baseline. Members can chat as soon as they pass Rules Screening
# (Onboarding requires @everyone to be able to talk in 5+ default channels).
EVERYONE_PERMS = perms(
    "view_channel", "read_message_history", "send_messages",
    "send_messages_in_threads", "add_reactions", "use_application_commands",
    "change_nickname", "create_instant_invite", "connect", "speak",
    "use_voice_activation",
)
# "Member" (granted by Onboarding) unlocks links, images, threads, streaming.
# New accounts that skip Onboarding can talk but can't post links or media.
MEMBER_PERMS = perms(
    "embed_links", "attach_files", "use_external_emojis",
    "use_external_stickers", "create_public_threads", "stream",
    "send_voice_messages",
)
MOD_PERMS = perms(
    *[n for n, v in MEMBER_PERMS if v],
    "manage_messages", "manage_threads", "create_private_threads",
    "kick_members", "ban_members", "moderate_members", "manage_nicknames",
    "view_audit_log", "mute_members", "deafen_members", "move_members",
)


@dataclass
class RoleSpec:
    key: str
    name: str
    colour: int = 0
    hoist: bool = False
    mentionable: bool = False
    permissions: Permissions = field(default_factory=Permissions.none)


# Listed top -> bottom; this order is applied as the role hierarchy.
ROLES = [
    RoleSpec("owner", "Owner", 0xE91E63, hoist=True, permissions=perms("administrator")),
    RoleSpec("mod", "Mod", 0x3498DB, hoist=True, permissions=MOD_PERMS),
    RoleSpec("vip", "VIP", 0xF1C40F, hoist=True, permissions=MEMBER_PERMS),
    RoleSpec("sub", "Sub", 0x9146FF, hoist=True, permissions=MEMBER_PERMS),
    RoleSpec("member", "Member", 0, permissions=MEMBER_PERMS),
    RoleSpec("muted", "Muted", 0x546E7A),
    # Self-assign notification roles (offered in Onboarding). Not mentionable
    # by members; alert bots get "mention everyone" in the alert channels.
    RoleSpec("live_pings", "Live Pings", 0x9146FF),
    RoleSpec("reels_pings", "Reels Pings", 0xE1306C),
    RoleSpec("event_pings", "Event Pings", 0x2ECC71),
]

# --- Permission overwrite profiles ------------------------------------------
# Keys: "@everyone", a RoleSpec key, or "@bots" (every bot's managed role,
# except this setup bot). Overwrites for "sub" are copied to Twitch/YouTube
# integration roles (and the Booster role if enabled).
MUTED_DENY = dict(
    send_messages=False, send_messages_in_threads=False,
    create_public_threads=False, create_private_threads=False,
    add_reactions=False, speak=False, stream=False, send_voice_messages=False,
)
READ_ONLY = dict(
    send_messages=False, send_messages_in_threads=False,
    create_public_threads=False, create_private_threads=False,
)
STAFF_POST = dict(send_messages=True, embed_links=True, attach_files=True)
BOT_POST = dict(view_channel=True, send_messages=True, embed_links=True,
                attach_files=True, mention_everyone=True)

PROFILES: dict[str, dict[str, dict]] = {
    "public": {"muted": MUTED_DENY},
    "read_only": {"@everyone": READ_ONLY, "mod": STAFF_POST,
                  "muted": dict(add_reactions=False)},
    # Everyone can read; only the server owner / Owner role (Administrator) posts.
    "owner_post": {"@everyone": READ_ONLY, "muted": dict(add_reactions=False)},
    "alerts": {"@everyone": READ_ONLY, "mod": STAFF_POST,
               "muted": dict(add_reactions=False), "@bots": BOT_POST},
    "subs": {"@everyone": dict(view_channel=False), "mod": dict(view_channel=True),
             "vip": dict(view_channel=True), "sub": dict(view_channel=True),
             "muted": MUTED_DENY},
    "staff": {"@everyone": dict(view_channel=False), "mod": dict(view_channel=True),
              "@bots": dict(view_channel=True, send_messages=True, embed_links=True)},
    "mod_log": {"@everyone": dict(view_channel=False),
                "mod": dict(view_channel=True, send_messages=False),
                "@bots": dict(view_channel=True, send_messages=True,
                              embed_links=True, attach_files=True)},
}


@dataclass
class ChannelSpec:
    name: str
    kind: str = "text"            # "text" or "voice"
    profile: str | None = None    # None = same as its category
    topic: str = ""
    slowmode: int = 0             # seconds
    webhook: str | None = None    # create a webhook with this name
    news: bool = False            # make it an Announcement channel (needs Community)


@dataclass
class CategorySpec:
    name: str
    profile: str
    channels: list[ChannelSpec]


LAYOUT = [
    CategorySpec("📌 INFO", "read_only", [
        ChannelSpec("welcome", topic="Start here."),
        ChannelSpec("rules", topic="Read these. Breaking them gets you muted or banned."),
        ChannelSpec("socials", profile="owner_post", topic="All my links: Twitch, YouTube, Instagram."),
        ChannelSpec("announcements", topic="Stream news and server updates.", news=True),
        ChannelSpec("stream-schedule", topic="When I'm live this week."),
    ]),
    CategorySpec("🔴 LIVE", "public", [
        ChannelSpec("going-live", profile="alerts", webhook="Live Alerts",
                    topic="Automatic Twitch go-live alerts. Grab the Live Pings role to get pinged."),
    ]),
    CategorySpec("🎬 CLIPS & REELS", "public", [
        ChannelSpec("daily-reels", profile="alerts", webhook="Reels Feed",
                    topic="My new YouTube videos, Shorts and Instagram posts, posted automatically."),
        ChannelSpec("community-clips", slowmode=30,
                    topic="Share your clips from the stream. Links allowed here."),
    ]),
    CategorySpec("💬 COMMUNITY", "public", [
        ChannelSpec("general"),
        ChannelSpec("off-topic"),
        ChannelSpec("gaming"),
        ChannelSpec("self-promo", slowmode=21600,
                    topic="One post every 6 hours. Links allowed here. No Discord invites."),
        ChannelSpec("suggestions", slowmode=60, topic="Stream and server ideas."),
    ]),
    CategorySpec("⭐ SUBS & VIPS", "subs", [
        ChannelSpec("sub-lounge", topic="For subs, members, boosters and VIPs."),
        ChannelSpec("Sub Lounge VC", kind="voice"),
    ]),
    CategorySpec("🔊 VOICE", "public", [
        ChannelSpec("Hangout", kind="voice"),
        ChannelSpec("Watch Party", kind="voice"),
    ]),
    CategorySpec("🛡️ STAFF", "staff", [
        ChannelSpec("mod-chat"),
        ChannelSpec("mod-log", profile="mod_log",
                    topic="AutoMod alerts and bot logs. Read-only."),
        ChannelSpec("mod-updates", topic="Discord's Community updates channel."),
        ChannelSpec("bot-commands"),
    ]),
]

# Channels where links are allowed (the link filter skips them).
LINK_OK_CHANNELS = ["community-clips", "self-promo", "going-live", "daily-reels", "socials",
                    "announcements", "stream-schedule", "mod-chat", "mod-log",
                    "bot-commands"]
LINK_OK_ROLES = ["mod", "vip"]

# =============================================================================
# Engine
# =============================================================================

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


class Runner:
    def __init__(self, dry_run: bool):
        self.dry_run = dry_run
        self.changes = 0
        self.warnings: list[str] = []

    async def do(self, desc: str, make_coro):
        """Run one change, or only describe it in dry-run mode."""
        self.changes += 1
        if self.dry_run:
            print(f"  [dry-run] would {desc}")
            return None
        print(f"  + {desc}")
        return await make_coro()

    def ok(self, desc: str):
        print(f"  = {desc}")

    def warn(self, desc: str):
        self.warnings.append(desc)
        print(f"  ! {desc}")


class Targets:
    """Resolves profile keys to the guild's role objects."""

    def __init__(self, guild: discord.Guild, roles: dict[str, discord.Role]):
        self.guild = guild
        self.roles = roles
        self.bots = [r for r in guild.roles
                     if r.is_bot_managed() and r != guild.self_role]
        self.sub_equiv = [r for r in guild.roles if r.is_integration()]
        if BOOSTERS_COUNT_AS_SUBS and guild.premium_subscriber_role:
            self.sub_equiv.append(guild.premium_subscriber_role)

    def resolve(self, key: str) -> list[discord.Role]:
        if key == "@everyone":
            return [self.guild.default_role]
        if key == "@bots":
            return list(self.bots)
        role = self.roles.get(key)
        return [role] if role else []

    def managed(self) -> set:
        # Targets whose overwrites we fully own (we add, change and remove them).
        # Bot roles are not here: we only add to theirs, never remove.
        return {self.guild.default_role, *self.roles.values(), *self.sub_equiv}

    def overwrites(self, profile: str, existing: dict | None):
        prof = PROFILES[profile]
        desired: dict = {}
        missing = []
        for key, values in prof.items():
            objs = self.resolve(key)
            if not objs and key != "@bots":
                missing.append(key)
            if key == "sub":
                objs = objs + self.sub_equiv
            for obj in objs:
                desired[obj] = discord.PermissionOverwrite(**values)
        if existing:
            managed = self.managed()
            for target, ow in existing.items():
                if target not in managed and target not in desired:
                    desired[target] = ow
        return desired, missing


def find_channel(guild: discord.Guild, name: str, kind: str):
    cls = discord.VoiceChannel if kind == "voice" else discord.TextChannel
    return discord.utils.find(lambda c: c.name == name and isinstance(c, cls),
                              guild.channels)


# --- roles ------------------------------------------------------------------

async def ensure_roles(r: Runner, guild: discord.Guild) -> dict[str, discord.Role]:
    print("\nRoles")
    me = guild.me
    roles: dict[str, discord.Role] = {}
    for spec in ROLES:
        role = discord.utils.get(guild.roles, name=spec.name)
        if role is None:
            role = await r.do(
                f"create role @{spec.name}",
                lambda s=spec: guild.create_role(
                    name=s.name, permissions=s.permissions,
                    colour=discord.Colour(s.colour), hoist=s.hoist,
                    mentionable=s.mentionable, reason=REASON))
        else:
            changes = {}
            if role.permissions != spec.permissions:
                changes["permissions"] = spec.permissions
            if role.colour.value != spec.colour:
                changes["colour"] = discord.Colour(spec.colour)
            if role.hoist != spec.hoist:
                changes["hoist"] = spec.hoist
            if role.mentionable != spec.mentionable:
                changes["mentionable"] = spec.mentionable
            if not changes:
                r.ok(f"role @{spec.name}")
            elif role >= me.top_role:
                r.warn(f"role @{spec.name} is above the setup bot's role; "
                       f"can't update {', '.join(changes)} (fine if you dragged it there)")
            else:
                await r.do(f"update role @{spec.name}: {', '.join(changes)}",
                           lambda ro=role, c=changes: ro.edit(**c, reason=REASON))
        if role:
            roles[spec.key] = role

    everyone = guild.default_role
    if everyone.permissions != EVERYONE_PERMS:
        await r.do("set @everyone base permissions",
                   lambda: everyone.edit(permissions=EVERYONE_PERMS, reason=REASON))
    else:
        r.ok("@everyone permissions")
    return roles


async def ensure_role_order(r: Runner, guild: discord.Guild, roles: dict[str, discord.Role]):
    me = guild.me
    ours = [roles[s.key] for s in ROLES if s.key in roles]
    movable = [x for x in ours if x < me.top_role]
    current = sorted(movable, key=lambda x: x.position, reverse=True)
    if [x.id for x in current] == [x.id for x in movable]:
        r.ok("role hierarchy order")
        return
    top = me.top_role.position - 1
    if top - len(movable) < 1:
        r.warn("setup bot's role is too low to order roles; drag it to the top and re-run")
        return
    positions = {role: top - i for i, role in enumerate(movable)}
    await r.do("reorder roles: " + " > ".join(x.name for x in movable),
               lambda: guild.edit_role_positions(positions, reason=REASON))


# --- categories / channels --------------------------------------------------

async def ensure_layout(r: Runner, guild: discord.Guild, targets: Targets,
                        hooks: dict) -> dict:
    chans: dict[str, discord.abc.GuildChannel] = {}
    community = "COMMUNITY" in guild.features
    for cspec in LAYOUT:
        print(f"\n{cspec.name}")
        cat = discord.utils.get(guild.categories, name=cspec.name)
        ow, missing = targets.overwrites(cspec.profile, cat.overwrites if cat else None)
        note = f" (pending roles: {', '.join(missing)})" if missing else ""
        if cat is None:
            cat = await r.do(f"create category {cspec.name}{note}",
                             lambda: guild.create_category(cspec.name, overwrites=ow, reason=REASON))
        elif cat.overwrites != ow:
            await r.do(f"update permissions on category {cspec.name}{note}",
                       lambda: cat.edit(overwrites=ow, reason=REASON))
        else:
            r.ok(f"category {cspec.name}")

        for spec in cspec.channels:
            ch = await ensure_channel(r, guild, targets, cat, cspec, spec)
            if ch is not None:
                chans[spec.name] = ch
                if spec.news and community and not ch.is_news():
                    await r.do(f"make #{spec.name} an Announcement channel",
                               lambda c=ch: c.edit(type=discord.ChannelType.news, reason=REASON))
                elif spec.news and not community:
                    print(f"    (#{spec.name} becomes an Announcement channel after you enable Community and re-run)")
            if spec.webhook:
                hook = await ensure_webhook(r, ch, spec)
                if hook is not None:
                    hooks[spec.webhook] = hook
    return chans


async def ensure_channel(r, guild, targets, cat, cspec, spec):
    label = f"#{spec.name}" if spec.kind == "text" else f"🔊{spec.name}"
    ch = find_channel(guild, spec.name, spec.kind)
    profile = spec.profile or cspec.profile
    ow, missing = targets.overwrites(profile, ch.overwrites if ch else None)
    note = f" (pending roles: {', '.join(missing)})" if missing else ""

    if ch is None:
        if spec.kind == "voice":
            make = lambda: guild.create_voice_channel(
                spec.name, category=cat, overwrites=ow, reason=REASON)
        else:
            make = lambda: guild.create_text_channel(
                spec.name, category=cat, overwrites=ow, topic=spec.topic or None,
                slowmode_delay=spec.slowmode, reason=REASON)
        return await r.do(f"create {label}{note}", make)

    changes = {}
    if cat is not None and ch.category_id != cat.id:
        changes["category"] = cat
    if spec.kind == "text":
        if (ch.topic or "") != spec.topic:
            changes["topic"] = spec.topic or None
        if ch.slowmode_delay != spec.slowmode:
            changes["slowmode_delay"] = spec.slowmode
    if ch.overwrites != ow:
        changes["overwrites"] = ow
    if changes:
        await r.do(f"update {label}: {', '.join(changes)}{note}",
                   lambda: ch.edit(**changes, reason=REASON))
    else:
        r.ok(label)
    return ch


async def ensure_webhook(r: Runner, ch, spec: ChannelSpec):
    if ch is None:
        await r.do(f"create webhook '{spec.webhook}' in #{spec.name}", lambda: None)
        return
    existing = discord.utils.get(await ch.webhooks(), name=spec.webhook)
    if existing is not None:
        r.ok(f"webhook '{spec.webhook}' in #{spec.name}")
        return existing
    return await r.do(f"create webhook '{spec.webhook}' in #{spec.name}",
                      lambda: ch.create_webhook(name=spec.webhook, reason=REASON))


# Which webhook / ping role each alerts.py variable points at.
ALERT_ENV = {
    "DISCORD_LIVE_WEBHOOK": ("hook", "Live Alerts"),
    "DISCORD_FEED_WEBHOOK": ("hook", "Reels Feed"),
    "LIVE_PING_ROLE_ID": ("role", "live_pings"),
    "FEED_PING_ROLE_ID": ("role", "reels_pings"),
}
ALERT_ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".alerts.env")


async def ensure_alert_env(r: Runner, hooks: dict, roles: dict):
    """Write webhook URLs and ping role IDs to .alerts.env for alerts.py.
    Keeps any other lines you added (e.g. Twitch keys)."""
    print("\nAlert config (.alerts.env)")
    values = {}
    for key, (kind, name) in ALERT_ENV.items():
        obj = hooks.get(name) if kind == "hook" else roles.get(name)
        if obj is not None:
            values[key] = obj.url if kind == "hook" else str(obj.id)
    old = None
    if os.path.exists(ALERT_ENV_FILE):
        with open(ALERT_ENV_FILE, encoding="utf-8") as f:
            old = f.read()
    lines, seen = [], set()
    for line in (old or "").splitlines():
        key = line.split("=", 1)[0].strip()
        if key in values:
            seen.add(key)
            line = f"{key}={values[key]}"
        lines.append(line)
    lines += [f"{k}={v}" for k, v in values.items() if k not in seen]
    new = "\n".join(lines) + "\n"
    if new == old:
        r.ok(".alerts.env is up to date")
        return

    async def write():
        with open(ALERT_ENV_FILE, "w", encoding="utf-8") as f:
            f.write(new)
    await r.do("write webhook URLs and ping role IDs to .alerts.env "
               "(webhook URLs are secrets: never share or commit this file)", write)


# --- server settings --------------------------------------------------------

async def ensure_guild_settings(r: Runner, guild: discord.Guild, chans: dict):
    print("\nServer settings")
    changes = {}
    if guild.verification_level.value < discord.VerificationLevel.medium.value:
        changes["verification_level"] = discord.VerificationLevel.medium
    if guild.explicit_content_filter != discord.ContentFilter.all_members:
        changes["explicit_content_filter"] = discord.ContentFilter.all_members
    if guild.default_notifications != discord.NotificationLevel.only_mentions:
        changes["default_notifications"] = discord.NotificationLevel.only_mentions
    welcome = chans.get("welcome")
    if welcome and guild.system_channel != welcome:
        changes["system_channel"] = welcome   # native "X joined" welcome messages
    if "COMMUNITY" in guild.features:
        if chans.get("rules") and guild.rules_channel != chans["rules"]:
            changes["rules_channel"] = chans["rules"]
        if chans.get("mod-updates") and guild.public_updates_channel != chans["mod-updates"]:
            changes["public_updates_channel"] = chans["mod-updates"]
    else:
        print("    (Community is off: rules/updates channels get set after you enable it and re-run)")
    if changes:
        await r.do("update server settings: " + ", ".join(changes),
                   lambda: guild.edit(**changes, reason=REASON))
    else:
        r.ok("verification, content filter, notifications, system channel")


# --- AutoMod ----------------------------------------------------------------

def automod_specs(roles: dict, chans: dict) -> list[dict]:
    T = discord.AutoModRuleTriggerType
    alert_id = chans["mod-log"].id if chans.get("mod-log") else 0
    alert = discord.AutoModRuleAction(channel_id=alert_id)

    def block(msg):
        return discord.AutoModRuleAction(custom_message=msg)

    mods = [roles[k] for k in ("owner", "mod") if k in roles]
    link_roles = [roles[k] for k in ("owner", *LINK_OK_ROLES) if k in roles]
    link_chans = [chans[n] for n in LINK_OK_CHANNELS if n in chans]
    return [
        dict(name="Setup: Block Discord invites", singleton=False,
             trigger=discord.AutoModTrigger(
                 type=T.keyword,
                 regex_patterns=[r"(discord\.gg|discord(app)?\.com/invite|dsc\.gg)/\S+"]),
             actions=[block("Discord invite links aren't allowed here."), alert],
             exempt_roles=mods, exempt_channels=[]),
        dict(name="Setup: Links only in clip/promo channels", singleton=False,
             trigger=discord.AutoModTrigger(
                 type=T.keyword, regex_patterns=[r"https?://\S+", r"\bwww\.\S+"]),
             actions=[block("Links go in #community-clips or #self-promo."), alert],
             exempt_roles=link_roles, exempt_channels=link_chans),
        dict(name="Setup: Mention spam", singleton=True,
             trigger=discord.AutoModTrigger(
                 type=T.mention_spam, mention_limit=5, mention_raid_protection=True),
             actions=[block("Too many mentions."), alert,
                      discord.AutoModRuleAction(duration=timedelta(minutes=10))],
             exempt_roles=mods, exempt_channels=[]),
        dict(name="Setup: Suspected spam", singleton=True,
             trigger=discord.AutoModTrigger(type=T.spam),
             actions=[block("Message flagged as spam."), alert],
             exempt_roles=[], exempt_channels=[]),
        dict(name="Setup: Slurs and sexual content", singleton=True,
             trigger=discord.AutoModTrigger(
                 type=T.keyword_preset, presets=discord.AutoModPresets.all()),
             actions=[block("That language isn't allowed here."), alert],
             exempt_roles=[], exempt_channels=[]),
    ]


async def ensure_automod(r: Runner, guild: discord.Guild, roles: dict, chans: dict):
    print("\nAutoMod")
    existing = await guild.fetch_automod_rules()
    names = {x.name for x in existing}
    by_type = {x.trigger.type: x.name for x in existing}
    for spec in automod_specs(roles, chans):
        ttype = spec["trigger"].type
        if spec["name"] in names:
            r.ok(f"rule '{spec['name']}' (exists; edits made in the UI are kept)")
            continue
        if spec["singleton"] and ttype in by_type:
            r.ok(f"rule '{spec['name']}' skipped: Discord allows one {ttype.name} rule "
                 f"and '{by_type[ttype]}' already exists")
            continue
        await r.do(f"create AutoMod rule '{spec['name']}'",
                   lambda s=spec: guild.create_automod_rule(
                       name=s["name"],
                       event_type=discord.AutoModRuleEventType.message_send,
                       trigger=s["trigger"], actions=s["actions"], enabled=True,
                       exempt_roles=s["exempt_roles"],
                       exempt_channels=s["exempt_channels"], reason=REASON))


# --- messages ---------------------------------------------------------------

def build_messages(roles: dict, chans: dict) -> list[tuple[str, str, discord.Embed, bool]]:
    def c(name):
        return f"<#{chans[name].id}>" if name in chans else f"#{name}"

    def ro(key):
        return f"<@&{roles[key].id}>" if key in roles else f"@{key}"

    welcome = discord.Embed(
        title=f"Welcome to {BRAND}'s community! 👋",
        colour=0x9146FF,
        description="\n".join(filter(None, [
            "Glad you're here. Here's how to get started:",
            "",
            f"**1.** Read {c('rules')}.",
            "**2.** Pick your roles and notifications in <id:customize>.",
            f"**3.** Say hi in {c('general')}.",
            "",
            f"🔴 Go-live alerts post in {c('going-live')}. Grab {ro('live_pings')} to get pinged.",
            f"🎬 New videos, Shorts and Reels land in {c('daily-reels')}. "
            f"Share your clips in {c('community-clips')}.",
            f"⭐ Subs, channel members and boosters get {c('sub-lounge')}.",
            f"🔗 All my links are in {c('socials')}.",
        ])),
    )

    social_rows = [("🟣", "Twitch", TWITCH_URL, "Live streams"),
                   ("🔴", "YouTube", YOUTUBE_URL, "Videos and Shorts"),
                   ("📸", "Instagram", INSTAGRAM_URL, "Daily Reels")]
    socials = discord.Embed(
        title=f"Follow {BRAND} everywhere",
        colour=0x9146FF,
        description="\n\n".join(
            [f"{icon} **[{name}]({url})** · {what}\n{url}"
             for icon, name, url, what in social_rows if url]
            or ["Links coming soon."]
        ) + f"\n\nGet pinged for new posts: pick {ro('live_pings')} and "
            f"{ro('reels_pings')} in <id:customize>.",
    )

    rules = discord.Embed(
        title="Server Rules",
        colour=0xE91E63,
        description="\n\n".join([
            "**1. Be respectful.** No harassment, hate speech, slurs, or personal attacks.",
            "**2. No spam or advertising.** Self-promo goes in "
            f"{c('self-promo')} only. Don't DM people ads.",
            "**3. Keep it SFW.** No NSFW, gore, or shock content, including in names and avatars.",
            f"**4. Use the right channel.** Clips go in {c('community-clips')}, links stay out of general chat.",
            "**5. No drama or backseating.** Don't bring fights from other communities, and no "
            "backseat gaming unless I ask for help.",
            "**6. Protect privacy.** Don't share anyone's personal info, including your own.",
            "**7. Follow Discord's [Terms](https://discord.com/terms) and "
            "[Community Guidelines](https://discord.com/guidelines).**",
            "**8. Mods have the final say.** If you disagree with a mod action, DM a mod calmly "
            "instead of arguing in public.",
            "Breaking the rules gets you a warning, a mute, or a ban, depending on how serious it is.",
        ]),
    )

    clips = discord.Embed(
        title="How to share a clip",
        colour=0x2ECC71,
        description="\n".join([
            "• Post a Twitch clip, YouTube Short, or Reel link, or upload the video.",
            "• Say what happened in one line so people know what they're clicking.",
            "• One clip per message, and keep it from the stream or the community.",
            "• React to the ones you like. The best ones might show up on stream.",
        ]),
    )
    # (key, channel name, embed, pin)
    return [("welcome", "welcome", welcome, True),
            ("socials", "socials", socials, False),
            ("rules", "rules", rules, True),
            ("clips-guide", "community-clips", clips, True)]


def embed_ref(key: str, embed: discord.Embed) -> str:
    digest = hashlib.sha1(json.dumps(embed.to_dict(), sort_keys=True).encode()).hexdigest()[:8]
    return f"ref:{key}·{digest}"


async def ensure_messages(r: Runner, client: discord.Client, roles: dict, chans: dict):
    print("\nMessages")
    for key, chan_name, embed, pin in build_messages(roles, chans):
        ref = embed_ref(key, embed)
        embed.set_footer(text=ref)
        ch = chans.get(chan_name)
        if ch is None:
            await r.do(f"post '{key}' message in #{chan_name}", lambda: None)
            continue
        found = None
        async for msg in ch.history(limit=100):
            if (msg.author.id == client.user.id and msg.embeds
                    and (msg.embeds[0].footer.text or "").startswith(f"ref:{key}·")):
                found = msg
                break
        if found is None:
            async def post(ch=ch, embed=embed, pin=pin):
                msg = await ch.send(embed=embed)
                if pin:
                    try:
                        await msg.pin(reason=REASON)
                    except discord.HTTPException:
                        pass
                return msg
            await r.do(f"post '{key}' message in #{chan_name}", post)
        elif found.embeds[0].footer.text != ref:
            await r.do(f"update '{key}' message in #{chan_name}",
                       lambda m=found, e=embed: m.edit(embed=e))
        else:
            r.ok(f"'{key}' message in #{chan_name}")


# --- main -------------------------------------------------------------------

async def run_setup(client: discord.Client, guild: discord.Guild, dry_run: bool) -> Runner:
    r = Runner(dry_run)
    me = guild.me
    print(f"Server: {guild.name} ({guild.id})  |  bot: {client.user}  |  "
          f"{'DRY RUN - nothing will change' if dry_run else 'APPLYING CHANGES'}")
    if not me.guild_permissions.administrator:
        r.warn("setup bot lacks Administrator; some steps may fail with 403 "
               "(it can only grant permissions it has itself)")
    if "COMMUNITY" not in guild.features:
        print("Community is not enabled yet. Run once, enable Community, then run again.")

    roles = await ensure_roles(r, guild)
    await ensure_role_order(r, guild, roles)
    targets = Targets(guild, roles)
    hooks: dict = {}
    chans = await ensure_layout(r, guild, targets, hooks)
    await ensure_alert_env(r, hooks, roles)
    await ensure_guild_settings(r, guild, chans)
    await ensure_automod(r, guild, roles, chans)
    await ensure_messages(r, client, roles, chans)
    return r


class SetupClient(discord.Client):
    def __init__(self, guild_id: int, dry_run: bool):
        super().__init__(intents=discord.Intents(guilds=True))
        self.guild_id = guild_id
        self.dry_run = dry_run
        self.exit_code = 0
        self._started = False

    async def on_ready(self):
        if self._started:        # on_ready can fire again after a reconnect
            return
        self._started = True
        try:
            guild = self.get_guild(self.guild_id)
            if guild is None:
                print(f"Bot is not in server {self.guild_id}. Invite it first (see README).")
                self.exit_code = 2
                return
            r = await run_setup(self, guild, self.dry_run)
            verb = "would make" if self.dry_run else "made"
            print(f"\nDone: {verb} {r.changes} change(s), {len(r.warnings)} warning(s).")
            if self.dry_run and r.changes:
                print("Run again without --dry-run to apply.")
        except discord.Forbidden as e:
            print(f"\nMissing permission: {e}. Give the setup bot Administrator and "
                  "drag its role to the top of the role list.")
            self.exit_code = 1
        except Exception:
            traceback.print_exc()
            self.exit_code = 1
        finally:
            await self.close()


def main():
    ap = argparse.ArgumentParser(description="Build out a Twitch community Discord server.")
    ap.add_argument("--dry-run", action="store_true",
                    help="show what would change without changing anything")
    ap.add_argument("--guild-id", default=os.getenv("DISCORD_GUILD_ID"),
                    help="server ID (default: $DISCORD_GUILD_ID)")
    args = ap.parse_args()

    token = os.getenv("DISCORD_BOT_TOKEN")
    if not token:
        sys.exit("Set the DISCORD_BOT_TOKEN environment variable.")
    if not args.guild_id or not str(args.guild_id).isdigit():
        sys.exit("Set DISCORD_GUILD_ID (or pass --guild-id) to your server's numeric ID.")

    client = SetupClient(int(args.guild_id), args.dry_run)
    client.run(token, log_level=logging.WARNING)
    sys.exit(client.exit_code)


if __name__ == "__main__":
    main()
