"""Exception hierarchy for ats-scrapers."""

from typing import Any


class ATSScrapersError(Exception):
    """Base class for all ats-scrapers errors."""


class ManifestError(ATSScrapersError):
    """Raised when the dataset manifest cannot be fetched or parsed."""


class StorageError(ATSScrapersError):
    """Raised when reading from or writing to remote storage fails."""


class ScraperError(ATSScrapersError):
    """Raised when an ATS scraper fails to fetch or parse jobs."""


class CompanyNotFoundError(ScraperError):
    """Raised when a company is not present on the requested ATS."""


class NotModifiedError(ScraperError):
    """Raised when a board answers a conditional read with 304 Not Modified:
    its listing is still the one read when the given validators were sent."""


class PostingClosedError(ScraperError):
    """Raised when a posting's own page or detail answer says it is closed,
    whether or not its board still lists it.

    A provider may point to another posting on the same board. The caller
    must verify that candidate before linking the two postings.
    """

    replacement_url: str | None = None


#: Characters of a failed detail response's body kept on ``DetailFetchError``.
DETAIL_BODY_LIMIT = 2048


class DetailFetchError(ScraperError):
    """Raised when a per-job detail request fails.

    ``status_code`` is the HTTP status of the final response, or ``None``
    when no HTTP response was received (transport error, or the request
    could not be built); when a transport exception caused it, it is
    chained as ``__cause__``. ``url`` is the detail URL that was requested.
    ``body`` is the start of the response body (``DETAIL_BODY_LIMIT``
    characters at most) and ``error_code`` the source's own error code when
    its error body names one, such as Workday's ``S22``.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None,
        url: str,
        body: str | None = None,
        error_code: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.url = url
        self.body = body[:DETAIL_BODY_LIMIT] if body else None
        self.error_code = error_code
        super().__init__(message)

    def __reduce__(self) -> tuple[Any, ...]:
        # BaseException pickles as cls(*args), which cannot supply the required keywords.
        return (
            _rebuild_detail_fetch_error,
            (
                str(self.args[0]) if self.args else "",
                self.status_code,
                self.url,
                self.body,
                self.error_code,
            ),
        )


def _rebuild_detail_fetch_error(
    message: str,
    status_code: int | None,
    url: str,
    body: str | None = None,
    error_code: str | None = None,
) -> DetailFetchError:
    return DetailFetchError(
        message, status_code=status_code, url=url, body=body, error_code=error_code
    )
