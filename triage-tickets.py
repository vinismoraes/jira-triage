#!/usr/bin/env python3
"""
JIRA Ticket Triage Assistant

Fetches open tickets from JIRA and uses Gemini (Vertex AI) to classify them
into actionable triage buckets: Investigate, Reassign, Close, or Clarify.

Required environment variables:
  JIRA_BASE_URL    - JIRA instance URL (e.g. https://myorg.atlassian.net)
  JIRA_EMAIL       - Your JIRA email
  JIRA_API_TOKEN   - JIRA API token (from id.atlassian.com)
  GCP_PROJECT      - GCP project ID for Vertex AI

Optional:
  GCP_LOCATION         - Vertex AI region (default: us-central1)
  TRIAGE_PROMPT_FILE   - Path to a custom system prompt file (overrides built-in)
  TRIAGE_REPORT_TITLE  - Title for the Slack report (default: "Ticket Triage Report")
  TRIAGE_REPO_PATH     - Path to a local repo for code analysis (used with --analyze)
  TRIAGE_REPO_SRC_PREFIX - Source dir prefix within the repo (e.g. "src/el")

Usage:
  ./triage-tickets.py --jql "project = FOO AND status != Closed"
  ./triage-tickets.py --dry-run --jql "project = FOO"
  ./triage-tickets.py --keys FOO-1234 FOO-5678
  ./triage-tickets.py --slack --jql "project = FOO AND status != Closed"
  ./triage-tickets.py --slack --analyze --repo-path ~/code/myrepo --jql "..."
"""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from datetime import datetime

import requests

# ── Config ───────────────────────────────────────────────────────────────

JIRA_BASE_URL = os.environ.get("JIRA_BASE_URL", "")
JIRA_EMAIL = os.environ.get("JIRA_EMAIL")
JIRA_API_TOKEN = os.environ.get("JIRA_API_TOKEN")
GCP_PROJECT = os.environ.get("GCP_PROJECT")
GCP_LOCATION = os.environ.get("GCP_LOCATION", "us-central1")
TRIAGE_REPORT_TITLE = os.environ.get("TRIAGE_REPORT_TITLE", "Ticket Triage Report")

DEFAULT_JQL = ""

DEFAULT_SYSTEM_PROMPT = """\
You are a ticket triage assistant for a software engineering team.

## Instructions
For each ticket, classify it into exactly one action:
- **Investigate**: The team's responsibility. Needs attention.
- **Reassign**: Belongs to another team entirely. Specify which team.
- **Close**: Stale with no clear impact, duplicate, false positive, risk accepted, or no longer relevant.
- **Clarify**: Not enough info to triage. Draft a follow-up question.

## Output Format
Respond ONLY with a JSON array. No preamble, no markdown, no explanation.
Each element must be an object with these exact keys:
  ticket, priority, platform, action, target, reason

Example:
[{"ticket":"PROJ-1234","priority":"High","platform":"iOS","action":"Investigate","target":"","reason":"iOS reconnection bug"}]

Rules:
- platform: Backend, iOS, Android, Web, or Unknown
- action: Investigate, Reassign, Close, or Clarify (exactly one)
- For Reassign, put the suggested team in target
- For Clarify, put the follow-up question in reason
- For Close, explain why in reason
- Keep reason to one sentence max
- Sort by action: Investigate first, then Reassign, Close, Clarify
"""


def load_system_prompt():
    """Load system prompt from TRIAGE_PROMPT_FILE env var, or use the built-in default."""
    prompt_file = os.environ.get("TRIAGE_PROMPT_FILE", "")
    if prompt_file:
        with open(os.path.expanduser(prompt_file)) as f:
            return f.read()
    return DEFAULT_SYSTEM_PROMPT


