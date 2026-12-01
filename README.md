# Dead Network Feed Bot

A Telegram bot that aggregates cybersecurity, technology, AI, and cryptocurrency news from curated RSS feeds.

Posts are organized by topic and distributed to the group, providing a shared feed for news and discussion.

## Features

- Aggregates RSS and Atom feeds.
- Organizes posts by topic.
- Filters unwanted content and duplicate stories.
- Highlights stories reported by multiple sources.
- Supports automated execution through GitHub Actions.

## Setup

1. Clone the repository.
2. Create a Telegram bot using [@BotFather](https://t.me/BotFather).
3. Add the bot to your Telegram group.
4. Configure the required environment variables:

| Variable | Description |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Bot API token |
| `TARGET_CHAT_ID` | Destination group ID |
| `OWNER_CHAT_ID` | Optional owner notification ID |

5. Configure your feed and topic lists.
6. Run the bot:

```bash
python post_feeds.py
```

## Configuration

Feeds and filtering rules are maintained in plain-text configuration files:

- `feeds.txt` — Feed sources and collection modes.
- `topics.txt` — Topic categories and Telegram thread IDs.
- `sources.txt` — Source classifications.
- `priority.txt` — Priority keywords.
- `blocklist.txt` — Excluded content.

## Requirements

- Python 3.12+
- Telegram Bot API token
- Telegram group with the bot added

