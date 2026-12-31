#!/usr/bin/env python3
"""Send a Telegram message when a new role appears on Apple's, NVIDIA's, Amazon's,
Microsoft AI's, the OpenAI Foundation's or Anthropic's careers site.

Each run reads the searches listed in DEFAULT_SEARCHES below, compares the roles
they list with the ones recorded in the state file, and sends one Telegram message
for any role it has not seen before. The first run only records what is already
listed, and so does the first run after a search is added. Each company is checked
on its own, so a problem with one site does not hold back alerts from the others.

Run it on a schedule (cron, launchd or a cloud scheduler). It uses only the
standard library and works on Python 3.9 or newer. On AWS Lambda the entry
point is lambda_handler and the seen roles are kept in a DynamoDB table,
because Lambda has no permanent disk (see aws/).

Settings are read from environment variables, or from a .env file beside this
script (real environment variables win):

  TELEGRAM_BOT_TOKEN   required  the bot's token from BotFather
  TELEGRAM_CHAT_ID     required  the chat the bot should message
  SEARCH_URL           optional  one careers search to watch instead of the
                                 searches in DEFAULT_SEARCHES
  STATE_FILE           optional  where seen roles are kept
                                 (default: state.json beside this script)
  STATE_TABLE          optional  DynamoDB table to keep seen roles in instead
                                 of STATE_FILE (used on AWS Lambda)
  HEARTBEAT_DAYS       optional  quiet days before a silent "still watching"
                                 note; 0 turns it off (default 7)
  FAILURE_ALERT_AFTER  optional  failed runs in a row before a warning is sent
                                 (default 3)

Usage:
  python3 check_apple_jobs.py             check now
  python3 check_apple_jobs.py --dry-run   check, but send nothing and save nothing

Exit codes: 0 everything was read and sent; 1 a careers site could not be read
(counted, and reported on Telegram after FAILURE_ALERT_AFTER in a row); 2 the saved
state could not be read; 3 Telegram could not be reached.

The tests are in tests/: python3 -m unittest discover tests
"""

from __future__ import annotations

import argparse
import gzip
import html
import html.parser
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


@dataclass(frozen=True)
class Search:
    """One careers search to watch."""

    url: str  # the address of the search, copied from the browser
    title: str = ""  # keep only roles with this text in their title (any case); empty keeps them all
    # Keep only roles whose title has every one of these as a whole word, in any
    # order and any case: ("AI", "Engineer") keeps "AI Application Engineer" but
    # not "AIML Engineer" or "AI Engineering Manager".
    title_words: tuple = ()
    # For a search too big to read in full: read only the roles posted in the last
    # few days before the previous check (see SITES). The address must sort by newest.
    recent_only: bool = False
    # Microsoft AI, OpenAI Foundation and Anthropic only: keep roles with at least one location in
    # one of these countries, written like ("united-states",). Empty keeps all.
    countries: tuple = ()

    @property
    def host(self) -> str:
        return urllib.parse.urlsplit(self.url).netloc.lower()

    @property
    def company(self) -> str:
        return SITES[self.host].company

    @property
    def key(self) -> str:
        """Identifies this search in the saved state."""
        if not self.title and not self.title_words and not self.recent_only and not self.countries:
            return self.url
        key = f"{self.url} | title={self.title.lower()} | recent_only={self.recent_only}"
        if self.title_words:
            key += " | words=" + ",".join(word.lower() for word in self.title_words)
        if self.countries:
            key += " | countries=" + ",".join(self.countries)
        return key

    @property
    def label(self) -> str:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.url).query).get("search", [""])[0]
        name = query.strip().strip('"') or self.title or "all roles"
        if self.title_words:
            name = " + ".join(self.title_words)
        return f"{name} (in the title)" if self.title or self.title_words else name

    def keeps(self, title: str) -> bool:
        """Whether a role with this title passes the title filters."""
        title = title.lower()
        if self.title.lower() not in title:
            return False
        return all(
            re.search(rf"(?<![a-z0-9]){re.escape(word.lower())}(?![a-z0-9])", title) for word in self.title_words
        )


@dataclass(frozen=True)
class Site:
    """How one careers site is read."""

    company: str
    newest: str  # what a search address contains when it sorts newest first
    recent_days: int  # how far back a recent_only search reads
    max_recent_pages: int  # the most pages a recent_only search reads in one check
    pause: float  # seconds between two requests, to stay gentle on the site


SITES = {
    "jobs.apple.com": Site("Apple", "sort=newest", recent_days=7, max_recent_pages=25, pause=1.5),
    # NVIDIA answers "too many requests" after a few dozen quick ones, so go slowly.
    "jobs.nvidia.com": Site("NVIDIA", "sort_by=timestamp", recent_days=3, max_recent_pages=40, pause=3.0),
    # Amazon's results are read from its older site, always newest first, 100 at a time
    # (see fetch_amazon_search). Its posting dates do not follow that order closely, so
    # a recent_only search reads a fixed two pages and looks further back in days.
    "atoz.amazon": Site("Amazon", "", recent_days=14, max_recent_pages=2, pause=2.5),
    # One page holds every role and gives no posting dates, so it is always read in
    # full. The pause is the crawl delay its robots.txt asks for.
    "microsoft.ai": Site("Microsoft AI", "", recent_days=0, max_recent_pages=1, pause=10.0),
    # A short list that arrives whole in one request, so it is always read in full.
    "openaifoundation.org": Site("OpenAI Foundation", "", recent_days=0, max_recent_pages=1, pause=2.0),
    # Several hundred roles, but still one request for all of them.
    "www.anthropic.com": Site("Anthropic", "", recent_days=0, max_recent_pages=1, pause=2.0),
}

