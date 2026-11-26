"""Typed failures used to stop unsafe pipeline transitions."""


class CrawlerError(Exception):
    """Base class for crawler failures."""


class IntegrityError(CrawlerError):
    """Stored bytes or a declared digest failed verification."""


class InvalidTransition(CrawlerError):
    """A state transition violated the snapshot or assertion lifecycle."""


class IncompleteSnapshot(CrawlerError):
    """Projection was attempted without explicit completeness evidence."""


class QuarantineRequired(CrawlerError):
    """A safety-relevant validation finding requires quarantine."""


class DuplicateRecordKey(QuarantineRequired):
    """One snapshot emitted conflicting records under the same native key."""


class ReleaseValidationError(CrawlerError):
    """A staged release did not satisfy the published bundle contract."""


class FetchError(CrawlerError):
    """A live fetch could not be completed after exhausting retries."""

    code = "FETCH_FAILED"


class HostPaused(FetchError):
    """The website refused or failed repeatedly, or asked us to wait; it is paused until then.
    A paused website is reported as not reachable -- never as unchanged, never as a delisting."""

    code = "HOST_PAUSED"


class RobotsDisallowed(FetchError):
    """The website's robots.txt does not allow this address for our crawler."""

    code = "ROBOTS_DISALLOWED"


class RobotsUnreachable(FetchError):
    """The website's robots.txt could not be read (server error or no answer). RFC 9309 says to
    treat that as "do not crawl" until it can be read again."""

    code = "ROBOTS_UNREACHABLE"


class NameNotResolved(FetchError):
    """The website's name could not be looked up, or our network has no route. Nothing reached
    the website, so this never counts against it: no pause, no robots.txt verdict."""

    code = "NAME_NOT_RESOLVED"


class FileLinkNotFound(FetchError):
    """The publisher's page did not show exactly one link to the file its settings describe:
    the page changed, or the pattern matches more than one file. Never guessed."""

    code = "FILE_LINK_NOT_FOUND"
