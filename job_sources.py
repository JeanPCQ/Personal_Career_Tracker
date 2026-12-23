"""Adapters for public job-board feeds supported by Job Hunting."""

from __future__ import annotations

import datetime as dt
from email.utils import parsedate_to_datetime
import json
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


PROVIDER_LABELS = {
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "ashby": "Ashby",
    "workday": "Workday",
    "phenom": "Phenom",
}

_SAFE_BOARD = re.compile(r"[A-Za-z0-9_.-]+\Z")
_PHENOM_HOSTS = {"careers.pnc.com"}
_WORKDAY_HOST = re.compile(
    r"(?P<tenant>[a-z0-9-]+)\.(?P<host>wd\d+)\."
    r"(?P<domain>myworkdayjobs|myworkdaysite)\.com\Z",
    re.I,
)
_WORKDAY_LOCALE = re.compile(r"[a-z]{2}-[A-Z]{2}\Z", re.I)
# Filters picked on a Workday careers site show up in its URL, e.g. ?locations=<id>&remoteType=<id>.
# Their values are opaque IDs, so free-text parameters such as a search box never match.
_WORKDAY_FACET_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}\Z")
_WORKDAY_FACET_VALUE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_WORKDAY_MAX_FACET_VALUES = 50
# Query parameters that careers links carry for search, tracking or navigation, never as filters.
_WORKDAY_NON_FILTER_PARAMS = {
    "q", "source", "src", "ref", "referrer", "redirect", "lang", "locale", "gh_src",
}
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_WORKDAY_PAGE_SIZE = 20
_WORKDAY_MAX_JOBS = 200
_WORKDAY_PAGE_DELAY_SECONDS = 2
_WORKDAY_SEARCH_DELAY_SECONDS = 15
_PHENOM_PAGE_SIZE = 10
_PHENOM_MAX_JOBS = 200
_PHENOM_PAGE_DELAY_SECONDS = 2
RATE_LIMIT_FALLBACK_SECONDS = 15 * 60


class JobSourceError(ValueError):
    """A board URL is unsupported or its public feed could not be read."""


class JobSourceRateLimitError(JobSourceError):
    """A public job board asked the client to pause requests."""

    def __init__(self, message: str, retry_after_seconds: float | None = None):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def parse_board_url(raw_url: str) -> dict:
    """Identify a supported ATS from its hosted board URL."""
    url = (raw_url or "").strip()
    if not url:
        raise JobSourceError("Enter a company careers-board URL.")
    if "://" not in url:
        url = f"https://{url}"
    if len(url) > 2048:
        raise JobSourceError("The careers-board URL is too long.")

    try:
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme.lower() != "https" or parsed.username or parsed.password or parsed.port:
            raise JobSourceError("Use a public HTTPS careers-board URL without a port.")
    except ValueError as exc:
        raise JobSourceError("Enter a valid careers-board URL.") from exc

    parts = [part for part in parsed.path.split("/") if part]
    query = parse_qs(parsed.query)
    if hostname in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
        board = query.get("for", [""])[0] if parts and parts[0].lower() in {"embed", "job_board"} else ""
        board = board or (parts[0] if parts else "")
        provider = "greenhouse"
    elif hostname == "jobs.lever.co":
        board = parts[0] if parts else ""
        provider = "lever"
    elif hostname == "jobs.ashbyhq.com":
        board = parts[0] if parts else ""
        provider = "ashby"
    elif hostname in _PHENOM_HOSTS:
        if len(parts) != 3 or parts[-1].lower() != "search-results":
            raise JobSourceError("Use PNC's public job-search results URL.")
        search_text = query.get("keywords", [""])[0].strip()
        if len(search_text) > 120:
            raise JobSourceError("The PNC search keyword must be 120 characters or fewer.")
        search_path = "/" + "/".join(parts)
        locale_path = "/" + "/".join(parts[:-1])
        clean_query = urlencode({"keywords": search_text}) if search_text else ""
        return {
            "provider": "phenom",
            "board_key": f"{hostname}|{locale_path}|search-results",
            "config": {
                "host": hostname,
                "search_path": search_path,
                "search_text": search_text,
            },
            "source_url": urlunsplit(
                ("https", hostname, search_path, clean_query, "")
            ),
        }
    else:
        workday_host = _WORKDAY_HOST.fullmatch(hostname)
        if not workday_host:
            raise JobSourceError(
                "Use a Greenhouse, Lever, Ashby, Workday, or supported PNC careers-board URL."
            )
        if parts and _WORKDAY_LOCALE.fullmatch(parts[0]):
            parts = parts[1:]
        if not parts:
            raise JobSourceError("The Workday URL needs its careers-board name.")
        board = parts[0]
        provider = "workday"
        config = {
            "tenant": workday_host.group("tenant").lower(),
            "host": workday_host.group("host").lower(),
            "domain": workday_host.group("domain").lower(),
            "board": board,
        }
        if not _SAFE_BOARD.fullmatch(board) or set(board) == {"."}:
            raise JobSourceError("The Workday careers-board name is invalid.")
        # The key comes from the board alone, so adding or changing filters keeps the same board.
        board_key = "|".join(config.values())
        facets = _workday_facets(query)
        if facets:
            config["facets"] = facets
        return {
            "provider": provider,
            "board_key": board_key,
            "config": config,
            "source_url": url,
        }

    if not _SAFE_BOARD.fullmatch(board) or set(board) == {"."}:
        raise JobSourceError("The careers-board URL needs a valid board name.")
    return {
        "provider": provider,
        "board_key": board.lower(),
        "config": {},
        "source_url": url,
    }


