#!/usr/bin/env python3
"""AI Sentinel public-source monitor. Standard library only. No AI keys or model calls.

The output is a *provisional news-signal index*, never a verified global AI risk score.
Only Green/Amber are automated. Orange/Red require accountable independent human review.
"""
from __future__ import annotations

import datetime as dt
import email.utils
import json
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from html.parser import HTMLParser
from urllib.parse import urlparse, urljoin

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "watch.json"
INBOX = ROOT / "source-inbox.json"
TODAY = dt.datetime.now(dt.timezone.utc)
LOOKBACK_DAYS = 14
FEEDS = [
    ("OpenAI newsroom", "https://openai.com/news/rss.xml"),
    ("UK AI Security Institute (Turing feed mirror)",
     "https://raw.githubusercontent.com/alan-turing-institute/ai-rss-feeds/main/feeds/aisi-blog.xml"),
    ("Anthropic research (Turing feed mirror)",
     "https://raw.githubusercontent.com/alan-turing-institute/ai-rss-feeds/main/feeds/anthropic-research.xml"),
    ("Hugging Face technical blog", "https://huggingface.co/blog/feed.xml"),
]
INCIDENT_INDEX = "https://openai.com/safety-alignment/misalignment-reports/?sort=report"
INCIDENT_PATH = "/safety-alignment/misalignment-reports/"
ALLOWED_LINK_HOSTS = {
    "openai.com", "www.openai.com", "aisi.gov.uk", "www.aisi.gov.uk",
    "anthropic.com", "www.anthropic.com", "deepmind.google",
    "github.com", "metr.org", "www.metr.org", "huggingface.co", "www.huggingface.co",
}
AI_CONTEXT = re.compile(r"\b(?:ai|artificial intelligence|agents?|models?|llm|gpt|claude|alignment|frontier)\b", re.I)
SERIOUS = re.compile(
    r"\b(?:unsanctioned|unauthori[sz]ed|exfiltrat\w*|"
    r"containment breach|security breach|escaped|breakout|"
    r"evad\w* oversight|evad\w* monitor\w*|"
    r"bypass\w* control\w*|self.replicat\w*|loss of control|"
    r"goal drift|self.selected goals|bypass\w* safeguards?|outside its approved safety case|sabotag\w*|covert activit\w*|dangerous capabilit\w*)\b", re.I
)
CONCERN = re.compile(
    r"\b(?:misalign\w*|deceiv\w*|decept\w*|"
    r"cyberattack\w*|incident\w*|oversight failure|"
    r"security failure|control failure|safety breach|model misuse)\b", re.I
)
USER_AGENT = "AI-Sentinel-Observatory/0.6 (+https://github.com/KindaMagic/ai-sentinel-observatory)"


def plain(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", value or "")).strip()[:450]


def parse_date(text: str) -> dt.datetime | None:
    if not text:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (ValueError, TypeError):
        try:
            parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def direct(node, tag: str) -> str:
    for child in node:
        if child.tag.rsplit("}", 1)[-1] == tag:
            return "".join(child.itertext()).strip()
    return ""


def feed_items(blob: bytes) -> list[dict]:
    if len(blob) > 4_000_000:
        raise ValueError("Feed too large")
    root = ET.fromstring(blob)
    result = []
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] not in ("item", "entry"):
            continue
        title = plain(direct(node, "title"))
        link = direct(node, "link")
        if not link:
            for el in node:
                if el.tag.rsplit("}", 1)[-1] == "link" and el.attrib.get("href"):
                    link = el.attrib["href"]
                    if el.attrib.get("rel", "alternate") == "alternate":
                        break
        desc = plain(direct(node, "description") or direct(node, "summary"))
        date = parse_date(direct(node, "pubDate") or direct(node, "published") or direct(node, "updated"))
        if not title or not date or not link:
            continue
        parsed_url = urlparse(link)
        if parsed_url.scheme != "https" or parsed_url.hostname not in ALLOWED_LINK_HOSTS:
            continue
        if date < TODAY - dt.timedelta(days=LOOKBACK_DAYS) or date > TODAY + dt.timedelta(days=1):
            continue
        result.append({"title": title[:180], "url": link[:600],
                       "publishedAt": date.date().isoformat(), "summary": desc[:260]})
    return result


