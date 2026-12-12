#!/usr/bin/env python3
"""Dead Network feed bot: posts new articles from feeds.txt to a Telegram group with topics.

The filter, in the order run_once() applies it:
  1. fresh   published within MAX_AGE_HOURS (default 12); older items never post
  2. new     not handled before (same id, or same outlet + same headline via another feed)
  3. seeded  the first time a feed works, its items are recorded, not posted
  4. noise   blocklist.txt: opinion, sponsored, deals, reviews, podcasts, roundups, blocked outlets
  5. lane    the first topic in topics.txt that accepts it. A topic accepts items from its own "all"
             feeds, or items whose wording matches what those feeds publish (a small Naive Bayes
             model retrained every run), with the topic's keywords as backup. A keyword in the
             headline of a general news feed is enough unless the wording leans clearly elsewhere
  6. story   only the first report of a story posts. Later reports from other outlets are added
             to that post (edited in, so no new notification) under a tap-to-open "Also reported by".
             A story not yet posted moves to an earlier topic when that topic's outlets report it
  7. matters a story posts the moment it qualifies, oldest first (no queue, no cap):
             - an incident headline (events.txt) from an established source: right away
             - an incident headline from an unlisted source: once CONFIRM_EVENT outlets have it
             - anything else (analysis, research, business news): once CONFIRM_OTHER outlets have it

Env: TELEGRAM_BOT_TOKEN, TARGET_CHAT_ID (the group), OWNER_CHAT_ID (optional: broken-feed reports),
     LOOP_SECONDS (>0 = run forever, checking every N seconds), CROSSPOST_TOPICS (default "security"),
     MAX_AGE_HOURS (default 12),
     DRY_RUN=1 (print instead of posting), DEBUG=1 (explain each decision),
     FALLBACK=1 (backup copy: does nothing while the always-on bot checks in; after 15 quiet minutes
                 it takes over, and its first run records the feeds without posting).
"""
import hashlib
import html
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

MAX_AGE = float(os.environ.get("MAX_AGE_HOURS", "12")) * 3600
STORY_HOURS = 24
WIDE_AT = {"security": 5}            # outlets before a post gets the 🔥 line (other topics: 8)
WIDE_DEFAULT = 8
MAX_ALSO = 6                         # other outlets listed under a post
SAME_TITLE, SAME_TEXT = 0.40, 0.33   # similarity (rare words weigh more) that means "same story"
NAME_DF = int(os.environ.get("NAME_DF", "8"))  # a word in at most this many articles a week is a name
# Places are capitalized like names but shared by unrelated incidents ("Canada sanctions" vs "Canada breach").
PLACES = set("""america american usa uk britain british england english europe european eu canada canadian
mexico russia russian ukraine ukrainian china chinese japan japanese korea korean north south india indian
israel israeli iran iranian germany german france french italy italian spain spanish netherland dutch
australia australian brazil brazilian taiwan taiwanese singapore africa african asia asian gaza turkey
turkish poland polish sweden swedish swiss switzerland greece greek romania romanian ireland irish scotland
scottish belgium nigeria ghana kenya egypt saudi arabia uae dubai qatar pakistan vietnam indonesia
philippine thailand malaysia hong kong zealand california texas washington york london paris berlin tokyo
beijing moscow kyiv brussels""".split())
TITLE_MIN = float(os.environ.get("TITLE_MIN", "-1.0"))
LANE_STRONG, LANE_WEAK = 3.0, 1.0    # model score: strong passes alone, weak also needs a keyword
MIN_TRAIN = 50                       # items a topic's "all" feeds must supply before its model is used
SEEN_DAYS_UNDATED = 30          # undated items are remembered this many days
SLOW_HOSTS = {"news.google.com": 120}  # fetched one at a time, and at most every N seconds
FAIL_AFTER = int(os.environ.get("FAIL_AFTER_SECONDS", "1800"))  # report a feed after failing this long
UA = "Mozilla/5.0 (compatible; DeadNetworkFeed/1.0)"

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TARGET = os.environ.get("TARGET_CHAT_ID", "").strip()
OWNER = os.environ.get("OWNER_CHAT_ID", "").strip()
MAX_BYTES, MAX_SECONDS = 5_000_000, 60  # per response: a broken or hostile site can't exhaust memory or hang
MAX_ITEMS = 500     # per feed; a feed listing its whole history keeps its newest (OpenAI's lists 1,400+)
FETCH_LIMIT = 300   # seconds a check waits for one site; a site still busy is skipped until it answers


def safe(e):
    """An error message fit for public logs: the bot token never appears in it."""
    return str(e).replace(TOKEN, "<token>") if TOKEN else str(e)
DRY = os.environ.get("DRY_RUN") == "1"
LOOP = int(os.environ.get("LOOP_SECONDS", "0") or 0)
if LOOP:
    LOOP = max(LOOP, 30)  # never faster: at 30 s the bot sends ~20 GiB a month, a tenth of the free 200 GiB
