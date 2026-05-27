#!/usr/bin/env python3
"""
ArcaChat Server — chat-style messaging over Gmail API with OAuth2.
Serves a React frontend and provides a WebSocket API for real-time messaging.
"""

import asyncio
import base64
import hashlib
import json
import logging
import logging.handlers
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from datetime import datetime, timezone
from email.mime.text import MIMEText
from pathlib import Path

try:
    from aiohttp import web
    import aiohttp
except ImportError:
    import subprocess
    subprocess.check_call(["pip", "install", "aiohttp", "--break-system-packages", "-q"])
    from aiohttp import web
    import aiohttp

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

log = logging.getLogger("arcachat")

# ─── Config ──────────────────────────────────────────────────────────────────

if sys.platform == "win32":
    DATA_DIR = os.path.expanduser("~/ArcaChat")
else:
    DATA_DIR = os.path.expanduser("~/.arcachat")
DB_PATH = os.path.join(DATA_DIR, "messages.db")
TOKEN_PATH = os.path.join(DATA_DIR, "token.json")
CREDENTIALS_PATH = os.path.join(DATA_DIR, "credentials.json")
# When bundled with PyInstaller, static files are in a temp directory
if getattr(sys, 'frozen', False):
    STATIC_DIR = Path(sys._MEIPASS) / "static"
else:
    STATIC_DIR = Path(__file__).parent / "static"
POLL_INTERVAL = 10  # default fallback, overridden by smart polling
CHATMAIL_HEADER = "X-ChatMail-Id"
SUBJECT_PREFIX = "ArcaChatMessage"

# Smart polling intervals
POLL_FAST = 6       # seconds — active conversation
POLL_MEDIUM = 12    # seconds — recently active
POLL_SLOW = 120     # seconds — idle (2 minutes)
POLL_FAST_DURATION = 60    # stay fast for 60 seconds
POLL_MEDIUM_DURATION = 120  # stay medium for another 60 seconds (total 2 min)
SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
]


LOG_PATH = os.path.join(DATA_DIR, "arcachat.log")


def setup_logging():
    """Set up file logging and redirect stdout/stderr.

    This is critical for --noconsole PyInstaller builds where
    sys.stdout and sys.stderr are None on Windows.
    """
    os.makedirs(DATA_DIR, exist_ok=True)

    # File handler with rotation: 200KB max, 1 backup
    file_handler = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=200_000, backupCount=1, encoding="utf-8"
    )
    file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

    # Console handler (only when running from terminal with a real stdout)
    handlers = [file_handler]
    if sys.stdout is not None:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        handlers.append(console_handler)

    logging.basicConfig(level=logging.INFO, handlers=handlers)

    # Redirect stdout/stderr to log file so bare print() calls don't crash
    # under --noconsole (where sys.stdout is None)
    if getattr(sys, 'frozen', False) and sys.stdout is None:
        log_file = open(LOG_PATH, "a", encoding="utf-8")
        sys.stdout = log_file
        sys.stderr = log_file


def auto_copy_credentials():
    """If credentials.json is next to the .exe but not in DATA_DIR, copy it."""
    if os.path.exists(CREDENTIALS_PATH):
        return  # already in place

    # Find the directory where the .exe (or .py) lives
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(sys.executable)
    else:
        exe_dir = os.path.dirname(os.path.abspath(__file__))

    nearby = os.path.join(exe_dir, "credentials.json")
    if os.path.exists(nearby):
        os.makedirs(DATA_DIR, exist_ok=True)
        shutil.copy2(nearby, CREDENTIALS_PATH)
        log.info(f"Copied credentials.json from {exe_dir} to {DATA_DIR}")


