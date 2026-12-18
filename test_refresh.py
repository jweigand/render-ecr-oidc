import io
import json
import os
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock

import notify
import refresh

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

BASE_ENV = {
    "AWS_REGION": "us-east-2",
    "AWS_ROLE_ARN": "arn:aws:iam::111111111111:role/test",
    "AWS_WEB_IDENTITY_TOKEN_FILE": "/tmp/token",
    "RENDER_API_KEY": "rnd_test",
    "RENDER_WORKSPACE_ID": "tea-test",
    "RENDER_SERVICE_ID": "crn-test",
}
SLACK_ENV = {"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL": "C123"}
CRED = {"id": "rgc-1", "name": "aws-ecr", "registry": "AWS_ECR", "updatedAt": "2026-12-18T09:00:00Z"}


def card_text(message):
    """Headline plus every text in the card, for assertions."""
    out = [message["text"]]
    for att in message.get("attachments", []):
        for b in att["blocks"]:
            out += [f["text"] for f in b.get("fields", [])]
            out += [b["text"]["text"]] if "text" in b else []
            out += [e["text"] for e in b.get("elements", [])]
    return "\n".join(out)


class FakeRender:
    """Stands in for refresh.render_api. Records calls; can fail on one path."""

    def __init__(self, creds=(CRED,), fail_on=None):
        self.creds = list(creds)
        self.fail_on = fail_on
        self.calls = []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.fail_on and self.fail_on in f"{method} {path}":
            raise RuntimeError(f"{method} {path} -> 503: unavailable")
        if method == "GET" and path.startswith("/registrycredentials?"):
            return self.creds
        if method == "GET":
            return self.creds[0]
        if method == "PATCH":
            return {**self.creds[0], "updatedAt": "2026-12-18T12:00:00Z"}
        if method == "POST":
            return {"id": "rgc-new", "name": body["name"]}
        raise AssertionError(f"unexpected call {method} {path}")


class RunTests(unittest.TestCase):
    def run_main(self, env, render, ecr=None):
        """Run refresh.main() with fakes. Returns (exit code, Slack messages, log)."""
        posted = []
        ecr = ecr or mock.Mock(return_value=("111111111111", "secret-token"))
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(refresh, "render_api", render), \
                mock.patch.object(refresh, "get_ecr_token", ecr), \
                mock.patch.object(notify.SlackNotifier, "post", lambda self, m: posted.append(m) or True), \
                redirect_stdout(out):
            code = refresh.main()
        return code, posted, out.getvalue()

    def test_success_patches_existing_credential_and_posts_nothing(self):
        render = FakeRender()
        code, posted, _ = self.run_main({**BASE_ENV, **SLACK_ENV}, render)
        self.assertEqual(code, 0)
        self.assertEqual(posted, [])
        method, path, body = render.calls[-1]
        self.assertEqual((method, path), ("PATCH", "/registrycredentials/rgc-1"))
        self.assertEqual(body["authToken"], "secret-token")
        self.assertEqual(body["username"], "111111111111")

    def test_success_creates_credential_when_missing(self):
        render = FakeRender(creds=[])
        code, _, _ = self.run_main(BASE_ENV, render)
        self.assertEqual(code, 0)
        method, path, body = render.calls[-1]
        self.assertEqual((method, path), ("POST", "/registrycredentials"))
        self.assertEqual(body["ownerId"], "tea-test")

    def test_credential_id_skips_lookup(self):
        render = FakeRender()
        code, _, _ = self.run_main({**BASE_ENV, "REGISTRY_CREDENTIAL_ID": "rgc-1"}, render)
        self.assertEqual(code, 0)
        self.assertEqual([c[:2] for c in render.calls],
                         [("GET", "/registrycredentials/rgc-1"), ("PATCH", "/registrycredentials/rgc-1")])

    def test_aws_failure_posts_to_slack_with_expiry(self):
        ecr = mock.Mock(side_effect=RuntimeError("AccessDenied: not authorized"))
        code, posted, log = self.run_main({**BASE_ENV, **SLACK_ENV}, FakeRender(), ecr)
        self.assertEqual(code, 1)
        self.assertIn("FAILED while getting an ECR token from AWS: AccessDenied", log)
        self.assertEqual(len(posted), 1)
        text = card_text(posted[0])
        self.assertIn("ECR token refresh failed", text)
        self.assertIn("getting an ECR token from AWS", text)
        self.assertIn("AccessDenied: not authorized", text)
        expires = int(datetime(2026, 12, 18, 21, 0, tzinfo=timezone.utc).timestamp())
        self.assertIn(f"<!date^{expires}^", text)  # updatedAt 09:00 + 12h
        self.assertIn("https://dashboard.render.com/cron/crn-test", text)
        self.assertEqual(posted[0]["attachments"][0]["color"], notify.RED)

    def test_render_update_failure_posts_to_slack(self):
        code, posted, _ = self.run_main({**BASE_ENV, **SLACK_ENV}, FakeRender(fail_on="PATCH"))
        self.assertEqual(code, 1)
        self.assertIn("updating the registry credential on Render", card_text(posted[0]))

    def test_lookup_failure_reports_unknown_expiry(self):
        code, posted, _ = self.run_main({**BASE_ENV, **SLACK_ENV}, FakeRender(fail_on="GET"))
        self.assertEqual(code, 1)
        text = card_text(posted[0])
        self.assertIn("looking up the registry credential on Render", text)
        self.assertIn("*Token expires*\nUnknown", text)

    def test_missing_env_var_still_posts_to_slack(self):
        env = {k: v for k, v in BASE_ENV.items() if k != "AWS_REGION"}
        code, posted, _ = self.run_main({**env, **SLACK_ENV}, FakeRender())
        self.assertEqual(code, 1)
        self.assertIn("missing required env var AWS_REGION", card_text(posted[0]))

    def test_missing_oidc_token_file_posts_to_slack(self):
        env = {k: v for k, v in BASE_ENV.items() if k != "AWS_WEB_IDENTITY_TOKEN_FILE"}
        code, posted, _ = self.run_main({**env, **SLACK_ENV}, FakeRender())
        self.assertEqual(code, 1)
        self.assertIn("AWS_WEB_IDENTITY_TOKEN_FILE not set", card_text(posted[0]))

    def test_failure_without_slack_posts_nothing(self):
        ecr = mock.Mock(side_effect=RuntimeError("boom"))
        code, posted, _ = self.run_main(BASE_ENV, FakeRender(), ecr)
        self.assertEqual(code, 1)
        self.assertEqual(posted, [])

    def test_slack_post_failure_keeps_exit_code(self):
        ecr = mock.Mock(side_effect=RuntimeError("boom"))
        with mock.patch.dict(os.environ, {**BASE_ENV, **SLACK_ENV}, clear=True), \
                mock.patch.object(refresh, "render_api", FakeRender()), \
                mock.patch.object(refresh, "get_ecr_token", ecr), \
                mock.patch.object(notify.urllib.request, "urlopen", side_effect=OSError("network down")), \
                redirect_stdout(io.StringIO()) as out:
            code = refresh.main()
        self.assertEqual(code, 1)
        self.assertIn("Slack post failed: network down", out.getvalue())


