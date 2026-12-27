"""Tests for scripts/send_to_telegram.py. They never contact Telegram.

Run from the repo root: python3 -m unittest discover -s tests
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import traceback
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import send_to_telegram as telegram

TOKEN = "123456789:AAtoken-de-prueba"
CHAT_ID = "-1009876543210"


def news_item(headline, tag="h2", url="https://example.com/a"):
    return (
        f'<div class="news-item"><{tag}>{headline}</{tag}>'
        f'<p class="source"><a href="{url}">Fuente</a></p></div>'
    )


def write_briefing(folder, items, header="", name="noticias-ia-2026-12-24.html"):
    path = Path(folder) / name
    path.write_text(
        f"<header><h1>Daily AI Briefing</h1>{header}</header>{items}",
        encoding="utf-8",
    )
    return path


class BuildSummaryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

    def summary(self, items, **kwargs):
        return telegram.build_summary(write_briefing(self.folder, items, **kwargs))

    def test_lists_headlines_written_as_h2_or_h3(self):
        for tag in ("h2", "h3"):
            with self.subTest(tag=tag):
                self.assertIn(
                    '• Titular\n  <a href="https://example.com/a">Fuente</a>',
                    self.summary(news_item("Titular", tag)),
                )

    def test_shows_the_date_written_in_the_briefing(self):
        header = '<p class="date">Jueves, 24 de diciembre</p>'
        self.assertIn(
            "<i>Jueves, 24 de diciembre</i>",
            self.summary(news_item("Titular"), header=header),
        )

    def test_takes_the_date_from_the_file_name_when_the_briefing_has_none(self):
        self.assertIn(
            "<i>24 de diciembre de 2026</i>", self.summary(news_item("Titular"))
        )

    def test_builds_the_summary_when_there_is_no_date_anywhere(self):
        message = self.summary(news_item("Titular"), name="borrador.html")
        self.assertIn("• Titular", message)
        self.assertNotIn("<i></i>", message)

    def test_escapes_characters_telegram_would_read_as_html(self):
        message = self.summary(
            news_item("I+D &amp; latencia &lt;100 ms", url="https://e.com/?a=1&amp;b=2")
        )
        self.assertIn("• I+D &amp; latencia &lt;100 ms", message)
        self.assertIn('href="https://e.com/?a=1&amp;b=2"', message)

    def test_shortens_a_long_summary_without_cutting_a_tag(self):
        # With these lengths, cutting at a fixed position lands inside a tag.
        for padding in (206, 207, 208):
            with self.subTest(padding=padding):
                message = self.summary(
                    "".join(
                        news_item(f"Noticia {n} " + "x" * padding) for n in range(40)
                    )
                )
                self.assertEqual(message.count("<"), message.count(">"))
                for tag in ("a", "b", "i"):
                    self.assertEqual(
                        len(re.findall(rf"<{tag}[ >]", message)),
                        message.count(f"</{tag}>"),
                    )
                visible = BeautifulSoup(message, "html.parser").get_text()
                self.assertLessEqual(len(visible), 4096)
                self.assertIn("Noticia 0 ", message)
                self.assertNotIn("Noticia 39 ", message)
                self.assertIn("resumen recortado", message)

    def test_long_links_do_not_shorten_the_summary(self):
        # Telegram's limit applies to the visible text, not to the URLs.
        message = self.summary(
            "".join(
                news_item(f"Noticia {n}", url="https://e.com/" + "x" * 400)
                for n in range(12)
            )
        )
        self.assertIn("Noticia 11", message)
        self.assertNotIn("recortado", message)


class MainTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.replies = {}
        self.calls = []

        briefing = write_briefing(self.folder, news_item("Titular"))
        self.start_patch(
            mock.patch.dict(
                os.environ,
                {
                    "TELEGRAM_BOT_TOKEN": TOKEN,
                    "TELEGRAM_CHAT_ID": CHAT_ID,
                    "NEWS_FILE": str(briefing),
                    "NO_PROXY": "127.0.0.1",
                },
            )
        )
        self.start_fake_telegram()

    def start_patch(self, patch):
        patch.start()
        self.addCleanup(patch.stop)

    def start_fake_telegram(self):
        """Answer Bot API calls on localhost with self.replies, or with ok."""
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                method = self.path.rsplit("/", 1)[-1]
                test.calls.append(method)
                status, reply = test.replies.get(
                    method, (200, {"ok": True, "result": {"message_id": 7}})
                )
                if self.path != f"/bot{TOKEN}/{method}":
                    status, reply = 404, {"ok": False, "description": "Not Found"}
                body = reply if isinstance(reply, str) else json.dumps(reply)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        self.use_api(f"http://127.0.0.1:{server.server_port}")

    def use_api(self, base_url):
        self.start_patch(
            mock.patch.object(
                telegram, "TELEGRAM_API", base_url + "/bot{token}/{method}"
            )
        )

    def run_script(self, *args):
        """Run main() as the command line would; no secret may ever be printed."""
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            with mock.patch.object(sys, "argv", ["send_to_telegram.py", *args]):
                try:
                    code = telegram.main()
                except Exception:
                    traceback.print_exc()
                    code = 1
        self.assertNotIn(TOKEN, output.getvalue())
        self.assertNotIn(CHAT_ID, output.getvalue())
        return code, output.getvalue()

    def test_reports_each_delivery_telegram_confirmed(self):
        code, output = self.run_script()
        self.assertEqual(code, 0)
        self.assertEqual(self.calls, ["sendMessage", "sendDocument"])
        self.assertIn("sendMessage: ok", output)
        self.assertIn("sendDocument: ok", output)

    def test_ignores_spaces_pasted_around_the_credentials(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = f" {TOKEN}\n"
        code, _ = self.run_script()
        self.assertEqual(code, 0)

    def test_keeps_messages_in_order_when_the_output_is_captured(self):
        # The proxy refuses the connection, so this process never leaves localhost.
        result = subprocess.run(
            [sys.executable, "-W", "ignore", telegram.__file__],
            env={**os.environ, "HTTPS_PROXY": "http://127.0.0.1:1"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
        )
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stdout, r"(?s)^Sending .*sendMessage: could not reach")
        self.assertNotIn(TOKEN, result.stdout)

    def test_shows_the_answer_when_telegram_rejects_the_message(self):
        self.replies["sendMessage"] = (
            400,
            {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: can't parse entities",
            },
        )
        code, output = self.run_script()
        self.assertEqual(code, 1)
        self.assertEqual(self.calls, ["sendMessage"])
        self.assertIn("400", output)
        self.assertIn("Bad Request: can't parse entities", output)

    def test_hides_secrets_that_telegram_repeats_in_its_answer(self):
        self.replies["sendMessage"] = (
            400,
            {"ok": False, "description": f"wrong chat {CHAT_ID} for {TOKEN}"},
        )
        code, output = self.run_script()
        self.assertEqual(code, 1)
        self.assertIn("wrong chat *** for ***", output)

    def test_does_not_trust_http_200_without_ok(self):
        self.replies["sendMessage"] = (200, {"ok": False, "description": "nope"})
        code, output = self.run_script()
        self.assertEqual(code, 1)
        self.assertIn("nope", output)

    def test_reports_the_http_status_when_the_answer_is_not_json(self):
        self.replies["sendMessage"] = (502, "<html>Bad Gateway</html>")
        code, output = self.run_script()
        self.assertEqual(code, 1)
        self.assertIn("502", output)

    def test_explains_when_telegram_cannot_be_reached(self):
        self.use_api("http://127.0.0.1:1")
        code, output = self.run_script()
        self.assertEqual(code, 1)
        self.assertIn("sendMessage", output)
        self.assertIn("allows api.telegram.org", output)

    def test_says_the_summary_was_delivered_when_only_the_file_fails(self):
        self.replies["sendDocument"] = (
            400,
            {"ok": False, "error_code": 400, "description": "file is too big"},
        )
        code, output = self.run_script()
        self.assertEqual(code, 1)
        self.assertIn("file is too big", output)
        self.assertIn("summary was already delivered", output)

    def test_check_tests_the_token_and_the_chat_without_sending(self):
        os.environ["NEWS_FILE"] = "missing.html"
        self.replies["getMe"] = (200, {"ok": True, "result": {"username": "mi_bot"}})
        self.replies["getChat"] = (
            200,
            {"ok": True, "result": {"id": int(CHAT_ID), "type": "private"}},
        )
        code, output = self.run_script("--check")
        self.assertEqual(code, 0)
        self.assertEqual(self.calls, ["getMe", "getChat"])
        self.assertIn("getMe: ok (@mi_bot)", output)
        self.assertIn("getChat: ok (private)", output)

    def test_check_fails_when_telegram_rejects_the_token(self):
        self.replies["getMe"] = (
            401,
            {"ok": False, "error_code": 401, "description": "Unauthorized"},
        )
        code, output = self.run_script("--check")
        self.assertEqual(code, 1)
        self.assertEqual(self.calls, ["getMe"])
        self.assertIn("401: Unauthorized", output)

    def test_explains_how_to_fix_each_rejection(self):
        fixes = {
            "Unauthorized": "@BotFather",
            "Not Found": "@BotFather",
            "Bad Request: chat not found": "TELEGRAM_CHAT_ID is wrong",
            "Bad Request: group chat was upgraded to a supergroup chat": "new ID",
            "Forbidden: bot was blocked by the user": "Unblock it",
            "Forbidden: bot was kicked from the group chat": "Add it again",
        }
        for description, fix in fixes.items():
            with self.subTest(description=description):
                self.replies["sendMessage"] = (
                    400,
                    {
                        "ok": False,
                        "description": description,
                        "parameters": {"migrate_to_chat_id": -100555},
                    },
                )
                _, output = self.run_script()
                self.assertIn(fix, output)
                self.assertNotIn("-100555", output)

    def test_warns_when_the_summary_has_no_headlines(self):
        briefing = write_briefing(self.folder, "<article>Otro formato</article>")
        os.environ["NEWS_FILE"] = str(briefing)
        code, output = self.run_script()
        self.assertEqual(code, 0)
        self.assertIn("no headlines", output)


if __name__ == "__main__":
    unittest.main()
