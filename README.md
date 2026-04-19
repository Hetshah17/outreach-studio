# Professional Email Sender

Desktop bulk email application built with **CustomTkinter**. It supports single sends, manual bulk sends, **weekly automated sends**, **multi-list campaigns** with their own templates and schedules, and **IMAP-based reply detection** so addresses that have replied are skipped on future sends (including recurring runs).

---

## Features

### Single Email

- Compose to, CC, and BCC with **plain text** or **HTML** (including a starter HTML template).
- Attachments and drag-and-drop support for files.
- Send through the SMTP profile selected in **Settings**.

### Bulk Email

- Import recipients from **`.xlsx`**, **`.xls`**, or **`.csv`** (comma-separated by default).
- Preview table with per-recipient selection.
- Real-time progress and logging.
- Before sending, a **quick IMAP check** runs so recipients already marked as **replied** are skipped.

### Campaigns

Use **Campaigns** when you need more than one independent outreach track:

- **Create, rename, and delete** campaigns.
- **Separate recipient lists** per campaign (e.g. regions, segments).
- **Per-campaign template**: subject, body, format (plain/HTML), and attachments — stored in the database for scheduled sends (not whatever is typed on the Bulk tab at send time).
- **Weekly schedule** per campaign: enable the campaign, pick days, set time (`HH:MM` 24-hour), then save. A dedicated **campaign scheduler** runs alongside the legacy bulk scheduler.
- On each scheduled run the app uses the **saved campaign template** and **sendable campaign recipients** (excluding anyone marked **replied** globally or for that campaign).

### Reply detection (stop emailing people who answered)

- Uses **IMAP** (default host suited for Gmail; same account credentials as SMTP in typical Gmail setups).
- **Startup sync**: scans roughly the **last 7 days** of inbox headers to mark matching senders as replied.
- **Quick check** before bulk sends, legacy recurring runs, and campaign runs: recent inbox window so new replies are picked up without a full restart.
- When a recipient is marked **replied**, they are excluded from **global** sendable lists and **campaign** sendable lists going forward (`get_sendable_recipients` / `get_sendable_campaign_recipients`).

### Legacy weekly recurring bulk (Settings)

- **Settings → Recurring Bulk Schedule (Weekly)** controls the **original** flow: one global recipient list (from Bulk Email imports) and the **current Bulk Email tab** subject and message at run time.
- Runs on chosen weekdays at a set time while the **application is open** (APScheduler background jobs), with optional **catch-up** if a run was missed while the app was closed (best-effort).

**Legacy vs campaigns:** If you only use campaigns, turn off the legacy recurring schedule to avoid double-sending the same people.

### Recipient Status

- Table of reply/send state with filters.
- **Campaign filter**: *All (Global)*, *All Campaigns*, or a specific campaign.
- In campaign mode, columns include campaign name/id, per-campaign status, global status, and timestamps.
- **Export CSV** reflects the **currently filtered** view.

### Email History

- Sent messages are logged (recipient, subject, status, sender, attachments metadata where applicable).
- Export history to CSV/Excel from the UI.

### Other

- **Multiple SMTP profiles** (saved locally), profile picker, and optional **sound notifications** on send.
- **Light / dark** theme toggle.
- Persistent state in **`email_app_new/app_data/email_state.db`** (recipients, schedules, campaigns, idempotency for scheduled cycles).

---

## Requirements

- **Python 3.10+** recommended (the stack uses `pygame-ce` for wheels on newer Python versions; see `requirements.txt`).
- Network access for SMTP and IMAP.

---

## Installation

From the application directory:

```bash
cd email_app_new
pip install -r requirements.txt
```

Main dependencies include: `customtkinter`, `tkinterdnd2`, `pandas`, `openpyxl`, `schedule`, `APScheduler`, `pygame-ce`, `tkcalendar`.

---

## First-time setup (Gmail recommended)

1. **Google Account → Security**
   - Turn on **2-Step Verification**.
   - Open **App passwords**, create one for **Mail**, and copy the 16-character password (use this in the app, not your normal Gmail password).

2. **Run the app**

   ```bash
   cd email_app_new
   python professional_email_sender.py
   ```

3. **Settings tab**
   - Add a **profile**: profile name (shown as the sender display name), email, app password, SMTP server/port.
   - Pick the profile from the dropdown where the UI asks for the active sender.

### Email provider SMTP (reference)

