# Temporary: measures bytes SENT (what Google bills as egress) per feed check. Not part of the bot.
import os, sys, time, json, gzip, urllib.request, urllib.parse
sys.path.insert(0, "/repo")
os.chdir("/repo")
import post_feeds as pf
pf.SLOW_HOSTS = {}  # request every feed every pass here; the real loop spaces Google News to 120 s
TX = "/sys/class/net/eth0/statistics/tx_bytes"
RX = "/sys/class/net/eth0/statistics/rx_bytes"
def n(p): return int(open(p).read())
feeds = pf.load_feeds()
def run(label, gz):
    if gz:  # variant: ask for compressed responses
        orig = urllib.request.Request
        def Req(url, headers=None, **k):
            h = dict(headers or {}); h["Accept-Encoding"] = "gzip"
            return orig(url, headers=h, **k)
        urllib.request.Request = Req
        op = pf.parse
        pf.parse = lambda b: op(gzip.decompress(b) if b[:2] == b"\x1f\x8b" else b)
    tot_tx = tot_rx = 0; rows = []
    for f in feeds:
        host = urllib.parse.urlparse(f[2]).netloc
        t0, r0 = n(TX), n(RX); st = "ok"
        try:
            had = bool(pf.CACHE.get(f[2], {}).get("etag") or pf.CACHE.get(f[2], {}).get("lm"))
            pf.fetch(f[2]); st = "cond" if had else "full"
        except Exception as e:
            st = "err:" + type(e).__name__
        time.sleep(0.3)
        dt, dr = n(TX) - t0, n(RX) - r0
        tot_tx += dt; tot_rx += dr; rows.append((host, st, dt, dr))
        if "news.google.com" in host: time.sleep(1.5)
    print(f"PASS {label}: sent={tot_tx} received={tot_rx} feeds={len(feeds)}")
    for r in rows: print("  ROW", label, json.dumps(r))
    return rows
run("cold", False)
time.sleep(30)
run("repeat", False)   # what every 30-second loop check looks like (etag/last-modified sent)
pf.CACHE.clear()
run("cold_gzip", True)
time.sleep(30)
run("repeat_gzip", True)
