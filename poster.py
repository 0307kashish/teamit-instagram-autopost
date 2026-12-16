#!/usr/bin/env python3
"""Publish due posts to Instagram from the Google Sheet tracker (or schedule.csv).

Runs on GitHub Actions (see .github/workflows/instagram-autopost.yml).
Each row whose date/time has arrived and whose Status is empty gets posted,
then Status / Posted at / Post ID / Error are written back to that row.

Environment:
  IG_ACCESS_TOKEN              Instagram user access token                      [required]
  SHEET_ID                     Google Sheet ID; if unset, schedule.csv is used
  SHEET_TAB                    Tab name in the sheet (default "Schedule")
  GOOGLE_SERVICE_ACCOUNT_JSON  Service-account key (JSON text) that can edit the sheet
  MEDIA_BASE_URL               Public base URL of the media/ folder (optional; defaults to
                               raw.githubusercontent.com for this repo)
  DRIVE_FOLDER_ID              Google Drive media folder (ID or link); the Media column can then
                               hold a file name, folder/file, or a subfolder name (= carousel)
  TIMEZONE                     Timezone of the schedule (default Asia/Kolkata = IST)
  MAX_LATE_HOURS               Rows more than this many hours overdue are skipped (default 24)
  IG_API_VERSION               Graph API version (default v23.0)
  DRY_RUN                      1 = only check and print, post nothing, write nothing
  READY_STATUS                 If set (e.g. "Approved"), only rows with this Status are posted;
                               otherwise rows with an empty Status are posted
  POSTED_STATUS                Status written after posting (default "posted")
  BRAND                        Label printed in the log (e.g. Propzilla)
  IG_USERNAME                  Instagram account to post to, found through the token's Pages
                               (use instead of IG_USER_ID)
  CHECK_ALL_ROWS               1 = manual runs also check future rows that aren't ready yet
  FACEBOOK                     0 = don't also post to the Facebook Page (default: post to both).
                               Needs a Page token with pages_manage_posts; the link goes in a
                               "Facebook link" column if the sheet has one.

Sheets laid out like the Propzilla tracker also work: "Content type" is read as Type,
"Media URL(s)" as Media, the first "Post ID" column as the row number, "Scheduled ID" gets the
Instagram post ID and "Live link" the post's link. With Media empty, the Drive subfolder whose
name starts with "<row number> - " is used.
"""
import csv
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent
SCHEDULE_CSV = ROOT / "schedule.csv"
MEDIA_DIR = ROOT / "media"

TZ = ZoneInfo(os.environ.get("TIMEZONE") or "Asia/Kolkata")
# graph.facebook.com = Instagram API with Facebook login (Page access token)
# graph.instagram.com = Instagram API with Instagram login (Instagram user token)
API_HOST = os.environ.get("IG_GRAPH_HOST") or "graph.facebook.com"
API = f"https://{API_HOST}/{os.environ.get('IG_API_VERSION') or 'v27.0'}"
IG_USER_ID = os.environ.get("IG_USER_ID", "").strip()
IG_USERNAME = os.environ.get("IG_USERNAME", "").strip().lstrip("@").lower()
TOKEN = os.environ.get("IG_ACCESS_TOKEN", "").strip().lstrip("﻿").strip()
DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
MAX_LATE_HOURS = float(os.environ.get("MAX_LATE_HOURS") or 24)

FIELDS = ["date", "time", "type", "caption", "hashtags", "media",
          "status", "posted_at", "post_id", "error"]
RESULT_FIELDS = ["status", "posted_at", "post_id", "error"]
FACEBOOK = (os.environ.get("FACEBOOK") or "1").strip().lower() not in ("0", "false", "no")
DONE = ("posted", "published", "skipped", "failed")
READY_STATUS = (os.environ.get("READY_STATUS") or "").strip().lower()
POSTED_STATUS = (os.environ.get("POSTED_STATUS") or "posted").strip()
BRAND = (os.environ.get("BRAND") or "").strip()
TYPES = ("image", "reel", "carousel", "story")
VIDEO_EXT = (".mp4", ".mov")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")
DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y", "%d %b %Y")
TIME_FORMATS = ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M%p")
SHEETS_EPOCH = datetime(1899, 12, 30)