def _workday_facets(query: dict[str, list[str]]) -> dict[str, list[str]]:
    """Keep the Workday filters (locations, remote type, ...) from a careers-site URL."""
    facets = {}
    total = 0
    for key, values in query.items():
        if (
            not _WORKDAY_FACET_KEY.fullmatch(key)
            or key.lower().startswith("utm_")
            or key.lower() in _WORKDAY_NON_FILTER_PARAMS
        ):
            continue
        ids = list(dict.fromkeys(
            value for value in values if _WORKDAY_FACET_VALUE.fullmatch(value)
        ))
        if not ids:
            continue
        total += len(ids)
        if total > _WORKDAY_MAX_FACET_VALUES:
            raise JobSourceError("The Workday URL has too many filters selected.")
        facets[key] = ids
    return facets


def filters_by_location(config: dict) -> bool:
    """True when a board's URL filters already narrow jobs by place.

    Workday companies name these filters differently (locations,
    Location_Region_State_Province, locationRegionStateProvince, ...), so any
    filter whose name mentions a location, region or country counts. Brand
    groupings such as QVC's locationHierarchy1 are not places, so they do not.
    """
    for key in (config or {}).get("facets", {}):
        name = re.sub(r"[^a-z]", "", key.lower())
        if "hierarchy" in name:
            continue
        if any(word in name for word in ("location", "region", "country")):
            return True
    return False


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=dt.timezone.utc)
        return max(0.0, (retry_at - dt.datetime.now(dt.timezone.utc)).total_seconds())


