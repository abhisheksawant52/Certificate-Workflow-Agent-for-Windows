"""Local Windows assistant for the SBY certificate workflow."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import unicodedata
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tkinter import BOTH, END, LEFT, RIGHT, X, Y, BooleanVar, StringVar, Tk, filedialog, messagebox, ttk

# pythonw has no console and can leave stdout/stderr unset. rembg/tqdm and
# native Python dependencies may still write progress or diagnostics there.
# Point missing streams at the OS null device so the GUI workflow doesn't fail
# with AttributeError: 'NoneType' object has no attribute 'write'.
_NULL_OUTPUT = None
if sys.stdout is None or sys.stderr is None:
    _NULL_OUTPUT = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = _NULL_OUTPUT
    if sys.stderr is None:
        sys.stderr = _NULL_OUTPUT
if sys.stdin is None:
    sys.stdin = open(os.devnull, "r", encoding="utf-8")

# Older installs used a pip --target vendor folder. Prefer the isolated venv
# when running from it, and keep vendor as a migration fallback for older launchers.
VENDOR_DIR = Path(__file__).parent / "vendor"
if VENDOR_DIR.is_dir() and sys.prefix == sys.base_prefix:
    sys.path.insert(0, str(VENDOR_DIR))

APP_NAME = "Certificate Workflow Agent"
BUILD_LABEL = "PDF-check-4-cache"
FORM_URL = "https://forms.gle/2rU4eVKVa5N7ymzAA"
SHEET_URL = "https://docs.google.com/spreadsheets/d/1hU4se6mJNNvJOOm3DWlNUlerMIxIX09Vs7GZRb_F7CY/edit?gid=1187210746#gid=1187210746"
TEACHLOOP_TEMPLATES = "https://go.teachloop.in/v2/location/b056oTOqKZWYplrahb8W/conversations/templates"
TEACHLOOP_CERTS = "https://go.teachloop.in/v2/location/b056oTOqKZWYplrahb8W/memberships/certificates/create-certificates"
SBY_LOGIN = "https://sby.yoga/admin/login"
SBY_REGISTRY = "https://sby.yoga/admin/certificates"

BASE = Path(os.environ.get("CERT_AGENT_DATA_DIR", str(Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "CertificateWorkflowAgent")))
BASE.mkdir(parents=True, exist_ok=True)
DB = BASE / "workflow.sqlite3"
CONFIG = BASE / "settings.json"
FALLBACK_CONFIG = Path(__file__).parent / "agent_data" / "settings.json"
TOKEN = BASE / "google-token.json"
PHOTO_DIR = BASE / "photos"
PHOTO_DIR.mkdir(parents=True, exist_ok=True)
DEFAULTS = {
    "spreadsheet_id": "1hU4se6mJNNvJOOm3DWlNUlerMIxIX09Vs7GZRb_F7CY",
    "sheet_gid": "1187210746",
    "drive_folder_id": "",
    "name_header": "",
    "last_name_header": "",
    "email_header": "",
    "date_header": "",
    "photo_upload_header": "",
    "member_id_header": "",
    "course_header": "",
    "google_client_file": "credentials.json",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def match_course_option(sheet_value: str, certificate_text: str, options: list[str]) -> str:
    """Match a sheet batch label or the course printed on the TeachLoop PDF."""
    clean_options = [str(option).strip() for option in options if str(option).strip()]
    wanted = norm(sheet_value)
    exact = next((option for option in clean_options if norm(option) == wanted and wanted), "")
    if exact:
        return exact

    ignored = {"a", "an", "and", "the", "course", "certificate", "certificates", "hrs", "hr", "hours", "month",
               "months", "year", "years", "successfully", "completed", "training",
               "instructor", "level", "with", "for", "of", "batch"}
    wanted_tokens = {token for token in wanted.split() if token not in ignored and not token.isdigit()}
    if wanted_tokens:
        batch_matches = [option for option in clean_options
                         if wanted_tokens.issubset(set(norm(option).split()))]
        if len(batch_matches) == 1:
            return batch_matches[0]

    context_tokens = {token for token in norm(certificate_text).split()
                      if token not in ignored and not token.isdigit()}
    scored = []
    for option in clean_options:
        option_tokens = {token for token in norm(option).split()
                         if token not in ignored and not token.isdigit()}
        if len(option_tokens) < 2:
            continue
        coverage = len(option_tokens & context_tokens) / len(option_tokens)
        scored.append((coverage, option))
    scored.sort(reverse=True)
    if scored and scored[0][0] >= 0.8:
        if len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.2:
            return scored[0][1]
    return ""


def read_teachloop_certificate(pdf_path: str | Path, expected_name: str = "") -> dict[str, str]:
    """Read the recipient, trainee ID, date, and printable text from TeachLoop's PDF."""
    from pypdf import PdfReader

    path = Path(pdf_path or "")
    if not path.is_file():
        return {"name": "", "member_id": "", "issue_date": "", "text": ""}
    # TeachLoop's downloaded filename often includes the course title even
    # when the PDF has no extractable text layer.
    text = f"{path.stem} " + " ".join(
        page.extract_text() or "" for page in PdfReader(str(path), strict=False).pages)
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines() if line.strip()]

    # Prefer the exact recipient line from the certificate; use the sheet name
    # only as a search key in case the PDF reader splits that line differently.
    wanted = norm(expected_name)
    name = next((line for line in lines if wanted and norm(line) == wanted), "")
    if not name:
        for index, line in enumerate(lines):
            if "successfully completed" in norm(line) and index:
                candidate = lines[index - 1]
                if len(norm(candidate).split()) >= 2 and not any(
                        marker in norm(candidate) for marker in ("institute", "shyambhai yoga", "new age")):
                    name = candidate
                break

    match = re.search(r"(?:trainee|member)\s*id\s*[:#-]?\s*([A-Za-z0-9][A-Za-z0-9-]{3,})", text, re.I)
    member_id = match.group(1) if match else ""
    issue_date = ""
    issued = re.search(r"issued\s*on\s*:?\s*(.{1,40})", text, re.I)
    if issued:
        try:
            parsed = AgentApp._issued_date_from_text(issued.group(1))
            issue_date = parsed.strftime("%Y-%m-%d") if parsed else ""
        except AttributeError:
            pass
    return {"name": name, "member_id": member_id, "issue_date": issue_date, "text": text}


def validate_certificate_pdf(pdf_path: str | Path, source_pdf: str | Path = "", expected_name: str = "") -> dict[str, int | str]:
    """Reject empty, unreadable, or wrong-recipient final PDFs before SBY upload."""
    from pypdf import PdfReader

    path = Path(pdf_path or "")
    if not path.is_file() or path.stat().st_size < 1024:
        raise ValueError("The final certificate PDF is missing or unexpectedly small.")
    reader = PdfReader(str(path), strict=False)
    if reader.is_encrypted or not reader.pages:
        raise ValueError("The final certificate PDF cannot be opened or has no pages.")
    content = " ".join(page.extract_text() or "" for page in reader.pages)
    target_name = norm(expected_name)
    source_path = Path(source_pdf or "")
    source_text = ""
    if target_name and source_path.is_file():
        try:
            source_text = " ".join(page.extract_text() or "" for page in PdfReader(str(source_path), strict=False).pages)
        except Exception:
            source_text = ""
        if target_name in norm(source_text) and target_name not in norm(content):
            raise ValueError(f"The final PDF does not contain the expected recipient name: {expected_name}.")
    has_page_structure = False
    for page in reader.pages:
        if page.get("/Contents") is not None or page.get("/Resources") is not None:
            has_page_structure = True
            break
    if not has_page_structure or (source_text and target_name in norm(source_text) and not content.strip()):
        raise ValueError("The final certificate PDF appears blank or lost the TeachLoop page content.")
    return {"pages": len(reader.pages), "bytes": path.stat().st_size, "text_chars": len(content)}


def sby_pdf_upload_visible(page) -> bool:
    try:
        marker = page.get_by_text(re.compile(r"PDF uploaded", re.I))
        return any(marker.nth(i).is_visible() for i in range(marker.count()))
    except Exception:
        return False


def sby_duplicate_member_id_error(text: str) -> bool:
    normalized = norm(text)
    patterns = (
        r"member\s*id.{0,60}(already\s*exists|duplicate|already\s*used|in\s*use)",
        r"(already\s*exists|duplicate|already\s*used|in\s*use).{0,60}member\s*id",
        r"certificate.{0,60}(member\s*id|trainee\s*id).{0,60}(exists|duplicate)",
    )
    return any(re.search(pattern, normalized, re.I) for pattern in patterns)


def db_conn():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    c.execute("""CREATE TABLE IF NOT EXISTS submissions (
        key TEXT PRIMARY KEY, sheet_row INTEGER NOT NULL, payload TEXT NOT NULL,
        photo_id TEXT, photo_name TEXT, photo_path TEXT, photo_score REAL,
        stage TEXT NOT NULL DEFAULT 'new', source_certificate TEXT,
        final_certificate TEXT, registry_reference TEXT, updated TEXT NOT NULL,
        error TEXT, photo_processed INTEGER NOT NULL DEFAULT 0,
        photo_reviewed INTEGER NOT NULL DEFAULT 0, teachloop_issue_date TEXT,
        teachloop_raw_json TEXT
    )""")
    for column, definition in (("photo_processed", "INTEGER NOT NULL DEFAULT 0"),
                               ("photo_reviewed", "INTEGER NOT NULL DEFAULT 0"),
                               ("teachloop_issue_date", "TEXT"),
                               ("teachloop_raw_json", "TEXT")):
        try:
            c.execute(f"ALTER TABLE submissions ADD COLUMN {column} {definition}")
        except sqlite3.OperationalError:
            pass
    return c


def load_config():
    # Some managed Windows installations allow reading LocalAppData but deny
    # writes from a packaged/Store Python process. Prefer the workspace fallback
    # once it has been created so saved GUI settings remain stable across runs.
    paths = [FALLBACK_CONFIG, CONFIG] if FALLBACK_CONFIG.exists() else [CONFIG, FALLBACK_CONFIG]
    data = {}
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            break
        except (OSError, json.JSONDecodeError):
            continue
    return {**DEFAULTS, **data}


def save_config(data):
    payload = json.dumps(data, indent=2)
    target = FALLBACK_CONFIG if FALLBACK_CONFIG.exists() else CONFIG
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload, encoding="utf-8")
    except PermissionError:
        FALLBACK_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        FALLBACK_CONFIG.write_text(payload, encoding="utf-8")


