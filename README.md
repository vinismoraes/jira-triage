# jira-triage

AI-powered JIRA ticket triage using Gemini (Vertex AI).

Fetches open tickets from JIRA, classifies them with an LLM into actionable buckets, and outputs a Slack-ready report — so your team spends 5 minutes reviewing AI suggestions instead of 30 minutes reading every ticket.

## How it works

```
JIRA API → fetch tickets → Gemini classifies → Slack report
```

Each ticket is classified into one of four actions:

| Action | Meaning |
|--------|---------|
| **Investigate** | Your team's responsibility — needs attention |
| **Reassign** | Belongs to another team — move it |
| **Close** | Stale, duplicate, or no longer relevant |
| **Clarify** | Not enough info — follow-up question included |

## Quick start

### 1. Install dependencies

```bash
pip install requests google-genai
```

### 2. Configure

```bash
cp .env.example .env
# Edit .env with your values
```

Or export directly:

```bash
export JIRA_BASE_URL=https://myorg.atlassian.net
export JIRA_EMAIL=you@example.com
export JIRA_API_TOKEN=your-token          # from id.atlassian.com
export GCP_PROJECT=your-gcp-project       # with Vertex AI access
```

### 3. Run

```bash
# Triage all open tickets in a project
./triage-tickets.py --jql "project = MYPROJ AND status != Closed"

# Generate a Slack report
./triage-tickets.py --slack --jql "project = MYPROJ AND status != Closed"

# Same, but copy directly to clipboard
./triage-tickets.py --slack --copy --jql "project = MYPROJ AND status != Closed"

# Dry run (fetch only, no AI)
./triage-tickets.py --dry-run --jql "project = MYPROJ AND status != Closed"

# Triage specific tickets
./triage-tickets.py --keys MYPROJ-1234 MYPROJ-5678
```

## Example output

### Terminal (default)

```
======================================================================
TRIAGE RESULTS
======================================================================

| Ticket     | Priority | Platform | Action      | Target     | Reason                                    |
|------------|----------|----------|-------------|------------|-------------------------------------------|
| PROJ-1234  | Critical | Backend  | Investigate |            | Message delivery failure in core service   |
| PROJ-5678  | High     | iOS      | Investigate |            | Chat SDK reconnection bug                  |
| PROJ-9012  | High     | Web      | Close       |            | Duplicate of PROJ-8901                     |
| PROJ-3456  | Medium   | Unknown  | Clarify     |            | Which platform? Steps to reproduce?        |
```

### Slack (`--slack`)

The `--slack` flag outputs Slack `mrkdwn` with:
- Summary bar with counts per action
- Investigate section grouped by platform (Backend / iOS / Android / Web)
- Reassign section grouped by target team
- Clickable JIRA links
- Human-readable ticket age

Use `--copy` to send the output straight to your clipboard (`pbcopy` on macOS, `xclip` on Linux), then paste into Slack.

## Configuration

### Environment variables

| Variable | Required | Description |
|----------|----------|-------------|
| `JIRA_BASE_URL` | Yes | JIRA instance URL |
| `JIRA_EMAIL` | Yes | Your JIRA email |
| `JIRA_API_TOKEN` | Yes | [JIRA API token](https://id.atlassian.com/manage-profile/security/api-tokens) |
| `GCP_PROJECT` | Yes | GCP project with Vertex AI access |
| `GCP_LOCATION` | No | Vertex AI region (default: `us-central1`) |
| `TRIAGE_PROMPT_FILE` | No | Path to a custom system prompt file |
| `TRIAGE_REPORT_TITLE` | No | Slack report title (default: `Ticket Triage Report`) |

### Custom prompts

The built-in prompt is generic. For better accuracy, create a team-specific prompt that describes:
- What your team owns
- What's **not** your team's scope
- Any special rules (e.g. "security findings marked as False Positive should be closed")

```bash
export TRIAGE_PROMPT_FILE=./prompts/my-team.txt
```

See [`prompts/example.txt`](prompts/example.txt) for the template.

> **Note**: Team-specific prompts often contain internal details (product names, team structure, tech stack). The `prompts/` directory is gitignored by default — only `example.txt` is tracked. Keep your real prompt local.

## Requirements

- Python 3.11+
- `requests`, `google-genai`
- Google Cloud auth (`gcloud auth application-default login`)
- A GCP project with Gemini API access via Vertex AI

## License

MIT