_APPLE = "https://jobs.apple.com/en-us/search?search={}&sort=newest&location=united-states-USA+london-LND"
# NVIDIA's own keyword search is fuzzy (it matches most of its jobs), so its newest
# postings in each country are read and the titles are matched here instead.
_NVIDIA = "https://jobs.nvidia.com/careers?location={}&sort_by=timestamp"
_AMAZON = "https://atoz.amazon/en-us/jobs/search?q={}&loc=CA%2C+United+States&distance=50"
_MICROSOFT_AI = "https://microsoft.ai/careers/?q={}#join-the-team"
DEFAULT_SEARCHES = [
    # "Data Scientist" anywhere in the listing.
    Search(_APPLE.format("%22Data+Scientist%22")),
    Search(_APPLE.format("%22Research+Scientist%22"), title="research scientist"),
    # Apple matches the phrase in descriptions too, which gives about 900 results,
    # so this one is filtered by title and only its newest pages are read.
    Search(_APPLE.format("%22Machine+Learning%22"), title="machine learning", recent_only=True),
    # Titles with both "AI" and "Engineer", such as "AI Application Engineer".
    Search(_APPLE.format("AI"), title_words=("AI", "Engineer"), recent_only=True),
] + [
    Search(_NVIDIA.format(country), recent_only=True, **title_filter)
    for country in ("United+States", "United+Kingdom")
    for title_filter in (
        {"title": "Data Scientist"},
        {"title": "Research Scientist"},
        {"title": "Machine Learning"},
        {"title_words": ("AI", "Engineer")},
    )
] + [
    # Amazon's search is loose (it lists Data Engineers for "data scientist"), so every
    # one of these is filtered by title. The place is California: see AMAZON_PLACES.
    Search(_AMAZON.format("data+scientist"), title="Data Scientist"),
    Search(_AMAZON.format("research+scientist"), title="Research Scientist"),
    Search(_AMAZON.format("AI+engineer"), title_words=("AI", "Engineer")),
    # About 450 results, so only the newest are read.
    Search(_AMAZON.format("machine+learning"), title="Machine Learning", recent_only=True),
] + [
    # The "q=" in the address only makes the link open that search on the site. The
    # titles are matched here, and a search may well match nothing for a while.
    Search(_MICROSOFT_AI.format(words), countries=("united-states", "united-kingdom"), **title_filter)
    for words, title_filter in (
        ("Data+Scientist", {"title": "Data Scientist"}),
        ("Research+Scientist", {"title": "Research Scientist"}),
        ("Machine+Learning", {"title": "Machine Learning"}),
        ("AI+Engineer", {"title_words": ("AI", "Engineer")}),
    )
] + [
    Search(page, countries=("united-states", "united-kingdom"), **title_filter)
    for page in ("https://openaifoundation.org/careers#open-roles", "https://www.anthropic.com/careers/jobs")
    for title_filter in (
        {"title": "Data Scientist"},
        {"title": "Research Scientist"},
        {"title": "Machine Learning"},
        {"title_words": ("AI", "Engineer")},
    )
]
MAX_RESULTS = 200  # a search read in full that grows past this is treated as broken, not walked
FORGET_AFTER_DAYS = 90  # a seen role no search has listed for this long is dropped from the state
POSTED_FORMAT = "%b %d, %Y"  # how a posting date is written, e.g. "Dec 19, 2026"
HTTP_TIMEOUT = 30  # seconds
HTTP_ATTEMPTS = 3
RETRY_PAUSE = 5  # seconds, multiplied by the attempt number
RATE_LIMIT_PAUSE = 30  # the same after a site answers "too many requests" (HTTP 429)
RATE_LIMIT_BUDGET = 150  # most seconds one run waits on rate limits, to stay inside its time limit
USER_AGENT = "job-alert-script/1.0 (personal job-alert script)"
TELEGRAM_API = "https://api.telegram.org"
TELEGRAM_MESSAGE_LIMIT = 3500  # Telegram allows 4096 characters; leave headroom
FAILURE_REMINDER = timedelta(hours=24)  # repeat the "not working" warning this often
EXIT_OK, EXIT_SITE, EXIT_STATE, EXIT_NOTIFY = 0, 1, 2, 3  # see "Exit codes" at the top

# Apple's results page embeds its data as a JSON string handed to JSON.parse.
RESULTS_MARKER = re.compile(r"__staticRouterHydrationData\s*=\s*JSON\.parse\(\s*")

log = logging.getLogger("apple-jobs")


class CheckError(Exception):
    """The search results could not be read. The message is shown to the user."""


class NotifyError(Exception):
    """A Telegram message could not be delivered."""


