"""Ghanaian Times (ghanaiantimes.com.gh) media connector -- the sixth live media source.

Ghanaian Times (New Times Corporation, Ghana's state-owned daily) is a WordPress site that
exposes BOTH a full-content RSS feed and a working WordPress core REST API. This connector
uses the REST API (`GET /wp-json/wp/v2/posts?per_page=40&_embed=1`) for the larger window: 40
posts per request, each already carrying its full body (`content.rendered`), `date_gmt` /
`modified_gmt`, tags and the featured image -- so it is SINGLE-PHASE, the same shape as
`gh_citi_news`, no `NewsArticleRef` bootstrap and no article-page refetch.

One difference from Citi: the WordPress `_embedded.author` is always the generic posting
account "Admin1", so the real journalist byline is taken from the trailing "By: <name>"
paragraph the newsroom appends to every staff-written article body. See
docs/media-source-ghanaian-times.md.
"""
