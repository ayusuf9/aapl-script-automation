#!/usr/bin/env python3
"""Send a Telegram message when a new role appears in an Apple careers search.

Each run reads the searches listed in DEFAULT_SEARCHES below, compares the roles
they list with the ones recorded in the state file, and sends one Telegram message
for any role it has not seen before. The first run only records what is already
listed, and so does the first run after a search is added.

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
"""

from __future__ import annotations

import argparse
import gzip
import html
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
    # RECENT_DAYS days before the previous check. The address must sort by newest.
    recent_only: bool = False

    @property
    def key(self) -> str:
        """Identifies this search in the saved state."""
        if not self.title and not self.title_words and not self.recent_only:
            return self.url
        key = f"{self.url} | title={self.title.lower()} | recent_only={self.recent_only}"
        if self.title_words:
            key += " | words=" + ",".join(word.lower() for word in self.title_words)
        return key

    @property
    def label(self) -> str:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.url).query).get("search", [""])[0]
        name = query.strip().strip('"') or "all roles"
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


_SEARCH = "https://jobs.apple.com/en-us/search?search={}&sort=newest&location=united-states-USA+london-LND"
DEFAULT_SEARCHES = [
    # "Data Scientist" anywhere in the listing.
    Search(_SEARCH.format("%22Data+Scientist%22")),
    Search(_SEARCH.format("%22Research+Scientist%22"), title="research scientist"),
    # Apple matches the phrase in descriptions too, which gives about 900 results,
    # so this one is filtered by title and only its newest pages are read.
    Search(_SEARCH.format("%22Machine+Learning%22"), title="machine learning", recent_only=True),
    # Titles with both "AI" and "Engineer", such as "AI Application Engineer".
    Search(_SEARCH.format("AI"), title_words=("AI", "Engineer"), recent_only=True),
]
PAGE_SIZE = 20  # rows Apple returns per results page
MAX_PAGES = 10  # a search that grows past this is treated as broken, not walked
RECENT_DAYS = 7  # how far back a recent_only search reads
MAX_RECENT_PAGES = 25  # the most pages a recent_only search reads in one check
POSTED_FORMAT = "%b %d, %Y"  # how Apple writes a posting date, e.g. "Dec 19, 2026"
PAUSE_BETWEEN_PAGES = 1.5  # seconds, to stay gentle on Apple's site
HTTP_TIMEOUT = 30  # seconds
HTTP_ATTEMPTS = 3
RETRY_PAUSE = 5  # seconds, multiplied by the attempt number
USER_AGENT = "apple-jobs-alert/1.0 (personal job-alert script)"
TELEGRAM_API = "https://api.telegram.org"
TELEGRAM_MESSAGE_LIMIT = 3500  # Telegram allows 4096 characters; leave headroom
FAILURE_REMINDER = timedelta(hours=24)  # repeat the "not working" warning this often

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
            if search.recent_only and "sort=newest" not in search.url:
                raise SystemExit(f"A recent_only search must have sort=newest in its address: {search.url}")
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


# --- Reading Apple's search results -------------------------------------------------


def page_url(search_url: str, page: int) -> str:
    """Return the search URL for one results page, leaving the rest of the query as written."""
    parts = urllib.parse.urlsplit(search_url)
    query = [item for item in parts.query.split("&") if item and not item.startswith("page=")]
    if page > 1:
        query.append(f"page={page}")
    return urllib.parse.urlunsplit(parts._replace(query="&".join(query)))


def http_get(url: str) -> str:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "text/html", "Accept-Encoding": "gzip"}
    )
    wanted = urllib.parse.urlsplit(url)
    problem = "unknown error"
    for attempt in range(1, HTTP_ATTEMPTS + 1):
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
        except Exception as error:  # network trouble, timeouts, truncated or corrupt responses
            problem = f"{type(error).__name__}: {error}"
        else:
            arrived = (landed.netloc + landed.path).rstrip("/").lower()
            if arrived != (wanted.netloc + wanted.path).rstrip("/").lower():
                raise CheckError(f"the search URL now redirects to {landed.netloc}{landed.path}")
            return body.decode("utf-8", errors="replace")
        if attempt < HTTP_ATTEMPTS:
            time.sleep(RETRY_PAUSE * attempt)
    raise CheckError(f"could not load the results page ({problem})")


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