@dataclass
class Config:
    token: str
    chat_id: str
    searches: list[Search]
    state_file: Path
    state_table: str  # DynamoDB table name; empty means "use state_file"
    heartbeat_days: int
    failure_alert_after: int

    @classmethod
    def from_env(cls) -> Config:
        missing = [name for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID") if not os.environ.get(name)]
        if missing:
            raise SystemExit("Missing setting(s): " + ", ".join(missing))
        default_state = Path(__file__).resolve().with_name("state.json")
        url = os.environ.get("SEARCH_URL")
        searches = [Search(url)] if url else list(DEFAULT_SEARCHES)
        for search in searches:
            site = SITES.get(search.host)
            if site is None:
                raise SystemExit(f"Only {', '.join(SITES)} searches are supported, not {search.url}")
            if search.recent_only and site.newest not in search.url:
                raise SystemExit(f"A recent_only search must have {site.newest} in its address: {search.url}")
            if url and site.company != "Apple":
                raise SystemExit(
                    "SEARCH_URL can only be an Apple search. Add NVIDIA, Amazon, Microsoft AI, OpenAI Foundation and Anthropic searches to "
                    "DEFAULT_SEARCHES in the script."
                )
            if site.company == "NVIDIA" and not search.recent_only:
                raise SystemExit(f"An NVIDIA search must set recent_only=True: {search.url}")
            if site.company == "Amazon":
                try:
                    amazon_api_url(search.url, 0)
                except ValueError as error:
                    raise SystemExit(f"{error}: {search.url}")
            if site.company == "Microsoft AI":
                try:
                    check_microsoft_ai_search(search)
                except ValueError as error:
                    raise SystemExit(f"{error}: {search.url}")
            elif site.company == "OpenAI Foundation":
                try:
                    check_openai_foundation_search(search)
                except ValueError as error:
                    raise SystemExit(f"{error}: {search.url}")
            elif site.company == "Anthropic":
                try:
                    check_anthropic_search(search)
                except ValueError as error:
                    raise SystemExit(f"{error}: {search.url}")
            elif search.countries:
                raise SystemExit(
                    f"Only a Microsoft AI, OpenAI Foundation or Anthropic search can set countries: {search.url}"
                )
        try:
            return cls(
                token=os.environ["TELEGRAM_BOT_TOKEN"],
                chat_id=os.environ["TELEGRAM_CHAT_ID"],
                searches=searches,
                state_file=Path(os.environ.get("STATE_FILE") or default_state),
                state_table=os.environ.get("STATE_TABLE") or "",
                heartbeat_days=int(os.environ.get("HEARTBEAT_DAYS") or 7),
                failure_alert_after=int(os.environ.get("FAILURE_ALERT_AFTER") or 3),
            )
        except ValueError as error:
            raise SystemExit(f"HEARTBEAT_DAYS and FAILURE_ALERT_AFTER must be whole numbers ({error})")


def load_env_file(path: Path) -> None:
    """Copy KEY=VALUE lines from a .env file into the environment, without overriding it."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


# --- Reading the careers sites -------------------------------------------------------


def page_url(search_url: str, page: int) -> str:
    """Return the search URL for one results page, leaving the rest of the query as written."""
    parts = urllib.parse.urlsplit(search_url)
    query = [item for item in parts.query.split("&") if item and not item.startswith("page=")]
    if page > 1:
        query.append(f"page={page}")
    return urllib.parse.urlunsplit(parts._replace(query="&".join(query)))


def http_get(url: str, accept: str = "text/html") -> str:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": accept, "Accept-Encoding": "gzip"}
    )
    wanted = urllib.parse.urlsplit(url)
    problem = "unknown error"
    for attempt in range(1, HTTP_ATTEMPTS + 1):
        pause = RETRY_PAUSE * attempt
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                body = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                landed = urllib.parse.urlsplit(response.geturl())
        except urllib.error.HTTPError as error:
            problem = f"HTTP {error.code}"
            if error.code < 500 and error.code != 429:
                break  # a client error will not fix itself on a retry
            if error.code == 429:
                # A rate limit takes longer to clear than a passing fault. Wait as long as
                # the site asks, if it says, and stop once the run's allowance is used up.
                asked = error.headers.get("Retry-After", "") if error.headers else ""
                pause = max(RATE_LIMIT_PAUSE * attempt, int(asked) if asked.isdigit() else 0)
                if pause > RATE_LIMIT_BUDGET - _rate_limit_waited[0]:
                    break
                if attempt < HTTP_ATTEMPTS:
                    _rate_limit_waited[0] += pause
        except Exception as error:  # network trouble, timeouts, truncated or corrupt responses
            problem = f"{type(error).__name__}: {error}"
        else:
            arrived = (landed.netloc + landed.path).rstrip("/").lower()
            if arrived != (wanted.netloc + wanted.path).rstrip("/").lower():
                raise CheckError(f"the search URL now redirects to {landed.netloc}{landed.path}")
            return body.decode("utf-8", errors="replace")
        if attempt < HTTP_ATTEMPTS:
            log.warning("%s answered with %s; trying again in %d s", wanted.netloc, problem, pause)
            time.sleep(pause)
    raise CheckError(f"could not load the results page ({problem})")


_page_cache: dict[str, str] = {}  # pages already fetched in this run, by address
_last_request: dict[str, float] = {}  # when each site was last asked for a page
_rate_limit_waited = [0]  # seconds this run has spent waiting on rate limits


def get_page(url: str, accept: str = "text/html", pause: float | None = None) -> str:
    """Fetch a page once per run, leaving a pause between two requests to the same site.

    The pause is the one SITES gives for the address, unless the caller names one
    because the page is fetched from a different host than the search's own.
    """
    if url not in _page_cache:
        host = urllib.parse.urlsplit(url).netloc.lower()
        if pause is None:
            pause = SITES[host].pause
        wait = _last_request.get(host, float("-inf")) + pause - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            _page_cache[url] = http_get(url, accept)
        finally:
            _last_request[host] = time.monotonic()
    return _page_cache[url]


def parse_results(page: str) -> tuple[list, int]:
    """Return (rows, total result count) from the HTML of one results page."""
    marker = RESULTS_MARKER.search(page)
    if not marker:
        raise CheckError(
            "the results page no longer contains the data this script reads "
            "(Apple may have changed its site)"
        )
    try:
        embedded, _ = json.JSONDecoder().raw_decode(page, marker.end())
        search = json.loads(embedded)["loaderData"]["search"]
        rows, total = search["searchResults"], int(search["totalRecords"])
    except (ValueError, KeyError, TypeError) as error:
        raise CheckError(f"the results data has an unexpected shape ({type(error).__name__}: {error})") from error
    if not isinstance(rows, list):
        raise CheckError("the results data has an unexpected shape (the results are not a list)")
    return rows, total


def add_row(roles: dict[str, dict], row: dict, site: str, alert: bool) -> None:
    """Merge one results row into roles. Apple lists a role once per city.

    alert says whether the search that listed the row was already being watched; a
    role listed only by newly added searches is recorded without a message.
    """
    try:
        position_id = str(row["positionId"]).strip()
        title = str(row["postingTitle"]).strip()
        if not position_id or not title:
            raise KeyError("empty ID or title")
        role = roles.get(position_id)
        if role is None:
            slug = urllib.parse.quote(str(row.get("transformedPostingTitle") or ""))
            role = roles[position_id] = {
                "id": position_id,
                "company": "Apple",
                "title": title,
                "team": str((row.get("team") or {}).get("teamName") or ""),
                "posted": str(row.get("postingDate") or ""),
                "locations": [],
                "url": f"{site}/details/{position_id}/{slug}".rstrip("/"),
                "alert": False,
            }
        role["alert"] = role["alert"] or alert
        for location in row.get("locations") or []:
            name = str(location.get("name") or "").strip()
            if name and name not in role["locations"]:
                role["locations"].append(name)
    except (KeyError, TypeError, AttributeError) as error:
        raise CheckError(
            f"a result is not in the expected format ({type(error).__name__}: {error}); "
            "Apple may have changed its data"
        ) from error


def posted_on(row: dict) -> date:
    try:
        return datetime.strptime(str(row.get("postingDate")), POSTED_FORMAT).date()
    except ValueError as error:
        raise CheckError(f"a posting date is not in the expected format ({error})") from error


def fetch_apple_search(search: Search, roles: dict[str, dict], alert: bool, since: date | None) -> None:
    """Add the roles one Apple search lists to roles. Rows posted before since are left out."""
    parts = urllib.parse.urlsplit(search.url)
    locale = parts.path.strip("/").split("/")[0]
    site = f"{parts.scheme}://{parts.netloc}/{locale}"
    page, read = 1, 0
    while True:
        rows, total = parse_results(get_page(page_url(search.url, page)))
        if page == 1 and not rows:
            # A broken filter also returns nothing, and these searches have always had
            # results, so an empty page means something is wrong, not "no roles".
            raise CheckError(f"the search for {search.label} returned no results at all")
        if not search.recent_only and total > MAX_RESULTS:
            raise CheckError(
                f"the search for {search.label} now returns {total} results, far more than "
                "expected, so it may no longer be matching the exact phrase"
            )
        read += len(rows)  # counted, not assumed, in case Apple changes its page size
        finished = not rows or read >= total
        for row in rows:
            if since and posted_on(row) < since:
                finished = True  # results are sorted newest first, so the rest are older still
            elif search.keeps(str(row.get("postingTitle") or "")):
                add_row(roles, row, site, alert)
        if finished:
            return
        if search.recent_only and page >= SITES[search.host].max_recent_pages:
            log.warning("Stopped reading %s after %d pages", search.label, page)
            return
        page += 1


def nvidia_api_url(search_url: str, start: int) -> str:
    """Return the address of NVIDIA's results data for a careers-page address."""
    parts = urllib.parse.urlsplit(search_url)
    asked = urllib.parse.parse_qs(parts.query)
    query = {
        "domain": "nvidia.com",
        "query": asked.get("query", [""])[0],
        "location": asked.get("location", [""])[0],
        "start": start,
        "sort_by": "timestamp",
    }
    return f"{parts.scheme}://{parts.netloc}/api/pcsx/search?{urllib.parse.urlencode(query)}"


def fetch_nvidia_search(search: Search, roles: dict[str, dict], alert: bool, since: date | None) -> None:
    """Add the roles one NVIDIA search lists to roles. Rows posted before since are left out."""
    parts = urllib.parse.urlsplit(search.url)
    max_pages = SITES[search.host].max_recent_pages
    start = 0
    for _ in range(max_pages):
        try:
            data = json.loads(get_page(nvidia_api_url(search.url, start), "application/json"))["data"]
            rows, total = data["positions"], int(data["count"])
            if not isinstance(rows, list):
                raise TypeError("the results are not a list")
        except (ValueError, KeyError, TypeError) as error:
            raise CheckError(
                f"NVIDIA's results data has an unexpected shape ({type(error).__name__}: {error})"
            ) from error
        if start == 0 and not rows:
            raise CheckError(f"the NVIDIA search for {search.label} returned no results at all")
        recent = 0
        for row in rows:
            try:
                position_id, title = str(row["id"]).strip(), str(row["name"]).strip()
                posted = datetime.fromtimestamp(int(row["postedTs"]), timezone.utc).date()
                if not position_id or not title:
                    raise KeyError("empty ID or title")
                places = [str(place).strip() for place in row.get("locations") or []]
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError) as error:
                raise CheckError(
                    f"an NVIDIA result is not in the expected format ({type(error).__name__}: {error})"
                ) from error
            if since and posted < since:
                continue
            recent += 1
            if not search.keeps(title):
                continue
            key = f"nvidia:{position_id}"  # the prefix keeps NVIDIA's IDs apart from Apple's
            role = roles.get(key)
            if role is None:
                role = roles[key] = {
                    "id": key,
                    "company": "NVIDIA",
                    "title": title,
                    "team": str(row.get("department") or ""),
                    "posted": posted.strftime(POSTED_FORMAT),
                    "locations": [],
                    "url": f"{parts.scheme}://{parts.netloc}/careers/job/{position_id}",
                    "alert": False,
                }
            role["alert"] = role["alert"] or alert
            role["locations"] += [place for place in places if place and place not in role["locations"]]
        # Results are sorted newest first, so a page with nothing recent ends the search.
        # The next request starts after the rows received, however many NVIDIA sends at once.
        start += len(rows)
        if not recent or start >= total:
            return
    log.warning("Stopped reading NVIDIA's %s after %d pages", search.label, max_pages)