def norm_header(h):
    """'Time (IST)' -> 'time', 'Posted at' -> 'posted_at'."""
    h = re.sub(r"\(.*?\)", "", str(h)).strip().lower()
    return re.sub(r"\W+", "_", h).strip("_")


ALIASES = {"content_type": "type", "media_url": "media", "media_urls": "media",
           "scheduled_id": "post_id", "live_link": "link"}


def map_headers(raw):
    """Header names -> field names, so other tracker layouts read the same way."""
    names = [norm_header(h) for h in raw]
    if "live_link" in names or "scheduled_id" in names:
        # Propzilla-style sheet: its first "Post ID" is a row number, not Instagram's ID
        names = ["row_no" if n == "post_id" else n for n in names]
    return [ALIASES.get(n, n) for n in names]


# ---------------------------------------------------------------- schedule sources

class CsvSource:
    def __init__(self, path):
        self.path = path
        with path.open(newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            self.header = list(reader.fieldnames or [])
            names = map_headers(self.header)
            self.rows = [dict(zip(names, (r.get(h, "") for h in self.header))) for r in reader]
        self.header += [c for c in FIELDS if c not in map_headers(self.header)]

    def save(self, idx, updates):
        self.rows[idx].update(updates)
        with self.path.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(self.header)
            for r in self.rows:
                w.writerow([r.get(n, "") for n in map_headers(self.header)])

    def line(self, idx):
        return idx + 2

    def col_names(self):
        return map_headers(self.header)


class SheetSource:
    def __init__(self, sheet_id, tab):
        import gspread
        from gspread.utils import rowcol_to_a1
        self._a1 = rowcol_to_a1
        creds = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip().lstrip("﻿")
        if not creds:
            sys.exit("GOOGLE_SERVICE_ACCOUNT_JSON is not set (add it as a GitHub secret)")
        gc = gspread.service_account_from_dict(json.loads(creds))
        book = gc.open_by_key(sheet_id)
        try:
            self.ws = book.worksheet(tab)
        except gspread.exceptions.WorksheetNotFound:
            if os.environ.get("SHEET_TAB"):
                raise
            self.ws = book.sheet1  # no "Schedule" tab: use the first one
            print(f"No '{tab}' tab, using the first tab '{self.ws.title}'")
        values = self.ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
        header = map_headers(values[0] if values else [])
        missing = [c for c in ["status", "date", "time", "type"] if c not in header]
        if missing:
            sys.exit(f"Sheet tab '{tab}' is missing columns: {', '.join(missing)}")
        self.col = {name: i + 1 for i, name in enumerate(header)}
        self.rows = [dict(zip(header, r + [""] * (len(header) - len(r)))) for r in values[1:]]

    def save(self, idx, updates):
        self.rows[idx].update(updates)
        row = idx + 2
        data = [{"range": self._a1(row, self.col[k]), "values": [[str(v)]]}
                for k, v in updates.items() if k in self.col]
        self.ws.batch_update(data, value_input_option="RAW")

    def line(self, idx):
        return idx + 2

    def col_names(self):
        return list(self.col)


def open_source():
    sheet_id = (os.environ.get("SHEET_ID") or "").strip()
    if sheet_id:
        tab = os.environ.get("SHEET_TAB") or "Schedule"
        print(f"Reading Google Sheet tab '{tab}'")
        return SheetSource(sheet_id, tab)
    print("Reading schedule.csv")
    return CsvSource(SCHEDULE_CSV)


# ---------------------------------------------------------------- helpers

def to_text(v):
    return "" if v is None else str(v).strip()


def parse_when(date_v, time_v):
    """Accepts Sheets serial numbers (unformatted values) or text like 20/12/2026 + 18:30."""
    if isinstance(date_v, (int, float)) and not isinstance(date_v, bool):
        day = SHEETS_EPOCH + timedelta(days=int(date_v))
        frac = float(date_v) % 1  # a date cell that also holds a time
        if isinstance(time_v, (int, float)) and not isinstance(time_v, bool):
            frac = float(time_v) % 1
        elif to_text(time_v):
            t = parse_time_text(to_text(time_v))
            frac = (t.hour * 3600 + t.minute * 60) / 86400
        return (day + timedelta(seconds=round(frac * 86400))).replace(tzinfo=TZ)

    date_s = to_text(date_v)
    if isinstance(time_v, (int, float)) and not isinstance(time_v, bool):
        secs = round((float(time_v) % 1) * 86400)
        time_s = f"{secs // 3600:02d}:{secs % 3600 // 60:02d}"
    else:
        time_s = to_text(time_v)
    for df in DATE_FORMATS:
        try:
            day = datetime.strptime(date_s, df)
        except ValueError:
            continue
        t = parse_time_text(time_s)
        return day.replace(hour=t.hour, minute=t.minute, tzinfo=TZ)
    raise ValueError(f"can't read date '{date_s}' (use 20/12/2026)")


def parse_time_text(s):
    s = s.strip().upper()
    for tf in TIME_FORMATS:
        try:
            return datetime.strptime(s, tf)
        except ValueError:
            pass
    raise ValueError(f"can't read time '{s}' (use 18:30 or 6:30 PM)")


def media_base():
    base = (os.environ.get("MEDIA_BASE_URL") or "").strip()
    if base:
        return base.rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if repo:
        branch = os.environ.get("GITHUB_REF_NAME") or "main"
        return f"https://raw.githubusercontent.com/{repo}/{branch}/media"
    return "https://example.invalid/media" if DRY_RUN else ""


DRIVE_ID = re.compile(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:.*&)?id=)([\w-]+)")
DRIVE_FOLDER = re.compile(r"drive\.google\.com/drive/(?:u/\d+/)?folders/([\w-]+)")
FOLDER_MIME = "application/vnd.google-apps.folder"