def fetch_search(search: Search, roles: dict[str, dict], alert: bool, since: date | None) -> None:
    """Add the roles one search lists to roles. Rows posted before since are left out."""
    parts = urllib.parse.urlsplit(search.url)
    locale = parts.path.strip("/").split("/")[0]
    site = f"{parts.scheme}://{parts.netloc}/{locale}"
    page = 1
    while True:
        rows, total = parse_results(http_get(page_url(search.url, page)))
        if page == 1 and not rows:
            # A broken filter also returns nothing, and these searches have always had
            # results, so an empty page means something is wrong, not "no roles".
            raise CheckError(f"the search for {search.label} returned no results at all")
        if not search.recent_only and total > MAX_PAGES * PAGE_SIZE:
            raise CheckError(
                f"the search for {search.label} now returns {total} results, far more than "
                "expected, so it may no longer be matching the exact phrase"
            )
        finished = not rows or page * PAGE_SIZE >= total
        for row in rows:
            if since and posted_on(row) < since:
                finished = True  # results are sorted newest first, so the rest are older still
            elif search.keeps(str(row.get("postingTitle") or "")):
                add_row(roles, row, site, alert)
        if finished:
            return
        if search.recent_only and page >= MAX_RECENT_PAGES:
            log.warning("Stopped reading %s after %d pages", search.label, page)
            return
        page += 1
        time.sleep(PAUSE_BETWEEN_PAGES)


def fetch_roles(
    searches: list[Search], watched: set[str], last_success: datetime | None, now: datetime
) -> dict[str, dict]:
    """Read every search and return the roles they list, keyed by position ID.

    watched holds the keys of the searches that earlier runs already read.
    """
    roles: dict[str, dict] = {}
    for number, search in enumerate(searches):
        if number:
            time.sleep(PAUSE_BETWEEN_PAGES)
        already = search.key in watched
        since = None
        if search.recent_only:
            # Counting back from the previous check means nothing posted between two
            # checks is skipped, however long the gap between them was.
            since = ((last_success if already and last_success else now) - timedelta(days=RECENT_DAYS)).date()
        fetch_search(search, roles, already, since)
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
    detail = " · ".join(part for part in (role["team"], ", ".join(role["locations"])) if part)
    if detail:
        lines.append(esc(detail))
    if role["posted"]:
        lines.append(f"Posted {esc(role['posted'])}")
    return "\n".join(lines)


def pack(blocks: list[str], limit: int = TELEGRAM_MESSAGE_LIMIT) -> list[str]:
    """Join blocks with blank lines into as few messages as fit Telegram's size limit."""
    messages, current = [], ""
    for block in blocks:
        if current and len(current) + 2 + len(block) > limit:
            messages.append(current)
            current = block
        else:
            current = f"{current}\n\n{block}" if current else block
    if current:
        messages.append(current)
    return messages


def alert_messages(new_roles: list[dict]) -> list[str]:
    count = len(new_roles)
    header = "<b>New Apple role</b>" if count == 1 else f"<b>{count} new Apple roles</b>"
    return pack([header] + [role_block(role) for role in new_roles])


def search_links(searches: list[Search]) -> str:
    return ", ".join(f'<a href="{esc(search.url)}">{esc(search.label)}</a>' for search in searches)


def listed(count: int) -> str:
    return "The 1 role listed" if count == 1 else f"The {count} roles listed"


def start_message(config: Config, role_count: int) -> str:
    return (
        "<b>Apple job alerts are on.</b>\n"
        f"Watching: {search_links(config.searches)}.\n"
        f"{listed(role_count)} right now {'is' if role_count == 1 else 'are'} recorded. "
        "You'll get a message here when a new one appears."
    )