def _request_body(
    url: str,
    payload: dict | None = None,
    accept: str = "application/json",
) -> bytes:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": accept, "User-Agent": "PersonalCareerTracker/1.0"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with build_opener(_NoRedirect).open(request, timeout=20) as response:
            body = response.read(_MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        if exc.code == 429:
            raise JobSourceRateLimitError(
                "The job board is rate-limiting requests. Try again later.",
                _retry_after_seconds(
                    exc.headers.get("Retry-After") if exc.headers else None
                ),
            ) from exc
        raise JobSourceError(f"The job board returned HTTP {exc.code}.") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise JobSourceError(f"Could not reach the job board: {exc.reason if isinstance(exc, URLError) else exc}") from exc
    if len(body) > _MAX_RESPONSE_BYTES:
        raise JobSourceError("The job board response was too large to process.")
    return body


def _request_json(url: str, payload: dict | None = None) -> dict | list:
    body = _request_body(url, payload)
    try:
        result = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise JobSourceError("The job board returned invalid JSON.") from exc
    if not isinstance(result, (dict, list)):
        raise JobSourceError("The job board returned an unexpected response.")
    return result


def _request_text(url: str) -> str:
    body = _request_body(url, accept="text/html")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise JobSourceError("The job board returned invalid page text.") from exc


def _iso_date(value) -> str | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return dt.datetime.fromtimestamp(value / 1000, tz=dt.timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    try:
        return dt.date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        try:
            return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            return None


def _safe_apply_url(value: str | None, fallback: str) -> str:
    candidate = str(value or "").strip()
    try:
        parsed = urlsplit(candidate)
        if parsed.scheme.lower() == "https" and parsed.hostname and not parsed.username and not parsed.password:
            return candidate
    except ValueError:
        pass
    return fallback


def _normalized_job(
    source: dict,
    external_id,
    title,
    location,
    apply_url,
    post_date=None,
) -> dict:
    source_url = source["source_url"]
    return {
        "external_id": str(external_id or apply_url or title),
        "company": source["name"],
        "title": str(title or "").strip(),
        "location": str(location or "").strip(),
        "post_date": _iso_date(post_date),
        "job_url": _safe_apply_url(apply_url, source_url),
        "provider": source["provider"],
    }


def _search_terms(search_text: str) -> list[str]:
    terms = []
    seen = set()
    for raw_term in re.split(r"[\n,]+", search_text or ""):
        term = raw_term.strip()
        if term and term.casefold() not in seen:
            terms.append(term)
            seen.add(term.casefold())
    return terms


def _matches_server_search(job: dict, terms: list[str]) -> bool:
    searchable_text = " ".join(
        str(job.get(field) or "") for field in ("title", "company", "location")
    ).casefold()
    return any(term.casefold() in searchable_text for term in terms)


def _fetch_workday_term(
    source: dict, search_text: str
) -> tuple[list[dict], bool]:
    config = source["config"]
    tenant, host, domain, board = (
        config["tenant"], config["host"], config["domain"], config["board"]
    )
    base = f"https://{tenant}.{host}.{domain}.com/wday/cxs/{tenant}/{quote(board, safe='')}"
    jobs = []
    offset = 0
    total = None
    while offset < _WORKDAY_MAX_JOBS:
        if offset:
            time.sleep(_WORKDAY_PAGE_DELAY_SECONDS)
        payload = {
            # The same filters as on the Workday site, so only matching jobs are downloaded.
            "appliedFacets": {key: list(ids) for key, ids in config.get("facets", {}).items()},
            "limit": _WORKDAY_PAGE_SIZE,
            "offset": offset,
        }
        if search_text:
            payload["searchText"] = search_text
        response = _request_json(f"{base}/jobs", payload)
        if not isinstance(response, dict):
            raise JobSourceError("The Workday board returned an unexpected response.")
        total = response.get("total", total)
        try:
            total = int(total) if total is not None else None
        except (TypeError, ValueError):
            total = None
        batch = response.get("jobPostings")
        if not isinstance(batch, list):
            raise JobSourceError("The Workday board returned an unexpected response.")
        if not batch:
            break
        for posting in batch:
            if not isinstance(posting, dict):
                raise JobSourceError("The Workday board returned an unexpected posting.")
            path = str(posting.get("externalPath") or "")
            apply_url = f"https://{tenant}.{host}.{domain}.com/{quote(board, safe='')}{path}"
            jobs.append(_normalized_job(
                source,
                posting.get("id") or path.rstrip("/").rsplit("/", 1)[-1],
                posting.get("title"),
                posting.get("locationsText"),
                apply_url,
                posting.get("postedOn"),
            ))
        offset += len(batch)
        if total is not None and offset >= int(total):
            break
    complete = total is not None and offset >= int(total)
    return jobs[:_WORKDAY_MAX_JOBS], complete


def _fetch_workday(source: dict, search_text: str = "") -> tuple[list[dict], bool]:
    terms = _search_terms(search_text) or [""]

    jobs_by_id = {}
    complete = True
    for index, term in enumerate(terms):
        if index:
            time.sleep(_WORKDAY_SEARCH_DELAY_SECONDS)
        jobs, search_complete = _fetch_workday_term(source, term)
        complete = complete and search_complete
        for job in jobs:
            jobs_by_id.setdefault(job["external_id"], job)
    return list(jobs_by_id.values()), complete


def _phenom_page_data(page: str) -> tuple[list[dict], int | None]:
    marker = "phApp.ddo = "
    start = page.find(marker)
    if start < 0:
        raise JobSourceError("The PNC search page did not contain job results.")
    try:
        data, _ = json.JSONDecoder().raw_decode(page[start + len(marker):])
    except json.JSONDecodeError as exc:
        raise JobSourceError("The PNC search page returned invalid job data.") from exc
    results = data.get("eagerLoadRefineSearch") if isinstance(data, dict) else None
    result_data = results.get("data") if isinstance(results, dict) else None
    jobs = result_data.get("jobs") if isinstance(result_data, dict) else None
    if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
        raise JobSourceError("The PNC search page returned an unexpected job list.")
    total = results.get("totalHits")
    try:
        total = int(total) if total is not None else None
    except (TypeError, ValueError):
        total = None
    return jobs, total


def _fetch_phenom_term(
    source: dict, search_text: str
) -> tuple[list[dict], bool]:
    config = source["config"]
    jobs = []
    offset = 0
    total = None
    complete = False
    while offset < _PHENOM_MAX_JOBS:
        if offset:
            time.sleep(_PHENOM_PAGE_DELAY_SECONDS)
        query = {}
        if search_text:
            query["keywords"] = search_text
        query.update({"from": offset, "s": 1})
        url = urlunsplit((
            "https",
            config["host"],
            config["search_path"],
            urlencode(query),
            "",
        ))
        page = _request_text(url)
        postings, total = _phenom_page_data(page)
        if not postings:
            complete = total is None or offset >= total
            break
        for posting in postings:
            jobs.append(_normalized_job(
                source,
                posting.get("jobSeqNo") or posting.get("jobId"),
                posting.get("title"),
                posting.get("cityStateCountry") or posting.get("location") or posting.get("cityState"),
                posting.get("applyUrl"),
                posting.get("postedDate"),
            ))
        offset += len(postings)
        if total is not None and offset >= total:
            complete = True
            break
        if len(postings) < _PHENOM_PAGE_SIZE:
            complete = True
            break
    return jobs[:_PHENOM_MAX_JOBS], complete


def _fetch_phenom(source: dict, search_text: str = "") -> tuple[list[dict], bool]:
    terms = _search_terms(search_text) or [""]
    jobs_by_id = {}
    complete = True
    for index, term in enumerate(terms):
        if index:
            time.sleep(_WORKDAY_SEARCH_DELAY_SECONDS)
        jobs, search_complete = _fetch_phenom_term(source, term)
        complete = complete and search_complete
        for job in jobs:
            jobs_by_id.setdefault(job["external_id"], job)
    return list(jobs_by_id.values()), complete


def fetch_jobs(
    source: dict, server_search: str = ""
) -> tuple[list[dict], bool]:
    """Fetch and normalize a board's public listings; bool indicates completeness."""
    provider = source["provider"]
    board = quote(source["board_key"], safe="")
    terms = _search_terms(server_search)
    if provider == "workday":
        return _fetch_workday(source, server_search)
    if provider == "phenom":
        return _fetch_phenom(source, server_search)

    if provider == "greenhouse":
        response = _request_json(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs")
        raw_jobs = response.get("jobs") if isinstance(response, dict) else None
        if not isinstance(raw_jobs, list):
            raise JobSourceError("Greenhouse returned an unexpected response.")
        if any(not isinstance(job, dict) for job in raw_jobs):
            raise JobSourceError("Greenhouse returned an unexpected posting.")
        jobs = []
        for job in raw_jobs:
            location = job.get("location") or {}
            if not isinstance(location, dict):
                raise JobSourceError("Greenhouse returned an unexpected location.")
            jobs.append(_normalized_job(
                source, job.get("id"), job.get("title"),
                location.get("name"), job.get("absolute_url"),
            ))
    elif provider == "lever":
        response = _request_json(f"https://api.lever.co/v0/postings/{board}?mode=json")
        if not isinstance(response, list):
            raise JobSourceError("Lever returned an unexpected response.")
        raw_jobs = response
        if any(not isinstance(job, dict) for job in raw_jobs):
            raise JobSourceError("Lever returned an unexpected posting.")
        jobs = []
        for job in raw_jobs:
            categories = job.get("categories") or {}
            if not isinstance(categories, dict):
                raise JobSourceError("Lever returned unexpected job categories.")
            jobs.append(_normalized_job(
                source, job.get("id"), job.get("text"), categories.get("location"),
                job.get("hostedUrl"), job.get("createdAt"),
            ))
    elif provider == "ashby":
        response = _request_json(f"https://api.ashbyhq.com/posting-api/job-board/{board}")
        raw_jobs = response.get("jobs") if isinstance(response, dict) else None
        if not isinstance(raw_jobs, list):
            raise JobSourceError("Ashby returned an unexpected response.")
        if any(not isinstance(job, dict) for job in raw_jobs):
            raise JobSourceError("Ashby returned an unexpected posting.")
        jobs = [
            _normalized_job(
                source,
                job.get("id") or job.get("jobUrl"),
                job.get("title"),
                job.get("location"),
                job.get("jobUrl") or job.get("applyUrl"),
                job.get("publishedAt"),
            )
            for job in raw_jobs
        ]
    else:
        raise JobSourceError("This job-board provider is not supported.")
    jobs = [job for job in jobs if job["title"]]
    if terms:
        jobs = [job for job in jobs if _matches_server_search(job, terms)]
    return jobs, True
