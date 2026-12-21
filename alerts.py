#!/usr/bin/env python3
"""
alerts.py - posts to Discord when you go live on Twitch, upload to YouTube,
or post on Instagram. Uses Discord webhooks, so no bot has to stay online.

Each run checks once and remembers what it already announced in state.json.
Run it on a schedule (GitHub Actions, see .github/workflows/alerts.yml) or
keep it running locally with --loop.

    python alerts.py --dry-run     # check and print, post nothing, save nothing
    python alerts.py --test        # post a test message to each webhook
    python alerts.py               # check once
    python alerts.py --loop 120    # check every 2 minutes until stopped

Settings come from environment variables. For local runs they're also read
from .alerts.env (setup_server.py writes the webhook URLs and role IDs there):

    DISCORD_LIVE_WEBHOOK   webhook in #going-live            (secret)
    DISCORD_FEED_WEBHOOK   webhook in #daily-reels           (secret)
    LIVE_PING_ROLE_ID      role to ping for go-live (Live Pings)
    FEED_PING_ROLE_ID      role to ping for new posts (Reels Pings)
    STREAMER_NAME          shown in messages
    TWITCH_LOGIN           your Twitch username
    TWITCH_CLIENT_ID       from dev.twitch.tv                (secret)
    TWITCH_CLIENT_SECRET   from dev.twitch.tv                (secret)
    YOUTUBE_CHANNEL        @handle, channel URL, or UC... channel ID
    IG_ACCESS_TOKEN        optional, Instagram API token     (secret)

Only the Python standard library is used.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

# Public settings (not secret). Environment variables override these.
DEFAULTS = {
    "STREAMER_NAME": "White Shogun",
    "TWITCH_LOGIN": "white_shoguun",
    "YOUTUBE_CHANNEL": "@dynamic-0-1",
}

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.getenv("ALERTS_STATE_FILE", os.path.join(HERE, "state.json"))
ENV_FILE = os.path.join(HERE, ".alerts.env")
UA = "Mozilla/5.0 (compatible; stream-alerts/1.0)"
FAIL_LIMIT = 3              # fail the run after this many errors in a row per source
RESTART_GRACE = 30 * 60     # a new Twitch stream within 30 min of going offline isn't re-announced
MAX_AGE = 2 * 24 * 3600     # never announce YouTube/Instagram posts older than this
COLOURS = {"twitch": 0x9146FF, "youtube": 0xFF0000, "instagram": 0xE1306C}

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


# --- helpers -----------------------------------------------------------------

def load_env_file(path: str):
    """KEY=VALUE lines; real environment variables win."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def env(name: str) -> str:
    return (os.getenv(name) or DEFAULTS.get(name, "")).strip()


def http(url, *, data=None, headers=None, method=None, timeout=20):
    """Returns (status, final_url, body). Raises urllib.error.HTTPError on 4xx/5xx."""
    h = {"User-Agent": UA, **(headers or {})}
    if isinstance(data, (dict, list)):
        data = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    elif isinstance(data, str):
        data = data.encode()
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.geturl(), resp.read()


