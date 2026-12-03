# Temporary: prints every feed item once so the filter can be tested offline. Not part of the bot.
import json, time
from email.utils import formatdate
import post_feeds as pf
print(" DUMPTIME", time.time())
for feed, items, err in pf.fetch_all(pf.load_feeds()):
    print(" FEED", json.dumps({"url": feed[2], "err": str(err) if err else ""}))
    for i in items:
        print(" ITEM", json.dumps({"feed": feed[2], "id": i["uid"], "title": i["title"], "link": i["link"],
                                    "desc": i["desc"][:600], "cats": [i["cats"]],
                                    "date": formatdate(i["ts"]) if i["ts"] else "", "srcurl": i["site"]}))
