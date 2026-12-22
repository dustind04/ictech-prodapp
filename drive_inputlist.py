"""Weekly Input List from a shared Google Drive folder.

Dave saves each week's Input List into one Drive folder shared as
"anyone with the link". No Google login or API key: the folder's public
embedded view lists the files and the public download link fetches one.

A file is matched to a Planning Center plan by the date in its name:
  26.12.26_InputList.xlsx    (day.month.year — the convention going forward;
                              month.day and year.month.day also tried)
  Dec 27th Input List.xlsx   (month name + day)
  2026 Xmas Input List.xlsx  (Christmas → Dec 24/25)
Undated files ("Input List.xlsx", the template) never match.
"""
from __future__ import annotations

import html
import re
import urllib.request
from datetime import date, timedelta

LIST_URL = "https://drive.google.com/embeddedfolderview?id={}"
DOWNLOAD_URL = "https://drive.google.com/uc?export=download&id={}"
TIMEOUT = 20

MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}


class DriveError(Exception):
    pass


def folder_id(raw: str | None) -> str | None:
    """Accept a folder link or a bare id."""
    if not raw:
        return None
    raw = raw.strip()
    m = re.search(r"/folders/([\w-]{10,})", raw) or re.fullmatch(r"([\w-]{10,})", raw)
    return m.group(1) if m else None


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "ictech-prodapp"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.read()
    except Exception as exc:  # network, 404, etc.
        raise DriveError(f"Google Drive: {exc}") from exc


def list_folder(fid: str) -> list[dict]:
    """[{id, title}] for the files directly in the folder."""
    page = _get(LIST_URL.format(fid)).decode("utf-8", "replace")
    files = []
    for m in re.finditer(r'href="https://drive\.google\.com/file/d/([\w-]+)[^"]*"[^>]*>.*?'
                         r'flip-entry-title">([^<]+)<', page, re.S):
        files.append({"id": m.group(1), "title": html.unescape(m.group(2)).strip()})
    if not files and "flip-entry" not in page:
        raise DriveError("Google Drive: couldn't read the folder — is it shared "
                         "'Anyone with the link'?")
    return files


def download(file_id: str) -> bytes:
    data = _get(DOWNLOAD_URL.format(file_id))
    if not data.startswith(b"PK"):
        raise DriveError("Google Drive: download wasn't an .xlsx (sharing off?)")
    return data


def _valid(y, m, d):
    try:
        return date(y, m, d)
    except ValueError:
        return None


def candidate_dates(title: str, today: date) -> list[date]:
    """Every date the file name could mean (near today)."""
    t = title.lower()
    out = []
    years = (today.year - 1, today.year, today.year + 1)
    # 26.12.26 / 26-12-2026 / 12_27_26
    for a, b, c in re.findall(r"(?<!\d)(\d{1,4})[._-](\d{1,2})[._-](\d{2,4})(?!\d)", t):
        a, b, c = int(a), int(b), int(c)
        y4 = lambda v: v + 2000 if v < 100 else v
        for y, m, d in ((y4(c), b, a), (y4(c), a, b), (y4(a), b, c)):
            dt = _valid(y, m, d)
            if dt:
                out.append(dt)
    # "Dec 27th", "December 27"
    for mon, d in re.findall(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*(\d{1,2})(?:st|nd|rd|th)?\b", t):
        for y in years:
            dt = _valid(y, MONTHS[mon], int(d))
            if dt:
                out.append(dt)
    if re.search(r"xmas|christmas", t):
        yr = re.search(r"\b(20\d\d)\b", t)
        for y in ([int(yr.group(1))] if yr else years):
            out += [date(y, 12, 24), date(y, 12, 25)]
    return [d for d in out if abs((d - today).days) <= 400]


def match_file(files: list[dict], service_days: list[date], today: date) -> dict | None:
    """The Input List for a plan whose services fall on `service_days`:
    a file dated on a service day or up to 3 days before it (a list
    named for the Saturday prep still counts). Closest wins."""
    best = None
    for f in files:
        if not re.search(r"input", f["title"], re.I) or not f["title"].lower().endswith(".xlsx"):
            continue
        for d in candidate_dates(f["title"], today):
            for sd in service_days:
                gap = (sd - d).days
                if 0 <= gap <= 3 and (best is None or gap < best[0]):
                    best = (gap, f)
    return best[1] if best else None