class SlackTests(unittest.TestCase):
    def test_slack_off_when_both_empty(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(notify.notifier_from_env())

    def test_slack_off_with_warning_when_one_set(self):
        with mock.patch.dict(os.environ, {"SLACK_BOT_TOKEN": "xoxb-test"}, clear=True), \
                redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(notify.notifier_from_env())
        self.assertIn("set both SLACK_BOT_TOKEN and SLACK_CHANNEL", out.getvalue())

    def test_post_sends_channel_and_token(self):
        sent = {}

        def fake_urlopen(req, timeout):
            sent["auth"] = req.get_header("Authorization")
            sent["body"] = json.loads(req.data)
            return io.BytesIO(b'{"ok": true, "ts": "1.2"}')

        with mock.patch.object(notify.urllib.request, "urlopen", fake_urlopen):
            self.assertTrue(notify.SlackNotifier("xoxb-test", "C123").post({"text": "hi"}))
        self.assertEqual(sent["auth"], "Bearer xoxb-test")
        self.assertEqual(sent["body"]["channel"], "C123")
        self.assertEqual(sent["body"]["text"], "hi")

    def test_post_logs_slack_error_with_hint(self):
        reply = io.BytesIO(b'{"ok": false, "error": "not_in_channel"}')
        with mock.patch.object(notify.urllib.request, "urlopen", return_value=reply), \
                redirect_stdout(io.StringIO()) as out:
            self.assertFalse(notify.SlackNotifier("xoxb-test", "C123").post({"text": "hi"}))
        self.assertIn("not_in_channel (invite the app to the channel", out.getvalue())

    def test_expired_token_gets_urgent_headline(self):
        msg = notify.failure_message(error="boom", stage="x", credential="aws-ecr",
                                     last_refresh=NOW - timedelta(hours=13), service_url=None, now=NOW)
        self.assertIn(":rotating_light:", msg["text"])
        self.assertIn("has expired", msg["text"])
        self.assertIn("1h 0m ago", card_text(msg))

    def test_valid_token_shows_time_left(self):
        msg = notify.failure_message(error="boom", stage="x", credential="aws-ecr",
                                     last_refresh=NOW - timedelta(hours=3), service_url=None, now=NOW)
        self.assertIn(":x:", msg["text"])
        self.assertIn("in 9h 0m", card_text(msg))

    def test_error_text_is_escaped_and_clipped(self):
        msg = notify.failure_message(error="<b>&" + "x" * 1000, stage="x", credential="aws-ecr",
                                     last_refresh=None, service_url=None, now=NOW)
        text = card_text(msg)
        self.assertIn("&lt;b&gt;&amp;", text)
        self.assertNotIn("x" * 700, text)


if __name__ == "__main__":
    unittest.main()
