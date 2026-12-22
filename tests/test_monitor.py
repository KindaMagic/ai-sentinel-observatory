"""Offline tests for Sentinel feed parsing, risk logic and fail-safe status."""
import datetime as dt
import email.utils
import importlib.util
import pathlib
import tempfile
import json
import unittest
from unittest.mock import patch

FILE = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "monitor.py"
spec = importlib.util.spec_from_file_location("monitor", FILE)
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


def rss(title, link="https://openai.com/index/model-oversight/", days_ago=0):
    published = email.utils.format_datetime(
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)
    )
    return ('<rss version="2.0"><channel><item><title>' + title +
            '</title><link>' + link + '</link><pubDate>' + published +
            '</pubDate><description>AI model safety evaluation report</description></item></channel></rss>').encode()



def incident_html(title="Unexpected goal drift during use of an internal model outside its approved safety case", days_ago=0):
    date = (monitor.TODAY - dt.timedelta(days=days_ago)).strftime("%b %d, %Y")
    return (f'<html><a href="/safety-alignment/misalignment-reports/example/">'
            f'<h3>{title}</h3><p>An experimental agent team pursued self-selected goals.</p>'
            f'<span>First posted: {date}</span><span>Last updated: {date}</span>'
            f'</a></html>').encode()

class SentinelTests(unittest.TestCase):
    def test_parser_accepts_recent_official_item(self):
        items = monitor.feed_items(rss("AI model safety incident"))
        self.assertEqual(len(items), 1)

    def test_parser_rejects_unauthorised_link(self):
        self.assertEqual(monitor.feed_items(rss("Safety", link="https://evil.example.com/")), [])

    def test_parser_rejects_old_item(self):
        self.assertEqual(monitor.feed_items(rss("Safety", days_ago=30)), [])

    def test_serious_is_signal_not_confirmed_emergency(self):
        self.assertEqual(monitor.classify({"title": "AI agent unsanctioned action",
                                           "summary": ""}), "serious-keyword")

    def test_generic_risk_word_is_not_itself_an_incident(self):
        self.assertIsNone(monitor.classify({"title": "New model monitoring risks",
                                            "summary": ""}))

    def test_routine_security_improvements_not_misclassified_as_incidents(self):
        self.assertIsNone(monitor.classify({
            "title": "GPT-6.1 helps engineers strengthen code security",
            "summary": "Model agent reviews security risks and proposes fixes"
        }))
        self.assertIsNone(monitor.classify({
            "title": "Securing our frontier model training environment",
            "summary": "Improved containment and high-compute red-teaming"
        }))


    def test_source_leads_persist_without_becoming_critical_incidents(self):
        with tempfile.TemporaryDirectory() as temp:
            inbox = pathlib.Path(temp) / "source-inbox.json"
            data = {
                "checkedAt": "2026-10-28T08:00:00Z",
                "signals": [
                    {"title": "AI agent unsanctioned action", "url": "https://www.aisi.gov.uk/blog/example",
                     "source": "AISI", "publishedAt": "2026-10-27", "flag": "serious-keyword"},
                    {"title": "AI research update", "url": "https://openai.com/news/example",
                     "source": "OpenAI", "publishedAt": "2026-10-27", "flag": "watch-keyword"},
                ],
            }
            with patch.object(monitor, "INBOX", inbox):
                self.assertEqual(monitor.preserve_serious_source_leads(data), 1)
                self.assertEqual(monitor.preserve_serious_source_leads(data), 0)
            saved = json.loads(inbox.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["items"]), 1)
            self.assertEqual(saved["items"][0]["status"], "unverified-source-lead")

    def test_direct_disclosure_is_detected_and_cannot_escalate_past_amber(self):
        with patch.object(monitor, "source_fetch", side_effect=lambda url:
                incident_html() if url == monitor.INCIDENT_INDEX else rss("New model release")):
            report = monitor.generate()
        self.assertEqual(report["riskAssessment"]["level"], "amber")
        self.assertEqual(report["riskAssessment"]["formalPublicRating"], "unassigned")
        self.assertTrue(any("goal drift" in item["title"] for item in report["signals"]))

    def test_unavailable_or_unparseable_index_cannot_produce_green(self):
        with patch.object(monitor, "source_fetch", side_effect=lambda url:
                b"<html>Access denied</html>" if url == monitor.INCIDENT_INDEX else rss("New model release")):
            report = monitor.generate()
        self.assertIsNone(report["riskAssessment"]["level"])
        self.assertEqual(report["checkStatus"], "failed")

    def test_recency_uses_disclosure_date_not_incident_date(self):
        self.assertEqual(len(monitor.incident_index_items(incident_html())), 1)
        self.assertEqual(monitor.incident_index_items(incident_html(days_ago=30)), [])

    def test_total_feed_outage_disables_risk(self):
        with patch.object(monitor, "source_fetch", side_effect=RuntimeError("offline")):
            report = monitor.generate()
        self.assertIsNone(report["riskAssessment"]["level"])
        self.assertEqual(report["checkStatus"], "failed")

    def test_no_screened_publications_is_green_not_an_all_clear(self):
        original = monitor.FEEDS
        monitor.FEEDS = [
            ("OpenAI", "https://openai.com/news/rss.xml"),
            ("DeepMind", "https://deepmind.google/blog/rss.xml"),
        ]
        try:
            def fetch(url):
                if url == monitor.INCIDENT_INDEX:
                    return incident_html(days_ago=60)
                if "openai" in url:
                    return rss("New model release")
                return rss("New benchmark results", link="https://deepmind.google/blog/benchmark")
            with patch.object(monitor, "source_fetch", side_effect=fetch):
                report = monitor.generate()
            self.assertEqual(report["riskAssessment"]["level"], "green")
            self.assertIn("never means safe", report["riskAssessment"]["warning"])
        finally:
            monitor.FEEDS = original

    def test_one_serious_source_is_amber(self):
        original = monitor.FEEDS
        monitor.FEEDS = [
            ("OpenAI", "https://openai.com/news/rss.xml"),
            ("DeepMind", "https://deepmind.google/blog/rss.xml"),
        ]
        try:
            def fetch(url):
                if url == monitor.INCIDENT_INDEX:
                    return incident_html(days_ago=60)
                if "openai" in url:
                    return rss("AI agent unsanctioned actions")
                return rss("New AI model release", link="https://deepmind.google/blog/release")
            with patch.object(monitor, "source_fetch", side_effect=fetch):
                self.assertEqual(monitor.generate()["riskAssessment"]["level"], "amber")
        finally:
            monitor.FEEDS = original

    def test_multi_source_serious_remains_amber_without_human_review(self):
        original = monitor.FEEDS
        monitor.FEEDS = [
            ("OpenAI", "https://openai.com/news/rss.xml"),
            ("DeepMind", "https://deepmind.google/blog/rss.xml"),
        ]
        try:
            def fetch(url):
                if url == monitor.INCIDENT_INDEX:
                    return incident_html(days_ago=60)
                if "openai" in url:
                    return rss("AI agent unsanctioned actions")
                return rss("AI agent security breach", link="https://deepmind.google/blog/security")
            with patch.object(monitor, "source_fetch", side_effect=fetch):
                report = monitor.generate()
            self.assertEqual(report["riskAssessment"]["level"], "amber")
            self.assertEqual(report["riskAssessment"]["formalPublicRating"], "unassigned")
        finally:
            monitor.FEEDS = original


if __name__ == "__main__":
    unittest.main()
