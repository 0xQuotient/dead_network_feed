# Dead Network Feed Bot

A Telegram bot that watches RSS and Atom feeds for cybersecurity, crypto, AI, and tech news, and posts each story to a Telegram group as it breaks. One Python file, standard library only, no dependencies.

## How it runs

- **Primary:** an always-on copy on a small cloud VM. It checks every feed every 30 seconds (`LOOP_SECONDS=30`, the minimum) and only makes outbound connections. It reads no messages from the group.
- **Backup:** a GitHub Actions workflow (`.github/workflows/feed.yml`) that an outside scheduler starts every 5 minutes, because GitHub's own timer rarely fires for this repo. Its first step checks whether the VM has checked in during the last 15 minutes. If it has, the run ends in seconds. If not, the backup posts, skipping what the VM already covered, and the VM does the same for the backup when it returns.
- **Check-in:** each copy leaves the time of its last check as a `/status` command description on the bot, scoped to the owner's private chat. This is how the two copies know about each other, so `OWNER_CHAT_ID` is needed for the backup to work.
- **Memory:** a `seen.json` file records what has been handled. On the VM it lives on disk. In the backup it is kept in GitHub's cache between runs.

## What gets posted

Each new item passes these steps in order:

1. **Fresh:** published within the last 12 hours (`MAX_AGE_HOURS`).
2. **New:** not already handled, including the same headline from the same outlet via another feed.
3. **Seeded:** the first time a feed works, its items are recorded, not posted.
4. **Not noise:** opinion, sponsored content, deals, reviews, podcasts, roundups, and blocked outlets are dropped (`blocklist.txt`).
5. **Topic:** the first topic in `topics.txt` that accepts it. Topics learn the wording of their dedicated feeds, with keywords as backup.
6. **First report only:** later reports of the same story are edited into the original post under "Also reported by", so they send no new notification.
7. **Matters:** an incident headline (`events.txt`) from a listed source posts right away. From an unlisted source it waits for 2 outlets. Anything else waits for 3.

Each post is minimal: title, short summary, domain, source type, and link. The source type (Government, Wire, Trade Press, and so on) describes the kind of source and never rates it. Big stories listed in `priority.txt` are also posted to General and pinged to the owner.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather).
2. Add the bot to your Telegram group. It needs no admin rights to post, so give it none.
3. Set the environment variables:

| Variable | Description |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Bot API token |
| `TARGET_CHAT_ID` | Destination group ID |
| `OWNER_CHAT_ID` | Your private chat ID. Receives broken-feed reports and holds the check-in used by the backup |
| `LOOP_SECONDS` | Run forever, checking every N seconds (minimum 30). Leave unset to run once |
| `CROSSPOST_TOPICS` | Topics that also post to General (default `security,crypto,ai,frontier`) |
| `CONFIRM_BIG` | Outlets that must carry a crypto, AI, or frontier story before it posts (default 4). Security stories need only one good report |
| `MAX_AGE_HOURS` | Ignore items older than this (default 12) |
| `DRY_RUN=1` | Print instead of posting |
| `DEBUG=1` | Explain why each item was or was not posted |

4. Edit the configuration files (below).
5. Run once to test, then keep it running:

```bash
DRY_RUN=1 python3 post_feeds.py        # test without posting
LOOP_SECONDS=30 python3 post_feeds.py  # always-on
```

The first run records each feed's current items without posting them, so the group is not flooded.

### Always-on copy

Run the script as a service on any small always-on machine so it restarts if it crashes, with the environment variables above and `LOOP_SECONDS=30`.

### Backup copy

1. Add `TELEGRAM_BOT_TOKEN`, `TARGET_CHAT_ID`, and `OWNER_CHAT_ID` as repository secrets.
2. Have an outside scheduler start the `feed` workflow every 5 minutes through GitHub's API, using a fine-grained token limited to this repository with Actions read and write.

## Configuration

Everything is a plain-text file with the format explained at the top of each file:

- `feeds.txt`: feed sources and whether each is a dedicated (`all`) or mixed (`filter`) source.
- `topics.txt`: topic names, optional Telegram thread IDs, and keywords. A topic with no thread ID only posts if it is listed in `CROSSPOST_TOPICS`, in which case it posts to General. Security is the primary focus. Crypto, AI, and frontier tech (quantum, neurotech, robotics) post only when `CONFIRM_BIG` outlets (default 4) carry the story, so only industry-shaking news gets through. The broad `tech` topic is held until it has its own thread.
- `sources.txt`: the kind of source for each domain.
- `events.txt`: headline words that mean something just happened.
- `priority.txt`: keywords for big stories.
- `blocklist.txt`: content and outlets to drop.
- `drama.txt`: phrases that drop corporate drama and market chatter from crypto, AI, and frontier-tech stories only. Security stories are never filtered by it.

## Security

- The bot token never appears in logs.
- Headlines are escaped before posting, and feed responses are limited in size and time.
- Feeds are fetched over HTTPS, and redirects down to plain HTTP are refused.
- The workflow has read-only access to the repository, and its actions are pinned to exact commits.
- Never commit tokens. They belong in environment variables or repository secrets.

## Requirements

- Python 3.12+
- A Telegram bot token
- A Telegram group with the bot added