class GoogleConnector:
    def __init__(self, config):
        self.config = config
        self.sheets = self.drive = None

    def connect(self):
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build

        scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly",
                  "https://www.googleapis.com/auth/drive.readonly"]
        creds = None
        if TOKEN.exists():
            creds = Credentials.from_authorized_user_file(str(TOKEN), scopes)
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        if not creds or not creds.valid:
            client = Path(self.config["google_client_file"]).expanduser()
            if not client.is_absolute():
                client = Path(__file__).parent / client
            if not client.exists():
                raise FileNotFoundError(f"Google OAuth client file not found: {client}\nSee README.md to create a Desktop OAuth client.")
            flow = InstalledAppFlow.from_client_secrets_file(str(client), scopes)
            creds = flow.run_local_server(port=0, open_browser=True)
            TOKEN.write_text(creds.to_json(), encoding="utf-8")
        self.sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
        self.drive = build("drive", "v3", credentials=creds, cache_discovery=False)
        return True

    def read_rows(self):
        meta = self.sheets.spreadsheets().get(
            spreadsheetId=self.config["spreadsheet_id"],
            fields="sheets(properties(sheetId,title))").execute()
        gid = int(self.config["sheet_gid"])
        tab = next((s["properties"]["title"] for s in meta.get("sheets", [])
                    if s["properties"]["sheetId"] == gid), None)
        if not tab:
            raise ValueError(f"Sheet tab gid {gid} was not found in the spreadsheet.")
        safe_tab = tab.replace("'", "''")
        vals = self.sheets.spreadsheets().values().get(
            spreadsheetId=self.config["spreadsheet_id"], range=f"'{safe_tab}'!A:ZZ").execute().get("values", [])
        if not vals:
            return []
        raw_headers = [str(h).strip() for h in vals[0]]
        seen, headers = {}, []
        for j, header in enumerate(raw_headers):
            label = header or f"(blank column {j + 1})"
            seen[label] = seen.get(label, 0) + 1
            headers.append(label if seen[label] == 1 else f"{label} [{seen[label]}]")
        result = [(i + 2, {headers[j]: row[j] if j < len(row) else "" for j in range(len(headers))})
                  for i, row in enumerate(vals[1:]) if any(str(v).strip() for v in row)]

        # Google Form uploads may be represented by a rich-text Drive link in
        # the photo cell (column Z in this response sheet). The values endpoint
        # can return only the displayed filename, so also ask Sheets for the
        # cell hyperlink and per-text-run links.
        configured_photo = norm(self.config.get("photo_upload_header", ""))
        photo_index = next((i for i, h in enumerate(raw_headers)
                            if configured_photo and norm(h) == configured_photo), None)
        if photo_index is None:
            photo_index = next((i for i, h in enumerate(raw_headers)
                                if "profile photo" in norm(h) or "photo to add" in norm(h)), None)
        if photo_index is not None and result:
            column = ""
            number = photo_index + 1
            while number:
                number, remainder = divmod(number - 1, 26)
                column = chr(65 + remainder) + column
            try:
                grid = self.sheets.spreadsheets().get(
                    spreadsheetId=self.config["spreadsheet_id"],
                    ranges=[f"'{safe_tab}'!{column}1:{column}"],
                    includeGridData=True,
                    fields="sheets(data(rowData(values(hyperlink,userEnteredValue,effectiveValue,formattedValue,textFormatRuns(format(link(uri)))))))",
                ).execute()
                grid_rows = grid.get("sheets", [{}])[0].get("data", [{}])[0].get("rowData", [])
                photo_key = headers[photo_index]
                for sheet_row, payload in result:
                    grid_index = sheet_row - 1
                    if grid_index >= len(grid_rows):
                        continue
                    cells = grid_rows[grid_index].get("values", [])
                    cell = cells[0] if cells else {}
                    link = cell.get("hyperlink", "")
                    if not link:
                        for run in cell.get("textFormatRuns", []):
                            link = (run.get("format", {}).get("link", {}) or {}).get("uri", "")
                            if link:
                                break
                    formula = cell.get("userEnteredValue", {}).get("formulaValue", "")
                    if not link and formula:
                        found = re.search(r"https?://[^\"')\s]+", formula)
                        link = found.group(0) if found else ""
                    if not link:
                        for value in (cell.get("userEnteredValue", {}).get("stringValue", ""),
                                      cell.get("effectiveValue", {}).get("stringValue", ""),
                                      cell.get("formattedValue", "")):
                            if re.search(r"https?://(?:drive\.google\.com|docs\.google\.com)/", str(value)):
                                link = str(value).strip()
                                break
                    if link:
                        payload[photo_key] = link
            except Exception:
                # The formatted cell value still remains usable if the API
                # doesn't expose rich-text hyperlink metadata for this sheet.
                pass
        return result

    def list_photos(self):
        folder = self.config["drive_folder_id"].strip()
        if not folder:
            raise ValueError("Enter the Google Drive folder ID that contains the applicant photos.")
        files, token = [], None
        while True:
            res = self.drive.files().list(
                q=f"'{folder}' in parents and trashed = false and (mimeType contains 'image/' or mimeType = 'application/pdf')",
                pageSize=1000, pageToken=token, fields="nextPageToken,files(id,name,mimeType,webViewLink)").execute()
            files.extend(res.get("files", []))
            token = res.get("nextPageToken")
            if not token:
                return files

    def get_photo_metadata(self, file_id):
        return self.drive.files().get(fileId=file_id, fields="id,name,mimeType,webViewLink").execute()

    def search_photos_by_name(self, person):
        """Search accessible Drive image filenames using the applicant's name."""
        tokens = [token for token in norm(person).split() if len(token) >= 3]
        found = {}
        for token in tokens:
            escaped = token.replace("\\", "\\\\").replace("'", "\\'")
            query = f"trashed = false and (mimeType contains 'image/' or mimeType = 'application/pdf') and name contains '{escaped}'"
            page_token = None
            while True:
                result = self.drive.files().list(
                    q=query, pageSize=100, pageToken=page_token,
                    fields="nextPageToken,files(id,name,mimeType,webViewLink)",
                ).execute()
                for item in result.get("files", []):
                    found[item["id"]] = item
                page_token = result.get("nextPageToken")
                if not page_token:
                    break
        return list(found.values())

    def download_photo(self, file_id, dest, mime_type=""):
        from googleapiclient.http import MediaIoBaseDownload
        import io
        from PIL import Image, ImageOps
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        req = self.drive.files().get_media(fileId=file_id)
        content = io.BytesIO()
        dl = MediaIoBaseDownload(content, req)
        done = False
        while not done:
            _, done = dl.next_chunk()
        data = content.getvalue()
        content.close()
        if mime_type == "application/pdf" or data.startswith(b"%PDF-"):
            source = dest.with_suffix(".source.pdf")
            source.write_bytes(data)
            return extract_photo_from_pdf(source, dest.with_suffix(".jpg"))
        try:
            with Image.open(io.BytesIO(data)) as image:
                image = ImageOps.exif_transpose(image).convert("RGB")
                output = dest.with_suffix(".jpg")
                image.save(output, "JPEG", quality=95)
                return output
        except Exception as exc:
            raise ValueError(f"The linked Drive file is not a readable image or PDF: {exc}") from exc


def extract_photo_from_pdf(pdf_path, output_path):
    """Extract the most portrait-shaped raster image from a row-linked PDF."""
    from pypdf import PdfReader
    from PIL import Image

    pdf_path, output_path = Path(pdf_path), Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    candidates = []
    reader = PdfReader(str(pdf_path), strict=False)
    for page in reader.pages:
        try:
            images = page.images
        except Exception:
            continue
        for image_file in images:
            try:
                image = image_file.image.convert("RGB")
                width, height = image.size
                aspect_fit = 1.0 - min(1.0, abs((width / max(1, height)) - (207 / 266)))
                candidates.append(((aspect_fit, width * height), image.copy()))
            except Exception:
                continue
    if not candidates:
        raise ValueError("The linked PDF contains no extractable images. Save the photo as JPG or PNG and update the sheet link.")
    _, selected = max(candidates, key=lambda item: item[0])
    selected.save(output_path, "JPEG", quality=95)
    return output_path


def photo_candidates(person, photos):
    target = norm(person)
    if not target:
        return []
    target_tokens = set(target.split())
    ranked = []
    from difflib import SequenceMatcher
    for p in photos:
        stem = norm(Path(p["name"]).stem)
        tokens = set(stem.split())
        overlap = len(target_tokens & tokens) / max(1, len(target_tokens))
        ratio = SequenceMatcher(None, target, stem).ratio()
        score = max(overlap, ratio)
        if score >= .42:
            ranked.append((score, p))
    return sorted(ranked, key=lambda x: x[0], reverse=True)[:5]


def drive_file_id(value):
    value = str(value or "").strip()
    m = re.search(r"(?:/d/|[?&]id=)([-\w]{20,})", value)
    if m: return m.group(1)
    return value if re.fullmatch(r"[-\w]{20,}", value) else ""


