# Twitch community server setup

`setup_server.py` builds the server. The checklist below covers what only the Discord UI or the bots' dashboards can do.

## What the script sets up

**Roles, from top to bottom:** Owner > Mod > VIP > Sub > Member > Muted, then the self-assign roles Live Pings, Reels Pings and Event Pings.

| Role | What it can do |
|---|---|
| @everyone | Read and chat after passing Rules Screening. Can't post links, images or threads. |
| Member | Adds links, images, external emoji and stickers, threads, and screen sharing in voice. Onboarding gives this role. |
| Sub / VIP | Same as Member, plus access to the Subs & VIPs category. Twitch Subscriber and YouTube Member roles from the integrations, and Server Boosters, get the same access automatically. |
| Mod | Can delete messages, time out, kick, ban, manage nicknames and threads, and read the audit log. Sees the Staff category. |
| Owner | Administrator. |
| Muted | Can't send, react, speak or stream anywhere, because every category denies it. Use this role for bot mutes. For manual mutes, Discord's built-in Timeout works better. |

**Channels:**

| Category | Channels |
|---|---|
| 📌 INFO (read-only) | welcome, rules, announcements, stream-schedule |
| 🔴 LIVE | going-live (bots post here, read-only for everyone else) |
| 🎬 CLIPS & REELS | daily-reels (read-only, has a "Reels Feed" webhook), community-clips |
| 💬 COMMUNITY | general, off-topic, gaming, self-promo (6-hour slowmode), suggestions |
| ⭐ SUBS & VIPS | sub-lounge, Sub Lounge VC |
| 🔊 VOICE | Hangout, Watch Party |
| 🛡️ STAFF (private) | mod-chat, mod-log (read-only, receives AutoMod alerts), mod-updates, bot-commands |

**AutoMod rules:** block Discord invites; block links outside the clip, promo, alert and staff channels (Mods and VIPs are exempt); mention spam (more than 5 mentions gets a 10-minute timeout); suspected spam; slurs and sexual content preset. Every rule also posts an alert in #mod-log.

**Server settings:** verification level Medium, explicit content filter for all members, notifications set to mentions only, and Discord's built-in join messages posted in #welcome. After Community is on, the script also sets the rules and updates channels and turns #announcements into an Announcement channel.

**Messages:** a pinned welcome in #welcome, pinned rules in #rules, and a pinned "how to share a clip" post in #community-clips. If you change the text in the script, the next run edits these messages in place.

**Re-running is safe.** The script finds everything by name and only changes what differs. It doesn't touch roles, channels or member-specific permissions it didn't create. Exceptions: AutoMod rules are only created, never overwritten, so your edits in the UI are kept. Permission overwrites for the script's own roles are reset to what the script defines.

## Running it

1. Create the setup bot. At <https://discord.com/developers/applications>, click **New Application**, open **Bot**, then **Reset Token** and copy the token. No privileged intents are needed.
2. Invite it with Administrator. Use this link with your app's ID:
   `https://discord.com/oauth2/authorize?client_id=YOUR_APP_ID&scope=bot&permissions=8`
3. In **Server Settings > Roles**, drag the setup bot's role to the top. The script can only manage roles below its own.
4. Run it:
   ```powershell
   py -m pip install -r requirements.txt
   $env:DISCORD_BOT_TOKEN = "your-token"
   $env:DISCORD_GUILD_ID = "your-server-id"   # right-click the server icon > Copy Server ID (needs Developer Mode on)
   $env:STREAMER_NAME = "YourName"; $env:TWITCH_URL = "https://twitch.tv/you"   # optional, also YOUTUBE_URL and INSTAGRAM_URL
   py setup_server.py --dry-run
   py setup_server.py
   ```
5. Run it again after steps A and C below, so it can pick up Community and the new bot roles.
6. When you're done, kick the setup bot, or at least remove its Administrator permission, and reset its token.

## Manual checklist (Discord UI)

**A. Enable Community.** Go to **Server Settings > Enable Community** and pick **#rules** as the rules channel and **#mod-updates** as the updates channel. Then re-run the script.

**B. Set up Rules Screening and Onboarding.**
- Under **Server Settings > Safety Setup** (called Membership Screening or Rules Screening on some clients), turn on Rules Screening and paste the 8 rules from #rules.
- Under **Server Settings > Onboarding**:
  - **Default channels:** welcome, rules, announcements, going-live, general, off-topic, gaming, community-clips, suggestions, daily-reels. Discord needs at least 5 default channels where @everyone can chat; general, off-topic, gaming, community-clips and suggestions cover that.
  - **Questions:**
    - Required pre-join question: *"What brings you here?"* Every answer grants **Member**.
    - *"Which notifications do you want?"* (multi-select): Live Pings, Reels Pings, Event Pings.
    - Optional: a games or interests question that gives access to #gaming.
  - Enable Onboarding.

**C. Invite the bots and position their roles.**
- **Carl-bot** (carl.gg) handles logging and its mute command. On the invite screen, untick Administrator.
- After inviting it, open **Server Settings > Roles** and drag the `carl-bot` role **below Mod but above Muted and the Pings roles**.
- Re-run the script. It grants every bot role access to #going-live, #daily-reels, #mod-log and the Staff channels.
- MEE6 isn't needed for alerts any more: its Twitch, YouTube and Instagram alerts now need Premium. `alerts.py` does this for free (section D).