def parse_time(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00").replace("+0000", "+00:00")).timestamp()


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8-sig") as f:
            return json.load(f)
    return {}


def save_state(state: dict):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")


class Discord:
    def __init__(self, dry_run: bool):
        self.dry_run = dry_run

    def post(self, webhook: str, *, content: str, embed: dict, username: str, role_id: str = ""):
        payload = {
            "content": content,
            "embeds": [embed],
            "username": username,
            # Only ever ping the one role we mean to, never @everyone.
            "allowed_mentions": {"parse": [], "roles": [role_id] if role_id else []},
        }
        if self.dry_run:
            print(f"    [dry-run] would post as '{username}': {content} | {embed.get('title')} | {embed.get('url')}")
            return
        if not webhook:
            raise RuntimeError("webhook URL is not set")
        sep = "&" if "?" in webhook else "?"
        for _ in range(3):
            try:
                http(webhook + sep + "wait=true", data=payload)
                print(f"    posted: {embed.get('title')}")
                return
            except urllib.error.HTTPError as e:
                if e.code == 429:   # rate limited
                    retry = json.loads(e.read() or b"{}").get("retry_after", 2)
                    time.sleep(float(retry) + 0.5)
                    continue
                raise RuntimeError(f"Discord webhook returned HTTP {e.code}") from None
        raise RuntimeError("Discord kept rate-limiting the webhook")


def ping(role_id: str) -> str:
    return f"<@&{role_id}> " if role_id else ""


# --- Twitch ------------------------------------------------------------------

def check_twitch(state: dict, cfg: dict, discord: Discord):
    login = cfg["twitch_login"].lower().lstrip("@")
    if not login:
        return "not configured"
    if not (cfg["twitch_client_id"] and cfg["twitch_client_secret"]):
        raise RuntimeError("TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET are not set")

    # App access token (client credentials). Not saved: state.json may be public.
    _, _, body = http("https://id.twitch.tv/oauth2/token", data=urllib.parse.urlencode({
        "client_id": cfg["twitch_client_id"],
        "client_secret": cfg["twitch_client_secret"],
        "grant_type": "client_credentials",
    }), headers={"Content-Type": "application/x-www-form-urlencoded"})
    token = json.loads(body)["access_token"]

    _, _, body = http("https://api.twitch.tv/helix/streams?user_login=" + urllib.parse.quote(login),
                      headers={"Client-Id": cfg["twitch_client_id"], "Authorization": f"Bearer {token}"})
    streams = json.loads(body).get("data", [])
    st = state.setdefault("twitch", {})
    now = time.time()

    if not streams:
        if st.get("live"):
            st["live"] = False
            st["offline_since"] = int(now)
            return "went offline"
        return "offline"

    s = streams[0]
    if s["id"] == st.get("stream_id"):
        return "live (already announced)"
    restarted = st.get("offline_since") and now - st["offline_since"] < RESTART_GRACE
    st.update(live=True, stream_id=s["id"])
    st.pop("offline_since", None)
    if restarted:
        return "live again after a short drop (not re-announced)"

    url = f"https://twitch.tv/{login}"
    thumb = s["thumbnail_url"].replace("{width}", "1280").replace("{height}", "720")
    embed = {
        "title": s.get("title") or f"{s['user_name']} is live",
        "url": url,
        "color": COLOURS["twitch"],
        "author": {"name": f"{s['user_name']} is live on Twitch", "url": url},
        "fields": [{"name": "Playing", "value": s.get("game_name") or "Just Chatting", "inline": True}],
        "image": {"url": f"{thumb}?t={int(now)}"},
        "timestamp": s["started_at"],
    }
    discord.post(cfg["live_webhook"], username="Live Alert", role_id=cfg["live_role"], embed=embed,
                 content=f"{ping(cfg['live_role'])}{cfg['name']} is live! Come hang out 🔴 {url}")
    return "went live (announced)"


# --- YouTube -----------------------------------------------------------------

YT_NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
         "media": "http://search.yahoo.com/mrss/"}


def resolve_youtube_channel(spec: str, st: dict) -> str:
    """Accepts UC... IDs, /channel/UC... URLs, @handles or handle URLs."""
    m = re.search(r"(UC[\w-]{22})", spec)
    if m:
        return m.group(1)
    if st.get("channel_spec") == spec and st.get("channel_id"):
        return st["channel_id"]
    m = re.search(r"@([\w.\-]+)", spec)
    handle = m.group(1) if m else spec.strip("/").split("/")[-1]
    _, _, body = http(f"https://www.youtube.com/@{urllib.parse.quote(handle)}",
                      headers={"Accept-Language": "en-US,en;q=0.9", "Cookie": "CONSENT=YES+1"})
    m = (re.search(rb'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"', body)
         or re.search(rb'"externalId":"(UC[\w-]{22})"', body)
         or re.search(rb'"channelId":"(UC[\w-]{22})"', body))
    if not m:
        raise RuntimeError(f"couldn't find the channel ID for YouTube handle @{handle}")
    st["channel_spec"], st["channel_id"] = spec, m.group(1).decode()
    return st["channel_id"]