def drive_url(file_id):
    return f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"


class DriveFolder:
    """Index of the media folder on Google Drive (DRIVE_FOLDER_ID), so the sheet can say
    just 'photo.jpg', '12-11-2026/photo.jpg', or '12-11-2026' (= every file in that folder)."""

    def __init__(self, root_id):
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2.service_account import Credentials
        raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip().lstrip("﻿")
        if not raw:
            raise ValueError("Drive media needs GOOGLE_SERVICE_ACCOUNT_JSON")
        info = json.loads(raw)
        creds = Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/drive.readonly"])
        self.http = AuthorizedSession(creds)
        self.email = info.get("client_email")
        self.files = {}    # "name" and "folder/name" (lower case) -> [file, ...]
        self.folders = {}  # folder name / path (lower case) -> folder id
        if root_id:
            self._walk(root_id, "")

    def children(self, folder_id):
        out, token = [], None
        while True:
            r = self.http.get("https://www.googleapis.com/drive/v3/files", params={
                "q": f"'{folder_id}' in parents and trashed = false",
                "fields": "nextPageToken, files(id, name, mimeType)", "pageSize": 1000,
                "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
                "pageToken": token}, timeout=60)
            if r.status_code >= 400:
                raise RuntimeError(f"Google Drive error {r.status_code}: {r.text[:200]}")
            body = r.json()
            out += body.get("files", [])
            token = body.get("nextPageToken")
            if not token:
                return out

    def _walk(self, folder_id, path):
        for f in self.children(folder_id):
            key = f"{path}/{f['name']}" if path else f["name"]
            if f["mimeType"] == FOLDER_MIME:
                self.folders.setdefault(f["name"].strip().lower(), f["id"])
                self.folders[key.strip().lower()] = f["id"]
                self._walk(f["id"], key)
            else:
                for k in {f["name"].strip().lower(), key.strip().lower()}:
                    self.files.setdefault(k, []).append(f)

    def media_in(self, folder_id):
        files = sorted((f for f in self.children(folder_id)  # only media: caption/notes files are ignored
                        if f["mimeType"].startswith(("image/", "video/"))),
                       key=lambda f: f["name"].lower())
        if not files:
            raise ValueError("that Drive folder has no files in it "
                             f"(or it is not shared with {self.email})")
        return [self.url(f) for f in files]

    def url(self, f):
        u = drive_url(f["id"])
        _kind_cache[u] = f["mimeType"].startswith("video/")
        return u

    def find(self, name):
        key = name.strip().strip("/").lower()
        hits = self.files.get(key, [])
        if len(hits) == 1:
            return [self.url(hits[0])]
        if len(hits) > 1:
            raise ValueError(f"{len(hits)} files are called '{name}' in the Drive folder - "
                             "write it as foldername/filename")
        if key in self.folders:
            return self.media_in(self.folders[key])
        raise ValueError(f"'{name}' not found in the Drive media folder "
                         f"(is the folder shared with {self.email}?)")


