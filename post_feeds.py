#!/usr/bin/env python3
"""Post new items from feeds.txt to a Telegram group (with topics), and ping the owner on big stories.

Env: TELEGRAM_BOT_TOKEN, TARGET_CHAT_ID (the group), OWNER_CHAT_ID (optional),
     LOOP_SECONDS (>0 = run forever, checking every N seconds), CROSSPOST_TOPICS (default "security"),
     DRY_RUN=1 (print only).
First run only records what's already published (no posts), so the chat isn't flooded.
"""
import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MAX_POSTS_PER_RUN = 15
KEEP_SEEN = 3000
CLUSTER_WINDOW = 3 * 3600  # seconds: how long a story stays open for matching
PROMOTE_AT = 3             # this many different sources on one story = big story
ATOM = "{http://www.w3.org/2005/Atom}"
FAIL_AFTER = int(os.environ.get("FAIL_AFTER_SECONDS", "1800"))  # report a feed after failing this long

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TARGET = os.environ.get("TARGET_CHAT_ID", "")
OWNER = os.environ.get("OWNER_CHAT_ID", "")
DRY = os.environ.get("DRY_RUN") == "1"
LOOP = int(os.environ.get("LOOP_SECONDS", "0") or 0)
CROSSPOST = {t.strip() for t in os.environ.get("CROSSPOST_TOPICS", "security").split(",") if t.strip()}

FEEDS_FILE = Path(os.environ.get("FEEDS_FILE", "feeds.txt"))
SEEN_FILE = Path(os.environ.get("SEEN_FILE", "seen.json"))
SOURCES_FILE = Path(os.environ.get("SOURCES_FILE", "sources.txt"))
TOPICS_FILE = Path(os.environ.get("TOPICS_FILE", "topics.txt"))
PRIORITY_FILE = Path(os.environ.get("PRIORITY_FILE", "priority.txt"))
BLOCK_FILE = Path(os.environ.get("BLOCK_FILE", "blocklist.txt"))

CAT_BLOCK = ("opinion", "commentary", "editorial", "op-ed", "viewpoint", "podcast", "webinar", "sponsored content")
STOP = set("the and for with that this from have has had are was were will its into about after over new says say "
           "how why what who can may not but out all more than they their you your "
           "investigates investigating investigation claims claim data breach breaches breached group threat "
           "attack attacks hack hacked hackers hacker security cyber cyberattack report reports reportedly "
           "hit hits amid launches launch update updates warns warning".split())


