"""Offline tests for check_apple_jobs.py. Nothing here touches the network.

Run them from the project folder:  python3 -m unittest discover tests
"""

import email.message
import gzip
import html
import io
import json
import logging
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_apple_jobs as jobs  # noqa: E402

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
APPLE = "https://jobs.apple.com/en-us/search?search={}&sort=newest&location=united-states-USA"
NVIDIA = "https://jobs.nvidia.com/careers?location={}&sort_by=timestamp"
AMAZON = "https://atoz.amazon/en-us/jobs/search?q={}&loc=CA%2C+United+States&distance=50"

DS = jobs.Search(APPLE.format("%22Data+Scientist%22"))
ML = jobs.Search(APPLE.format("%22Machine+Learning%22"), title="machine learning", recent_only=True)
AI = jobs.Search(APPLE.format("AI"), title_words=("AI", "Engineer"), recent_only=True)
NV = [
    jobs.Search(NVIDIA.format(country), recent_only=True, **title_filter)
    for country in ("United+States", "United+Kingdom")
    for title_filter in (
        {"title": "Data Scientist"},
        {"title": "Research Scientist"},
        {"title": "Machine Learning"},
        {"title_words": ("AI", "Engineer")},
    )
]
AZ_DS = jobs.Search(AMAZON.format("data+scientist"), title="Data Scientist")
AZ_AI = jobs.Search(AMAZON.format("AI+engineer"), title_words=("AI", "Engineer"))
AZ_ML = jobs.Search(AMAZON.format("machine+learning"), title="Machine Learning", recent_only=True)
AZ = [AZ_DS, AZ_AI, AZ_ML]
MICROSOFT_AI = "https://microsoft.ai/careers/?q={}#join-the-team"
US_UK = ("united-states", "united-kingdom")
MS_DS = jobs.Search(MICROSOFT_AI.format("Data+Scientist"), title="Data Scientist", countries=US_UK)
MS_ML = jobs.Search(MICROSOFT_AI.format("Machine+Learning"), title="Machine Learning", countries=US_UK)
MS_AI = jobs.Search(MICROSOFT_AI.format("AI+Engineer"), title_words=("AI", "Engineer"), countries=US_UK)
MS = [MS_DS, MS_ML, MS_AI]
FOUNDATION = "https://openaifoundation.org/careers#open-roles"
OF_DS = jobs.Search(FOUNDATION, title="Data Scientist", countries=US_UK)
OF_ML = jobs.Search(FOUNDATION, title="Machine Learning", countries=US_UK)
OF_AI = jobs.Search(FOUNDATION, title_words=("AI", "Engineer"), countries=US_UK)
OF = [OF_DS, OF_ML, OF_AI]
ANTHROPIC = "https://www.anthropic.com/careers/jobs"
AN_DS = jobs.Search(ANTHROPIC, title="Data Scientist", countries=US_UK)
AN_ML = jobs.Search(ANTHROPIC, title="Machine Learning", countries=US_UK)
AN_AI = jobs.Search(ANTHROPIC, title_words=("AI", "Engineer"), countries=US_UK)
AN = [AN_DS, AN_ML, AN_AI]


def setUpModule():
    logging.disable(logging.CRITICAL)  # the failures staged here would fill the output with log lines


def tearDownModule():
    logging.disable(logging.NOTSET)


class Clock(datetime):
    """Stands in for datetime inside the script, so a test decides what time it is."""

    current = NOW

    @classmethod
    def now(cls, tz=None):
        return cls.current


def apple_row(position_id, title, days_ago=0, city="Cupertino"):
    return {
        "positionId": str(position_id),
        "postingTitle": title,
        "postingDate": (Clock.current - timedelta(days=days_ago)).strftime("%b %d, %Y"),
        "transformedPostingTitle": "the-role",
        "team": {"teamName": "Hardware"},
        "locations": [{"name": city}],
    }


def nvidia_row(position_id, title, days_ago=0, places=("US, CA, Santa Clara",)):
    day = (Clock.current - timedelta(days=days_ago)).replace(hour=0, minute=0, second=0, microsecond=0)
    return {
        "id": position_id,
        "name": title,
        "postedTs": int(day.timestamp()),
        "locations": list(places),
        "department": "Research",
    }


def amazon_row(position_id, title, days_ago=0, places=("San Francisco, California, USA",)):
    day = Clock.current - timedelta(days=days_ago)
    return {
        "id_icims": str(position_id),
        "title": title,
        "posted_date": f"{day:%B} {day.day:2d}, {day.year}",  # Amazon pads a one-digit day with a space
        "job_category": "Data Science",
        "locations": [json.dumps({"normalizedLocation": place, "location": "US"}) for place in places],
    }


def ms_row(position_id, title, places=("redmond-united-states",), discipline="engineering"):
    return f"""<li data-job data-job-id="{position_id}"
        data-title="{html.escape(title)}"
        data-regions="{','.join(places)}"
        data-discipline="{discipline}" class="row">
        <div><h4><a href="https://microsoft.ai/careers/job/{position_id}/the-role/">{html.escape(title)}</a></h4>
        <span><span title="Somewhere">Multiple locations<span>: somewhere</span></span></span></div>
        <div><button type="button" disabled data-filter-tag="discipline">{discipline}</button></div>
      </li>"""


def ms_page(rows, count=None):
    count = len(rows) if count is None else count
    options = [
        ("discipline", "all", "All"),
        ("discipline", "engineering", "Engineering"),
        ("discipline", "research-modeling", "Research &amp; Modeling"),
        ("region", "all", "All"),
        ("region", "redmond-united-states", "Redmond, United States"),
        ("region", "london-united-kingdom", "London, United Kingdom"),
        ("region", "zurich-switzerland", "Zurich, Switzerland"),
    ]
    filters = "".join(
        f'<li><input type="radio" data-{kind}-filter value="{value}" data-title="{name}" checked="checked" /></li>'
        for kind, value, name in options
    )
    half = len(rows) // 2 or len(rows)
    return (
        f'<html><a href="/">Home</a><block-careers><ul>{filters}</ul>'
        f"<p data-results-counter>\n {count} jobs across all disciplines in all locations\n</p>"
        f'<div data-jobs-list><section data-jobs-section="ai"><ul>{"".join(rows[:half])}</ul></section>'
        f'<section data-jobs-section="health"><ul>{"".join(rows[half:])}</ul></section></div>'
        '</block-careers><a href="/privacy">Privacy</a></html>'
    )


def of_place(city="San Francisco", country="United States"):
    return {"location": city, "address": {"postalAddress": {"addressCountry": country}} if country else None}


def of_row(position_id, title, days_ago=0, places=(("San Francisco", "United States"),)):
    day = Clock.current - timedelta(days=days_ago)
    first, *others = [of_place(*place) for place in places]
    return dict(
        first,
        id=str(position_id),
        title=title,
        department="AI Resilience",
        team="Other team",
        publishedAt=f"{day:%Y-%m-%d}T05:44:14.388+00:00",
        isListed=True,
        secondaryLocations=others,
    )


def an_row(position_id, title, place="San Francisco, CA", days_ago=0):
    day = Clock.current - timedelta(days=days_ago)
    return {
        "id": position_id,
        "title": title,
        "location": {"name": place},
        "first_published": f"{day:%Y-%m-%d}T15:21:40-05:00",
        "updated_at": "2027-01-01T00:00:00-05:00",
        "absolute_url": f"https://job-boards.greenhouse.io/anthropic/jobs/{position_id}",
    }


def an_feed(rows):
    return json.dumps(
        {"departments": [{"name": "Sales", "jobs": []}, {"name": "AI Research & Engineering", "jobs": rows}]}
    )