_drive = None


def drive_folder():
    global _drive
    root = (os.environ.get("DRIVE_FOLDER_ID") or "").strip()
    if not root:
        return None
    if _drive is None:
        _drive = DriveFolder(DRIVE_FOLDER.search(root).group(1) if "/" in root else root)
    return _drive


def resolve(item, base):
    """One cell entry -> list of public media URLs (a folder gives several)."""
    item = item.strip()
    m = DRIVE_ID.search(item)
    if m:  # direct-download form of a Google Drive share link
        return [drive_url(m.group(1))]
    m = DRIVE_FOLDER.search(item)
    if m:  # a whole Drive folder: every file in it, in name order
        return (drive_folder() or DriveFolder(None)).media_in(m.group(1))
    if item.lower().startswith(("http://", "https://")):
        return [item]
    if (MEDIA_DIR / item).is_file():
        if not base:
            raise ValueError("no public link for media (set MEDIA_BASE_URL or run on GitHub)")
        return [f"{base}/{quote(item)}"]
    if drive_folder():
        return drive_folder().find(item)
    raise ValueError(f"file not found in the GitHub media folder: {item}")


_kind_cache = {}


def is_video(url):
    if url in _kind_cache:  # already known, e.g. from the Drive folder listing
        return _kind_cache[url]
    path = url.lower().split("?")[0]
    if path.endswith(VIDEO_EXT):
        return True
    if path.endswith(IMAGE_EXT) or DRY_RUN:
        return False
    if url not in _kind_cache:  # links without an extension, e.g. Google Drive
        try:
            r = requests.get(url, stream=True, timeout=30, allow_redirects=True)
            ctype = r.headers.get("Content-Type", "")
            r.close()
        except requests.RequestException as e:
            raise RuntimeError(f"couldn't open media link {url}: {e}")
        if ctype.startswith("text/html"):
            raise RuntimeError("media link opens a web page, not a file. "
                               "Share the Drive file as 'Anyone with the link'.")
        _kind_cache[url] = ctype.startswith("video/")
    return _kind_cache[url]


def api(method, path, **params):
    params = {k: v for k, v in params.items() if v not in (None, "")}
    params["access_token"] = TOKEN
    kw = {"params": params} if method == "GET" else {"data": params}
    r = requests.request(method, f"{API}/{path}", timeout=60, **kw)
    try:
        body = r.json()
    except ValueError:
        body = {"raw": r.text[:300]}
    if r.status_code >= 400 or "error" in body:
        err = body.get("error") or {}
        msg = err.get("error_user_msg") or err.get("message") or str(body)[:300]
        detail = ", ".join(f"{k} {err[k]}" for k in ("type", "code", "error_subcode", "fbtrace_id")
                           if err.get(k) not in (None, ""))
        raise RuntimeError(f"Instagram API error {r.status_code}: {msg}" + (f" ({detail})" if detail else ""))
    return body


