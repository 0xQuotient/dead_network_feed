# TEMPORARY: prints every feed's items as JSON lines so the filter can be tuned on real data.
import json, time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
import post_feeds as pf

A = pf.ATOM
DC = "{http://purl.org/dc/elements/1.1/}"


def entries(xml_bytes):
    root = ET.fromstring(xml_bytes)
    out = []
    for it in root.iter("item"):
        s = it.find("source")
        out.append(dict(id=(it.findtext("guid") or it.findtext("link") or "").strip(),
                        title=(it.findtext("title") or "").strip(), link=(it.findtext("link") or "").strip(),
                        desc=(it.findtext("description") or "")[:1500],
                        cats=[(c.text or "") for c in it.findall("category")],
                        date=(it.findtext("pubDate") or it.findtext(DC + "date") or "").strip(),
                        src=(s.text or "").strip() if s is not None else "", srcurl=s.get("url", "") if s is not None else ""))
    for en in root.iter(A + "entry"):
        links = en.findall(A + "link")
        link = next((l.get("href", "") for l in links if l.get("rel", "alternate") == "alternate"), "")
        out.append(dict(id=(en.findtext(A + "id") or link).strip(), title=(en.findtext(A + "title") or "").strip(),
                        link=link, desc=(en.findtext(A + "summary") or en.findtext(A + "content") or "")[:1500],
                        cats=[c.get("term", "") for c in en.findall(A + "category")],
                        date=(en.findtext(A + "published") or en.findtext(A + "updated") or "").strip(), src="", srcurl=""))
    return out


def get(feed):
    t = time.time()
    try:
        return feed, entries(pf.fetch(feed[2], {})), None, time.time() - t
    except Exception as e:
        return feed, [], repr(e)[:200], time.time() - t


feeds = pf.load_feeds()
gn = [f for f in feeds if "news.google.com" in f[2]]
with ThreadPoolExecutor(16) as ex:
    res = list(ex.map(get, [f for f in feeds if f not in gn]))
for f in gn:  # one at a time, to see whether spacing avoids Google's 429s
    res.append(get(f))
    time.sleep(2)
print("DUMPTIME", time.time())
for (topic, mode, url), items, err, dt in res:
    print("FEED", json.dumps(dict(url=url, topic=topic, mode=mode, err=err, n=len(items), secs=round(dt, 2))))
    for i in items:
        i["feed"] = url
        print("ITEM", json.dumps(i))