def added_message(added: list[Search], role_count: int) -> str:
    return (
        "<b>Apple job alerts now watch more.</b>\n"
        f"Added: {search_links(added)}.\n"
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


def heartbeat_due(config: Config, state: dict, now: datetime) -> bool:
    last = state.get("last_message_at") or state.get("started_at")
    if config.heartbeat_days <= 0 or not last:
        return False
    return now - datetime.fromisoformat(last) >= timedelta(days=config.heartbeat_days)


# --- One run -------------------------------------------------------------------------


def record_success(config: Config, state: dict, roles: dict[str, dict], now: datetime, dry_run: bool) -> int:
    seen = state.get("seen") or {}
    first_run = not state.get("started_at")
    watched = watched_searches(state)
    added = [search for search in config.searches if search.key not in watched]
    unseen = [role for position_id, role in roles.items() if position_id not in seen]
    new_roles = [role for role in unseen if role["alert"]]  # the rest come only from added searches

    outbox: list[tuple[str, bool]] = []  # (text, send silently)
    if first_run:
        # Record what is already listed instead of announcing every role at once.
        outbox.append((start_message(config, len(roles)), False))
        log.info("%d roles listed; recording them as the starting point", len(roles))
    else:
        log.info("%d roles listed, %d new", len(roles), len(new_roles))
        if state.get("failure_warned_at"):
            outbox.append(
                ("<b>Apple job alerts are working again.</b>\nThe search results can be read once more.", False)
            )
        if new_roles:
            outbox += [(text, False) for text in alert_messages(new_roles)]
        if added:
            quiet = len(unseen) - len(new_roles)
            outbox.append((added_message(added, quiet), False))
            log.info("%d search(es) added; recording their %d roles as the starting point", len(added), quiet)
        elif not outbox and heartbeat_due(config, state, now):
            outbox.append(("Still watching Apple's job listings. Nothing new has appeared.", True))

    for text, silent in outbox:
        if dry_run:
            log.info("Would send%s:\n%s", " silently" if silent else "", text)
        else:
            send_telegram(config, text, silent)
    if dry_run:
        return 0

    # Roles are marked as seen only after their message was delivered, so a failed
    # send is retried on the next run instead of being lost.
    stamp = now.isoformat(timespec="seconds")
    for role in unseen:
        seen[role["id"]] = {"title": role["title"], "first_seen": stamp}
    state.pop("search_url", None)  # replaced by "searches"
    state.update(
        seen=seen,
        searches=[search.key for search in config.searches],
        last_success=stamp,
        last_count=len(roles),
        consecutive_failures=0,
        last_error=None,
        failure_warned_at=None,
    )
    state.setdefault("started_at", stamp)
    if outbox:
        state["last_message_at"] = stamp
    save_state(config, state)
    return 0


def record_failure(config: Config, state: dict, problem: str, now: datetime, dry_run: bool) -> int:
    failures = int(state.get("consecutive_failures") or 0) + 1
    log.error("Check failed (%d in a row): %s", failures, problem)
    stamp = now.isoformat(timespec="seconds")
    state.update(consecutive_failures=failures, last_error=problem, last_failure=stamp)

    warned_at = state.get("failure_warned_at")
    reminder_due = not warned_at or now - datetime.fromisoformat(warned_at) >= FAILURE_REMINDER
    if failures >= config.failure_alert_after and reminder_due:
        text = (
            "<b>Apple job alerts are not working.</b>\n"
            f"The last {failures} checks could not read the search results, so new roles would be missed.\n"
            f"Latest problem: {esc(problem)}"
        )
        if dry_run:
            log.info("Would send:\n%s", text)
        else:
            try:
                send_telegram(config, text)
                state["failure_warned_at"] = stamp
            except NotifyError as error:
                log.error("Could not send the warning either (%s)", error)
    if not dry_run:
        save_state(config, state)
    return 1


def run(config: Config, dry_run: bool = False) -> int:
    try:
        state = load_state(config)
    except Exception as error:  # unreadable or corrupt file, or an unreachable table
        # Starting over silently would hide new roles, so stop instead.
        where = f"table {config.state_table}" if config.state_table else f"file {config.state_file}"
        log.error("Cannot read the saved state in %s (%s). Fix or remove it, then run again.", where, error)
        return 2
    now = datetime.now(timezone.utc)

    try:
        last = state.get("last_success")
        roles = fetch_roles(
            config.searches, watched_searches(state), datetime.fromisoformat(last) if last else None, now
        )
    except CheckError as error:
        return record_failure(config, state, str(error), now, dry_run)

    try:
        return record_success(config, state, roles, now, dry_run)
    except NotifyError as error:
        log.error("Could not send the Telegram message (%s). Nothing was saved, so the next run will retry.", error)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Send a Telegram message when a new role appears in an Apple careers search."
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
    """
    logging.getLogger().setLevel(logging.INFO)  # Lambda installs its own log handler
    event = event if isinstance(event, dict) else {}
    config = Config.from_env()
    if event.get("test_message"):
        send_telegram(config, "Test message from the AWS copy of your Apple job alert. It can reach Telegram.")
        return {"sent": True}
    return {"exit_code": run(config, dry_run=bool(event.get("dry_run")))}


if __name__ == "__main__":
    sys.exit(main())