class AgentApp:
    def __init__(self, root):
        self.root, self.config = root, load_config()
        self.connector = None
        self.photos = []
        self.selected_key = None
        self.busy = False
        self.syncing = False
        self.workflow_running = False
        self.portal_pw = None
        self.portal_context = None
        self.portal_page = None
        self.vars = {k: StringVar(value=str(self.config[k])) for k in DEFAULTS}
        self.applicant_filter = StringVar(value="")
        self.status = StringVar(value=f"Local data: {BASE}")
        self.workflow_progress = None
        self.pending_workflow_key = None
        self.pending_run_after_sync = False
        self._ui()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh_table()
        self.root.after(500, self.sync)

    def _ui(self):
        self.root.title(f"{APP_NAME} ({BUILD_LABEL})")
        self.root.geometry("1180x760")
        self.root.minsize(930, 620)
        top = ttk.Frame(self.root, padding=10); top.pack(fill=X)
        ttk.Label(top, text=APP_NAME, font=("Segoe UI", 18, "bold")).pack(side=LEFT)
        ttk.Label(top, text="Google data stays on this Windows user profile", foreground="#555").pack(side=RIGHT)

        cfg = ttk.LabelFrame(self.root, text="Google connection", padding=8); cfg.pack(fill=X, padx=10, pady=4)
        fields = [("Spreadsheet ID", "spreadsheet_id"), ("Sheet tab GID", "sheet_gid"),
                  ("Drive photo folder ID (optional)", "drive_folder_id"), ("First / full name header", "name_header"),
                  ("Last name header (optional)", "last_name_header"), ("Email column header (optional)", "email_header"),
                  ("Date column header (optional)", "date_header"), ("Photo upload header (optional)", "photo_upload_header"),
                  ("Member ID header", "member_id_header"), ("Course / batch header", "course_header"),
                  ("OAuth client JSON", "google_client_file")]
        for i, (label, key) in enumerate(fields):
            col, row = (i % 3) * 2, i // 3
            ttk.Label(cfg, text=label).grid(row=row, column=col, sticky="w", padx=4, pady=2)
            ttk.Entry(cfg, textvariable=self.vars[key], width=24).grid(row=row, column=col+1, sticky="ew", padx=4, pady=2)
        for j in range(6): cfg.columnconfigure(j, weight=1 if j % 2 else 0)
        actions = ttk.Frame(cfg); actions.grid(row=4, column=0, columnspan=6, sticky="ew", pady=(6, 0))
        ttk.Button(actions, text="Save settings", command=self.save_settings).pack(side=LEFT, padx=3)
        ttk.Button(actions, text="Sync now", command=self.sync).pack(side=LEFT, padx=3)
        ttk.Button(actions, text="Open response sheet", command=lambda: webbrowser.open(SHEET_URL)).pack(side=LEFT, padx=3)
        ttk.Button(actions, text="Open Drive folder", command=self.open_drive).pack(side=LEFT, padx=3)
        ttk.Button(actions, text="Run next certificate automatically", command=self.run_next_teachloop_workflow).pack(side=LEFT, padx=3)

        body = ttk.Panedwindow(self.root, orient="vertical"); body.pack(fill=BOTH, expand=True, padx=10, pady=6)
        listing = ttk.Frame(body); body.add(listing, weight=3)
        searchbar = ttk.Frame(listing); searchbar.pack(fill=X, pady=(0, 4))
        ttk.Label(searchbar, text="Find applicant in synced sheet:").pack(side=LEFT, padx=(0, 6))
        search_entry = ttk.Entry(searchbar, textvariable=self.applicant_filter)
        search_entry.pack(side=LEFT, fill=X, expand=True)
        search_entry.bind("<Return>", lambda _event: self.search_applicant())
        ttk.Button(searchbar, text="Search", command=self.search_applicant).pack(side=LEFT, padx=(5, 0))
        ttk.Button(searchbar, text="Clear", command=lambda: self.applicant_filter.set("")).pack(side=LEFT, padx=(5, 0))
        self.applicant_filter.trace_add("write", lambda *_: self.refresh_table())
        cols = ("name", "email", "submitted", "match", "confidence", "stage")
        self.tree = ttk.Treeview(listing, columns=cols, show="headings", selectmode="browse")
        for c, title, width in [("name","Applicant",180),("email","Email",210),("submitted","Form date",150),
                                ("match","Photo candidate",220),("confidence","Match",80),("stage","Workflow stage",180)]:
            self.tree.heading(c, text=title); self.tree.column(c, width=width, stretch=c in ("name","match"))
        sy = ttk.Scrollbar(listing, orient="vertical", command=self.tree.yview); self.tree.configure(yscrollcommand=sy.set)
        self.tree.pack(side=LEFT, fill=BOTH, expand=True); sy.pack(side=RIGHT, fill=Y)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)

        detail = ttk.LabelFrame(body, text="Selected submission · review each step", padding=8); body.add(detail, weight=2)
        self.details = ttk.Label(detail, text="Select a row to see fields, photo match, and actions.", justify=LEFT, anchor="nw", wraplength=1100)
        self.details.pack(fill=X, expand=False)
        ttk.Label(detail,
                  text="Portal sign-in: sign in to TeachLoop and SBY in the agent's Playwright browser. Enter credentials only there; never share passwords or session details. The browser profile is stored locally between runs.",
                  foreground="#555", wraplength=1100, justify=LEFT).pack(fill=X, anchor="w", pady=(4, 2))
        bar = ttk.Frame(detail); bar.pack(fill=X, pady=(6, 0))
        buttons = [("Choose / approve photo (if needed)", self.choose_photo),
                   ("Prepare photos manually", self.prepare_photo_folder),
                   ("Open TeachLoop certificates", lambda: self.open_portal(TEACHLOOP_CERTS)),
                   ("Open SBY registry to verify", lambda: self.open_portal(SBY_REGISTRY)),
                   ("Issue SBY manually (course mismatch)", self.issue_sby_certificate)]
        for i, (text, fn) in enumerate(buttons):
            ttk.Button(bar, text=text, command=fn).grid(row=i // 4, column=i % 4, sticky="ew", padx=2, pady=2)
        for col in range(4): bar.columnconfigure(col, weight=1)
        ttk.Label(self.root, textvariable=self.status, anchor="w", relief="sunken").pack(fill=X, side="bottom")
        self.workflow_progress = ttk.Progressbar(self.root, mode="determinate", maximum=100)
        self.workflow_progress.pack(fill=X, side="bottom")

    def workflow_status(self, value, message):
        if self.workflow_progress is not None:
            if value is None:
                if self.workflow_progress.cget("mode") != "indeterminate":
                    self.workflow_progress.stop()
                    self.workflow_progress.configure(mode="indeterminate")
                self.workflow_progress.start(12)
            else:
                if self.workflow_progress.cget("mode") != "determinate":
                    self.workflow_progress.stop()
                    self.workflow_progress.configure(mode="determinate")
                self.workflow_progress.configure(value=value)
        self.say(message)

    def open_portal(self, url):
        try:
            from playwright.sync_api import sync_playwright
            if self.portal_context is None:
                self.portal_pw = sync_playwright().start()
                profile = BASE / "portal-browser-profile"
                browser_candidates = [
                    Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
                    Path(os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
                    Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Microsoft/Edge/Application/msedge.exe",
                ]
                installed_browser = next((p for p in browser_candidates if p.is_file()), None)
                browser_args = {"executable_path": str(installed_browser)} if installed_browser else {}
                self.portal_context = self.portal_pw.chromium.launch_persistent_context(
                    user_data_dir=str(profile), headless=False, accept_downloads=True, viewport=None, **browser_args)
            pages = [p for p in self.portal_context.pages if not p.is_closed()]
            self.portal_page = pages[0] if pages else self.portal_context.new_page()
            self.portal_page.goto(url, wait_until="domcontentloaded", timeout=30000)
            self.say("Opened portal in the agent browser. Sign in there if prompted.")
        except ImportError:
            messagebox.showerror(APP_NAME, "Playwright is not installed yet. Close the app and run setup_windows.bat.")
        except Exception as e:
            self.say("Could not open the portal browser.")
            messagebox.showerror(APP_NAME, f"Could not open the portal in Playwright:\n{e}")

    def close(self):
        try:
            if self.portal_context is not None:
                self.portal_context.close()
            if self.portal_pw is not None:
                self.portal_pw.stop()
        except Exception:
            pass
        self.root.destroy()

    def preview_selected_teachloop(self):
        if not self._require_selection(): return
        if self.portal_page is None or self.portal_page.is_closed():
            self.open_portal(TEACHLOOP_CERTS)
        if self.portal_page is None: return
        payload = self._selected_payload()
        name = self._applicant_name(payload).strip()
        if not name:
            messagebox.showwarning(APP_NAME, "This row has no applicant name to match in TeachLoop."); return
        try:
            self._open_teachloop_issued_list(self.portal_page)
            self._filter_teachloop_by_name(self.portal_page, name)
            # Search by title first and inspect only the returned page. This
            # avoids walking the entire historical list for each applicant.
            all_rows = self._scan_teachloop_issued_rows(self.portal_page, max_pages=1)
            wanted_name = norm(name)
            matched_rows, fallback_rows = [], []
            for entry in all_rows:
                cells = entry["cells"]
                row_name = norm(cells[0])
                if row_name == wanted_name:
                    matched_rows.append(entry)
                elif wanted_name and wanted_name in norm(" ".join(cells)):
                    fallback_rows.append(entry)
            rows = matched_rows or fallback_rows
            if not rows:
                self.say(f"TeachLoop title search did not return {name}; scanning issued-certificate pages.")
                self._filter_teachloop_by_name(self.portal_page, "")
                self._go_teachloop_first_page(self.portal_page)
                all_rows = self._scan_teachloop_issued_rows(self.portal_page, max_pages=1000, stop_name=name)
                matched_rows, fallback_rows = [], []
                for entry in all_rows:
                    cells = entry["cells"]
                    row_name = norm(cells[0])
                    if row_name == wanted_name:
                        matched_rows.append(entry)
                    elif wanted_name and wanted_name in norm(" ".join(cells)):
                        fallback_rows.append(entry)
                rows = matched_rows or fallback_rows
            if not rows:
                direct = self._find_teachloop_name_row(self.portal_page, name)
                if direct: rows = [direct]
            count = len(rows)
            if count == 0:
                messagebox.showinfo(APP_NAME, f"No issued TeachLoop certificate row was found for {name} across the loaded pages and date range. Check that it appears in Issued Certificates.")
                return
            selected_entry = rows[0]
            if count > 1:
                dated_rows = []
                for entry in rows:
                    issued_date = self._issued_date_from_text(" ".join(entry["cells"]))
                    if issued_date:
                        dated_rows.append((issued_date, entry))
                if len(dated_rows) != count:
                    messagebox.showinfo(APP_NAME, f"Found {count} rows for {name}, but could not read every issue date. Verify the correct latest certificate in TeachLoop.")
                    return
                selected_entry = max(dated_rows, key=lambda item: item[0])[1]
            if selected_entry.get("locator") is not None:
                selected_row = selected_entry["locator"]
                for _ in range(10):
                    buttons = selected_row.locator("button, [role='button']")
                    if buttons.count(): break
                    selected_row = selected_row.locator("xpath=..")
            else:
                self._goto_teachloop_issued_page(self.portal_page, selected_entry["page"])
                selected_row = self.portal_page.get_by_role("row").nth(selected_entry["row"])
            buttons = selected_row.locator("button, [role='button']")
            if buttons.count() == 0:
                raise RuntimeError("Found the applicant and issue date, but could not locate that row's action menu.")
            buttons.last.click()
            old_pages = list(self.portal_context.pages)
            self.portal_page.get_by_text("Preview", exact=True).click()
            self.portal_page.wait_for_timeout(700)
            preview_page = self._find_teachloop_preview_page(name)
            if preview_page is not None:
                self.portal_page = preview_page
            else:
                new_pages = [p for p in self.portal_context.pages if p not in old_pages and not p.is_closed()]
                if new_pages:
                    self.portal_page = new_pages[-1]
            try:
                self.portal_page.wait_for_function(
                    "() => /Issued\\s+on\\s*:?\\s*[A-Za-z]{3,9}\\s+\\d{1,2},\\s+\\d{4}/i.test(document.body.innerText)",
                    timeout=6000,
                )
            except Exception:
                self.portal_page.wait_for_timeout(1200)
            body = self.portal_page.locator("body").inner_text()
            issued = re.search(r"Issued\s+on\s*:?\s*([A-Za-z]{3,9}\s+\d{1,2},\s+\d{4})", body, re.I)
            parsed = None
            if issued:
                parsed = datetime.strptime(issued.group(1), "%b %d, %Y") if len(issued.group(1).split()[0]) == 3 else datetime.strptime(issued.group(1), "%B %d, %Y")
            if parsed is None:
                parsed = self._issued_date_from_text(body)
            if parsed:
                self._update("teachloop_issue_date", parsed.strftime("%Y-%m-%d"))
            self.say(f"Preview opened for {name}. Verify the certificate and issue date before downloading.")
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Could not open the certificate preview. Confirm the Issued Certificates tab is visible and the row is loaded.\n\n{e}")

    @staticmethod
    def _issued_date_from_text(text):
        patterns = ("%b %d, %Y %I:%M %p", "%B %d, %Y %I:%M %p", "%b %d, %Y", "%B %d, %Y")
        for match in re.finditer(r"[A-Za-z]{3,9}\s+\d{1,2},\s+\d{4}(?:\s+\d{1,2}:\d{2}\s*[AP]M)?", text, re.I):
            value = re.sub(r"\s+", " ", match.group(0)).strip()
            for fmt in patterns:
                try: return datetime.strptime(value, fmt)
                except ValueError: continue
        return None

    def _find_teachloop_preview_page(self, expected_name=""):
        """Find the certificate preview across all tabs in the persistent context."""
        if self.portal_context is None:
            return None
        for candidate in reversed(self.portal_context.pages):
            try:
                if candidate.is_closed():
                    continue
                url = candidate.url.lower()
                body = candidate.locator("body").inner_text(timeout=1500).lower()
                expected_in_body = not expected_name or norm(expected_name) in norm(body)
                if expected_in_body and "download pdf" in body and "awarded to" in body:
                    return candidate
                if expected_in_body and "my-certificates.com/certificates/" in url and "issued on" in body:
                    return candidate
            except Exception:
                continue
        return None

    def _open_teachloop_issued_list(self, page):
        self.say("TeachLoop: opening the Credentials dashboard and waiting for its tabs…")
        page.goto(TEACHLOOP_CERTS, wait_until="domcontentloaded", timeout=30000)
        # This route initially renders the Templates tab. Wait for the SPA tabs,
        # then explicitly select Issued Certificates before reading any rows.
        try:
            page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            pass
        tab = page.get_by_text("Issued Certificates", exact=True).first
        tab.wait_for(state="visible", timeout=10000)
        tab.scroll_into_view_if_needed()
        tab.click(timeout=8000)
        page.get_by_text("Issued To", exact=True).wait_for(state="visible", timeout=10000)
        self.say("TeachLoop: Issued Certificates opened; waiting for its records to load…")
        try:
            page.wait_for_function(
                "() => document.querySelectorAll('[role=\"row\"], table tr').length > 1 || /No Data/i.test(document.body.innerText)",
                timeout=10000,
            )
        except Exception:
            pass
        start_date = page.get_by_placeholder("Start date", exact=True)
        end_date = page.get_by_placeholder("End date", exact=True)
        if start_date.count() and end_date.count():
            try:
                # Clear both date filters so the entire issued-certificate
                # history is searchable, including records older than 15 days.
                page.get_by_placeholder("Start date", exact=True).fill("")
                page.get_by_placeholder("End date", exact=True).fill("")
                page.get_by_placeholder("End date", exact=True).press("Enter")
                page.wait_for_timeout(1500)
                page.wait_for_function(
                    "() => document.querySelectorAll('[role=\"row\"], table tr').length > 1 || /No Data/i.test(document.body.innerText)",
                    timeout=8000,
                )
            except Exception:
                pass
        self._go_teachloop_first_page(page)
        self.say("TeachLoop: all Issued Certificates, with no date filter, are ready to search.")

    @staticmethod
    def _filter_teachloop_by_name(page, name):
        # On the Issued Certificates tab the recipient search is the visible
        # field labeled "Search by title" in the toolbar above the table.
        box = page.locator('input[placeholder="Search by title" i]')
        if box.count() == 0:
            box = page.get_by_role("textbox", name=re.compile("search by title", re.I))
        if box.count() == 0: return False
        try:
            box.first.wait_for(state="visible", timeout=10000)
            box.first.click()
            box.first.fill(name or "")
            box.first.press("Enter")
            page.wait_for_timeout(1500)
            return True
        except Exception:
            return False

    @staticmethod
    def _click_teachloop_next_page(page):
        selectors = (
            'button[aria-label*="next" i], a[aria-label*="next" i], '
            'button[title*="next" i], a[title*="next" i]'
        )
        candidates = page.locator(selectors)
        if candidates.count() == 0:
            candidates = page.get_by_role("button", name=re.compile(r"^next(?: page)?$", re.I))
        for i in range(candidates.count() - 1, -1, -1):
            button = candidates.nth(i)
            try:
                if not button.is_visible() or not button.is_enabled(): continue
                if (button.get_attribute("aria-disabled") or "").lower() == "true": continue
                if button.get_attribute("disabled") is not None: continue
                button.click(timeout=1500)
                page.wait_for_timeout(350)
                return True
            except Exception:
                continue
        return False

    @staticmethod
    def _go_teachloop_first_page(page):
        """Reset pagination to the newest TeachLoop issued-certificate page."""
        try:
            clicked = page.evaluate("""() => {
                const visible = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
                const controls = Array.from(document.querySelectorAll('button,a,[role="button"]'));
                const first = controls.reverse().find(el => visible(el) && !el.disabled &&
                    (el.innerText || '').trim() === '1' && el.getAttribute('aria-current') !== 'page');
                if (!first) return false;
                first.click(); return true;
            }""")
            if clicked:
                page.wait_for_timeout(500)
        except Exception:
            pass

    def _scan_teachloop_issued_rows(self, page, max_pages=1000, stop_name=""):
        found, seen_pages = [], set()
        wanted = norm(stop_name)
        for page_number in range(1, max_pages + 1):
            self.workflow_status(
                min(10, 2 + page_number // 10),
                f"Scanning TeachLoop Issued Certificates page {page_number}; {len(found)} rows checked…",
            )
            try:
                # Pump Tk's event queue so Windows keeps the agent responsive
                # during a long historical page scan.
                self.root.update()
            except Exception:
                pass
            rows = page.get_by_role("row")
            if rows.count() == 0:
                rows = page.locator("table tr")
            parsed_rows = []
            for row_index in range(rows.count()):
                row = rows.nth(row_index)
                cells = row.locator("td, [role='cell'], [role='gridcell']").all_inner_texts()
                if not cells:
                    try:
                        cells = row.evaluate("el => Array.from(el.children).map(c => (c.innerText || '').trim()).filter(Boolean)")
                    except Exception:
                        cells = []
                if not cells:
                    try:
                        cells = [line.strip() for line in row.inner_text().splitlines() if line.strip()]
                    except Exception:
                        cells = []
                cells = [re.sub(r"\s+", " ", str(cell)).strip() for cell in cells if str(cell).strip()]
                parsed_rows.append((row_index, cells))
            signature = tuple(" | ".join(cells) for _, cells in parsed_rows)
            if not signature or signature in seen_pages: break
            seen_pages.add(signature)
            for row_index, cells in parsed_rows:
                if len(cells) >= 2:
                    found.append({"page": page_number, "row": row_index, "cells": cells})
            if wanted and any(
                wanted == norm(cells[0]) or wanted in norm(" ".join(cells))
                for _, cells in parsed_rows if cells
            ):
                return found
            if not self._click_teachloop_next_page(page): break
            try:
                self.root.update()
            except Exception:
                pass
        return found

    def _auto_match_photo_for_selected(self):
        """Use the row's linked photo, then a strong applicant-name Drive match."""
        if not self.selected_key:
            return False
        c = db_conn()
        row = c.execute("SELECT * FROM submissions WHERE key=?", (self.selected_key,)).fetchone()
        cached = c.execute("SELECT photo_id,photo_name,photo_path FROM submissions WHERE photo_id IS NOT NULL AND photo_path IS NOT NULL").fetchall()
        c.close()
        if not row:
            return False
        if row["photo_path"] and Path(row["photo_path"]).is_file() and (row["photo_score"] is None or row["photo_score"] >= 0.70):
            return True

        payload = json.loads(row["payload"])
        photo_header = self.config.get("photo_upload_header", "")
        exact_form_photo_id = drive_file_id(payload.get(photo_header, "")) if photo_header else ""
        # A photo link in this exact form response is a stronger match than
        # filename scoring, even when the uploaded file has a generic name.
        if row["photo_id"] and row["photo_name"] and exact_form_photo_id == row["photo_id"]:
            linked_path = Path(row["photo_path"]) if row["photo_path"] else None
            if not linked_path or not linked_path.is_file():
                if not self.connector:
                    self.workflow_status(0, "Google Drive is not connected; sync the sheet before retrying photo lookup.")
                    return False
                linked_path = PHOTO_DIR / "form_linked" / f"row_{row['sheet_row']}" / re.sub(r"[^A-Za-z0-9._-]", "_", row["photo_name"])
                linked_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    linked_path = self.connector.download_photo(row["photo_id"], linked_path)
                except Exception as exc:
                    detail = f"Could not download or extract the photo linked in the applicant's sheet row: {exc}"
                    self._update("error", detail)
                    self._update("stage", "photo link error")
                    self.workflow_status(0, detail)
                    messagebox.showerror(APP_NAME, detail)
                    return False
            self._update("photo_path", str(linked_path))
            self._update("photo_score", 1.0)
            self._update("stage", "photo auto-matched")
            return True

        applicant = self._applicant_name(payload).strip()
        candidates = {item["id"]: item for item in self.photos if item.get("id") and item.get("name")}
        for item in cached:
            if item["photo_id"] and item["photo_name"]:
                candidates.setdefault(item["photo_id"], {
                    "id": item["photo_id"], "name": item["photo_name"],
                    "mimeType": "image/cached", "local_path": item["photo_path"],
                })
        if row["photo_id"] and row["photo_name"]:
            candidates[row["photo_id"]] = {
                "id": row["photo_id"], "name": row["photo_name"],
                "mimeType": "image/linked", "local_path": row["photo_path"] or "",
            }
        if self.connector:
            try:
                for item in self.connector.search_photos_by_name(applicant):
                    candidates.setdefault(item["id"], item)
            except Exception as exc:
                self.say(f"Drive name search unavailable: {exc}")

        ranked = photo_candidates(applicant, list(candidates.values()))
        if not ranked or ranked[0][0] < 0.70:
            self.workflow_status(0, f"No reliable Drive photo match found for {applicant}; no certificate was issued.")
            messagebox.showwarning(APP_NAME, f"No reliably name-matched photo was found in the form link or accessible Drive photos for {applicant}. The agent will not attach a different person's photo. Check the photo upload cell or Drive filename, then sync again.")
            return False
        score, item = ranked[0]
        if item.get("local_path") and Path(item["local_path"]).is_file():
            photo_path = Path(item["local_path"])
        else:
            if not self.connector:
                self.workflow_status(0, "Google Drive is not connected; sync the sheet before retrying photo lookup.")
                return False
            safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", item["name"])
            photo_path = PHOTO_DIR / "auto_matched" / f"row_{row['sheet_row']}" / safe_name
            photo_path.parent.mkdir(parents=True, exist_ok=True)
            if not photo_path.is_file():
                photo_path = self.connector.download_photo(item["id"], photo_path, item.get("mimeType", ""))
        self.selected_key = row["key"]
        self._update("photo_id", item["id"])
        self._update("photo_name", item["name"])
        self._update("photo_score", score)
        self._update("photo_path", str(photo_path))
        self._update("photo_processed", 0)
        self._update("photo_reviewed", 0)
        self._update("stage", "photo auto-matched")
        self.say(f"Automatically matched {item['name']} to {applicant} ({score:.0%}) from Drive.")
        return True

    def _auto_prepare_selected_photo(self):
        c = db_conn()
        row = c.execute("SELECT sheet_row,photo_path FROM submissions WHERE key=?", (self.selected_key,)).fetchone()
        c.close()
        if not row or not row["photo_path"] or not Path(row["photo_path"]).is_file():
            self.workflow_status(0, "No source photo is available to prepare.")
            return
        self.busy = True
        self.workflow_status(18, "Preparing the matched applicant photo automatically (207×266)…")
        threading.Thread(target=self._auto_prepare_photo_work, args=(self.selected_key, row["sheet_row"], row["photo_path"]), daemon=True).start()

    def _auto_prepare_photo_work(self, key, sheet_row, source_path):
        try:
            from photo_processor import process_folder
            source = Path(source_path)
            folder = PHOTO_DIR / "auto_workflow" / f"row_{sheet_row}"
            folder.mkdir(parents=True, exist_ok=True)
            staged = folder / source.name
            if source.resolve() != staged.resolve():
                shutil.copy2(source, staged)
            def report_photo_progress(done, total, name):
                if total == 0:
                    self.root.after(0, lambda n=name: self.workflow_status(None, n))
                else:
                    self.root.after(0, lambda d=done, t=total, n=name:
                                    self.workflow_status(18 + round(22 * d / max(t, 1)),
                                                         f"Preparing applicant photo {d}/{t}: {n}"))
            result = process_folder(folder, report_photo_progress)
            output = Path(result["output_folder"]) / f"{staged.stem}.jpg"
            if not output.is_file():
                raise RuntimeError("The photo processor did not create the applicant JPG.")
            c = db_conn()
            c.execute("UPDATE submissions SET photo_path=?,photo_processed=1,photo_reviewed=1,stage='photo approved',updated=? WHERE key=?",
                      (str(output), now(), key))
            c.commit(); c.close()
            self.root.after(0, lambda k=key, out=output, stats=result: self._auto_photo_ready(k, out, stats))
        except Exception as exc:
            self.root.after(0, lambda msg=str(exc): self._auto_photo_error(msg))

    def _auto_photo_ready(self, key, output, result):
        self.busy = False
        self.selected_key = key
        self.refresh_table()
        try:
            self.tree.selection_set(key); self.tree.see(key); self.on_select()
        except Exception:
            pass
        self.workflow_status(44, f"Photo prepared automatically: {output.name}; continuing to PDF composition and SBY upload.")
        self.run_selected_workflow()

    def _auto_photo_error(self, error):
        self.busy = False
        if self.selected_key:
            self._update("error", error)
            self._update("stage", "photo preparation error")
        self.workflow_status(0, "Automatic photo preparation failed; certificate was not uploaded.")
        messagebox.showerror(APP_NAME, f"Could not automatically prepare the matched photo. No certificate was uploaded.\n\n{error}")

    def _find_teachloop_name_row(self, page, name):
        """Fallback for TeachLoop's div based list, which may expose no table/ARIA rows."""
        try:
            matches = page.get_by_text(name, exact=True)
            for match_index in range(matches.count()):
                node = matches.nth(match_index)
                dated_node = None
                dated_text = ""
                for _ in range(9):
                    node = node.locator("xpath=..")
                    text = node.inner_text(timeout=3000)
                    issue_date = self._issued_date_from_text(text)
                    if issue_date and dated_node is None:
                        dated_node, dated_text = node, text
                    buttons = node.locator("button, [role='button']")
                    if issue_date and buttons.count():
                        lines = [line.strip() for line in text.splitlines() if line.strip()]
                        cells = [name] + [line for line in lines if norm(line) != norm(name)]
                        return {"page": 1, "row": 0, "cells": cells, "locator": node}
                if dated_node is not None:
                    lines = [line.strip() for line in dated_text.splitlines() if line.strip()]
                    cells = [name] + [line for line in lines if norm(line) != norm(name)]
                    return {"page": 1, "row": 0, "cells": cells, "locator": dated_node}
        except Exception:
            pass
        # Some TeachLoop releases render the issued list as independent visual columns,
        # so no ancestor contains both the recipient and date. Read the rendered page
        # lines as a final match fallback; the issue list is already date filtered.
        try:
            lines = [line.strip() for line in page.locator("body").inner_text().splitlines() if line.strip()]
            wanted = norm(name)
            for index, line in enumerate(lines):
                if wanted not in norm(line):
                    continue
                segment = lines[max(0, index - 2):index + 8]
                if self._issued_date_from_text(" ".join(segment)):
                    locator = page.get_by_text(name, exact=True).first
                    return {"page": 1, "row": 0, "cells": [name] + segment, "locator": locator}
        except Exception:
            pass
        return None

    def _goto_teachloop_issued_page(self, page, page_number):
        self._open_teachloop_issued_list(page)
        for _ in range(max(0, page_number - 1)):
            if not self._click_teachloop_next_page(page): break

    def run_next_teachloop_workflow(self):
        """Start from the next visible TeachLoop certificate and match its name to the synced form row."""
        if self.workflow_running:
            self.say("Certificate workflow is already running; follow the status message at the bottom.")
            return
        if self.syncing:
            self.pending_run_after_sync = True
            self.say("Google sync is still finishing; the selected certificate workflow will start automatically afterward.")
            return
        if self.busy:
            self.say("The applicant photo is still being prepared; the certificate workflow will resume when it finishes.")
            return
        if not self.selected_key and self.applicant_filter.get().strip():
            self.search_applicant()
        if not self.selected_key:
            messagebox.showinfo(
                APP_NAME,
                "First search the synced sheet for the applicant, then select the matching row. "
                "The sheet syncs automatically when the agent starts. Search the loaded list and select an applicant first."
            )
            return
        # If this applicant's TeachLoop PDF is already saved, do not rescan
        # the issued-certificate history. Continue directly with its cached
        # photo/PDF and the SBY form.
        if self.selected_key:
            c = db_conn()
            saved = c.execute("SELECT source_certificate FROM submissions WHERE key=?", (self.selected_key,)).fetchone()
            c.close()
            if saved and saved["source_certificate"] and Path(saved["source_certificate"]).is_file():
                self.workflow_running = True
                self.workflow_status(8, "Using cached TeachLoop row and PDF details; continuing directly to SBY...")
                try:
                    self.run_selected_workflow()
                finally:
                    self.workflow_running = False
                return
        self.workflow_running = True
        searching_name = ""
        if self.selected_key:
            try: searching_name = self._applicant_name(self._selected_payload()).strip()
            except Exception: pass
        if searching_name:
            self.workflow_status(3, f"Searching all TeachLoop Issued Certificates for {searching_name}…")
        else:
            self.workflow_status(3, "Scanning all TeachLoop Issued Certificates for the newest eligible form response…")
        if self.portal_page is None or self.portal_page.is_closed():
            self.open_portal(TEACHLOOP_CERTS)
        if self.portal_page is None or self.portal_page.is_closed(): return
        try:
            page = self.portal_page
            self._open_teachloop_issued_list(page)
            if searching_name:
                self.workflow_status(5, f"Searching TeachLoop by applicant name: {searching_name}…")
                self._filter_teachloop_by_name(page, searching_name)
            # The Search by title box filters the visible Issued Certificates
            # result quickly; if it doesn't match a recipient, fall back to
            # scanning the historical list pages.
            issued_rows = self._scan_teachloop_issued_rows(page, max_pages=1)
            wanted_name = norm(searching_name)
            if searching_name and not any(
                wanted_name in norm(" ".join(entry["cells"])) for entry in issued_rows
            ):
                self.workflow_status(8, f"Title search did not find {searching_name}; scanning certificate pages…")
                self._filter_teachloop_by_name(page, "")
                self._go_teachloop_first_page(page)
                issued_rows = self._scan_teachloop_issued_rows(page, max_pages=1000, stop_name=searching_name)
            c = db_conn()
            records = c.execute("SELECT key,payload,stage FROM submissions").fetchall()
            c.close()
            response_by_name = {}
            for record in records:
                if record["stage"] in ("verify SBY registry", "submitted to SBY", "uploaded to SBY"):
                    continue
                payload = json.loads(record["payload"])
                name = norm(self._applicant_name(payload))
                if name: response_by_name.setdefault(name, []).append(record)
            preferred_key = self.selected_key
            preferred_name = ""
            if preferred_key:
                preferred = next((r for r in records if r["key"] == preferred_key), None)
                if preferred:
                    preferred_name = norm(self._applicant_name(json.loads(preferred["payload"])))
            candidates = []
            for entry in issued_rows:
                cells = entry["cells"]
                if len(cells) < 2: continue
                web_name = norm(cells[0])
                matches = response_by_name.get(web_name, [])
                if preferred_name:
                    matches = [r for r in matches if r["key"] == preferred_key]
                issued_date = self._issued_date_from_text(" ".join(cells))
                if len(matches) == 1 and issued_date:
                    candidates.append((issued_date, matches[0], cells[0].strip(), entry))
            if not candidates and preferred_name:
                search_name = self._applicant_name(json.loads(next((r["payload"] for r in records if r["key"] == preferred_key), "{}")))
                entry = self._find_teachloop_name_row(page, search_name)
                matches = [r for r in response_by_name.get(preferred_name, []) if r["key"] == preferred_key]
                issued_date = self._issued_date_from_text(" ".join(entry["cells"])) if entry else None
                if len(matches) == 1 and issued_date:
                    candidates.append((issued_date, matches[0], search_name, entry))
            if not candidates:
                search_name = self._applicant_name(json.loads(next((r["payload"] for r in records if r["key"] == preferred_key), "{}"))) if preferred_name else ""
                messagebox.showinfo(APP_NAME, f"No issued TeachLoop certificate matched {search_name or 'a synced form response'} across the loaded pages and date range. Confirm it appears under TeachLoop → Credentials → Issued Certificates.")
                return
            issued_date, record, name, _entry = max(candidates, key=lambda item: item[0])
            self.selected_key = record["key"]
            # The issued-list row already contains the authoritative issue
            # date; persist it before opening Preview so download does not
            # depend on the preview page's delayed detail rendering.
            c = db_conn()
            c.execute(
                "UPDATE submissions SET teachloop_issue_date=?,updated=? WHERE key=?",
                (issued_date.strftime("%Y-%m-%d"), now(), self.selected_key),
            )
            c.commit(); c.close()
            self._save_teachloop_raw(self.selected_key, {
                "issued_row": {"recipient": name, "cells": _entry["cells"],
                               "page": _entry.get("page"), "row": _entry.get("row"),
                               "issue_date": issued_date.strftime("%Y-%m-%d")},
                "matched_at": now(),
            })
            try:
                self.tree.selection_set(self.selected_key)
                self.tree.see(self.selected_key)
                self.on_select()
            except Exception:
                pass
            self.workflow_status(12, f"Matched {name} ({issued_date:%d %b %Y}) to a Google Form response; checking its uploaded photo…")
            if not self._ensure_teachloop_pdf():
                self.workflow_status(0, "TeachLoop preview/download did not complete; correct that step and retry.")
                return
            c = db_conn()
            photo = c.execute("SELECT photo_path,photo_processed,photo_reviewed,photo_score,stage FROM submissions WHERE key=?", (self.selected_key,)).fetchone()
            c.close()
            if not photo or not photo["photo_path"] or not Path(photo["photo_path"]).is_file():
                self.workflow_status(16, f"Searching Google Drive for a name-matched photo for {name}…")
                if not self._auto_match_photo_for_selected():
                    return
                c = db_conn()
                photo = c.execute("SELECT photo_path,photo_processed,photo_reviewed,photo_score,stage FROM submissions WHERE key=?", (self.selected_key,)).fetchone()
                c.close()
            if not photo or not photo["photo_path"] or not Path(photo["photo_path"]).is_file():
                self.workflow_status(0, f"No usable applicant photo is available for {name}; certificate was not uploaded.")
                return
            if not photo["photo_processed"]:
                self._auto_prepare_selected_photo()
                return
            if not photo["photo_reviewed"]:
                self._update("photo_reviewed", 1)
            self.run_selected_workflow()
        except Exception as e:
            self.workflow_status(0, "Could not match TeachLoop certificate; review the displayed error.")
            messagebox.showerror(APP_NAME, f"Could not match TeachLoop certificates to the synced form responses. Sign in and open Issued Certificates, then try again.\n\n{e}")
        finally:
            self.workflow_running = False

    def run_selected_workflow(self):
        if not self._require_selection(): return
        c = db_conn(); record = c.execute("SELECT * FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()
        if not record["photo_path"] or not Path(record["photo_path"]).is_file():
            if not self._auto_match_photo_for_selected(): return
            c = db_conn(); record = c.execute("SELECT * FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()
        if not record["photo_processed"]:
            self._auto_prepare_selected_photo()
            return
        if not record["photo_reviewed"]:
            self._update("photo_reviewed", 1)
            c = db_conn(); record = c.execute("SELECT * FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()
        if record["stage"] in ("verify SBY registry", "submitted to SBY", "uploaded to SBY"):
            messagebox.showwarning(APP_NAME, "This certificate was already submitted or is awaiting verification; check the SBY registry before retrying."); return
        if not Path(record["photo_path"]).is_file():
            messagebox.showwarning(APP_NAME, "The processed photo file is missing. Prepare the photo folder again."); return

        if not self._ensure_teachloop_pdf(): return
        c = db_conn(); record = c.execute("SELECT * FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()

        # Use the stable descriptive filename and reuse it after a form pause.
        final_pdf = Path(record["final_certificate"] or "")
        if not final_pdf.is_file() or not final_pdf.name.casefold().endswith("_with_photo.pdf"):
            self.workflow_status(48, "Correcting photo orientation and creating a fresh certificate PDF...")
            if not self.compose_certificate_pdf(show_confirmation=False):
                self.workflow_status(0, "The corrected certificate PDF was not created; stopping before SBY submission.")
                return
            c = db_conn(); record = c.execute("SELECT final_certificate FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()
            final_pdf = Path(record["final_certificate"] or "") if record else Path()
            if not final_pdf.is_file():
                self.workflow_status(0, "The corrected certificate PDF is missing; stopping before SBY submission.")
                return
        self.workflow_status(72, "SBY: filling certificate details and attaching the finished PDF…")
        if not self.prepare_sby_form():
            self.workflow_status(0, "Workflow paused: sign in to SBY or choose the exact course, then run the automatic workflow again.")
            return
        self.workflow_status(90, "SBY: submitting the certificate to the registry…")
        if self.issue_sby_certificate(confirm=False):
            self.workflow_status(100, "Complete: certificate submitted to SBY. Verify it in the registry.")

    def _ensure_teachloop_pdf(self):
        """Open the selected latest TeachLoop certificate, preview it, and save its PDF once."""
        c = db_conn()
        record = c.execute("SELECT source_certificate,teachloop_issue_date FROM submissions WHERE key=?", (self.selected_key,)).fetchone()
        c.close()
        saved = Path(record["source_certificate"] or "") if record else Path()
        if saved.is_file():
            downloads = Path.home() / "Downloads"
            downloads.mkdir(parents=True, exist_ok=True)
            if saved.parent.resolve() != downloads.resolve():
                destination = downloads / saved.name
                suffix = 2
                while destination.exists() and destination.resolve() != saved.resolve():
                    destination = downloads / f"{saved.stem}_{suffix}{saved.suffix}"
                    suffix += 1
                if destination.resolve() != saved.resolve():
                    shutil.copy2(saved, destination)
                    self._update("source_certificate", str(destination))
            return True
        self.workflow_status(20, "TeachLoop: opening the matched certificate preview…")
        self.preview_selected_teachloop()
        if self.portal_page is None or self.portal_page.is_closed():
            return False
        preview_page = self._find_teachloop_preview_page(self._applicant_name(self._selected_payload()))
        if preview_page is not None:
            self.portal_page = preview_page
        download_button = self._teachloop_download_control(self.portal_page)
        if download_button is None:
            self.say("TeachLoop preview did not open; the Download PDF control is not visible.")
            return False
        c = db_conn()
        date_record = c.execute("SELECT teachloop_issue_date FROM submissions WHERE key=?", (self.selected_key,)).fetchone()
        c.close()
        self.workflow_status(32, "TeachLoop: downloading the previewed certificate PDF…")
        if not self.download_teachloop_pdf():
            return False
        if not date_record or not date_record["teachloop_issue_date"]:
            self.workflow_status(42, "PDF downloaded, but TeachLoop's issue date could not be read; stopping before SBY issue.")
            messagebox.showwarning(APP_NAME, "The TeachLoop PDF was downloaded, but its issue date could not be read. Check the preview date before continuing to SBY.")
            return False
        c = db_conn(); result = c.execute("SELECT source_certificate FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()
        return bool(result and Path(result["source_certificate"] or "").is_file())
    def download_teachloop_pdf(self):
        if not self._require_selection(): return
        if self.portal_page is None or self.portal_page.is_closed():
            messagebox.showwarning(APP_NAME, "Open the selected TeachLoop certificate preview first."); return
        try:
            downloads = Path.home() / "Downloads"
            downloads.mkdir(exist_ok=True)
            with self.portal_page.expect_download(timeout=10000) as info:
                button = self._teachloop_download_control(self.portal_page)
                if button is None:
                    raise RuntimeError("The visible Download PDF control could not be located.")
                button.click(timeout=8000)
            download = info.value
            suggested = re.sub(r"[^A-Za-z0-9._ -]", "_", Path(download.suggested_filename).name)
            if not suggested.lower().endswith(".pdf"): suggested += ".pdf"
            destination = downloads / suggested
            suffix = 2
            while destination.exists():
                destination = downloads / f"{Path(suggested).stem}_{suffix}.pdf"; suffix += 1
            download.save_as(str(destination))
            self._update("source_certificate", str(destination))
            self._update("stage", "source certificate saved")
            payload = self._selected_payload()
            expected_name = self._applicant_name(payload)
            details = read_teachloop_certificate(destination, expected_name)
            file_stat = destination.stat()
            self._save_teachloop_raw(self.selected_key, {
                "pdf_details": {**details, "source_path": str(destination),
                                "source_size": file_stat.st_size,
                                "source_mtime_ns": file_stat.st_mtime_ns,
                                "cached_at": now()},
                "preview_url": self.portal_page.url if self.portal_page and not self.portal_page.is_closed() else "",
                "download_filename": destination.name,
            })
            self._refresh_selected()
            self.workflow_status(40, f"Downloaded TeachLoop certificate to Downloads: {destination.name}")
            return True
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Could not download the TeachLoop PDF. Use its Download PDF button and attach the file manually.\n\n{e}")
            return False

    @staticmethod
    def _teachloop_download_control(page):
        candidates = (
            page.get_by_role("button", name=re.compile(r"download\s*pdf", re.I)),
            page.locator('button:has-text("Download PDF"), a:has-text("Download PDF"), [role="button"]:has-text("Download PDF")'),
            page.get_by_text(re.compile(r"download\s*pdf", re.I)),
            page.locator("text=Download PDF"),
        )
        for locator in candidates:
            try:
                for index in range(locator.count()):
                    control = locator.nth(index)
                    if control.is_visible() and control.is_enabled():
                        return control
            except Exception:
                continue
        return None

    def compose_certificate_pdf(self, show_confirmation=True):
        if not self._require_selection(): return False
        c = db_conn(); record = c.execute("SELECT * FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()
        source_pdf = Path(record["source_certificate"] or "")
        photo_file = Path(record["photo_path"] or "")
        if not source_pdf.is_file():
            messagebox.showwarning(APP_NAME, "Download or attach the TeachLoop certificate PDF first."); return False
        if not photo_file.is_file() or not record["photo_processed"] or not record["photo_reviewed"]:
            messagebox.showwarning(APP_NAME, "Approve and process the applicant photo, then complete the photo spot-check first."); return False
        try:
            from certificate_pdf import add_photo_to_certificate
            output = Path.home() / "Downloads" / f"{source_pdf.stem}_with_photo.pdf"
            add_photo_to_certificate(source_pdf, photo_file, output)
            payload = json.loads(record["payload"])
            validation = validate_certificate_pdf(output, source_pdf, self._applicant_name(payload))
            self._update("final_certificate", str(output))
            self._update("stage", "final certificate ready for review")
            self._refresh_selected()
            self.say(f"Validated {validation['pages']}-page certificate ({validation['bytes']:,} bytes) for {self._applicant_name(payload)}; saved as {output.name}.")
            if show_confirmation:
                messagebox.showinfo(APP_NAME, f"Created the certificate PDF with the applicant photo:\n{output}\n\nReview the photo placement and full certificate before SBY upload.")
            return True
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Could not compose the PDF. You can still add the photo in Canva.\n\n{e}")
            return False

    def open_sby_add_form(self):
        if self.portal_page is None or self.portal_page.is_closed():
            self.open_portal(SBY_REGISTRY)
        if self.portal_page is None or self.portal_page.is_closed(): return False
        try:
            page = self.portal_page
            if "sby.yoga" not in page.url:
                page.goto(SBY_REGISTRY, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(500)
            if "/admin/login" in page.url.lower() or page.locator('input[type="password"]').count():
                self.workflow_status(0, "Waiting for SBY sign-in. Sign in in the Playwright browser, then run the automatic workflow again.")
                messagebox.showinfo(APP_NAME, "SBY requires its username and password. Enter them yourself in the open Playwright browser. After the SBY dashboard loads, click Run next certificate automatically again; the saved certificate PDFs will be reused. Do not send credentials in chat or add them to a file.")
                return False
            if page.get_by_text("Issue new certificate", exact=False).count():
                self.say("The SBY Add Certificate form is already open.")
                return True
            page.goto(SBY_REGISTRY, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(500)
            if "/admin/login" in page.url.lower() or page.locator('input[type="password"]').count():
                self.workflow_status(0, "Waiting for SBY sign-in. Sign in in the Playwright browser, then run the automatic workflow again.")
                messagebox.showinfo(APP_NAME, "SBY requires its username and password. Enter them yourself in the open Playwright browser. After the SBY dashboard loads, click Run next certificate automatically again; the saved certificate PDFs will be reused. Do not send credentials in chat or add them to a file.")
                return False
            page.get_by_role("button", name=re.compile("add certificate", re.I)).click(timeout=10000)
            self.say("Opened the SBY Add Certificate form.")
            return True
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Could not open the Add Certificate form. Confirm SBY is signed in in the Playwright browser.\n\n{e}")
            return False
    def prepare_sby_form(self):
        if not self._require_selection(): return False
        c = db_conn(); record = c.execute("SELECT * FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()
        final_pdf = Path(record["final_certificate"] or "")
        payload = json.loads(record["payload"])
        sheet_name = self._applicant_name(payload)
        teachloop = self._teachloop_pdf_details(record, sheet_name)
        name = teachloop["name"] or sheet_name
        member_id = teachloop["member_id"] or str(payload.get(self.config.get("member_id_header", ""), "")).strip()
        if not final_pdf.is_file() or final_pdf.suffix.lower() != ".pdf":
            messagebox.showwarning(APP_NAME, "Create or attach the final certificate PDF with the applicant photo first."); return False
        if final_pdf.stat().st_size > 10 * 1024 * 1024:
            messagebox.showwarning(APP_NAME, "The SBY form accepts PDFs up to 10 MB. Reduce the PDF size before uploading."); return False
        if not name or not member_id:
            messagebox.showwarning(APP_NAME, "This row needs an applicant name and Member ID. Check the First/Last Name and Member ID header settings."); return False
        if not record["photo_processed"] or not record["photo_reviewed"]:
            messagebox.showwarning(APP_NAME, "Prepare and spot-check the applicant photos before preparing the SBY certificate."); return False
        try:
            validate_certificate_pdf(final_pdf, record["source_certificate"], name)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"The selected certificate PDF is not safe to upload: {exc}")
            return False
        if self.portal_page is None or "sby.yoga" not in self.portal_page.url or not self.portal_page.get_by_text("Issue new certificate", exact=False).count():
            if not self.open_sby_add_form(): return False
        if self.portal_page is None: return False
        try:
            page = self.portal_page
            try:
                page.get_by_placeholder(re.compile(r"john\s+doe", re.I)).fill(name, timeout=2000)
            except Exception:
                page.get_by_label(re.compile(r"^name", re.I)).fill(name, timeout=3000)
            try:
                page.get_by_placeholder(re.compile(r"00000000")).fill(member_id, timeout=2000)
            except Exception:
                page.get_by_label(re.compile(r"^member id", re.I)).fill(member_id, timeout=3000)
            pdf_input = page.locator('input[type="file"]').first
            pdf_input.set_input_files([])
            pdf_input.set_input_files(str(final_pdf))
            try:
                page.get_by_text(re.compile(r"PDF uploaded", re.I)).first.wait_for(state="visible", timeout=8000)
            except Exception:
                if not sby_pdf_upload_visible(page):
                    raise RuntimeError("SBY did not confirm the certificate PDF upload.")
            issue_date = teachloop["issue_date"] or record["teachloop_issue_date"]
            if issue_date:
                page.locator('input[type="date"]').first.fill(issue_date)
            course = str(payload.get(self.config.get("course_header", ""), "")).strip()
            try:
                selector = page.get_by_label(re.compile(r"^course", re.I))
                if selector.count() == 0: raise ValueError("course label not found")
            except Exception:
                selector = page.locator("select").first
            options = selector.locator("option").all_text_contents()
            selected = match_course_option("", teachloop["text"], options) or match_course_option(course, "", options)
            if selected:
                selector.select_option(label=selected)
                course_note = f"Course selected automatically from the sheet value or TeachLoop certificate text: {selected}."
            else:
                course_note = f"Choose the course manually from the required dropdown. Sheet value: {course or '(blank)'}; options: {', '.join(x.strip() for x in options if x.strip())}"
            self.say("SBY form prepared; review the issue date, course, member ID, name, and attached PDF before issuing.")
            if not selected:
                messagebox.showinfo(APP_NAME, course_note + ("\nIssue date was copied from the TeachLoop preview." if issue_date else "\nIssue date was left at the form default because it was not detected in the TeachLoop preview."))
                return False
            return True
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Could not fill the SBY form. Leave the form open and enter the fields manually.\n\n{e}")
            return False

    def issue_sby_certificate(self, confirm=True):
        if not self._require_selection(): return False
        if self.portal_page is None or self.portal_page.is_closed():
            messagebox.showwarning(APP_NAME, "Open and prepare the SBY Add Certificate form first."); return False
        c = db_conn(); current = c.execute("SELECT stage,source_certificate,payload,teachloop_raw_json FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()
        if current and current["stage"] in ("verify SBY registry", "submitted to SBY", "uploaded to SBY"):
            messagebox.showwarning(APP_NAME, "This row was already submitted or is awaiting registry verification. Check the SBY registry before attempting another issue."); return False
        payload = json.loads(current["payload"]) if current else self._selected_payload()
        sheet_name = self._applicant_name(payload)
        teachloop = self._teachloop_pdf_details(current, sheet_name) if current else read_teachloop_certificate("", sheet_name)
        name = teachloop["name"] or sheet_name
        member_id = teachloop["member_id"] or str(payload.get(self.config.get("member_id_header", ""), "")).strip()
        try:
            page = self.portal_page
            try:
                course_select = page.get_by_label(re.compile(r"^course", re.I))
                if course_select.count() == 0: raise ValueError("course label not found")
            except Exception:
                course_select = page.locator("select").first
            course = course_select.locator("option:checked").text_content().strip()
            if not course or course.lower().startswith("select a course"):
                messagebox.showwarning(APP_NAME, "Select the correct course in the SBY form before issuing."); return False
            pdf = page.locator('input[type="file"]').first
            expected_pdf = Path(self._selected_certificate_path() or "")
            if not expected_pdf.is_file():
                messagebox.showwarning(APP_NAME, "The finished certificate PDF is missing. Run the workflow again to attach it."); return False
            # The prepare step freshly attached the PDF and waited for SBY's
            # visible completion state. Reupload only if the form lost it.
            if not sby_pdf_upload_visible(page):
                pdf.set_input_files(str(expected_pdf))
                try:
                    page.get_by_text(re.compile(r"PDF uploaded", re.I)).first.wait_for(state="visible", timeout=8000)
                except Exception:
                    if not sby_pdf_upload_visible(page):
                        raise RuntimeError("SBY did not show its PDF uploaded confirmation after attachment.")
            issue_date = page.locator('input[type="date"]').first.input_value()
            if confirm and not messagebox.askyesno(APP_NAME, f"This publishes a certificate in the public SBY registry. Confirm all details are correct:\n\nIssue date: {issue_date}\nName: {name}\nMember ID: {member_id}\nCourse: {course}\nPDF: {Path(self._selected_certificate_path()).name}\n\nIssue this certificate now?"):
                return False
            page.get_by_role("button", name=re.compile(r"^issue certificate$", re.I)).click()
            page.wait_for_timeout(1800)
            try:
                response_text = page.locator("body").inner_text(timeout=5000)
            except Exception:
                response_text = ""
            if sby_duplicate_member_id_error(response_text):
                self._update("stage", "duplicate member ID")
                self.workflow_status(0, f"SBY rejected {name}: Member ID {member_id} already exists. Correct the Member ID and retry.")
                messagebox.showwarning(
                    APP_NAME,
                    f"SBY reports that Member ID {member_id} already exists. The certificate was not marked as issued. Verify the ID on the TeachLoop certificate and the sheet; correct it at the source, sync again, then retry. Do not reuse a different person's ID."
                )
                return False
            self._update("stage", "verify SBY registry")
            self._refresh_selected()
            self.say("Submission sent. Verify the new row in the SBY registry before marking it uploaded.")
            return True
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Could not submit the SBY certificate. Review the open form and submit manually if appropriate.\n\n{e}")
            return False

    def _selected_certificate_path(self):
        c = db_conn(); row = c.execute("SELECT final_certificate FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()
        return row["final_certificate"] if row else ""

    def prepare_photo_folder(self):
        if self.busy: return
        has_downloaded_photos = any(p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
                                    for p in PHOTO_DIR.rglob("*"))
        folder = str(PHOTO_DIR) if has_downloaded_photos else filedialog.askdirectory(title="Choose the folder containing the source applicant photos")
        if not folder: return
        self.busy = True
        self.say("Preparing photos locally: quarter-turn orientation, background removal, 207×266 crop…")
        threading.Thread(target=self._prepare_photo_work, args=(folder,), daemon=True).start()

    def _prepare_photo_work(self, folder):
        try:
            from photo_processor import process_folder
            def progress(done, total, filename):
                value = 16 + round(20 * done / max(total, 1)) if self.pending_workflow_key else round(100 * done / max(total, 1))
                self.root.after(0, lambda d=done, t=total, n=filename, v=value:
                                self.workflow_status(v, f"Preparing applicant photos {d}/{t}: {n}"))
            result = process_folder(folder, progress)
            source_root = Path(folder).resolve()
            output_root = Path(result["output_folder"]).resolve()
            c = db_conn()
            for r in c.execute("SELECT key,photo_path,photo_name FROM submissions").fetchall():
                target = None
                if r["photo_path"]:
                    source_path = Path(r["photo_path"])
                    if source_path.exists() and source_path.resolve().is_relative_to(source_root):
                        relative = source_path.resolve().relative_to(source_root)
                        target = output_root / relative.parent / f"{source_path.stem}.jpg"
                if target is None and r["photo_name"]:
                    possible = list(output_root.rglob(f"{Path(r['photo_name']).stem}.jpg"))
                    if len(possible) == 1: target = possible[0]
                if target and target.exists():
                    c.execute("UPDATE submissions SET photo_path=?,photo_processed=1,photo_reviewed=0,stage='photo spot-check',updated=? WHERE key=?",
                              (str(target), now(), r["key"]))
            c.commit(); c.close()
            self.root.after(0, lambda result=result: self._photo_prepare_done(result))
        except Exception as e:
            self.root.after(0, lambda msg=str(e): self._photo_prepare_error(msg))

    def _photo_prepare_done(self, result):
        self.busy = False; self.refresh_table()
        self.workflow_status(36 if self.pending_workflow_key else 100,
                             f"Prepared {result['processed']} photos. Spot-check the contact sheet before using them.")
        if result["contact_sheet"]:
            try: os.startfile(result["contact_sheet"])
            except Exception: pass
        details = (f"Processed {result['processed']} of {result['total']} images.\n"
                   f"No face found: {result['no_face']} (center-cropped and flagged)\n"
                   f"Under 15 KB: {result['under_15kb']} (flagged for review)\n"
                   f"Errors/skipped duplicate names: {result['errors']}\n\n"
                   f"Outputs and report: {result['output_folder']}\n"
                   f"Review the contact sheet for hair/shoulder clipping before use.")
        reviewed = bool(result["contact_sheet"] and messagebox.askyesno(APP_NAME, details + "\n\nHave you completed the spot-check of the random sample?"))
        if reviewed:
            output_root = Path(result["output_folder"]).resolve()
            c = db_conn()
            records = c.execute("SELECT key,photo_path,photo_score FROM submissions WHERE photo_processed=1").fetchall()
            for r in records:
                if r["photo_path"] and Path(r["photo_path"]).resolve().is_relative_to(output_root):
                    if r["photo_score"] is not None and r["photo_score"] >= 0.999:
                        c.execute("UPDATE submissions SET photo_reviewed=1,stage='photo approved',updated=? WHERE key=?", (now(), r["key"]))
                    else:
                        c.execute("UPDATE submissions SET photo_reviewed=1,updated=? WHERE key=?", (now(), r["key"]))
            c.commit(); c.close(); self.refresh_table()
            if self.selected_key and self.tree.exists(self.selected_key):
                self.tree.selection_set(self.selected_key); self.on_select()
            self.say("Spot-check recorded for processed photos in this batch.")
            if self.pending_workflow_key:
                pending = self.pending_workflow_key
                self.pending_workflow_key = None
                self.selected_key = pending
                c = db_conn(); ready = c.execute("SELECT photo_processed,photo_reviewed,stage FROM submissions WHERE key=?", (pending,)).fetchone(); c.close()
                if ready and ready["photo_processed"] and ready["photo_reviewed"] and ready["stage"] == "photo approved":
                    try:
                        self.tree.selection_set(pending); self.tree.see(pending); self.on_select()
                    except Exception: pass
                    self.workflow_status(40, "Photo prepared and spot-check confirmed; continuing with the TeachLoop certificate…")
                    self.run_selected_workflow()
                else:
                    self.workflow_status(0, "Photo requires an individual match review before continuing.")
                    messagebox.showinfo(APP_NAME, "The matched row's photo needs individual approval. Choose/approve the photo, then click Run next TeachLoop certificate again.")
        elif self.pending_workflow_key:
            self.pending_workflow_key = None
            self.workflow_status(0, "Workflow paused; review the contact sheet and click Run next TeachLoop certificate again.")

    def _photo_prepare_error(self, error):
        self.busy = False; self.say("Photo preparation failed.")
        self.pending_workflow_key = None
        self.workflow_status(0, "Photo preparation failed; see the error message.")
        messagebox.showerror(APP_NAME, f"Could not prepare the photo folder. Run setup_windows.bat to install the photo tools.\n\n{error}")

    def say(self, msg):
        self.status.set(msg); self.root.update_idletasks()

    def save_settings(self):
        self.config.update({k: v.get().strip() for k, v in self.vars.items()})
        save_config(self.config); self.say("Settings saved locally.")

    def open_drive(self):
        folder = self.vars["drive_folder_id"].get().strip()
        if folder: webbrowser.open(f"https://drive.google.com/drive/folders/{folder}")
        else: messagebox.showinfo(APP_NAME, "Enter the Drive folder ID first.")

    def sync(self):
        if self.busy: return
        self.save_settings(); self.busy = True; self.syncing = True; self.say("Connecting to Google… first use opens the Google consent page.")
        threading.Thread(target=self._sync_work, daemon=True).start()

    def _sync_work(self):
        try:
            con = GoogleConnector(self.config); con.connect()
            self.root.after(0, lambda: self.say("Google connected. Reading the response sheet…"))
            rows = con.read_rows()
            self.root.after(0, lambda count=len(rows): self.say(f"Loaded {count} responses. Reading row photo links…"))
            names = {norm(h): h for _, payload in rows for h in payload}
            nheader = self._configured_or_guess(names, "name_header", ("full name", "first name", "applicant name", "name"))
            lheader = self._configured_or_guess(names, "last_name_header", ("last name",))
            eheader = self._configured_or_guess(names, "email_header", ("email", "e mail"))
            dheader = self._configured_or_guess(names, "date_header", ("timestamp", "submitted at", "submission date", "date submitted"))
            pheader = self._configured_or_guess(names, "photo_upload_header", ("profile photo", "photo upload", "photo to add"))
            mheader = self._configured_or_guess(names, "member_id_header", ("member id", "trainee id", "id"))
            cheader = self._configured_or_guess(names, "course_header", ("course", "batch"))
            if not nheader or nheader not in names.values():
                raise ValueError("Set the exact Name column header from row 1 of the response sheet in settings.")
            lheader = lheader if lheader in names.values() else ""
            eheader = eheader if eheader in names.values() else ""
            dheader = dheader if dheader in names.values() else ""
            pheader = pheader if pheader in names.values() else ""
            mheader = mheader if mheader in names.values() else ""
            cheader = cheader if cheader in names.values() else ""
            self.config.update(name_header=nheader, last_name_header=lheader if lheader in names.values() else "",
                               email_header=eheader or "", date_header=dheader if dheader in names.values() else "",
                               photo_upload_header=pheader if pheader in names.values() else "",
                               member_id_header=mheader, course_header=cheader)
            for key, value in (("name_header", nheader), ("last_name_header", self.config["last_name_header"]),
                               ("email_header", eheader or ""), ("date_header", self.config["date_header"]),
                               ("photo_upload_header", self.config["photo_upload_header"]),
                               ("member_id_header", mheader), ("course_header", cheader)):
                self.vars[key].set(value)
            save_config(self.config)
            folder_id = self.config["drive_folder_id"].strip()
            if folder_id and not re.fullmatch(r"[-\w]{20,}", folder_id):
                folder_id = ""
                self.config["drive_folder_id"] = ""
                self.vars["drive_folder_id"].set("")
                save_config(self.config)
            photos = con.list_photos() if folder_id else []
            c = db_conn()
            allowed_headers = [h for h in (nheader, self.config["last_name_header"], eheader,
                                             self.config["date_header"], pheader, mheader, cheader) if h]
            for old in c.execute("SELECT key,payload FROM submissions").fetchall():
                old_payload = json.loads(old["payload"])
                minimized = {h: old_payload.get(h, "") for h in allowed_headers if h in old_payload}
                if minimized != old_payload:
                    c.execute("UPDATE submissions SET payload=? WHERE key=?",
                              (json.dumps(minimized, ensure_ascii=False), old["key"]))
            c.commit()
            for rowindex, (rownum, payload) in enumerate(rows, 1):
                if rowindex == 1 or rowindex % 25 == 0 or rowindex == len(rows):
                    self.root.after(0, lambda current=rowindex, total=len(rows):
                                    self.say(f"Syncing sheet rows {current} of {total}; linked files download when selected…"))
                stamp = str(payload.get(dheader, "")) if dheader else str(rownum)
                email = norm(payload.get(eheader, "")) if eheader else ""
                key = email + "|" + stamp if email else f"row:{rownum}"
                first = str(payload.get(nheader, "")).strip()
                last = str(payload.get(self.config["last_name_header"], "")).strip() if self.config["last_name_header"] else ""
                full_name = " ".join(x for x in (first, last) if x)
                photo_cell = str(payload.get(pheader, "")).strip() if pheader else ""
                photo_id = drive_file_id(photo_cell)
                photo_error = ""
                prior_photo = c.execute("SELECT photo_name,photo_path FROM submissions WHERE photo_id=? AND photo_path IS NOT NULL LIMIT 1", (photo_id,)).fetchone() if photo_id else None
                cached_photo_path = prior_photo["photo_path"] if prior_photo and Path(prior_photo["photo_path"]).is_file() else ""
                if cached_photo_path:
                    photo = {"id": photo_id, "name": prior_photo["photo_name"] or Path(cached_photo_path).name, "mimeType": "image/cached"}
                    photo_path = cached_photo_path
                elif photo_id:
                    # Keep the exact row link. Downloading/inspecting every linked
                    # file made startup sync slow; fetch this one only when selected.
                    label = photo_cell if not photo_cell.lower().startswith(("http://", "https://")) else ""
                    label = Path(label).name if label else f"row_{rownum}_photo"
                    label = re.sub(r"[^A-Za-z0-9._-]", "_", label)[:100] or f"row_{rownum}_photo"
                    photo = {"id": photo_id, "name": label, "mimeType": "image/linked"}
                    photo_path = ""
                else:
                    photo = next((f for f in photos if f["id"] == photo_id), None) if photo_id else None
                    photo_path = ""
                exists = c.execute("SELECT key FROM submissions WHERE key=?", (key,)).fetchone()
                safe_payload = {k: payload.get(k, "") for k in (nheader, self.config["last_name_header"], eheader, dheader, pheader, mheader, cheader) if k}
                if exists:
                    if photo_id and photo:
                        next_stage = "photo ready" if photo_path else "photo linked"
                        c.execute("UPDATE submissions SET payload=?,sheet_row=?,photo_id=?,photo_name=?,photo_score=1.0,photo_path=?,stage=CASE WHEN photo_id<>? OR photo_path IS NULL THEN ? ELSE stage END,error=NULL,updated=? WHERE key=?",
                                  (json.dumps(safe_payload, ensure_ascii=False), rownum, photo_id, photo["name"], photo_path or None, photo_id, next_stage, now(), key))
                    else:
                        stage = "photo link error" if photo_error else None
                        if stage:
                            c.execute("UPDATE submissions SET payload=?,sheet_row=?,stage=?,error=?,updated=? WHERE key=?",
                                      (json.dumps(safe_payload, ensure_ascii=False), rownum, stage, photo_error, now(), key))
                        else:
                            c.execute("UPDATE submissions SET payload=?,sheet_row=?,updated=? WHERE key=?", (json.dumps(safe_payload, ensure_ascii=False), rownum, now(), key))
                    if rowindex % 50 == 0:
                        c.commit()
                    continue
                candidates = photo_candidates(full_name, photos)
                best = candidates[0] if candidates else (None, None)
                if photo_id and photo:
                    best = (1.0, photo)
                direct_link = bool(photo_id and photo and best[1] and best[1]["id"] == photo_id)
                stage = "photo ready" if direct_link and photo_path else ("photo linked" if direct_link else ("photo review" if best[1] else "new"))
                c.execute("INSERT INTO submissions(key,sheet_row,payload,photo_id,photo_name,photo_score,photo_path,stage,error,updated) VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (key, rownum, json.dumps(safe_payload, ensure_ascii=False), best[1]["id"] if best[1] else None,
                           best[1]["name"] if best[1] else None, best[0], photo_path, stage, photo_error or None, now()))
                if rowindex % 50 == 0:
                    c.commit()
            c.commit(); c.close(); self.connector = con; self.photos = photos
            self.root.after(0, lambda: self._sync_done(len(rows), len(photos)))
        except Exception as e:
            try:
                c.close()
            except Exception:
                pass
            self.root.after(0, lambda msg=str(e): self._sync_error(msg))

    @staticmethod
    def _guess_header(headers, hints):
        for h in headers.values():
            nh = norm(h)
            if any(norm(x) in nh for x in hints): return h
        return ""

    def _configured_or_guess(self, headers, setting, hints):
        configured = self.config.get(setting, "")
        if configured in headers.values():
            return configured
        return self._guess_header(headers, hints)

    def _sync_done(self, rows, photos):
        c = db_conn()
        linked = c.execute("SELECT COUNT(*) FROM submissions WHERE photo_id IS NOT NULL AND photo_path IS NOT NULL").fetchone()[0]
        available = c.execute("SELECT COUNT(*) FROM submissions WHERE photo_id IS NOT NULL").fetchone()[0]
        c.close()
        self.busy = False; self.syncing = False; self.refresh_table()
        self.say(f"Synced {rows} sheet rows; {available} row-linked photos found ({linked} already cached; others download when selected); {photos} optional Drive-folder photos found.")
        if self.applicant_filter.get().strip():
            self.search_applicant()
        if self.pending_run_after_sync:
            self.pending_run_after_sync = False
            self.root.after(100, self.run_next_teachloop_workflow)

    def search_applicant(self):
        """Filter the synced sheet by applicant name and select a unique result."""
        query = norm(self.applicant_filter.get())
        if not query:
            messagebox.showinfo(APP_NAME, "Type an applicant's first name, last name, or full name, then click Search.")
            return
        self.refresh_table()
        matches = list(self.tree.get_children())
        if not matches:
            self.say(f"No synced sheet applicant matches '{self.applicant_filter.get().strip()}'.")
            messagebox.showinfo(APP_NAME, f"No applicant matched '{self.applicant_filter.get().strip()}'. Close and reopen the agent to refresh the sheet.")
            return
        exact = [iid for iid in matches if norm(self.tree.set(iid, "name")) == query]
        if len(exact) == 1:
            matches = exact
        if len(matches) == 1:
            iid = matches[0]
            self.tree.selection_set(iid); self.tree.focus(iid); self.tree.see(iid)
            self.on_select()
            self.say(f"Found {self.tree.set(iid, 'name')} in the synced Google Sheet. Select Run next certificate automatically to continue.")
        else:
            self.say(f"Found {len(matches)} sheet rows matching '{self.applicant_filter.get().strip()}'. Select the correct applicant row.")

    def _sync_error(self, error):
        self.busy = False; self.syncing = False; self.say("Sync failed."); messagebox.showerror(APP_NAME, error)

    def _applicant_name(self, payload):
        first = str(payload.get(self.config["name_header"], "")).strip()
        last_header = self.config.get("last_name_header", "")
        last = str(payload.get(last_header, "")).strip() if last_header else ""
        return " ".join(x for x in (first, last) if x)

    def refresh_table(self):
        for iid in self.tree.get_children(): self.tree.delete(iid)
        c = db_conn(); records = c.execute("SELECT * FROM submissions ORDER BY sheet_row DESC").fetchall(); c.close()
        query = norm(self.applicant_filter.get()) if hasattr(self, "applicant_filter") else ""
        for r in records:
            p = json.loads(r["payload"]); name = self._applicant_name(p)
            if query and query not in norm(name): continue
            email = p.get(self.config["email_header"], "") if self.config["email_header"] else ""
            date = p.get(self.config["date_header"], "") if self.config["date_header"] else ""
            score = f"{r['photo_score']:.0%}" if r["photo_score"] is not None else "—"
            self.tree.insert("", END, iid=r["key"], values=(name, email, date, r["photo_name"] or "No match", score, r["stage"]))
        if getattr(self, "selected_key", None) and self.tree.exists(self.selected_key):
            self.tree.selection_set(self.selected_key)
        elif getattr(self, "selected_key", None):
            self.selected_key = None
            if hasattr(self, "details"):
                self.details.configure(text="Select a row to see fields, photo match, and actions.")

    def on_select(self, _event=None):
        sel = self.tree.selection()
        if not sel: return
        self.selected_key = sel[0]; c = db_conn(); r = c.execute("SELECT * FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()
        p = json.loads(r["payload"])
        fields = "\n".join(f"{k}: {v}" for k, v in p.items())
        score = f"{r['photo_score']:.0%}" if r["photo_score"] is not None else "No candidate"
        text = (f"Stage: {r['stage']}     Suggested photo: {r['photo_name'] or 'none'} ({score})\n"
                f"Photo lookup: {r['error'] or 'no error'}\n"
                f"Approved photo file: {r['photo_path'] or 'not selected'}     Prepared: {'yes' if r['photo_processed'] else 'no'}     Spot-check: {'done' if r['photo_reviewed'] else 'needed'}\n"
                f"TeachLoop issue date: {r['teachloop_issue_date'] or 'not captured'}\n"
                f"Source certificate: {r['source_certificate'] or 'not attached'}\n"
                f"Final certificate PDF: {r['final_certificate'] or 'not attached'}\n"
                f"SBY registry reference: {r['registry_reference'] or 'not recorded'}\n\n{fields}")
        self.details.configure(text=text)

    def _selected_payload(self):
        c = db_conn()
        r = c.execute("SELECT payload FROM submissions WHERE key=?", (self.selected_key,)).fetchone()
        c.close()
        return json.loads(r["payload"]) if r else {}

    def choose_photo(self):
        if not self._require_selection(): return
        c = db_conn(); r = c.execute("SELECT * FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()
        if r["photo_processed"] and r["photo_path"] and Path(r["photo_path"]).exists():
            if messagebox.askyesno(APP_NAME, f"Use the prepared photo {Path(r['photo_path']).name} for this applicant?"):
                self._update("stage", "photo approved"); self._refresh_selected(); return
        p = json.loads(r["payload"]); name = self._applicant_name(p) or "applicant"
        candidates = photo_candidates(name, self.photos)
        if r["photo_id"] and r["photo_name"] and not any(f["id"] == r["photo_id"] for _, f in candidates):
            candidates.insert(0, (float(r["photo_score"] or 1.0), {"id": r["photo_id"], "name": r["photo_name"]}))
        if candidates:
            choices = "\n".join(f"{i+1}. {x['name']} — {s:.0%}" for i, (s, x) in enumerate(candidates))
            options = [x[1]["name"] for x in candidates] + ["Choose local photo file…", "Cancel"]
            from tkinter import simpledialog
            choice = simpledialog.askinteger(APP_NAME, f"Suggested Drive matches:\n{choices}\n\nEnter a number from 1 to {len(options)}. Last options are local file and cancel.", minvalue=1, maxvalue=len(options))
            if choice is None or choice == len(options): return
            if choice == len(options)-1:
                path = filedialog.askopenfilename(title="Choose applicant photo", filetypes=[("Images", "*.jpg *.jpeg *.png *.webp")])
                if not path: return
                self._update("photo_path", path); self._update("photo_processed", 0); self._update("photo_reviewed", 0); self._update("stage", "photo approved")
            else:
                score, f = candidates[choice-1]
                dest = PHOTO_DIR / re.sub(r"[^A-Za-z0-9._-]", "_", f["name"])
                try:
                    if not self.connector: self.connector = GoogleConnector(self.config); self.connector.connect()
                    dest = self.connector.download_photo(f["id"], dest, f.get("mimeType", ""))
                except Exception as e: messagebox.showerror(APP_NAME, str(e)); return
                self._update("photo_id", f["id"]); self._update("photo_name", f["name"]); self._update("photo_score", score)
                self._update("photo_path", str(dest)); self._update("photo_processed", 0); self._update("photo_reviewed", 0); self._update("stage", "photo approved")
        else:
            path = filedialog.askopenfilename(title="Choose applicant photo", filetypes=[("Images", "*.jpg *.jpeg *.png *.webp")])
            if path: self._update("photo_path", path); self._update("photo_processed", 0); self._update("photo_reviewed", 0); self._update("stage", "photo approved")
        self._refresh_selected()

    def attach_source(self):
        if not self._require_selection(): return
        path = filedialog.askopenfilename(title="Select downloaded Teachloop certificate", filetypes=[("PDF", "*.pdf")])
        if path: self._update("source_certificate", path); self._update("stage", "source certificate saved"); self._refresh_selected()

    def attach_final(self):
        if not self._require_selection(): return
        c = db_conn(); r = c.execute("SELECT photo_path,source_certificate,photo_processed,photo_reviewed FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()
        if not r["photo_path"]:
            messagebox.showwarning(APP_NAME, "Approve the applicant photo before attaching the final certificate."); return
        if not r["source_certificate"]:
            messagebox.showwarning(APP_NAME, "Download the TeachLoop certificate before attaching a replacement final PDF."); return
        if not r["photo_processed"] or not r["photo_reviewed"]:
            messagebox.showwarning(APP_NAME, "Prepare the source photo folder and complete the random spot-check before attaching the final certificate."); return
        path = filedialog.askopenfilename(title="Select final certificate PDF", filetypes=[("PDF", "*.pdf")])
        if path and Path(path).stat().st_size > 10 * 1024 * 1024:
            messagebox.showwarning(APP_NAME, "The SBY form accepts PDFs up to 10 MB. Reduce the file size and attach it again."); return
        if path: self._update("final_certificate", path); self._update("stage", "ready for SBY upload"); self._refresh_selected()

    def mark_uploaded(self):
        if not self._require_selection(): return
        c = db_conn(); r = c.execute("SELECT final_certificate FROM submissions WHERE key=?", (self.selected_key,)).fetchone(); c.close()
        if not r["final_certificate"]:
            messagebox.showwarning(APP_NAME, "Create or attach the final certificate PDF before marking it uploaded."); return
        from tkinter import simpledialog
        ref = simpledialog.askstring(APP_NAME, "Enter the Certificate Registry record ID or confirmation reference:")
        if ref:
            self._update("registry_reference", ref); self._update("stage", "uploaded to SBY"); self._refresh_selected()

    def _require_selection(self):
        if not self.selected_key:
            messagebox.showinfo(APP_NAME, "Select a submission row first."); return False
        return True

    def _save_teachloop_raw(self, key, values):
        c = db_conn()
        row = c.execute("SELECT teachloop_raw_json FROM submissions WHERE key=?", (key,)).fetchone()
        try:
            raw = json.loads(row["teachloop_raw_json"] or "{}") if row else {}
        except (TypeError, json.JSONDecodeError):
            raw = {}
        raw.update(values)
        c.execute("UPDATE submissions SET teachloop_raw_json=?,updated=? WHERE key=?",
                  (json.dumps(raw, ensure_ascii=False), now(), key))
        c.commit(); c.close()

    def _teachloop_pdf_details(self, record, expected_name=""):
        path = Path(record["source_certificate"] or "")
        if not path.is_file():
            return {"name": "", "member_id": "", "issue_date": "", "text": ""}
        try:
            raw = json.loads(record["teachloop_raw_json"] or "{}")
        except (TypeError, json.JSONDecodeError, KeyError):
            raw = {}
        stat = path.stat()
        cache = raw.get("pdf_details", {})
        if (cache.get("source_path") == str(path)
                and cache.get("source_size") == stat.st_size
                and cache.get("source_mtime_ns") == stat.st_mtime_ns):
            return {k: cache.get(k, "") for k in ("name", "member_id", "issue_date", "text")}
        details = read_teachloop_certificate(path, expected_name)
        cache = {**details, "source_path": str(path), "source_size": stat.st_size,
                 "source_mtime_ns": stat.st_mtime_ns, "cached_at": now()}
        self._save_teachloop_raw(self.selected_key, {"pdf_details": cache})
        return details

    def _update(self, field, value):
        c = db_conn(); c.execute(f"UPDATE submissions SET {field}=?,updated=? WHERE key=?", (value, now(), self.selected_key)); c.commit(); c.close()

    def _refresh_selected(self):
        key = self.selected_key; self.refresh_table(); self.tree.selection_set(key); self.tree.see(key); self.on_select()


if __name__ == "__main__":
    root = Tk()
    AgentApp(root)
    root.mainloop()
