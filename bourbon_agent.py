#!/usr/bin/env python3
"""
Bourbon release agent: searches the web for upcoming bourbon releases,
asks Claude to extract structured release info, filters out bottles
already reported, and emails a weekly summary.

Required environment variables:
  ANTHROPIC_API_KEY   Claude API key (console.anthropic.com)
  TAVILY_API_KEY      Tavily search API key (tavily.com, free tier is enough)
  SMTP_HOST           e.g. smtp.gmail.com
  SMTP_PORT           e.g. 587
  SMTP_USER           login for the SMTP server
  SMTP_PASSWORD       SMTP password (for Gmail, use an App Password)
  EMAIL_TO            where to send the summary

Optional:
  EMAIL_FROM          defaults to SMTP_USER
  CLAUDE_MODEL        defaults to claude-sonnet-5-5
  PREFERENCES         free-text filters, e.g. "Focus on allocated releases; skip anything over $200"
  SEEN_FILE           defaults to seen_releases.json
  DRY_RUN             set to 1 to print the email instead of sending it
"""

import json
import os
import re
import smtplib
import sys
from datetime import date, datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
from pathlib import Path

import anthropic
import requests

# ---------- Configuration ----------

SEARCH_QUERIES = [
    "upcoming bourbon releases",
    "new bourbon release announced",
    "limited edition bourbon release 2027",
    "allocated bourbon release date",
    "bourbon release calendar",
    "distillery announces new bourbon",
]

# Sites that reliably cover new releases. Results from anywhere still count.
PREFERRED_DOMAINS = [
    "breakingbourbon.com",
    "bourbonpursuit.com",
    "fredminnick.com",
    "thewhiskeywash.com",
    "bourbonblog.com",
    "whiskyadvocate.com",
    "robbreport.com",
]

MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
SEEN_FILE = Path(os.environ.get("SEEN_FILE", "seen_releases.json"))
PREFERENCES = os.environ.get("PREFERENCES", "").strip()
DRY_RUN = os.environ.get("DRY_RUN") == "1"
SEEN_RETENTION_DAYS = 365


# ---------- Step 1: search ----------

