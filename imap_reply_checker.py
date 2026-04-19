import email
import imaplib
import ssl
from datetime import datetime, timedelta
from email.header import decode_header
from email.utils import parseaddr, parsedate_to_datetime
from typing import Iterable, Optional

from email_state_db import EmailStateDB, normalize_email


def _safe_decode(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        parts = decode_header(value)
        out = ""
        for part, enc in parts:
            if isinstance(part, bytes):
                out += part.decode(enc or "utf-8", errors="replace")
            else:
                out += str(part)
        return out
    except Exception:
        try:
            return value.decode("utf-8", errors="replace")
        except Exception:
            return str(value)


class ImapReplyChecker:
    """
    IMAP-based reply detection:
    - FULL SYNC: fetch last N days and mark replies
    - QUICK CHECK: fetch last M minutes (best-effort, uses SINCE + Date filtering)
    """

    def __init__(self, db: EmailStateDB, host: str = "imap.gmail.com"):
        self.db = db
        self.host = host

    def _connect(self, username: str, app_password: str) -> imaplib.IMAP4_SSL:
        ctx = ssl.create_default_context()
        client = imaplib.IMAP4_SSL(self.host, ssl_context=ctx)
        client.login(username, app_password)
        return client

    def _search_since(self, client: imaplib.IMAP4_SSL, since_date: datetime) -> list[int]:
        # IMAP SINCE uses DD-Mon-YYYY
        since_str = since_date.strftime("%d-%b-%Y")
        typ, data = client.search(None, "SINCE", since_str)
        if typ != "OK" or not data or not data[0]:
            return []
        ids = data[0].split()
        out: list[int] = []
        for b in ids:
            try:
                out.append(int(b))
            except Exception:
                pass
        return out

    def _fetch_headers(self, client: imaplib.IMAP4_SSL, msg_id: int) -> Optional[email.message.Message]:
        typ, data = client.fetch(str(msg_id), "(BODY.PEEK[HEADER])")
        if typ != "OK" or not data:
            return None
        raw = None
        for item in data:
            if isinstance(item, tuple) and item[1]:
                raw = item[1]
                break
        if not raw:
            return None
        return email.message_from_bytes(raw)

    def _extract_from_email(self, msg: email.message.Message) -> str:
        from_raw = _safe_decode(msg.get("From"))
        _name, addr = parseaddr(from_raw)
        return normalize_email(addr)

    def _extract_date(self, msg: email.message.Message) -> Optional[datetime]:
        date_raw = _safe_decode(msg.get("Date"))
        if not date_raw:
            return None
        try:
            dt = parsedate_to_datetime(date_raw)
            if dt and dt.tzinfo:
                return dt.astimezone().replace(tzinfo=None)
            return dt
        except Exception:
            return None

    def full_sync_last_days(
        self,
        inbox_username: str,
        inbox_app_password: str,
        days: int = 7,
        mailbox: str = "INBOX",
    ) -> int:
        """
        Returns number of recipients newly marked as replied.
        """
        since_date = datetime.now() - timedelta(days=int(days))
        marked = 0
        client = None
        try:
            client = self._connect(inbox_username, inbox_app_password)
            client.select(mailbox)
            ids = self._search_since(client, since_date)
            if not ids:
                return 0

            candidates = set(self.db.list_recipients(include_replied=True))
            for msg_id in ids:
                msg = self._fetch_headers(client, msg_id)
                if not msg:
                    continue
                from_email = self._extract_from_email(msg)
                if from_email and from_email in candidates:
                    self.db.mark_replied(from_email)
                    marked += 1
            return marked
        finally:
            try:
                if client is not None:
                    client.logout()
            except Exception:
                pass

    def quick_check_last_minutes(
        self,
        inbox_username: str,
        inbox_app_password: str,
        minutes: int = 60,
        mailbox: str = "INBOX",
    ) -> int:
        """
        Best-effort quick reply check: fetch messages SINCE today and filter by Date header.
        Returns number of recipients marked as replied.
        """
        now = datetime.now()
        window_start = now - timedelta(minutes=int(minutes))
        marked = 0
        client = None
        try:
            client = self._connect(inbox_username, inbox_app_password)
            client.select(mailbox)
            ids = self._search_since(client, window_start)  # safe over-approx
            if not ids:
                return 0

            candidates = set(self.db.list_recipients(include_replied=True))
            for msg_id in ids:
                msg = self._fetch_headers(client, msg_id)
                if not msg:
                    continue
                msg_dt = self._extract_date(msg)
                if msg_dt and msg_dt < window_start:
                    continue
                from_email = self._extract_from_email(msg)
                if from_email and from_email in candidates:
                    self.db.mark_replied(from_email)
                    marked += 1
            return marked
        finally:
            try:
                if client is not None:
                    client.logout()
            except Exception:
                pass

