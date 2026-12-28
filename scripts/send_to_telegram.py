#!/usr/bin/env python3
"""Send the latest daily AI news briefing to Telegram.

Picks the most recent noticias-ia-YYYY-MM-DD.html file in the repo root,
builds a short Telegram-HTML summary message, and sends it together with
the full HTML file as a document.

With --check it only tests the token and the chat, and sends nothing.

Required environment variables:
    TELEGRAM_BOT_TOKEN  Bot token from @BotFather
    TELEGRAM_CHAT_ID    Target chat/channel/group ID

Optional:
    NEWS_FILE           Explicit path to the HTML file to send
                        (overrides auto-detection)
"""

import argparse
import os
import re
import sys
from datetime import date
from html import escape
from pathlib import Path

import requests
from bs4 import BeautifulSoup

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
MESSAGE_LIMIT = 4000  # Telegram hard limit is 4096, leave margin
NEWS_FILE_NAME = re.compile(r"noticias-ia-(\d{4})-(\d{2})-(\d{2})\.html$")
MONTHS = (
    "enero febrero marzo abril mayo junio julio "
    "agosto septiembre octubre noviembre diciembre"
).split()

BAD_TOKEN = "The token was revoked or is wrong. Get it from @BotFather."
FIXES = (  # Text in Telegram's answer, and how to fix what causes it
    ("Unauthorized", BAD_TOKEN),
    ("Not Found", BAD_TOKEN),
    ("chat not found", "TELEGRAM_CHAT_ID is wrong, or that chat never sent /start."),
    ("upgraded to a supergroup", "The group has a new ID. Update TELEGRAM_CHAT_ID."),
    ("blocked by the user", "You blocked the bot. Unblock it and send it /start."),
    ("Forbidden", "The bot is not in that chat. Add it again."),
)


def find_latest_news_file(repo_root: Path) -> Path:
    explicit = os.environ.get("NEWS_FILE")
    if explicit:
        path = Path(explicit)
        if not path.exists():
            raise FileNotFoundError(f"NEWS_FILE not found: {explicit}")
        return path

    candidates = []
    for html in repo_root.glob("noticias-ia-*.html"):
        match = NEWS_FILE_NAME.search(html.name)
        if match:
            candidates.append((date(*map(int, match.groups())), html))

    if not candidates:
        raise FileNotFoundError(
            f"No noticias-ia-YYYY-MM-DD.html file found in {repo_root}"
        )

    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def date_from_file_name(html_path: Path) -> str:
    match = NEWS_FILE_NAME.search(html_path.name)
    if not match:
        return ""
    year, month, day = map(int, match.groups())
    return f"{day} de {MONTHS[month - 1]} de {year}"


def telegram_text(tag) -> str:
    """Text of a tag, with the characters Telegram parses as HTML escaped."""
    return escape(tag.get_text(" ", strip=True), quote=False)


def is_too_long(message: str) -> bool:
    """Telegram's limit applies to the visible text, not to tags or URLs."""
    visible = BeautifulSoup(message, "html.parser").get_text()
    return len(visible) > MESSAGE_LIMIT


def build_summary(html_path: Path) -> str:
    soup = BeautifulSoup(html_path.read_text(encoding="utf-8"), "html.parser")

    title_tag = soup.find("h1")
    date_tag = soup.find(class_="date")
    title = telegram_text(title_tag) if title_tag else "Daily AI Briefing"
    date_line = (
        telegram_text(date_tag) if date_tag else date_from_file_name(html_path)
    )

    # Every entry is complete HTML, so dropping whole entries never cuts a tag.
    lines = [f"<b>{title}</b>"]
    if date_line:
        lines.append(f"<i>{date_line}</i>")
    lines.append("")

    for element in soup.select(".section-title, .news-item"):
        if "section-title" in element.get("class", []):
            lines.append(f"\n<b>— {telegram_text(element)} —</b>")
            continue

        headline_tag = element.find(["h2", "h3"])
        if not headline_tag:
            continue
        headline = telegram_text(headline_tag)
        source_link = element.select_one(".source a")
        if source_link and source_link.get("href"):
            link = escape(source_link["href"])
            source_name = telegram_text(source_link)
            lines.append(f"• {headline}\n  <a href=\"{link}\">{source_name}</a>")
        else:
            lines.append(f"• {headline}")

    footer = "\n<i>Archivo HTML completo adjunto ↓</i>"
    if is_too_long("\n".join([*lines, footer])):
        footer = "\n<i>… resumen recortado. Archivo HTML completo adjunto ↓</i>"
        while lines and is_too_long("\n".join([*lines, footer])):
            lines.pop()
    return "\n".join([*lines, footer])


class TelegramError(Exception):
    """A failed Bot API call, described without the token, chat ID or URL."""


def call_telegram(
    token: str, chat_id: str, method: str, files=None, timeout: int = 30, **fields
) -> dict:
    """Call a Bot API method and return its result, only if Telegram says ok."""
    try:
        resp = requests.post(
            TELEGRAM_API.format(token=token, method=method),
            data={"chat_id": chat_id, **fields},
            files=files,
            timeout=timeout,
        )
    except requests.RequestException as error:
        # The original message includes the URL, and the URL includes the token.
        raise TelegramError(
            f"{method}: could not reach Telegram ({type(error).__name__}). "
            "Check that this network allows api.telegram.org."
        ) from None

    try:
        reply = resp.json()
    except ValueError:
        reply = {}
    if reply.get("ok"):
        return reply["result"]

    code = reply.get("error_code", resp.status_code)
    description = reply.get("description", "answer without a description")
    for secret in (token, chat_id):
        description = description.replace(secret, "***")
    fix = next((fix for text, fix in FIXES if text in description), "")
    raise TelegramError(
        f"{method}: Telegram answered {code}: {description}. {fix}".rstrip()
    )


def check_access(token: str, chat_id: str) -> None:
    bot = call_telegram(token, chat_id, "getMe")
    print(f"getMe: ok (@{bot['username']})")
    chat = call_telegram(token, chat_id, "getChat")
    print(f"getChat: ok ({chat['type']})")


def send_message(token: str, chat_id: str, text: str) -> None:
    call_telegram(
        token,
        chat_id,
        "sendMessage",
        text=text,
        parse_mode="HTML",
        disable_web_page_preview="true",
    )
    print("sendMessage: ok")


def send_document(token: str, chat_id: str, html_path: Path) -> None:
    with html_path.open("rb") as f:
        call_telegram(
            token,
            chat_id,
            "sendDocument",
            files={"document": (html_path.name, f, "text/html")},
            timeout=60,
            caption=html_path.name,
        )
    print("sendDocument: ok")


def send_briefing(token: str, chat_id: str) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    html_path = find_latest_news_file(repo_root)
    print(f"Sending {html_path.name} to Telegram")

    summary = build_summary(html_path)
    if "\n• " not in summary:
        print(
            "Warning: no headlines found, the summary will not list any news",
            file=sys.stderr,
        )

    send_message(token, chat_id, summary)
    try:
        send_document(token, chat_id, html_path)
    except TelegramError as error:
        raise TelegramError(
            f"{error}\nThe summary was already delivered: "
            "running this again repeats it."
        ) from None
    print("Sent successfully.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Send the briefing to Telegram.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="only test the token and the chat; sends nothing",
    )
    action = check_access if parser.parse_args().check else send_briefing

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set", file=sys.stderr)
        return 1

    try:
        action(token, chat_id)
    except TelegramError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)  # Keep its order with stderr
    sys.exit(main())
