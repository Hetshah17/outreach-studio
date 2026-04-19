import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Optional, TypedDict


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


@dataclass(frozen=True)
class ScheduleConfig:
    days: list[str]  # ["MONDAY", ...]
    time_hhmm: str  # "07:00" 24h
    is_active: bool
    last_run_at: Optional[str] = None


@dataclass(frozen=True)
class CampaignConfig:
    id: int
    name: str
    subject: str
    message: str
    format: str  # "Plain Text" | "HTML"
    attachments_json: str  # JSON list[str]
    days: list[str]
    time_hhmm: str
    is_active: bool
    last_run_at: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class RecipientRecord(TypedDict):
    email_id: str
    status: str
    last_sent_at: Optional[str]
    reply_detected: int
    replied_at: Optional[str]
    created_at: str
    updated_at: str


class CampaignRecipientStatusRecord(TypedDict):
    campaign_id: int
    campaign_name: str
    email_id: str
    campaign_status: str
    global_status: Optional[str]
    last_sent_at: Optional[str]
    replied_at: Optional[str]
    reply_detected: int
    created_at: str
    updated_at: str


class EmailStateDB:
    """
    SQLite-backed state for:
    - recipients + status (pending/sent/replied)
    - recurring schedule config
    - send cycle idempotency

    Thread-safe for this app's usage: single process, multiple threads.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, check_same_thread=False)
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA synchronous=NORMAL;")
        con.row_factory = sqlite3.Row
        return con

    @contextmanager
    def _tx(self):
        with self._lock:
            con = self._connect()
            try:
                yield con
                con.commit()
            finally:
                con.close()

    def _init_schema(self) -> None:
        with self._tx() as con:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS recipients (
                  email_id TEXT PRIMARY KEY,
                  status TEXT NOT NULL CHECK (status IN ('pending','sent','replied')),
                  last_sent_at TEXT NULL,
                  reply_detected INTEGER NOT NULL DEFAULT 0,
                  replied_at TEXT NULL,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS campaigns (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  name TEXT NOT NULL,
                  subject TEXT NOT NULL DEFAULT '',
                  message TEXT NOT NULL DEFAULT '',
                  format TEXT NOT NULL DEFAULT 'Plain Text',
                  attachments_json TEXT NOT NULL DEFAULT '[]',
                  days_json TEXT NOT NULL DEFAULT '[]',
                  time_hhmm TEXT NOT NULL DEFAULT '07:00',
                  is_active INTEGER NOT NULL DEFAULT 0,
                  last_run_at TEXT NULL,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS campaign_recipients (
                  campaign_id INTEGER NOT NULL,
                  email_id TEXT NOT NULL,
                  status TEXT NOT NULL CHECK (status IN ('pending','sent','replied')),
                  last_sent_at TEXT NULL,
                  reply_detected INTEGER NOT NULL DEFAULT 0,
                  replied_at TEXT NULL,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL,
                  PRIMARY KEY (campaign_id, email_id),
                  FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS schedule_config (
                  id INTEGER PRIMARY KEY CHECK (id=1),
                  days_json TEXT NOT NULL,
                  time_hhmm TEXT NOT NULL,
                  is_active INTEGER NOT NULL DEFAULT 0,
                  last_run_at TEXT NULL,
                  updated_at TEXT NOT NULL
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS send_cycles (
                  cycle_key TEXT PRIMARY KEY,
                  started_at TEXT NOT NULL,
                  finished_at TEXT NULL
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS send_events (
                  cycle_key TEXT NOT NULL,
                  email_id TEXT NOT NULL,
                  created_at TEXT NOT NULL,
                  PRIMARY KEY (cycle_key, email_id)
                )
                """
            )
            # Campaign idempotency (separate tables to keep legacy unchanged)
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS campaign_send_cycles (
                  campaign_id INTEGER NOT NULL,
                  cycle_key TEXT NOT NULL,
                  started_at TEXT NOT NULL,
                  finished_at TEXT NULL,
                  PRIMARY KEY (campaign_id, cycle_key),
                  FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS campaign_send_events (
                  campaign_id INTEGER NOT NULL,
                  cycle_key TEXT NOT NULL,
                  email_id TEXT NOT NULL,
                  created_at TEXT NOT NULL,
                  PRIMARY KEY (campaign_id, cycle_key, email_id),
                  FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS imap_state (
                  id INTEGER PRIMARY KEY CHECK (id=1),
                  last_seen_uid INTEGER NOT NULL DEFAULT 0,
                  updated_at TEXT NOT NULL
                )
                """
            )

            # Ensure singleton rows exist.
            con.execute(
                """
                INSERT OR IGNORE INTO schedule_config (id, days_json, time_hhmm, is_active, updated_at)
                VALUES (1, '[]', '07:00', 0, ?)
                """,
                (_now_iso(),),
            )
            con.execute(
                """
                INSERT OR IGNORE INTO imap_state (id, last_seen_uid, updated_at)
                VALUES (1, 0, ?)
                """,
                (_now_iso(),),
            )

            # Optional: seed a Default Campaign for new DBs (non-destructive).
            # Existing installs will simply see no campaigns until created via UI.
            cur = con.execute("SELECT COUNT(*) AS c FROM campaigns").fetchone()
            if cur and int(cur["c"]) == 0:
                now = _now_iso()
                con.execute(
                    """
                    INSERT INTO campaigns (name, subject, message, format, attachments_json, days_json, time_hhmm, is_active, last_run_at, created_at, updated_at)
                    VALUES (?, '', '', 'Plain Text', '[]', '[]', '07:00', 0, NULL, ?, ?)
                    """,
                    ("Default Campaign", now, now),
                )

    # ------------------ Schedule config ------------------
    def get_schedule_config(self) -> ScheduleConfig:
        with self._tx() as con:
            row = con.execute("SELECT * FROM schedule_config WHERE id=1").fetchone()
            days = json.loads(row["days_json"]) if row and row["days_json"] else []
            return ScheduleConfig(
                days=[str(d).upper() for d in days],
                time_hhmm=row["time_hhmm"],
                is_active=bool(row["is_active"]),
                last_run_at=row["last_run_at"],
            )

    def set_schedule_config(self, days: list[str], time_hhmm: str, is_active: bool) -> None:
        days_norm = [str(d).upper() for d in (days or [])]
        with self._tx() as con:
            con.execute(
                """
                UPDATE schedule_config
                SET days_json=?, time_hhmm=?, is_active=?, updated_at=?
                WHERE id=1
                """,
                (json.dumps(days_norm), time_hhmm, 1 if is_active else 0, _now_iso()),
            )

    def mark_schedule_run(self, run_at_iso: str) -> None:
        with self._tx() as con:
            con.execute(
                "UPDATE schedule_config SET last_run_at=?, updated_at=? WHERE id=1",
                (run_at_iso, _now_iso()),
            )

    # ------------------ Campaigns ------------------
    def list_campaigns(self) -> list[CampaignConfig]:
        with self._tx() as con:
            rows = con.execute("SELECT * FROM campaigns ORDER BY id").fetchall()
            out: list[CampaignConfig] = []
            for r in rows:
                days = json.loads(r["days_json"]) if r["days_json"] else []
                out.append(
                    CampaignConfig(
                        id=int(r["id"]),
                        name=str(r["name"]),
                        subject=str(r["subject"] or ""),
                        message=str(r["message"] or ""),
                        format=str(r["format"] or "Plain Text"),
                        attachments_json=str(r["attachments_json"] or "[]"),
                        days=[str(d).upper() for d in (days or [])],
                        time_hhmm=str(r["time_hhmm"] or "07:00"),
                        is_active=bool(r["is_active"]),
                        last_run_at=r["last_run_at"],
                        created_at=r["created_at"],
                        updated_at=r["updated_at"],
                    )
                )
            return out

    def get_campaign(self, campaign_id: int) -> Optional[CampaignConfig]:
        with self._tx() as con:
            r = con.execute("SELECT * FROM campaigns WHERE id=?", (int(campaign_id),)).fetchone()
            if not r:
                return None
            days = json.loads(r["days_json"]) if r["days_json"] else []
            return CampaignConfig(
                id=int(r["id"]),
                name=str(r["name"]),
                subject=str(r["subject"] or ""),
                message=str(r["message"] or ""),
                format=str(r["format"] or "Plain Text"),
                attachments_json=str(r["attachments_json"] or "[]"),
                days=[str(d).upper() for d in (days or [])],
                time_hhmm=str(r["time_hhmm"] or "07:00"),
                is_active=bool(r["is_active"]),
                last_run_at=r["last_run_at"],
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            )

    def create_campaign(self, name: str) -> int:
        name = (name or "").strip() or "New Campaign"
        now = _now_iso()
        with self._tx() as con:
            cur = con.execute(
                """
                INSERT INTO campaigns (name, subject, message, format, attachments_json, days_json, time_hhmm, is_active, last_run_at, created_at, updated_at)
                VALUES (?, '', '', 'Plain Text', '[]', '[]', '07:00', 0, NULL, ?, ?)
                """,
                (name, now, now),
            )
            return int(cur.lastrowid)

    def update_campaign_name(self, campaign_id: int, name: str) -> None:
        name = (name or "").strip() or "Campaign"
        with self._tx() as con:
            con.execute(
                "UPDATE campaigns SET name=?, updated_at=? WHERE id=?",
                (name, _now_iso(), int(campaign_id)),
            )

    def set_campaign_template(
        self,
        campaign_id: int,
        subject: str,
        message: str,
        format: str,
        attachments_json: str = "[]",
    ) -> None:
        fmt = (format or "Plain Text").strip() or "Plain Text"
        with self._tx() as con:
            con.execute(
                """
                UPDATE campaigns
                SET subject=?, message=?, format=?, attachments_json=?, updated_at=?
                WHERE id=?
                """,
                (
                    subject or "",
                    message or "",
                    fmt,
                    attachments_json or "[]",
                    _now_iso(),
                    int(campaign_id),
                ),
            )

    def set_campaign_schedule(self, campaign_id: int, days: list[str], time_hhmm: str, is_active: bool) -> None:
        days_norm = [str(d).upper() for d in (days or [])]
        with self._tx() as con:
            con.execute(
                """
                UPDATE campaigns
                SET days_json=?, time_hhmm=?, is_active=?, updated_at=?
                WHERE id=?
                """,
                (json.dumps(days_norm), time_hhmm, 1 if is_active else 0, _now_iso(), int(campaign_id)),
            )

    def mark_campaign_run(self, campaign_id: int, run_at_iso: str) -> None:
        with self._tx() as con:
            con.execute(
                "UPDATE campaigns SET last_run_at=?, updated_at=? WHERE id=?",
                (run_at_iso, _now_iso(), int(campaign_id)),
            )

    def delete_campaign(self, campaign_id: int) -> None:
        with self._tx() as con:
            con.execute("DELETE FROM campaigns WHERE id=?", (int(campaign_id),))

    # ------------------ Recipients ------------------
    def upsert_recipients_pending(self, emails: Iterable[str]) -> tuple[int, int]:
        """
        Insert any new emails as pending; keep existing rows as-is.
        Returns (inserted_count, total_count_after).
        """
        inserted = 0
        now = _now_iso()
        with self._tx() as con:
            for raw in emails:
                e = normalize_email(raw)
                if not e:
                    continue
                cur = con.execute("SELECT email_id FROM recipients WHERE email_id=?", (e,))
                if cur.fetchone():
                    continue
                con.execute(
                    """
                    INSERT INTO recipients (email_id, status, last_sent_at, reply_detected, replied_at, created_at, updated_at)
                    VALUES (?, 'pending', NULL, 0, NULL, ?, ?)
                    """,
                    (e, now, now),
                )
                inserted += 1

            total = con.execute("SELECT COUNT(*) AS c FROM recipients").fetchone()["c"]
        return inserted, total

    def import_recipients_to_campaign(self, campaign_id: int, emails: Iterable[str]) -> tuple[int, int]:
        """
        Insert/update recipients for a campaign.
        Also upserts into global recipients table (to support global replied detection).
        Returns (inserted_into_campaign, total_in_campaign_after).
        """
        # Keep global table in sync for reply checker (non-destructive).
        self.upsert_recipients_pending(emails)

        inserted = 0
        now = _now_iso()
        with self._tx() as con:
            for raw in emails:
                e = normalize_email(raw)
                if not e:
                    continue
                cur = con.execute(
                    "SELECT email_id, status FROM campaign_recipients WHERE campaign_id=? AND email_id=?",
                    (int(campaign_id), e),
                ).fetchone()
                if cur:
                    continue
                # If globally replied, seed as replied in campaign as well.
                global_status = con.execute(
                    "SELECT status, replied_at, reply_detected FROM recipients WHERE email_id=?",
                    (e,),
                ).fetchone()
                status = "pending"
                replied_at = None
                reply_detected = 0
                if global_status and global_status["status"] == "replied":
                    status = "replied"
                    replied_at = global_status["replied_at"]
                    reply_detected = int(global_status["reply_detected"] or 0)

                con.execute(
                    """
                    INSERT INTO campaign_recipients (
                      campaign_id, email_id, status, last_sent_at, reply_detected, replied_at, created_at, updated_at
                    )
                    VALUES (?, ?, ?, NULL, ?, ?, ?, ?)
                    """,
                    (int(campaign_id), e, status, reply_detected, replied_at, now, now),
                )
                inserted += 1

            total = con.execute(
                "SELECT COUNT(*) AS c FROM campaign_recipients WHERE campaign_id=?",
                (int(campaign_id),),
            ).fetchone()["c"]
        return inserted, int(total)

    def list_campaign_recipients(self, campaign_id: int, include_replied: bool = True) -> list[str]:
        with self._tx() as con:
            if include_replied:
                rows = con.execute(
                    "SELECT email_id FROM campaign_recipients WHERE campaign_id=? ORDER BY email_id",
                    (int(campaign_id),),
                ).fetchall()
            else:
                rows = con.execute(
                    """
                    SELECT cr.email_id
                    FROM campaign_recipients cr
                    LEFT JOIN recipients r ON r.email_id = cr.email_id
                    WHERE cr.campaign_id=? AND cr.status!='replied' AND (r.status IS NULL OR r.status!='replied')
                    ORDER BY cr.email_id
                    """,
                    (int(campaign_id),),
                ).fetchall()
            return [r["email_id"] for r in rows]

    def get_sendable_campaign_recipients(self, campaign_id: int) -> list[str]:
        # Exclude globally replied and campaign replied.
        return self.list_campaign_recipients(int(campaign_id), include_replied=False)

    def mark_campaign_sent(self, campaign_id: int, email_id: str, sent_at_iso: str) -> None:
        e = normalize_email(email_id)
        with self._tx() as con:
            con.execute(
                """
                UPDATE campaign_recipients
                SET status='sent', last_sent_at=?, updated_at=?
                WHERE campaign_id=? AND email_id=?
                """,
                (sent_at_iso, _now_iso(), int(campaign_id), e),
            )
        # Preserve existing global behavior (mark_sent updates global table too).
        self.mark_sent(e, sent_at_iso)

    def mark_campaign_replied(self, campaign_id: int, email_id: str, replied_at_iso: Optional[str] = None) -> None:
        e = normalize_email(email_id)
        replied_at_iso = replied_at_iso or _now_iso()
        with self._tx() as con:
            con.execute(
                """
                UPDATE campaign_recipients
                SET status='replied', reply_detected=1, replied_at=?, updated_at=?
                WHERE campaign_id=? AND email_id=?
                """,
                (replied_at_iso, _now_iso(), int(campaign_id), e),
            )
        # Global replied stops future sends everywhere (recommended behavior).
        self.mark_replied(e, replied_at_iso=replied_at_iso)

    def list_recipients(self, include_replied: bool = True) -> list[str]:
        with self._tx() as con:
            if include_replied:
                rows = con.execute("SELECT email_id FROM recipients ORDER BY email_id").fetchall()
            else:
                rows = con.execute(
                    "SELECT email_id FROM recipients WHERE status!='replied' ORDER BY email_id"
                ).fetchall()
            return [r["email_id"] for r in rows]

    def get_recipient_status(self, email_id: str) -> Optional[str]:
        e = normalize_email(email_id)
        if not e:
            return None
        with self._tx() as con:
            row = con.execute(
                "SELECT status FROM recipients WHERE email_id=?",
                (e,),
            ).fetchone()
            return row["status"] if row else None

    def get_sendable_recipients(self) -> list[str]:
        with self._tx() as con:
            rows = con.execute(
                "SELECT email_id FROM recipients WHERE status!='replied' ORDER BY email_id"
            ).fetchall()
            return [r["email_id"] for r in rows]

    def list_recipient_records(self, status_filter: str = "all") -> list[RecipientRecord]:
        """
        status_filter: 'all' | 'replied' | 'not_replied'
        """
        status_filter = (status_filter or "all").strip().lower()
        with self._tx() as con:
            if status_filter == "replied":
                rows = con.execute(
                    """
                    SELECT email_id, status, last_sent_at, reply_detected, replied_at, created_at, updated_at
                    FROM recipients
                    WHERE status='replied'
                    ORDER BY replied_at DESC, email_id
                    """
                ).fetchall()
            elif status_filter == "not_replied":
                rows = con.execute(
                    """
                    SELECT email_id, status, last_sent_at, reply_detected, replied_at, created_at, updated_at
                    FROM recipients
                    WHERE status!='replied'
                    ORDER BY email_id
                    """
                ).fetchall()
            else:
                rows = con.execute(
                    """
                    SELECT email_id, status, last_sent_at, reply_detected, replied_at, created_at, updated_at
                    FROM recipients
                    ORDER BY email_id
                    """
                ).fetchall()
            return [dict(r) for r in rows]  # type: ignore[return-value]

    def list_campaign_recipient_status_records(
        self,
        campaign_id: Optional[int] = None,
        status_filter: str = "all",
    ) -> list[CampaignRecipientStatusRecord]:
        """
        Campaign-aware recipient records. If campaign_id is None, returns rows across all campaigns.

        status_filter: 'all' | 'replied' | 'not_replied' (based on effective status where global replied wins)
        """
        status_filter = (status_filter or "all").strip().lower()
        cid = int(campaign_id) if campaign_id is not None else None

        where_parts: list[str] = []
        params: list[object] = []
        if cid is not None:
            where_parts.append("c.id=?")
            params.append(cid)

        # effective replied if either campaign_recipients or global recipients marked replied
        if status_filter == "replied":
            where_parts.append("(cr.status='replied' OR r.status='replied')")
        elif status_filter in ("not_replied", "not replied", "notreplied"):
            where_parts.append("(cr.status!='replied' AND (r.status IS NULL OR r.status!='replied'))")

        where_sql = ""
        if where_parts:
            where_sql = "WHERE " + " AND ".join(where_parts)

        with self._tx() as con:
            rows = con.execute(
                f"""
                SELECT
                  c.id AS campaign_id,
                  c.name AS campaign_name,
                  cr.email_id AS email_id,
                  cr.status AS campaign_status,
                  r.status AS global_status,
                  cr.last_sent_at AS last_sent_at,
                  COALESCE(r.replied_at, cr.replied_at) AS replied_at,
                  CASE
                    WHEN (r.reply_detected=1 OR cr.reply_detected=1) THEN 1
                    ELSE 0
                  END AS reply_detected,
                  cr.created_at AS created_at,
                  cr.updated_at AS updated_at
                FROM campaign_recipients cr
                JOIN campaigns c ON c.id = cr.campaign_id
                LEFT JOIN recipients r ON r.email_id = cr.email_id
                {where_sql}
                ORDER BY c.id, cr.email_id
                """,
                tuple(params),
            ).fetchall()
            return [dict(r) for r in rows]  # type: ignore[return-value]

    def mark_sent(self, email_id: str, sent_at_iso: str) -> None:
        e = normalize_email(email_id)
        with self._tx() as con:
            con.execute(
                """
                UPDATE recipients
                SET status='sent', last_sent_at=?, updated_at=?
                WHERE email_id=?
                """,
                (sent_at_iso, _now_iso(), e),
            )

    def mark_replied(self, email_id: str, replied_at_iso: Optional[str] = None) -> None:
        e = normalize_email(email_id)
        replied_at_iso = replied_at_iso or _now_iso()
        with self._tx() as con:
            con.execute(
                """
                UPDATE recipients
                SET status='replied', reply_detected=1, replied_at=?, updated_at=?
                WHERE email_id=?
                """,
                (replied_at_iso, _now_iso(), e),
            )

    # ------------------ Idempotency ------------------
    def begin_cycle(self, cycle_key: str) -> bool:
        """Returns False if cycle already exists."""
        with self._tx() as con:
            try:
                con.execute(
                    "INSERT INTO send_cycles (cycle_key, started_at) VALUES (?, ?)",
                    (cycle_key, _now_iso()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def finish_cycle(self, cycle_key: str) -> None:
        with self._tx() as con:
            con.execute(
                "UPDATE send_cycles SET finished_at=? WHERE cycle_key=?",
                (_now_iso(), cycle_key),
            )

    def reserve_send_event(self, cycle_key: str, email_id: str) -> bool:
        """Returns False if already reserved for this cycle."""
        e = normalize_email(email_id)
        with self._tx() as con:
            try:
                con.execute(
                    "INSERT INTO send_events (cycle_key, email_id, created_at) VALUES (?,?,?)",
                    (cycle_key, e, _now_iso()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    # ------------------ Campaign idempotency ------------------
    def begin_campaign_cycle(self, campaign_id: int, cycle_key: str) -> bool:
        """Returns False if cycle already exists for this campaign."""
        with self._tx() as con:
            try:
                con.execute(
                    "INSERT INTO campaign_send_cycles (campaign_id, cycle_key, started_at) VALUES (?, ?, ?)",
                    (int(campaign_id), cycle_key, _now_iso()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def finish_campaign_cycle(self, campaign_id: int, cycle_key: str) -> None:
        with self._tx() as con:
            con.execute(
                """
                UPDATE campaign_send_cycles
                SET finished_at=?
                WHERE campaign_id=? AND cycle_key=?
                """,
                (_now_iso(), int(campaign_id), cycle_key),
            )

    def reserve_campaign_send_event(self, campaign_id: int, cycle_key: str, email_id: str) -> bool:
        """Returns False if already reserved for this campaign cycle."""
        e = normalize_email(email_id)
        with self._tx() as con:
            try:
                con.execute(
                    """
                    INSERT INTO campaign_send_events (campaign_id, cycle_key, email_id, created_at)
                    VALUES (?,?,?,?)
                    """,
                    (int(campaign_id), cycle_key, e, _now_iso()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    # ------------------ IMAP state ------------------
    def get_last_seen_uid(self) -> int:
        with self._tx() as con:
            row = con.execute("SELECT last_seen_uid FROM imap_state WHERE id=1").fetchone()
            return int(row["last_seen_uid"]) if row else 0

    def set_last_seen_uid(self, uid: int) -> None:
        with self._tx() as con:
            con.execute(
                "UPDATE imap_state SET last_seen_uid=?, updated_at=? WHERE id=1",
                (int(uid), _now_iso()),
            )