def check_env():
    missing = []
    if not JIRA_BASE_URL:
        missing.append("JIRA_BASE_URL")
    if not JIRA_EMAIL:
        missing.append("JIRA_EMAIL")
    if not JIRA_API_TOKEN:
        missing.append("JIRA_API_TOKEN")
    if missing:
        print(f"Error: set env vars: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)


def jira_headers():
    creds = base64.b64encode(f"{JIRA_EMAIL}:{JIRA_API_TOKEN}".encode()).decode()
    return {"Authorization": f"Basic {creds}", "Content-Type": "application/json"}


def extract_adf_text(node):
    """Extract plain text from Atlassian Document Format (API v3)."""
    if not node:
        return ""
    if isinstance(node, str):
        return node
    parts = []
    if "text" in node:
        parts.append(node["text"])
    for child in node.get("content", []):
        parts.append(extract_adf_text(child))
    return " ".join(parts).strip()


def fetch_tickets(jql=DEFAULT_JQL, max_results=50):
    url = f"{JIRA_BASE_URL}/rest/api/3/search/jql"
    body = {
        "jql": jql,
        "maxResults": max_results,
        "fields": [
            "summary", "description", "status", "priority", "labels",
            "components", "assignee", "reporter", "updated", "created", "issuetype",
        ],
    }
    resp = requests.post(url, headers=jira_headers(), json=body, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    tickets = []
    for issue in data.get("issues", []):
        f = issue["fields"]
        raw_desc = f.get("description")
        if isinstance(raw_desc, dict):
            description = extract_adf_text(raw_desc)[:500]
        else:
            description = (raw_desc or "")[:500]
        tickets.append({
            "key": issue["key"],
            "url": f"{JIRA_BASE_URL}/browse/{issue['key']}",
            "summary": f.get("summary", ""),
            "description": description,
            "status": (f.get("status") or {}).get("name", ""),
            "priority": (f.get("priority") or {}).get("name", ""),
            "labels": f.get("labels", []),
            "components": [c.get("name", "") for c in f.get("components", [])],
            "assignee": (f.get("assignee") or {}).get("displayName", "Unassigned"),
            "reporter": (f.get("reporter") or {}).get("displayName", "Unknown"),
            "type": (f.get("issuetype") or {}).get("name", ""),
            "updated": (f.get("updated") or "")[:10],
            "created": (f.get("created") or "")[:10],
        })
    return tickets, data.get("total", 0)


def format_for_llm(tickets):
    lines = []
    for i, t in enumerate(tickets, 1):
        parts = [
            f"{i}. {t['key']}: \"{t['summary']}\"",
            f"   Type: {t['type']} | Priority: {t['priority']} | Status: {t['status']}",
            f"   Labels: {', '.join(t['labels']) or 'none'} | "
            f"Components: {', '.join(t['components']) or 'none'}",
            f"   Assignee: {t['assignee']} | Reporter: {t['reporter']}",
            f"   Created: {t['created']} | Last updated: {t['updated']}",
        ]
        if t["description"]:
            desc = t["description"].replace("\n", " ").strip()
            if len(desc) > 200:
                desc = desc[:200] + "..."
            parts.append(f"   Description: {desc}")
        lines.append("\n".join(parts))
    return "\n\n".join(lines)


def print_summary(tickets, total):
    print(f"\n{'=' * 70}")
    print(f"Fetched {len(tickets)} of {total} matching tickets")
    print(f"{'=' * 70}\n")
    for t in tickets:
        try:
            days = (datetime.now() - datetime.fromisoformat(t["updated"])).days
            age = f"{days}d ago"
        except (ValueError, TypeError):
            age = "?"
        print(f"  {t['key']:12s} [{t['priority']:8s}] {t['summary'][:55]}")
        print(f"  {'':12s}  Status: {t['status']} | Updated: {t['updated']} ({age})")
        print()


def classify(tickets):
    if not GCP_PROJECT:
        print(
            "Error: GCP_PROJECT env var required for Gemini.\n"
            "Set with: export GCP_PROJECT=your-gcp-project-id",
            file=sys.stderr,
        )
        sys.exit(1)

    from google import genai

    client = genai.Client(vertexai=True, project=GCP_PROJECT, location=GCP_LOCATION)

    prompt = f"Triage these {len(tickets)} tickets:\n\n{format_for_llm(tickets)}"

    system_prompt = load_system_prompt()

    print("Classifying with Gemini...\n", file=sys.stderr)
    response = client.models.generate_content(
        model="gemini-2.0-flash",
        contents=prompt,
        config=genai.types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.1,
        ),
    )

    raw = response.text.strip()
    # Strip markdown code fence if present
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        print("Warning: LLM returned non-JSON, showing raw output.\n", file=sys.stderr)
        return raw


def format_table(results):
    """Format results as a plain markdown table."""
    lines = [
        "| Ticket | Priority | Platform | Action | Target | Reason |",
        "|--------|----------|----------|--------|--------|--------|",
    ]
    for r in results:
        lines.append(
            f"| {r['ticket']} | {r['priority']} | {r['platform']} "
            f"| {r['action']} | {r.get('target', '')} | {r['reason']} |"
        )
    return "\n".join(lines)


def format_slack(results, tickets):
    """Format results as a Slack mrkdwn report."""
    ticket_map = {t["key"]: t for t in tickets}
    today = datetime.now().strftime("%B %d, %Y")

    groups = {}
    for r in results:
        groups.setdefault(r["action"], []).append(r)

    lines = []
    total = len(results)
    investigate = groups.get("Investigate", [])
    reassign = groups.get("Reassign", [])
    close = groups.get("Close", [])
    clarify = groups.get("Clarify", [])

    lines.append(f":clipboard:  *{TRIAGE_REPORT_TITLE}* — {today}")
    lines.append(f"_{total} open tickets reviewed using AI-assisted triage_\n")

    # Summary bar
    parts = []
    if investigate:
        parts.append(f":mag: {len(investigate)} Investigate")
    if reassign:
        parts.append(f":arrow_right: {len(reassign)} Reassign")
    if close:
        parts.append(f":white_check_mark: {len(close)} Close")
    if clarify:
        parts.append(f":question: {len(clarify)} Clarify")
    lines.append("  ".join(parts))
    lines.append("")

    # ── Investigate (grouped by platform) ──
    if investigate:
        by_platform = {}
        for r in investigate:
            by_platform.setdefault(r.get("platform", "Unknown"), []).append(r)

        platform_emoji = {
            "Backend": ":gear:",
            "iOS": ":apple:",
            "Android": ":robot_face:",
            "Web": ":globe_with_meridians:",
            "Unknown": ":grey_question:",
        }

        lines.append(":mag: *Needs Investigation* (our scope)")
        for platform in ["Backend", "iOS", "Android", "Web", "Unknown"]:
            items = by_platform.get(platform, [])
            if not items:
                continue
            emoji = platform_emoji.get(platform, "")
            lines.append(f"  {emoji} *{platform}* ({len(items)} tickets)")
            for r in items:
                t = ticket_map.get(r["ticket"], {})
                age = _age(t)
                link = f"<{JIRA_BASE_URL}/browse/{r['ticket']}|{r['ticket']}>"
                lines.append(
                    f"  • {link}  [{r['priority']}] {t.get('summary', '')[:55]} · {age}"
                )
                lines.append(f"    _{r['reason']}_")
        lines.append("")

    # ── Reassign ──
    if reassign:
        # Group by target team
        by_team = {}
        for r in reassign:
            team = r.get("target") or "Unknown Team"
            by_team.setdefault(team, []).append(r)

        lines.append(":arrow_right: *Reassign to Other Teams*")
        for team, items in sorted(by_team.items()):
            lines.append(f"  *→ {team}* ({len(items)} tickets)")
            for r in items:
                t = ticket_map.get(r["ticket"], {})
                age = _age(t)
                link = f"<{JIRA_BASE_URL}/browse/{r['ticket']}|{r['ticket']}>"
                lines.append(
                    f"  • {link}  [{r['priority']}] {t.get('summary', '')[:50]} · {age}"
                )
        lines.append("")

    # ── Close ──
    if close:
        lines.append(":white_check_mark: *Safe to Close*")
        for r in close:
            t = ticket_map.get(r["ticket"], {})
            age = _age(t)
            link = f"<{JIRA_BASE_URL}/browse/{r['ticket']}|{r['ticket']}>"
            status = t.get("status", "")
            lines.append(
                f"• {link}  [{r['priority']}] {status} — {r['reason'][:50]} · {age}"
            )
        lines.append("")

    # ── Clarify ──
    if clarify:
        lines.append(":question: *Needs Clarification*")
        for r in clarify:
            t = ticket_map.get(r["ticket"], {})
            link = f"<{JIRA_BASE_URL}/browse/{r['ticket']}|{r['ticket']}>"
            lines.append(
                f"• {link}  [{r['priority']}] {t.get('summary', '')[:50]}"
            )
            lines.append(f"  _Q: {r['reason']}_")
        lines.append("")

    pct_actionable = (
        round((len(reassign) + len(close)) / total * 100) if total else 0
    )
    lines.append("---")
    lines.append(
        f":bulb: *{pct_actionable}% of tickets can be reassigned or closed right now.* "
        "Let's knock these out this week — reassign what's not ours, "
        "close the stale ones, and focus on what matters."
    )

    return "\n".join(lines)


def _age(ticket):
    """Return human-readable age string."""
    try:
        days = (datetime.now() - datetime.fromisoformat(ticket["updated"])).days
        if days > 365:
            return f"updated {days // 365}y ago"
        if days > 30:
            return f"updated {days // 30}mo ago"
        return f"updated {days}d ago"
    except (ValueError, TypeError, KeyError):
        return ""


def main():
    parser = argparse.ArgumentParser(description="JIRA ticket triage with Gemini AI")
    parser.add_argument("--jql", default=DEFAULT_JQL, help="JQL query to fetch tickets")
    parser.add_argument("--keys", nargs="+", help="Specific ticket keys to triage")
    parser.add_argument("--max-results", type=int, default=50, help="Max tickets (default: 50)")
    parser.add_argument("--dry-run", action="store_true", help="Fetch only, skip LLM")
    parser.add_argument(
        "--slack", action="store_true",
        help="Output a Slack-formatted report (copy-paste into Slack)",
    )
    parser.add_argument(
        "--copy", action="store_true",
        help="Copy output to clipboard (macOS pbcopy / Linux xclip)",
    )
    args = parser.parse_args()

    check_env()

    if not args.keys and not args.jql:
        print("Error: provide --jql or --keys", file=sys.stderr)
        sys.exit(1)

    if args.keys:
        jql = f"key IN ({','.join(args.keys)})"
        tickets, total = fetch_tickets(jql=jql, max_results=len(args.keys))
    else:
        tickets, total = fetch_tickets(jql=args.jql, max_results=args.max_results)

    if not tickets:
        print("No tickets found.")
        return

    if not args.slack:
        print_summary(tickets, total)

    if args.dry_run:
        print("(dry run — skipping classification)")
        return

    results = classify(tickets)

    if isinstance(results, str):
        # Fallback: LLM returned raw text instead of JSON
        print(results)
        return

    # Code analysis for backend tickets
    if args.slack:
        output = format_slack(results, tickets)
    else:
        output = (
            f"{'=' * 70}\n"
            "TRIAGE RESULTS\n"
            f"{'=' * 70}\n\n"
            f"{format_table(results)}\n"
        )

    if args.copy:
        _copy_to_clipboard(output)
        print("Copied to clipboard.", file=sys.stderr)
    else:
        print(output)


def _copy_to_clipboard(text):
    """Copy text to system clipboard."""
    if sys.platform == "darwin":
        cmd = ["pbcopy"]
    elif sys.platform.startswith("linux"):
        cmd = ["xclip", "-selection", "clipboard"]
    else:
        print("Warning: clipboard not supported on this OS, printing instead.",
              file=sys.stderr)
        print(text)
        return
    proc = subprocess.run(cmd, input=text, text=True, timeout=5)
    if proc.returncode != 0:
        print("Warning: clipboard copy failed, printing instead.",
              file=sys.stderr)
        print(text)


if __name__ == "__main__":
    main()