def is_short(video_id: str) -> bool | None:
    """/shorts/<id> stays put for Shorts and redirects to /watch for normal videos."""
    try:
        _, final, _ = http(f"https://www.youtube.com/shorts/{video_id}", method="HEAD", timeout=10,
                           headers={"Cookie": "CONSENT=YES+1"})
        return "/shorts/" in final
    except Exception:
        return None


def check_youtube(state: dict, cfg: dict, discord: Discord):
    spec = cfg["youtube_channel"]
    if not spec:
        return "not configured"
    st = state.setdefault("youtube", {})
    channel_id = resolve_youtube_channel(spec, st)
    _, _, body = http(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}")
    root = ET.fromstring(body)

    videos = []
    for e in root.findall("a:entry", YT_NS):
        vid = e.findtext("yt:videoId", namespaces=YT_NS)
        if vid:
            videos.append({
                "id": vid,
                "title": e.findtext("a:title", default="New video", namespaces=YT_NS),
                "published": e.findtext("a:published", default="", namespaces=YT_NS),
                "author": e.findtext("a:author/a:name", default=cfg["name"], namespaces=YT_NS),
            })

    seen = st.get("seen")
    if seen is None:   # first run: remember what's already there, announce nothing
        st["seen"] = [v["id"] for v in videos]
        return f"first run: remembered {len(videos)} existing videos"

    new = [v for v in videos if v["id"] not in seen]
    posted = 0
    for v in reversed(new):    # oldest first
        seen.insert(0, v["id"])
        if v["published"] and time.time() - parse_time(v["published"]) > MAX_AGE:
            continue
        short = is_short(v["id"])
        kind = "Short" if short else "video"
        url = f"https://youtube.com/shorts/{v['id']}" if short else f"https://youtu.be/{v['id']}"
        embed = {
            "title": v["title"],
            "url": url,
            "color": COLOURS["youtube"],
            "author": {"name": f"New YouTube {kind} from {v['author']}"},
            "image": {"url": f"https://i.ytimg.com/vi/{v['id']}/hqdefault.jpg"},
        }
        if v["published"]:
            embed["timestamp"] = v["published"]
        discord.post(cfg["feed_webhook"], username="New Upload", role_id=cfg["feed_role"], embed=embed,
                     content=f"{ping(cfg['feed_role'])}New YouTube {kind}! {url}")
        posted += 1
    del seen[100:]
    return f"{posted} new" if new else "nothing new"


# --- Instagram (optional) ----------------------------------------------------

def check_instagram(state: dict, cfg: dict, discord: Discord):
    token = cfg["ig_token"]
    if not token:
        return "not configured (use IFTTT/Make with the Reels Feed webhook instead)"
    query = urllib.parse.urlencode({
        "fields": "id,caption,media_type,media_product_type,permalink,thumbnail_url,media_url,timestamp,username",
        "limit": "10",
        "access_token": token,
    })
    try:
        _, _, body = http("https://graph.instagram.com/me/media?" + query)
    except urllib.error.HTTPError as e:
        detail = json.loads(e.read() or b"{}").get("error", {})
        if detail.get("code") == 190:
            raise RuntimeError("Instagram token expired or invalid; make a new IG_ACCESS_TOKEN") from None
        raise RuntimeError(f"Instagram API returned HTTP {e.code}: {detail.get('message', '')}") from None
    posts = json.loads(body).get("data", [])
    st = state.setdefault("instagram", {})

    seen = st.get("seen")
    if seen is None:
        st["seen"] = [p["id"] for p in posts]
        return f"first run: remembered {len(posts)} existing posts"

    new = [p for p in posts if p["id"] not in seen]
    posted = 0
    for p in reversed(new):
        seen.insert(0, p["id"])
        if p.get("timestamp") and time.time() - parse_time(p["timestamp"]) > MAX_AGE:
            continue
        reel = p.get("media_product_type") == "REELS"
        kind = "Reel" if reel else "post"
        caption = (p.get("caption") or "").strip()
        image = p.get("thumbnail_url") if p.get("media_type") == "VIDEO" else p.get("media_url")
        embed = {
            "title": f"New Instagram {kind}",
            "url": p["permalink"],
            "color": COLOURS["instagram"],
            "description": caption[:300] + ("…" if len(caption) > 300 else ""),
        }
        if p.get("username"):
            embed["author"] = {"name": f"@{p['username']}"}
        if image:
            embed["image"] = {"url": image}
        if p.get("timestamp"):
            embed["timestamp"] = p["timestamp"].replace("+0000", "+00:00")
        discord.post(cfg["feed_webhook"], username="New Upload", role_id=cfg["feed_role"], embed=embed,
                     content=f"{ping(cfg['feed_role'])}New Instagram {kind}! {p['permalink']}")
        posted += 1
    del seen[100:]
    return f"{posted} new" if new else "nothing new"