| Provider        | SMTP server              | Port | Notes        |
|----------------|--------------------------|------|--------------|
| Gmail          | `smtp.gmail.com`         | 587  | TLS / STARTTLS; use **App Password** |
| Outlook/Hotmail| `smtp-mail.outlook.com`  | 587  | TLS / STARTTLS |
| Yahoo          | `smtp.mail.yahoo.com`    | 587  | TLS / STARTTLS |

### Sender name (what recipients see)

The **From** header uses your saved **Profile Name** and your email address, for example: `Jane Doe <you@gmail.com>`.

- Set **Profile Name** in **Settings** to match how you want to appear (you can align with **Gmail → Settings → Accounts → Send mail as**).
- If profile name is empty, only the email address is shown.

---

## Recipient file format (Bulk Email & Campaigns)

Accepted types: **`.xlsx`**, **`.xls`**, **`.csv`** (comma-separated unless your file uses another delimiter).

Include a column with addresses. The app recognizes column names (case-insensitive), including:

- `email`, `emails`, `email_address`, `email address`, `recipient`, `recipients`

If none match, the **first column** is treated as the email column.

Example:

| Name       | email              | Company  |
|-----------|--------------------|----------|
| John Smith| john@company.com   | ABC Corp |
| Jane Doe  | jane@business.org  | XYZ Ltd  |

---

## Usage overview

| Tab               | Purpose |
|-------------------|---------|
| **Single Email**  | One-off sends with optional HTML and attachments. |
| **Bulk Email**    | Import list, select recipients, send once; subject/body from this tab. |
| **Campaigns**     | Multiple lists, saved templates, weekly schedules per campaign. |
| **Email History** | Review and export sent mail. |
| **Recipient Status** | Global vs campaign view, export filtered CSV. |
| **Settings**      | Profiles, SMTP, **legacy weekly recurring bulk** schedule. |

### Campaigns workflow (short)

1. Open **Campaigns** → create or select a campaign.  
2. **Import recipients** (same column rules as Bulk Email).  
3. **Save template**: subject, message, format, attachments (paths stored for scheduled sends).  
4. Set **weekly schedule** (days + time), enable the campaign, **save**.  
5. Keep the app running (or rely on catch-up when you reopen, within scheduler limits).

### Scheduled sends — what content is used?

- **Legacy recurring (Settings):** uses the **Bulk Email** tab’s current subject and message + **global** recipient list from the database.  
- **Campaign schedules:** use each campaign’s **saved template** in the database, not the Bulk tab.

---

## Project layout

```text
BulkEmailSendProject/
├── README.md
└── email_app_new/
    ├── professional_email_sender.py   # Main UI & entry point
    ├── email_state_db.py              # SQLite persistence (recipients, campaigns, schedules)
    ├── recurring_scheduler.py         # APScheduler: legacy + campaign weekly jobs
    ├── imap_reply_checker.py          # IMAP reply sync / quick checks
    ├── requirements.txt
    ├── setup_guide.md                 # Optional longer setup notes
    └── app_data/
        └── email_state.db             # Created at runtime (local state)
```

---

## Security & privacy

- Store real credentials only in **local** profile/history files. Do **not** commit secrets to Git.
- A root `.gitignore` is configured to ignore common sensitive/local paths (e.g. virtualenvs, `app_data`, databases, and patterns you may use for local JSON/CSV). Adjust to your workflow if you need to version example config files.

If an app password was ever committed or shared, **revoke it** in Google Account settings and create a new one.

---

## Scheduling behavior (summary)

- Schedulers use **APScheduler** with **cron-style** weekday + time triggers, **one job per selected day**, coalescing and a **misfire grace** window so brief outages do not spam duplicate jobs.
- **While the app is open**, jobs fire on schedule; startup logic can **catch up** a missed legacy or campaign run in a controlled way (see `recurring_scheduler.py` for details).
- Each run uses **cycle / idempotency** keys in the database to reduce duplicate sends for the same time window.

---

## Troubleshooting

- **Recurring run skipped:** ensure a profile is selected, and for legacy mode that Bulk subject/message are set; for campaigns that the campaign template has subject and body.  
- **Replies not detected:** confirm IMAP works for your provider with the same credentials as SMTP (Gmail: app password, IMAP enabled).  
- **Nothing scheduled:** confirm the legacy or campaign schedule is **active** and at least one weekday is selected.