# The atoz.amazon search page holds no results itself, and the call it loads them with
# is closed to scripts by the site's robots.txt. Amazon's older site gives the same
# results as JSON and allows it, so that is what is read.
AMAZON_FEED = "https://www.amazon.jobs/en/search.json"
AMAZON_PAGE_SIZE = 100  # the most the feed gives per request; asking for more returns nothing
AMAZON_POSTED = "%B %d, %Y"  # how the feed writes a posting date, e.g. "December 9, 2026"
# What the feed needs for each place a search address can name in "loc=". A role
# counts as being in a place when any one of its locations is there.
AMAZON_PLACES = {
    "CA, United States": (("normalized_country_code[]", "USA"), ("normalized_state_name[]", "California")),
}


def amazon_api_url(search_url: str, offset: int) -> str:
    """Return the address of Amazon's results data for an atoz.amazon search address."""
    asked = urllib.parse.parse_qs(urllib.parse.urlsplit(search_url).query)
    place = asked.get("loc", [""])[0]
    if place not in AMAZON_PLACES:
        raise ValueError(
            f'An Amazon search must have one of these in "loc=": {"; ".join(AMAZON_PLACES)} '
            "(add others to AMAZON_PLACES in the script)"
        )
    query = [
        ("base_query", asked.get("q", [""])[0]),
        *AMAZON_PLACES[place],
        ("sort", "recent"),
        ("result_limit", AMAZON_PAGE_SIZE),
        ("offset", offset),
    ]
    return f"{AMAZON_FEED}?{urllib.parse.urlencode(query)}"


def amazon_locations(row: dict) -> list[str]:
    """Return the places one Amazon result lists, each once."""
    names = []
    for entry in row.get("locations") or []:
        if isinstance(entry, str):  # each location arrives as JSON text
            try:
                entry = json.loads(entry)
            except ValueError:
                entry = {"normalizedLocation": entry}
        if isinstance(entry, dict):
            name = str(entry.get("normalizedLocation") or entry.get("location") or "").strip()
            if name and name not in names:
                names.append(name)
    if not names:
        fallback = str(row.get("normalized_location") or row.get("location") or "").strip()
        names = [fallback] if fallback else []
    return names


def fetch_amazon_search(search: Search, roles: dict[str, dict], alert: bool, since: date | None) -> None:
    """Add the roles one Amazon search lists to roles. Rows posted before since are left out."""
    site = SITES[search.host]
    parts = urllib.parse.urlsplit(search.url)
    locale = parts.path.strip("/").split("/")[0]
    offset = 0
    for _ in range(site.max_recent_pages if search.recent_only else sys.maxsize):
        try:
            data = json.loads(get_page(amazon_api_url(search.url, offset), "application/json", site.pause))
            if data.get("error"):
                raise ValueError(f"it reported {str(data['error'])[:200]}")
            rows, total = data["jobs"], int(data["hits"])
            if not isinstance(rows, list):
                raise TypeError("the results are not a list")
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise CheckError(
                f"Amazon's results data has an unexpected shape ({type(error).__name__}: {error})"
            ) from error
        if offset == 0 and not rows:
            raise CheckError(f"the Amazon search for {search.label} returned no results at all")
        if not search.recent_only and total > MAX_RESULTS:
            raise CheckError(
                f"the Amazon search for {search.label} now returns {total} results, far more "
                "than expected; give it recent_only=True or a narrower search"
            )
        for row in rows:
            try:
                position_id, title = str(row["id_icims"]).strip(), str(row["title"]).strip()
                # The day is sometimes padded with a second space.
                posted = datetime.strptime(" ".join(str(row["posted_date"]).split()), AMAZON_POSTED).date()
                if not position_id or not title:
                    raise KeyError("empty ID or title")
                places = amazon_locations(row)
            except (KeyError, TypeError, ValueError, AttributeError) as error:
                raise CheckError(
                    f"an Amazon result is not in the expected format ({type(error).__name__}: {error})"
                ) from error
            # The feed is ordered by when a role was created, which its posting date does
            # not always follow, so an old row is skipped without ending the search.
            if (since and posted < since) or not search.keeps(title):
                continue
            key = f"amazon:{position_id}"  # the prefix keeps Amazon's IDs apart from the others'
            role = roles.get(key)
            if role is None:
                role = roles[key] = {
                    "id": key,
                    "company": "Amazon",
                    "title": title,
                    "team": str(row.get("job_category") or ""),
                    "posted": posted.strftime(POSTED_FORMAT),
                    "locations": [],
                    "url": f"{parts.scheme}://{parts.netloc}/{locale}/jobs/job/{urllib.parse.quote(position_id)}",
                    "alert": False,
                }
            role["alert"] = role["alert"] or alert
            role["locations"] += [place for place in places if place not in role["locations"]]
        # The next request starts after the rows received, however many Amazon sends at once.
        offset += len(rows)
        if not rows or offset >= total:
            return


# Microsoft AI's careers page holds every role in its HTML. The search box and filters
# only hide roles in the browser, so the page is read once and filtered here.
MICROSOFT_AI_PAGE = "https://microsoft.ai/careers/"


def check_countries(search: Search) -> None:
    for country in search.countries:
        if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", country):
            raise ValueError(f'Write the country "{country}" in lowercase with hyphens, e.g. "united-states"')


def check_microsoft_ai_search(search: Search) -> None:
    """Raise ValueError for a Microsoft AI search this script would not read as written."""
    parts = urllib.parse.urlsplit(search.url)
    if parts.path.rstrip("/") != "/careers":
        raise ValueError(f"A Microsoft AI search must be on {MICROSOFT_AI_PAGE}")
    if search.recent_only:
        raise ValueError("A Microsoft AI search cannot set recent_only, as its page gives no posting dates")
    asked = urllib.parse.parse_qs(parts.query)
    ignored = sorted(name for name in asked if name != "q")
    if ignored:
        raise ValueError(
            f"This script does not apply {', '.join(ignored)} to a Microsoft AI search "
            "(use countries= for places)"
        )
    if "q" in asked and not (search.title or search.title_words):
        raise ValueError('A Microsoft AI search with "q=" needs title= or title_words=')
    check_countries(search)