def fetch(url, cache):
    """Return feed bytes, or None if unchanged since last check (HTTP 304)."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; DeadNetworkFeed/1.0)"}
    c = cache.get(url, {})
    if c.get("etag"):
        headers["If-None-Match"] = c["etag"]
    if c.get("lm"):
        headers["If-Modified-Since"] = c["lm"]
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
            cache[url] = {"etag": r.headers.get("ETag", ""), "lm": r.headers.get("Last-Modified", "")}
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None
        raise


def parse(xml_bytes):
    """Return [(id, title, link, description, categories)] as the feed lists them."""
    root = ET.fromstring(xml_bytes)
    out = []
    for it in root.iter("item"):  # RSS
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        uid = (it.findtext("guid") or link).strip()
        desc = it.findtext("description") or ""
        cats = " ".join((c.text or "") for c in it.findall("category"))
        if uid and link:
            out.append((uid, title, link, desc, cats))
    for en in root.iter(ATOM + "entry"):  # Atom
        title = (en.findtext(ATOM + "title") or "").strip()
        link_el = en.find(ATOM + "link")
        link = (link_el.get("href") if link_el is not None else "") or ""
        uid = (en.findtext(ATOM + "id") or link).strip()
        desc = en.findtext(ATOM + "summary") or ""
        cats = " ".join(c.get("term", "") for c in en.findall(ATOM + "category"))
        if uid and link:
            out.append((uid, title, link, desc, cats))
    return out


def lines(path):
    return [l.strip() for l in path.read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")]


def load_topics():
    """topics.txt lines: name | thread_id | kw1, kw2. Returns {name: (thread_id, [keywords])}."""
    topics = {}
    for l in lines(TOPICS_FILE):
        name, thread, kws = [x.strip() for x in l.split("|", 2)]
        topics[name] = (thread, [k.strip().lower() for k in kws.split(",") if k.strip()])
    return topics


def load_feeds():
    """feeds.txt lines: 'topic | all|filter | url', or just a url (auto-route by keywords)."""
    feeds = []
    for l in lines(FEEDS_FILE):
        if "|" in l:
            topic, mode, url = [x.strip() for x in l.split("|", 2)]
            feeds.append((topic, mode, url))
        else:
            feeds.append(("auto", "filter", l))
    return feeds


def clean_title(title, link):
    """Google News titles end with ' - Outlet'; the outlet is shown on the Source line instead."""
    if "news.google.com" in link and " - " in title:
        return title.rsplit(" - ", 1)[0].strip()
    return title.strip()


def tokens(title):
    words = re.findall(r"[a-z0-9]+", title.lower())
    return sorted({w.rstrip("s") for w in words if len(w) > 2 and w not in STOP})


def same_story(a, b):
    inter = len(set(a) & set(b))
    return inter >= 4 and inter / min(len(a), len(b)) >= 0.7


def source_of(link, title):
    host = urllib.parse.urlparse(link).netloc.lower().removeprefix("www.")
    if "news.google.com" in host and " - " in title:  # Google News: the outlet is after the last " - "
        return title.rsplit(" - ", 1)[-1].strip().lower()
    return host


def source_line(link, title, kinds):
    """'Source: Government · cisa.gov'. Type comes from sources.txt (domain suffix or outlet name), default News Outlet."""
    host = urllib.parse.urlparse(link).netloc.lower().removeprefix("www.")
    name = source_of(link, title)
    kind = next((k for suffix, k in kinds if host.endswith(suffix) or name == suffix), "News Outlet")
    return f"Source: {kind} · {name}"


def load_kinds():
    out = []
    if SOURCES_FILE.exists():
        for l in lines(SOURCES_FILE):
            suffix, kind = [x.strip() for x in l.split("|", 1)]
            out.append((suffix.lower(), kind))
    return sorted(out, key=lambda x: -len(x[0]))  # most specific suffix first


def send(chat_id, text, thread=""):
    fields = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
              "link_preview_options": json.dumps({"is_disabled": True})}
    if thread:
        fields["message_thread_id"] = thread
    if DRY:
        print(f"[dry] -> {fields!r}")
        return
    data = urllib.parse.urlencode(fields).encode()
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    try:
        urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=30).read()
    except urllib.error.HTTPError as e:  # show Telegram's reason, keep the run alive
        print(f"telegram error {e.code} for chat {chat_id} thread {thread or '-'}: {e.read().decode(errors='replace')[:300]}")
        return
    time.sleep(1.1)  # stay under Telegram's per-group rate limit


def run_once():
    if not DRY and not (TOKEN and TARGET):
        raise SystemExit("Set TELEGRAM_BOT_TOKEN and TARGET_CHAT_ID")

    feeds = load_feeds()
    topics = load_topics()
    kinds = load_kinds()
    blocked = [b.lower() for b in lines(BLOCK_FILE)] if BLOCK_FILE.exists() else []
    priority = [k.lower() for k in lines(PRIORITY_FILE)] if PRIORITY_FILE.exists() else []
    state = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else {}
    cache = state.get("etags", {}) if LOOP else {}
    seen = state.get("ids", [])
    seen_set = set(seen)
    first_run = not state.get("seeded")
    now = time.time()
    recent = [c for c in state.get("recent", []) if now - c["ts"] < CLUSTER_WINDOW]

    def fetch_one(feed):
        try:
            data = fetch(feed[2], cache)
            return feed, (parse(data) if data else []), None
        except Exception as e:  # one bad feed shouldn't stop the rest
            return feed, [], e

    with ThreadPoolExecutor(max_workers=16) as ex:  # fetch all feeds at once, not one by one
        results = list(ex.map(fetch_one, feeds))

    fails = state.get("fails", {})
    broken = []
    new_items = []  # (title, link, topic_name, big)
    for (topic_name, mode, url), items, err in results:
        if err:
            print(f"skip {url}: {err}")
            f = fails.setdefault(url, {"since": now, "reported": False})
            if now - f["since"] >= FAIL_AFTER and not f["reported"]:
                f["reported"] = True
                broken.append(url)
            continue
        fails.pop(url, None)
        if topic_name != "auto" and topic_name not in topics:
            print(f"skip {url}: unknown topic '{topic_name}'")
            continue
        for uid, title, link, desc, cats in items:
            if uid in seen_set:
                continue
            seen_set.add(uid)
            seen.append(uid)
            c = cats.lower()
            if any(b in f"{title} {link} {c}".lower() for b in blocked) or any(w in c for w in CAT_BLOCK):
                continue  # opinion, sponsored, podcasts
            text = f"{title} {desc}".lower()
            if topic_name == "auto":
                name = next((n for n, (_, kws) in topics.items() if any(k in text for k in kws)), None)
            elif mode == "all" or any(k in text for k in topics[topic_name][1]):
                name = topic_name
            else:
                name = None
            if name:
                new_items.append((title, link, name, any(k in text for k in priority)))

    posts = []  # oldest first: ("new", title, link, topic, big) or ("big", cluster)
    if not first_run:
        for title, link, name, big in reversed(new_items):
            toks = tokens(clean_title(title, link))
            src = source_of(link, title)
            match = next((c for c in recent if same_story(toks, c["toks"])), None)
            if match:  # same story already posted: don't repeat it, but count the new source
                if src not in match["sources"]:
                    match["sources"].append(src)
                    match["links"].append(link)
                    if len(match["sources"]) >= PROMOTE_AT and not match["promoted"]:
                        match["promoted"] = True
                        posts.append(("big", match))
                continue
            recent.append({"toks": toks, "ts": now, "title": title, "sources": [src],
                           "links": [link], "promoted": False})
            posts.append(("new", title, link, name, big))
        news = [p for p in posts if p[0] == "new"]
        drop = set(map(id, news[:-MAX_POSTS_PER_RUN])) if len(news) > MAX_POSTS_PER_RUN else set()
        for p in posts:
            if id(p) in drop:
                continue
            if p[0] == "new":
                _, title, link, name, big = p
                thread = topics[name][0]
                if not thread and name not in CROSSPOST:
                    continue  # lane has no topic yet: don't dump it into General
                msg = f'<a href="{html.escape(link)}">{html.escape(clean_title(title, link))}</a>\n{html.escape(source_line(link, title, kinds))}'
                send(TARGET, msg, thread)
                if thread and (big or name in CROSSPOST):  # General gets security + priority stories
                    send(TARGET, msg)
            else:
                c = p[1]
                first = c["links"][0]
                srcs = " · ".join(f'<a href="{html.escape(l)}">{html.escape(n)}</a>' for n, l in zip(c["sources"][:5], c["links"][:5]))
                msg = f'<b>Big story · {len(c["sources"])} sources</b>\n<a href="{html.escape(first)}">{html.escape(clean_title(c["title"], first))}</a>\n{srcs}'
                send(TARGET, msg)

    if broken and OWNER:
        send(OWNER, f"{len(broken)} feed(s) have been failing for a while (wrong address or blocked):\n" + html.escape("\n".join(broken[:30])))

    out = {"seeded": True, "ids": seen[-KEEP_SEEN:], "recent": recent[-300:], "fails": fails}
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