DEBUG = os.environ.get("DEBUG") == "1"  # print why each new item was or wasn't posted
FALLBACK = os.environ.get("FALLBACK") == "1"  # GitHub backup: only runs when the always-on bot is quiet
HEARTBEAT_EVERY, HEARTBEAT_STALE = 60, 900   # always-on bot checks in every minute; quiet 15 min = down
BACKUP_LANG = "eo"  # the backup's own check-in lives in a separate command list (unused language: Esperanto)
LAST_STAMP = 0
CROSSPOST = {t.strip() for t in os.environ.get("CROSSPOST_TOPICS", "security").split(",") if t.strip()}

FEEDS_FILE = Path(os.environ.get("FEEDS_FILE", "feeds.txt"))
SEEN_FILE = Path(os.environ.get("SEEN_FILE", "seen.json"))
SOURCES_FILE = Path(os.environ.get("SOURCES_FILE", "sources.txt"))
TOPICS_FILE = Path(os.environ.get("TOPICS_FILE", "topics.txt"))
PRIORITY_FILE = Path(os.environ.get("PRIORITY_FILE", "priority.txt"))
BLOCK_FILE = Path(os.environ.get("BLOCK_FILE", "blocklist.txt"))
EVENTS_FILE = Path(os.environ.get("EVENTS_FILE", "events.txt"))
CONFIRM_EVENT = int(os.environ.get("CONFIRM_EVENT", "2"))  # outlets needed: incident, unlisted source
CONFIRM_OTHER = int(os.environ.get("CONFIRM_OTHER", "3"))  # outlets needed: not an incident
ALLOWLIST = os.environ.get("ALLOWLIST", "1") != "0"  # link firewall: only sites in sources.txt can post (0 = off)

ATOM = "{http://www.w3.org/2005/Atom}"
DC = "{http://purl.org/dc/elements/1.1/}"
CAT_BLOCK = ("opinion", "commentary", "editorial", "op-ed", "viewpoint", "podcast", "webinar", "sponsored content")
STOP = set("""a an the and or but if then so of in on at to for from by with about into over after before under
between against during without within via as is are was were be been being has have had do does did will would can
could should may might must not no it its this that these those there their they them he she his her we our you your
i me my who what when where why how which than more most less new says said say report reports up out off just now
also amid us here""".split())

CACHE = {}     # url -> last fetch result; only lives as long as the process (matters in loop mode)
MIGRATED = {}  # old chat id -> new id, when Telegram says a group was upgraded to a supergroup


# ---------- reading feeds ----------

def parse_time(s):
    s = (s or "").strip()
    if not s:
        return None
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def parse(xml_bytes, google=False):
    """Items as dicts: uid, title, link, desc, cats, ts (publish time or None), site (publisher URL).
    Everything a feed says is checked here, once, so the rest of the bot can rely on it."""
    root = ET.fromstring(xml_bytes)
    out = []
    for it in root.iter("item"):  # RSS
        src = it.find("source")   # Google News: <source url="https://www.reuters.com">Reuters</source>
        out.append({"uid": (it.findtext("guid") or it.findtext("link") or "").strip(),
                    "title": (it.findtext("title") or "").strip(), "link": (it.findtext("link") or "").strip(),
                    "desc": it.findtext("description") or "",
                    "cats": " ".join(c.text or "" for c in it.findall("category")),
                    "ts": parse_time(it.findtext("pubDate") or it.findtext(DC + "date")),
                    # only Google News names the publisher; from any other feed, a <source> could put
                    # cisa.gov on top of a link to anywhere
                    "site": src.get("url", "") if src is not None and google else ""})
    for en in root.iter(ATOM + "entry"):  # Atom
        links = en.findall(ATOM + "link")
        link = next((l.get("href", "") for l in links if l.get("rel", "alternate") == "alternate"),
                    links[0].get("href", "") if links else "")
        out.append({"uid": (en.findtext(ATOM + "id") or link).strip(),
                    "title": (en.findtext(ATOM + "title") or "").strip(), "link": link,
                    "desc": en.findtext(ATOM + "summary") or en.findtext(ATOM + "content") or "",
                    "cats": " ".join(c.get("term", "") for c in en.findall(ATOM + "category")),
                    "ts": parse_time(en.findtext(ATOM + "published") or en.findtext(ATOM + "updated")),
                    "site": ""})
    soon, keep = time.time() + 86400, []
    for i in out:
        # A web link with a readable host (one bad link used to stop every check), at most 2,000 characters;
        # a title at most 1,000; a date over a day ahead counts as none (it would be remembered forever).
        if not (i["uid"] and i["link"].lower().startswith(("https://", "http://")) and len(i["link"]) <= 2000
                and host(i["link"]) and domain_of(i)):
            continue
        i["title"] = i["title"][:1000]
        if i["ts"] and i["ts"] > soon:
            i["ts"] = None
        keep.append(i)
    if len(keep) > MAX_ITEMS:  # a huge feed: an archive, or a flood that would slow every check
        keep = sorted(keep, key=lambda i: i["ts"] or 0, reverse=True)[:MAX_ITEMS]
    return keep


class HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but never from an https address down to plain http (readable and changeable
    by anyone on the network path)."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.full_url.startswith("https://") and not newurl.startswith("https://"):
            raise urllib.error.HTTPError(newurl, code, "redirect from https to plain http refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(HttpsOnlyRedirects)


def http(req, timeout=30):
    """Body and headers of a request, with the connection always closed (left open, Python 3.14 prints
    warnings at exit). An HTTP error keeps its body readable as e.body."""
    try:
        with OPENER.open(req, timeout=timeout) as r:
            body, start = b"", time.time()
            while chunk := r.read(65536):
                body += chunk
                if len(body) > MAX_BYTES or time.time() - start > MAX_SECONDS:
                    raise ValueError(f"response over {MAX_BYTES // 1_000_000} MB or {MAX_SECONDS} s; skipped")
            return body, r.headers
    except urllib.error.HTTPError as e:
        e.body = e.read(MAX_BYTES)
        e.close()
        raise


def fetch(url):
    """A feed's items. Reuses the last result if the feed is unchanged (HTTP 304) or was checked
    too recently (SLOW_HOSTS); both only happen in loop mode, where CACHE survives between checks."""
    c = CACHE.get(url, {})
    if "items" in c and time.time() - c["at"] < SLOW_HOSTS.get(urllib.parse.urlparse(url).netloc, 0):
        return c["items"]
    headers = {"User-Agent": UA}
    if c.get("etag"):
        headers["If-None-Match"] = c["etag"]
    if c.get("lm"):
        headers["If-Modified-Since"] = c["lm"]
    try:
        body, h = http(urllib.request.Request(url, headers=headers), timeout=20)
        items = parse(body, urllib.parse.urlparse(url).hostname == "news.google.com")
        CACHE[url] = {"etag": h.get("ETag", ""), "lm": h.get("Last-Modified", ""), "items": items, "at": time.time()}
        return items
    except urllib.error.HTTPError as e:
        if e.code == 304 and "items" in c:
            c["at"] = time.time()
            return c["items"]
        raise


BUSY = {}  # site -> the thread fetching it; a stuck site is skipped until that thread ends


def fetch_all(feeds):
    """Different sites in parallel; feeds on the same site one after another (Google rate-limits).
    A site still busy after FETCH_LIMIT counts as failing and is skipped until that fetch ends, so a
    stalled or trickling site can't hold up the other sites, the check, or the next check."""
    groups = defaultdict(list)
    for f in feeds:
        groups[urllib.parse.urlparse(f[2]).netloc].append(f)
    done, started = {}, []

    def run_group(site, fs):
        out = []
        for k, f in enumerate(fs):
            if k and urllib.parse.urlparse(f[2]).netloc in SLOW_HOSTS:
                time.sleep(1.5)
            try:
                out.append((f, fetch(f[2]), None))
            except Exception as e:  # one bad feed shouldn't stop the rest
                out.append((f, [], e))
        done[site] = out

    for site, fs in groups.items():
        if not (site in BUSY and BUSY[site].is_alive()):
            BUSY[site] = threading.Thread(target=run_group, args=(site, fs), daemon=True)
            BUSY[site].start()
            started.append(BUSY[site])
    end = time.monotonic() + FETCH_LIMIT
    for t in started:
        t.join(max(0, end - time.monotonic()))
    late = TimeoutError(f"no answer within {FETCH_LIMIT} s; skipped until it answers")
    return [r for site, fs in groups.items() for r in done.get(site) or [(f, [], late) for f in fs]]


# ---------- config files ----------

def lines(path):
    return [l.strip() for l in path.read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")]


def keyword_re(words):
    """'hack*' matches hack, hacker, hacked; a word without * matches only itself ('sec' is not 'second')."""
    parts = [re.escape(w[:-1]) if w.endswith("*") else re.escape(w) + r"\b" for w in words if w.strip("*")]
    return re.compile(r"\b(?:" + "|".join(parts) + ")") if parts else None


def load_topics():
    """topics.txt lines: name | thread_id | kw1, kw2. Returns {name: (thread_id, keyword regex)}, in file order."""
    topics = {}
    for l in lines(TOPICS_FILE):
        name, thread, kws = [x.strip() for x in l.split("|", 2)]
        topics[name] = (thread, keyword_re([k.strip().lower() for k in kws.split(",") if k.strip()]))
    return topics


def load_feeds():
    """feeds.txt lines: 'topic | all|filter | url', or just a url (auto-route)."""
    feeds = []
    for l in lines(FEEDS_FILE):
        if "|" in l:
            topic, mode, url = [x.strip() for x in l.split("|", 2)]
            feeds.append((topic, mode, url))
        else:
            feeds.append(("auto", "filter", l))
    return feeds


def load_kinds():
    out = []
    if SOURCES_FILE.exists():
        for l in lines(SOURCES_FILE):
            suffix, kind = [x.strip() for x in l.split("|", 1)]
            out.append((suffix.lower(), kind))
    return sorted(out, key=lambda x: -len(x[0]))  # most specific suffix first


# ---------- text ----------

def clean(s):
    # Same result as before, but fast on hostile text: the old version rescanned the rest of the text from
    # every "<" after the last ">" and from every "The post " (a 200 KB summary took 15+ seconds).
    s = s or ""
    k = s.rfind(">") + 1  # a "<" after the last ">" can't start a tag
    s = html.unescape(re.sub(r"<[^>]+>", " ", s[:k]) + s[k:])
    return re.sub(r"\s+", " ", "\n".join(map(boilerplate, s.split("\n")))).strip()


def boilerplate(line):
    """WordPress's 'The post X appeared first on Y' and the rest of its line, removed."""
    i = line.find("The post ")
    return line[:i] + " " if i != -1 and line.find(" appeared first on ", i + 9) != -1 else line


def tokens(text):
    out = set()
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if len(w) > 1 and w not in STOP:
            out.add(w)
    return out


def headline(item):
    """Google News titles end with ' - Outlet'; the outlet goes on the Source line instead."""
    t = clean(item["title"])
    return t.rsplit(" - ", 1)[0].strip() if "news.google.com" in item["link"] and " - " in t else t


def host(url):
    """The site a URL really goes to, without www.: 'reuters.com@evil.example' goes to evil.example.
    Look-alike letters (Cyrillic е in rеuters.com) show as xn--. "" if Python can't read it."""
    try:
        return (urllib.parse.urlparse(url).hostname or "").rstrip(".").encode("idna").decode().removeprefix("www.")
    except (ValueError, UnicodeError):
        return ""


def domain_of(item):
    """The publisher's domain, e.g. 'reuters.com' (Google News items carry it in <source url>)."""
    return host(item["site"] or item["link"])


def in_domain(domain, suffix):
    """A sources.txt entry covers its own site and subdomains: 'notreuters.com' is not 'reuters.com'."""
    s = suffix.lstrip(".")
    return domain == s or domain.endswith("." + s)


def outlet_key(domain):
    """One key per publisher: 'blog.talosintelligence.com' -> 'talosintelligence', 'bbc.co.uk' -> 'bbc'."""
    p = domain.split(".")
    if len(p) >= 3 and p[-2] in ("co", "com", "org", "net", "gov", "ac") and len(p[-1]) == 2:
        return p[-3]
    return p[-2] if len(p) >= 2 else domain


def source_kind(domain, kinds):
    """Government, Wire, Trade Press... from sources.txt (domain suffix), default News Outlet."""
    return next((k for suffix, k in kinds if in_domain(domain, suffix)), "News Outlet")


UNLISTED = set()  # unlisted sites already named in the log (each once per run)


def allowed(domain, kinds):
    """The link firewall: a story's link must go to a site listed in sources.txt (or a subdomain of one).
    Anything else is dropped before it can post, however many feeds repeat it."""
    if any(in_domain(domain, suffix) for suffix, _ in kinds):
        return True
    if domain not in UNLISTED:
        UNLISTED.add(domain)
        print(f"not in sources.txt, skipped: {domain}")
    return False


LANE_ICON = {"security": "🛡", "crypto": "🪙", "ai": "🤖", "tech": "💻"}


def summarize(desc, headline, limit=220):
    """First sentence or two of the feed's own summary, or "" if it has none worth showing."""
    t = re.sub(r"\s*(\[\.\.\.\]|\[…\]|Read more.*|Continue reading.*)$", "", clean(desc)).strip()
    if len(t) < 40 or t.lower().startswith(headline.lower()[:40]):
        return ""  # missing, or just the headline again (Google News)
    if len(t) <= limit:
        return t
    cut = t[:limit]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    return cut[:end + 1] if end > 80 else cut.rsplit(" ", 1)[0] + "…"


def message(st, kinds):
    """Every post has the same shape:
        🛡 <b>Headline</b>
        Short summary (when the feed gives one)
        🌐 bleepingcomputer.com
        🏷 Trade Press
        🔗 Read article
        ▸ Also reported by 3   (collapsed; tap to see each outlet's headline)
    A story covered by many outlets gets one line on top: 🔥 Covered by N outlets."""
    dom, link = st["lead"]
    wide = len(st["outlets"]) >= WIDE_AT.get(st["lane"], WIDE_DEFAULT)
    lines = [f"🔥 <b>Covered by {len(st['outlets'])} outlets</b>"] if wide else []
    lines.append(f"{LANE_ICON.get(st['lane'], '📌')} <b>{html.escape(st['title'][:300])}</b>")
    if st.get("summary"):
        lines.append(html.escape(st["summary"]))
    lines += [f"🌐 {html.escape(dom)}", f"🏷 {html.escape(source_kind(dom, kinds))}",
              f'🔗 <a href="{html.escape(link)}">Read article</a>']
    text = "\n".join(lines)
    rows = [f'<a href="{html.escape(l)}">{html.escape(d)}</a>: {html.escape(h[:100])}' for d, l, h in st["also"]
            if len(l) < 500]
    while rows and len(text) + sum(len(r) + 1 for r in rows) > 3900:  # Telegram's limit is 4096
        rows.pop()
    if rows:
        text += f"\n<blockquote expandable>Also reported by {len(st['outlets']) - 1}:\n" + "\n".join(rows) + "</blockquote>"
    return text


def train(pos, neg):
    """Naive Bayes on word presence: how much more typical is each word of `pos` than of `neg`?"""
    cp, cn = Counter(), Counter()
    for d in pos:
        cp.update(d)
    for d in neg:
        cn.update(d)
    P, N = len(pos), len(neg)

    def score(doc):
        ws = [math.log((cp[w] + 1) / (P + 2)) - math.log((cn[w] + 1) / (N + 2)) for w in doc]
        return sum(ws) / math.sqrt(len(ws)) if ws else 0.0
    return score


# ---------- telegram ----------

def api(method, fields):
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}",
                                 data=urllib.parse.urlencode(fields).encode())
    return json.loads(http(req)[0])["result"]