class MicrosoftAIPage(html.parser.HTMLParser):
    """Collects the roles, the filter names and the role count from Microsoft AI's careers page."""

    def __init__(self):
        super().__init__()
        self.rows: list[dict] = []
        self.names: dict[tuple, str] = {}  # ("region" or "discipline", value) -> readable name
        self.counter = ""
        self._in_counter = False
        self._row: dict | None = None

    def handle_starttag(self, tag, attrs):
        attrs = {name: (value or "").strip() for name, value in attrs}
        for kind in ("region", "discipline"):
            if f"data-{kind}-filter" in attrs:
                self.names[(kind, attrs.get("value", ""))] = attrs.get("data-title", "")
        if "data-results-counter" in attrs:
            self._in_counter = True
        if "data-job" in attrs:
            self._row = {
                "id": attrs.get("data-job-id", ""),
                "title": " ".join(attrs.get("data-title", "").split()),
                "regions": [place.strip() for place in attrs.get("data-regions", "").split(",") if place.strip()],
                "discipline": attrs.get("data-discipline", ""),
                "url": "",
            }
            self.rows.append(self._row)
        elif tag == "a" and self._row is not None and not self._row["url"] and attrs.get("href"):
            self._row["url"] = urllib.parse.urljoin(MICROSOFT_AI_PAGE, attrs["href"])

    def handle_endtag(self, tag):
        if tag == "p":
            self._in_counter = False
        elif tag == "li":
            self._row = None

    def handle_data(self, data):
        if self._in_counter:
            self.counter += data

    def name(self, kind: str, value: str) -> str:
        return self.names.get((kind, value)) or value.replace("-", " ").title()


def parse_microsoft_ai(page: str) -> list[dict]:
    """Return every role on Microsoft AI's careers page."""
    parsed = MicrosoftAIPage()
    try:
        parsed.feed(page)
        parsed.close()
    except Exception as error:  # older Pythons raise on some broken markup
        raise CheckError(f"Microsoft AI's careers page could not be read ({type(error).__name__}: {error})") from error
    if not parsed.rows:
        raise CheckError(
            "Microsoft AI's careers page lists no roles at all (Microsoft AI may have changed its site)"
        )
    count = re.search(r"\d[\d,]*", parsed.counter)
    if not count:
        raise CheckError("Microsoft AI's careers page no longer says how many roles it lists")
    total = int(count.group().replace(",", ""))
    if total != len(parsed.rows):
        raise CheckError(f"Microsoft AI's careers page gives {total} as its role count, but {len(parsed.rows)} found")
    for row in parsed.rows:
        missing = [name for name in ("id", "title", "regions", "url") if not row[name]]
        if missing:
            raise CheckError(f"a Microsoft AI result is not in the expected format (no {', '.join(missing)})")
        row["locations"] = [parsed.name("region", place) for place in row["regions"]]
        row["team"] = parsed.name("discipline", row["discipline"]) if row["discipline"] else ""
    return parsed.rows


def fetch_microsoft_ai_search(search: Search, roles: dict[str, dict], alert: bool, since: date | None) -> None:
    """Add the roles on Microsoft AI's careers page that pass one search's filters to roles."""
    for row in parse_microsoft_ai(get_page(MICROSOFT_AI_PAGE)):
        # Places are written "london-united-kingdom" or just "united-states", so
        # matching on the ending also covers a city added later.
        if search.countries and not any(
            place == country or place.endswith("-" + country)
            for place in row["regions"]
            for country in search.countries
        ):
            continue
        if not search.keeps(row["title"]):
            continue
        key = f"microsoft-ai:{row['id']}"  # the prefix keeps these IDs apart from the others'
        role = roles.get(key)
        if role is None:
            role = roles[key] = {
                "id": key,
                "company": "Microsoft AI",
                "title": row["title"],
                "team": row["team"],
                "posted": "",  # the page gives no posting date
                "locations": list(dict.fromkeys(row["locations"])),
                "url": row["url"],
                "alert": False,
            }
        role["alert"] = role["alert"] or alert


# The OpenAI Foundation's careers page is filled from Ashby, whose public feed gives the
# same roles as JSON, with the posting dates and countries the page leaves out.
OPENAI_FOUNDATION_PAGE = "https://openaifoundation.org/careers"
OPENAI_FOUNDATION_FEED = "https://api.ashbyhq.com/posting-api/job-board/openai-foundation"
COUNTRY_ALIASES = {
    "us": "united-states",
    "usa": "united-states",
    "united-states-of-america": "united-states",
    "uk": "united-kingdom",
    "gb": "united-kingdom",
}


def slug(text: object) -> str:
    """'United States' -> 'united-states'."""
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")


def check_openai_foundation_search(search: Search) -> None:
    """Raise ValueError for an OpenAI Foundation search this script would not read as written."""
    parts = urllib.parse.urlsplit(search.url)
    if parts.path.rstrip("/") != "/careers" or parts.query:
        raise ValueError(f"An OpenAI Foundation search must be {OPENAI_FOUNDATION_PAGE} with nothing after a '?'")
    if search.recent_only:
        raise ValueError("An OpenAI Foundation search cannot set recent_only, as its list is always read in full")
    check_countries(search)


def ashby_country(place: dict) -> str:
    address = place.get("address") or {}
    country = slug((address.get("postalAddress") or address).get("addressCountry"))
    return COUNTRY_ALIASES.get(country, country)


def fetch_openai_foundation_search(
    search: Search, roles: dict[str, dict], alert: bool, since: date | None
) -> None:
    """Add the OpenAI Foundation roles that pass one search's filters to roles."""
    page = get_page(OPENAI_FOUNDATION_FEED, "application/json", SITES[search.host].pause)
    try:
        rows = json.loads(page)["jobs"]
        if not isinstance(rows, list):
            raise TypeError("the results are not a list")
    except (ValueError, KeyError, TypeError) as error:
        raise CheckError(
            f"the OpenAI Foundation's results data has an unexpected shape ({type(error).__name__}: {error})"
        ) from error
    if not rows:
        raise CheckError("the OpenAI Foundation's job feed lists no roles at all")
    for row in rows:
        try:
            position_id, title = str(row["id"] or "").strip(), " ".join(str(row["title"] or "").split())
            if not position_id or not title:
                raise KeyError("empty ID or title")
            # Only the day is read: Python 3.9 cannot parse every ISO timestamp.
            stamp = str(row["publishedAt"])
            if not re.match(r"\d{4}-\d{2}-\d{2}", stamp):
                raise ValueError(f"unexpected posting date {stamp!r}")
            posted = datetime.strptime(stamp[:10], "%Y-%m-%d").date()
            places = [row] + list(row.get("secondaryLocations") or [])
            names = list(dict.fromkeys(str(place.get("location") or "").strip() for place in places))
            countries = {ashby_country(place) for place in places} - {""}
            team = str(row.get("department") or row.get("team") or "")
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise CheckError(
                f"an OpenAI Foundation result is not in the expected format ({type(error).__name__}: {error})"
            ) from error
        if row.get("isListed") is False or not search.keeps(title):
            continue
        # A role that names no country, as a remote one may, is kept so it is not missed.
        if search.countries and countries and not countries & set(search.countries):
            continue
        key = f"openai-foundation:{position_id}"  # the prefix keeps these IDs apart from the others'
        role = roles.get(key)
        if role is None:
            # The site finds a role by the ID at the end, whatever words come before it.
            link = "-".join(part for part in (slug(title), urllib.parse.quote(position_id)) if part)
            role = roles[key] = {
                "id": key,
                "company": "OpenAI Foundation",
                "title": title,
                "team": team,
                "posted": posted.strftime(POSTED_FORMAT),
                "locations": [name for name in names if name],
                "url": f"{OPENAI_FOUNDATION_PAGE}/{link}",
                "alert": False,
            }
        role["alert"] = role["alert"] or alert