def tavily_search(query: str, api_key: str) -> list[dict]:
    resp = requests.post(
        "https://api.tavily.com/search",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "query": query,
            "topic": "news",
            "days": 10,               # only recent articles
            "max_results": 8,
            "include_raw_content": False,
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json().get("results", [])


def gather_articles() -> list[dict]:
    api_key = os.environ["TAVILY_API_KEY"]
    seen_urls = set()
    articles = []
    queries = SEARCH_QUERIES + [f"bourbon release site:{d}" for d in PREFERRED_DOMAINS[:3]]
    for q in queries:
        try:
            results = tavily_search(q, api_key)
        except requests.RequestException as e:
            print(f"Search failed for {q!r}: {e}", file=sys.stderr)
            continue
        for r in results:
            url = r.get("url")
            if url and url not in seen_urls:
                seen_urls.add(url)
                articles.append({
                    "title": r.get("title", ""),
                    "url": url,
                    "published": r.get("published_date", ""),
                    "content": (r.get("content") or "")[:1500],
                })
    print(f"Collected {len(articles)} unique articles", file=sys.stderr)
    return articles


# ---------- Step 2: extract releases with Claude ----------

EXTRACTION_PROMPT = """Today is {today}. Below are recent web search results about bourbon.

Extract every specific bourbon (or American whiskey marketed alongside bourbon) release that is
NEW or UPCOMING: announced recently, or due to hit shelves from now through the next few months.
Skip general news, reviews of long-available bottles, and anything that has clearly already been
on shelves for more than a month.

{preferences}

Return ONLY a JSON array, no prose. Each item:
{{
  "name": "full product name, including edition/year",
  "distillery": "distillery or brand",
  "release_date": "expected date or window as stated, or 'TBA'",
  "proof": "e.g. '114.2' or null",
  "msrp": "e.g. '$99' or null",
  "allocated": true/false/null,
  "notes": "one short sentence: what's notable (age, finish, mash bill, distribution)",
  "source_url": "the URL it came from"
}}
Merge duplicates that describe the same bottle. If nothing qualifies, return [].

Search results:
{articles}
"""


def extract_releases(articles: list[dict]) -> list[dict]:
    if not articles:
        return []
    client = anthropic.Anthropic()
    prefs = f"User preferences to apply: {PREFERENCES}" if PREFERENCES else ""
    prompt = EXTRACTION_PROMPT.format(
        today=date.today().isoformat(),
        preferences=prefs,
        articles=json.dumps(articles, indent=1),
    )
    msg = client.messages.create(
        model=MODEL,
        max_tokens=4000,
        messages=[{"role": "user", "content": prompt}],
    )
    text = "".join(b.text for b in msg.content if b.type == "text").strip()
    # Tolerate a ```json fence if the model adds one.
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if not match:
        print("Could not find JSON in model output:\n" + text, file=sys.stderr)
        return []
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError as e:
        print(f"Bad JSON from model: {e}\n{text}", file=sys.stderr)
        return []


# ---------- Step 3: remember what's been sent ----------

def release_key(r: dict) -> str:
    """Normalized key so 'Booker's 2027-01' and "Bookers 2027-01 " match."""
    raw = f"{r.get('distillery', '')} {r.get('name', '')}".lower()
    return re.sub(r"[^a-z0-9]+", " ", raw).strip()


def load_seen() -> dict:
    if SEEN_FILE.exists():
        return json.loads(SEEN_FILE.read_text())
    return {}


def save_seen(seen: dict) -> None:
    cutoff = (datetime.now() - timedelta(days=SEEN_RETENTION_DAYS)).date().isoformat()
    pruned = {k: v for k, v in seen.items() if v >= cutoff}
    SEEN_FILE.write_text(json.dumps(pruned, indent=2, sort_keys=True))


def filter_new(releases: list[dict], seen: dict) -> list[dict]:
    new, keys = [], set()
    for r in releases:
        k = release_key(r)
        if k and k not in seen and k not in keys:
            keys.add(k)
            new.append(r)
    return new


# ---------- Step 4: email ----------

def build_email(releases: list[dict]) -> tuple[str, str, str]:
    today = date.today().strftime("%B %-d, %Y")
    subject = f"Bourbon releases: {len(releases)} new this week ({today})"

    plain_lines, rows = [], []
    for r in releases:
        bits = [b for b in [
            r.get("release_date") or "TBA",
            f"{r['proof']} proof" if r.get("proof") else None,
            r.get("msrp"),
            "Allocated" if r.get("allocated") else None,
        ] if b]
        meta = " · ".join(bits)
        plain_lines.append(
            f"- {r.get('name')} ({r.get('distillery')})\n  {meta}\n  {r.get('notes', '')}\n  {r.get('source_url', '')}"
        )
        rows.append(
            f"""<tr><td style="padding:12px 0;border-bottom:1px solid #eee">
<div style="font-size:16px;font-weight:600">{escape(r.get('name', ''))}</div>
<div style="color:#8a5a1f">{escape(r.get('distillery', ''))}</div>
<div style="color:#555;font-size:13px;margin:4px 0">{escape(meta)}</div>
<div style="font-size:14px">{escape(r.get('notes', ''))}</div>
<a href="{escape(r.get('source_url', ''), quote=True)}" style="font-size:13px">Source</a>
</td></tr>"""
        )

    plain = f"New and upcoming bourbon releases — {today}\n\n" + "\n\n".join(plain_lines)
    html = f"""<html><body style="font-family:Georgia,serif;max-width:600px;margin:auto;color:#222">
<h2 style="color:#6b3e0f">🥃 Bourbon releases — {escape(today)}</h2>
<table style="width:100%;border-collapse:collapse">{''.join(rows)}</table>
<p style="color:#999;font-size:12px">Compiled automatically from web sources. Dates and prices change; check the source before you shop.</p>
</body></html>"""
    return subject, plain, html


def send_email(subject: str, plain: str, html: str) -> None:
    user = os.environ["SMTP_USER"]
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = os.environ.get("EMAIL_FROM", user)
    msg["To"] = os.environ["EMAIL_TO"]
    msg.attach(MIMEText(plain, "plain"))
    msg.attach(MIMEText(html, "html"))

    host = os.environ["SMTP_HOST"].strip()
    port = int(os.environ.get("SMTP_PORT", "587").strip())
    user = user.strip()
    password = os.environ["SMTP_PASSWORD"].strip().replace(" ", "")

    if port == 465:
        # Implicit SSL from the start
        server = smtplib.SMTP_SSL(host, port, timeout=30)
    else:
        # Plain connection upgraded with STARTTLS (port 587)
        server = smtplib.SMTP(host, port, timeout=30)
        server.ehlo()
        server.starttls()
        server.ehlo()
    with server as s:
        s.login(user, password)
        s.send_message(msg)


# ---------- Main ----------

def main() -> None:
    articles = gather_articles()
    releases = extract_releases(articles)
    seen = load_seen()
    new = filter_new(releases, seen)
    print(f"{len(releases)} releases found, {len(new)} new", file=sys.stderr)

    if not new:
        print("Nothing new this week; no email sent.", file=sys.stderr)
        return

    subject, plain, html = build_email(new)
    if DRY_RUN:
        print(subject + "\n\n" + plain)
    else:
        send_email(subject, plain, html)
        print(f"Sent: {subject}", file=sys.stderr)

    # Only mark as seen after a successful send (or dry run).
    today = date.today().isoformat()
    for r in new:
        seen[release_key(r)] = today
    if not DRY_RUN:
        save_seen(seen)


if __name__ == "__main__":
    main()