def wait_ready(container_id, timeout=900):
    """Videos take a while to process; wait until Instagram says FINISHED."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = api("GET", container_id, fields="status_code,status")
        code = info.get("status_code")
        if code == "FINISHED":
            return
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram couldn't process the media: {info.get('status', code)}")
        time.sleep(10)
    raise RuntimeError("timed out waiting for Instagram to process the media")


def make_container(uid, url, kind, caption=None, carousel_item=False):
    p = {"caption": caption}
    if kind == "reel":
        p.update(media_type="REELS", video_url=url, share_to_feed="true")
    elif kind == "story":
        p["media_type"] = "STORIES"
        p["video_url" if is_video(url) else "image_url"] = url
    elif is_video(url):  # video inside a carousel
        p.update(media_type="VIDEO", video_url=url)
    else:
        p["image_url"] = url
    if carousel_item:
        p["is_carousel_item"] = "true"
    return api("POST", f"{uid}/media", **p)["id"]


def is_ready(row):
    st = to_text(row.get("status")).lower()
    return st == READY_STATUS if READY_STATUS else not st


def row_media(row):
    media = to_text(row.get("media"))
    no = to_text(row.get("row_no"))
    if not media and no and drive_folder():  # Propzilla: the "<no> - ..." Drive subfolder
        if no.endswith(".0"):
            no = no[:-2]
        hits = [k for k in drive_folder().folders if "/" not in k and k.startswith(f"{no} - ")]
        if len(hits) == 1:
            return hits[0]
        raise ValueError(f"no single Drive folder starting with '{no} - ' (found {len(hits)})")
    return media


def check_row(row, base):
    kind = to_text(row.get("type")).lower()
    if kind not in TYPES:
        raise ValueError(f"Type must be one of {', '.join(TYPES)} (got '{to_text(row.get('type'))}')")
    urls = [u for m in row_media(row).split("|") if m.strip() for u in resolve(m, base)]
    if kind == "image" and len(urls) > 1:
        kind = "carousel"  # a post folder with several images
    if kind == "carousel":
        if not 2 <= len(urls) <= 10:
            raise ValueError("carousel needs 2-10 media files separated by |")
    elif len(urls) != 1:
        raise ValueError(f"{kind} needs exactly one media file")
    if kind == "image" and is_video(urls[0]):
        raise ValueError("this is a video - use type 'reel'")
    if kind == "reel" and not DRY_RUN and not is_video(urls[0]):
        raise ValueError("reel needs a video (.mp4 or .mov)")
    caption = "\n\n".join(x for x in (to_text(row.get("caption")),
                                      to_text(row.get("hashtags"))) if x)
    if not caption and kind != "story":
        raise ValueError("caption is empty")
    if len(caption) > 2200:
        raise ValueError(f"caption is {len(caption)} characters (Instagram max is 2200)")
    return kind, urls, caption


def publish(uid, row, base):
    kind, urls, caption = check_row(row, base)
    if kind == "carousel":
        children = [make_container(uid, u, kind, carousel_item=True) for u in urls]
        for c in children:
            wait_ready(c)
        cid = api("POST", f"{uid}/media", media_type="CAROUSEL",
                  children=",".join(children), caption=caption)["id"]
    else:
        cid = make_container(uid, urls[0], kind, caption=None if kind == "story" else caption)
    wait_ready(cid)
    return api("POST", f"{uid}/media_publish", creation_id=cid)["id"]


def ig_by_username():
    """Find @IG_USERNAME: through a Page token's own Page, or a user token's Pages."""
    me = api("GET", "me", fields="name,instagram_business_account{id,username}")
    pages = [me] if "instagram_business_account" in me else []
    if not pages:
        try:
            pages = api("GET", "me/accounts", fields="name,instagram_business_account{id,username}",
                        limit=100).get("data", [])
        except Exception:
            pages = [me]  # a Page token without a linked Instagram account
    for pg in pages:
        ig = pg.get("instagram_business_account") or {}
        if (ig.get("username") or "").lower() == IG_USERNAME:
            print(f"Posting as @{ig['username']} (via Page '{pg.get('name')}')")
            return ig["id"]
    found = [pg["instagram_business_account"]["username"] for pg in pages
             if pg.get("instagram_business_account")]
    raise RuntimeError(f"@{IG_USERNAME} isn't reachable with this token, it belongs to "
                       f"'{me.get('name')}' (can reach: {', '.join('@' + f for f in found) or 'none'}). "
                       "Add a token for the right Facebook Page.")


def find_ig_user():
    """Return the Instagram account ID to publish to."""
    if "instagram.com" in API_HOST:
        me = api("GET", "me", fields="user_id,username")
        print(f"Posting as @{me.get('username')}")
        return me.get("user_id") or me["id"]
    if IG_USERNAME:
        return ig_by_username()
    if IG_USER_ID:
        info = api("GET", IG_USER_ID, fields="username")
        print(f"Posting as @{info.get('username')}")
        return IG_USER_ID
    # Page access token: 'me' is the Facebook Page linked to the Instagram account
    me = api("GET", "me", fields="name,instagram_business_account{id,username}")
    ig = me.get("instagram_business_account")
    if not ig:
        sys.exit(f"'{me.get('name')}' has no linked Instagram account. Use the Page access token "
                 "of the Facebook Page connected to @teamit_marketing, or set IG_USER_ID.")
    print(f"Posting as @{ig.get('username')} (via Page '{me.get('name')}')")
    return ig["id"]


# ---------------------------------------------------------------- facebook

_fb = {}


def fb_page():
    """(page id, can post?) for the Page this token belongs to."""
    if "page" not in _fb:
        me = api("GET", "me", fields="id,name")
        scopes = []
        try:
            scopes = api("GET", "debug_token", input_token=TOKEN).get("data", {}).get("scopes", [])
        except Exception:
            pass
        _fb.update(page=me["id"], name=me.get("name"), can="pages_manage_posts" in scopes)
    return _fb["page"], _fb["can"]


def fb_caption(row):
    tags = to_text(row.get("hashtags")).split("\n\n")[0]  # hashtags only, not the SEO keyword line
    return "\n\n".join(x for x in (to_text(row.get("caption")), tags) if x)


def publish_facebook(row, kind, urls):
    """Post the same media to the brand's Facebook Page; returns the post's link."""
    page, can = fb_page()
    if not can:
        raise RuntimeError("this brand's key can't post to Facebook yet (needs pages_manage_posts)")
    msg = fb_caption(row)
    videos = [u for u in urls if is_video(u)]
    if kind in ("reel", "story") or (videos and len(urls) == 1):
        vid = api("POST", f"{page}/videos", file_url=urls[0], description=msg)["id"]
        return f"https://www.facebook.com/{page}/videos/{vid}"
    photos = [u for u in urls if not is_video(u)]
    if len(photos) == 1:
        r = api("POST", f"{page}/photos", url=photos[0], message=msg)
        return f"https://www.facebook.com/{r.get('post_id') or r['id']}"
    ids = [api("POST", f"{page}/photos", url=u, published="false")["id"] for u in photos[:10]]
    r = api("POST", f"{page}/feed", message=msg,
            attached_media=json.dumps([{"media_fbid": i} for i in ids]))
    return f"https://www.facebook.com/{r['id']}"


# ---------------------------------------------------------------- main

def check_connection():
    """Manual runs: say plainly whether Meta accepts our token, and why not."""
    checks = [("Facebook token", "me", "id,name")]
    if not IG_USERNAME:
        checks.append(("Instagram account", IG_USER_ID or "me", "username"))
    for label, path, fields in checks:
        try:
            info = api("GET", path, fields=fields)
            print(f"connection check, {label}: OK ({info.get('username') or info.get('name') or info.get('id')})")
        except Exception as e:
            print(f"connection check, {label}: FAILED - {e}")
    try:  # when does this token stop working?
        d = api("GET", "debug_token", input_token=TOKEN).get("data", {})
        exp = d.get("expires_at") or 0
        data_exp = d.get("data_access_expires_at") or 0
        when = "never expires" if not exp else \
            f"expires {datetime.fromtimestamp(exp, TZ):%d-%b-%Y %H:%M}"
        print(f"connection check, token: {when}" + (
            f" (data access renews by {datetime.fromtimestamp(data_exp, TZ):%d-%b-%Y})" if data_exp else ""))
    except Exception as e:
        print(f"connection check, token expiry: couldn't tell - {e}")
    if FACEBOOK:
        try:
            page, can = fb_page()
            print(f"connection check, Facebook Page posting: " + (
                f"OK ({_fb.get('name')})" if can else
                f"NOT YET - '{_fb.get('name')}' key lacks pages_manage_posts, so only Instagram gets posts"))
        except Exception as e:
            print(f"connection check, Facebook Page posting: FAILED - {e}")
    if IG_USERNAME:
        try:
            print(f"connection check, Instagram account: OK ({ig_by_username()})")
        except Exception as e:
            print(f"connection check, Instagram account: FAILED - {e}")


def main():
    try:
        src = open_source()
    except Exception as e:
        print(f"{BRAND + ': ' if BRAND else ''}can't open the schedule sheet - {e!r}")
        if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and TOKEN:
            check_connection()
        sys.exit(1)
    now = datetime.now(TZ)
    base = media_base()
    failed = False
    due = []

    def record(idx, **updates):
        cols = src.col_names()
        if "error" in updates and "error" not in cols:  # Propzilla: errors go in Notes
            err = updates.pop("error")
            if "notes" in cols:
                note = to_text(src.rows[idx].get("notes")).split("Error:")[0].rstrip(" |")
                updates["notes"] = f"{note} | Error: {err}".lstrip(" |") if err else note
        if DRY_RUN:
            print(f"  (dry run, not saved: {updates})")
        else:
            src.save(idx, updates)

    for idx, row in enumerate(src.rows):
        if not is_ready(row) or not to_text(row.get("date")):
            continue
        n = src.line(idx)
        try:
            when = parse_when(row.get("date"), row.get("time"))
        except ValueError as e:
            print(f"row {n}: {e}")
            record(idx, status="failed", error=str(e)); failed = True
            continue
        if when > now:
            continue
        if now - when > timedelta(hours=MAX_LATE_HOURS):
            print(f"row {n}: skipped, more than {MAX_LATE_HOURS:g}h late ({when:%d-%b-%Y %H:%M})")
            record(idx, status="skipped", error=f"more than {MAX_LATE_HOURS:g} hours overdue")
            continue
        due.append(idx)

    print(f"{BRAND + ': ' if BRAND else ''}{now:%d-%b-%Y %H:%M %Z}: {len(due)} post(s) due")
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and drive_folder():
        d = drive_folder()  # manual runs: show what the robot can see in the Drive folder
        names = sorted({f["name"] for fs in d.files.values() for f in fs})
        print(f"Drive media folder: {len(d.folders)} folder(s), {len(names)} file(s): "
              f"{', '.join(names[:20])}")
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        for idx, row in enumerate(src.rows):  # manual runs: check upcoming rows, post nothing
            st = to_text(row.get("status")).lower()
            ready = is_ready(row) or (os.environ.get("CHECK_ALL_ROWS") == "1" and st not in DONE)
            if not ready or not to_text(row.get("date")) or idx in due:
                continue
            try:
                when = parse_when(row.get("date"), row.get("time"))
                if when <= now:
                    continue
                kind, urls, caption = check_row(row, base)
                print(f"upcoming row {src.line(idx)} at {when:%d-%b-%Y %H:%M}: OK, {kind}, "
                      f"{len(urls)} media file(s), caption {len(caption)} chars")
            except Exception as e:
                print(f"upcoming row {src.line(idx)}: PROBLEM: {e}")
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and TOKEN and not due:
        check_connection()  # manual runs: test the Meta connection even with nothing due
    if not due:
        sys.exit(1 if failed else 0)

    uid = None
    if not DRY_RUN:
        if not TOKEN:
            sys.exit("IG_ACCESS_TOKEN is not set (add it as a GitHub secret)")
        try:
            uid = find_ig_user()
        except Exception as e:  # show the reason on every due row, keep them live for the next try
            print(f"Instagram connection FAILED - {e}")
            for idx in due:
                record(idx, error=f"not posted yet, will retry: {e}")
            sys.exit(1)

    for idx in due:
        row = src.rows[idx]
        label = f"row {src.line(idx)} ({to_text(row.get('type'))})"
        try:
            if DRY_RUN:
                kind, urls, caption = check_row(row, base)
                print(f"{label}: OK, would post {kind}: {urls} | caption {len(caption)} chars")
                continue
            post_id = publish(uid, row, base)
            try:
                link = api("GET", post_id, fields="permalink").get("permalink", "")
            except Exception:
                link = ""
            record(idx, status=POSTED_STATUS, posted_at=datetime.now(TZ).strftime("%d-%b-%Y %H:%M"),
                   post_id=post_id, link=link, error="")
            print(f"{label}: posted, id {post_id}")
            if FACEBOOK:  # Instagram is done either way; a Facebook problem is only noted
                try:
                    kind, urls, _ = check_row(row, base)
                    fb = publish_facebook(row, kind, urls)
                    record(idx, facebook_link=fb)
                    print(f"{label}: also posted to Facebook: {fb}")
                except Exception as e:
                    print(f"{label}: Facebook FAILED - {e}")
                    record(idx, error=f"Instagram posted; Facebook not posted: {str(e)[:250]}")
        except Exception as e:  # keep going with the other rows
            print(f"{label}: FAILED - {e}")
            record(idx, status="failed", error=str(e)[:300]); failed = True

    sys.exit(1 if failed else 0)  # a red run on GitHub sends you an email


if __name__ == "__main__":
    main()