# Anthropic's jobs page links to postings on Greenhouse. Its public feed of departments
# gives every role, grouped by department, in one request.
ANTHROPIC_PAGE = "https://www.anthropic.com/careers/jobs"
ANTHROPIC_FEED = "https://boards-api.greenhouse.io/v1/boards/anthropic/departments"
ANTHROPIC_COUNTRIES = ("united-states", "united-kingdom")  # the ones anthropic_country can pick out
US_STATES = set(
    "al ak az ar ca co ct de dc fl ga hi id il in ia ks ky la me md ma mi mn ms mo mt ne nv nh nj nm ny "
    "nc nd oh ok or pa ri sc sd tn tx ut vt va wa wv wi wy".split()
) | {
    slug(name)
    for name in (
        "Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida|Georgia|Hawaii|"
        "Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|"
        "Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|"
        "New York|North Carolina|North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|"
        "South Carolina|South Dakota|Tennessee|Texas|Utah|Vermont|Virginia|Washington|"
        "West Virginia|Wisconsin|Wyoming|Washington DC|D.C."
    ).split("|")
}
UK_NAMES = {"united-kingdom", "uk", "gb", "great-britain", "england", "scotland", "wales", "northern-ireland"}
# Places that may be written with no state or country after them.
ANTHROPIC_BARE_PLACES = {
    "san-francisco": "united-states",
    "new-york": "united-states",
    "new-york-city": "united-states",
    "seattle": "united-states",
    "london": "united-kingdom",
    **{name: name for name in ("singapore", "canada", "australia", "japan", "ireland", "india", "germany")},
}


def check_anthropic_search(search: Search) -> None:
    """Raise ValueError for an Anthropic search this script would not read as written."""
    parts = urllib.parse.urlsplit(search.url)
    if parts.path.rstrip("/") != "/careers/jobs" or parts.query:
        raise ValueError(f"An Anthropic search must be {ANTHROPIC_PAGE} with nothing after a '?'")
    if search.recent_only:
        raise ValueError("An Anthropic search cannot set recent_only, as its list is always read in full")
    check_countries(search)
    if set(search.countries) - set(ANTHROPIC_COUNTRIES):
        raise ValueError(f"An Anthropic search can only use these countries: {', '.join(ANTHROPIC_COUNTRIES)}")


def anthropic_locations(text: str) -> list[str]:
    """Split 'San Francisco, CA | New York City, NY; San Francisco, CA' into its places, each once."""
    places = (" ".join(place.split()) for place in re.split(r"[|;]", text))
    return list(dict.fromkeys(place for place in places if place))


def anthropic_country(place: str) -> str:
    """The country one of Anthropic's free-text places is in, or '' when it cannot be told."""
    parts = [slug(part) for part in place.split(",") if slug(part)]
    if not parts:
        return ""
    last = COUNTRY_ALIASES.get(parts[-1], parts[-1])
    if last == "united-states":
        return last
    if last in UK_NAMES:
        return "united-kingdom"
    if len(parts) == 1:
        return ANTHROPIC_BARE_PLACES.get(last, "")
    return "united-states" if last in US_STATES else last


def fetch_anthropic_search(search: Search, roles: dict[str, dict], alert: bool, since: date | None) -> None:
    """Add the Anthropic roles that pass one search's filters to roles."""
    page = get_page(ANTHROPIC_FEED, "application/json", SITES[search.host].pause)
    try:
        departments = json.loads(page)["departments"]
        if not isinstance(departments, list):
            raise TypeError("the departments are not a list")
        rows = []
        for department in departments:
            if not isinstance(department["jobs"], list):
                raise TypeError("a department's results are not a list")
            team = str(department.get("name") or "").strip()
            rows += [("" if team == "No Department" else team, row) for row in department["jobs"]]
    except (ValueError, KeyError, TypeError) as error:
        raise CheckError(
            f"Anthropic's results data has an unexpected shape ({type(error).__name__}: {error})"
        ) from error
    if not rows:
        raise CheckError("Anthropic's job feed lists no roles at all")
    for team, row in rows:
        try:
            position_id, title = str(row["id"] or "").strip(), " ".join(str(row["title"] or "").split())
            url = str(row["absolute_url"] or "").strip()
            if not position_id or not title or not url.startswith("https://"):
                raise KeyError("empty ID, title or link")
            stamp = str(row["first_published"] or "")
            posted = ""
            if stamp:  # only the day is read: Python 3.9 cannot parse every ISO timestamp
                if not re.match(r"\d{4}-\d{2}-\d{2}", stamp):
                    raise ValueError(f"unexpected posting date {stamp!r}")
                posted = datetime.strptime(stamp[:10], "%Y-%m-%d").strftime(POSTED_FORMAT)
            places = anthropic_locations(str((row["location"] or {}).get("name") or ""))
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise CheckError(
                f"an Anthropic result is not in the expected format ({type(error).__name__}: {error})"
            ) from error
        if not search.keeps(title):
            continue
        countries = {anthropic_country(place) for place in places} - {""}
        # A role that names no country, such as a bare "Remote-Friendly", is kept.
        if search.countries and countries and not countries & set(search.countries):
            continue
        key = f"anthropic:{position_id}"  # the prefix keeps these IDs apart from the others'
        role = roles.get(key)
        if role is None:
            role = roles[key] = {
                "id": key,
                "company": "Anthropic",
                "title": title,
                "team": team,
                "posted": posted,
                "locations": places,
                "url": url,
                "alert": False,
            }
        role["alert"] = role["alert"] or alert


FETCHERS = {
    "jobs.apple.com": fetch_apple_search,
    "jobs.nvidia.com": fetch_nvidia_search,
    "atoz.amazon": fetch_amazon_search,
    "microsoft.ai": fetch_microsoft_ai_search,
    "openaifoundation.org": fetch_openai_foundation_search,
    "www.anthropic.com": fetch_anthropic_search,
}


