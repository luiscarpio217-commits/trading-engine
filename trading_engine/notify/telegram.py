"""Minimal Telegram Bot API client for co-pilot alerts.

Only what co-pilot mode needs: send a message (optionally with inline
buttons), read new button taps and messages (getUpdates polling, so the
droplet needs no public webhook), acknowledge a tap, and edit a message.

Security: updates from any chat other than the configured chat id are
ignored, so a stranger who finds the bot can't press Louis's buttons.

With no token or chat id the notifier is disabled: send() logs the text and
returns None, poll() returns nothing. The engine keeps running either way;
a Telegram outage never blocks trading logic.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

log = logging.getLogger(__name__)

API = "https://api.telegram.org/bot{token}/{method}"


@dataclass
class ButtonTap:
    """A press on an inline button (callback_query)."""

    callback_id: str
    data: str
    message_id: Optional[int]
    message_text: str


@dataclass
class TextMessage:
    text: str


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, session: Any = None,
                 timeout: float = 10.0) -> None:
        self.token = (token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self.timeout = timeout
        self._offset: Optional[int] = None
        if session is None:
            import requests
            session = requests.Session()
        self._session = session

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    # -- low level ---------------------------------------------------------------

    def _call(self, method: str, payload: dict) -> Optional[dict]:
        if not self.token:
            return None
        url = API.format(token=self.token, method=method)
        try:
            resp = self._session.post(url, json=payload, timeout=self.timeout)
            body = resp.json()
        except Exception as exc:
            log.warning("telegram %s failed: %s", method, exc)
            return None
        if not body.get("ok"):
            log.warning("telegram %s error: %s", method, body.get("description"))
            return None
        return body

    # -- sending -----------------------------------------------------------------

    def send(self, text: str, buttons: Optional[list[tuple[str, str]]] = None,
             quiet: bool = False) -> Optional[int]:
        """Send text; buttons = [(label, callback_data), ...] on one row.
        quiet=True delivers without a sound. Returns the message id."""
        if not self.enabled:
            log.info("copilot (telegram off): %s", text.replace("\n", " | "))
            return None
        payload: dict = {"chat_id": self.chat_id, "text": text,
                         "disable_web_page_preview": True,
                         "disable_notification": quiet}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": [[
                {"text": label, "callback_data": data[:64]} for label, data in buttons]]}
        body = self._call("sendMessage", payload)
        if body is None:
            return None
        return (body.get("result") or {}).get("message_id")

    def answer(self, callback_id: str, text: str = "") -> None:
        if self.enabled:
            self._call("answerCallbackQuery", {"callback_query_id": callback_id,
                                               "text": text[:200]})

    def edit(self, message_id: Optional[int], text: str) -> None:
        """Replace a message's text and remove its buttons."""
        if self.enabled and message_id is not None:
            self._call("editMessageText", {"chat_id": self.chat_id, "message_id": message_id,
                                           "text": text, "disable_web_page_preview": True})

    # -- receiving ---------------------------------------------------------------

    def poll(self) -> list[ButtonTap | TextMessage]:
        """New button taps and text messages from Louis's chat (non-blocking)."""
        if not self.enabled:
            return []
        payload: dict = {"timeout": 0, "allowed_updates": ["callback_query", "message"]}
        if self._offset is not None:
            payload["offset"] = self._offset
        body = self._call("getUpdates", payload)
        if body is None:
            return []
        out: list[ButtonTap | TextMessage] = []
        for upd in body.get("result") or []:
            self._offset = int(upd.get("update_id", 0)) + 1
            cq = upd.get("callback_query")
            if cq:
                msg = cq.get("message") or {}
                if str((msg.get("chat") or {}).get("id")) != self.chat_id:
                    continue
                out.append(ButtonTap(callback_id=str(cq.get("id", "")),
                                     data=str(cq.get("data") or ""),
                                     message_id=msg.get("message_id"),
                                     message_text=str(msg.get("text") or "")))
                continue
            msg = upd.get("message")
            if msg and str((msg.get("chat") or {}).get("id")) == self.chat_id:
                out.append(TextMessage(text=str(msg.get("text") or "")))
        return out


def find_chats(token: str, session: Any = None) -> list[dict]:
    """Chats that have messaged the bot recently (for telegram-setup)."""
    notifier = TelegramNotifier(token, "setup", session=session)
    body = notifier._call("getUpdates", {"timeout": 0})
    chats: dict[str, dict] = {}
    for upd in (body or {}).get("result") or []:
        msg = upd.get("message") or (upd.get("callback_query") or {}).get("message") or {}
        chat = msg.get("chat") or {}
        if "id" in chat:
            name = chat.get("username") or chat.get("first_name") or chat.get("title") or ""
            chats[str(chat["id"])] = {"chat_id": str(chat["id"]), "name": name}
    return list(chats.values())