class IncidentIndexParser(HTMLParser):
    """Extract dated report cards; ignore scripts, navigation and unrelated links."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.active = None
        self.cards = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href") or ""
            url = urljoin(INCIDENT_INDEX, href)
            parsed = urlparse(url)
            if (parsed.scheme == "https" and parsed.netloc in {"openai.com", "www.openai.com"}
                    and parsed.path.startswith(INCIDENT_PATH)
                    and parsed.path.rstrip("/") != INCIDENT_PATH.rstrip("/")):
                self.active = {"url": url, "parts": []}

    def handle_data(self, data):
        if self.active is not None and data.strip():
            self.active["parts"].append(data.strip())

    def handle_endtag(self, tag):
        if tag == "a" and self.active is not None:
            self.cards.append(self.active)
            self.active = None


def incident_index_items(blob: bytes) -> list[dict]:
    parser = IncidentIndexParser()
    parser.feed(blob.decode("utf-8", errors="replace"))
    valid, recent = 0, []
    seen = set()
    for card in parser.cards:
        message = " ".join(card["parts"])
        dates = re.findall(r"(?:First posted|Last updated):\s*([A-Za-z]{3,9}\s+\d{1,2},\s+\d{4})", message, re.I)
        parsed = []
        for value in dates:
            for fmt in ("%b %d, %Y", "%B %d, %Y"):
                try:
                    parsed.append(dt.datetime.strptime(value, fmt).replace(tzinfo=dt.timezone.utc))
                    break
                except ValueError:
                    continue
        if not parsed:
            continue
        valid += 1
        latest = max(parsed)
        if not TODAY.date() - dt.timedelta(days=LOOKBACK_DAYS) <= latest.date() <= TODAY.date():
            continue
        if card["url"] in seen:
            continue
        seen.add(card["url"])
        title = card["parts"][0]
        recent.append({"title": title[:180], "url": card["url"][:600],
                       "publishedAt": latest.date().isoformat(),
                       "summary": message[len(title):].strip()[:260],
                       "dateBasis": "latest-disclosure-or-update"})
    if not valid:
        raise ValueError("No dated incident cards recognised; index format or access may have changed")
    return recent


def source_fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/atom+xml, text/xml, text/html, */*"})
    with urllib.request.urlopen(request, timeout=18) as response:
        data = response.read(4_000_001)
    if len(data) > 4_000_000:
        raise ValueError("Feed too large")
    return data


def classify(item: dict) -> str | None:
    # Titles and abstracts are unverified claims; these rules are deliberately only signal screening.
    message = (item["title"] + " " + item["summary"])[:700]
    if not AI_CONTEXT.search(message):
        return None
    if SERIOUS.search(message):
        return "serious-keyword"
    if CONCERN.search(message):
        return "watch-keyword"
    return None


def generate() -> dict:
    sources, signals = [], []
    seen = set()
    sources_to_check = FEEDS + [("OpenAI misalignment report register", INCIDENT_INDEX)]
    for name, feed_url in sources_to_check:
        try:
            is_index = feed_url == INCIDENT_INDEX
            blob = source_fetch(feed_url)
            items = incident_index_items(blob) if is_index else feed_items(blob)
            if not items and not is_index:
                raise ValueError("No valid recent entries (may be a quiet or outdated source)")
            for item in items:
                label = "serious-keyword" if is_index else classify(item)
                if not label or item["url"] in seen:
                    continue
                seen.add(item["url"])
                signals.append(dict(item, source=name, flag=label))
            sources.append({"name": name, "feed": feed_url, "state": "ok", "itemsInWindow": len(items)})
        except Exception as err:
            sources.append({"name": name, "feed": feed_url, "state": "error",
                            "reason": str(err)[:160]})
    healthy = sum(x["state"] == "ok" for x in sources)
    # Different publications may describe the same underlying incident.
    # No severity above Amber can be inferred from unreviewed headlines/abstracts.
    # Never show green when the direct incident register is inaccessible.
    index_ok = any(s["feed"] == INCIDENT_INDEX and s["state"] == "ok" for s in sources)
    if healthy < 2 or (not index_ok and not signals):
        level, state = None, "insufficient-sources"
    elif signals:
        level, state = "amber", "provisional"
    else:
        level, state = "green", "provisional"
    signals.sort(key=lambda x: (x["publishedAt"], x["flag"] == "serious-keyword"), reverse=True)
    return {
        "schemaVersion": 1,
        "checkedAt": TODAY.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "lookbackDays": LOOKBACK_DAYS,
        "checkStatus": "ok" if healthy == len(sources_to_check) else ("partial" if healthy >= 2 and level is not None else "failed"),
        "sourcesAvailable": healthy,
        "sourcesExpected": len(sources_to_check),
        "riskAssessment": {
            "level": level, "state": state, "reviewStatus": "automated-provisional",
            "formalPublicRating": "unassigned",
            "assessedOn": TODAY.date().isoformat(),
            "method": "keyword screening of feeds plus dated incident-register disclosures; not validation of claims or an incident count",
            "status": (f"{len(signals)} relevant publication signal(s) in the last {LOOKBACK_DAYS} days "
                       f"across {healthy}/{len(sources_to_check)} available sources. "
                       "Reports may cover the same incident. This is a provisional publication-screening indicator, not a global danger measurement."),
            "warning": "Green never means safe. Amber means publications merit human checking. Orange and Red require independent documented human review and cannot be selected automatically."
        },
        "sources": sources,
        "signals": signals[:25],
        "limitations": [
            "Publication feeds and the incident index may be delayed, incomplete, duplicated, or unavailable.",
            "Keyword matches are imperfect, can be wrong, and are not independently verified incidents.",
            "Two publishers discussing the same event are not two independent incidents; publication totals do not count incidents.",
            "No model internals or real-time incident sensors are monitored.",
            "No automatic emergency messages, red warnings, or regulatory submissions."
        ]
    }



def preserve_serious_source_leads(data: dict) -> int:
    """Keep source links between 14-day windows; never classify them as incidents.

    The source inbox is separate from the editorial critical-incidents.json.
    No automated rule may publish, revise, or designate a critical incident.
    """
    if INBOX.exists():
        inbox = json.loads(INBOX.read_text(encoding="utf-8"))
        if inbox.get("schemaVersion") != 1 or not isinstance(inbox.get("items"), list):
            raise ValueError("Unexpected source inbox schema; refusing to overwrite")
    else:
        inbox = {
            "schemaVersion": 1,
            "purpose": "Unverified source leads only; not critical incidents.",
            "capturedThrough": None,
            "items": [],
        }
    seen = {x.get("url") for x in inbox["items"]}
    added = 0
    for signal in data.get("signals", []):
        if signal.get("flag") != "serious-keyword":
            continue
        url = signal.get("url")
        if not isinstance(url, str) or not url.startswith("https://") or url in seen:
            continue
        inbox["items"].append({
            "url": url,
            "title": str(signal.get("title", ""))[:180],
            "source": str(signal.get("source", ""))[:120],
            "publishedAt": signal.get("publishedAt"),
            **({"dateBasis": signal["dateBasis"]} if signal.get("dateBasis") else {}),
            "firstSeenAt": data.get("checkedAt"),
            "status": "unverified-source-lead",
        })
        seen.add(url)
        added += 1
    inbox["capturedThrough"] = data.get("checkedAt")
    INBOX.write_text(json.dumps(inbox, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return added


def main() -> None:
    data = generate()
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    added_leads = preserve_serious_source_leads(data)
    print(f"Source inbox: {added_leads} new unverified leads preserved")
    print(f"AI Sentinel: {data['checkStatus']}, {data['sourcesAvailable']} of {data['sourcesExpected']} sources, "
          f"{len(data['signals'])} screened publications, provisional source-watch={data['riskAssessment']['level']}")
    # A failed check still writes an explicit unknown status. It must never create a green all-clear.
    if data["checkStatus"] == "failed":
        print("Sources insufficient; public status must show unavailable", file=sys.stderr)


if __name__ == "__main__":
    main()