def fetch_roles(
    searches: list[Search], watched: set[str], last_success: datetime | None, now: datetime
) -> dict[str, dict]:
    """Read one company's searches and return the roles they list, keyed by role ID.

    watched holds the keys of the searches that earlier runs already read, and
    last_success is when this company was last read without a problem.
    """
    roles: dict[str, dict] = {}
    for search in searches:
        already = search.key in watched
        since = None
        if search.recent_only:
            # Counting back from the previous check means nothing posted between two
            # checks is skipped, however long the gap between them was.
            back = timedelta(days=SITES[search.host].recent_days)
            since = ((last_success if already and last_success else now) - back).date()
        FETCHERS[search.host](search, roles, already, since)
    return roles


# --- Telegram ------------------------------------------------------------------------


def esc(text: object) -> str:
    return html.escape(str(text), quote=True)


def send_telegram(config: Config, text: str, silent: bool = False) -> None:
    """Send one HTML-formatted message. Raises NotifyError if Telegram does not accept it."""
    url = f"{TELEGRAM_API}/bot{config.token}/sendMessage"
    data = urllib.parse.urlencode(
        {
            "chat_id": config.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": json.dumps({"is_disabled": True}),
            "disable_notification": json.dumps(silent),
        }
    ).encode()
    problem = "unknown error"
    for attempt in range(1, HTTP_ATTEMPTS + 1):
        try:
            request = urllib.request.Request(url, data=data)
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                reply = json.load(response)
            if reply.get("ok"):
                return
            problem = str(reply.get("description"))
        except urllib.error.HTTPError as error:
            try:
                detail = json.load(error).get("description", "")
            except Exception:
                detail = ""
            problem = f"HTTP {error.code} {detail}".strip()
            if error.code < 500 and error.code != 429:
                break  # a rejected message will not be accepted on a retry
        except Exception as error:
            problem = f"{type(error).__name__}: {error}"
        if attempt < HTTP_ATTEMPTS:
            time.sleep(RETRY_PAUSE * attempt)
    raise NotifyError(problem.replace(config.token, "<token>"))


def role_block(role: dict) -> str:
    lines = [f'<a href="{esc(role["url"])}">{esc(role["title"])}</a>']
    # NVIDIA writes a location as "US, CA, Santa Clara", so commas cannot separate those.
    separator = "; " if any("," in place for place in role["locations"]) else ", "
    detail = " · ".join(part for part in (role["team"], separator.join(role["locations"])) if part)
    if detail:
        lines.append(esc(detail))
    if role["posted"]:
        lines.append(f"Posted {esc(role['posted'])}")
    return "\n".join(lines)


def alert_batches(new_roles: list[dict], limit: int = TELEGRAM_MESSAGE_LIMIT) -> list[tuple[str, list[dict]]]:
    """Return as few messages as fit Telegram's size limit, each with the roles it announces."""
    blocks = []  # (text, role)
    for company in dict.fromkeys(role["company"] for role in new_roles):
        group = [role for role in new_roles if role["company"] == company]
        header = f"New {company} role" if len(group) == 1 else f"{len(group)} new {company} roles"
        # The header travels with its first role, so it never ends a message alone.
        blocks.append((f"<b>{esc(header)}</b>\n\n{role_block(group[0])}", group[0]))
        blocks += [(role_block(role), role) for role in group[1:]]
    batches: list[tuple[str, list[dict]]] = []
    for block, role in blocks:
        if batches and len(batches[-1][0]) + 2 + len(block) <= limit:
            text, carried = batches[-1]
            batches[-1] = (f"{text}\n\n{block}", carried + [role])
        else:
            batches.append((block, [role]))
    return batches


def search_links(searches: list[Search]) -> str:
    """List the searches by company, naming each title filter once."""
    parts = []
    for company in dict.fromkeys(search.company for search in searches):
        links = {}  # label -> link; one company's searches in two countries share a label
        for search in searches:
            if search.company == company:
                links.setdefault(search.label, f'<a href="{esc(search.url)}">{esc(search.label)}</a>')
        parts.append(f"{esc(company)}: {', '.join(links.values())}")
    return "; ".join(parts)


def listed(count: int) -> str:
    return "The 1 role listed" if count == 1 else f"The {count} roles listed"


def start_message(searches: list[Search], role_count: int) -> str:
    return (
        "<b>Job alerts are on.</b>\n"
        f"Watching {search_links(searches)}.\n"
        f"{listed(role_count)} right now {'is' if role_count == 1 else 'are'} recorded. "
        "You'll get a message here when a new one appears."
    )


def added_message(added: list[Search], role_count: int) -> str:
    return (
        "<b>Job alerts now watch more.</b>\n"
        f"Added {search_links(added)}.\n"
        f"{listed(role_count)} there right now {'is' if role_count == 1 else 'are'} recorded. "
        "You'll get a message here when a new one appears."
    )


# --- State ---------------------------------------------------------------------------


STATE_ITEM_KEY = {"id": {"S": "state"}}  # the single DynamoDB item that holds the state


def dynamodb():
    import boto3  # part of the AWS Lambda runtime; not needed for runs that use a state file

    return boto3.client("dynamodb")


def load_state(config: Config) -> dict:
    if config.state_table:
        reply = dynamodb().get_item(TableName=config.state_table, Key=STATE_ITEM_KEY, ConsistentRead=True)
        item = reply.get("Item")
        return json.loads(item["data"]["S"]) if item else {}
    if not config.state_file.exists():
        return {}
    return json.loads(config.state_file.read_text(encoding="utf-8"))


def save_state(config: Config, state: dict) -> None:
    if config.state_table:
        item = dict(STATE_ITEM_KEY, data={"S": json.dumps(state, ensure_ascii=False)})
        dynamodb().put_item(TableName=config.state_table, Item=item)
        return
    path = config.state_file
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)  # atomic, so a crash cannot leave a half-written file


def watched_searches(state: dict) -> set[str]:
    """Keys of the searches earlier runs already read."""
    if "searches" in state:
        return set(state["searches"])
    return {state["search_url"]} if state.get("search_url") else set()  # written by older versions


HEALTH_KEYS = ("last_success", "consecutive_failures", "last_error", "last_failure", "failure_warned_at")


def company_health(state: dict, company: str) -> dict:
    """The part of the state that says how checks of one company have been going."""
    if "companies" not in state:
        # Older versions watched only Apple and kept these values at the top level.
        state["companies"] = {"Apple": {key: state.pop(key) for key in HEALTH_KEYS if key in state}}
    return state["companies"].setdefault(company, {})


def heartbeat_due(config: Config, state: dict, now: datetime) -> bool:
    last = state.get("last_message_at") or state.get("started_at")
    if config.heartbeat_days <= 0 or not last:
        return False
    return now - datetime.fromisoformat(last) >= timedelta(days=config.heartbeat_days)


# --- One run -------------------------------------------------------------------------


def remember(seen: dict, announced: list[dict], stamp: str) -> None:
    for role in announced:
        seen[role["id"]] = {"title": role["title"], "first_seen": stamp}


