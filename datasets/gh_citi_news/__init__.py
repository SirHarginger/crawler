"""Citi Newsroom (citinewsroom.com) media connector -- the fourth live media source.

Citi Newsroom is a WordPress site with all RSS/Atom feeds disabled (every /feed URL
302-redirects to the home page, verified live 2026-09-02), but its WordPress core REST API
(https://citinewsroom.com/wp-json/wp/v2/posts) is publicly served and returns the FULL article
body (`content.rendered`), publication and modification timestamps, the byline, tags and the
featured image in a single JSON response. So -- unlike gh_gna_news and gh_graphic_news, which
must fetch each article page for its body -- this connector is single-phase: one JSON request
per run, no `NewsArticleRef` bootstrap, no article-page refetch. See docs/media-source-citi.md.
"""
