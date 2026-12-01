#!/usr/bin/env python3
"""Post new items from feeds.txt to a Telegram chat (your group), then DM the owner a ping.

Env: TELEGRAM_BOT_TOKEN, TARGET_CHAT_ID (the group), OWNER_CHAT_ID (optional), DRY_RUN=1 (print only).
First run only records what's already published (no posts), so the chat isn't flooded.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_POSTS_PER_RUN = 15
KEEP_SEEN = 3000
TOPICS_FILE = Path(os.environ.get("TOPICS_FILE", "topics.txt"))
PRIORITY_FILE = Path(os.environ.get("PRIORITY_FILE", "priority.txt"))
ATOM = "{http://www.w3.org/2005/Atom}"

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TARGET = os.environ.get("TARGET_CHAT_ID", "")
OWNER = os.environ.get("OWNER_CHAT_ID", "")
DRY = os.environ.get("DRY_RUN") == "1"
LOOP = int(os.environ.get("LOOP_SECONDS", "0") or 0)  # >0 = run forever, checking every N seconds
CROSSPOST_ALL = os.environ.get("CROSSPOST_ALL") == "1"  # every article also goes to General

FEEDS_FILE = Path(os.environ.get("FEEDS_FILE", "feeds.txt"))
SEEN_FILE = Path(os.environ.get("SEEN_FILE", "seen.json"))


def fetch(url, cache):
    """Return feed bytes, or None if unchanged since last check (HTTP 304)."""
    headers = {"User-Agent": "dead-network-feed/1.0"}
    c = cache.get(url, {})
    if c.get("etag"):
        headers["If-None-Match"] = c["etag"]
    if c.get("lm"):
        headers["If-Modified-Since"] = c["lm"]
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
            cache[url] = {"etag": r.headers.get("ETag", ""), "lm": r.headers.get("Last-Modified", "")}
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None
        raise


def parse(xml_bytes):
    """Return [(id, title, link)] newest-first as the feed lists them."""
    root = ET.fromstring(xml_bytes)
    out = []
    for it in root.iter("item"):  # RSS
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        uid = (it.findtext("guid") or link).strip()
        desc = it.findtext("description") or ""
        if uid and link:
            out.append((uid, title, link, desc))
    for en in root.iter(ATOM + "entry"):  # Atom
        title = (en.findtext(ATOM + "title") or "").strip()
        link_el = en.find(ATOM + "link")
        link = (link_el.get("href") if link_el is not None else "") or ""
        uid = (en.findtext(ATOM + "id") or link).strip()
        desc = en.findtext(ATOM + "summary") or ""
        if uid and link:
            out.append((uid, title, link, desc))
    return out


def lines(path):
    return [l.strip() for l in path.read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")]


def load_topics():
    """topics.txt lines: name | thread_id | kw1, kw2. Blank thread_id = post to General."""
    topics = []
    for l in lines(TOPICS_FILE):
        name, thread, kws = [x.strip() for x in l.split("|", 2)]
        topics.append((name, thread, [k.strip().lower() for k in kws.split(",") if k.strip()]))
    return topics


def send(chat_id, text, thread=""):
    fields = {"chat_id": chat_id, "text": text}
    if thread:
        fields["message_thread_id"] = thread
    if DRY:
        print(f"[dry] -> {fields!r}")
        return
    data = urllib.parse.urlencode(fields).encode()
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=30).read()
    time.sleep(1.1)  # stay under Telegram's per-group rate limit


def run_once():
    if not DRY and not (TOKEN and TARGET):
        raise SystemExit("Set TELEGRAM_BOT_TOKEN and TARGET_CHAT_ID")

    feeds = [
        l.strip()
        for l in FEEDS_FILE.read_text().splitlines()
        if l.strip() and not l.lstrip().startswith("#")
    ]
    topics = load_topics()
    priority = [k.lower() for k in lines(PRIORITY_FILE)] if PRIORITY_FILE.exists() else []
    state = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else {}
    cache = state.get("etags", {}) if LOOP else {}
    seen = state.get("ids", [])
    seen_set = set(seen)
    first_run = not state.get("seeded")

    new_items = []
    for url in feeds:
        try:
            data = fetch(url, cache)
            items = parse(data) if data else []
        except Exception as e:  # one bad feed shouldn't stop the rest
            print(f"skip {url}: {e}")
            continue
        for uid, title, link, desc in items:
            if uid not in seen_set:
                seen_set.add(uid)
                seen.append(uid)
                text = f"{title} {desc}".lower()
                topic = next((t for t in topics if any(k in text for k in t[2])), None)
                if topic:
                    big = any(k in text for k in priority)
                    new_items.append((title, link, topic[1], big))

    if not first_run:
        # newest few only, posted oldest-first
        for title, link, thread, big in reversed(new_items[:MAX_POSTS_PER_RUN]):
            send(TARGET, f"{title}\n{link}", thread)
            if (big or CROSSPOST_ALL) and thread:  # big stories also go to General
                send(TARGET, f"{title}\n{link}")
            if big:
                if OWNER:
                    send(OWNER, f"Big story posted:\n{title}\n{link}\n\nAdd your take?")

    out = {"seeded": True, "ids": seen[-KEEP_SEEN:]}
    if LOOP:
        out["etags"] = cache
    SEEN_FILE.write_text(json.dumps(out))
    print(f"first_run={first_run} new={len(new_items)}")


def main():
    if not LOOP:
        run_once()
        return
    while True:  # always-on mode: one bad cycle never stops the bot
        try:
            run_once()
        except Exception as e:
            print(f"cycle error: {e}")
        time.sleep(LOOP)


if __name__ == "__main__":
    main()