def owner_scope():
    return json.dumps({"type": "chat", "chat_id": int(OWNER)})


def stamp(now, backup):
    """Each copy leaves the time of its last check on the bot itself, as a /status command in the
    owner's DM (the backup's under BACKUP_LANG, so the owner never sees it). The other copy reads it:
    the backup to know whether to stay quiet, either copy to know what the other already posted."""
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now))
    who = "Backup (GitHub) ran" if backup else "Feed bot running, last check"
    api("setMyCommands", {"scope": owner_scope(), "language_code": BACKUP_LANG if backup else "",
                          "commands": json.dumps([{"command": "status", "description": f"{who} {when} [{int(now)}]"}])})


def read_stamp(backup):
    """When the always-on bot (or, with backup=True, the GitHub backup) last checked (0 = never/unknown)."""
    try:
        cmds = api("getMyCommands", {"scope": owner_scope(), "language_code": BACKUP_LANG if backup else ""})
    except Exception as e:
        print(f"check-in read failed ({safe(e)})")
        return 0
    m = next((re.search(r"\[(\d+)\]", c["description"]) for c in cmds if c["command"] == "status"), None)
    return int(m.group(1)) if m else 0


def send(chat_id, text, thread=""):
    chat_id = MIGRATED.get(str(chat_id), chat_id)
    fields = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
              "link_preview_options": json.dumps({"is_disabled": True})}  # no cards: every post looks the same
    if thread:
        fields["message_thread_id"] = thread
    where = f"topic {thread}" if thread else ("owner" if OWNER and str(chat_id) == str(OWNER) else "General")
    plain = re.sub(r"<[^>]+>", "", text).split("\n")
    first_line = plain[1] if plain[0].startswith("🔥") and len(plain) > 1 else plain[0]
    if DRY:
        print(f"[dry] {where}: {html.unescape(text)}\n")
        return [chat_id, 0]
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    for _ in range(3):
        try:
            r = json.loads(http(urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode()))[0])
            print(f"posted to {where}: {html.unescape(first_line)[:100]}")
            time.sleep(1.1)  # stay under Telegram's per-group rate limit
            return [fields["chat_id"], r["result"]["message_id"]]
        except urllib.error.HTTPError as e:
            body = e.body.decode(errors="replace")
            try:
                params = json.loads(body).get("parameters", {})
            except ValueError:
                params = {}
            if params.get("migrate_to_chat_id"):  # group was upgraded: follow it (update the secret too)
                MIGRATED[str(chat_id)] = fields["chat_id"] = chat_id = params["migrate_to_chat_id"]
                print("group moved to a new chat id; set TARGET_CHAT_ID to it (Telegram's migrate_to_chat_id)")
                continue
            if e.code == 429:  # too many messages: wait as long as Telegram asks
                time.sleep(int(params.get("retry_after", 5)) + 1)
                continue
            print(f"telegram error {e.code} posting to {where}: {params or body[:200]}")
            return None
    return None