def check_install_mode():
    """If the .exe is not in DATA_DIR, run as installer:
    copy itself + credentials.json + icon to DATA_DIR,
    create desktop shortcut, launch ArcaChat, and exit."""
    if not getattr(sys, 'frozen', False):
        return  # Running as .py script — skip install logic

    exe_path = os.path.abspath(sys.executable)
    exe_dir = os.path.dirname(exe_path)
    target_exe = os.path.join(DATA_DIR, "ArcaChat.exe")

    # Already in the right place — run normally
    if os.path.normcase(os.path.normpath(exe_dir)) == \
       os.path.normcase(os.path.normpath(DATA_DIR)):
        return

    log.info(f"Install mode: running from {exe_dir}, installing to {DATA_DIR}")
    os.makedirs(DATA_DIR, exist_ok=True)

    # Copy the .exe
    shutil.copy2(exe_path, target_exe)
    log.info(f"Copied exe to {target_exe}")

    # Copy credentials.json if present next to installer
    nearby_creds = os.path.join(exe_dir, "credentials.json")
    if os.path.exists(nearby_creds):
        shutil.copy2(nearby_creds, CREDENTIALS_PATH)
        log.info(f"Copied credentials.json to {DATA_DIR}")

    # Copy icon if present next to installer
    icon_path = os.path.join(DATA_DIR, "arcachat.ico")
    nearby_icon = os.path.join(exe_dir, "arcachat.ico")
    if os.path.exists(nearby_icon):
        shutil.copy2(nearby_icon, icon_path)
        log.info(f"Copied arcachat.ico to {DATA_DIR}")

    # Create desktop shortcut (Windows)
    if sys.platform == "win32":
        try:
            _create_desktop_shortcut(target_exe, icon_path)
            log.info("Desktop shortcut created.")
        except Exception as e:
            log.warning(f"Could not create desktop shortcut: {e}")

    # Launch ArcaChat.exe from the installed location
    log.info("Launching ArcaChat from installed location...")
    subprocess.Popen([target_exe], cwd=DATA_DIR)

    log.info("Install complete — exiting installer.")
    sys.exit(0)


def _create_desktop_shortcut(target_exe, icon_path):
    """Create a Windows desktop shortcut for ArcaChat."""
    if sys.platform != "win32":
        return

    desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    shortcut_path = os.path.join(desktop, "ArcaChat.lnk")

    # Use PowerShell to create the shortcut
    ps_script = f'''
$ws = New-Object -ComObject WScript.Shell
$sc = $ws.CreateShortcut("{shortcut_path}")
$sc.TargetPath = "{target_exe}"
$sc.WorkingDirectory = "{DATA_DIR}"
$sc.Description = "ArcaChat - Encrypted Chat over Gmail"
if (Test-Path "{icon_path}") {{ $sc.IconLocation = "{icon_path},0" }}
$sc.Save()
'''
    subprocess.run(
        ["powershell", "-Command", ps_script],
        capture_output=True, timeout=10
    )


# ─── Database ────────────────────────────────────────────────────────────────