# --- main --------------------------------------------------------------------

SOURCES = [("twitch", check_twitch), ("youtube", check_youtube), ("instagram", check_instagram)]


def config() -> dict:
    live = env("DISCORD_LIVE_WEBHOOK")
    return {
        "name": env("STREAMER_NAME") or env("TWITCH_LOGIN") or "I'm",
        "live_webhook": live,
        "feed_webhook": env("DISCORD_FEED_WEBHOOK") or live,
        "live_role": env("LIVE_PING_ROLE_ID"),
        "feed_role": env("FEED_PING_ROLE_ID"),
        "twitch_login": env("TWITCH_LOGIN"),
        "twitch_client_id": env("TWITCH_CLIENT_ID"),
        "twitch_client_secret": env("TWITCH_CLIENT_SECRET"),
        "youtube_channel": env("YOUTUBE_CHANNEL"),
        "ig_token": env("IG_ACCESS_TOKEN"),
    }


def run_once(cfg: dict, dry_run: bool) -> bool:
    """Returns False if some source has failed FAIL_LIMIT times in a row."""
    state = load_state()
    before = json.dumps(state, sort_keys=True)
    discord = Discord(dry_run)
    failures = state.setdefault("failures", {})
    healthy = True
    print(datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"))
    for name, check in SOURCES:
        try:
            result = check(state, cfg, discord)
            failures.pop(name, None)
            print(f"  {name}: {result}")
        except Exception as e:   # one broken source shouldn't stop the others
            failures[name] = failures.get(name, 0) + 1
            print(f"  {name}: ERROR ({failures[name]} in a row): {e}")
            if failures[name] >= FAIL_LIMIT:
                healthy = False
    if not failures:
        state.pop("failures", None)
    if dry_run:
        print("  (dry run: nothing posted, state not saved)")
    elif json.dumps(state, sort_keys=True) != before:
        save_state(state)
    return healthy


def send_test(cfg: dict):
    discord = Discord(False)
    targets = {"#going-live": cfg["live_webhook"], "#daily-reels": cfg["feed_webhook"]}
    for label, hook in targets.items():
        if not hook:
            print(f"  {label}: no webhook configured")
            continue
        discord.post(hook, username="Alert Test", content="",
                     embed={"title": "✅ Alerts are connected",
                            "description": f"Real alerts will post in {label} like this.",
                            "color": COLOURS["twitch"]})


def main():
    ap = argparse.ArgumentParser(description="Post Twitch/YouTube/Instagram alerts to Discord.")
    ap.add_argument("--dry-run", action="store_true", help="check and print; post nothing, save nothing")
    ap.add_argument("--test", action="store_true", help="post a test message to each webhook")
    ap.add_argument("--loop", type=int, metavar="SECONDS", help="keep checking every SECONDS (min 60)")
    args = ap.parse_args()

    load_env_file(ENV_FILE)
    cfg = config()
    if args.test:
        send_test(cfg)
        return
    if not args.dry_run and not cfg["live_webhook"]:
        sys.exit("DISCORD_LIVE_WEBHOOK is not set. Run setup_server.py first, or set it in the environment.")

    if args.loop:
        interval = max(60, args.loop)
        while True:
            run_once(cfg, args.dry_run)
            time.sleep(interval)
    sys.exit(0 if run_once(cfg, args.dry_run) else 1)


if __name__ == "__main__":
    main()