def edit(chat_id, message_id, text):
    """Update a post in place (Telegram doesn't notify anyone for edits)."""
    if DRY:
        print(f"[dry edit] {message_id}: {html.unescape(text)}\n")
        return
    fields = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML",
              "link_preview_options": json.dumps({"is_disabled": True})}
    try:
        http(urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/editMessageText",
                                    data=urllib.parse.urlencode(fields).encode()))
        time.sleep(1.1)
    except urllib.error.HTTPError as e:
        body = e.body.decode(errors="replace")
        if "not modified" not in body:
            print(f"telegram edit error {e.code}: {body[:200]}")


def dbg(what, item=None, extra=""):
    if DEBUG:
        print(f"{what} | {item['dom'][:22]:22} | {item['head'][:90]} {extra}" if item else what)


# ---------- one check of every feed ----------

def run_once():
    if not DRY and not (TOKEN and TARGET):
        raise SystemExit("Set TELEGRAM_BOT_TOKEN and TARGET_CHAT_ID")
    global LAST_STAMP
    now = time.time()
    try:
        state = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else {}
    except ValueError:  # damaged (e.g. power lost mid-save in an old version): keep it aside, start fresh
        SEEN_FILE.replace(SEEN_FILE.with_suffix(".damaged"))
        print("memory file was damaged; set aside, starting fresh (first check records without posting)")
        state = {}
    other = 0  # when the other copy last checked, if it may have posted things this copy never saw
    if OWNER and not DRY:
        if FALLBACK:
            other = read_stamp(backup=False)
            if now - other < HEARTBEAT_STALE:
                print("always-on bot is running: backup has nothing to do")
                return False
        elif now - state.get("at", 0) > HEARTBEAT_STALE:  # away long enough for the backup to step in
            other = read_stamp(backup=True)
    # If the other copy checked after this one last did, it already posted everything published up to
    # that check: this run records those quietly and posts only what came out after.
    cut = other if other > state.get("at", 0) else 0
    if cut:
        print(f"the other copy ran until {time.strftime('%H:%M UTC', time.gmtime(cut))}: "
              "recording what it covered, posting only what's newer")
    feeds, topics, kinds = load_feeds(), load_topics(), load_kinds()
    blocked = [b.lower() for b in lines(BLOCK_FILE)] if BLOCK_FILE.exists() else []
    is_domain = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$").match
    block_domains = [b for b in blocked if is_domain(b)]
    blocked = [b for b in blocked if not is_domain(b)]
    priority = [k.lower() for k in lines(PRIORITY_FILE)] if PRIORITY_FILE.exists() else []
    events = keyword_re([w.strip().lower() for l in lines(EVENTS_FILE) for w in l.split(",") if w.strip()]
                        ) if EVENTS_FILE.exists() else None
    seen = {k: v for k, v in state.get("seen", {}).items() if v > now}
    seeded = set(state.get("feeds", []))
    stories = [s for s in state.get("stories", []) if "id" in s and now - s["ts"] < STORY_HOURS * 3600]
    fails = state.get("fails", {})

    results = fetch_all(feeds)
    broken, rows, new_feeds = [], [], set()  # rows: (feed, item) for every item fetched
    for feed, items, err in results:
        url = feed[2]
        if err:
            print(f"skip {url}: {err}")
            f = fails.setdefault(url, {"since": now, "reported": False})
            if now - f["since"] >= FAIL_AFTER and not f["reported"]:
                f["reported"] = True
                broken.append(url)
            continue
        fails.pop(url, None)
        if url not in seeded:
            new_feeds.add(url)
        if ALLOWLIST:
            items = [i for i in items if allowed(domain_of(i), kinds)]
        # One feed is one witness: its items count as its main outlet whatever sites they link to, so a
        # hostile feed can't list five outlets to fake confirmation. Google News items name their own.
        own = Counter(outlet_key(domain_of(i)) for i in items if not i["site"]).most_common(1)
        for i in items:
            i["head"] = headline(i)
            i["dom"] = domain_of(i)
            i["okey"] = own[0][0] if own and not i["site"] else outlet_key(i["dom"])
            desc = "" if "news.google.com" in i["link"] else " ".join(clean(i["desc"]).split()[:40])
            head_words = tokens(i["head"])
            i["words"] = head_words | tokens(desc)  # for the topic models
            # For story matching, words are cut to 5 letters so canada/canadian and cyber/cyberattack match.
            i["hw"] = head_words
            i["tt"] = {w[:5] for w in head_words}
            i["xt"] = {w[:5] for w in i["words"]}
            i["text"] = f"{i['head']} {desc}".lower()
            i["summary"] = summarize(i["desc"], i["head"])
            rows.append((feed, i))

    def incident(head):  # the headline says something just happened (events.txt)
        return bool(events and events.search(head.lower()))

    # Word rarity (last 7 days of everything fetched) and one relevance model per topic (last 30 days).
    week = [i for _, i in rows if i["ts"] is None or now - i["ts"] < 7 * 86400]
    df = Counter(w for i in week for w in i["xt"])
    # Names, for story matching: whole headline words that are rare this week, never seen in lowercase
    # in any headline or summary ("emails" is, "DoorDash" isn't), and not incident or topic words.
    head_df = Counter(w for i in week for w in i["hw"])
    incident_df = Counter(w for i in week if incident(i["head"]) for w in i["hw"])
    def prose(text):  # without links and domains, where names appear in lowercase (doordash.com)
        return " ".join(x for x in text.split() if "/" not in x and "." not in x.strip(".,;:!?\"'()"))
    lower = {t for i in week for text in (i["head"], prose(clean(i["desc"])))
             for w in re.findall(r"[A-Za-z][A-Za-z0-9]*", text)[1:] if w[0].islower() for t in tokens(w)}
    vocab = [r for r in [events] + [kw for _, kw in topics.values()] if r]

    def names(i):
        # Rare, or in the news mostly for an incident: 80%+ of its headlines are incidents (DoorDash, Roche
        # on their breach days), unlike everyday names (Microsoft, Google: under 30%).
        return {w for w in i["hw"] if len(w) > 2 and not w.isdigit() and w not in lower and w not in PLACES
                and (head_df[w] <= NAME_DF or incident_df[w] >= 0.8 * head_df[w])
                and not any(r.search(w) for r in vocab)}
    weight = {}

    def w2(w):  # squared rarity weight; rare words (names, CVE numbers) count far more than common ones
        if w not in weight:
            weight[w] = (math.log((len(week) + 1) / (df.get(w, 0) + 1)) + 1) ** 2
        return weight[w]

    month = [(f, i) for f, i in rows if i["ts"] is None or now - i["ts"] < 30 * 86400]
    models = {}
    for name in topics:
        pos = [i["words"] for f, i in month if f[0] == name and f[1] == "all"]
        if len(pos) >= MIN_TRAIN:
            models[name] = train(pos, [i["words"] for f, i in month if f[0] != name])

    def route(feed, i):
        for name, (_, kw) in topics.items():
            if feed[0] == name and feed[1] == "all":
                return name
            hit = bool(kw and kw.search(i["text"]))
            if name in models:
                s = models[name](i["words"])
                # A keyword in the headline of a general news feed counts unless the wording leans clearly
                # elsewhere; general outlets rarely write like the trade press the model learned from.
                in_head = hit and feed[1] != "all" and kw.search(i["head"].lower())
                if s >= LANE_STRONG or (s >= LANE_WEAK and hit) or (in_head and s >= TITLE_MIN):
                    return name
            elif hit and feed[0] in (name, "auto"):
                return name
        return None

    def vec(t, x):  # a headline's words, headline+summary words, and their weight totals
        return t, x, math.sqrt(sum(map(w2, t))) or 1.0, math.sqrt(sum(map(w2, x))) or 1.0

    def sim(a, b):  # >= 1.0 means same story (cosine similarity against the SAME_* cut-offs)
        def cos(p, q, n):
            common = p & q
            return sum(map(w2, common)) / n if common else 0.0
        return max(cos(a[0], b[0], a[2] * b[2]) / SAME_TITLE, cos(a[1], b[1], a[3] * b[3]) / SAME_TEXT)

    def key(s):
        return hashlib.sha1(s.encode()).hexdigest()[:12]

    def postable(lane):  # a topic with no thread only posts if crossposted
        return bool(topics[lane][0] or lane in CROSSPOST)

    def need(i):  # how many outlets must report a story before it posts
        if not incident(i["head"]):
            return CONFIRM_OTHER
        listed = next((k for suffix, k in kinds if in_domain(i["dom"], suffix)), None)
        return 1 if listed and listed not in ("Company", "Research", "Database") else CONFIRM_EVENT

    # Steps 1-5: fresh, new, seeded, noise, lane.
    fresh = []
    for feed, i in rows:
        if i["ts"] is not None and now - i["ts"] > MAX_AGE:
            continue  # 1. old news, or a feed listing its whole history
        keys = [key("i" + i["uid"]), key("t" + i["okey"] + "|" + re.sub(r"[^a-z0-9]+", " ", i["head"].lower()))]
        if any(k in seen for k in keys):
            continue  # 2. already handled, maybe through another feed
        for k in keys:  # remember it until it would be too old to post anyway (+1 day margin)
            seen[k] = int(max(now, i["ts"]) + MAX_AGE + 86400 if i["ts"] else now + 86400 * SEEN_DAYS_UNDATED)
        # 3. recorded, not posted: what the other copy already covered, or a feed's first working fetch
        silent = (i["ts"] or 0) <= cut if cut else feed[2] in new_feeds
        hay = f"^{i['title']} {i['link']} {i['cats']}".lower()
        if (any(b in hay for b in blocked) or any(w in i["cats"].lower() for w in CAT_BLOCK)
                or any(i["dom"] == d or i["dom"].endswith("." + d) for d in block_domains)):
            dbg("noise   ", i)  # 4.
            continue
        lane = route(feed, i)  # 5.
        if lane:
            fresh.append((i["ts"] or now, silent, lane, i))
        else:
            dbg("no topic", i)
    seeded |= new_feeds

    # Step 6: group into stories, oldest first so the first report leads.
    vecs = {id(s): [vec(set(mt.split()), set(mx.split())) for mt, mx in s["members"]] for s in stories}
    changed = set()  # posted stories that gained another outlet this check (their post gets edited)
    for ts, silent, lane, i in sorted(fresh, key=lambda x: x[0]):
        okey = i["okey"]
        v = vec(i["tt"], i["xt"])
        best, best_s = None, 0.0
        for s in stories:  # the single closest story (never chain stories together: that hides news)
            for m in vecs[id(s)]:
                x = sim(v, m)
                if x > best_s:
                    best, best_s = s, x
        if not (best and best_s >= 1.0) and incident(i["head"]):
            # Incident headlines sharing a rare name (DoorDash, Roche) are the same incident even when
            # worded differently ("DoorDash confirms breach" / "DoorDash uncovered AI cyberattack").
            mine = names(i)
            for s in stories:  # against each story's first headline only, so stories can't chain
                if mine & set(s.get("names", [])) and incident(s["title"]):
                    best, best_s = s, 1.0
                    dbg("same name", i, f'-> {s["title"][:60]}')
                    break
        if best and best_s >= 1.0:
            copy = any(m[0] == i["tt"] for m in vecs[id(best)])  # syndicated copy: same headline
            dbg("same as ", i, f'-> {best["title"][:60]}')
            if okey in best["outlets"] or copy:
                continue
            best["outlets"].append(okey)
            if silent and cut:  # count the outlets the other copy had seen by the time it stopped
                best["cov"] = best.get("cov", len(best["outlets"]) - 1) + 1
            order = list(topics)
            if not best["msgs"] and order.index(lane) < order.index(best["lane"]):
                # A not-yet-posted story moves to the earlier topic (security first), led by this report:
                # otherwise a story that broke on crypto sites would hide security outlets' coverage.
                best["also"].insert(0, [best["lead"][0], best["lead"][1], best["title"]])
                del best["also"][MAX_ALSO:]
                best.update(lane=lane, title=i["head"], lead=[i["dom"], i["link"]],
                            summary=i["summary"] or best["summary"])
                best["priority"] = best["priority"] or any(k in i["text"] for k in priority)
                dbg(f"moved to {lane[:4]}", i)
                best["need"] = min(best.get("need", 99), need(i))
                if len(best["members"]) < 4:
                    best["members"].append([" ".join(sorted(i["tt"])), " ".join(sorted(i["xt"]))])
                    vecs[id(best)].append(v)
                continue
            best["need"] = min(best.get("need", 99), need(i))  # an incident report can make it post now
            if len(best["members"]) < 4:  # a story is matched against its first few reports only
                best["members"].append([" ".join(sorted(i["tt"])), " ".join(sorted(i["xt"]))])
                vecs[id(best)].append(v)
            if not best.get("summary") and i["summary"]:
                best["summary"] = i["summary"]  # a later report may carry the summary the first lacked
                changed.add(best["id"])
            if len(best["also"]) < MAX_ALSO:
                best["also"].append([i["dom"], i["link"], i["head"]])
            changed.add(best["id"])
            continue
        s = {"id": key(i["uid"]), "ts": now, "item_ts": i["ts"] or now, "lane": lane, "title": i["head"],
             "summary": i["summary"], "lead": [i["dom"], i["link"]], "outlets": [okey], "also": [], "msgs": [],
             "priority": any(k in i["text"] for k in priority), "post": not silent or bool(cut), "need": need(i), "names": sorted(names(i)),
             "members": [[" ".join(sorted(i["tt"])), " ".join(sorted(i["xt"]))]]}
        if silent and cut:
            s["cov"] = 1
        stories.append(s)
        vecs[id(s)] = [v]
        dbg(f"new {lane[:4]:4}" if postable(lane) else f"held {lane[:3]:3}", i, f"(needs {s['need']})")

    # A story the other copy covered counts as posted only if it had enough outlets by then to post;
    # one still waiting for more outlets stays open, so this copy posts it once they arrive.
    for st in stories:
        if "cov" in st:
            if st["cov"] >= st.get("need", 99):
                st["post"] = False
            del st["cov"]

    # Step 7: post every story that matters now (see the top of this file), oldest first.
    by_id = {s["id"]: s for s in stories}
    due = [s for s in stories if s.get("post") and postable(s["lane"]) and now - s["item_ts"] < MAX_AGE
           and len(s["outlets"]) >= s.get("need", 99)]
    posted = 0
    for st in sorted(due, key=lambda s: s["item_ts"]):
        st["post"] = False  # one attempt per story
        text, thread = message(st, kinds), topics[st["lane"]][0]
        for where in ([thread] if thread else []) + ([""] if not thread or st["lane"] in CROSSPOST or st["priority"] else []):
            m = send(TARGET, text, where)  # its topic, plus General for security and priority stories
            if m:
                st["msgs"].append(m)
        changed.discard(st["id"])
        posted += 1
    for sid in changed:  # add the new outlets to posts already in the group
        st = by_id.get(sid)
        if st and st["msgs"]:
            text = message(st, kinds)
            for chat, mid in st["msgs"]:
                edit(chat, mid, text)

    if broken and OWNER:
        send(OWNER, f"{len(broken)} feed(s) have been failing for a while (wrong address or blocked):\n"
                    + html.escape("\n".join(broken[:30])))

    if OWNER and not DRY and (FALLBACK or now - LAST_STAMP >= HEARTBEAT_EVERY):
        try:
            stamp(now, backup=FALLBACK)
            LAST_STAMP = now
        except Exception as e:
            print(f"check-in failed ({safe(e)})")
    tmp = SEEN_FILE.with_suffix(".tmp")  # write then rename: a crash mid-save never leaves a half file
    tmp.write_text(json.dumps({"at": now, "seen": seen, "feeds": sorted(seeded), "stories": stories[-400:],
                                     "fails": fails}))
    tmp.replace(SEEN_FILE)
    print(f"feeds={len(results)} failed={sum(1 for r in results if r[2])} items={len(rows)} "
          f"passed={len(fresh)} silent_feeds={len(new_feeds)} posted={posted} edited={sum(1 for c in changed if by_id.get(c, {}).get("msgs"))}")
    return True


def main():
    if os.environ.get("CHECK_ONLY"):  # GitHub backup's first step: is the always-on bot alive?
        alive = bool(OWNER) and time.time() - read_stamp(backup=False) < HEARTBEAT_STALE
        print("always-on bot is running: backup stops here" if alive else "always-on bot is quiet: backup runs")
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write(f"alive={int(alive)}\n")
        return
    if not LOOP:
        if run_once() and os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write("ran=1\n")  # tells the workflow to save the bot's memory
        return
    while True:  # always-on mode: one bad cycle never stops the bot (and a crashing one stops checking in)
        try:
            run_once()
        except Exception as e:
            print(f"cycle error: {safe(e)}")
        time.sleep(LOOP)


if __name__ == "__main__":
    main()