def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id TEXT PRIMARY KEY,
            contact_email TEXT NOT NULL,
            direction TEXT NOT NULL,
            body TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            read INTEGER DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS contacts (
            email TEXT PRIMARY KEY,
            display_name TEXT,
            last_message_time TEXT,
            added_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_contact ON messages(contact_email, timestamp)")
    conn.commit()
    conn.close()


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# ─── Password Storage (plain text for now) ───────────────────────────────────

PASSWORDS_PATH = os.path.join(DATA_DIR, "passwords.json")

def _load_passwords():
    """Load contact passwords from file."""
    if os.path.exists(PASSWORDS_PATH):
        try:
            with open(PASSWORDS_PATH, "r") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def _save_passwords(passwords):
    """Save contact passwords to file."""
    with open(PASSWORDS_PATH, "w") as f:
        json.dump(passwords, f, indent=2)


# ─── Encryption ─────────────────────────────────────────────────────────────

def encrypt_message(plaintext: str, password: str) -> str:
    """Encrypt a message with AES-256-GCM using a password.
    Returns a base64-encoded string containing: nonce (12 bytes) + ciphertext + tag (16 bytes).
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    # Derive a 256-bit key from the password using SHA-256
    key = hashlib.sha256(password.encode("utf-8")).digest()

    # Generate a random 12-byte nonce
    nonce = os.urandom(12)

    # Encrypt
    aesgcm = AESGCM(key)
    ciphertext = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), None)

    # Combine nonce + ciphertext and encode as base64
    encrypted = base64.b64encode(nonce + ciphertext).decode("ascii")
    return encrypted


def decrypt_message(encrypted_text: str, password: str) -> str | None:
    """Decrypt a base64-encoded AES-256-GCM message using a password.
    Returns the plaintext, or None if decryption fails (wrong password or not encrypted).
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        # Decode from base64
        raw = base64.b64decode(encrypted_text)
        if len(raw) < 28:  # 12 (nonce) + 16 (tag) minimum
            return None

        # Split nonce and ciphertext
        nonce = raw[:12]
        ciphertext = raw[12:]

        # Derive key from password
        key = hashlib.sha256(password.encode("utf-8")).digest()

        # Decrypt
        aesgcm = AESGCM(key)
        plaintext = aesgcm.decrypt(nonce, ciphertext, None)
        return plaintext.decode("utf-8")
    except Exception:
        return None


# ─── Gmail API Transport ────────────────────────────────────────────────────

class GmailTransport:
    def __init__(self):
        self.service = None
        self.user_email = None
        self._creds = None

    def is_authenticated(self):
        return self._creds is not None and self._creds.valid

    def authenticate(self):
        """Run the OAuth2 flow. Returns the authenticated user's email."""
        creds = None

        # Check for existing token
        if os.path.exists(TOKEN_PATH):
            creds = Credentials.from_authorized_user_file(TOKEN_PATH, SCOPES)

        # Refresh or get new credentials
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                except Exception as e:
                    log.warning(f"Token refresh failed: {e}")
                    log.info("Removing expired token, starting fresh OAuth flow...")
                    os.remove(TOKEN_PATH)
                    creds = None

            if not creds or not creds.valid:
                if not os.path.exists(CREDENTIALS_PATH):
                    raise FileNotFoundError(
                        f"Missing {CREDENTIALS_PATH}\n"
                        "Download your OAuth credentials from Google Cloud Console "
                        "and save them as ~/.chatmail/credentials.json"
                    )
                flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_PATH, SCOPES)
                creds = flow.run_local_server(port=8098, open_browser=True)

            # Save token for next time
            with open(TOKEN_PATH, "w") as f:
                f.write(creds.to_json())

        self._creds = creds
        self.service = build("gmail", "v1", credentials=creds)

        # Get user's email
        profile = self.service.users().getProfile(userId="me").execute()
        self.user_email = profile["emailAddress"]
        log.info(f"Authenticated as {self.user_email}")
        return self.user_email

    def send_message(self, to_email: str, body: str, msg_id: str) -> bool:
        """Send an ArcaChat message via Gmail API."""
        try:
            msg = MIMEText(body, "plain", "utf-8")
            msg["To"] = to_email
            msg["Subject"] = SUBJECT_PREFIX
            msg[CHATMAIL_HEADER] = msg_id

            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
            result = self.service.users().messages().send(
                userId="me", body={"raw": raw}
            ).execute()

            log.info(f"Sent message to {to_email} (Gmail ID: {result['id']})")
            return True
        except HttpError as e:
            log.error(f"Gmail API send error: {e}")
            return False

    def fetch_new_messages(self):
        """Fetch new ArcaChat messages via Gmail API."""
        messages = []
        try:
            # Search for unread ArcaChat messages
            # Quote the subject to handle brackets properly
            query = f"subject:{SUBJECT_PREFIX} is:unread"
            log.debug(f"Polling with query: {query}")
            results = self.service.users().messages().list(
                userId="me", q=query, maxResults=20
            ).execute()

            msg_list = results.get("messages", [])
            log.debug(f"Found {len(msg_list)} unread ArcaChat messages")
            if not msg_list:
                return messages

            for msg_ref in msg_list:
                try:
                    msg = self.service.users().messages().get(
                        userId="me", id=msg_ref["id"], format="full"
                    ).execute()

                    headers = {h["name"]: h["value"] for h in msg["payload"]["headers"]}
                    chatmail_id = headers.get(CHATMAIL_HEADER, "")
                    from_raw = headers.get("From", "")
                    date_str = headers.get("Date", "")

                    # Extract email from "Name <email>" format
                    if "<" in from_raw:
                        from_email = from_raw.split("<")[1].rstrip(">")
                    else:
                        from_email = from_raw

                    # For self-messages, modify the ID so it doesn't conflict
                    # with the "sent" copy already in the database
                    is_self = from_email.lower() == self.user_email.lower()
                    if is_self and chatmail_id:
                        chatmail_id = chatmail_id + "-recv"

                    # Extract body
                    body = self._extract_body(msg["payload"])

                    # Parse timestamp from internal date (ms since epoch)
                    ts = datetime.fromtimestamp(
                        int(msg["internalDate"]) / 1000, tz=timezone.utc
                    ).isoformat()

                    messages.append({
                        "id": chatmail_id or str(uuid.uuid4()),
                        "from": from_email.lower(),
                        "body": body.strip(),
                        "timestamp": ts,
                        "gmail_id": msg_ref["id"],
                    })

                    # Mark as read
                    self.service.users().messages().modify(
                        userId="me", id=msg_ref["id"],
                        body={"removeLabelIds": ["UNREAD"]}
                    ).execute()

                except Exception as e:
                    log.error(f"Error processing message {msg_ref['id']}: {e}")
                    continue

        except HttpError as e:
            log.error(f"Gmail API fetch error: {e}")

        return messages

    def _extract_body(self, payload):
        """Extract text body from Gmail message payload. Tries plain text first, falls back to HTML."""
        plain = self._find_part(payload, "text/plain")
        if plain:
            return plain

        html = self._find_part(payload, "text/html")
        if html:
            return self._strip_html(html)

        return ""

    def _find_part(self, payload, mime_type):
        """Find and decode a specific MIME type from the payload."""
        if payload.get("mimeType") == mime_type and payload.get("body", {}).get("data"):
            return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")

        if payload.get("parts"):
            for part in payload["parts"]:
                result = self._find_part(part, mime_type)
                if result:
                    return result
        return None

    def _strip_html(self, html):
        """Strip HTML tags to get plain text."""
        import re
        # Replace <br>, <p>, <div> with newlines
        text = re.sub(r'<br\s*/?>|</p>|</div>', '\n', html, flags=re.IGNORECASE)
        # Remove all other tags
        text = re.sub(r'<[^>]+>', '', text)
        # Decode common HTML entities
        text = text.replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>')
        text = text.replace('&nbsp;', ' ').replace('&quot;', '"').replace('&#39;', "'")
        # Clean up whitespace
        lines = [line.strip() for line in text.split('\n')]
        return '\n'.join(line for line in lines if line).strip()