class AlertCase(unittest.TestCase):
    """Runs the script against made-up Apple, NVIDIA, Amazon, Microsoft AI, OpenAI Foundation and Anthropic listings and a made-up Telegram."""

    def setUp(self):
        Clock.current = NOW
        self.apple = {}  # search text -> rows, newest first
        self.nvidia = {}  # location -> rows, newest first
        self.amazon = {}  # search words -> rows, newest first
        self.microsoft = []  # rows of the one careers page
        self.foundation = []  # rows of the one feed
        self.anthropic = []  # rows of the one feed
        self.apple_page_size, self.nvidia_page_size, self.amazon_page_size = 20, 10, 100
        self.down = set()  # hosts that answer "too many requests"
        self.raw = {}  # host -> a page to return as it is
        self.requests = []
        self.sent = []  # (text, silent)
        self.sends_that_work = None  # None means all of them
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.state_file = Path(self.folder.name) / "state.json"
        jobs._last_request.clear()
        for patcher in (
            mock.patch.object(jobs, "http_get", self.fake_get),
            mock.patch.object(jobs, "send_telegram", self.fake_send),
            mock.patch.object(jobs, "datetime", Clock),
            mock.patch.object(jobs.time, "sleep", lambda seconds: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_get(self, url, accept="text/html"):
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
        if parts.netloc in self.down:
            raise jobs.CheckError("could not load the results page (HTTP 429)")
        if parts.netloc == "jobs.nvidia.com":
            self.assertEqual(parts.path, "/api/pcsx/search")
            self.assertEqual((accept, query["sort_by"], query["domain"]), ("application/json", ["timestamp"], ["nvidia.com"]))
            location, start = query["location"][0], int(query["start"][0])
            self.requests.append((location, start))
            if parts.netloc in self.raw:
                return self.raw[parts.netloc]
            rows = self.nvidia[location]
            return json.dumps({"data": {"positions": rows[start : start + self.nvidia_page_size], "count": len(rows)}})
        if parts.netloc == "www.amazon.jobs":
            self.assertEqual(parts.path, "/en/search.json")
            asked = (accept, query["sort"], query["normalized_country_code[]"], query["normalized_state_name[]"])
            self.assertEqual(asked, ("application/json", ["recent"], ["USA"], ["California"]))
            words, offset = query["base_query"][0], int(query["offset"][0])
            self.requests.append((words, offset))
            if parts.netloc in self.raw:
                return self.raw[parts.netloc]
            rows = self.amazon[words]
            size = min(int(query["result_limit"][0]), self.amazon_page_size)
            return json.dumps({"error": None, "hits": len(rows), "jobs": rows[offset : offset + size]})
        if parts.netloc == "microsoft.ai":
            self.assertEqual((url, accept), ("https://microsoft.ai/careers/", "text/html"))
            self.requests.append(("microsoft.ai", 1))
            return self.raw.get(parts.netloc) or ms_page(self.microsoft)
        if parts.netloc == "api.ashbyhq.com":
            self.assertEqual((parts.path, accept), ("/posting-api/job-board/openai-foundation", "application/json"))
            self.requests.append(("foundation", 1))
            return self.raw.get(parts.netloc) or json.dumps({"jobs": self.foundation, "apiVersion": "1"})
        if parts.netloc == "boards-api.greenhouse.io":
            self.assertEqual((parts.path, accept), ("/v1/boards/anthropic/departments", "application/json"))
            self.requests.append(("anthropic", 1))
            return self.raw.get(parts.netloc) or an_feed(self.anthropic)
        self.assertEqual(parts.netloc, "jobs.apple.com")
        name, page = query["search"][0].strip('"'), int(query.get("page", ["1"])[0])
        self.requests.append((name, page))
        if parts.netloc in self.raw:
            return self.raw[parts.netloc]
        rows = self.apple[name]
        shown = rows[(page - 1) * self.apple_page_size : page * self.apple_page_size]
        payload = {"loaderData": {"search": {"searchResults": shown, "totalRecords": len(rows)}}}
        return "<script>window.__staticRouterHydrationData = JSON.parse(" + json.dumps(json.dumps(payload)) + ");</script>"

    def fake_send(self, config, text, silent=False):
        if self.sends_that_work is not None:
            if self.sends_that_work == 0:
                raise jobs.NotifyError("Telegram is down")
            self.sends_that_work -= 1
        self.sent.append((text, silent))

    def check(self, searches, dry_run=False, failure_alert_after=3):
        """Run one check. Returns (exit code, the messages it sent)."""
        config = jobs.Config(
            token="TOKEN",
            chat_id="CHAT",
            searches=list(searches),
            state_file=self.state_file,
            state_table="",
            heartbeat_days=7,
            failure_alert_after=failure_alert_after,
        )
        before = len(self.sent)
        self.requests.clear()
        code = jobs.run(config, dry_run=dry_run)
        return code, [text for text, _ in self.sent[before:]]

    def later(self, **gap):
        Clock.current += timedelta(**gap)

    def state(self):
        return json.loads(self.state_file.read_text(encoding="utf-8"))


class FirstRunAndAlerts(AlertCase):
    def test_first_run_records_roles_and_sends_one_start_message(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A"), apple_row(2, "Data Scientist B")]
        code, sent = self.check([DS])
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("Job alerts are on.", sent[0])
        self.assertIn("The 2 roles listed right now are recorded", sent[0])
        self.assertEqual(set(self.state()["seen"]), {"1", "2"})

    def test_a_new_role_is_alerted_once(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.check([DS])
        self.later(hours=3)
        self.assertEqual(self.check([DS]), (0, []))
        self.apple["Data Scientist"].insert(0, apple_row(3, "Data Scientist <Maps>", city="Seattle"))
        code, sent = self.check([DS])
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("<b>New Apple role</b>", sent[0])
        self.assertIn('<a href="https://jobs.apple.com/en-us/details/3/the-role">Data Scientist &lt;Maps&gt;</a>', sent[0])
        self.assertIn("Hardware · Seattle", sent[0])
        self.assertIn("Posted Dec 20, 2026", sent[0])
        self.assertEqual(self.check([DS]), (0, []))

    def test_a_role_in_two_cities_is_one_alert_with_both(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.check([DS])
        self.apple["Data Scientist"] = [
            apple_row(5, "Data Scientist B", city="Cupertino"),
            apple_row(5, "Data Scientist B", city="London"),
        ] + self.apple["Data Scientist"]
        _, sent = self.check([DS])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].count("<a href"), 1)
        self.assertIn("Cupertino, London", sent[0])

    def test_several_new_roles_share_one_message_by_company(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.nvidia["United States"] = [nvidia_row(10, "Data Scientist, Ads")]
        self.nvidia["United Kingdom"] = [nvidia_row(11, "Software Engineer")]
        self.check([DS] + NV)
        self.later(hours=3)
        self.apple["Data Scientist"] = [apple_row(2, "Data Scientist B"), apple_row(3, "Data Scientist C")] + self.apple["Data Scientist"]
        self.nvidia["United States"].insert(0, nvidia_row(12, "Senior Data Scientist", places=("US, CA, Santa Clara", "US, TX, Austin")))
        code, sent = self.check([DS] + NV)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("<b>2 new Apple roles</b>", sent[0])
        self.assertIn("<b>New NVIDIA role</b>", sent[0])
        self.assertIn('<a href="https://jobs.nvidia.com/careers/job/12">Senior Data Scientist</a>', sent[0])
        self.assertIn("Research · US, CA, Santa Clara; US, TX, Austin", sent[0])
        self.assertIn("nvidia:12", self.state()["seen"])

    def test_dry_run_sends_nothing_and_saves_nothing(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.check([DS])
        saved = self.state_file.read_bytes()
        self.apple["Data Scientist"].insert(0, apple_row(2, "Data Scientist B"))
        self.assertEqual(self.check([DS], dry_run=True), (0, []))
        self.assertEqual(self.state_file.read_bytes(), saved)
        _, sent = self.check([DS])
        self.assertEqual(len(sent), 1)

    def test_quiet_week_sends_one_silent_note(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.check([DS])
        self.later(days=6)
        self.assertEqual(self.check([DS])[1], [])
        self.later(days=2)
        self.assertEqual(self.check([DS])[1], ["Still watching the job listings. Nothing new has appeared."])
        self.assertTrue(self.sent[-1][1], "the note is sent silently")
        self.later(days=1)
        self.assertEqual(self.check([DS])[1], [])


class ReadingApple(AlertCase):
    def test_title_filter_keeps_only_matching_titles(self):
        self.apple["Machine Learning"] = [apple_row(1, "Machine Learning Engineer")]
        self.check([ML])
        self.apple["Machine Learning"] = [
            apple_row(2, "Senior MACHINE LEARNING Researcher"),
            apple_row(3, "Software Engineer"),  # mentions the phrase only in its description
        ] + self.apple["Machine Learning"]
        _, sent = self.check([ML])
        self.assertEqual(len(sent), 1)
        self.assertIn("Senior MACHINE LEARNING Researcher", sent[0])
        self.assertNotIn("Software Engineer", sent[0])

    def test_title_words_must_all_be_whole_words(self):
        self.apple["AI"] = [apple_row(1, "AI Engineer")]
        self.check([AI])
        self.apple["AI"] = [
            apple_row(2, "AI Application Engineer"),
            apple_row(3, "Engineer, Generative AI"),
            apple_row(4, "AIML Engineer"),
            apple_row(5, "AI Engineering Manager"),
            apple_row(6, "Retail Specialist"),
        ] + self.apple["AI"]
        _, sent = self.check([AI])
        self.assertEqual(sorted(self.state()["seen"]), ["1", "2", "3"])
        self.assertIn("<b>2 new Apple roles</b>", sent[0])

    def test_a_full_search_reads_every_page(self):
        self.apple["Data Scientist"] = [apple_row(n, f"Data Scientist {n}") for n in range(45)]
        self.check([DS])
        self.assertEqual(self.requests, [("Data Scientist", 1), ("Data Scientist", 2), ("Data Scientist", 3)])
        self.assertEqual(len(self.state()["seen"]), 45)

    def test_a_recent_search_stops_at_the_first_older_row(self):
        self.apple["Machine Learning"] = [apple_row(n, f"Machine Learning {n}", days_ago=1) for n in range(25)] + [
            apple_row(100 + n, f"Machine Learning old {n}", days_ago=30) for n in range(35)
        ]
        self.check([ML])
        self.assertEqual(self.requests, [("Machine Learning", 1), ("Machine Learning", 2)])
        self.assertEqual(len(self.state()["seen"]), 25)

    def test_a_smaller_page_size_loses_no_rows(self):
        self.apple_page_size = 8
        self.apple["Data Scientist"] = [apple_row(n, f"Data Scientist {n}") for n in range(20)]
        self.check([DS])
        self.assertEqual(len(self.state()["seen"]), 20)

    def test_problems_with_the_page_count_as_a_failed_check(self):
        cases = {
            "no results at all": lambda: self.apple.update({"Data Scientist": []}),
            "far more than expected": lambda: self.apple.update(
                {"Data Scientist": [apple_row(n, f"Data Scientist {n}") for n in range(201)]}
            ),
            "no longer contains the data": lambda: self.raw.update({"jobs.apple.com": "<html>redesigned</html>"}),
            "unexpected shape": lambda: self.raw.update(
                {"jobs.apple.com": 'x __staticRouterHydrationData = JSON.parse("{}");'}
            ),
        }
        for problem, arrange in cases.items():
            with self.subTest(problem):
                self.setUp()
                arrange()
                code, sent = self.check([DS])
                self.assertEqual((code, sent), (jobs.EXIT_SITE, []))
                health = self.state()["companies"]["Apple"]
                self.assertEqual(health["consecutive_failures"], 1)
                self.assertIn(problem, health["last_error"])


class ReadingNvidia(AlertCase):
    def test_each_page_is_requested_once_for_all_title_filters(self):
        self.nvidia["United States"] = [nvidia_row(n, f"Data Scientist {n}") for n in range(25)]
        self.nvidia["United Kingdom"] = [nvidia_row(100 + n, f"AI Research Engineer {n}") for n in range(3)]
        self.check(NV)
        self.assertEqual(
            self.requests, [("United States", 0), ("United States", 10), ("United States", 20), ("United Kingdom", 0)]
        )
        self.assertEqual(len(self.state()["seen"]), 28)

    def test_reading_stops_after_a_page_with_nothing_recent(self):
        self.nvidia["United Kingdom"] = [nvidia_row(999, "Machine Learning Engineer")]
        self.nvidia["United States"] = [nvidia_row(n, f"Data Scientist {n}", days_ago=1) for n in range(12)] + [
            nvidia_row(100 + n, f"Data Scientist old {n}", days_ago=20) for n in range(30)
        ]
        self.check(NV)
        self.assertEqual(self.requests[:3], [("United States", 0), ("United States", 10), ("United States", 20)])
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(len(self.state()["seen"]), 13)

    def test_a_smaller_page_size_loses_no_rows(self):
        self.nvidia_page_size = 5
        self.nvidia["United States"] = [nvidia_row(n, f"Data Scientist {n}") for n in range(12)]
        self.nvidia["United Kingdom"] = [nvidia_row(50, "Data Scientist UK")]
        self.check(NV)
        self.assertEqual(len(self.state()["seen"]), 13)

    def test_title_filters_and_role_ids(self):
        self.nvidia["United States"] = [nvidia_row(1, "Data Scientist")]
        self.nvidia["United Kingdom"] = [nvidia_row(2, "Research Scientist, Robotics", places=("UK, Cambridge",))]
        self.check(NV)
        self.later(hours=3)
        self.nvidia["United States"] = [
            nvidia_row(3, "AI Factory Mechanical Engineer"),
            nvidia_row(4, "Senior Software Engineer, Machine Learning"),
            nvidia_row(5, "Hardware Engineer"),
            nvidia_row(6, "AI Engineering Program Manager"),
        ] + self.nvidia["United States"]
        _, sent = self.check(NV)
        self.assertEqual(sorted(self.state()["seen"]), ["nvidia:1", "nvidia:2", "nvidia:3", "nvidia:4"])
        self.assertIn("<b>2 new NVIDIA roles</b>", sent[0])

    def test_problems_with_the_feed_count_as_a_failed_check(self):
        cases = {
            "no results at all": lambda: self.nvidia.update({"United States": [], "United Kingdom": []}),
            "unexpected shape": lambda: self.raw.update({"jobs.nvidia.com": "{}"}),
            "not in the expected format": lambda: self.nvidia.update(
                {"United States": [{"id": 1, "name": "Data Scientist"}], "United Kingdom": []}
            ),
        }
        for problem, arrange in cases.items():
            with self.subTest(problem):
                self.setUp()
                arrange()
                code, sent = self.check(NV)
                self.assertEqual((code, sent), (jobs.EXIT_SITE, []))
                self.assertIn(problem, self.state()["companies"]["NVIDIA"]["last_error"])


class ReadingAmazon(AlertCase):
    def start(self):
        self.amazon["data scientist"] = [amazon_row(1, "Data Scientist II")]
        self.amazon["AI engineer"] = [amazon_row(2, "Software Engineer, AI Agents")]
        self.amazon["machine learning"] = [amazon_row(3, "Machine Learning Engineer")]
        self.check(AZ)
        self.later(hours=3)

    def test_the_feed_address_for_a_search(self):
        self.assertEqual(
            jobs.amazon_api_url(AZ_DS.url, 100),
            "https://www.amazon.jobs/en/search.json?base_query=data+scientist"
            "&normalized_country_code%5B%5D=USA&normalized_state_name%5B%5D=California"
            "&sort=recent&result_limit=100&offset=100",
        )

    def test_title_filters_role_ids_and_the_alert(self):
        self.start()
        self.assertEqual(sorted(self.state()["seen"]), ["amazon:1", "amazon:2", "amazon:3"])
        places = ("Culver City, California, USA", "Seattle, Washington, USA", "Seattle, Washington, USA")
        self.amazon["data scientist"] = [
            amazon_row(10, "Data Engineer II"),  # the search is loose; the title decides
            amazon_row(11, "Sr. Applied Scientist, Data"),
            amazon_row(12, "Senior Data Scientist, Prime Video", days_ago=11, places=places),
        ] + self.amazon["data scientist"]
        self.amazon["AI engineer"].insert(0, amazon_row(13, "AI Engineering Manager"))
        code, sent = self.check(AZ)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("<b>New Amazon role</b>", sent[0])
        self.assertIn(
            '<a href="https://atoz.amazon/en-us/jobs/job/12">Senior Data Scientist, Prime Video</a>', sent[0]
        )
        self.assertIn("Data Science · Culver City, California, USA; Seattle, Washington, USA\n", sent[0])
        self.assertIn("Posted Dec 09, 2026", sent[0], "the feed wrote December  9 with two spaces")
        self.assertEqual(sorted(self.state()["seen"]), ["amazon:1", "amazon:12", "amazon:2", "amazon:3"])
        self.later(hours=3)
        self.assertEqual(self.check(AZ), (0, []))

    def test_a_role_two_searches_list_is_one_alert(self):
        self.start()
        both = amazon_row(20, "Machine Learning Data Scientist")
        self.amazon["data scientist"].insert(0, both)
        self.amazon["machine learning"].insert(0, both)
        _, sent = self.check(AZ)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].count("<a href"), 1)

    def test_one_request_per_search_when_the_results_fit(self):
        self.start()
        self.check(AZ)
        self.assertEqual(self.requests, [("data scientist", 0), ("AI engineer", 0), ("machine learning", 0)])

    def test_a_smaller_page_size_loses_no_rows(self):
        self.amazon_page_size = 7
        self.amazon["data scientist"] = [amazon_row(n, f"Data Scientist {n}") for n in range(20)]
        self.check([AZ_DS])
        self.assertEqual(self.requests, [("data scientist", 0), ("data scientist", 7), ("data scientist", 14)])
        self.assertEqual(len(self.state()["seen"]), 20)

    def test_a_big_search_reads_its_newest_two_pages_and_skips_old_postings(self):
        # Amazon orders by creation date, so an old posting date can sit above a new one.
        self.amazon["machine learning"] = (
            [amazon_row(1, "Machine Learning Engineer, old date", days_ago=300)]
            + [amazon_row(2, "Machine Learning Engineer")]
            + [amazon_row(100 + n, "Software Engineer") for n in range(148)]
            + [amazon_row(3, "Machine Learning Scientist", days_ago=13)]  # on the second page
            + [amazon_row(300 + n, "Software Engineer") for n in range(60)]
            + [amazon_row(4, "Machine Learning Engineer, third page")]
        )
        self.check([AZ_ML])
        self.assertEqual(self.requests, [("machine learning", 0), ("machine learning", 100)])
        self.assertEqual(sorted(self.state()["seen"]), ["amazon:2", "amazon:3"])
        self.later(hours=3)
        self.amazon["machine learning"][5:5] = [
            amazon_row(5, "Machine Learning Engineer, reopened", days_ago=200),
            amazon_row(6, "Machine Learning Engineer, new"),
        ]
        _, sent = self.check([AZ_ML])
        self.assertEqual(len(sent), 1)
        self.assertIn("Machine Learning Engineer, new", sent[0])
        self.assertNotIn("reopened", sent[0])

    def test_a_full_search_that_grows_too_big_is_a_failed_check(self):
        self.amazon["data scientist"] = [amazon_row(n, f"Data Scientist {n}") for n in range(201)]
        code, sent = self.check([AZ_DS])
        self.assertEqual((code, sent), (jobs.EXIT_SITE, []))
        self.assertIn("now returns 201 results", self.state()["companies"]["Amazon"]["last_error"])
        self.assertEqual(self.requests, [("data scientist", 0)])

    def test_problems_with_the_feed_count_as_a_failed_check(self):
        row = amazon_row(1, "Data Scientist")
        feed = lambda **reply: self.raw.update({"www.amazon.jobs": json.dumps(reply)})  # noqa: E731
        cases = {
            "no results at all": lambda: self.amazon.update({"data scientist": []}),
            "unexpected shape": lambda: self.raw.update({"www.amazon.jobs": "{}"}),
            "unexpected shape (TypeError": lambda: feed(error=None, hits=5, jobs=None),
            "it reported search failed": lambda: feed(error="search failed", hits=0, jobs=[]),
            "not in the expected format (KeyError": lambda: feed(error=None, hits=1, jobs=[{"title": "Data Scientist"}]),
            "not in the expected format (ValueError": lambda: feed(
                error=None, hits=1, jobs=[dict(row, posted_date="1 day ago")]
            ),
            "not in the expected format (TypeError": lambda: feed(error=None, hits=1, jobs=["Data Scientist"]),
        }
        for problem, arrange in cases.items():
            with self.subTest(problem):
                self.setUp()
                arrange()
                code, sent = self.check([AZ_DS])
                self.assertEqual((code, sent), (jobs.EXIT_SITE, []))
                self.assertIn(problem, self.state()["companies"]["Amazon"]["last_error"])

    def test_locations_in_any_form_the_feed_uses(self):
        self.assertEqual(
            jobs.amazon_locations({"locations": ['{"location": "US, CA, Irvine"}', "Remote", 7, None]}),
            ["US, CA, Irvine", "Remote"],
        )
        self.assertEqual(jobs.amazon_locations({"locations": [], "normalized_location": "Seattle"}), ["Seattle"])
        self.assertEqual(jobs.amazon_locations({}), [])


class ReadingMicrosoftAI(AlertCase):
    def start(self):
        self.microsoft = [ms_row(1, "Applied AI Engineer, Health"), ms_row(2, "Pre-Training")]
        self.assertEqual(self.check(MS)[0], 0)
        self.later(hours=3)

    def test_title_filters_role_ids_and_the_alert(self):
        self.start()
        self.assertEqual(sorted(self.state()["seen"]), ["microsoft-ai:1"], "filters with no matches are fine")
        self.microsoft += [
            ms_row(10, "AI Engineering Manager"),
            ms_row(11, "Software Engineer, Post Training"),
            ms_row(12, "Data Scientist, R&D", ("london-united-kingdom", "zurich-switzerland"), "research-modeling"),
        ]
        code, sent = self.check(MS)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertEqual(
            sent[0],
            '<b>New Microsoft AI role</b>\n\n<a href="https://microsoft.ai/careers/job/12/the-role/">'
            "Data Scientist, R&amp;D</a>\nResearch &amp; Modeling · London, United Kingdom; Zurich, Switzerland",
        )
        self.assertEqual(sorted(self.state()["seen"]), ["microsoft-ai:1", "microsoft-ai:12"])
        self.later(hours=3)
        self.assertEqual(self.check(MS), (0, []))

    def test_only_roles_with_a_place_in_a_watched_country(self):
        self.microsoft = [
            ms_row(1, "Data Scientist", ("united-states",)),
            ms_row(2, "Data Scientist", ("cambridge-united-kingdom",)),
            ms_row(3, "Data Scientist", ("bangalore", "redmond-united-states")),
            ms_row(4, "Data Scientist", ("bangalore",)),
            ms_row(5, "Data Scientist", ("zurich-switzerland", "remote-emea")),
            ms_row(6, "Data Scientist", ("disunited-states",)),
        ]
        self.check([MS_DS])
        self.assertEqual(sorted(self.state()["seen"]), ["microsoft-ai:1", "microsoft-ai:2", "microsoft-ai:3"])

    def test_no_country_filter_keeps_every_place(self):
        self.microsoft = [ms_row(1, "Data Scientist", ("bangalore",))]
        self.check([jobs.Search(MICROSOFT_AI.format("Data+Scientist"), title="Data Scientist")])
        self.assertEqual(sorted(self.state()["seen"]), ["microsoft-ai:1"])

    def test_a_role_two_searches_keep_is_one_alert_from_one_request(self):
        self.start()
        self.microsoft.append(ms_row(20, "Machine Learning Data Scientist"))
        _, sent = self.check(MS)
        self.assertEqual(self.requests, [("microsoft.ai", 1)])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].count("<a href"), 1)

    def test_missing_names_and_relative_links(self):
        row = ms_row(1, "Data Scientist", ("austin-united-states",), "").replace("https://microsoft.ai", "")
        (parsed,) = jobs.parse_microsoft_ai(ms_page([row]))
        self.assertEqual(parsed["locations"], ["Austin United States"])
        self.assertEqual(parsed["team"], "")
        self.assertEqual(parsed["url"], "https://microsoft.ai/careers/job/1/the-role/")

    def test_problems_with_the_page_count_as_a_failed_check(self):
        row = ms_row(1, "Data Scientist")
        cases = {
            "no roles at all": "<html>Maintenance</html>",
            "no longer says how many": ms_page([row]).replace("data-results-counter", ""),
            "gives 2 as its role count, but 1 found": ms_page([row], count=2),
            "(no id)": ms_page([ms_row("", "Data Scientist")]),
            "(no title)": ms_page([ms_row(1, "")]),
            "(no regions)": ms_page([ms_row(1, "Data Scientist", ())]),
            "(no url)": ms_page([row.replace("href=", "data-href=")]),
        }
        for problem, page in cases.items():
            with self.subTest(problem):
                self.setUp()
                self.raw["microsoft.ai"] = page
                code, sent = self.check([MS_DS])
                self.assertEqual((code, sent), (jobs.EXIT_SITE, []))
                self.assertIn(problem, self.state()["companies"]["Microsoft AI"]["last_error"])

    def test_failing_does_not_hold_back_the_others(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.microsoft = [ms_row(1, "Data Scientist")]
        self.check([DS, MS_DS])
        self.later(hours=3)
        self.down.add("microsoft.ai")
        self.apple["Data Scientist"].insert(0, apple_row(2, "Data Scientist B"))
        code, sent = self.check([DS, MS_DS], failure_alert_after=1)
        self.assertEqual((code, len(sent)), (jobs.EXIT_SITE, 2))
        self.assertTrue(any("Microsoft AI job alerts are not working." in text for text in sent))
        self.assertTrue(any("Data Scientist B" in text for text in sent))


class ReadingOpenAIFoundation(AlertCase):
    def start(self):
        self.foundation = [of_row(1, "AI Deployment Engineer"), of_row(2, "Accountant")]
        self.assertEqual(self.check(OF)[0], 0)
        self.later(hours=3)

    def test_title_filters_role_ids_and_the_alert(self):
        self.start()
        self.assertEqual(sorted(self.state()["seen"]), ["openai-foundation:1"])
        self.foundation += [
            of_row(10, "Technical Program Officer, AI Emergency Preparedness"),
            of_row(11, "Data Scientist, AI Resilience", days_ago=2),
            dict(of_row(12, "Data Scientist, hidden"), isListed=False),
        ]
        code, sent = self.check(OF)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertEqual(
            sent[0],
            '<b>New OpenAI Foundation role</b>\n\n'
            '<a href="https://openaifoundation.org/careers/data-scientist-ai-resilience-11">'
            "Data Scientist, AI Resilience</a>\nAI Resilience · San Francisco\nPosted Dec 18, 2026",
        )
        self.later(hours=3)
        self.assertEqual(self.check(OF), (0, []))

    def test_country_filter(self):
        self.foundation = [
            of_row(1, "Data Scientist"),
            of_row(2, "Data Scientist", places=(("Dublin", "Ireland"), ("London", "United Kingdom"))),
            of_row(3, "Data Scientist", places=(("Remote", None),)),
            of_row(4, "Data Scientist", places=(("Austin", "USA"),)),
            of_row(5, "Data Scientist", places=(("Dublin", "Ireland"), ("Tokyo", "Japan"))),
        ]
        self.check([OF_DS])
        self.assertEqual(sorted(self.state()["seen"]), [f"openai-foundation:{n}" for n in (1, 2, 3, 4)])

    def test_a_role_two_searches_keep_is_one_alert_from_one_request(self):
        self.start()
        places = (("London", "United Kingdom"), ("Paris", "France"), ("London", "United Kingdom"))
        self.foundation.append(of_row(20, "Machine Learning Data Scientist", places=places))
        _, sent = self.check(OF)
        self.assertEqual(self.requests, [("foundation", 1)])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].count("<a href"), 1)
        self.assertIn("AI Resilience · London, Paris\n", sent[0])

    def test_problems_with_the_feed_count_as_a_failed_check(self):
        row = of_row(1, "Data Scientist")
        feed = lambda rows: json.dumps({"jobs": rows})  # noqa: E731
        cases = {
            "no roles at all": feed([]),
            "unexpected shape": "{}",
            "unexpected shape (TypeError": feed(None),
            "not in the expected format (KeyError": feed([{"title": "Data Scientist"}]),
            "not in the expected format (ValueError": feed([dict(row, publishedAt=None)]),
            "not in the expected format (TypeError": feed(["Data Scientist"]),
        }
        for problem, page in cases.items():
            with self.subTest(problem):
                self.setUp()
                self.raw["api.ashbyhq.com"] = page
                code, sent = self.check([OF_DS])
                self.assertEqual((code, sent), (jobs.EXIT_SITE, []))
                self.assertIn(problem, self.state()["companies"]["OpenAI Foundation"]["last_error"])

    def test_failing_does_not_hold_back_the_others(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.foundation = [of_row(1, "Data Scientist")]
        self.check([DS, OF_DS])
        self.later(hours=3)
        self.down.add("api.ashbyhq.com")
        self.apple["Data Scientist"].insert(0, apple_row(2, "Data Scientist B"))
        code, sent = self.check([DS, OF_DS], failure_alert_after=1)
        self.assertEqual((code, len(sent)), (jobs.EXIT_SITE, 2))
        self.assertTrue(any("OpenAI Foundation job alerts are not working." in text for text in sent))
        self.assertTrue(any("Data Scientist B" in text for text in sent))


class ReadingAnthropic(AlertCase):
    def start(self):
        self.anthropic = [an_row(1, "Applied AI Engineer"), an_row(2, "Account Executive")]
        self.assertEqual(self.check(AN)[0], 0)
        self.later(hours=3)

    def test_title_filters_role_ids_and_the_alert(self):
        self.start()
        self.assertEqual(sorted(self.state()["seen"]), ["anthropic:1"])
        place = "New York City, NY; New York City, NY | Seattle, WA; San Francisco, CA"
        self.anthropic += [an_row(10, "Research Engineer, Pretraining"), an_row(11, " Data  Scientist, Growth ", place, 4)]
        code, sent = self.check(AN)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertEqual(
            sent[0],
            '<b>New Anthropic role</b>\n\n<a href="https://job-boards.greenhouse.io/anthropic/jobs/11">'
            "Data Scientist, Growth</a>\n"
            "AI Research &amp; Engineering · New York City, NY; Seattle, WA; San Francisco, CA\n"
            "Posted Dec 16, 2026",
        )
        self.later(hours=3)
        self.assertEqual(self.check(AN), (0, []))

    def test_country_of_each_kind_of_place(self):
        cases = {
            "San Francisco, CA": "united-states",
            "Washington, DC": "united-states",
            "Lubbock, Texas": "united-states",
            "Remote-Friendly (Travel Required), United States": "united-states",
            "San Francisco, CA, New York City, NY": "united-states",
            "London, UK": "united-kingdom",
            "London, United Kingdom": "united-kingdom",
            "Dublin, IE": "ie",
            "Ontario, CAN": "can",
            "Singapore": "singapore",
            "Remote-Friendly (Travel-Required)": "",
            "": "",
        }
        for place, country in cases.items():
            with self.subTest(place):
                self.assertEqual(jobs.anthropic_country(place), country)

    def test_country_filter(self):
        places = ["London, UK", "Paris, France | Seattle, WA", "Remote-Friendly", "Paris, France",
                  "Remote-Friendly | Tokyo, Japan"]
        self.anthropic = [an_row(n, "Data Scientist", place) for n, place in enumerate(places, 1)]
        self.check([AN_DS])
        self.assertEqual(sorted(self.state()["seen"]), ["anthropic:1", "anthropic:2", "anthropic:3"])

    def test_a_role_two_searches_keep_is_one_alert_from_one_request(self):
        self.start()
        self.anthropic.append(an_row(20, "Machine Learning Data Scientist"))
        _, sent = self.check(AN)
        self.assertEqual(self.requests, [("anthropic", 1)])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].count("<a href"), 1)

    def test_a_role_without_department_or_date(self):
        self.start()
        row = dict(an_row(5, "Data Scientist"), first_published=None)
        self.raw["boards-api.greenhouse.io"] = json.dumps({"departments": [{"name": "No Department", "jobs": [row]}]})
        _, sent = self.check(AN)
        self.assertTrue(sent[0].endswith("</a>\nSan Francisco, CA"))

    def test_problems_with_the_feed_count_as_a_failed_check(self):
        row = an_row(1, "Data Scientist")
        cases = {
            "no roles at all": an_feed([]),
            "unexpected shape": "{}",
            "unexpected shape (TypeError": an_feed(None),
            "not in the expected format (KeyError": an_feed([{"title": "Data Scientist"}]),
            "not in the expected format (ValueError": an_feed([dict(row, first_published="yesterday")]),
            "not in the expected format (TypeError": an_feed(["Data Scientist"]),
        }
        for problem, page in cases.items():
            with self.subTest(problem):
                self.setUp()
                self.raw["boards-api.greenhouse.io"] = page
                code, sent = self.check([AN_DS])
                self.assertEqual((code, sent), (jobs.EXIT_SITE, []))
                self.assertIn(problem, self.state()["companies"]["Anthropic"]["last_error"])

    def test_failing_does_not_hold_back_the_others(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.anthropic = [an_row(1, "Data Scientist")]
        self.check([DS, AN_DS])
        self.later(hours=3)
        self.down.add("boards-api.greenhouse.io")
        self.apple["Data Scientist"].insert(0, apple_row(2, "Data Scientist B"))
        code, sent = self.check([DS, AN_DS], failure_alert_after=1)
        self.assertEqual((code, len(sent)), (jobs.EXIT_SITE, 2))
        self.assertTrue(any("Anthropic job alerts are not working." in text for text in sent))
        self.assertTrue(any("Data Scientist B" in text for text in sent))


class AddingSearches(AlertCase):
    def test_anthropic_is_recorded_quietly_then_alerts(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.check([DS])
        self.later(hours=3)
        self.anthropic = [an_row(1, "AI Engineer")]
        code, sent = self.check([DS] + AN)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("Job alerts now watch more.", sent[0])
        self.assertIn(f'Anthropic: <a href="{ANTHROPIC}">Data Scientist (in the title)</a>', sent[0])
        self.assertEqual(sorted(self.state()["seen"]), ["1", "anthropic:1"])
        self.later(hours=3)
        self.anthropic.append(an_row(2, "Data Scientist, Models"))
        code, sent = self.check([DS] + AN)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("<b>New Anthropic role</b>", sent[0])

    def test_openai_foundation_is_recorded_quietly_then_alerts(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.check([DS])
        self.later(hours=3)
        self.foundation = [of_row(1, "AI Engineer")]
        code, sent = self.check([DS] + OF)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("Job alerts now watch more.", sent[0])
        self.assertIn(f'OpenAI Foundation: <a href="{FOUNDATION}">Data Scientist (in the title)</a>', sent[0])
        self.assertEqual(sorted(self.state()["seen"]), ["1", "openai-foundation:1"])
        self.later(hours=3)
        self.foundation.append(of_row(2, "Data Scientist, Models"))
        code, sent = self.check([DS] + OF)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("<b>New OpenAI Foundation role</b>", sent[0])

    def test_microsoft_ai_is_recorded_quietly_then_alerts(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.check([DS])
        self.later(hours=3)
        self.microsoft = [ms_row(1, "AI Engineer")]
        code, sent = self.check([DS] + MS)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("Job alerts now watch more.", sent[0])
        self.assertIn(f'Microsoft AI: <a href="{jobs.esc(MS_DS.url)}">Data Scientist (in the title)</a>', sent[0])
        self.assertIn("The 1 role listed there right now is recorded", sent[0])
        self.assertEqual(sorted(self.state()["seen"]), ["1", "microsoft-ai:1"])
        self.later(hours=3)
        # This filter matched nothing when it was added, and still alerts now.
        self.microsoft.append(ms_row(2, "Data Scientist, Models"))
        code, sent = self.check([DS] + MS)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("<b>New Microsoft AI role</b>", sent[0])
        self.assertIn("Data Scientist, Models", sent[0])

    def test_amazon_is_recorded_quietly_then_alerts(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.nvidia["United States"] = [nvidia_row(1, "Data Scientist")]
        self.nvidia["United Kingdom"] = [nvidia_row(2, "Data Scientist UK")]
        self.check([DS] + NV)
        before = self.state()["seen"]
        self.later(hours=3)
        self.amazon["data scientist"] = [amazon_row(1, "Data Scientist II"), amazon_row(9, "Data Engineer")]
        self.amazon["AI engineer"] = [amazon_row(2, "Software Engineer, AI Agents")]
        self.amazon["machine learning"] = [amazon_row(3, "Machine Learning Engineer")]
        code, sent = self.check([DS] + NV + AZ)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("Job alerts now watch more.", sent[0])
        self.assertIn("Amazon: ", sent[0])
        self.assertIn(f'<a href="{jobs.esc(AZ_DS.url)}">Data Scientist (in the title)</a>', sent[0])
        self.assertIn("The 3 roles listed there right now are recorded", sent[0])
        seen = self.state()["seen"]
        self.assertEqual(sorted(seen), ["1", "amazon:1", "amazon:2", "amazon:3", "nvidia:1", "nvidia:2"])
        for role_id, entry in before.items():
            self.assertEqual(seen[role_id]["first_seen"], entry["first_seen"])
        self.later(hours=3)
        self.amazon["data scientist"].insert(0, amazon_row(4, "Data Scientist, Alexa"))
        code, sent = self.check([DS] + NV + AZ)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("<b>New Amazon role</b>", sent[0])
        self.assertIn("Data Scientist, Alexa", sent[0])

    def test_an_added_search_is_recorded_quietly_then_alerts(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.check([DS])
        self.later(hours=3)
        self.apple["Data Scientist"].insert(0, apple_row(2, "Data Scientist B"))
        self.apple["Machine Learning"] = [apple_row(20 + n, f"Machine Learning {n}") for n in range(3)]
        code, sent = self.check([DS, ML])
        self.assertEqual((code, len(sent)), (0, 2))
        self.assertIn("Data Scientist B", sent[0])
        self.assertNotIn("Machine Learning", sent[0])
        self.assertIn("Job alerts now watch more.", sent[1])
        self.assertIn("Machine Learning (in the title)", sent[1])
        self.assertIn("The 3 roles listed there right now are recorded", sent[1])
        self.later(hours=3)
        self.apple["Machine Learning"].insert(0, apple_row(30, "Machine Learning Lead"))
        _, sent = self.check([DS, ML])
        self.assertEqual(len(sent), 1)
        self.assertIn("Machine Learning Lead", sent[0])

    def test_a_new_company_that_fails_its_first_check_is_recorded_later(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.check([DS])
        self.later(hours=3)
        self.nvidia["United States"] = [nvidia_row(1, "Data Scientist")]
        self.nvidia["United Kingdom"] = [nvidia_row(2, "Data Scientist UK")]
        self.down.add("jobs.nvidia.com")
        self.assertEqual(self.check([DS] + NV), (jobs.EXIT_SITE, []))
        self.down.clear()
        self.later(hours=3)
        code, sent = self.check([DS] + NV)
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("Job alerts now watch more.", sent[0])
        self.assertIn("NVIDIA", sent[0])
        self.assertIn("The 2 roles listed", sent[0])

    def test_state_written_by_the_first_version_is_carried_over(self):
        old = {
            "search_url": DS.url,
            "seen": {"1": {"title": "Data Scientist A", "first_seen": "2026-12-19T15:00:00+00:00"}},
            "started_at": "2026-12-16T15:00:00+00:00",
            "last_message_at": "2026-12-19T15:00:00+00:00",
            "last_success": "2026-12-20T03:00:00+00:00",
            "consecutive_failures": 0,
        }
        self.state_file.write_text(json.dumps(old), encoding="utf-8")
        self.apple["Data Scientist"] = [apple_row(2, "Data Scientist B"), apple_row(1, "Data Scientist A")]
        code, sent = self.check([DS])
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("Data Scientist B", sent[0])
        state = self.state()
        self.assertEqual(state["searches"], [DS.key])
        self.assertNotIn("search_url", state)
        self.assertNotIn("last_success", state)
        self.assertEqual(state["companies"]["Apple"]["consecutive_failures"], 0)


class WhenASiteFails(AlertCase):
    def start(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.nvidia["United States"] = [nvidia_row(1, "Data Scientist")]
        self.nvidia["United Kingdom"] = [nvidia_row(2, "Data Scientist UK")]
        self.check([DS] + NV)
        self.later(hours=3)

    def test_one_site_failing_does_not_hold_back_the_other(self):
        self.start()
        self.down.add("jobs.nvidia.com")
        self.apple["Data Scientist"].insert(0, apple_row(2, "Data Scientist B"))
        code, sent = self.check([DS] + NV)
        self.assertEqual((code, len(sent)), (jobs.EXIT_SITE, 1))
        self.assertIn("Data Scientist B", sent[0])
        health = self.state()["companies"]
        self.assertEqual(health["NVIDIA"]["consecutive_failures"], 1)
        self.assertEqual(health["Apple"]["consecutive_failures"], 0)

    def test_amazon_failing_does_not_hold_back_the_others_and_gets_its_own_warning(self):
        self.start()
        self.amazon["data scientist"] = [amazon_row(1, "Data Scientist II")]
        searches = [DS] + NV + [AZ_DS]
        self.check(searches)
        self.later(hours=3)
        self.down.add("www.amazon.jobs")
        self.apple["Data Scientist"].insert(0, apple_row(2, "Data Scientist B"))
        code, sent = self.check(searches, failure_alert_after=2)
        self.assertEqual((code, len(sent)), (jobs.EXIT_SITE, 1))
        self.assertIn("Data Scientist B", sent[0])
        self.later(hours=3)
        self.nvidia["United States"].insert(0, nvidia_row(5, "Data Scientist, Chips"))
        code, sent = self.check(searches, failure_alert_after=2)
        self.assertEqual((code, len(sent)), (jobs.EXIT_SITE, 2))
        self.assertTrue(any("Data Scientist, Chips" in text for text in sent))
        self.assertTrue(any("Amazon job alerts are not working." in text for text in sent))
        health = self.state()["companies"]
        self.assertEqual(
            [health[company]["consecutive_failures"] for company in ("Apple", "NVIDIA", "Amazon")], [0, 0, 2]
        )
        self.down.clear()
        self.later(hours=3)
        self.amazon["data scientist"].insert(0, amazon_row(2, "Data Scientist, Outage"))
        code, sent = self.check(searches, failure_alert_after=2)
        self.assertEqual(code, 0)
        self.assertTrue(any("Data Scientist, Outage" in text for text in sent))
        self.assertTrue(any("Amazon job alerts are working again." in text for text in sent))

    def test_warning_after_enough_failures_then_a_daily_reminder_then_recovery(self):
        self.start()
        self.down.add("jobs.nvidia.com")
        self.assertEqual(self.check([DS] + NV, failure_alert_after=2)[1], [])
        self.later(hours=3)
        _, sent = self.check([DS] + NV, failure_alert_after=2)
        self.assertEqual(len(sent), 1)
        self.assertIn("NVIDIA job alerts are not working.", sent[0])
        self.assertIn("The last 2 checks", sent[0])
        self.assertIn("HTTP 429", sent[0])
        self.later(hours=3)
        self.assertEqual(self.check([DS] + NV, failure_alert_after=2)[1], [], "no repeat within a day")
        self.later(hours=22)
        self.assertEqual(len(self.check([DS] + NV, failure_alert_after=2)[1]), 1, "reminder after a day")
        self.down.clear()
        self.later(hours=3)
        code, sent = self.check([DS] + NV, failure_alert_after=2)
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("NVIDIA job alerts are working again.", sent[0])
        self.assertEqual(self.state()["companies"]["NVIDIA"]["consecutive_failures"], 0)

    def test_roles_posted_during_an_outage_are_alerted_afterwards(self):
        self.start()
        self.down.add("jobs.nvidia.com")
        for _ in range(5):
            self.check([DS] + NV)
            self.later(days=1)
        self.down.clear()
        # Posted four days ago: outside a plain three-day look-back, but after the last good check.
        self.nvidia["United States"].insert(0, nvidia_row(9, "Data Scientist, Outage", days_ago=4))
        _, sent = self.check([DS] + NV)
        self.assertTrue(any("Data Scientist, Outage" in text for text in sent))


class WhenTelegramFails(AlertCase):
    def test_a_failed_send_is_retried_on_the_next_check(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.check([DS])
        self.later(hours=3)
        self.apple["Data Scientist"].insert(0, apple_row(2, "Data Scientist B"))
        self.sends_that_work = 0
        self.assertEqual(self.check([DS]), (jobs.EXIT_NOTIFY, []))
        self.assertNotIn("2", self.state()["seen"])
        self.sends_that_work = None
        code, sent = self.check([DS])
        self.assertEqual((code, len(sent)), (0, 1))
        self.assertIn("Data Scientist B", sent[0])

    def test_a_failure_part_way_repeats_no_role(self):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.check([DS])
        self.later(hours=3)
        new = [apple_row(100 + n, f"Data Scientist, a fairly long team name {n}") for n in range(60)]
        self.apple["Data Scientist"] = new + self.apple["Data Scientist"]
        self.sends_that_work = 1
        code, first = self.check([DS])
        self.assertEqual((code, len(first)), (jobs.EXIT_NOTIFY, 1))
        delivered = first[0].count("<a href")
        self.assertTrue(0 < delivered < 60)
        self.assertEqual(len(self.state()["seen"]), 1 + delivered)
        self.sends_that_work = None
        code, rest = self.check([DS])
        self.assertEqual(code, 0)
        self.assertEqual(sum(text.count("<a href") for text in rest), 60 - delivered)
        for n in range(60):
            title = f"a fairly long team name {n}<"
            self.assertEqual(sum(text.count(title) for text in first + rest), 1, title)

    def test_every_message_starts_with_a_header_and_fits_the_limit(self):
        roles = [
            {"id": str(n), "company": "Apple", "title": f"Role {n} " + "x" * 80, "team": "T", "posted": "Dec 20, 2026",
             "locations": ["Cupertino"], "url": f"https://example.com/{n}"}
            for n in range(70)
        ]
        batches = jobs.alert_batches(roles)
        self.assertGreater(len(batches), 1)
        self.assertTrue(batches[0][0].startswith("<b>70 new Apple roles</b>"))
        self.assertTrue(all(len(text) <= jobs.TELEGRAM_MESSAGE_LIMIT for text, _ in batches))
        self.assertEqual([role["id"] for _, announced in batches for role in announced], [str(n) for n in range(70)])
        for text, announced in batches:
            self.assertEqual(text.count("<a href"), len(announced))


class ForgettingOldRoles(AlertCase):
    def start(self, searches):
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A"), apple_row(2, "Data Scientist B")]
        self.nvidia["United States"] = [nvidia_row(1, "Data Scientist")]
        self.nvidia["United Kingdom"] = [nvidia_row(2, "Data Scientist UK")]
        self.check(searches)
        self.apple["Data Scientist"].pop()  # role 2 leaves the listing

    def test_a_role_not_listed_for_a_long_time_is_forgotten(self):
        self.start([DS])
        self.later(days=30)
        self.check([DS])
        self.assertEqual(set(self.state()["seen"]), {"1", "2"})
        self.later(days=jobs.FORGET_AFTER_DAYS)
        self.check([DS])
        seen = self.state()["seen"]
        self.assertEqual(set(seen), {"1"})
        self.assertEqual(seen["1"]["listed"], Clock.current.date().isoformat())
        self.assertEqual(seen["1"]["first_seen"][:10], "2026-12-20", "a role still listed keeps its history")

    def test_a_role_that_stays_listed_never_alerts_again(self):
        self.start([DS])
        for _ in range(8):
            self.later(days=30)
            self.assertFalse(any("New Apple role" in text for text in self.check([DS])[1]))
        self.assertIn("1", self.state()["seen"])

    def test_nothing_is_forgotten_while_a_site_cannot_be_read(self):
        self.start([DS] + NV)
        self.later(days=jobs.FORGET_AFTER_DAYS + 30)
        self.down.add("jobs.nvidia.com")
        self.check([DS] + NV)
        self.assertEqual(set(self.state()["seen"]), {"1", "2", "nvidia:1", "nvidia:2"})

    def test_entries_saved_before_this_feature_age_from_when_they_were_first_seen(self):
        old = {
            "started_at": "2026-06-01T00:00:00+00:00",
            "last_message_at": "2026-12-20T00:00:00+00:00",
            "searches": [DS.key],
            "seen": {
                "1": {"title": "Data Scientist A", "first_seen": "2026-06-01T00:00:00+00:00"},
                "7": {"title": "Gone since the summer", "first_seen": "2026-06-01T00:00:00+00:00"},
                "8": {"title": "Gone last week", "first_seen": "2026-12-01T00:00:00+00:00"},
            },
            "companies": {"Apple": {"last_success": "2026-12-20T03:00:00+00:00", "consecutive_failures": 0}},
        }
        self.state_file.write_text(json.dumps(old), encoding="utf-8")
        self.apple["Data Scientist"] = [apple_row(1, "Data Scientist A")]
        self.assertEqual(self.check([DS]), (0, []))
        self.assertEqual(set(self.state()["seen"]), {"1", "8"})


class Settings(unittest.TestCase):
    TELEGRAM = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"}

    def from_env(self, **extra):
        with mock.patch.dict(os.environ, dict(self.TELEGRAM, **extra), clear=True):
            return jobs.Config.from_env()

    def test_the_watched_searches_keep_the_keys_the_saved_state_knows(self):
        # A changed key makes a search look newly added: its roles would be recorded
        # again without alerts. Change these on purpose or not at all.
        apple = "https://jobs.apple.com/en-us/search?search={}&sort=newest&location=united-states-USA+london-LND"
        expected = [
            apple.format("%22Data+Scientist%22"),
            apple.format("%22Research+Scientist%22") + " | title=research scientist | recent_only=False",
            apple.format("%22Machine+Learning%22") + " | title=machine learning | recent_only=True",
            apple.format("AI") + " | title= | recent_only=True | words=ai,engineer",
        ] + [
            f"https://jobs.nvidia.com/careers?location={country}&sort_by=timestamp | {title_filter}"
            for country in ("United+States", "United+Kingdom")
            for title_filter in (
                "title=data scientist | recent_only=True",
                "title=research scientist | recent_only=True",
                "title=machine learning | recent_only=True",
                "title= | recent_only=True | words=ai,engineer",
            )
        ]
        amazon = "https://atoz.amazon/en-us/jobs/search?q={}&loc=CA%2C+United+States&distance=50"
        added = [
            amazon.format("data+scientist") + " | title=data scientist | recent_only=False",
            amazon.format("research+scientist") + " | title=research scientist | recent_only=False",
            amazon.format("AI+engineer") + " | title= | recent_only=False | words=ai,engineer",
            amazon.format("machine+learning") + " | title=machine learning | recent_only=True",
        ]
        microsoft = " | countries=united-states,united-kingdom"
        added += [
            MICROSOFT_AI.format(words) + f" | {title_filter}" + microsoft
            for words, title_filter in (
                ("Data+Scientist", "title=data scientist | recent_only=False"),
                ("Research+Scientist", "title=research scientist | recent_only=False"),
                ("Machine+Learning", "title=machine learning | recent_only=False"),
                ("AI+Engineer", "title= | recent_only=False | words=ai,engineer"),
            )
        ]
        added += [
            f"{page} | {title_filter} | recent_only=False{words}{microsoft}"
            for page in (FOUNDATION, ANTHROPIC)
            for title_filter, words in (
                ("title=data scientist", ""),
                ("title=research scientist", ""),
                ("title=machine learning", ""),
                ("title=", " | words=ai,engineer"),
            )
        ]
        self.assertEqual([search.key for search in self.from_env().searches], expected + added)

    def test_look_back_and_pauses_per_site(self):
        apple, nvidia = jobs.SITES["jobs.apple.com"], jobs.SITES["jobs.nvidia.com"]
        self.assertEqual((apple.recent_days, apple.pause), (7, 1.5))
        self.assertEqual((nvidia.recent_days, nvidia.pause), (3, 3.0))
        amazon = jobs.SITES["atoz.amazon"]
        self.assertEqual((amazon.recent_days, amazon.max_recent_pages, amazon.pause), (14, 2, 2.5))
        self.assertEqual(jobs.SITES["microsoft.ai"].pause, 10.0)

    def test_missing_telegram_settings_stop_the_run(self):
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as stopped:
            jobs.Config.from_env()
        self.assertIn("TELEGRAM_BOT_TOKEN", str(stopped.exception))

    def test_search_url_replaces_the_list_with_one_apple_search(self):
        config = self.from_env(SEARCH_URL=DS.url)
        self.assertEqual([search.key for search in config.searches], [DS.url])

    def test_search_url_cannot_be_an_nvidia_address(self):
        with self.assertRaises(SystemExit) as stopped:
            self.from_env(SEARCH_URL=NVIDIA.format("United+States"))
        self.assertIn("SEARCH_URL can only be an Apple search", str(stopped.exception))

    def test_another_site_is_refused(self):
        with self.assertRaises(SystemExit) as stopped:
            self.from_env(SEARCH_URL="https://example.com/jobs?search=x")
        self.assertIn("Only jobs.apple.com, jobs.nvidia.com, atoz.amazon, microsoft.ai, openaifoundation.org, www.anthropic.com searches", str(stopped.exception))

    def test_search_url_cannot_be_an_amazon_address(self):
        with self.assertRaises(SystemExit) as stopped:
            self.from_env(SEARCH_URL=AZ_DS.url)
        self.assertIn("SEARCH_URL can only be an Apple search", str(stopped.exception))

    def test_an_amazon_search_for_a_place_the_script_does_not_know_is_refused(self):
        elsewhere = jobs.Search("https://atoz.amazon/en-us/jobs/search?q=data+scientist&loc=WA%2C+United+States")
        with mock.patch.object(jobs, "DEFAULT_SEARCHES", [DS, elsewhere]), self.assertRaises(SystemExit) as stopped:
            self.from_env()
        self.assertIn('must have one of these in "loc=": CA, United States', str(stopped.exception))
        self.assertIn("loc=WA", str(stopped.exception))

    def test_a_country_filter_alone_is_part_of_the_key(self):
        page = "https://microsoft.ai/careers/"
        self.assertEqual(jobs.Search(page).key, page)
        self.assertNotEqual(jobs.Search(page, countries=US_UK).key, page)

    def test_microsoft_ai_searches_the_script_would_misread_are_refused(self):
        page = "https://microsoft.ai/careers/"
        cases = {
            "must be on": jobs.Search("https://microsoft.ai/careers/job/1/"),
            "cannot set recent_only": jobs.Search(page, recent_only=True),
            "selected_regions": jobs.Search(page + "?selected_regions=bangalore"),
            "selected_discipline": jobs.Search(page + "?selected_discipline=design"),
            "needs title=": jobs.Search(page + "?q=AI+Engineer"),
            "Write the country": jobs.Search(page, countries=("United States",)),
            "Only a Microsoft AI, OpenAI Foundation or Anthropic search": jobs.Search(DS.url, countries=US_UK),
        }
        for problem, search in cases.items():
            with self.subTest(problem), mock.patch.object(jobs, "DEFAULT_SEARCHES", [search]):
                with self.assertRaises(SystemExit) as stopped:
                    self.from_env()
                self.assertIn(problem, str(stopped.exception))
        with self.assertRaises(SystemExit) as stopped:
            self.from_env(SEARCH_URL=page)
        self.assertIn("SEARCH_URL can only be an Apple search", str(stopped.exception))

    def test_feed_searches_the_script_would_misread_are_refused(self):
        cases = [
            ("must be https://openaifoundation.org/careers", jobs.Search("https://openaifoundation.org/about")),
            ("must be https://openaifoundation.org/careers", jobs.Search(FOUNDATION.replace("#", "?q=AI#"))),
            ("cannot set recent_only", jobs.Search(FOUNDATION, recent_only=True)),
            ("Write the country", jobs.Search(FOUNDATION, countries=("United States",))),
            ("An Anthropic search must be", jobs.Search("https://www.anthropic.com/careers")),
            ("An Anthropic search must be", jobs.Search(ANTHROPIC + "?team=research")),
            ("An Anthropic search cannot set recent_only", jobs.Search(ANTHROPIC, recent_only=True)),
            ("can only use these countries", jobs.Search(ANTHROPIC, countries=("ireland",))),
        ]
        for problem, search in cases:
            with self.subTest(problem), mock.patch.object(jobs, "DEFAULT_SEARCHES", [search]):
                with self.assertRaises(SystemExit) as stopped:
                    self.from_env()
                self.assertIn(problem, str(stopped.exception))

    def test_labels(self):
        self.assertEqual(DS.label, "Data Scientist")
        self.assertEqual(ML.label, "Machine Learning (in the title)")
        self.assertEqual(AI.label, "AI + Engineer (in the title)")
        self.assertEqual(NV[0].label, "Data Scientist (in the title)")
        self.assertEqual(AZ_DS.label, "Data Scientist (in the title)")
        self.assertEqual(AZ_AI.label, "AI + Engineer (in the title)")


class Reply(io.BytesIO):
    """A made-up answer from urlopen."""

    def __init__(self, body, url, headers=None):
        super().__init__(body)
        self.url, self.headers = url, headers or {}

    def geturl(self):
        return self.url


class Fetching(unittest.TestCase):
    URL = "https://jobs.nvidia.com/api/pcsx/search?start=0"

    def setUp(self):
        self.sleeps, self.steps = [], []
        jobs._rate_limit_waited[0] = 0
        jobs._page_cache.clear()
        jobs._last_request.clear()
        for patcher in (
            mock.patch.object(jobs.urllib.request, "urlopen", self.fake_open),
            mock.patch.object(jobs.time, "sleep", self.sleeps.append),
            mock.patch.object(jobs.log, "warning"),
        ):
            self.warning = patcher.start()
            self.addCleanup(patcher.stop)

    def fake_open(self, request, timeout=None):
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step if isinstance(step, Reply) else Reply(step, self.URL)

    def refused(self, code, retry_after=None):
        headers = email.message.Message()
        if retry_after is not None:
            headers["Retry-After"] = retry_after
        return urllib.error.HTTPError(self.URL, code, "refused", headers, None)

    def get(self, steps):
        """Returns True if the page was fetched, False if the script gave up."""
        self.sleeps.clear()
        self.steps[:] = steps
        try:
            return jobs.http_get(self.URL, "application/json") == "ok"
        except jobs.CheckError:
            return False

    def test_waits_between_tries(self):
        rate_limited, busy = self.refused(429), self.refused(503)
        cases = [
            ("no trouble", [b"ok"], True, []),
            ("rate limited once", [rate_limited, b"ok"], True, [30]),
            ("rate limited twice", [rate_limited, rate_limited, b"ok"], True, [30, 60]),
            ("rate limited three times", [rate_limited] * 3, False, [30, 60]),
            ("server error", [busy, busy, b"ok"], True, [5, 10]),
            ("network trouble", [TimeoutError("slow"), b"ok"], True, [5]),
            ("a longer wait the site asks for", [self.refused(429, "45"), b"ok"], True, [45]),
            ("a shorter wait the site asks for", [self.refused(429, "2"), b"ok"], True, [30]),
            ("a wait given as a date", [self.refused(429, "Mon, 21 Dec 2026 15:00:00 GMT"), b"ok"], True, [30]),
        ]
        for name, steps, fetched, sleeps in cases:
            with self.subTest(name):
                jobs._rate_limit_waited[0] = 0
                self.assertEqual((self.get(steps), self.sleeps), (fetched, sleeps))
                self.assertEqual(self.steps, [])

    def test_gives_up_at_once_when_waiting_would_not_help(self):
        cases = [
            ("page not found", [self.refused(404), b"ok"], 0),
            ("the site asks for longer than a run may wait", [self.refused(429, "3600"), b"ok"], 0),
            ("the run's waiting allowance is nearly used up", [self.refused(429), b"ok"], 130),
        ]
        for name, steps, already_waited in cases:
            with self.subTest(name):
                jobs._rate_limit_waited[0] = already_waited
                self.assertFalse(self.get(steps))
                self.assertEqual((self.sleeps, len(self.steps)), ([], 1))

    def test_rate_limit_waits_add_up_across_requests(self):
        self.assertTrue(self.get([self.refused(429), self.refused(429), b"ok"]))
        self.assertEqual(jobs._rate_limit_waited[0], 90)
        self.assertTrue(self.get([self.refused(429), b"ok"]))
        self.assertEqual(jobs._rate_limit_waited[0], 120)
        self.assertFalse(self.get([self.refused(429), self.refused(429), b"ok"]), "30 s left, 60 s needed")

    def test_every_retry_is_logged(self):
        self.assertTrue(self.get([b"ok"]))
        self.warning.assert_not_called()
        self.assertTrue(self.get([self.refused(429), self.refused(429), b"ok"]))
        lines = [call.args[0] % call.args[1:] for call in self.warning.call_args_list]
        self.assertEqual(
            lines,
            [
                "jobs.nvidia.com answered with HTTP 429; trying again in 30 s",
                "jobs.nvidia.com answered with HTTP 429; trying again in 60 s",
            ],
        )

    def test_compressed_pages_are_read(self):
        packed = Reply(gzip.compress(b"ok"), self.URL, {"Content-Encoding": "gzip"})
        self.assertTrue(self.get([packed]))

    def test_a_redirect_to_another_page_is_a_failure(self):
        self.steps[:] = [Reply(b"ok", "https://jobs.nvidia.com/maintenance")]
        with self.assertRaises(jobs.CheckError) as failed:
            jobs.http_get(self.URL)
        self.assertIn("redirects to jobs.nvidia.com/maintenance", str(failed.exception))

    def test_a_page_is_fetched_once_per_run_with_a_pause_between_requests(self):
        other = "https://jobs.nvidia.com/api/pcsx/search?start=10"
        self.steps[:] = [b"ok", Reply(b"more", other)]
        with mock.patch.object(jobs.time, "monotonic", return_value=1000.0):
            self.assertEqual(jobs.get_page(self.URL), "ok")
            self.assertEqual(jobs.get_page(self.URL), "ok")
            self.assertEqual(self.sleeps, [])
            self.assertEqual(jobs.get_page(other), "more")
        self.assertEqual(self.sleeps, [3.0])

    def test_amazon_pages_come_from_its_older_site_with_amazons_pause(self):
        first, second = jobs.amazon_api_url(AZ_DS.url, 0), jobs.amazon_api_url(AZ_DS.url, 100)
        self.steps[:] = [Reply(b"ok", first), Reply(b"more", second)]
        with mock.patch.object(jobs.time, "monotonic", return_value=1000.0):
            self.assertEqual(jobs.get_page(first, "application/json", 2.5), "ok")
            self.assertEqual(jobs.get_page(second, "application/json", 2.5), "more")
        self.assertEqual(self.sleeps, [2.5])

    def test_the_amazon_feed_moving_to_the_new_site_is_a_failure(self):
        self.steps[:] = [Reply(b"<html>", "https://atoz.amazon/en-us/jobs/search")]
        with self.assertRaises(jobs.CheckError) as failed:
            jobs.http_get(jobs.amazon_api_url(AZ_DS.url, 0), "application/json")
        self.assertIn("redirects to atoz.amazon/en-us/jobs/search", str(failed.exception))


class Telegram(unittest.TestCase):
    CONFIG = jobs.Config("SECRET-TOKEN", "CHAT", [], Path("unused"), "", 7, 3)

    def test_a_rejected_message_is_not_retried_and_the_token_is_never_reported(self):
        calls = []

        def refuse(request, timeout=None):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", None, io.BytesIO(b'{"description": "chat not found"}'))

        with mock.patch.object(jobs.urllib.request, "urlopen", refuse), self.assertRaises(jobs.NotifyError) as failed:
            jobs.send_telegram(self.CONFIG, "hello")
        self.assertEqual(len(calls), 1)
        self.assertEqual(str(failed.exception), "HTTP 400 chat not found")

    def test_network_trouble_is_retried_and_the_token_is_hidden(self):
        def fail(request, timeout=None):
            raise OSError(f"cannot reach {request.full_url}")

        with mock.patch.object(jobs.urllib.request, "urlopen", fail), mock.patch.object(jobs.time, "sleep"):
            with self.assertRaises(jobs.NotifyError) as failed:
                jobs.send_telegram(self.CONFIG, "hello")
        self.assertNotIn("SECRET-TOKEN", str(failed.exception))
        self.assertIn("<token>", str(failed.exception))


class OnLambda(unittest.TestCase):
    def handle(self, event, code=0):
        with mock.patch.object(jobs.Config, "from_env", return_value="config"), mock.patch.object(
            jobs, "run", return_value=code
        ) as run, mock.patch.object(jobs, "send_telegram") as send:
            result = jobs.lambda_handler(event, None)
        return result, run, send

    def test_a_scheduled_check_reports_its_result(self):
        result, run, _ = self.handle({})
        self.assertEqual(result, {"exit_code": 0})
        run.assert_called_once_with("config", dry_run=False)

    def test_a_site_that_cannot_be_read_is_still_a_finished_run(self):
        # run() counts these and warns on Telegram, so AWS need not raise an alarm too.
        self.assertEqual(self.handle({}, code=jobs.EXIT_SITE)[0], {"exit_code": 1})

    def test_problems_telegram_cannot_report_fail_the_run(self):
        for code, problem in ((jobs.EXIT_STATE, "state"), (jobs.EXIT_NOTIFY, "Telegram")):
            with self.subTest(problem):
                with self.assertRaises(RuntimeError) as failed:
                    self.handle({}, code=code)
                self.assertIn(problem, str(failed.exception))

    def test_a_no_send_check_never_raises(self):
        result, run, _ = self.handle({"dry_run": True}, code=jobs.EXIT_STATE)
        self.assertEqual(result, {"exit_code": 2})
        run.assert_called_once_with("config", dry_run=True)

    def test_a_test_message_sends_and_checks_nothing(self):
        result, run, send = self.handle({"test_message": True})
        self.assertEqual(result, {"sent": True})
        run.assert_not_called()
        send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
