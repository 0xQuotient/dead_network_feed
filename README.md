# Dead Network

A Telegram network for hacking, cybersecurity and tech news. A bot finds new stories from news feeds and posts them to the group.

**[Join Dead Network](https://t.me/+vVQ3aZlj93I0NjMx)**

## How it works

1. **Watch:** the bot checks 50+ news feeds every 30 seconds, from security trade press and wire services to government sources.
2. **Filter:** it keeps only fresh stories and drops opinion, sponsored posts, deals, reviews and roundups..
3. **Group:** coverage of the same story from different outlets is grouped together. Later reports are added to the first post under "Also reported by" instead of being posted again.
4. **Confirm:** an incident from a listed source posts right away. Most other stories wait until more than one outlet reports them.
5. **Post:** each post is minimal: title, short summary, domain, source type and link. 

The bot only makes outgoing connections. It never reads messages in the group, so nobody can send it commands.

## Code

One Python file, standard library only, no dependencies. The feed list, topics and filters are plain text files next to it.