# ─── WebSocket Manager ───────────────────────────────────────────────────────

class ConnectionManager:
    def __init__(self):
        self.connections: list[web.WebSocketResponse] = []

    async def connect(self, ws):
        self.connections.append(ws)

    async def disconnect(self, ws):
        if ws in self.connections:
            self.connections.remove(ws)

    async def broadcast(self, message: dict):
        dead = []
        for ws in self.connections:
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.connections.remove(ws)


manager = ConnectionManager()
transport = GmailTransport()
app_state = {"configured": False}

# Smart polling state
poll_state = {
    "boost_time": 0,  # timestamp when last boost was triggered
}

def get_poll_interval():
    """Calculate current poll interval based on time since last boost."""
    elapsed = time.time() - poll_state["boost_time"]
    if elapsed < POLL_FAST_DURATION:
        return POLL_FAST
    elif elapsed < POLL_MEDIUM_DURATION:
        return POLL_MEDIUM
    else:
        return POLL_SLOW

def trigger_poll_boost():
    """Reset polling to fast mode."""
    poll_state["boost_time"] = time.time()
    log.info(f"Poll boost triggered — polling every {POLL_FAST}s")


# ─── Background Polling ─────────────────────────────────────────────────────

async def poll_inbox():
    """Poll Gmail for new ArcaChat messages with smart intervals."""
    while True:
        interval = get_poll_interval()
        await asyncio.sleep(interval)
        if not app_state["configured"]:
            continue
        try:
            log.info(f"Polling Gmail (interval: {interval}s)...")
            messages = await asyncio.get_event_loop().run_in_executor(
                None, transport.fetch_new_messages
            )
            log.info(f"Poll found {len(messages)} new message(s)")
            if messages:
                trigger_poll_boost()  # Got messages — speed up polling
            passwords = _load_passwords()
            db = get_db()
            for msg in messages:
                existing = db.execute("SELECT id FROM messages WHERE id = ?", (msg["id"],)).fetchone()
                if existing:
                    continue

                contact = db.execute("SELECT email FROM contacts WHERE email = ?", (msg["from"],)).fetchone()
                if not contact:
                    name = msg["from"].split("@")[0].replace(".", " ").title()
                    db.execute(
                        "INSERT INTO contacts (email, display_name, last_message_time, added_at) VALUES (?, ?, ?, ?)",
                        (msg["from"], name, msg["timestamp"], datetime.now(timezone.utc).isoformat()),
                    )

                # Try to decrypt if we have a password for this contact
                body = msg["body"]
                password = passwords.get(msg["from"])
                # Check if message looks encrypted (base64-only, no spaces, reasonable length)
                looks_encrypted = len(body) > 20 and " " not in body.strip() and not any(c in body for c in "\n\t<>")
                if password and looks_encrypted:
                    decrypted = decrypt_message(body, password)
                    if decrypted is not None:
                        body = decrypted
                        log.info(f"Message from {msg['from']} decrypted successfully")
                    else:
                        body = "\U0001F512 Could not decrypt \u2014 wrong password?"
                        log.warning(f"Message from {msg['from']} could not be decrypted")
                elif not password and looks_encrypted:
                    body = "\U0001F512 Encrypted message \u2014 no password set for this contact"
                    log.warning(f"Encrypted message from {msg['from']} but no password configured")

                db.execute(
                    "INSERT INTO messages (id, contact_email, direction, body, timestamp) VALUES (?, ?, ?, ?, ?)",
                    (msg["id"], msg["from"], "received", body, msg["timestamp"]),
                )
                db.execute(
                    "UPDATE contacts SET last_message_time = ? WHERE email = ?",
                    (msg["timestamp"], msg["from"]),
                )
                db.commit()

                await manager.broadcast({
                    "type": "new_message",
                    "message": {
                        "id": msg["id"],
                        "contact_email": msg["from"],
                        "direction": "received",
                        "body": body,
                        "timestamp": msg["timestamp"],
                    },
                })
            db.close()
        except Exception as e:
            log.error(f"Poll error: {e}")


