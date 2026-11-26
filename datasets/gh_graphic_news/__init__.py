"""Graphic Online (graphic.com.gh) media connector -- the third live media source.

Graphic Online (Graphic Communications Group / Daily Graphic) is a Joomla site that DOES
publish working RSS feeds, but the feed items carry only an excerpt (`<description>`), never
the full body -- so discovery is the news RSS feed and article bodies come from the individual
article pages (`itemprop="articleBody"`). Two-phase acquisition, the same pattern
datasets/gh_gna_news/ and datasets/gh_parliament/ use. See docs/media-source-graphic.md.
"""