**D. Set up go-live and upload alerts (`alerts.py`).** See "Alerts" below.

**E. Set up Instagram posts.** See "Alerts" below.

**F. Configure Carl-bot.**
- In the dashboard at carl.gg, turn on **Logging** to **#mod-log** (message deletes and edits, joins and leaves, role changes).
- Set the mute role to **Muted**.
- Discord has no built-in log for deleted messages, which is why Carl-bot does this.

**G. Connect Twitch and YouTube for the Sub role.**
- Connect your accounts under **User Settings > Connections**.
- Then under **Server Settings > Integrations**, enable Twitch (needs Affiliate or Partner) and YouTube channel memberships.
- Their roles get sub-lounge access automatically the next time the script runs.

**H. Review AutoMod.**
- Under **Server Settings > AutoMod**, check the five "Setup:" rules.
- Optionally turn on **"Block words in member profile names"** and add any custom words you want blocked.

**I. Final touches.**
- Assign yourself **Owner** and your mods **Mod**.
- After the setup bot is gone, check that Owner is the top role.
- Fill in #stream-schedule and post in #announcements.

## Alerts (`alerts.py`)

`alerts.py` checks your accounts and posts through Discord webhooks, so no bot has to stay online:

| Event | Channel | Ping |
|---|---|---|
| You go live on Twitch | #going-live | @Live Pings |
| New YouTube video or Short | #daily-reels | @Reels Pings |
| New Instagram post or Reel (optional, see step 5) | #daily-reels | @Reels Pings |

Your Twitch username and YouTube channel are set in `DEFAULTS` at the top of `alerts.py`. Your Twitch, YouTube and Instagram links are set at the top of `setup_server.py`.

**First run:** the script remembers your existing YouTube and Instagram posts without announcing them. Only posts that come after that get announced.

### 1. Create the webhooks and #socials

Run the setup script once more:

```powershell
py setup_server.py
```

This does four things:
- Creates **#socials** and posts your links there.
- Adds a **Live Alerts** webhook to #going-live.
- Gives MEE6's role access to the alert channels, if MEE6 is still on the server.
- Writes the webhook URLs and ping role IDs to **`.alerts.env`**. The webhook URLs work like passwords: never share or commit this file. `.gitignore` already excludes it.

### 2. Get free Twitch API keys

1. Go to <https://dev.twitch.tv/console>, log in, and click **Register Your Application**.
2. Fill in the form:
   - **Name:** anything unique, for example `white-shoguun-alerts`.
   - **OAuth Redirect URL:** `http://localhost`
   - **Category:** Other
   - **Client type:** Confidential
3. Click **Manage**, copy the **Client ID**, then click **New Secret** and copy the secret.
4. Add both to the end of `.alerts.env`:
   ```
   TWITCH_CLIENT_ID=...
   TWITCH_CLIENT_SECRET=...
   ```

### 3. Test locally

```powershell
py alerts.py --test
```

This posts a "✅ Alerts are connected" message in #going-live and #daily-reels. Delete those messages afterwards.

```powershell
py alerts.py
```

This does one real check and creates `state.json`.

Running `py alerts.py --loop 120` keeps checking while your PC is on. For alerts that work while your PC is off, set up GitHub Actions in step 4.

### 4. Run it 24/7 for free on GitHub Actions

1. Create a **public** repository on GitHub and push this folder to it. It has to be public because private repositories only get 2,000 free Actions minutes a month, and checking every 5 minutes uses about 8,600. Your secrets stay hidden in a public repository; only the code and `state.json` (video IDs) are visible.
2. In the repository, open **Settings > Secrets and variables > Actions**.
3. Under **Secrets**, add:
   - `DISCORD_LIVE_WEBHOOK`
   - `DISCORD_FEED_WEBHOOK`
   - `TWITCH_CLIENT_ID`
   - `TWITCH_CLIENT_SECRET`
   - `IG_ACCESS_TOKEN`, only if you use step 5's API option

   Copy the values from `.alerts.env`.
4. Under **Variables**, add `LIVE_PING_ROLE_ID` and `FEED_PING_ROLE_ID`, also from `.alerts.env`.
5. Open **Actions > Stream alerts > Run workflow** to test it. After that it runs every 5 minutes on its own. GitHub may start runs a few minutes late.
6. Commit your local `state.json` first so the repository doesn't re-learn your existing videos.

Things to know about GitHub Actions:
- If a source fails 3 runs in a row, the run fails and GitHub emails you. One-off hiccups are ignored.
- GitHub pauses scheduled workflows in repositories with no activity for 60 days. If it emails you about that, click **Enable workflow**.

### 5. Instagram posts

There are two ways to get your Instagram posts into #daily-reels:

- **Easiest:** use IFTTT or Make. Set "New post by you on Instagram" as the trigger, and a Webhook POST to `DISCORD_FEED_WEBHOOK` as the action, with body `{"content": "New Reel! {{Url}}"}`. Instagram triggers need a Business or Creator account.
- **Built in:** set `IG_ACCESS_TOKEN` to an Instagram API token. This needs a Business or Creator account and the "Instagram API with Instagram Login" set up at <https://developers.facebook.com>. These tokens expire after 60 days, and the run fails with "token expired" when it's time to make a new one.
