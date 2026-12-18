"""Optional Slack notifications through a Slack app.

Posts with the Web API method chat.postMessage, using a bot token
(SLACK_BOT_TOKEN, scope chat:write) and a channel ID (SLACK_CHANNEL). Set both
to turn Slack on; leave both empty for off.

It posts one message for each failed run. A failure that lasts gets a new
message every run until it's fixed.

Slack is a convenience: if a post fails, the job logs a warning and carries on.
"""

from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Optional

SLACK_API = "https://slack.com/api/chat.postMessage"
TOKEN_LIFETIME = timedelta(hours=12)  # ECR authorization tokens last 12 hours

RED = "#E01E5A"


def log(msg):
    print(f"[ecr-refresh] {msg}", flush=True)


class SlackNotifier:
    def __init__(self, token: str, channel: str):
        self.token = token
        self.channel = channel

    def post(self, message: dict) -> bool:
        """Post a message. Return False, after logging why, if Slack did not take it."""
        body = {"channel": self.channel, "unfurl_links": False, **message}
        req = urllib.request.Request(
            SLACK_API,
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                reply = json.load(resp)
        except Exception as exc:
            log(f"WARNING: Slack post failed: {exc}")
            return False
        # Slack answers HTTP 200 even for errors; the result is in "ok".
        if not reply.get("ok"):
            log(f"WARNING: Slack post failed: {reply.get('error')}{_hint(reply.get('error'))}")
            return False
        return True


def _hint(error: Optional[str]) -> str:
    return {
        "not_in_channel": " (invite the app to the channel, or add the chat:write.public scope)",
        "channel_not_found": " (check SLACK_CHANNEL; private channels need the app invited)",
        "invalid_auth": " (check SLACK_BOT_TOKEN)",
        "not_authed": " (check SLACK_BOT_TOKEN)",
        "missing_scope": " (the app needs the chat:write scope)",
    }.get(error or "", "")


def notifier_from_env() -> Optional[SlackNotifier]:
    token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
    channel = os.environ.get("SLACK_CHANNEL", "").strip()
    if not token and not channel:
        return None
    if not token or not channel:
        log("WARNING: Slack is off: set both SLACK_BOT_TOKEN and SLACK_CHANNEL")
        return None
    return SlackNotifier(token, channel)


def failure_message(
    *,
    error: str,
    stage: str,
    credential: str,
    last_refresh: Optional[datetime],
    service_url: Optional[str],
    now: datetime,
) -> dict:
    """A chat.postMessage payload for a failed run.

    last_refresh is when the credential was last updated, before this run.
    The token in it expires 12 hours after that.
    """
    expires = last_refresh + TOKEN_LIFETIME if last_refresh else None
    if expires and expires <= now:
        headline = (f":rotating_light: *ECR token refresh failed*: credential `{_esc(credential)}` "
                    "has expired, so image pulls fail")
    else:
        headline = f":x: *ECR token refresh failed* for credential `{_esc(credential)}`"

    fields = [
        _field("Failed while", _esc(stage)),
        _field("Last good refresh", _when(last_refresh, now) if last_refresh else "Unknown"),
        _field("Token expires", _when(expires, now) if expires else "Unknown"),
    ]

    note = ("Services that pull with this credential keep running, but their deploys and "
            "restarts fail once the token expires. The job tries again on its next scheduled run.")
    blocks = [
        {"type": "section", "fields": fields},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"```{_esc(_clip(error))}```"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": note}},
        _footer(service_url),
    ]
    return {"text": headline, "attachments": [{"color": RED, "blocks": blocks}]}


def _footer(service_url: Optional[str]) -> dict:
    text = f"<{service_url}|Open the cron job in Render>" if service_url else "ecr-token-refresh"
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def _field(name: str, value: str) -> dict:
    return {"type": "mrkdwn", "text": f"*{name}*\n{value}"}


def _when(t: datetime, now: datetime) -> str:
    """The time in each reader's own time zone (Slack date token), plus how far off it is."""
    t = t.astimezone(timezone.utc)
    fallback = f"{t:%b} {t.day}, {t:%H:%M} UTC"
    stamp = f"<!date^{int(t.timestamp())}^{{date_short_pretty}} at {{time}}|{fallback}>"
    return f"{stamp}\n_{_relative(t, now)}_"


def _relative(t: datetime, now: datetime) -> str:
    delta = t - now
    span = abs(delta)
    hours, minutes = divmod(int(span.total_seconds()) // 60, 60)
    text = f"{hours}h {minutes}m" if hours else f"{minutes}m"
    return f"in {text}" if delta > timedelta(0) else f"{text} ago"


def _clip(text: str, limit: int = 600) -> str:
    text = text.replace("```", "'''")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
