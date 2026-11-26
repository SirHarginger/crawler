"""3News (3news.com) media connector -- the fifth live media source.

3News (Media General Ghana) publishes a working RSS 2.0 feed at https://3news.com/feed.xml, but
a feed <item> carries only a one-sentence <description> excerpt -- never the full body. The
site itself is a Next.js (App Router) front end with the WordPress REST API disabled, so the
article body is fetched from each article page's React Server Components stream (a
length-prefixed text blob inside `self.__next_f.push(...)`).

Two-phase acquisition, one connector, one source_key -- the pattern datasets/gh_gna_news/ and
datasets/gh_graphic_news/ already use: the bootstrap run fetches the feed only and emits
lightweight NewsArticleRef records; every run after that fetches the feed plus the newest N
article pages the previous run named, emitting full NewsArticle records. See
docs/media-source-3news.md.
"""