def record_success(
    config: Config, state: dict, roles: dict[str, dict], checked: list[str], now: datetime, dry_run: bool
) -> None:
    """Send what the companies in checked turned up and note it in state. Does not save.

    If Telegram stops accepting messages part-way, NotifyError is raised with only the
    roles already announced noted in state: the next run sends the rest and repeats none.
    """
    seen = state["seen"] = state.get("seen") or {}
    first_run = not state.get("started_at")
    watched = watched_searches(state)
    searches = [search for search in config.searches if search.company in checked]
    added = [search for search in searches if search.key not in watched]
    unseen = [role for role_id, role in roles.items() if role_id not in seen]
    new_roles = [role for role in unseen if role["alert"]]  # the rest come only from added searches

    outbox: list[tuple[str, bool, list[dict]]] = []  # (text, send silently, the roles it announces)
    if first_run:
        # Record what is already listed instead of announcing every role at once.
        outbox.append((start_message(searches, len(roles)), False, []))
        log.info("%d roles listed; recording them as the starting point", len(roles))
    else:
        log.info("%d roles listed, %d new", len(roles), len(new_roles))
        for company in checked:
            if company_health(state, company).get("failure_warned_at"):
                text = f"<b>{esc(company)} job alerts are working again.</b>\nIts job listings can be read once more."
                outbox.append((text, False, []))
        outbox += [(text, False, announced) for text, announced in alert_batches(new_roles)]
        if added:
            quiet = len(unseen) - len(new_roles)
            outbox.append((added_message(added, quiet), False, []))
            log.info("%d search(es) added; recording their %d roles as the starting point", len(added), quiet)
        elif not outbox and heartbeat_due(config, state, now):
            outbox.append(("Still watching the job listings. Nothing new has appeared.", True, []))

    # A role is marked as seen only after its message was delivered, so a failed send
    # is retried on the next run instead of being lost.
    stamp = now.isoformat(timespec="seconds")
    for text, silent, announced in outbox:
        if dry_run:
            log.info("Would send%s:\n%s", " silently" if silent else "", text)
        else:
            send_telegram(config, text, silent)
            remember(seen, announced, stamp)
    if dry_run:
        return
    remember(seen, [role for role in unseen if role["id"] not in seen], stamp)  # from added searches

    # Note which roles are still listed, and forget the ones that have not been for a
    # long time, so the state cannot grow without end. Nothing is forgotten on a run
    # where a company could not be read.
    today = now.date().isoformat()
    for role_id in roles:
        seen[role_id]["listed"] = today
    if all(search.company in checked for search in config.searches):
        forget_before = (now - timedelta(days=FORGET_AFTER_DAYS)).date().isoformat()
        for role_id, entry in list(seen.items()):
            if (entry.get("listed") or entry.get("first_seen") or today)[:10] < forget_before:
                del seen[role_id]

    state.pop("search_url", None)  # replaced by "searches"
    state.update(
        # A search of a company that could not be read keeps the standing it had.
        searches=[s.key for s in config.searches if s.company in checked or s.key in watched],
        last_count=len(roles),
    )
    for company in checked:
        company_health(state, company).update(
            last_success=stamp, consecutive_failures=0, last_error=None, failure_warned_at=None
        )
    state.setdefault("started_at", stamp)
    if outbox:
        state["last_message_at"] = stamp


def record_failure(config: Config, state: dict, company: str, problem: str, now: datetime, dry_run: bool) -> None:
    """Note that one company could not be read, and warn once that has happened enough. Does not save."""
    health = company_health(state, company)
    failures = int(health.get("consecutive_failures") or 0) + 1
    log.error("%s check failed (%d in a row): %s", company, failures, problem)
    stamp = now.isoformat(timespec="seconds")
    health.update(consecutive_failures=failures, last_error=problem, last_failure=stamp)

    warned_at = health.get("failure_warned_at")
    reminder_due = not warned_at or now - datetime.fromisoformat(warned_at) >= FAILURE_REMINDER
    if failures >= config.failure_alert_after and reminder_due:
        text = (
            f"<b>{esc(company)} job alerts are not working.</b>\n"
            f"The last {failures} checks could not read its job listings, so new roles there would be missed.\n"
            f"Latest problem: {esc(problem)}"
        )
        if dry_run:
            log.info("Would send:\n%s", text)
        else:
            try:
                send_telegram(config, text)
                health["failure_warned_at"] = stamp
            except NotifyError as error:
                log.error("Could not send the warning either (%s)", error)


def run(config: Config, dry_run: bool = False) -> int:
    try:
        state = load_state(config)
    except Exception as error:  # unreadable or corrupt file, or an unreachable table
        # Starting over silently would hide new roles, so stop instead.
        where = f"table {config.state_table}" if config.state_table else f"file {config.state_file}"
        log.error("Cannot read the saved state in %s (%s). Fix or remove it, then run again.", where, error)
        return EXIT_STATE
    now = datetime.now(timezone.utc)
    _page_cache.clear()
    _rate_limit_waited[0] = 0

    # Each company is read on its own, so trouble with one site does not hold back the other.
    watched = watched_searches(state)
    roles: dict[str, dict] = {}
    checked: list[str] = []
    failed: dict[str, str] = {}
    for company in dict.fromkeys(search.company for search in config.searches):
        searches = [search for search in config.searches if search.company == company]
        last = company_health(state, company).get("last_success")
        try:
            roles.update(fetch_roles(searches, watched, datetime.fromisoformat(last) if last else None, now))
            checked.append(company)
        except CheckError as error:
            failed[company] = str(error)

    for company, problem in failed.items():
        record_failure(config, state, company, problem, now, dry_run)
    sent = True
    if checked:
        try:
            record_success(config, state, roles, checked, now, dry_run)
        except NotifyError as error:
            # Only the roles whose message was delivered are noted, so the next run sends the rest.
            log.error("Could not send the Telegram message (%s). The next run will retry.", error)
            sent = False
    if not dry_run:
        save_state(config, state)
    if not sent:
        return EXIT_NOTIFY
    return EXIT_SITE if failed else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Send a Telegram message when a new role appears on Apple's, NVIDIA's, Amazon's, "
        "Microsoft AI's, the OpenAI Foundation's or Anthropic's careers site."
    )
    parser.add_argument("--dry-run", action="store_true", help="check, but send nothing and save nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    load_env_file(Path(__file__).resolve().with_name(".env"))
    return run(Config.from_env(), dry_run=args.dry_run)


def lambda_handler(event, context):
    """Entry point on AWS Lambda.

    The schedule sends an empty event. {"dry_run": true} checks without sending or
    saving, and {"test_message": true} only sends a test message.

    A site that cannot be read is reported on Telegram by run(), so that still counts
    as a finished run here. Problems Telegram cannot report (the state or Telegram
    itself being out of reach) raise instead, which AWS records as a failed run and
    the alarm in aws/template.yaml can pass on.
    """
    logging.getLogger().setLevel(logging.INFO)  # Lambda installs its own log handler
    event = event if isinstance(event, dict) else {}
    config = Config.from_env()
    if event.get("test_message"):
        send_telegram(config, "Test message from the AWS copy of your job alert. It can reach Telegram.")
        return {"sent": True}
    dry_run = bool(event.get("dry_run"))
    code = run(config, dry_run=dry_run)
    if code in (EXIT_STATE, EXIT_NOTIFY) and not dry_run:
        raise RuntimeError(
            "the saved state could not be read" if code == EXIT_STATE else "Telegram could not be reached"
        )
    return {"exit_code": code}


if __name__ == "__main__":
    sys.exit(main())