# ─── WebSocket Handler ──────────────────────────────────────────────────────

async def handle_ws(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    await manager.connect(ws)
    log.info("WebSocket client connected")

    try:
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                data = json.loads(msg.data)
                await handle_ws_message(ws, data)
            elif msg.type == aiohttp.WSMsgType.ERROR:
                log.error(f"WebSocket error: {ws.exception()}")
    finally:
        await manager.disconnect(ws)
        log.info("WebSocket client disconnected")

    return ws


async def handle_ws_message(ws, data: dict):
    action = data.get("action")

    if action == "send_message":
        contact_email = data["contact_email"].lower().strip()
        if "@" not in contact_email:
            contact_email = contact_email + "@gmail.com"
        body = data["body"]
        msg_id = str(uuid.uuid4())
        timestamp = datetime.now(timezone.utc).isoformat()

        # Encrypt if password is set for this contact
        passwords = _load_passwords()
        password = passwords.get(contact_email)
        if password:
            send_body = encrypt_message(body, password)
            log.info(f"Message encrypted for {contact_email}")
        else:
            send_body = body

        if app_state["configured"] and transport.is_authenticated():
            success = await asyncio.get_event_loop().run_in_executor(
                None, transport.send_message, contact_email, send_body, msg_id
            )
        else:
            success = True  # demo mode

        if success:
            trigger_poll_boost()  # Expecting a reply — speed up polling
            db = get_db()
            db.execute(
                "INSERT INTO messages (id, contact_email, direction, body, timestamp) VALUES (?, ?, ?, ?, ?)",
                (msg_id, contact_email, "sent", body, timestamp),
            )
            db.execute(
                "UPDATE contacts SET last_message_time = ? WHERE email = ?",
                (timestamp, contact_email),
            )
            db.commit()
            db.close()

            await manager.broadcast({
                "type": "new_message",
                "message": {
                    "id": msg_id,
                    "contact_email": contact_email,
                    "direction": "sent",
                    "body": body,
                    "timestamp": timestamp,
                },
            })
        else:
            await ws.send_json({"type": "error", "message": "Failed to send message"})

    elif action == "get_contacts":
        db = get_db()
        rows = db.execute(
            "SELECT c.email, c.display_name, c.last_message_time, "
            "(SELECT body FROM messages WHERE contact_email = c.email ORDER BY timestamp DESC LIMIT 1) as last_message, "
            "(SELECT COUNT(*) FROM messages WHERE contact_email = c.email AND direction = 'received' AND read = 0) as unread "
            "FROM contacts c ORDER BY c.last_message_time DESC"
        ).fetchall()
        contacts = [dict(r) for r in rows]
        db.close()
        await ws.send_json({"type": "contacts", "contacts": contacts})

    elif action == "get_messages":
        contact_email = data["contact_email"]
        db = get_db()
        rows = db.execute(
            "SELECT * FROM messages WHERE contact_email = ? ORDER BY timestamp ASC",
            (contact_email,),
        ).fetchall()
        messages = [dict(r) for r in rows]
        db.execute(
            "UPDATE messages SET read = 1 WHERE contact_email = ? AND direction = 'received'",
            (contact_email,),
        )
        db.commit()
        db.close()
        await ws.send_json({"type": "messages", "contact_email": contact_email, "messages": messages})

    elif action == "add_contact":
        contact_email = data["email"].lower().strip()
        if "@" not in contact_email:
            contact_email = contact_email + "@gmail.com"
        display_name = data.get("name", "").strip()
        if not display_name:
            display_name = contact_email.split("@")[0].replace(".", " ").title()
        db = get_db()
        try:
            db.execute(
                "INSERT INTO contacts (email, display_name, added_at) VALUES (?, ?, ?)",
                (contact_email, display_name, datetime.now(timezone.utc).isoformat()),
            )
            db.commit()
        except sqlite3.IntegrityError:
            pass
        db.close()
        await ws.send_json({"type": "contact_added", "email": contact_email, "name": display_name})

    elif action == "edit_contact":
        contact_email = data["email"].lower()
        display_name = data.get("name", "").strip()
        if display_name:
            db = get_db()
            db.execute("UPDATE contacts SET display_name = ? WHERE email = ?", (display_name, contact_email))
            db.commit()
            db.close()
            await ws.send_json({"type": "contact_edited", "email": contact_email, "name": display_name})

    elif action == "delete_contact":
        contact_email = data["email"]
        db = get_db()
        db.execute("DELETE FROM messages WHERE contact_email = ?", (contact_email,))
        db.execute("DELETE FROM contacts WHERE email = ?", (contact_email,))
        db.commit()
        db.close()
        # Also remove password
        passwords = _load_passwords()
        if contact_email in passwords:
            del passwords[contact_email]
            _save_passwords(passwords)
        await ws.send_json({"type": "contact_deleted", "email": contact_email})

    elif action == "set_password":
        email = data["email"].lower()
        password = data.get("password", "")
        passwords = _load_passwords()
        if password:
            passwords[email] = password
        elif email in passwords:
            del passwords[email]
        _save_passwords(passwords)
        await ws.send_json({"type": "passwords", "passwords": passwords})

    elif action == "get_passwords":
        passwords = _load_passwords()
        await ws.send_json({"type": "passwords", "passwords": passwords})

    elif action == "get_config":
        await ws.send_json({
            "type": "config",
            "configured": app_state["configured"],
            "email": transport.user_email or "",
        })

    elif action == "poll_boost":
        trigger_poll_boost()
        await ws.send_json({"type": "poll_status", "interval": POLL_FAST})

    elif action == "sync":
        trigger_poll_boost()
        # Immediately poll in addition to boosting the interval
        if app_state["configured"]:
            try:
                messages = await asyncio.get_event_loop().run_in_executor(
                    None, transport.fetch_new_messages
                )
                log.info(f"Sync: found {len(messages)} new message(s)")
                passwords = _load_passwords()
                db = get_db()
                for msg in messages:
                    existing = db.execute("SELECT id FROM messages WHERE id = ?", (msg["id"],)).fetchone()
                    if existing:
                        continue
                    contact = db.execute("SELECT email FROM contacts WHERE email = ?", (msg["from"],)).fetchone()
                    if not contact:
                        name = msg["from"].split("@")[0].replace(".", " ").title()
                        db.execute(
                            "INSERT INTO contacts (email, display_name, last_message_time, added_at) VALUES (?, ?, ?, ?)",
                            (msg["from"], name, msg["timestamp"], datetime.now(timezone.utc).isoformat()),
                        )
                    body = msg["body"]
                    password = passwords.get(msg["from"])
                    looks_encrypted = len(body) > 20 and " " not in body.strip() and not any(c in body for c in "\n\t<>")
                    if password and looks_encrypted:
                        decrypted = decrypt_message(body, password)
                        if decrypted is not None:
                            body = decrypted
                        else:
                            body = "\U0001F512 Could not decrypt \u2014 wrong password?"
                    elif not password and looks_encrypted:
                        body = "\U0001F512 Encrypted message \u2014 no password set for this contact"
                    db.execute(
                        "INSERT INTO messages (id, contact_email, direction, body, timestamp) VALUES (?, ?, ?, ?, ?)",
                        (msg["id"], msg["from"], "received", body, msg["timestamp"]),
                    )
                    db.execute(
                        "UPDATE contacts SET last_message_time = ? WHERE email = ?",
                        (msg["timestamp"], msg["from"]),
                    )
                    db.commit()
                    await manager.broadcast({
                        "type": "new_message",
                        "message": {
                            "id": msg["id"],
                            "contact_email": msg["from"],
                            "direction": "received",
                            "body": body,
                            "timestamp": msg["timestamp"],
                        },
                    })
                db.close()
            except Exception as e:
                log.error(f"Sync error: {e}")
        await ws.send_json({"type": "sync_done"})

    elif action == "quit":
        log.info("Quit requested by user — shutting down.")
        await ws.send_json({"type": "quit_ack"})

        def force_quit():
            import signal
            time.sleep(0.5)
            if sys.platform == "win32":
                # Kill all processes with our name — handles PyInstaller's child process
                os.system(f'taskkill /F /IM ArcaChat.exe >nul 2>&1')
            os._exit(0)

        threading.Thread(target=force_quit, daemon=True).start()


# ─── HTTP Routes ─────────────────────────────────────────────────────────────

async def handle_index(request):
    return web.FileResponse(STATIC_DIR / "index.html")


async def start_background_tasks(app):
    app["poller"] = asyncio.create_task(poll_inbox())


async def cleanup_background_tasks(app):
    app["poller"].cancel()
    try:
        await app["poller"]
    except asyncio.CancelledError:
        pass


def main():
    setup_logging()
    check_install_mode()
    auto_copy_credentials()
    init_db()
    trigger_poll_boost()  # Start with fast polling

    port = int(os.environ.get("PORT", 8099))

    # Attempt OAuth authentication before starting server
    has_credentials = os.path.exists(CREDENTIALS_PATH)
    if has_credentials:
        try:
            print("\n  Authenticating with Google...")
            email = transport.authenticate()
            app_state["configured"] = True
            print(f"  Signed in as {email}\n")
        except Exception as e:
            log.error(f"Authentication failed: {e}")
            print(f"\n  Authentication failed: {e}")
            print(f"  Starting in demo mode.\n")
    else:
        print(f"""
  No credentials.json found at {CREDENTIALS_PATH}

  To use with Gmail:
  1. Go to https://console.cloud.google.com
  2. Create a project and enable the Gmail API
  3. Create OAuth 2.0 credentials (Desktop app)
  4. Download the JSON and save as:
     {CREDENTIALS_PATH}
  5. Restart ArcaChat

  Starting in demo mode for now.
""")

    app = web.Application()
    app.on_startup.append(start_background_tasks)
    app.on_cleanup.append(cleanup_background_tasks)

    app.router.add_get("/ws", handle_ws)
    app.router.add_get("/", handle_index)
    app.router.add_static("/static/", STATIC_DIR)

    print(f"""
╔══════════════════════════════════════════════╗
║              ArcaChat v0.1                   ║
║                                              ║
║   Open: http://localhost:{port}                ║
║   Status: {"Gmail connected ✓" if app_state["configured"] else "Demo mode (no Gmail)"}          ║
║   Log:    {LOG_PATH:<36s}║
║                                              ║
╚══════════════════════════════════════════════╝
    """)

    def open_browser():
        time.sleep(1.5)
        webbrowser.open(f"http://localhost:{port}")
    threading.Thread(target=open_browser, daemon=True).start()

    web.run_app(app, host="0.0.0.0", port=port, print=None)


if __name__ == "__main__":
    main()
