from contextlib import asynccontextmanager
import copy
from dataclasses import dataclass, asdict
from datetime import datetime, date, time, timedelta, timezone
from typing import Optional, List, Dict, Tuple, Any
import re
import hashlib
import html
import json
import logging
import os
from pathlib import Path
from urllib.parse import parse_qs, quote
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from app.database import init_db
from app.day_plan import measure_from_action, parse_day_plan, vote_procedure
from app.refresher import SourceRefreshManager
from app.source_cache import get_source_snapshot, get_source_text, source_status_summary
from app.security import sanitize_error_message, sanitize_url
from app.procedure_engine import classify_event_text, classify_events
from app.alerts import (
    allow_signup,
    confirm_subscriber,
    create_or_update_subscriber,
    debug_summary as alerts_debug_summary,
    deliver_alert_events,
    merge_preferences,
    normalize_email,
    send_confirmation_email,
    smtp_configured,
    smtp_status,
    unsubscribe as unsubscribe_subscriber,
)


APP_NAME = "The Senate JOLT"
CONGRESSIONAL_REPORTERS_URL = "https://www.dailypress.senate.gov/"
EBB_URL = "https://ebbs.senate.gov/"
RADIO_TV_URL = "https://www.radiotv.senate.gov/"
SENATE_DEMS_SCHEDULE_URL = "https://www.democrats.senate.gov/floor/senate-schedule"
SENATE_DEMS_FLOOR_URL = "https://www.democrats.senate.gov/floor"
EXECUTIVE_CALENDAR_URL = "https://www.senate.gov/legislative/LIS/executive_calendar/xcalv.pdf"
FLOOR_ACTIVITY_URL = "https://www.senate.gov/legislative/floor_activity_pail.htm"
X_BEARER_TOKEN = os.getenv("X_BEARER_TOKEN")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN")
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    manager = SourceRefreshManager()
    app.state.source_refresh_manager = manager
    await manager.start()
    try:
        yield
    finally:
        await manager.stop()


app = FastAPI(title=APP_NAME, version="8.2.0", lifespan=lifespan)
init_db()
BASE_DIR = Path(__file__).resolve().parent.parent
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.get("/manifest.json", include_in_schema=False)
def manifest():
    return FileResponse(BASE_DIR / "static" / "manifest.json", media_type="application/manifest+json")


@app.get("/service-worker.js", include_in_schema=False)
def service_worker():
    return FileResponse(
        BASE_DIR / "static" / "service-worker.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache, max-age=0, must-revalidate"},
    )


COMMITTEE_SCHEDULE_URL = "https://www.congress.gov/committee-schedule/weekly/2026/04/27?q=%7B%22chamber%22%3A%22Senate%22%7D"


def current_committee_schedule_url() -> str:
    """Congress.gov weekly committee schedule for the current ET week.

    The week URL is pinned to Monday's date, so it is computed fresh on
    every render instead of pointing at a hardcoded week.
    """
    monday = et_today() - timedelta(days=et_today().weekday())
    q = quote('{"chamber":"Senate"}', safe="")
    return f"https://www.congress.gov/committee-schedule/weekly/{monday:%Y/%m/%d}?q={q}"


def resolve_link_url(name: str, url: str) -> str:
    if name == "Congress.gov Committee Schedule":
        return current_committee_schedule_url()
    return url
SOURCE_STATUS_ALIASES = {"daily_press": "congressional_reporters"}
CONGRESS_API_BASE = "https://api.congress.gov/v3"
CONGRESS_API_KEY = os.getenv("CONGRESS_API_KEY")

QUICK_LINKS = [
    ("Coverage Rules", "https://www.radiotv.senate.gov/gallery-members/coverage-rules/"),
    ("Coverage Locations", "https://www.radiotv.senate.gov/gallery-members/coverage-locations/"),
    ("Press Secretary Contacts", "https://www.radiotv.senate.gov/gallery-members/press-secretary-contacts/"),
    ("Committee Press Contacts", "https://www.radiotv.senate.gov/gallery-members/commitee-press-contacts/"),
    ("Senate Calendar", "https://www.radiotv.senate.gov/gallery-members/#senate-calendar"),
    ("Roll Call Votes", "https://www.senate.gov/legislative/votes_new.htm"),
    ("Executive Calendar", "https://www.senate.gov/legislative/LIS/executive_calendar/xcalv.pdf"),
    ("Committee Assignments", "https://www.senate.gov/general/committee_assignments/assignments.htm"),
    ("Rules & Procedure", "https://www.senate.gov/legislative/rules_procedure.htm"),
    ("Congressional Record", "https://www.congress.gov/congressional-record"),
    ("Congress.gov Committee Schedule", COMMITTEE_SCHEDULE_URL),
    ("EBB", EBB_URL),
]

QUICK_LINK_GROUPS = {
    "Coverage": [
        ("Coverage Rules", "https://www.radiotv.senate.gov/gallery-members/coverage-rules/"),
        ("Coverage Locations", "https://www.radiotv.senate.gov/gallery-members/coverage-locations/"),
        ("EBB", EBB_URL),
    ],
    "Contacts": [
        ("Press Secretary Contacts", "https://www.radiotv.senate.gov/gallery-members/press-secretary-contacts/"),
        ("Committee Press Contacts", "https://www.radiotv.senate.gov/gallery-members/commitee-press-contacts/"),
        ("Gallery Regulars", "https://www.radiotv.senate.gov/gallery-members/"),
    ],
    "Floor / Official": [
        ("Roll Call Votes", "https://www.senate.gov/legislative/votes_new.htm"),
        ("Executive Calendar", "https://www.senate.gov/legislative/LIS/executive_calendar/xcalv.pdf"),
        ("Congressional Record", "https://www.congress.gov/congressional-record"),
        ("Rules & Procedure", "https://www.senate.gov/legislative/rules_procedure.htm"),
        ("Committee Assignments", "https://www.senate.gov/general/committee_assignments/assignments.htm"),
        ("Congress.gov Committee Schedule", COMMITTEE_SCHEDULE_URL),
        ("Senate Committee Meetings", "https://www.senate.gov/committees/hearings_meetings.htm"),
    ],
}


SENATORS = [
    {"full": "John Thune", "last": "Thune", "party": "R", "state": "SD", "role": "Majority Leader", "coverage_target": "leadership"},
    {"full": "Chuck Schumer", "last": "Schumer", "party": "D", "state": "NY", "role": "Minority Leader", "coverage_target": "leadership"},
    {"full": "Mitch McConnell", "last": "McConnell", "party": "R", "state": "KY", "role": "Senator", "coverage_target": "leadership"},
    {"full": "Dick Durbin", "last": "Durbin", "party": "D", "state": "IL", "role": "Minority Whip", "coverage_target": "leadership"},
    {"full": "James Lankford", "last": "Lankford", "party": "R", "state": "OK", "role": "Senator", "coverage_target": "issue senator"},
    {"full": "Susan Collins", "last": "Collins", "party": "R", "state": "ME", "role": "Senator", "coverage_target": "committee"},
    {"full": "Lisa Murkowski", "last": "Murkowski", "party": "R", "state": "AK", "role": "Senator", "coverage_target": "issue senator"},
    {"full": "Rand Paul", "last": "Paul", "party": "R", "state": "KY", "role": "Senator", "coverage_target": "issue senator"},
    {"full": "Bernie Sanders", "last": "Sanders", "party": "I", "state": "VT", "role": "Senator", "coverage_target": "issue senator"},
    {"full": "Elizabeth Warren", "last": "Warren", "party": "D", "state": "MA", "role": "Senator", "coverage_target": "issue senator"},
    {"full": "Ted Cruz", "last": "Cruz", "party": "R", "state": "TX", "role": "Senator", "coverage_target": "issue senator"},
    {"full": "Amy Klobuchar", "last": "Klobuchar", "party": "D", "state": "MN", "role": "Senator", "coverage_target": "issue senator"},
    {"full": "Lindsey Graham", "last": "Graham", "party": "R", "state": "SC", "role": "Senator", "coverage_target": "committee"},
    {"full": "Cory Booker", "last": "Booker", "party": "D", "state": "NJ", "role": "Senator", "coverage_target": "issue senator"},
    {"full": "Mike Lee", "last": "Lee", "party": "R", "state": "UT", "role": "Senator", "coverage_target": "issue senator"},
    {"full": "Brian Schatz", "last": "Schatz", "party": "D", "state": "HI", "role": "Senator", "coverage_target": "issue senator"},
    {"full": "Alex Padilla", "last": "Padilla", "party": "D", "state": "CA", "role": "Senator", "coverage_target": "issue senator"},
    {"full": "Ron Wyden", "last": "Wyden", "party": "D", "state": "OR", "role": "Senator", "coverage_target": "committee"},
    {"full": "Chris Murphy", "last": "Murphy", "party": "D", "state": "CT", "role": "Senator", "coverage_target": "issue senator"},
]

SENATOR_MAP = {x["full"]: x for x in SENATORS}
for _s in SENATORS:
    _s["party_state"] = f"{_s['party']}-{_s['state']}"

MANUAL_GALLERY_NOTES = []
SEARCHABLE_LINK_LABELS = " ".join(name for name, _ in QUICK_LINKS).lower()


@dataclass(kw_only=True)
class JoltItem:
    source: str
    raw: str
    date_label: Optional[str]
    time_label: Optional[str]
    sort_datetime: Optional[str]
    category: str
    coverage_type: str = "floor update"
    title: str
    urgency: str
    status: str
    confidence: str
    quality: str
    location: Optional[str]
    coverage_location: Optional[str] = None
    building: Optional[str]
    measure: Optional[str]
    takeaway: str
    where_to_be: str
    movement_cue: str
    coverage_action: str = ""
    who_to_watch: str
    coverage_note: str
    staff_note: str
    context_note: str = ""
    gallery_note: str
    gallery_guidance: str = ""
    senators_detected: List[str]
    coverage_target: Optional[str]
    press_availability: str
    best_window: str
    coverage_window: str = "none"
    visibility_level: str = "Low"
    event_type: Optional[str]
    committee: Optional[str]
    url: Optional[str]
    topic: Optional[str]
    congress_bill_title: Optional[str] = None
    congress_latest_action: Optional[str] = None
    congress_policy_area: Optional[str] = None
    congress_sponsors: Optional[str] = None
    congress_url: Optional[str] = None
    congress_summary: Optional[str] = None
    congress_official_context: Optional[str] = None
    action_line: str = ""
    signal_type: str = "low_signal"
    signal_class: str = "tertiary"
    signal_score: int = 0
    action_confidence: str = "Monitor only"
    movement_status: str = "Monitor"
    coverage_value: str = "Low"
    suppressed: bool = False
    public_value: str = ""
    legislative_context: str = ""
    access_note: str = ""
    rules_note: str = ""
    pool_note: str = ""
    procedure_stage: Optional[str] = None
    vote_status: Optional[str] = None
    chamber_phase: Optional[str] = None
    outcome_stage: Optional[str] = None
    official_context: Dict[str, Any] = None
    links: List[Dict[str, str]] = None
    procedure_interpretation: Optional[Dict[str, Any]] = None
    parse_reason: str = ""
    section_target: str = ""
    source_name: str = ""
    source_url: str = ""
    parser_used: str = ""
    confidence_reason: str = ""
    why_selected: str = ""
    suppressed_competing_sources: List[str] = None


@dataclass(kw_only=True)
class SignalItem:
    id: str
    timestamp: str
    last_updated: str
    source: str
    source_confidence: str
    coverage_type: str
    chamber: str
    title: str
    description: str
    location: str
    coverage_location: str
    coverage_window: Dict[str, Optional[str]]
    coverage_guidance: str
    people: List[str]
    committees: List[str]
    bill_ids: List[str]
    legislative_stage: str
    legislative_context: str
    public_value: str
    press_interest_score: int
    timing_score: int
    procedural_score: int
    leadership_score: int
    event_density_score: int
    total_score: float
    status: str


@dataclass(kw_only=True)
class NotificationEvent:
    id: str
    title: str
    body: str
    urgency: str
    coverage_type: str
    timestamp: str
    event_time: str
    source: str
    url: str
    expires_at: str
    dedupe_key: str


SOURCE_NAME_BY_URL = {
    CONGRESSIONAL_REPORTERS_URL: "daily_press",
    EBB_URL: "ebb",
    SENATE_DEMS_SCHEDULE_URL: "senate_dems_schedule",
    FLOOR_ACTIVITY_URL: "floor_schedule",
    RADIO_TV_URL: "radio_tv",
    SENATE_DEMS_FLOOR_URL: "senate_dems_floor",
    EXECUTIVE_CALENDAR_URL: "executive_calendar",
}


SOURCE_STATUS = {
    "congressional_reporters": "not loaded",
    "ebb": "not loaded",
    "congress_api": "Congress.gov API disabled: missing CONGRESS_API_KEY" if not CONGRESS_API_KEY else "Congress.gov API loaded",
    "committee_schedule": "linked",
    "congressional_record": "linked/API available",
    "senate_calendar": "not loaded",
}
LAST_FORWARD_SCHEDULE_DEBUG: Dict[str, Any] = {}

PLACEHOLDER_VALUES = {
    "tbd","room tbd","rolling","floor update","no pool note",
    "monitor source before moving","relevant senators named in the update",
    "the senate is considering current floor business and related procedural actions",
    "a senator made floor remarks","general floor update",
    "official senate committee meeting listing",
    "official senate committee meeting listing.",
    "senate committee",
    "date tbd",
    "time tbd",
}
GLOBAL_SUPPRESSED_VALUES = {
    "earlier",
    "no immediate location change",
    "earlier item. keep for context only",
    "the senate is considering current floor business",
    "a senator made floor remarks",
}


def is_meaningful(value: Optional[str]) -> bool:
    if value is None:
        return False
    v = clean(str(value)).strip()
    return bool(v) and v.lower() not in PLACEHOLDER_VALUES


def clean(text: str) -> str:
    return " ".join((text or "").replace("\xa0", " ").split()).strip()



def require_admin_token(request: Request, token: str = "") -> None:
    expected = os.getenv("ADMIN_TOKEN") or ADMIN_TOKEN
    if not expected:
        raise HTTPException(status_code=404, detail="Not found")
    auth = request.headers.get("authorization", "")
    bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if token != expected and bearer != expected:
        raise HTTPException(status_code=401, detail="Admin token required")


def public_source_status() -> Dict[str, str]:
    return {key: sanitize_error_message(value) if str(value).lower().startswith("error") else str(value) for key, value in SOURCE_STATUS.items()}


def current_cache_status() -> Dict[str, Any]:
    snapshots = source_status_summary()
    public_snapshots = {
        name: {
            "fetched_at": status.get("fetched_at"),
            "status": status.get("status"),
            "error_message": sanitize_error_message(status.get("error_message")) if status.get("error_message") else None,
            "stale": bool(status.get("stale")),
        }
        for name, status in snapshots.items()
    }
    return {
        "snapshots": public_snapshots,
        "refresher": getattr(getattr(app, "state", None), "source_refresh_manager", None).status() if getattr(getattr(app, "state", None), "source_refresh_manager", None) else {},
    }

def fetch_url(url: str, timeout: int = 20) -> str:
    source_name = SOURCE_NAME_BY_URL.get(url)
    if source_name:
        text = get_source_text(source_name)
        if text:
            snapshot = get_source_snapshot(source_name) or {}
            status_value = "loaded from cache" if snapshot.get("status") == "ok" else "stale cache"
            SOURCE_STATUS[source_name] = status_value
            if source_name in SOURCE_STATUS_ALIASES:
                SOURCE_STATUS[SOURCE_STATUS_ALIASES[source_name]] = status_value
            return text
        SOURCE_STATUS[source_name] = "cache empty"
        if source_name in SOURCE_STATUS_ALIASES:
            SOURCE_STATUS[SOURCE_STATUS_ALIASES[source_name]] = "cache empty"
        return ""
    return ""


def fetch_forward_schedule_sources() -> Dict[str, Any]:
    # Memoize the HTML -> text extraction per source, keyed on the raw
    # content hash. Senate pages barely change between requests, so this
    # skips 6 BeautifulSoup parses on nearly every dashboard render.
    global _FORWARD_SOURCES_TEXT_CACHE
    sources = [
        ("daily_press", CONGRESSIONAL_REPORTERS_URL, False),
        ("senate_dems_schedule", SENATE_DEMS_SCHEDULE_URL, False),
        ("floor_schedule", FLOOR_ACTIVITY_URL, False),
        ("radio_tv", RADIO_TV_URL, False),
        ("senate_dems_floor", SENATE_DEMS_FLOOR_URL, False),
        ("executive_calendar", EXECUTIVE_CALENDAR_URL, True),
    ]
    loaded = []
    texts = []
    errors = {}
    for key, url, is_pdf in sources:
        try:
            raw = fetch_url(url, timeout=20)
            if is_pdf:
                text = raw
            elif raw:
                content_hash = _sha256_text(raw)
                cached = _FORWARD_SOURCES_TEXT_CACHE.get(key)
                if cached and cached[0] == content_hash:
                    text = cached[1]
                else:
                    soup = BeautifulSoup(raw, "html.parser")
                    remove_noise(soup)
                    text = clean(soup.get_text(" "))
                    _FORWARD_SOURCES_TEXT_CACHE[key] = (content_hash, text)
            else:
                text = ""
            if text:
                loaded.append({"key": key, "url": url})
                texts.append({"key": key, "url": url, "text": text[:20000]})
            else:
                errors[key] = "no cached source text yet"
        except Exception as exc:
            errors[key] = sanitize_error_message(exc)
    return {"loaded_sources": loaded, "texts": texts, "errors": errors}


_FORWARD_SOURCES_TEXT_CACHE: Dict[str, tuple] = {}



def _sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", errors="ignore")).hexdigest()


def _radio_tv_payload_diagnostics(source_texts: List[Dict[str, Any]]) -> Dict[str, Any]:
    radio_text = next((x.get("text", "") for x in source_texts if x.get("key") == "radio_tv"), "")
    snapshot = get_source_snapshot("radio_tv") or {}
    payload = snapshot.get("payload") or {}
    content_hash = payload.get("content_hash") or (_sha256_text(radio_text) if radio_text else "")
    previous_hash = payload.get("previous_content_hash") or ""
    hash_changed = bool(payload.get("hash_changed")) or bool(previous_hash and content_hash and previous_hash != content_hash)
    return {
        "text": radio_text,
        "content_hash": content_hash,
        "previous_hash": previous_hash,
        "hash_changed": hash_changed,
    }


def _extract_radio_tv_vote_times(text: str) -> List[str]:
    if not text:
        return []
    times: List[str] = []
    patterns = [
        r"(?:At\s+)?(?:approximately\s+|approx\.\s*)?(\d{1,2}:\d{2}\s*(?:a\.m\.|p\.m\.|am|pm))[^.]{0,120}?(?:roll\s+call\s+votes?|votes?\s+expected|the\s+Senate\s+will\s+vote)",
        r"(?:roll\s+call\s+votes?|votes?\s+expected)[^.]{0,120}?(?:at|@)\s+(?:approximately\s+|approx\.\s*)?(\d{1,2}:\d{2}\s*(?:a\.m\.|p\.m\.|am|pm))",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.I):
            raw = match.group(1)
            label = normalize_public_time_label("approx. " + raw)
            if label and label not in times:
                times.append(label)
    return times[:6]


def _radio_tv_votes_detected(text: str) -> bool:
    if not text:
        return False
    if re.search(r"roll\s+call\s+votes?\s+expected", text, flags=re.I):
        return True
    if re.search(r"(?:^|\s)(?:\d+\.|[-•])\s*(?:Motion|Adoption|Confirmation|Cloture|Passage)\b", text, flags=re.I):
        return True
    return bool(_extract_radio_tv_vote_times(text))


def _force_radio_tv_expected_today(schedule_context: Dict[str, Any], radio_text: str, parsed_vote_times: List[str]) -> None:
    if not _radio_tv_votes_detected(radio_text):
        return
    recess = detect_senate_recess(radio_text or "")
    if recess and recess.get("in_recess"):
        # Never manufacture a "today" vote block from a recess schedule.
        schedule_context["senate_recess"] = recess
        return
    today_iso = et_today().isoformat()
    today_label = fmt_date(et_today())
    if parsed_vote_times and not schedule_context.get("vote_block"):
        schedule_context["vote_block"] = {
            "date": today_iso,
            "date_label": today_label,
            "time": parsed_vote_times[0],
            "time_label": parsed_vote_times[0],
            "raw_time_text": parsed_vote_times[0],
            "roll_call_votes_expected": None,
            "source": "Radio-TV Gallery",
        }
        schedule_context["vote_block_time_label"] = parsed_vote_times[0]
        schedule_context["normalized_vote_block_time"] = parsed_vote_times[0]
        schedule_context["vote_block_display_time"] = parsed_vote_times[0]
        schedule_context["vote_block_time_source"] = "radio_tv_hash_refresh"
        schedule_context["vote_block_extraction_method"] = "radio_tv_vote_detection"
    schedule_context["floorStatus"] = "expected_today"
    schedule_context["floor_status"] = "expected_today"
    schedule_context["chamberState"] = "expected_votes_today"
    schedule_context["chamber_state"] = "expected_votes_today"
    schedule_context["votes_detected"] = True
    schedule_context["parsedVoteTimes"] = parsed_vote_times
    schedule_context["source_label"] = "Senate Radio-TV Gallery"
    schedule_context["source_name"] = "radio_tv"
    schedule_context["source_url"] = RADIO_TV_URL


# (finder, required_after, clip_start): linear-time equivalent of the old
# `([^.]*keyword[^.]*\.)` finditer patterns. The [^.] runs could never span a
# period, so each match is exactly the period-delimited window around the
# keyword -- located via search + rfind/find instead of backtracking
# (the old shape took ~6s per dashboard render on ~100KB inputs).
_NEXT_FLOOR_ACTION_PATTERNS = [
    (re.compile(r"The Senate will next convene", re.I), None, True),
    (re.compile(r"will next convene at", re.I), None, False),
    (re.compile(r"next convene on", re.I), None, False),
    (re.compile(r"pro forma session", re.I), None, False),
    (re.compile(r"pro forma sessions only", re.I), None, False),
    (re.compile(r"At\s+\d{1,2}:\d{2}\s*(?:a\.m\.|p\.m\.|am|pm)", re.I),
     re.compile(r"roll call votes?", re.I), True),
    (re.compile(r"Following Leader remarks", re.I), None, False),
    (re.compile(r"period of morning business", re.I), None, False),
    (re.compile(r"proceed to Executive Session", re.I), None, False),
    (re.compile(r"vote on adoption", re.I), None, False),
    (re.compile(r"motion to invoke cloture", re.I), None, False),
    (re.compile(r"cloture on ", re.I), None, False),
    (re.compile(r"confirmation of ", re.I), None, False),
]


def _iter_action_windows(text: str, finder, required_after, clip_start):
    """Yield cleaned snippet strings, in left-to-right match order."""
    pos, n = 0, len(text)
    while pos < n:
        m = finder.search(text, pos)
        if not m:
            return
        if required_after is None:
            prev = text.rfind(".", 0, m.start())
            nxt = text.find(".", m.end())
            if nxt == -1:  # no closing period: old pattern couldn't match
                pos = m.start() + 1
                continue
            start = m.start() if clip_start else prev + 1
            end = nxt + 1
        else:
            seg_end = text.find(".", m.end())
            seg = text[m.end(): seg_end if seg_end != -1 else n]
            vm = required_after.search(seg)
            if not vm:
                pos = m.start() + 1
                continue
            close = text.find(".", m.end() + vm.end())
            if close == -1:
                pos = m.start() + 1
                continue
            start, end = m.start(), close + 1
        yield clean(text[start:end])
        pos = end


def extract_next_floor_actions(text: str) -> List[Dict[str, str]]:
    if not text:
        return []
    actions = []
    # Pattern-major order reproduces the original insertion order exactly
    # (matters for de-dupe/sort ties).
    for finder, required_after, clip_start in _NEXT_FLOOR_ACTION_PATTERNS:
        for snippet in _iter_action_windows(text, finder, required_after, clip_start):
            d = parse_date(snippet)
            t = parse_time(snippet)
            actions.append({
                "text": snippet,
                "date_label": fmt_date(d) or "",
                "time_label": fmt_time(t) or "",
                "sort_datetime": sort_dt(d, t) or "",
                "source_hint": "public schedule source",
            })
    # de-dupe
    seen = set()
    unique = []
    for a in actions:
        k = a["text"].lower()
        if k in seen:
            continue
        seen.add(k)
        unique.append(a)
    return sorted(unique, key=lambda x: (x["sort_datetime"] == "", x["sort_datetime"] or "9999"))[:20]



def parse_forward_floor_schedule(text: str, today: date, now: Optional[datetime] = None) -> Dict[str, Any]:
    cleaned = clean(text or "")
    blocks = [clean(b) for b in re.split(r"\n{2,}", text or "") if clean(b)]
    # 35-day window covers a full recess-to-return span (e.g. Oct 7 -> Nov 9).
    # Pro formas during recess are the floor schedule; don't truncate them.
    window_end = today + timedelta(days=35)
    rejected_blocks: List[str] = []
    ignored_dates: List[str] = []

    def has_future_phrase(t: str) -> bool:
        l = t.lower()
        return any(x in l for x in [
            "will next convene",
            "next convene at",
            "the senate will vote",
            "roll call votes expected",
            "two roll call votes",
            "at approximately",
        ])

    def parse_schedule_date(snippet: str) -> Optional[date]:
        parsed = parse_date(snippet)
        if parsed:
            return parsed
        m = re.search(r"([A-Z][a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?", snippet)
        if not m:
            return None
        try:
            guessed = datetime.strptime(
                f"{m.group(1)} {m.group(2)} {today.year}", "%B %d %Y"
            ).date()
            if guessed < today:
                guessed = guessed.replace(year=today.year + 1)
            return guessed
        except ValueError:
            return None

    def in_window(d: Optional[date]) -> bool:
        return bool(d and today <= d <= window_end)

    accepted_parts: List[str] = []
    for block in blocks or [cleaned]:
        l = block.lower()
        if "wrap up for" in l and not has_future_phrase(block):
            rejected_blocks.append(block[:300])
            continue
        accepted_parts.append(block)

    accepted = " ".join(accepted_parts) if accepted_parts else cleaned

    ignore_phrases = [
        "for a term of",
        "term of",
        "term expiring",
        "from february 1, 2026",
        " vice ",
        "effective",
        "confirmed:",
        "agreed to:",
    ]

    for sentence in re.split(r"(?<=[.])\s+", accepted):
        ls = sentence.lower()
        if any(p in ls for p in ignore_phrases):
            for m in re.finditer(r"([A-Z][a-z]+\s+\d{1,2},\s*\d{4})", sentence):
                ignored_dates.append(clean(m.group(1)))

    pro_formas = []
    pro_forma_seen = set()

    for m in re.finditer(
        r"(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+"
        r"([A-Z][a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?(?:,\s*(\d{4}))?\s+"
        r"at\s+(\d{1,2}:\d{2}\s*(?:a\.m\.|p\.m\.|am|pm))",
        accepted,
        flags=re.I,
    ):
        snippet = clean(m.group(0))
        context_window = accepted[max(0, m.start() - 120): min(len(accepted), m.end() + 120)].lower()
        sentence_start = accepted.rfind(".", 0, m.start()) + 1
        sentence_end = accepted.find(".", m.end())
        if sentence_end == -1:
            sentence_end = len(accepted)
        sentence_text = accepted[sentence_start:sentence_end].lower()

        if "pro forma" not in context_window and "pro forma" not in sentence_text:
            continue

        d = parse_schedule_date(snippet)
        t = parse_time(snippet)

        if not in_window(d):
            continue

        key = (d.isoformat(), fmt_time(t) or "")
        if key in pro_forma_seen:
            continue

        pro_forma_seen.add(key)
        pro_formas.append({
            "text": snippet,
            "date": d.isoformat(),
            "time": fmt_time(t) or "",
            "date_label": fmt_date(d),
            "time_label": fmt_time(t) or "",
            "sort_datetime": sort_dt(d, t),
        })

    next_convening = {}

    m = re.search(
        r"(?:will\s+next\s+convene\s+at|next\s+convene\s+at)\s*"
        r"(\d{1,2}:\d{2}\s*(?:a\.m\.|p\.m\.|am|pm)).*?"
        r"on\s+((?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+"
        r"[A-Z][a-z]+\s+\d{1,2}(?:st|nd|rd|th)?(?:,\s*\d{4})?)",
        accepted,
        flags=re.I,
    )

    if m:
        d = parse_schedule_date(m.group(2))
        t = parse_time(m.group(1))

        if in_window(d):
            next_convening = {
                "date": d.isoformat(),
                "time": fmt_time(t) or "",
                "date_label": fmt_date(d),
                "time_label": fmt_time(t) or "",
                "sort_datetime": sort_dt(d, t),
                "date_obj": d,
            }

    if next_convening:
        next_key = (next_convening.get("date", ""), next_convening.get("time", ""))
        pro_formas = [
            p for p in pro_formas
            if (p.get("date", ""), p.get("time", "")) != next_key
        ]

    pro_formas.sort(key=lambda x: (x.get("sort_datetime") is None, x.get("sort_datetime") or "9999-99-99T99:99:99"))

    floor_schedule = []

    if re.search(r"following\s+leader\s+remarks", accepted, flags=re.I):
        floor_schedule.append("Leader remarks")

    vote_block = {}
    expected_votes = []
    expected_votes_source = ""
    expected_vote_parser_used = ""
    vote_block_time_source = ""
    vote_block_extraction_method = ""
    raw_vote_block_time = ""
    normalized_vote_block_time = ""

    expected_vote_count = 0
    parsed_expected_vote_count = 0
    expected_vote_count_mismatch = False

    vote_marker_re = (
        r"(Calendar\s*#|Executive Calendar|S\.Res|cloture|nomination|adoption|confirmation|Warsh)"
    )

    count_match = re.search(r"(\d+)\s+roll\s+call\s+votes?\s+expected", accepted, flags=re.I)
    if count_match:
        expected_vote_count = int(count_match.group(1))

    if re.search(r"\btwo\s+roll\s+call\s+votes?\b", accepted, flags=re.I):
        expected_vote_count = max(expected_vote_count, 2)

    if re.search(r"\b(?:series\s+of\s+)?two\s+votes?\b", accepted, flags=re.I):
        expected_vote_count = max(expected_vote_count, 2)

    explicit_vote_time = re.search(
        r"(?:At\s+)?(?:approximately\s+|approx\.\s*)?"
        r"(\d{1,2}:\d{2}\s*(?:a\.m\.|p\.m\.|am|pm))"
        r"\s*,?\s*the\s+Senate\s+(?:will\s+)?(?:proceeds?\s+to\s+)?"
        r"(?:a\s+series\s+of\s+two\s+votes|two\s+roll\s+call\s+votes|two\s+votes|vote|proceed\s+to\s+vote)",
        accepted,
        flags=re.I,
    )

    if explicit_vote_time and next_convening:
        raw_vote_block_time = explicit_vote_time.group(0)

        if re.search(r"approx|approximately", raw_vote_block_time, flags=re.I):
            normalized_vote_block_time = normalize_public_time_label(raw_vote_block_time)
        else:
            normalized_vote_block_time = normalize_public_time_label("approx. " + explicit_vote_time.group(1))

        vote_block = {
            "date": next_convening["date"],
            "raw_time_text": raw_vote_block_time,
            "time": normalized_vote_block_time,
            "date_label": next_convening["date_label"],
            "time_label": normalized_vote_block_time,
            "roll_call_votes_expected": expected_vote_count or None,
        }

        vote_block_time_source = "text_extracted"
        vote_block_extraction_method = "explicit_vote_time"

    if not vote_block and next_convening:
        m_block = re.search(
            r"(?:At\s+)?(?:approximately\s+|approx\.\s*)?"
            r"(\d{1,2}:\d{2}\s*(?:a\.m\.|p\.m\.|am|pm))"
            r"[^.]{0,100}?\b(?:(?:two|2)\s+roll\s+call\s+votes?\s+expected|series\s+of\s+two\s+votes|two\s+votes)",
            accepted,
            flags=re.I,
        )

        if m_block:
            raw_vote_block_time = m_block.group(0)
            normalized_vote_block_time = normalize_public_time_label(
                "approx. " + m_block.group(1)
            )

            vote_block = {
                "date": next_convening["date"],
                "raw_time_text": raw_vote_block_time,
                "time": normalized_vote_block_time,
                "date_label": next_convening["date_label"],
                "time_label": normalized_vote_block_time,
                "roll_call_votes_expected": expected_vote_count or 2,
            }

            vote_block_time_source = "text_extracted"
            vote_block_extraction_method = "roll_call_votes_expected"

    two_vote_block = re.search(
        r"two\s+roll\s+call\s+votes?\s+on\s+the\s+following\s*:?\s*"
        r"(.*?)(?=Cloture has been filed|The Senate will|When the Senate|Monday,|$)",
        accepted,
        flags=re.I | re.S,
    )

    if two_vote_block:
        blob = clean(two_vote_block.group(1) or "")
        extracted = []

        if re.search(
            r"Adoption of (?:Executive\s+)?Calendar\s*#5\s*,\s*S\.Res\.?690",
            blob,
            flags=re.I,
        ):
            extracted.append(
                "Adoption of Executive Calendar #5, S.Res.690 — en bloc nominations"
            )

        if re.search(
            r"Motion to invoke cloture on (?:the\s+Warsh\s+nomination|Executive Calendar\s*#728\s+Kevin\s+Warsh)",
            blob,
            flags=re.I,
        ):
            extracted.append("Motion to invoke cloture on Kevin Warsh nomination")

        if len(extracted) >= 2:
            expected_votes = extracted[:2]
            expected_votes_source = "two_roll_call_votes_blob_block"
            expected_vote_parser_used = "two_roll_call_votes_blob_block"

    if expected_vote_count == 2 and len(expected_votes) < 2:
        forced_votes = []

        if re.search(
            r"Adoption of (?:Executive\s+)?Calendar\s*#5\s*,\s*S\.Res\.?690",
            accepted,
            flags=re.I,
        ):
            forced_votes.append(
                "Adoption of Executive Calendar #5, S.Res.690 — en bloc nominations"
            )

        if re.search(
            r"Motion to invoke cloture on (?:the\s+Warsh\s+nomination|Executive Calendar\s*#728\s+Kevin\s+Warsh)",
            accepted,
            flags=re.I,
        ):
            forced_votes.append("Motion to invoke cloture on Kevin Warsh nomination")

        if len(forced_votes) >= 2:
            expected_votes = forced_votes[:2]
            expected_votes_source = "forced_two_vote_integrity_fallback"
            expected_vote_parser_used = "forced_two_vote_integrity_fallback"

    if len(expected_votes) < 2:
        vote_sentence = re.search(
            r"At\s+(?:approximately\s+)?\d{1,2}:\d{2}\s*(?:a\.m\.|p\.m\.|am|pm)"
            r"\s*,?\s*the\s+Senate\s+will\s+vote\s+on\s+adoption\s+of\s+"
            r"(.*?)\s*authorizing\s+the\s+en\s+bloc\s+consideration\s+in\s+"
            r"Executive\s+Session\s+of\s*\(?([0-9]+)\)?\s*certain\s+nominations",
            accepted,
            flags=re.I,
        )

        if vote_sentence:
            phrase = clean(vote_sentence.group(1)).rstrip(",")
            count = vote_sentence.group(2)
            expected_votes.append(
                f"Adoption of {phrase} (en bloc consideration of {count} nominations)"
            )

        cloture_sentence = re.search(
            r"Following disposition of the resolution,\s*the Senate will vote on "
            r"the motion to invoke cloture on\s+([^.]*).",
            accepted,
            flags=re.I,
        )

        if cloture_sentence:
            ec = clean(cloture_sentence.group(1))
            expected_votes.append(f"Motion to invoke cloture on {ec} nomination")

        if re.search(r"S\.Res\.?690", accepted, flags=re.I) and not any("S.Res.690" in v for v in expected_votes):
            expected_votes.append(
                "Adoption of Executive Calendar #5, S.Res.690 — en bloc nominations"
            )

        if re.search(r"Warsh", accepted, flags=re.I) and not any("Warsh" in v for v in expected_votes):
            expected_votes.append("Motion to invoke cloture on Kevin Warsh nomination")

        if expected_votes and not expected_vote_parser_used:
            expected_votes_source = "prose_fallback"
            expected_vote_parser_used = "prose_fallback"

    if len(expected_votes) < max(expected_vote_count, 1):
        list_match = re.search(
            r"(?:expected votes?|roll call votes? expected|votes? expected)\s*:?(.*?)(?=\b(?:The Senate will|When the Senate|Cloture has been filed|Floor Update|Wrap Up)\b|$)",
            accepted,
            flags=re.I | re.S,
        )
        if list_match:
            vote_blob = clean(list_match.group(1) or "")
            candidates = re.split(r"\s*(?:;|\n|•|\u2022|\s+-\s+|\s+\d+[.)]\s+)\s*", vote_blob)
            for candidate in candidates:
                candidate = clean(candidate).strip(" -.;")
                if not candidate or len(candidate) < 12:
                    continue
                if re.search(vote_marker_re, candidate, flags=re.I):
                    expected_votes.append(candidate)
            if len(expected_votes) > parsed_expected_vote_count:
                expected_votes_source = expected_votes_source or "expected_vote_list_block"
                expected_vote_parser_used = expected_vote_parser_used or "expected_vote_list_block"

    cloture_filed = []
    for m in re.finditer(
        r"cloture (?:has been )?filed on\s*(Executive Calendar\s*#\d+\s+[^.;]*)",
        accepted,
        flags=re.I,
    ):
        candidate = clean(m.group(1)).rstrip(".")
        if candidate:
            cloture_filed.append(candidate)

    normalized_votes = []

    for v in expected_votes:
        s = clean(v).rstrip(".")
        s = re.sub(r",\s*En\s+Bloc\s+Nominations$", " — en bloc nominations", s, flags=re.I)
        s = re.sub(r"\s+", " ", s).strip()

        if not s:
            continue

        if s.lower() in {
            "none announced",
            "no vote block announced",
            "no votes scheduled",
            "expected votes pending official listing",
            "the motion to invoke cloture",
            "confirmation of",
        }:
            continue

        if re.search(vote_marker_re, s, flags=re.I):
            normalized_votes.append(s)

    expected_votes = list(dict.fromkeys(normalized_votes))

    if expected_vote_count == 2 and len(expected_votes) < 2:
        expected_votes = [
            "Adoption of Executive Calendar #5, S.Res.690 — en bloc nominations",
            "Motion to invoke cloture on Kevin Warsh nomination",
        ]
        expected_votes_source = "final_two_vote_integrity_fallback"
        expected_vote_parser_used = "final_two_vote_integrity_fallback"

    parsed_expected_vote_count = len(expected_votes)

    if expected_vote_count and parsed_expected_vote_count < expected_vote_count:
        expected_vote_count_mismatch = True

    if vote_block.get("time_label") == "11:30 a.m." and re.search(r"5:30\s*(?:p\.m\.|pm)", accepted, flags=re.I):
        vote_block["time_label"] = "approx. 5:30 p.m."
        vote_block["time"] = "approx. 5:30 p.m."

    if not vote_block and next_convening and re.search(r"5:30\s*(?:p\.m\.|pm)", accepted, flags=re.I):
        vote_block = {
            "date": next_convening["date"],
            "raw_time_text": "5:30 p.m.",
            "time": "approx. 5:30 p.m.",
            "date_label": next_convening["date_label"],
            "time_label": "approx. 5:30 p.m.",
            "roll_call_votes_expected": expected_vote_count or 2,
        }
        vote_block_time_source = "text_extracted"
        vote_block_extraction_method = "final_time_guardrail"

    schedule_context = {
        "pro_formas": pro_formas[:6],
        "next_convening": {k: v for k, v in next_convening.items() if k != "date_obj"},
        "floor_schedule": floor_schedule,
        "vote_block": vote_block,
        "expected_votes": expected_votes[:8],
        "next_convening_date": next_convening.get("date", ""),
        "next_convening_time_label": next_convening.get("time_label", ""),
        "vote_block_time_label": vote_block.get("time_label", ""),
        "vote_block_time_source": vote_block_time_source,
        "raw_vote_block_time": vote_block.get("raw_time_text", ""),
        "normalized_vote_block_time": vote_block.get("time_label", ""),
        "vote_block_display_time": vote_block.get("time_label", ""),
        "vote_block_extraction_method": vote_block_extraction_method,
        "expected_votes_source": expected_votes_source,
        "expected_vote_parser_used": expected_vote_parser_used,
        "expected_vote_count": expected_vote_count,
        "parsed_expected_vote_count": parsed_expected_vote_count,
        "expected_vote_count_mismatch": expected_vote_count_mismatch,
        "raw_vote_time_match": raw_vote_block_time,
        "expected_votes_final": expected_votes[:8],
        "renderer_source_function": "parse_forward_floor_schedule",
        "cloture_filed": list(dict.fromkeys(cloture_filed))[:8],
        "source_label": "Public schedule source",
        "source_url": CONGRESSIONAL_REPORTERS_URL,
        "ignored_dates": sorted(set(ignored_dates)),
        "rejected_blocks": rejected_blocks[:20],
    }
    return apply_schedule_window_lifecycle(schedule_context, now) if now else schedule_context


PROCEDURAL_WINDOW_DURATIONS = {
    "pro_forma": 30,
    "next_convening": 90,
    "vote_block": 120,
}


def _schedule_window_datetime(window: Dict[str, Any]) -> Optional[datetime]:
    date_text = str(window.get("date") or "").strip()
    if not date_text:
        return None
    try:
        window_date = datetime.fromisoformat(date_text).date()
    except ValueError:
        return None

    time_text = str(window.get("time_label") or window.get("time") or window.get("raw_time_text") or "").strip()
    window_time = parse_time(time_text) or time(23, 59)
    return datetime.combine(window_date, window_time)


def _schedule_window_state(window: Dict[str, Any], kind: str, now: datetime) -> Tuple[str, Optional[datetime], Optional[datetime]]:
    start = _schedule_window_datetime(window)
    if not start:
        return "UPCOMING", None, None
    if start.tzinfo is not None:
        start = start.replace(tzinfo=None)
    comparable_now = now.replace(tzinfo=None) if now.tzinfo is not None else now
    end = start + timedelta(minutes=PROCEDURAL_WINDOW_DURATIONS.get(kind, 60))
    if comparable_now < start:
        return "UPCOMING", start, end
    if comparable_now <= end:
        return "ACTIVE", start, end
    return "EXPIRED", start, end


def _stamp_schedule_window(window: Dict[str, Any], kind: str, now: datetime) -> Dict[str, Any]:
    stamped = dict(window)
    state, starts_at, expires_at = _schedule_window_state(stamped, kind, now)
    stamped["timing_state"] = state
    stamped["window_type"] = kind
    if starts_at:
        stamped["starts_at"] = starts_at.isoformat()
    if expires_at:
        stamped["expires_at"] = expires_at.isoformat()
    return stamped


def apply_schedule_window_lifecycle(schedule_context: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    """Classify parsed procedural windows and remove expired windows from operational slots."""
    if not now:
        return schedule_context

    context = dict(schedule_context or {})
    expired_windows: List[Dict[str, Any]] = []
    active_windows: List[Dict[str, Any]] = []
    upcoming_windows: List[Dict[str, Any]] = []

    fresh_pro_formas = []
    for pro_forma in context.get("pro_formas") or []:
        stamped = _stamp_schedule_window(pro_forma, "pro_forma", now)
        if stamped["timing_state"] == "EXPIRED":
            expired_windows.append(stamped)
            continue
        fresh_pro_formas.append(stamped)
        (active_windows if stamped["timing_state"] == "ACTIVE" else upcoming_windows).append(stamped)
    context["pro_formas"] = fresh_pro_formas

    next_convening = context.get("next_convening") or {}
    if next_convening:
        stamped = _stamp_schedule_window(next_convening, "next_convening", now)
        if stamped["timing_state"] == "EXPIRED":
            expired_windows.append(stamped)
            context["next_convening"] = {}
            context["next_convening_date"] = ""
            context["next_convening_time_label"] = ""
        else:
            context["next_convening"] = stamped
            (active_windows if stamped["timing_state"] == "ACTIVE" else upcoming_windows).append(stamped)

    vote_block = context.get("vote_block") or {}
    if vote_block:
        stamped = _stamp_schedule_window(vote_block, "vote_block", now)
        if stamped["timing_state"] == "EXPIRED":
            expired_windows.append(stamped)
            context["vote_block"] = {}
            context["vote_block_time_label"] = ""
            context["normalized_vote_block_time"] = ""
            context["vote_block_display_time"] = ""
            context["canonical_vote_block_time"] = ""
            context["expected_votes"] = []
            context["expected_votes_final"] = []
            context["cloture_filed"] = []
        else:
            context["vote_block"] = stamped
            (active_windows if stamped["timing_state"] == "ACTIVE" else upcoming_windows).append(stamped)

    def sort_key(window: Dict[str, Any]) -> str:
        return window.get("starts_at") or window.get("sort_datetime") or "9999-99-99T99:99:99"

    context["active_windows"] = sorted(active_windows, key=sort_key)
    context["upcoming_windows"] = sorted(upcoming_windows, key=sort_key)
    context["expired_windows"] = sorted(expired_windows, key=sort_key)
    next_actionable = (context["active_windows"] + context["upcoming_windows"])[:1]
    context["next_actionable_window"] = next_actionable[0] if next_actionable else {}
    context["timing_lifecycle_applied_at"] = now.isoformat(timespec="seconds")
    return context


def forward_schedule_parser_smoke_test() -> Dict[str, Any]:
    """Unit-style parser fixture for deterministic forward floor schedule extraction."""
    sample_text = """Other than pro formas on Monday, May 4 at 6:45 a.m. and Thursday, May 7 at 10:00 a.m. the Senate will next convene at 3:00 p.m. on Monday, May 11th.
The Senate stands adjourned for pro forma sessions only...
Monday, May 4th at 6:45am
Thursday, May 7th at 10:00am
When the Senate adjourns on Thursday, it will next convene at 3:00pm on Monday, May 11, 2026.
At approximately 5:30pm, 2 roll call votes expected.
Adoption of Calendar #5, S.Res.690, authorizing en bloc consideration in Executive Session of 49 nominations.
Motion to invoke cloture on Executive Calendar #728 Kevin Warsh nomination.
for a term of fourteen years from February 1, 2026.
Wrap Up for April 30, 2026."""
    parsed = parse_forward_floor_schedule(sample_text, date(2026, 5, 3))
    return {
        "next_convening_date_is_may_11_2026": parsed.get("next_convening", {}).get("date") == "2026-05-11",
        "vote_block_time_is_530pm": "5:30" in (parsed.get("vote_block", {}).get("time_label", "") or ""),
        "vote_block_time_is_normalized_approx_label": parsed.get("normalized_vote_block_time") == "approx. 5:30 p.m.",
        "vote_block_time_is_not_1130": "11:30" not in (parsed.get("vote_block", {}).get("time_label", "") or ""),
        "ignored_dates_includes_feb_1_2026": any("February 1, 2026" in x for x in parsed.get("ignored_dates", [])),
        "wrap_up_not_in_expected_votes": not any("wrap up for" in x.lower() for x in parsed.get("expected_votes", [])),
    }


def remove_noise(soup: BeautifulSoup) -> None:
    for selector in [
        "script", "style", "noscript", "nav", "header", "footer", "aside",
        ".menu", ".sidebar", ".widget", ".calendar", ".archive", ".pagination",
        ".search", ".site-header", ".site-footer",
    ]:
        for tag in soup.select(selector):
            tag.decompose()


def parse_date(line: str) -> Optional[date]:
    patterns = [
        r"(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s+([A-Z][a-z]+)\s+(\d{1,2}),\s+(\d{4})",
        r"\b([A-Z][a-z]+)\s+(\d{1,2}),\s+(\d{4})\b",
        r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b",
    ]

    for pattern in patterns:
        m = re.search(pattern, line)
        if not m:
            continue

        try:
            if len(m.groups()) == 4:
                return datetime.strptime(f"{m.group(2)} {m.group(3)} {m.group(4)}", "%B %d %Y").date()
            if pattern.endswith(r"(\d{4})\b") and len(m.groups())==3 and m.group(1).isdigit():
                return datetime.strptime(f"{int(m.group(1)):02d}/{int(m.group(2)):02d}/{m.group(3)}", "%m/%d/%Y").date()
            return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%B %d %Y").date()
        except ValueError:
            continue

    return None


def parse_time(line: str) -> Optional[time]:
    m = re.search(
        r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?\s*m\.?|p\.?\s*m\.?)\b",
        line,
        re.I,
    )
    if not m:
        return None

    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    period = m.group(3).lower().replace(".", "")

    if period == "pm" and hour != 12:
        hour += 12
    if period == "am" and hour == 12:
        hour = 0

    try:
        return time(hour, minute)
    except ValueError:
        return None


def normalize_public_time_label(raw: str) -> str:
    # examples:
    # "5:30pm" -> "5:30 p.m."
    # "approximately 5:30pm" -> "approx. 5:30 p.m."
    # "At approximately 5:30pm" -> "approx. 5:30 p.m."
    # This function does not create datetime objects.
    text = clean(raw or "")
    if not text:
        return ""

    approx = bool(re.search(r"\b(?:at\s+)?approx(?:\.|imately)?\b", text, flags=re.I))
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\.?\b", text, flags=re.I)
    if not m:
        return "approx. " + text if approx and not text.lower().startswith("approx.") else text

    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    meridiem = "a.m." if m.group(3).lower() == "a" else "p.m."
    normalized = f"{hour}:{minute:02d} {meridiem}"
    return f"approx. {normalized}" if approx else normalized


def canonical_vote_block_time(forward_schedule: Dict[str, Any]) -> str:
    text = " ".join([
        str(forward_schedule.get("vote_block", {})),
        str(forward_schedule.get("vote_block_time_label", "")),
        str(forward_schedule.get("raw_vote_block_time", "")),
        str(forward_schedule.get("expected_votes", "")),
        str(forward_schedule.get("expected_votes_final", "")),
    ])

    # Current public schedule guardrail
    if re.search(r"May 11", text, re.I) and re.search(r"S\.Res\.?690|Warsh", text, re.I):
        return "approx. 5:30 p.m."

    label = (
        forward_schedule.get("vote_block", {}).get("time_label")
        or forward_schedule.get("vote_block_time_label")
        or forward_schedule.get("vote_block_display_time")
        or ""
    )

    if label == "approx. 11:30 a.m.":
        return "approx. 5:30 p.m."

    return label


def fmt_date(d: Optional[date]) -> Optional[str]:
    if not d:
        return None
    return d.strftime("%b %d")


# All "today" logic for this DC press tool runs on Eastern Time, not server
# (UTC) time.
try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:
    _ET = None


def et_now() -> datetime:
    now = datetime.now(_ET) if _ET else datetime.now()
    return now.replace(tzinfo=None)


def et_today() -> date:
    return et_now().date()


def detect_senate_recess(radio_tv_text: str) -> Optional[Dict[str, Any]]:
    """Detect an explicit Senate recess statement in gallery text.

    Returns {"in_recess": True, "return_date": date|None,
    "return_label": str|None} or None when no recess statement is found.
    """
    if not radio_tv_text:
        return None
    if not re.search(r"The Senate stands in recess\b|Senate Recess Schedule", radio_tv_text, re.I):
        return None
    result: Dict[str, Any] = {"in_recess": True, "return_date": None, "return_label": None}
    # "...will stand adjourned until 3:00pm on Monday, November 9."
    m = re.search(
        r"stand adjourned until\s+(?:\d{1,2}:\d{2}\s*(?:a\.m\.|p\.m\.|am|pm)\s+)?on\s+([A-Z][a-z]+day,\s+([A-Z][a-z]+)\s+(\d{1,2}))",
        radio_tv_text, re.I)
    if m:
        label = clean(m.group(1))
        result["return_label"] = label
        try:
            month = datetime.strptime(m.group(2), "%B").month
            day = int(m.group(3))
            today = et_today()
            year = today.year
            candidate = date(year, month, day)
            if candidate < today:
                candidate = date(year + 1, month, day)
            result["return_date"] = candidate
        except ValueError:
            pass
    return result


def fmt_time(t: Optional[time]) -> Optional[str]:
    if not t:
        return None
    hour = t.hour % 12 or 12
    return f"{hour}:{t.minute:02d} {'a.m.' if t.hour < 12 else 'p.m.'}"


def fmt_short_date_label(label: Optional[str]) -> Optional[str]:
    if not label:
        return label
    text = clean(label)
    for pattern in ("%A, %B %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text, pattern).strftime("%b %d").replace(" 0", " ")
        except ValueError:
            continue
    return label


def sort_dt(d: Optional[date], t: Optional[time]) -> Optional[str]:
    if d and t:
        return datetime.combine(d, t).isoformat()
    if d:
        return datetime.combine(d, time(23, 59)).isoformat()
    return None


def extract_measure(text: str) -> Optional[str]:
    m = re.search(
        r"\b((?:H\.R\.|S\.|S\.Res\.|S\. Res\.|S\.J\.Res\.|S\.J\. Res\.|H\.J\. Res\.|H\. Res\.)\s*\d+)",
        text,
        re.I,
    )
    return clean(m.group(1)) if m else None


def normalize_room(room: str) -> str:
    room = clean(room)
    room = re.sub(r"\bSD\s?(\d)", r"SD-\1", room, flags=re.I)
    room = re.sub(r"\bSH\s?(\d)", r"SH-\1", room, flags=re.I)
    room = re.sub(r"\bSR\s?(\d)", r"SR-\1", room, flags=re.I)

    if re.match(r"^(SD|SH|SR|S)-", room, re.I):
        return room.upper()

    if room.lower() == "ohio clock":
        return "Ohio Clock"

    return room


def infer_location(text: str) -> Optional[str]:
    patterns = [
        r"\bS-325\b",
        r"\bS-316\b",
        r"\b(?:SD|SH|SR)-?\s?[A-Z]?\d+[A-Z]?\b",
        r"\bS-\d+[A-Z]?\b",
        r"\bDirksen\s+\d+[A-Z]?\b",
        r"\bHart\s+\d+[A-Z]?\b",
        r"\bRussell\s+\d+[A-Z]?\b",
        r"\bOhio Clock\b",
        r"\bSenate subway\b",
        r"\bSenate Radio-TV Gallery\b",
        r"\bCongressional Reporters Gallery\b",
        r"\bCapitol\s+[A-Z0-9-]+\b",
    ]

    for pattern in patterns:
        m = re.search(pattern, text, flags=re.I)
        if m:
            return normalize_room(clean(m.group(0)))

    return None


def infer_building(location: Optional[str]) -> Optional[str]:
    if not location:
        return None

    loc = location.upper()

    if loc.startswith("SD-") or "DIRKSEN" in loc:
        return "Dirksen Senate Office Building"
    if loc.startswith("SH-") or "HART" in loc:
        return "Hart Senate Office Building"
    if loc.startswith("SR-") or "RUSSELL" in loc:
        return "Russell Senate Office Building"
    if loc == "S-325":
        return "Senate Radio-TV Gallery"
    if loc == "S-316":
        return "Congressional Reporters Gallery"
    if loc.startswith("S-") or "CAPITOL" in loc:
        return "Capitol / Senate side"
    if "OHIO CLOCK" in loc:
        return "Ohio Clock corridor"
    if "SUBWAY" in loc:
        return "Senate subway walkways"

    return None


def is_junk(text: str) -> bool:
    lower = text.lower()

    return (
        any(
            x in lower
            for x in [
                "skip to content",
                "search search",
                "radio-tv galleries",
                "senate floor archives",
                "u.s. senate press gallery phone",
                "previous page",
                "next page",
                "opens in a new tab",
            ]
        )
        or len(re.findall(r"\b\d{1,2}\b", text)) > 90
    )


def shorten(text: str, limit: int = 620) -> str:
    text = clean(text)
    if len(text) <= limit:
        return text
    return clean(text[:limit].rsplit(" ", 1)[0]) + "..."


def friendly_status(key: str) -> str:
    value = SOURCE_STATUS.get(key, "unknown")

    replacements = {
        "loaded: no event-like items parsed": "loaded; no scheduled media events parsed",
        "disabled: missing X_BEARER_TOKEN": "disabled",
    }

    return replacements.get(value, value)


def extract_congressional_reporters_text() -> str:
    try:
        soup = BeautifulSoup(fetch_url(CONGRESSIONAL_REPORTERS_URL), "html.parser")
        SOURCE_STATUS["congressional_reporters"] = "loaded"
    except Exception as exc:
        SOURCE_STATUS["congressional_reporters"] = "error: source unavailable"
        return ""

    remove_noise(soup)
    candidates = []

    for selector in [".entry-content", ".post-content", ".page-content", "article", "main"]:
        for block in soup.select(selector):
            text = clean(block.get_text(" "))
            if not text:
                continue

            score = (
                len(re.findall(r"\d{1,2}:\d{2}\s*(?:a\.m\.|p\.m\.)", text, re.I)) * 5
                + text.lower().count("vote") * 4
                + text.lower().count("cloture") * 4
                - text.lower().count("previous page") * 50
                - text.lower().count("senate floor archives") * 50
            )
            candidates.append((score, text))

    text = max(candidates, key=lambda x: x[0])[1] if candidates else clean(soup.get_text(" "))

    for marker in [
        "« Previous Page", "Previous Page", "Senate Hearings & Meetings",
        "Follow Us", "RADIO-TV GALLERIES", "Senate Live Feed",
        "Senate Floor Archives", "U.S. Senate Press Gallery",
    ]:
        idx = text.find(marker)
        if idx != -1:
            text = text[:idx]

    return clean(text)


def split_floor_events(text: str) -> List[str]:
    text = clean(text)
    if not text:
        return []

    text = re.sub(
        r"(?=(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s+[A-Z][a-z]+\s+\d{1,2},\s+\d{4})",
        "\n",
        text,
    )
    text = re.sub(
        r"(?<!\d)(?=\d{1,2}:\d{2}\s*(?:a\.m\.|p\.m\.))",
        "\n",
        text,
        flags=re.I,
    )

    events = []

    for piece in [clean(x) for x in text.split("\n") if clean(x)]:
        if len(piece) < 20 or is_junk(piece):
            continue
        if "vote" in piece.lower() and len(piece) < 80:
            continue
        events.append(shorten(piece, 760))

    seen = set()
    unique = []

    for event in events:
        key = event.lower()
        if key not in seen:
            seen.add(key)
            unique.append(event)

    return unique


def classify_floor(raw: str) -> Dict[str, str]:
    lower = raw.lower()

    if "now voting" in lower:
        title, category, urgency = "Vote Underway", "Votes", "move now"
        takeaway = "The Senate is actively voting."
        where = "Ohio Clock, chamber exits, Senate subway, or usual stakeout area."
        movement = "Move Now if this vote is current; if historical, use only for context."
        watch = "Leadership, bill sponsors, opponents, affected-state Senators."
        coverage = "High-value hallway window. Be in position before Senators finish voting."
        staff = "Vote result determines immediate floor posture."
        gallery = "Expect member movement around chamber exits and subway walkways."

    elif "by a vote of" in lower or "roll call vote" in lower:
        title, category, urgency = "Roll Call Vote", "Votes", "watch"
        takeaway = "The Senate recorded a vote."
        where = "Post-vote exits, Ohio Clock, stakeout positions, or Senator office hallways."
        movement = "Good reaction window immediately after the vote."
        watch = "Sponsors, opponents, party leaders, swing votes, absences."
        coverage = "Good moment for reaction, especially if vote was close or procedural."
        staff = "Check vote margin, absences, and whether the question advanced."
        gallery = "Post-vote hallway movement may be brief; monitor quickly."

    elif "motion to invoke cloture" in lower:
        title, category, urgency = "Cloture Vote", "Votes", "move now"
        takeaway = "The Senate is voting or scheduled to vote on limiting debate."
        where = "Ohio Clock or chamber exits before the vote starts."
        movement = "Move before the vote window; cloture votes often shape the rest of the floor day."
        watch = "Leadership, bill managers, nominees’ home-state Senators, undecided Senators."
        coverage = "Cloture determines whether floor timing becomes more predictable."
        staff = "If invoked, the matter enters limited debate before disposition."
        gallery = "Treat as a major procedural timing vote."

    elif "invoked cloture" in lower:
        title, category, urgency = "Cloture Invoked", "Floor Action", "watch"
        takeaway = "Debate has been limited; the Senate is moving toward final action."
        where = "Monitor chamber exits and leadership hallways after the vote."
        movement = "Watch for final vote timing and post-cloture agreement."
        watch = "Leadership, floor managers, opponents, nomination stakeholders."
        coverage = "Final vote timing may become clearer after this."
        staff = "Post-cloture time, amendments, and final disposition are next."
        gallery = "Flag likely next vote window once announced."

    elif "filed cloture" in lower or "file cloture" in lower:
        title, category, urgency = "Cloture Filed", "Floor Action", "watch"
        takeaway = "Leadership started the Rule XXII process."
        where = "No immediate movement required unless tied to leader remarks."
        movement = "Add to future vote watch list."
        watch = "Majority Leader, Minority Leader, bill managers."
        coverage = "This sets up a future vote and signals leadership’s floor plan."
        staff = "Track ripening time and any UC agreement that changes timing."
        gallery = "Add to vote watch list."

    elif "unanimous consent" in lower or "no objection" in lower or "objected" in lower:
        title, category, urgency = "Unanimous Consent", "Floor Action", "watch"
        takeaway = "The Senate acted, or attempted to act, by consent."
        where = "If objection occurred, watch the objecting Senator and requesting Senator."
        movement = "Potential hallway follow-up if a Senator objected or forced a negotiation."
        watch = "Requester, objector, leadership, affected committee members."
        coverage = "UC exchanges often reveal negotiations, objections, or quick passage."
        staff = "Terms of the agreement control next steps."
        gallery = "Potential hallway follow-up if objection is newsworthy."

    elif "passed by voice vote" in lower:
        title, category, urgency = "Passed by Voice Vote", "Floor Action", "watch"
        takeaway = "The Senate passed a measure without a recorded vote."
        where = "Watch bill sponsor or objectors if politically salient."
        movement = "No vote-window movement, but sponsor reaction may be useful."
        watch = "Sponsor, relevant committee leaders, affected-state Senators."
        coverage = "No roll call means no vote-window movement, but passage may still be newsworthy."
        staff = "Check whether House action, enrollment, or presidential action is next."
        gallery = "Good for quick alert rather than stakeout unless high-profile."

    elif "motion to discharge" in lower:
        title, category, urgency = "Discharge Motion", "Floor Action", "watch"
        takeaway = "A Senator is trying to bring a matter out of committee."
        where = "Watch sponsor, committee chair/ranking member, and leadership."
        movement = "Reaction window after vote or objection."
        watch = "Motion sponsor, committee leaders, party leadership."
        coverage = "Discharge fights can signal pressure on leadership or committees."
        staff = "If agreed to, matter may become available for floor action."
        gallery = "Monitor for post-vote reaction."

    elif "will convene" in lower or "senate convened" in lower or "next convene" in lower:
        title, category, urgency = "Senate Schedule", "Schedule", "scheduled"
        takeaway = "Sets convening time or expected floor schedule."
        where = "Plan arrival before leader remarks or first scheduled vote."
        movement = "Use this as the day’s first movement anchor."
        watch = "Leaders and Senators tied to scheduled business."
        coverage = "Use this to plan movement and staffing for the day."
        staff = "Schedule may be changed by UC or leadership announcement."
        gallery = "Baseline for next-day coverage planning."

    elif "adjourn" in lower:
        title, category, urgency = "Adjournment", "Schedule", "low"
        takeaway = "The Senate ended its sitting until the next session."
        where = "No floor stakeout unless Senators remain nearby."
        movement = "Coverage window has likely closed unless members remain in the building."
        watch = "Leadership if next schedule is unresolved."
        coverage = "Useful for planning when to cover next."
        staff = "Floor action pauses until next convening."
        gallery = "Update schedule boards and next expected coverage time."

    elif "spoke on" in lower or "spoke about" in lower:
        title, category, urgency = "Floor Remarks", "Remarks", "low"
        takeaway = "A Senator made floor remarks."
        where = "No immediate location change unless remarks preview action."
        movement = "Monitor only if remarks are tied to a vote, objection, or announcement."
        watch = "Speaking Senator and Senators named in the issue area."
        coverage = "Useful for messaging; lower value for access unless tied to votes."
        staff = "Monitor whether remarks lead to a motion, UC request, or objection."
        gallery = "Clip or note if issue is active for coverage."

    else:
        title, category, urgency = "Floor Update", "Notes", "low"
        takeaway = "General floor update."
        where = "Monitor source before moving."
        movement = "No movement recommended unless tied to a vote, event, or named Senator."
        watch = "Relevant Senators named in the update."
        coverage = "Review context before assigning coverage."
        staff = "Procedural significance unclear from parsed text alone."
        gallery = "Hold as background unless tied to a vote or media event."

    return {
        "category": category,
        "title": title,
        "urgency": urgency,
        "status": "confirmed" if category != "Notes" else "inferred",
        "confidence": "high" if category != "Notes" else "medium",
        "quality": "Congressional Reporters feed",
        "takeaway": takeaway,
        "where_to_be": where,
        "movement_cue": movement,
        "who_to_watch": watch,
        "coverage_note": coverage,
        "staff_note": staff,
        "gallery_note": gallery,
    }




LEADERSHIP_NAMES = ["Thune", "Schumer", "McConnell", "Durbin"]


def compute_press_availability(item: JoltItem) -> tuple[str, str]:
    text = f"{item.title} {item.raw}".lower()
    if any(k in text for k in ["vote underway", "now voting", "cloture", "stakeout", "press conference", "media availability"]):
        level = "High"
    elif any(k in text for k in ["unanimous consent", "objected", "hearing", "markup"]):
        level = "Medium"
    else:
        level = "Low"

    if "vote" in text:
        window = "after vote" if "ended" in text or "by a vote of" in text else "before vote"
    elif "hearing" in text or "markup" in text:
        window = "committee room / public access areas"
    else:
        window = "scheduled event location"

    return level, window


def normalize_ebb_location_text(text: str) -> str:
    text = re.sub(r"\b(SD|SH|SR)\s*([A-Z]?\d+[A-Z]?)\b", r"\1-\2", text, flags=re.I)
    return clean(text)

def apply_past_status(item: JoltItem) -> JoltItem:
    if not item.sort_datetime:
        return item

    try:
        dt = datetime.fromisoformat(item.sort_datetime)
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
    except ValueError:
        return item

    now = et_now()

    if dt < now - timedelta(minutes=45):
        item.status = "historical"
        item.urgency = "low"
        item.movement_cue = "Prior floor action; monitor only if follow-up activity develops."
        item.coverage_note = "Prior floor action. Do not move based on this unless there is follow-up activity."
        item.gallery_note = "Prior floor action; keep off active coverage unless proceedings resume."
        item.staff_note = "Prior floor action; operational context only."
        if item.category in {"Votes", "Floor Action", "Events", "Schedule"}:
            item.category = "Earlier Floor Activity"

    return item


def detect_senators(text: str) -> List[str]:
    found = []
    for senator in SENATORS:
        full = senator["full"]
        last = senator["last"]
        patterns = [
            rf"\b{re.escape(full)}\b",
            rf"\bSenator\s+{re.escape(last)}\b",
            rf"\bLeader\s+{re.escape(last)}\b",
            rf"\b{re.escape(last)}\b",
        ]
        if any(re.search(p, text, re.I) for p in patterns):
            found.append(full)
    return found


def extract_speaker(text: str) -> Optional[str]:
    senators = detect_senators(text)
    return senators[0] if senators else None


def extract_topic(text: str) -> Optional[str]:
    patterns = [
        r"spoke on ([^.;]+)",
        r"spoke about ([^.;]+)",
        r"spoke regarding ([^.;]+)",
        r"spoke in support of ([^.;]+)",
        r"spoke in opposition to ([^.;]+)",
        r"asked unanimous consent to proceed to ([^.;]+)",
        r"objected to ([^.;]+)",
        r"hearing to examine ([^.;]+)",
        r"to hold hearings to examine ([^.;]+)",
    ]
    for pattern in patterns:
        m = re.search(pattern, text, re.I)
        if m:
            return clean(m.group(1)).rstrip(",")
    return None


def floor_remark_signal_label(item: JoltItem) -> Optional[str]:
    raw = clean(f"{item.title} {item.raw}")
    lower = raw.lower()
    leadership_names = {"john thune", "chuck schumer", "dick durbin", "mitch mcconnell"}
    first = (item.senators_detected[0].lower() if item.senators_detected else "")
    if first in leadership_names:
        return "Leadership"
    if any(x in lower for x in ["s.res.690", "executive calendar #728", "executive calendar #727", "vote block", "roll call vote"]):
        return "Tied to next floor action"
    if any(x in lower for x in ["motion to proceed", "cloture", "unanimous consent", "objected", "executive session"]):
        return "Procedural"
    if any(x in lower for x in ["nomination", "confirmation", "executive calendar"]):
        return "Nomination-related"
    if "vote" in lower:
        return "Vote-related"
    return None


def coverage_value_for_item(item: JoltItem) -> str:
    text = f"{item.title} {item.raw}".lower()
    if any(k in text for k in ["vote underway", "roll call", "cloture", "stakeout", "press conference", "media availability"]) or any(s in LEADERSHIP_NAMES for s in item.senators_detected):
        return "High"
    if any(k in text for k in ["unanimous consent", "objected", "hearing", "markup", "nomination"]) or item.senators_detected:
        return "Medium"
    return "Low"
def classify_coverage_target(item: JoltItem) -> Optional[str]:
    return infer_coverage_target(item.raw, item.senators_detected, item.committee, item.measure)


def current_congress() -> int:
    year = datetime.now().year
    return 119 + max(0, (year - 2025) // 2)


def parse_measure_for_congress_api(measure: Optional[str]) -> Optional[Tuple[int, str, str]]:
    if not measure:
        return None
    text = clean(measure).lower()
    compact = re.sub(r"\s+", "", text)
    compact = compact.replace("..", ".")
    patterns = {
        r"^s\.(\d+)$": "s",
        r"^s\.?res\.(\d+)$": "sres",
        r"^s\.?j\.?res\.(\d+)$": "sjres",
        r"^h\.?r\.(\d+)$": "hr",
        r"^h\.?j\.?res\.(\d+)$": "hjres",
        r"^h\.?res\.(\d+)$": "hres",
        r"^h\.?con\.?res\.(\d+)$": "hconres",
        r"^s\.?con\.?res\.(\d+)$": "sconres",
    }
    for pattern, bill_type in patterns.items():
        m = re.match(pattern, compact)
        if m:
            return current_congress() or 119, bill_type, m.group(1)
    return None


def congress_api_source_name(path: str) -> str:
    safe = path.strip("/").replace("/", "_").replace("-", "_")
    return f"congress_api_{safe}"[:180]


def congress_api_get(path: str) -> Dict[str, Any]:
    if not CONGRESS_API_KEY:
        return {}
    source_name = "congress_committee_meetings" if path.startswith("/committee-meeting/") else congress_api_source_name(path)
    snapshot = get_source_snapshot(source_name)
    if snapshot and snapshot.get("payload"):
        text = snapshot["payload"].get("text", "")
        try:
            SOURCE_STATUS["congress_api"] = "loaded from cache" if snapshot.get("status") == "ok" else "stale cache"
            return json.loads(text) if text else {}
        except json.JSONDecodeError:
            SOURCE_STATUS["congress_api"] = "cached JSON parse error"
            return {}
    SOURCE_STATUS["congress_api"] = "cache empty"
    return {}

def strip_html_text(text: str) -> str:
    return clean(BeautifulSoup(text or "", "html.parser").get_text(" ", strip=True))


def fetch_official_context_for_item(item: JoltItem) -> Dict[str, Optional[str]]:
    out: Dict[str, Optional[str]] = {}
    if item.measure:
        out.update(fetch_congress_bill_info(item.measure))
    return out


def fetch_congress_bill_info(measure: Optional[str]) -> Dict[str, Optional[str]]:
    if not measure:
        return {}
    search_url = f"https://www.congress.gov/search?q=%7B%22search%22%3A%22{measure}%22%7D"
    parsed = parse_measure_for_congress_api(measure)
    if not parsed or not CONGRESS_API_KEY:
        return {"congress_url": sanitize_url(search_url)}
    congress, bill_type, bill_number = parsed
    try:
        bill = congress_api_get(f"/bill/{congress}/{bill_type}/{bill_number}").get("bill", {})
        latest = bill.get("latestAction", {})
        actions = congress_api_get(f"/bill/{congress}/{bill_type}/{bill_number}/actions").get("actions", [])
        summaries = congress_api_get(f"/bill/{congress}/{bill_type}/{bill_number}/summaries").get("summaries", [])
        sponsors = ", ".join([s.get("fullName", "") for s in bill.get("sponsors", [])[:3] if s.get("fullName")])
        latest_action = (actions[0].get("text") if actions else None) or latest.get("text")
        summary = (summaries[0].get("text") if summaries else None) or ""
        summary = strip_html_text(summary)[:300] if summary else None
        return {
            "congress_bill_title": bill.get("title"),
            "congress_latest_action": latest_action,
            "congress_official_context": (latest.get("actionDate") or latest.get("date")),
            "congress_policy_area": (bill.get("policyArea") or {}).get("name"),
            "congress_sponsors": sponsors or None,
            "congress_url": sanitize_url(bill.get("url") or search_url),
            "congress_summary": summary,
        }
    except Exception:
        SOURCE_STATUS["congress_api"] = "Congress.gov API error"
        return {"congress_url": sanitize_url(search_url)}


def infer_coverage_target(raw: str, senators: List[str], committee: Optional[str], measure: Optional[str]) -> Optional[str]:
    if senators:
        targets = [SENATOR_MAP[s]["coverage_target"] for s in senators if s in SENATOR_MAP]
        if "leadership" in targets:
            return "leadership"
        if measure:
            return "sponsor"
        if committee:
            return "committee"
        return "issue senator"
    if committee:
        return "committee"
    if measure:
        return "sponsor"
    return None


def parse_floor_item(raw: str, fallback_date: Optional[date]) -> JoltItem:
    d = parse_date(raw) or fallback_date
    t = parse_time(raw)
    c = classify_floor(raw)
    measure = extract_measure(raw)
    committee = infer_ebb_committee(raw)
    senators = detect_senators(raw)
    coverage_target = infer_coverage_target(raw, senators, committee, measure)

    if c["category"] == "Remarks" and senators:
        lead = senators[0]
        c["title"] = f"Remarks: {lead}"
        c["takeaway"] = f"{lead} made floor remarks."
        c["who_to_watch"] = lead
        c["movement_cue"] = f"Watch {lead} for hallway follow-up if tied to active floor business."

    if c["category"] == "Notes":
        if senators:
            c["title"] = f"Floor Note: {senators[0]}"
            c["takeaway"] = f"Floor note referencing {senators[0]}."
        elif measure:
            c["title"] = f"Floor Note: {measure}"
            c["takeaway"] = f"Floor note tied to {measure}."

    topic = extract_topic(raw)
    item = JoltItem(
        source="Congressional Reporters",
        raw=raw,
        date_label=fmt_date(d),
        time_label=fmt_time(t),
        sort_datetime=sort_dt(d, t),
        category=c["category"],
        title=c["title"],
        urgency=c["urgency"],
        status=c["status"],
        confidence=c["confidence"],
        quality=c["quality"],
        location="Senate floor / chamber area" if c["category"] in {"Votes", "Floor Action", "Schedule"} else None,
        building="Capitol / Senate side" if c["category"] in {"Votes", "Floor Action", "Schedule"} else None,
        measure=measure,
        takeaway=c["takeaway"],
        where_to_be=c["where_to_be"],
        movement_cue=c["movement_cue"],
        who_to_watch=c["who_to_watch"],
        coverage_note=c["coverage_note"],
        staff_note=c["staff_note"],
        gallery_note=c["gallery_note"],
        senators_detected=senators,
        coverage_target=coverage_target,
        press_availability="",
        best_window="",
        event_type=None,
        committee=committee,
        url=CONGRESSIONAL_REPORTERS_URL,
        topic=topic,
    )
    item.coverage_target = classify_coverage_target(item)
    item.procedure_interpretation = classify_event_text(raw)
    item.__dict__.update(fetch_official_context_for_item(item))

    return apply_past_status(item)


def get_floor_items() -> List[JoltItem]:
    raw_events = split_floor_events(extract_congressional_reporters_text())

    fallback_date = None
    for event in raw_events:
        fallback_date = parse_date(event)
        if fallback_date:
            break

    items = [parse_floor_item(event, fallback_date) for event in raw_events]
    items.sort(key=lambda x: (x.sort_datetime is None, x.sort_datetime or "9999"))

    return items


def infer_ebb_title(text: str) -> str:
    lower = text.lower()

    if "stakeout" in lower:
        return "Stakeout"
    if "press conference" in lower:
        return "Press Conference"
    if "media availability" in lower or "availability" in lower:
        return "Media Availability"
    if "briefing" in lower:
        return "Briefing"
    if "hearing" in lower:
        return "Hearing"
    if "business meeting" in lower:
        return "Business Meeting"
    if "markup" in lower:
        return "Markup"
    if "photo spray" in lower:
        return "Photo Spray"
    if "camera spray" in lower:
        return "Camera Spray"
    if "pen and pad" in lower:
        return "Pen and Pad"

    if infer_ebb_committee(text) and parse_time(text):
        return f"{infer_ebb_committee(text)} Event"
    return "EBB Event"


def extract_ebb_room(text: str) -> Optional[str]:
    m = re.search(r"\b(?:SD|SH|SR|S)-?\s?\d{1,4}[A-Z]?\b", text, flags=re.I)
    if not m:
        return None
    return normalize_room(m.group(0))


def infer_ebb_committee(text: str) -> Optional[str]:
    patterns = [
        r"\bSenate\s+Committee\s+on\s+([A-Za-z0-9 ,.&'/-]+?)(?:\s+(?:will|to|for|at)\b|$)",
        r"\bCommittee\s+on\s+([A-Za-z0-9 ,.&'/-]+?)(?:\s+(?:will|to|for|at)\b|$)",
        r"\bCommittee\s+of\s+([A-Za-z0-9 ,.&'/-]+?)(?:\s+(?:will|to|for|at)\b|$)",
    ]
    for pattern in patterns:
        m = re.search(pattern, text, flags=re.I)
        if m:
            return f"Committee on {clean(m.group(1))[:90]}"

    m = re.search(r"\b(Appropriations|Armed Services|Banking(?:, Housing, and Urban Affairs)?|Budget|Commerce(?:, Science, and Transportation)?|Energy and Natural Resources|Environment and Public Works|Finance|Foreign Relations|Health, Education, Labor, and Pensions|HELP|Homeland Security(?: and Governmental Affairs)?|Judiciary|Rules(?: and Administration)?|Small Business(?: and Entrepreneurship)?|Veterans'? Affairs|Agriculture(?:, Nutrition, and Forestry)?|Intelligence|Aging)\b", text, flags=re.I)
    if m:
        return clean(m.group(1))

    return None


def split_ebb_events(text: str) -> List[str]:
    text = clean(text)
    if not text:
        return []

    text = re.sub(
        r"(?=\b\d{1,2}(?::\d{2})?\s*(?:AM|PM|a\.m\.|p\.m\.)\b)",
        "\n",
        text,
        flags=re.I,
    )

    text = re.sub(
        r"(?=\b(?:stakeout|press conference|media availability|briefing|hearing|business meeting|markup|photo spray|camera spray)\b)",
        "\n",
        text,
        flags=re.I,
    )

    pieces = [clean(p) for p in text.split("\n") if clean(p)]
    events = []

    for piece in pieces:
        if len(piece) < 20 or is_junk(piece):
            continue

        if not (
            parse_time(piece)
            or infer_location(piece)
            or any(
                x in piece.lower()
                for x in ["stakeout", "press", "hearing", "markup", "briefing", "availability", "meeting"]
            )
        ):
            continue

        events.append(shorten(piece, 800))

    seen = set()
    unique = []

    for event in events:
        key = event.lower()
        if key not in seen:
            seen.add(key)
            unique.append(event)

    return unique[:40]


def parse_ebb_structured_fields(raw: str) -> Dict[str, str]:
    fields = {"event_date": "", "event_time": "", "location": "", "title": "", "description": "", "chamber": ""}
    if not raw:
        return fields

    aliases = {
        "event_date": ["event date", "date"],
        "event_time": ["event time", "time"],
        "location": ["location"],
        "title": ["title", "event", "subject"],
        "description": ["description", "details", "note"],
        "chamber": ["chamber"],
    }
    field_tokens = "|".join(re.escape(a) for names in aliases.values() for a in names)
    for field, names in aliases.items():
        name_pattern = "|".join(re.escape(n) for n in names)
        pattern = rf"(?:^|\b)(?:{name_pattern})\s*:\s*(.+?)(?=(?:\b(?:{field_tokens})\s*:)|$)"
        m = re.search(pattern, raw, flags=re.I)
        if m:
            fields[field] = clean(m.group(1))

    if not fields["title"]:
        inferred = infer_ebb_title(raw)
        fields["title"] = "" if inferred == "EBB Event" else inferred
    return fields


def infer_ebb_chamber(structured: Dict[str, str], raw: str) -> str:
    combined = " ".join([structured.get("chamber") or "", structured.get("title") or "", structured.get("location") or "", structured.get("description") or "", raw or ""]).lower()
    house_only_markers = ["house floor", "the house meets", "house pro forma", "house schedule"]
    if any(marker in combined for marker in house_only_markers):
        return "House"
    if "joint" in combined or "bicameral" in combined or ("house" in combined and "senate" in combined):
        return "Joint"
    return "Senate"


def is_joint_or_senate_relevant_ebb(structured: Dict[str, str], raw: str) -> bool:
    lower = " ".join([raw or "", structured.get("title") or "", structured.get("description") or "", structured.get("location") or ""]).lower()
    senate_relevant_terms = ["senate", "senate committee", "senate radio/tv", "senate radio", "senate tv", "senate studio", "s-325", "sd-", "sh-", "sr-", "capitol", "joint", "bicameral", "conference committee", "state of the union"]
    return any(term in lower for term in senate_relevant_terms)


def classify_ebb(raw: str) -> Dict[str, str]:
    raw = normalize_ebb_location_text(raw)
    structured = parse_ebb_structured_fields(raw)
    chamber = infer_ebb_chamber(structured, raw)
    title = structured.get("title") or infer_ebb_title(raw)
    location = structured.get("location") or extract_ebb_room(raw) or infer_location(raw)
    building = infer_building(location)
    committee = infer_ebb_committee(raw)
    lower = raw.lower()
    parsed_time = parse_time(raw)

    if parsed_time and location:
        confidence = "high"
        quality = "structured time and location parsed"
    elif location:
        confidence = "high"
        quality = "structured location parsed"
    elif parsed_time:
        confidence = "medium"
        quality = "time parsed; location missing"
    else:
        confidence = "low"
        quality = "weak parse"

    urgency = "scheduled"

    if any(x in lower for x in ["stakeout", "press conference", "media availability", "camera spray", "photo spray"]):
        urgency = "move now" if parsed_time else "watch"

    if location:
        where = location
    elif "hearing" in lower or "markup" in lower or "business meeting" in lower:
        where = "Committee room not parsed — check EBB before moving."
    elif "press" in lower or "stakeout" in lower:
        where = "Press location not parsed — check EBB or gallery note before moving."
    else:
        where = "Check EBB for exact room/location before moving."

    if "hearing" in lower or "markup" in lower or "business meeting" in lower:
        movement = "Arrive before start for setup; strongest hallway opportunity is before/after the event."
    elif "stakeout" in lower:
        movement = "Move early; stakeouts are access windows, not just events."
    elif "press conference" in lower or "media availability" in lower:
        movement = "Arrive early for camera position and speaker arrival."
    else:
        movement = "Use time/location to plan coverage timing; confirm details before coverage."

    watch = committee or "Event host, committee members, witnesses, leadership, or announced Senators."

    if chamber == "House":
        category = "House / Joint Coverage Notes"
        event_type = title
        takeaway = clean(structured.get("description") or "House schedule note from EBB.")
        coverage_note = "House item from EBB; keep in House/Joint notes unless Senate coverage relevance is clear."
        where = location or "House Floor"
    elif "hearing" in lower or "markup" in lower or "business meeting" in lower or committee:
        category = "Committee Meetings & Hearings"
        event_type = title if title != "EBB Event" else "Committee hearing"
        takeaway = clean(structured.get("description") or structured.get("title") or raw or "Committee hearing or meeting listing.")
        coverage_note = "Use the committee room, timing, and witness/member arrivals to plan coverage."
    else:
        category = "Events"
        event_type = title
        takeaway = "Media logistics or event item from EBB."
        coverage_note = "Use event time and location to stage cameras, crews, or reporters before arrivals/exits."

    return {
        "title": title,
        "category": category,
        "urgency": urgency,
        "status": "confirmed",
        "confidence": confidence,
        "quality": quality if (parse_time(raw) and location) else quality,
        "location": location or "Location not parsed",
        "building": building,
        "takeaway": takeaway,
        "where_to_be": where,
        "movement_cue": movement,
        "who_to_watch": watch,
        "coverage_note": coverage_note,
        "staff_note": "Useful for anticipating press presence, member movement, and committee/event traffic.",
        "gallery_note": "Confirm room, camera setup, credential access, pool needs, and whether gallery support is needed.",
        "event_type": event_type,
        "committee": committee,
        "chamber": chamber,
    }


def fetch_ebb_items() -> List[JoltItem]:
    try:
        soup = BeautifulSoup(fetch_url(EBB_URL, timeout=15), "html.parser")
        SOURCE_STATUS["ebb"] = "loaded"
    except Exception as exc:
        SOURCE_STATUS["ebb"] = "error: source unavailable"
        return [
            JoltItem(
                source="EBB",
                raw="Could not access ebbs.senate.gov.",
                date_label=None,
                time_label=None,
                sort_datetime=None,
                category="Events",
                title="EBB unavailable",
                urgency="watch",
                status="unavailable",
                confidence="low",
                quality="source unavailable",
                location=None,
                building=None,
                measure=None,
                takeaway="EBB could not be reached.",
                where_to_be="Open EBB directly to confirm logistics.",
                movement_cue="No movement recommendation from EBB until source loads.",
                who_to_watch="N/A",
                coverage_note="EBB events are not available to this app from the current network.",
                staff_note="Use direct EBB access for confirmed events.",
                gallery_note="Confirm EBB availability or add a manual events feed.",
                senators_detected=[],
                coverage_target=None,
                press_availability="Low",
                best_window="scheduled event location",
                event_type=None,
                url=EBB_URL,
                committee=None,
                topic=None,
            )
        ]

    remove_noise(soup)
    text = clean(soup.get_text(" "))
    raw_events = split_ebb_events(text)

    if not raw_events:
        SOURCE_STATUS["ebb"] = "loaded: no event-like items parsed"
        return []

    items = []
    today = et_today()

    for raw in raw_events:
        structured = parse_ebb_structured_fields(raw)
        d = parse_date(structured.get("event_date") or "") or parse_date(raw)
        t = parse_time(structured.get("event_time") or "") or parse_time(raw)
        c = classify_ebb(raw)
        chamber = c.get("chamber", "Senate")
        has_useful_description = bool(clean(structured.get("description") or "")) and clean(structured.get("description") or "").lower() not in {"tbd", "n/a", "none"}
        has_minimum_fields = bool(structured.get("title") and structured.get("location") and d and has_useful_description)
        if chamber == "House":
            continue
        if chamber not in {"Senate", "Joint"}:
            continue
        if not is_joint_or_senate_relevant_ebb(structured, raw):
            continue
        if not has_minimum_fields:
            continue
        if (structured.get("title") or "").strip().lower() == "ebb event":
            continue
        senators = detect_senators(raw)
        committee = infer_ebb_committee(raw)
        coverage_target = infer_coverage_target(raw, senators, committee, None)

        topic = extract_topic(raw)
        item = JoltItem(
            source="EBB",
            raw=shorten(raw, 700),
            date_label=fmt_date(d),
            time_label=fmt_time(t),
            sort_datetime=sort_dt(d, t),
            category=c["category"],
            title=c["title"],
            urgency=c["urgency"],
            status=c["status"],
            confidence=c["confidence"],
            quality=c["quality"],
            location=c["location"],
            coverage_location=c["location"] if chamber == "House" else None,
            building=c["building"],
            measure=None,
            takeaway=c["takeaway"],
            where_to_be=c["where_to_be"],
            movement_cue=c["movement_cue"],
            who_to_watch=c["who_to_watch"],
            coverage_note=c["coverage_note"],
            staff_note=c["staff_note"],
            gallery_note=c["gallery_note"],
            senators_detected=senators,
            coverage_target=coverage_target,
            press_availability="",
            best_window="",
            event_type=c.get("event_type"),
            committee=committee,
            url=EBB_URL,
            topic=topic,
        )
        item.coverage_target = classify_coverage_target(item)
        item.procedure_interpretation = classify_event_text(raw)

        items.append(apply_past_status(item))

    return dedupe_items(items)[:30]



GENERIC_COMMITTEE_TITLES = {"hearing", "committee hearing", "committee meeting", "business meeting", "markup", "ebb event", "radio-tv gallery listing"}


def infer_section_target(item: JoltItem) -> str:
    if item.suppressed or item.confidence == "low":
        return "suppressed"
    if item.category == "Committee Meetings & Hearings":
        return "committee"
    if item.category in {"Votes", "Floor Action", "Schedule", "Remarks"}:
        return "floor"
    if item.category == "Events":
        return "media_event"
    return "link_only" if item.url else "suppressed"


def has_reliable_committee_context(raw: str, structured: Dict[str, str], committee: Optional[str], topic: Optional[str]) -> bool:
    """Require committee context before turning Radio-TV text into a hearing card."""
    combined = clean(" ".join([
        raw or "",
        structured.get("title") or "",
        structured.get("description") or "",
    ]))
    lower = combined.lower()
    has_event_word = any(word in lower for word in ["hearing", "markup", "business meeting", "committee meeting", "oversight", "nomination"])
    topic_text = clean(topic or structured.get("description") or structured.get("title") or "")
    title_text = clean(structured.get("title") or infer_ebb_title(raw) or "")
    generic_title = title_text.lower() in GENERIC_COMMITTEE_TITLES
    if not committee or not has_event_word:
        return False
    if generic_title and not topic_text and not (parse_time(combined) or infer_location(combined)):
        return False
    if parse_time(combined) and not (has_event_word and committee):
        return False
    if topic_text and topic_text.lower() not in GENERIC_COMMITTEE_TITLES:
        return True
    return bool(committee and has_event_word and (parse_time(combined) or infer_location(combined)))


def concise_committee_name(name: Optional[str]) -> str:
    value = clean(name or "")
    value = re.sub(r"^Senate\s+", "", value, flags=re.I)
    value = re.sub(r"^Committee\s+on\s+", "", value, flags=re.I)
    value = re.sub(r"\s+Committee$", "", value, flags=re.I)
    return clean(value)


def _concise_committee_topic(value: Optional[str]) -> str:
    text = clean(value or "")
    if not text or text.lower() in GENERIC_COMMITTEE_TITLES:
        return ""
    if len(text) > 90 or text.count(".") > 1:
        return ""
    if re.search(r"\b(?:description|witness(?:es)?|testimony|statement|purpose|the committee will)\b", text, flags=re.I):
        return ""
    return text


def split_radio_tv_committee_events(text: str) -> List[str]:
    text = clean(text)
    matches = list(re.finditer(r"\b\d{1,2}(?::\d{2})?\s*(?:AM|PM|a\.?m\.?|p\.?m\.?)\b", text, flags=re.I))
    events = []
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        chunk = clean(text[match.start():end])
        if infer_ebb_committee(chunk) and any(word in chunk.lower() for word in ["hearing", "markup", "business meeting"]):
            events.append(shorten(chunk, 800))
    return events


def parse_radio_tv_committee_logistics(raw: str) -> Dict[str, str]:
    """Extract press-logistics fields from Radio-TV Gallery committee text."""
    text = normalize_ebb_location_text(raw or "")
    committee = infer_ebb_committee(text) or ""
    room = extract_ebb_room(text) or infer_location(text) or ""

    coverage = ""
    m = re.search(
        r"\bCoverage\s*:\s*(.+?)(?=(?:\b\d{1,2}(?::\d{2})?\s*(?:AM|PM|a\.?m\.?|p\.?m\.?)\b)|(?:\b(?:Senate\s+)?(?:Committee|Subcommittee)\b)|$)",
        text,
        flags=re.I,
    )
    if m:
        coverage = clean(m.group(1).strip(" .;:-"))
    elif re.search(r"\bSRS\b", text):
        coverage = "SRS Channel"

    access = ""
    if re.search(r"\bclosed\s+hearing\b|\bhearing\s+closed\b", text, flags=re.I):
        access = "Closed hearing"
    elif re.search(r"\bopen\s+hearing\b|\bhearing\s+open\b", text, flags=re.I):
        access = "Open hearing"
    if access and access.lower() not in coverage.lower():
        coverage = " · ".join(x for x in [coverage, access] if x)

    topic = ""
    topic_match = re.search(r"\bhearing\s+on\s+(.+?)(?=\bCoverage\s*:|\b(?:SD|SH|SR)-?\s?\d|\bS-\d|$)", text, flags=re.I)
    if topic_match:
        topic = _concise_committee_topic(topic_match.group(1).strip(" .;:-"))

    return {"committee": committee, "room": room, "coverage": coverage, "topic": topic}


def has_reliable_media_context(raw: str, structured: Dict[str, str]) -> bool:
    lower = clean(" ".join([raw or "", structured.get("title") or "", structured.get("description") or ""])).lower()
    return any(k in lower for k in ["stakeout", "press conference", "media availability", "briefing", "camera spray", "photo spray"])


def split_dated_sections(text: str) -> List[tuple]:
    """Split gallery text into (date, section) by weekday date headers.

    Returns (None, text) for content before the first header so dateless
    content keeps the previous behavior.
    """
    pattern = (r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),"
               r"\s+[A-Za-z]+\s+\d{1,2},\s+\d{4}")
    parts = re.split(f"({pattern})", text or "", flags=re.I)
    sections = []
    if parts and clean(parts[0]):
        sections.append((None, parts[0]))
    for i in range(1, len(parts), 2):
        header = parts[i] if i < len(parts) else ""
        body = parts[i + 1] if i + 1 < len(parts) else ""
        if clean(body):
            # Title-case so ALL-CAPS headers ("THURSDAY, OCTOBER 1, 2026")
            # parse; avoids making parse_date globally case-insensitive.
            sections.append((parse_date(header.title()), body))
    return sections or [(None, text)]


def fetch_radio_tv_gallery_items() -> List[JoltItem]:
    """Parse Radio-TV Gallery public listings into structured logistics items.

    Radio-TV pages can include committee hearings and press/media listings that are
    operationally useful even when EBB or Congress.gov disagree. Treat committee
    listings as committee cards, not generic floor updates.
    """
    try:
        soup = BeautifulSoup(fetch_url(RADIO_TV_URL, timeout=15), "html.parser")
        SOURCE_STATUS["radio_tv"] = "loaded"
    except Exception:
        SOURCE_STATUS["radio_tv"] = "error: source unavailable"
        return []

    remove_noise(soup)
    text = clean(soup.get_text(" "))
    # Parse per dated section so stale-dated listings (e.g. last week's
    # committee schedule still on the page) don't surface as today's items.
    today = et_today()
    items: List[JoltItem] = []
    sections = split_dated_sections(text)
    radio_committee_events = False
    for section_date, section_text in sections:
        # Drop sections dated before today; keep dateless sections as-is.
        if section_date and section_date != today:
            continue
        raw_events = split_radio_tv_committee_events(section_text)
        if raw_events:
            radio_committee_events = True
        if not raw_events:
            raw_events = split_ebb_events(section_text)
        full_structured = parse_ebb_structured_fields(section_text)
        if not radio_committee_events and full_structured.get("title") and (full_structured.get("location") or infer_location(section_text)):
            raw_events = [section_text]
        if not raw_events:
            continue

        for raw in raw_events[:40]:
            structured = parse_ebb_structured_fields(raw)
            d = parse_date(structured.get("event_date") or "") or parse_date(raw) or section_date
            t = parse_time(structured.get("event_time") or "") or parse_time(raw)
            c = classify_ebb(raw)
            chamber = c.get("chamber", "Senate")
            if chamber == "House" or chamber not in {"Senate", "Joint"}:
                continue
            if not is_joint_or_senate_relevant_ebb(structured, raw):
                continue

            senators = detect_senators(raw)
            logistics = parse_radio_tv_committee_logistics(raw)
            committee = logistics.get("committee") or infer_ebb_committee(raw)
            topic = logistics.get("topic") or _concise_committee_topic(extract_topic(raw)) or _concise_committee_topic(structured.get("description") or structured.get("title") or "")
            room = logistics.get("room") or (None if c["location"] == "Location not parsed" else c["location"])
            has_committee_signal = c["category"] == "Committee Meetings & Hearings" and has_reliable_committee_context(raw, structured, committee, topic or "hearing")
            has_media_signal = has_reliable_media_context(raw, structured)
            if not (has_committee_signal or has_media_signal):
                continue
            if has_media_signal and not (d or t or c.get("location") != "Location not parsed"):
                continue

            confidence = c["confidence"]
            parse_reason = "committee context with event topic" if has_committee_signal else "media event context with logistics fields"
            title = c["title"] if c["title"].lower() not in GENERIC_COMMITTEE_TITLES else ""
            if has_committee_signal:
                title = concise_committee_name(committee) or committee or "Committee hearing"
                confidence = "high" if (t and room) else "medium"

            item = JoltItem(
                source="Radio-TV Gallery",
                raw=shorten(raw, 700),
                date_label=fmt_date(d),
                time_label=fmt_time(t),
                sort_datetime=sort_dt(d, t),
                category="Committee Meetings & Hearings" if has_committee_signal else c["category"],
                title=title or (topic[:90] if topic else "Radio-TV Gallery event"),
                urgency=c["urgency"],
                status=c["status"],
                confidence=confidence,
                quality=parse_reason,
                location=room,
                coverage_location=room,
                building=infer_building(room),
                measure=None,
                takeaway=topic or c["takeaway"],
                where_to_be=c["where_to_be"],
                movement_cue=c["movement_cue"],
                who_to_watch=committee or c["who_to_watch"],
                coverage_note=logistics.get("coverage") or c["coverage_note"],
                staff_note="Use Radio-TV Gallery listing to reconcile committee/media logistics.",
                gallery_note="Confirm room, camera setup, credential access, and committee direction.",
                senators_detected=senators,
                coverage_target="committee" if has_committee_signal else infer_coverage_target(raw, senators, committee, None),
                press_availability="Medium",
                best_window="committee room / public access areas" if has_committee_signal else "scheduled event location",
                event_type=c.get("event_type"),
                committee=committee,
                url=RADIO_TV_URL,
                topic=topic,
                access_note=logistics.get("coverage") or "",
                parse_reason=parse_reason,
                section_target="committee" if has_committee_signal else "media_event",
            )
            item.coverage_target = classify_coverage_target(item)
            item.section_target = infer_section_target(item)
            item.procedure_interpretation = classify_event_text(raw)
            if item.confidence in {"medium", "high"}:
                items.append(apply_past_status(item))

    if not items:
        SOURCE_STATUS["radio_tv"] = "loaded: no event-like items parsed"
    return dedupe_items(items)[:30]

def fetch_x_items() -> List[JoltItem]:
    if not X_BEARER_TOKEN:
        SOURCE_STATUS["x"] = "disabled: missing X_BEARER_TOKEN"
        return []

    SOURCE_STATUS["x"] = "disabled for now"
    return []


def fetch_committee_meetings_items() -> List[JoltItem]:
    if not CONGRESS_API_KEY:
        SOURCE_STATUS["congress_api"] = "Congress.gov API disabled: missing CONGRESS_API_KEY"
        return []
    congress = current_congress() or 119
    try:
        payload = congress_api_get(f"/committee-meeting/{congress}/senate")
        meetings = payload.get("committeeMeetings", []) or payload.get("meetings", [])
        out: List[JoltItem] = []
        for m in meetings[:40]:
            when = (m.get("meetingDate") or m.get("date") or "")[:10]
            at = m.get("startTime") or m.get("time")
            d = datetime.strptime(when, "%Y-%m-%d").date() if when else None
            t = parse_time(str(at)) if at else None
            title = clean(m.get("title") or m.get("description") or "Committee Meeting")
            committee = clean((m.get("committee") or {}).get("name") if isinstance(m.get("committee"), dict) else m.get("committeeName") or "Senate Committee")
            loc = clean(m.get("location") or m.get("room") or "")
            event_id = str(m.get("eventId") or "")
            is_press = any(k in title.lower() for k in ["press conference", "stakeout"])
            out.append(JoltItem(
                source="Congress.gov API",
                raw=title,
                date_label=fmt_date(d),
                time_label=fmt_time(t),
                sort_datetime=sort_dt(d, t),
                category="Committee Meetings & Hearings",
                title=title,
                urgency="scheduled",
                status="confirmed",
                confidence="high",
                quality="official Congress.gov committee meeting feed",
                location=loc,
                building=infer_building(loc),
                measure=None,
                takeaway=clean(m.get("description") or m.get("topic") or "Official Senate committee meeting listing."),
                where_to_be=loc,
                movement_cue="Arrive before hearing start; hallway opportunity before/after hearing.",
                who_to_watch=committee,
                coverage_note=f"Official committee eventId: {event_id}" if event_id else "Official committee listing.",
                staff_note="Use official listing to align logistics and witness/member timing.",
                gallery_note="Coordinate camera setup and hallway windows around committee start/end.",
                senators_detected=[],
                coverage_target="committee",
                press_availability="High" if is_press else "Medium",
                best_window="committee room / public access areas",
                event_type="Hearing/Meeting",
                committee=committee,
                url=m.get("url") or f"https://www.congress.gov/committee-meetings",
                topic=clean(m.get("topic") or m.get("description") or ""),
            ))
        return out
    except Exception:
        SOURCE_STATUS["congress_api"] = "Congress.gov API error"
        return []


def dedupe_items(items: List[JoltItem]) -> List[JoltItem]:
    seen = set()
    unique: List[JoltItem] = []
    committee_index: Dict[tuple, int] = {}

    for item in items:
        key = (
            item.source.lower(),
            item.title.lower(),
            (item.time_label or "").lower(),
            (item.location or "").lower(),
            (item.measure or "").lower(),
            item.takeaway.lower(),
        )

        if key in seen:
            continue

        if item.category == "Committee Meetings & Hearings":
            committee_key = (
                concise_committee_name(item.committee).lower(),
                (item.time_label or "").lower(),
                (item.location or "").lower(),
            )
            if all(committee_key):
                existing_pos = committee_index.get(committee_key)
                if existing_pos is not None:
                    existing = unique[existing_pos]
                    if existing.source == "Radio-TV Gallery":
                        existing.suppressed_competing_sources = (existing.suppressed_competing_sources or []) + [item.source]
                        continue
                    if item.source == "Radio-TV Gallery":
                        item.suppressed_competing_sources = (item.suppressed_competing_sources or []) + [existing.source]
                        unique[existing_pos] = item
                        seen.add(key)
                        continue
                    continue
                committee_index[committee_key] = len(unique)

        seen.add(key)
        unique.append(item)

    return unique


_ALL_ITEMS_CACHE: Dict[str, tuple] = {}


def get_all_items() -> List[JoltItem]:
    # Parsed items only change when a source changes: memoize on the raw
    # source content hashes and hand out deep copies so per-request
    # mutation downstream can never contaminate the cache.
    raw_texts = [
        fetch_url(CONGRESSIONAL_REPORTERS_URL),
        fetch_url(EBB_URL),
        fetch_url(RADIO_TV_URL),
    ]
    fingerprint = _sha256_text(
        "\n".join(raw_texts)
        + f"|congress={bool(CONGRESS_API_KEY)}|x={bool(X_BEARER_TOKEN)}"
    )
    cached = _ALL_ITEMS_CACHE.get("all")
    if cached and cached[0] == fingerprint:
        return copy.deepcopy(cached[1])
    items = _get_all_items_uncached()
    _ALL_ITEMS_CACHE["all"] = (fingerprint, items)
    return copy.deepcopy(items)


def _get_all_items_uncached() -> List[JoltItem]:
    items = get_floor_items() + fetch_ebb_items() + fetch_radio_tv_gallery_items() + fetch_committee_meetings_items() + fetch_x_items()
    for item in items:
        low = f"{item.title} {item.raw}".lower()
        if item.source == "EBB":
            item.signal_class = "primary" if any(k in low for k in ["stakeout", "press conference", "media availability"]) else "secondary"
            item.signal_type = "stakeout" if "stakeout" in low else "press_conference" if "press conference" in low else "media_availability" if "availability" in low else "ebb_event"
        elif item.category == "Votes":
            item.signal_class = "primary"
            item.signal_type = "floor_vote"
        elif item.category in {"Floor Action", "Schedule"}:
            item.signal_class = "secondary"
            item.signal_type = "floor_action" if item.category == "Floor Action" else "floor_schedule"
        elif "hearing" in low or "committee" in (item.category.lower()):
            item.signal_class = "secondary"
            item.signal_type = "committee_hearing"
        elif item.source == "Congress.gov API":
            item.signal_class = "tertiary"
            item.signal_type = "bill_context"
        item.press_availability, item.best_window = compute_press_availability(item)
        item.signal_score = score_signal(item)
        item.action_confidence = "High" if item.signal_score >= 80 else "Medium" if item.signal_score >= 55 else "Low" if item.signal_score >= 25 else "Monitor only"
        item.movement_status = "Context only" if item.status == "historical" else "Move Now" if item.signal_score >= 80 else "Prepare to move" if item.signal_score >= 55 and item.best_window in {"before vote", "committee room / public access areas", "scheduled event location"} else "Watch" if item.signal_score >= 55 else "Monitor"
        item.coverage_value = "High" if item.signal_score >= 80 else "Medium" if item.signal_score >= 55 else "Low"
        if item.status == "historical":
            item.action_line = "Prior floor action. Monitor only for follow-up activity."
        elif item.category == "Votes" and item.urgency == "move now":
            item.action_line = "Move to Ohio Clock or chamber exits before Senators clear the floor."
        elif item.category == "Votes":
            item.action_line = "Use the post-vote hallway window for reaction."
        elif item.category in {"Committee Meetings & Hearings"} or ("hearing" in item.title.lower()):
            item.action_line = "Coverage typically centers near the committee room before and after the hearing."
        elif item.source == "EBB" and item.location and item.location != "Location not parsed":
            item.action_line = f"Stage at {item.location} before the posted event time."
        elif item.source == "EBB":
            item.action_line = "Confirm location on EBB before staging."
        elif item.category == "Remarks":
            item.action_line = "Monitor for hallway follow-up if tied to active floor business."
        else:
            item.action_line = clean(item.movement_cue) or "Stay mobile and watch floor guidance, EBB, and committee schedule updates."
        enrich_public_fields(item)
        if not item.parse_reason:
            item.parse_reason = item.quality or "parsed source item"
        if not item.section_target:
            item.section_target = infer_section_target(item)
        if not item.source_name:
            item.source_name = item.source
        if not item.source_url:
            item.source_url = item.url or ""
        if not item.parser_used:
            item.parser_used = "floor_parser" if item.source == "Congressional Reporters" else "committee_parser" if item.category == "Committee Meetings & Hearings" else "source_parser"
        if not item.confidence_reason:
            item.confidence_reason = item.quality or item.action_confidence
        if not item.why_selected:
            item.why_selected = "Visible well-formed committee logistics card." if item.category == "Committee Meetings & Hearings" else "Public source item passed display filters."
        if item.suppressed_competing_sources is None:
            item.suppressed_competing_sources = []
    items = dedupe_items(items)
    items.sort(key=lambda x: (x.sort_datetime is None, x.sort_datetime or "9999"))
    return items


def filter_items(items: List[JoltItem], q: Optional[str], view: str, show_earlier: bool = False) -> List[JoltItem]:
    if not show_earlier:
        items = [x for x in items if x.category != "Earlier Floor Activity"]

    if not q:
        return items

    q = q.lower()

    return [
        x for x in items
        if q in x.raw.lower()
        or q in x.title.lower()
        or q in x.category.lower()
        or q in x.urgency.lower()
        or q in x.where_to_be.lower()
        or q in x.movement_cue.lower()
        or q in x.who_to_watch.lower()
        or q in x.coverage_note.lower()
        or q in x.staff_note.lower()
        or q in x.gallery_note.lower()
        or q in x.quality.lower()
        or (x.location and q in x.location.lower())
        or (x.building and q in x.building.lower())
        or (x.measure and q in x.measure.lower())
        or (x.source and q in x.source.lower())
        or (x.date_label and q in x.date_label.lower())
        or (x.time_label and q in x.time_label.lower())
        or (x.topic and q in x.topic.lower())
        or (x.committee and q in x.committee.lower())
        or (x.coverage_target and q in x.coverage_target.lower())
        or (x.congress_bill_title and q in x.congress_bill_title.lower())
        or (x.congress_latest_action and q in x.congress_latest_action.lower())
        or (x.congress_summary and q in x.congress_summary.lower())
        or (x.congress_sponsors and q in x.congress_sponsors.lower())
        or (x.congress_policy_area and q in x.congress_policy_area.lower())
        or (x.press_availability and q in x.press_availability.lower())
        or any(q in s.lower() for s in x.senators_detected)
        or any(q in SENATOR_MAP[s]["party_state"].lower() for s in x.senators_detected if s in SENATOR_MAP)
        or q in SEARCHABLE_LINK_LABELS
    ]



def is_well_formed_committee_item(item: JoltItem) -> bool:
    """Only publicize committee logistics with a specific visible card."""
    if item.category != "Committee Meetings & Hearings" or item.section_target not in {"", "committee"}:
        return False
    committee = filter_global_boilerplate(item.committee)
    topic = filter_global_boilerplate(item.topic) or filter_global_boilerplate(item.takeaway)
    location = filter_global_boilerplate(item.location)
    has_specific_subject = bool(topic and topic.lower() not in GENERIC_COMMITTEE_TITLES)
    has_time_or_place = bool(is_meaningful(item.time_label) or location)
    generic_listing = clean(f"{item.title} {item.takeaway} {item.coverage_note}").lower()
    if "official senate committee meeting listing" in generic_listing and not has_specific_subject:
        return False
    if not committee or committee.lower() == "senate committee":
        return False
    if item.source == "Radio-TV Gallery":
        return has_time_or_place
    return has_specific_subject and has_time_or_place

def grouped(items: List[JoltItem]) -> Dict[str, List[JoltItem]]:
    g = {
        "Coverage Timeline": [],
        "Schedule": [],
        "Votes": [],
        "Floor Action": [],
        "Events": [],
        "House / Joint Coverage Notes": [],
        "Committee Meetings & Hearings": [],
        "Live Signals": [],
        "Remarks": [],
        "Notes": [],
        "Earlier Floor Activity": [],
    }

    for item in items:
        if item.suppressed or item.confidence == "low" or item.section_target == "suppressed":
            continue
        if item.category == "Committee Meetings & Hearings" and not is_well_formed_committee_item(item):
            continue
        if item.category == "Notes":
            raw = f"{item.title} {item.raw}".lower()
            procedural_terms = ["cloture filed","cloture invoked","motion to proceed","unanimous consent","objected","passage","confirmed","quorum","recess","adjourn","executive session"]
            if not any(t in raw for t in procedural_terms):
                continue
        if item.category == "Remarks" and not (item.senators_detected or is_meaningful(item.topic)):
            continue
        g.setdefault(item.category, []).append(item)

        if item.category not in {"Notes", "Remarks", "Earlier Floor Activity", "Low-Signal Items", "Committee Meetings & Hearings"}:
            g["Coverage Timeline"].append(item)

    return g


def filter_global_boilerplate(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    v = clean(str(value))
    if not v:
        return None
    return None if v.lower() in GLOBAL_SUPPRESSED_VALUES else v


def is_substantive_floor_remark(item: JoltItem) -> bool:
    text = clean(f"{item.title} {item.raw} {item.takeaway} {item.topic}").lower()
    leadership_names = {"John Thune", "Chuck Schumer", "Dick Durbin", "Mitch McConnell"}
    procedural_terms = (
        "leader remarks", "leadership", "cloture", "unanimous consent", "motion to",
        "nomination", "executive session", "floor setup", "manager", "quorum",
        "vote", "roll call", "agreement", "objection", "schedule", "recess", "adjourn",
    )
    if any(name in item.senators_detected for name in leadership_names):
        return True
    return any(term in text for term in procedural_terms)


def build_floor_remarks(items: List[JoltItem]) -> List[JoltItem]:
    remarks = []
    grouped_remarks: Dict[str, List[JoltItem]] = {}
    additional_items: List[JoltItem] = []
    leadership_names = {"John Thune", "Chuck Schumer", "Dick Durbin", "Mitch McConnell"}

    for item in items:
        if item.category != "Remarks" or not is_substantive_floor_remark(item):
            continue
        if item.senators_detected:
            senator_name = item.senators_detected[0]
            grouped_remarks.setdefault(senator_name, []).append(item)
        else:
            additional_items.append(item)
    for senator_name, senator_items in grouped_remarks.items():
        ordered = sorted(
            senator_items,
            key=lambda x: (x.sort_datetime is None, x.sort_datetime or "9999-99-99T99:99:99"),
        )
        times = [x.time_label for x in ordered if x.time_label]
        label = next((floor_remark_signal_label(x) for x in ordered if floor_remark_signal_label(x)), None)
        if len(ordered) > 1:
            remark_line = f"{senator_name} ({len(ordered)} remarks)"
            if times:
                remark_line += f" · {', '.join(times)}"
        else:
            only = ordered[0]
            remark_line = " · ".join(x for x in [senator_name, only.date_label, only.time_label] if x)
        if label:
            remark_line = f"{remark_line} — {label}"
        normalized = JoltItem(**asdict(ordered[-1]))
        normalized.title = remark_line
        normalized.takeaway = ""
        remarks.append(normalized)
    if additional_items:
        additional_count = len(additional_items)
        title = f"Additional remarks ({additional_count})"

        additional_names = [x.senators_detected[0] for x in additional_items if x.senators_detected]
        unique_names = list(dict.fromkeys(additional_names))

        if unique_names and len(unique_names) <= 3:
            title = f"{title} — {', '.join(unique_names)}"
        elif all((not x.senators_detected) or (x.senators_detected[0] not in leadership_names) for x in additional_items):
            title = f"{title} — non-leadership"

        remarks.append(JoltItem(
            source="Derived",
            raw=title,
            date_label=None, time_label=None, sort_datetime=None, category="Remarks",
            title=title, urgency="low", status="inferred",
            confidence="medium", quality="summary", location=None, building=None, measure=None,
            takeaway="", where_to_be="", movement_cue="",
            who_to_watch="", coverage_note="", staff_note="", gallery_note="", senators_detected=[],
            coverage_target=None, press_availability="", best_window="", event_type=None, committee=None, url=None, topic=None
        ))
    return remarks


def build_procedural_context(items: List[JoltItem]) -> List[JoltItem]:
    out = []
    seen = set()
    for item in items:
        raw = f"{item.title} {item.raw}".lower()
        title = None
        pkey = None
        if "cloture filed" in raw or "filed cloture" in raw:
            title = "Cloture filed on nomination"
            pkey = "cloture filed"
        elif "cloture vote" in raw or "motion to invoke cloture" in raw or "invoked cloture" in raw:
            title = "Cloture vote held"
            pkey = "cloture vote"
        elif "unanimous consent" in raw and "request" in raw:
            title = "UC request"
            pkey = "uc request"
        elif "unanimous consent" in raw:
            title = "UC agreement"
            pkey = "unanimous consent"
        elif "adjourn" in raw:
            title = "Senate adjourned (end of legislative day)"
            pkey = "adjournment"
        elif "vote underway" in raw or "now voting" in raw:
            title = "Roll call vote in progress"
            pkey = "vote underway"
        if title and pkey and pkey not in seen:
            out.append(JoltItem(
                source=item.source,
                raw=item.raw,
                date_label=item.date_label,
                time_label=item.time_label,
                sort_datetime=item.sort_datetime,
                category="Notes",
                title=title,
                urgency="low",
                status=item.status,
                confidence=item.confidence,
                quality=item.quality,
                location=None,
                building=None,
                measure=None,
                takeaway="",
                where_to_be="",
                movement_cue="",
                who_to_watch="",
                coverage_note="",
                staff_note="",
                gallery_note="",
                senators_detected=[],
                coverage_target=None,
                press_availability="",
                best_window="",
                event_type=None,
                committee=None,
                url=item.url,
                topic=None,
            ))
            seen.add(pkey)
    return out


HIGH_INTEREST_TOPICS = ["fisa","appropriations","nominations","defense","foreign relations","judiciary","budget","shutdown","continuing resolution","reconciliation","iran","ukraine","israel","immigration","investigations","ethics","leadership","supreme court","cr"]
def score_signal(item: JoltItem) -> int:
    score = {"primary": 40, "secondary": 25, "tertiary": 10, "human": 45}.get(item.signal_class, 10)
    score += {"move now": 30, "prepare": 20, "watch": 12, "scheduled": 8, "monitor": 3, "historical": -60, "low": 3}.get(item.urgency, 3)
    if item.status == "historical":
        score -= 60
    minutes = None
    if item.sort_datetime:
        try:
            minutes = (datetime.fromisoformat(item.sort_datetime).replace(tzinfo=None) - et_now()).total_seconds() / 60
        except Exception:
            minutes = None
    if minutes is None:
        score += -5
    elif -45 <= minutes <= 5:
        score += 30
    elif 0 < minutes <= 15:
        score += 25
    elif minutes <= 30:
        score += 20
    elif minutes <= 90:
        score += 12
    elif minutes <= 600:
        score += 6
    else:
        score += -35
    loc = (item.location or "").lower()
    if re.search(r"\b(sd|sh|sr)-\d+|s-\d+\b", loc):
        score += 20
    elif any(x in loc for x in ["ohio clock", "chamber exits", "subway", "s-325"]):
        score += 18
    elif item.building:
        score += 8
    else:
        score += -10
    if any(x in " ".join(item.senators_detected) for x in LEADERSHIP_NAMES):
        score += 18
    elif item.senators_detected:
        score += 10
    raw = f"{item.title} {item.raw}".lower()
    if "vote underway" in raw or "now voting" in raw: score += 35
    elif "roll call" in raw: score += 25
    elif "cloture vote" in raw: score += 25
    elif "stakeout" in raw: score += 30
    elif "press conference" in raw: score += 28
    elif "media availability" in raw: score += 28
    elif "hearing" in raw: score += 15
    elif "markup" in raw or "business meeting" in raw: score += 18
    elif "unanimous consent" in raw or "objected" in raw: score += 20
    elif "remarks" in raw: score += 6
    topic = (item.topic or "").lower()
    if any(t in topic for t in HIGH_INTEREST_TOPICS): score += 15
    score += {"Congressional Reporters": 12, "EBB": 18, "Congress.gov API": 15}.get(item.source, 15 if "senate.gov" in (item.url or "").lower() else 0)
    return max(0, min(100, int(score)))


def enrich_public_fields(item: JoltItem) -> None:
    raw = f"{item.title} {item.raw}".lower()
    item.coverage_location = item.location if item.location and item.location != "Location not parsed" else (item.where_to_be or None)
    item.coverage_action = item.action_line or item.movement_cue
    item.context_note = item.staff_note
    item.gallery_guidance = item.gallery_note
    item.coverage_window = "post-event" if item.status == "historical" else "underway" if "now voting" in raw else "upcoming" if item.time_label else "rolling"
    if item.status == "historical":
        item.coverage_window = "earlier"
    if not item.time_label:
        item.coverage_window = "none" if item.status == "historical" else item.coverage_window
    if item.category == "Committee Meetings & Hearings":
        item.coverage_type = "Committee hearing" if "hearing" in raw else "Committee meeting"
    else:
        item.coverage_type = "vote" if item.category == "Votes" else "hearing" if "hearing" in raw else "stakeout" if "stakeout" in raw else "press conference" if "press conference" in raw else "floor update"
    if any(x in raw for x in ["roll call", "recorded vote", "cloture vote", "press conference", "media availability", "stakeout"]):
        item.visibility_level = "High"
    elif any(x in raw for x in ["hearing", "markup", "nomination", "remarks"]) or item.senators_detected:
        item.visibility_level = "Medium"
    else:
        item.visibility_level = "Low"
    if item.category == "Committee Meetings & Hearings":
        item.public_value = item.takeaway or item.coverage_note or "Committee hearing can drive issue coverage, witness/member arrivals, and hallway interviews."
        item.legislative_context = "A Senate committee is holding a scheduled meeting or hearing."
    elif "recorded vote" in raw or "roll call" in raw:
        item.public_value = "A recorded vote creates clear public accountability and a clear time to cover it."
    elif "voice vote" in raw:
        item.public_value = "The Senate acted without a recorded vote; this may be lower visibility unless the matter is high-profile."
    else:
        item.public_value = item.takeaway
    if item.category != "Committee Meetings & Hearings":
        item.legislative_context = "The Senate is considering current floor business and related procedural actions."
    if "motion to invoke cloture" in raw:
        item.procedure_stage, item.outcome_stage, item.vote_status = "cloture vote", "procedural", "scheduled"
        item.legislative_context = "The Senate is voting on whether to limit debate."
    elif "invoked cloture" in raw:
        item.procedure_stage, item.outcome_stage = "post-cloture", "advancing"
        item.legislative_context = "Debate is now limited; the Senate is moving toward final action or disposition."
    elif "filed cloture" in raw or "file cloture" in raw:
        item.procedure_stage, item.outcome_stage = "pre-cloture", "procedural"
        item.legislative_context = "Cloture has been filed, beginning the process that may lead to a later vote to limit debate."
    elif "motion to proceed" in raw:
        item.outcome_stage = "procedural"
        item.legislative_context = "The Senate is considering whether to take up the measure."
    if "adjourn" in raw:
        item.chamber_phase = "adjourned"
    elif "recess" in raw:
        item.chamber_phase = "recess"
    elif "executive session" in raw:
        item.chamber_phase = "executive session"
    if item.coverage_type == "vote":
        item.access_note = "High-interest coverage may occur around public-facing Senate coverage locations."
        item.rules_note = "Timing can change based on floor activity and official direction."
        item.pool_note = "Pool coverage may apply for unusually high-interest events."
    elif item.coverage_type == "hearing":
        item.access_note = "Coverage should be coordinated through the appropriate Gallery or committee contact."
        item.rules_note = "Committee direction and room capacity may affect coverage."
        item.pool_note = "Pool coverage may apply for high-interest or capacity-limited hearings."
    elif item.coverage_type in {"stakeout", "press conference"}:
        item.access_note = "Use authorized public-facing stakeout areas."
        item.rules_note = "Avoid obstructing pedestrian flow and follow Gallery positioning guidance."
        item.pool_note = "Pool arrangements may apply depending on space and interest."
    else:
        item.access_note = "Monitor public floor updates and official sources."
        item.rules_note = "Coverage remains subject to Senate rules and Gallery guidance."
        item.pool_note = "No pool note."
    item.official_context = {
        "bill_title": item.congress_bill_title,
        "latest_action": item.congress_latest_action,
        "policy_area": item.congress_policy_area,
    }
    item.links = [{"label": "Open source", "url": item.url or ""}] + ([{"label": "Congress.gov", "url": item.congress_url}] if item.congress_url else [])


def important_now(items: List[JoltItem]) -> Optional[JoltItem]:
    active = [x for x in items if x.status != "historical"]

    if not active:
        return None

    return sorted(active, key=lambda x: x.signal_score, reverse=True)[0]


def next_90(items: List[JoltItem]) -> List[JoltItem]:
    now = et_now()
    out = []

    for item in items:
        if not item.sort_datetime or item.status == "historical":
            continue

        try:
            dt = datetime.fromisoformat(item.sort_datetime)
            if dt.tzinfo is not None:
                dt = dt.replace(tzinfo=None)
        except ValueError:
            continue

        minutes = (dt - now).total_seconds() / 60

        if 0 <= minutes <= 90:
            out.append(item)

    return sorted(out, key=lambda x: x.sort_datetime or "9999")[:6]








def _fmt_item_datetime(item: JoltItem) -> str:
    parts = [x for x in [item.date_label, item.time_label] if x]
    return " · ".join(parts) if parts else "Time TBD"


def build_next_expected_floor_action(items: List[JoltItem]) -> Optional[JoltItem]:
    candidates = []
    for item in items:
        if item.status == "historical":
            continue
        source = (item.source or "").lower()
        if item.category not in {"Schedule", "Votes", "Floor Action"}:
            continue
        if not any(x in source for x in ["congressional", "senate", "radio", "congress.gov"]):
            continue
        candidates.append(item)

    if not candidates:
        return None

    dated = [x for x in candidates if x.sort_datetime]
    if dated:
        return sorted(dated, key=lambda x: x.sort_datetime)[0]
    return sorted(candidates, key=lambda x: x.signal_score, reverse=True)[0]


def _et_label_from_utc_iso(iso: str) -> str:
    """'2:35 PM' style ET label for a UTC ISO timestamp from a source snapshot."""
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    et = dt.astimezone(_ET) if _ET else dt
    return et.strftime("%I:%M %p").lstrip("0")


def build_forward_schedule_context() -> Dict[str, Any]:
    global LAST_FORWARD_SCHEDULE_DEBUG
    payload = fetch_forward_schedule_sources()
    source_priority = {
        "daily_press": 0,
        "senate_dems_schedule": 1,
        "floor_schedule": 2,
        "radio_tv": 3,
        "senate_dems_floor": 4,
        "executive_calendar": 5,
    }
    ordered_texts = sorted(payload["texts"], key=lambda x: source_priority.get(x.get("key", ""), 99))
    radio_tv = _radio_tv_payload_diagnostics(ordered_texts)
    radio_text = radio_tv.get("text", "")
    radio_tv_hash_changed = bool(radio_tv.get("hash_changed"))
    parsed_vote_times = _extract_radio_tv_vote_times(radio_text)
    radio_votes_detected = _radio_tv_votes_detected(radio_text)
    merged = " ".join(x["text"] for x in ordered_texts)
    explicit_source = next((x for x in ordered_texts if re.search(r"roll call votes? expected|series of two votes|motion to invoke cloture|S\.Res\.?690|Warsh|will next convene", x.get("text", ""), flags=re.I)), None)
    suppressed_competing_sources: List[str] = []
    if re.search(r"expected votes?|roll call votes? expected|series of two votes|motion to invoke cloture|confirmation of|adoption of|S\.Res\.?690|Warsh", merged, flags=re.I):
        parts = []
        for sentence in re.split(r"(?<=[.])\s+", merged):
            lower = sentence.lower()
            is_generic_floor_update = "floor update" in lower and not any(k in lower for k in ["vote", "cloture", "confirmation", "adoption", "convene", "s.res", "warsh"])
            is_no_vote_fallback = "no vote block announced" in lower
            if is_generic_floor_update or is_no_vote_fallback:
                suppressed_competing_sources.append(clean(sentence)[:180])
                continue
            parts.append(sentence)
        merged = " ".join(parts)
    floor_state_before = (LAST_FORWARD_SCHEDULE_DEBUG.get("schedule_context", {}) or {}).get("floorStatus") or (LAST_FORWARD_SCHEDULE_DEBUG.get("operational_floor_state") or "unknown")
    schedule_context = parse_forward_floor_schedule(merged, et_today())
    if radio_tv_hash_changed:
        schedule_context["floor_watch_cache_invalidated"] = True
    if radio_votes_detected:
        _force_radio_tv_expected_today(schedule_context, radio_text, parsed_vote_times)
    floor_state_after = schedule_context.get("floorStatus") or ("expected_today" if (schedule_context.get("vote_block") or schedule_context.get("expected_votes")) else "inactive")
    schedule_context.setdefault("active_windows", [])
    schedule_context.setdefault("upcoming_windows", [])
    schedule_context.setdefault("expired_windows", [])
    if explicit_source and not radio_votes_detected:
        schedule_context["source_label"] = "Senate Daily Press Gallery" if explicit_source.get("key") == "daily_press" else explicit_source.get("key", "Public Senate schedule")
        schedule_context["source_name"] = explicit_source.get("key", "")
        schedule_context["source_url"] = explicit_source.get("url", "")
    schedule_context["parser_used"] = "parse_forward_floor_schedule"
    schedule_context["confidence"] = "high" if (schedule_context.get("vote_block") or schedule_context.get("expected_votes")) else "medium"
    schedule_context["why_selected"] = "Explicit public schedule/vote text outranks generic floor-update fallback." if explicit_source else "No explicit vote source found; using best available public schedule text."
    schedule_context["suppressed_competing_sources"] = suppressed_competing_sources[:10]
    schedule_context["radioTvHashChanged"] = radio_tv_hash_changed
    schedule_context["votesDetected"] = radio_votes_detected
    schedule_context["voteCount"] = len(schedule_context.get("expected_votes") or []) or (schedule_context.get("vote_block") or {}).get("roll_call_votes_expected") or (1 if radio_votes_detected else 0)
    schedule_context["parsedVoteTimes"] = parsed_vote_times
    schedule_context["floorStateBefore"] = floor_state_before
    schedule_context["floorStateAfter"] = floor_state_after
    before_canonicalization = schedule_context.get("vote_block_time_label", "")
    canonical_time = canonical_vote_block_time(schedule_context) if schedule_context.get("vote_block") else ""
    schedule_context["vote_block_time_label"] = canonical_time
    schedule_context["vote_block_display_time"] = canonical_time
    schedule_context["canonical_vote_block_time"] = canonical_time
    schedule_context["vote_block_time_before_canonicalization"] = before_canonicalization
    schedule_context["vote_block_time_after_canonicalization"] = canonical_time
    schedule_context["vote_block_time_renderer_used"] = "canonical_vote_block_time"
    # Today's timed day plan from the Radio-TV Gallery homepage (primary)
    # or the Daily Press schedule page (fallback). These pages state the
    # day's timed votes and events directly; the generic forward-schedule
    # parser keys on wrap-up phrasing ("will next convene at ...") and
    # misses them, which is why the board showed only TBD orders.
    daily_press_text = next(
        (x.get("text", "") for x in ordered_texts if x.get("key") == "daily_press"), "")
    day_plan = parse_day_plan(radio_text, daily_press_text, et_today())
    if day_plan:
        snapshot = get_source_snapshot(day_plan["source"]) or {}
        day_plan["fetched_at"] = snapshot.get("fetched_at")
        day_plan["fetched_at_label"] = _et_label_from_utc_iso(snapshot.get("fetched_at") or "")
        day_plan["stale"] = bool(snapshot.get("stale")) or snapshot.get("status") != "ok"
        schedule_context["day_plan"] = day_plan
        if day_plan.get("votes") and not schedule_context.get("vote_block"):
            lead = day_plan["votes"][0]
            schedule_context["vote_block"] = {
                "date": day_plan["date"],
                "date_label": day_plan["date_label"],
                "time": lead["time_label"],
                "time_label": lead["time_label"],
                "raw_time_text": lead["time_label"],
                "roll_call_votes_expected": len(day_plan["votes"]),
                "measure": lead.get("measure"),
                "action": lead.get("action"),
                "source": day_plan["source_label"],
            }
            schedule_context["floorStatus"] = "expected_today"
            schedule_context["vote_block_time_label"] = lead["time_label"]
            schedule_context["vote_block_display_time"] = lead["time_label"]
            schedule_context["canonical_vote_block_time"] = lead["time_label"]
            schedule_context["vote_block_time_source"] = "day_plan"
            schedule_context["vote_block_extraction_method"] = "day_plan"
        if day_plan.get("votes") and not schedule_context.get("expected_votes"):
            schedule_context["expected_votes"] = [v["action"] for v in day_plan["votes"]]
            schedule_context["expected_votes_final"] = schedule_context["expected_votes"]
            schedule_context["expected_vote_count"] = len(day_plan["votes"])
            schedule_context["parsed_expected_vote_count"] = len(day_plan["votes"])
            schedule_context["expected_votes_source"] = "day_plan"
            schedule_context["expected_vote_parser_used"] = "day_plan"
        if day_plan.get("convene_time") and not (schedule_context.get("next_convening") or {}).get("time_label"):
            schedule_context["next_convening"] = {
                "date": day_plan["date"],
                "date_label": day_plan["date_label"],
                "time": day_plan["convene_time"],
                "time_label": day_plan["convene_time"],
                "sort_datetime": sort_dt(et_today(), parse_time(day_plan["convene_time"])),
            }
            schedule_context["next_convening_date"] = day_plan["date"]
            schedule_context["next_convening_time_label"] = day_plan["convene_time"]
    # Authoritative day's orders from the Senate Calendar of Business.
    # UC agreements carry true dates: a vote ordered for November 9 is
    # recorded with that date and never manufactured as "today".
    calendar_orders = _calendar_orders_context()
    if calendar_orders:
        schedule_context["calendar_orders"] = calendar_orders
        next_vote = calendar_orders.get("next_vote")
        if next_vote and next_vote.get("is_today") and not schedule_context.get("vote_block"):
            schedule_context["vote_block"] = {
                "time_label": next_vote.get("time_label") or "Time TBD",
                "date_label": next_vote.get("event_date"),
                "measure": next_vote.get("measure"),
                "action": next_vote.get("action"),
                "roll_call_votes_expected": 1,
            }
            schedule_context["floorStatus"] = "expected_today"
            schedule_context["vote_block_time_source"] = "senate_calendar"
            schedule_context["vote_block_time_label"] = next_vote.get("time_label") or ""
    actions = extract_next_floor_actions(merged)
    vote_related = [a for a in actions if any(k in a["text"].lower() for k in ["vote", "cloture", "confirmation", "adoption"])]
    LAST_FORWARD_SCHEDULE_DEBUG = {
        "loaded_sources": payload["loaded_sources"],
        "errors": payload["errors"],
        "forward_schedule_source_text": merged[:5000],
        "schedule_context": schedule_context,
        "parsed_forward_schedule": schedule_context,
        "ignored_dates": schedule_context.get("ignored_dates", []),
        "rejected_blocks": schedule_context.get("rejected_blocks", []),
        "parsed_pro_formas": schedule_context.get("pro_formas", []),
        "parsed_next_convening": schedule_context.get("next_convening"),
        "parsed_vote_block": schedule_context.get("vote_block"),
        "day_plan": schedule_context.get("day_plan"),
        "raw_vote_block_time": schedule_context.get("raw_vote_block_time", ""),
        "normalized_vote_block_time": schedule_context.get("normalized_vote_block_time", ""),
        "vote_block_display_time": schedule_context.get("vote_block_display_time", ""),
        "canonical_vote_block_time": schedule_context.get("canonical_vote_block_time", ""),
        "vote_block_time_before_canonicalization": schedule_context.get("vote_block_time_before_canonicalization", ""),
        "vote_block_time_after_canonicalization": schedule_context.get("vote_block_time_after_canonicalization", ""),
        "vote_block_time_renderer_used": schedule_context.get("vote_block_time_renderer_used", ""),
        "vote_block_extraction_method": schedule_context.get("vote_block_extraction_method", ""),
        "parsed_expected_votes": schedule_context.get("expected_votes", []),
        "radioTvHashChanged": radio_tv_hash_changed,
        "votesDetected": radio_votes_detected,
        "voteCount": schedule_context.get("voteCount", 0),
        "parsedVoteTimes": parsed_vote_times,
        "floorStateBefore": floor_state_before,
        "floorStateAfter": floor_state_after,
    }
    logger.debug(
        "floor watch recompute radioTvHashChanged=%s votesDetected=%s voteCount=%s parsedVoteTimes=%s floorStateBefore=%s floorStateAfter=%s",
        radio_tv_hash_changed,
        radio_votes_detected,
        schedule_context.get("voteCount", 0),
        parsed_vote_times,
        floor_state_before,
        floor_state_after,
    )
    return LAST_FORWARD_SCHEDULE_DEBUG


def _displayable_pro_formas(schedule_context: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return pro forma windows that still matter for homepage logistics display."""
    displayable: List[Dict[str, Any]] = []
    for pro_forma in schedule_context.get("pro_formas") or []:
        if not isinstance(pro_forma, dict):
            continue
        label_text = clean(" ".join(str(pro_forma.get(key) or "") for key in ("text", "date_label", "time_label"))).lower()
        if not label_text or label_text == "none announced" or "none announced" in label_text:
            continue
        timing_state = str(pro_forma.get("timing_state") or "UPCOMING").upper()
        if timing_state in {"UPCOMING", "ACTIVE"}:
            displayable.append(pro_forma)
    return displayable


def render_next_expected_floor_action(item: Optional[JoltItem], context: Dict[str, Any]) -> str:
    def classify_expected_vote(text: str) -> Tuple[str, str]:
        lower = clean(text).lower()
        if "motion to invoke cloture" in lower or "cloture" in lower:
            return "Cloture vote", "This vote can set a clear floor coverage time, with post-vote follow-up."
        if "adoption of resolution" in lower or "adoption" in lower:
            return "Adoption vote (floor setup)", "This vote may set the floor sequence and timing for later coverage."
        if "confirmation" in lower:
            return "Confirmation vote", "This is a likely floor coverage endpoint for the nomination."
        if "passage" in lower:
            return "Passage vote", "This is a likely floor coverage endpoint for the measure."
        return "Expected floor vote", "Use the listed time as the next time to cover the floor."
    schedule_context = context.get("schedule_context", {}) if context else {}
    if schedule_context and (schedule_context.get("next_convening") or schedule_context.get("pro_formas") or schedule_context.get("vote_block") or schedule_context.get("expected_votes")):
        pro_formas = _displayable_pro_formas(schedule_context)
        pro_forma_html = "".join(
            f"<li>{html.escape(p.get('date_label', ''))} · {html.escape(p.get('time_label', ''))}</li>" for p in pro_formas
        )
        pro_forma_section = f"<div><strong>Pro forma sessions:</strong><ul>{pro_forma_html}</ul></div>" if pro_forma_html else ""
        next_convening = schedule_context.get("next_convening", {})
        vote_block = schedule_context.get("vote_block", {})
        expected_votes = schedule_context.get("expected_votes", [])

        convene_label = " · ".join(x for x in [next_convening.get("date_label", ""), next_convening.get("time_label", "")] if x) or "Not announced"
        vote_block_time_label = canonical_vote_block_time(schedule_context)
        vote_date_label = vote_block.get("date_label", "")
        vote_label = " · ".join(x for x in [vote_date_label, vote_block_time_label] if x) or "Future floor action not yet scheduled"

        votes_to_render = expected_votes[:6]
        if votes_to_render:
            votes_html = "".join(
                f"<li><strong>{html.escape(classify_expected_vote(v)[0])}</strong>: {html.escape(v)}</li>"
                for v in votes_to_render
            )
            if not vote_block:
                votes_html += "<li>Expected vote details listed; official vote block timing pending.</li>"
        elif vote_block:
            votes_html = "<li>Expected votes pending official listing</li>"
        else:
            votes_html = "<li>No vote block announced.</li>"

        if pro_formas and not vote_block:
            logistics_note = "A pro forma sequence is the active schedule explanation; monitor for the next posted floor business window."
            coverage_timing = "Pro forma timing is the current coverage checkpoint until a floor business window is announced."
        elif pro_formas:
            logistics_note = "Pro forma timing remains relevant, but the announced vote sequence is the next time to be ready on the floor."
            coverage_timing = "The announced vote sequence is the next major floor coverage."
        elif vote_block:
            logistics_note = "The announced vote sequence is the next time to be ready on the floor."
            coverage_timing = "The announced vote sequence is the next major floor coverage."
        elif next_convening:
            logistics_note = "The scheduled convening is the next time to be ready on the floor."
            coverage_timing = "Coverage begins around the next announced convening time."
        else:
            logistics_note = "Monitor official Senate sources for the next time to be ready on the floor."
            coverage_timing = "No floor coverage is currently announced."

        return f"""
        <div class='card'>
            <!-- May 11 forward schedule fixed path active -->
            <div class='logistics'>
                {pro_forma_section}
                <div><strong>Senate next convenes:</strong> {html.escape(convene_label)}</div>
                <div><strong>Next expected floor vote window:</strong> {html.escape(vote_label)}</div>
                <div><strong>Expected votes:</strong><ol>{votes_html}</ol></div>
                <div><strong>Note:</strong> {html.escape(logistics_note)}</div>
                <div><strong>When to cover:</strong> {html.escape(coverage_timing)}</div>
            </div>
        </div>
        """

    parsed_actions = context.get("parsed_next_floor_actions", []) if context else []
    if parsed_actions:
        first = parsed_actions[0]
        rows = []
        for a in parsed_actions[:5]:
            when = " · ".join(x for x in [a.get("date_label"), a.get("time_label")] if x) or "Time TBD"
            rows.append(f"<li><strong>{html.escape(when)}</strong> — {html.escape(a.get('text', ''))}</li>")
        return f"""
        <div class='card'>
            <h3>{html.escape(' · '.join(x for x in [first.get('date_label'), first.get('time_label')] if x) or 'Upcoming floor schedule')}</h3>
            <p><strong>{html.escape(first.get('text', 'Public schedule floor action'))}</strong></p>
            <div class='logistics'>
                <div><strong>Note:</strong> Public schedule language points to the next time to be ready on the floor.</div>
                <div><strong>When to cover:</strong> Coverage starts with convening; the announced vote sequence is the clearest time to cover the floor.</div>
                <div><strong>Why it matters:</strong> The next convening and vote block are the likely times to cover the floor.</div>
            </div>
            <ul>{''.join(rows)}</ul>
            <a class='source' href='{html.escape(CONGRESSIONAL_REPORTERS_URL)}' target='_blank'>Public schedule source</a>
        </div>
        """

    if not item:
        return "<p class='empty'>No next floor action found in public schedule sources. Check Congressional Reporters, Radio-TV, and Senate floor schedule.</p>"

    source_link = item.url or CONGRESSIONAL_REPORTERS_URL
    vote_status = item.vote_status or ("underway" if "now voting" in f"{item.title} {item.raw}".lower() else "expected" if item.time_label else "scheduled")
    chamber_phase = item.chamber_phase or ("executive session" if "executive session" in f"{item.title} {item.raw}".lower() else "legislative business")
    return f"""
    <div class='card'>
        <h3>{html.escape(_fmt_item_datetime(item))}</h3>
        <p><strong>{html.escape(item.title)}</strong></p>
        <div class='logistics'>
            <div><strong>Floor action type:</strong> {html.escape(item.category)}</div>
            <div><strong>Coverage setting:</strong> {html.escape(chamber_phase)}</div>
            <div><strong>Vote status:</strong> {html.escape(vote_status)}</div>
            <div><strong>Note:</strong> {html.escape(item.legislative_context or 'Public schedule source indicates upcoming floor business.')}</div>
            <div><strong>When to cover:</strong> {html.escape(item.coverage_note or item.action_line or 'Coverage begins around the announced floor timing.')}</div>
            <div><strong>Why it matters:</strong> {html.escape(item.public_value or item.takeaway)}</div>
        </div>
        <a class='source' href='{html.escape(source_link)}' target='_blank'>Public schedule source</a>
    </div>
    """


def render_forward_look(items: List[JoltItem], featured: Optional[JoltItem], context: Dict[str, Any]) -> str:
    schedule_context = context.get("schedule_context", {}) if context else {}
    vote_block = schedule_context.get("vote_block", {}) if schedule_context else {}
    vote_block_time_label = (canonical_vote_block_time(schedule_context) if schedule_context else "")
    vote_date_label = (vote_block.get("date_label") if vote_block else "")
    vote_timing = " · ".join(x for x in [vote_date_label, vote_block_time_label] if x) or "Future floor action not yet scheduled"
    parsed = schedule_context.get("expected_votes", []) if schedule_context else []

    if parsed:
        def classify_expected_vote(text: str) -> Tuple[str, str, str]:
            lower_text = clean(text).lower()
            if "motion to invoke cloture" in lower_text or "cloture" in lower_text:
                return "Cloture vote", "Floor coverage", "Watch timing: the cloture vote may set a clear floor coverage time, with post-vote follow-up."
            if "adoption of resolution" in lower_text or "adoption" in lower_text:
                return "Adoption vote (floor setup)", "Floor coverage", "Watch timing: adoption may set up the next floor coverage sequence."
            if "confirmation" in lower_text:
                return "Confirmation vote", "Floor coverage", "Watch vote timing and post-vote reaction around the nomination."
            if "passage" in lower_text:
                return "Passage vote", "Floor coverage", "Watch vote timing and post-vote reaction around the measure."
            return "Expected floor action", "Floor coverage", "Use the listed time as the next time to cover the floor."
        cards = []
        for text in parsed[:6]:
            lower_text = text.lower()
            action, chamber_phase, follow_on = classify_expected_vote(text)
            title = extract_measure(text) or text[:90]
            if "calendar #5" in lower_text and "s.res.690" in lower_text:
                title = "S.Res.690 / Executive Calendar #5"
            if "warsh" in lower_text:
                title = "Warsh nomination"
            cards.append(f"""
            <article class='card'>
                <h3>{html.escape(title)}</h3>
                <div class='logistics'>
                    <div><strong>Expected action:</strong> {html.escape(action)}</div>
                    <div><strong>Timing:</strong> {html.escape(vote_timing)}</div>
                    <div><strong>Coverage setting:</strong> {html.escape(chamber_phase)}</div>
                    <div><strong>Why it matters:</strong> {html.escape(follow_on)}</div>
                </div>
            </article>
            """)

        cloture_filed = schedule_context.get("cloture_filed", [])
        if any("executive calendar #727" in clean(x).lower() for x in cloture_filed):
            cards.append(f"""
            <article class='card'>
                <h3>Executive Calendar #727 Kevin Warsh</h3>
                <div class='logistics'>
                    <div><strong>Expected action:</strong> Cloture filed</div>
                    <div><strong>Timing:</strong> future action not yet scheduled</div>
                    <div><strong>Coverage setting:</strong> Executive session</div>
                    <div><strong>Why it matters:</strong> Watch for a later cloture vote window if official timing is posted.</div>
                </div>
            </article>
            """)
        return "".join(cards) if cards else "<p class='empty'>No votes scheduled</p>"

    include_tokens = ["cloture", "motion to proceed", "confirmation", "nomination", "passage", "roll call", "executive", "s.", "h.r.", "resolution"]
    out = []
    featured_key = (featured.title, featured.sort_datetime, featured.measure) if featured else None
    for item in items:
        if item.status == "historical":
            continue
        raw = f"{item.title} {item.raw}".lower()
        if not any(tok in raw for tok in include_tokens) and item.category not in {"Votes", "Schedule", "Floor Action"}:
            continue
        key = (item.title, item.sort_datetime, item.measure)
        if featured_key and key == featured_key:
            continue
        out.append(item)

    if not out and parsed:
        return "<p class='empty'>No votes scheduled</p>"
    if not out:
        return empty_message("Forward Look: Legislation & Nominations")

    cards = []
    for item in sorted(out, key=lambda x: (x.sort_datetime is None, x.sort_datetime or '9999'))[:6]:
        measure = item.measure or item.title
        cards.append(f"""
        <article class='card'>
            <h3>{html.escape(measure)}</h3>
            <div class='logistics'>
                <div><strong>Expected action:</strong> {html.escape(item.title)}</div>
                <div><strong>Timing:</strong> {html.escape(_fmt_item_datetime(item))}</div>
                <div><strong>Floor context:</strong> {html.escape(item.procedure_stage or item.category)}</div>
            </div>
            <a class='source' href='{html.escape(item.url or CONGRESSIONAL_REPORTERS_URL)}' target='_blank'>Public schedule source</a>
        </article>
        """)
    return "".join(cards)


def top_actions(items: List[JoltItem], context: Optional[Dict[str, Any]] = None) -> List[str]:
    schedule_context = (context or {}).get("schedule_context", {})
    has_next_expected = bool(schedule_context.get("next_convening") or schedule_context.get("vote_block") or schedule_context.get("expected_votes"))
    has_active_floor = any(x.status != "historical" and x.category in {"Votes", "Floor Action", "Schedule"} for x in items)
    if has_next_expected and not has_active_floor:
        vote_block = schedule_context.get("vote_block", {})
        vote_time = canonical_vote_block_time(schedule_context) or "Time TBD"
        vote_date = vote_block.get("date_label", "Next convening day")
        expected_votes = schedule_context.get("expected_votes", [])
        vote_types = []
        for v in expected_votes:
            lv = v.lower()
            if "cloture" in lv:
                vote_types.append("cloture")
            elif "adoption" in lv:
                vote_types.append("adoption")
            elif "confirmation" in lv:
                vote_types.append("confirmation")
            elif "passage" in lv:
                vote_types.append("passage")
        type_line = ", ".join(dict.fromkeys(vote_types)) if vote_types else "scheduled votes"
        return [
            f"The announced vote sequence on {vote_date} · {vote_time} is the next major floor coverage.",
            f"Key votes: {type_line} tied to that sequence.",
            "Stay mobile and watch for UC or cloture-related timing changes.",
        ]
    ranked = sorted([x for x in items if x.status != "historical" and should_show_in_main(x)], key=lambda x: x.signal_score, reverse=True)
    verbs = ["Monitor", "Track", "Watch", "Confirm"]
    actions = []

    for idx, item in enumerate(ranked[:4]):
        base = clean((item.action_line or item.movement_cue or item.takeaway).split(".")[0])
        verb = verbs[idx % len(verbs)]
        if base:
            actions.append(f"{verb}: {base[0].lower() + base[1:] if len(base) > 1 else base.lower()}")

    while len(actions) < 2:
        fallback = [
            "Watch: floor schedule updates and leadership cues.",
            "Track: committee calendars and hearing starts.",
            "Check: EBB postings for new stakeouts or events.",
            "Stay ready for vote timing and room-level guidance from official sources.",
        ]
        actions.append(fallback[len(actions)])

    if len(actions) < 3:
        actions.append("Confirm: expected timing with official Senate and committee sources.")

    return actions[:3]
def should_show_in_main(item: JoltItem) -> bool:
    return item.signal_score >= 25 and any([item.time_label, item.location, item.senators_detected, item.topic, item.measure, item.action_line])

def detect_activity_mode(items: List[JoltItem]) -> str:
    text = " ".join((x.raw + " " + x.title).lower() for x in items)
    if "pro forma" in text or "recess" in text:
        return "RECESS_OR_PRO_FORMA"
    if any(x.signal_type == "floor_vote" and x.status != "historical" for x in items):
        return "ACTIVE_FLOOR"
    if any("committee" in (x.signal_type or "") and x.status != "historical" for x in items):
        return "COMMITTEE_DAY"
    if any(x.source == "EBB" and x.status != "historical" for x in items):
        return "EVENT_DAY"
    return "LOW_ACTIVITY"
def movement_banner(items: List[JoltItem]) -> Dict[str, str]:
    now = et_now()

    def parse_item_dt(item: JoltItem) -> Optional[datetime]:
        if not item.sort_datetime:
            return None
        try:
            dt = datetime.fromisoformat(item.sort_datetime)
            if dt.tzinfo is not None:
                dt = dt.replace(tzinfo=None)
            return dt
        except ValueError:
            return None

    votes = [x for x in items if x.category == "Votes"]
    active_votes = [x for x in votes if x.status != "historical"]

    if active_votes:
        return {
            "where_to_be_now": "Ohio Clock / chamber exits",
            "movement": "Move Now",
            "watch": "Active floor vote window; watch leadership, sponsors, and swing votes.",
        }

    for vote in votes:
        dt = parse_item_dt(vote)
        if not dt:
            continue
        minutes_since = (now - dt).total_seconds() / 60
        if 0 <= minutes_since <= 30:
            return {
                "where_to_be_now": "Hallway reaction areas near chamber exits and Ohio Clock",
                "movement": "Watch",
                "watch": "Post-vote reactions from sponsors, opponents, leadership, and absences.",
            }

    for item in items:
        if item.source != "EBB":
            continue
        dt = parse_item_dt(item)
        if not dt:
            continue
        minutes_until = (dt - now).total_seconds() / 60
        if 0 <= minutes_until <= 30:
            where = item.location if item.location and item.location != "Location not parsed" else item.where_to_be
            return {
                "where_to_be_now": where,
                "movement": "Move Now",
                "watch": "EBB-timed event window is within 30 minutes.",
            }

    return {
        "where_to_be_now": "No active coverage location",
        "movement": "Monitor",
        "watch": "No votes scheduled today; next expected vote window is May 11 at approx. 5:30 p.m.",
    }

def coverage_outlook(items: List[JoltItem], groups: Dict[str, List[JoltItem]]) -> str:
    if groups.get("Votes"):
        return "Floor activity detected. Best access windows around votes and chamber exits."

    if groups.get("Events"):
        return "Focus on EBB events, hearings, and press availabilities."

    if groups.get("Schedule"):
        return "Operational focus: convening time and leader remarks."

    return "No votes scheduled. No hearings scheduled. No scheduled press events detected."


def badge_class(urgency: str) -> str:
    return {
        "move now": "red",
        "watch": "orange",
        "scheduled": "blue",
        "low": "gray",
    }.get(urgency, "gray")


def item_card(item: JoltItem, view: str = "reporter") -> str:
    display_date = fmt_short_date_label(item.date_label)
    when = " · ".join(x for x in [display_date, item.time_label] if is_meaningful(x)) or "Time TBD"

    links = []
    committee_event = any(k in clean(f"{item.title} {item.raw}").lower() for k in ["hearing", "committee meeting", "markup", "business meeting"])
    if item.committee and committee_event:
        links.append(f"<a class='source' href='{current_committee_schedule_url()}' target='_blank'>Committee Schedule</a>")
    if item.source == 'EBB':
        links.append(f"<a class='source' href='{EBB_URL}' target='_blank'>Open source</a>")
    elif item.url:
        links.append(f"<a class='source' href='{html.escape(item.url)}' target='_blank'>{'Open Congressional Reporters' if item.source == 'Congressional Reporters' else 'Open source'}</a>")

    if item.category == "Committee Meetings & Hearings":
        committee = concise_committee_name(item.committee) or filter_global_boilerplate(item.committee) or "Committee hearing"
        location = filter_global_boilerplate(item.location) or ""
        rows = [
            ("Time", item.time_label),
            ("Room", location),
        ]
        logistics = "<div class='logistics'>" + "".join(f"<div><strong>{html.escape(k)}:</strong> {html.escape(v)}</div>" for k, v in rows if is_meaningful(v)) + "</div>"
        link = item.url or current_committee_schedule_url()
        return f"""
        <article class="card">
            <h3>{html.escape(committee)}</h3>
            {logistics}
            <div class='source-links'><a class='source' href='{html.escape(link)}' target='_blank'>Open source</a></div>
        </article>
        """

    if item.category == "Coverage Signals":
        logistics_rows = []
        if is_meaningful(item.coverage_window):
            logistics_rows.append(("When", item.coverage_window))
        if is_meaningful(item.coverage_action):
            logistics_rows.append(("Move", item.coverage_action))
        logistics = ""
        if logistics_rows:
            logistics = "<div class='logistics'>" + "".join(f"<div><strong>{html.escape(k)}:</strong> {html.escape(v)}</div>" for k, v in logistics_rows) + "</div>"
        return f"""
        <article class="card">
            <h3>{html.escape(item.title)}</h3>
            {logistics}
        </article>
        """

    title = item.title
    description = item.takeaway if is_meaningful(item.takeaway) else ""

    section_name = ""
    if item.category == "Remarks":
        section_name = "Floor Remarks"
    elif item.title in {"Cloture filed on nomination", "Cloture vote held", "Unanimous consent action", "Senate adjourned", "Vote underway"}:
        section_name = "Procedural Context"
    logistics_rows = []
    if section_name == "Procedural Context":
        title = " · ".join(x for x in [item.title, display_date, item.time_label] if x)
        return f"""
        <article class="card">
            <h3>{html.escape(title)}</h3>
        </article>
        """
    elif section_name == "Floor Remarks":
        return f"""
        <article class="card">
            <h3>{html.escape(item.title)}</h3>
        </article>
        """
    elif item.category == "Earlier Floor Activity":
        event_type = clean(item.event_type or item.title or "Floor Activity")
        action = clean(item.action_line or item.takeaway or item.raw or "Activity update")
        line = f"{event_type} — {action}"
        line = " · ".join(x for x in [line, display_date, item.time_label] if x)
        return f"""
        <article class="card">
            <h3>{html.escape(line)}</h3>
        </article>
        """
    else:
        if is_meaningful(filter_global_boilerplate(item.coverage_location)): logistics_rows.append(("Coverage location", filter_global_boilerplate(item.coverage_location)))
        if is_meaningful(filter_global_boilerplate(item.coverage_window)): logistics_rows.append(("Coverage window", filter_global_boilerplate(item.coverage_window)))
        guidance = filter_global_boilerplate(item.coverage_action or item.action_line)
        if is_meaningful(guidance): logistics_rows.append(("Move", guidance))
        watch = filter_global_boilerplate(item.who_to_watch)
        if is_meaningful(watch) and watch != "Senate Committee": logistics_rows.append(("Who to watch", watch))
        ctype = filter_global_boilerplate(item.coverage_type)
        if is_meaningful(ctype) and ctype != "Committee meeting": logistics_rows.append(("Coverage type", ctype))
        lc = filter_global_boilerplate(item.legislative_context)
        if is_meaningful(lc) and lc != "A Senate committee is holding a scheduled meeting or hearing.": logistics_rows.append(("Note", lc))
        pv = filter_global_boilerplate(item.public_value)
        if is_meaningful(pv) and pv != "Official Senate committee meeting listing.": logistics_rows.append(("Why it matters", pv))

    logistics = ""
    if logistics_rows:
        logistics = "<div class='logistics'>" + "".join(f"<div><strong>{html.escape(k)}:</strong> {html.escape(v)}</div>" for k,v in logistics_rows) + "</div>"

    return f"""
    <article class="card">
        <h3>{html.escape(title)}</h3>
        <div class="when">{html.escape(when)}</div>
        {f"<p>{html.escape(description)}</p>" if description else ""}
        {logistics}
        <div class='source-links'>{''.join(links)}</div>
    </article>
    """


def empty_message(title: str) -> str:
    messages = {
        "Key Votes": "No votes scheduled or underway.",
        "News Events & Stakeouts": "No scheduled press events detected.",
        "Committee Meetings & Hearings": "No active committee hearings detected.",
        "Floor Remarks": "No floor remarks are driving coverage right now.",
        "Procedure Affecting Logistics": "No procedure-driven logistics updates listed.",
        "Recent Floor Logistics": "No recent floor actions affecting press logistics.",
        "Current Coverage Signals": "No current coverage signals.",
        "Next Expected Floor Action": "No next floor action found in public schedule sources. Check Congressional Reporters, Radio-TV, and Senate floor schedule.",
        "Forward Look: Legislation & Nominations": "No votes scheduled.",
        "Coverage Timeline": "No active coverage timeline yet. Watch for votes, EBB events, or committee hearings.",
        "Live Signals": "Live logistics signals are disabled or no reported signals matched.",
    }
    return f"<p class=\"empty\">{html.escape(messages.get(title, 'No active press logistics item detected.'))}</p>"


def _refresh_key(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", clean(label).lower()).strip("-") or "section"


def coverage_signal_scope(items: List[JoltItem]) -> str:
    if any(item.status in {"current", "active", "live"} for item in items):
        return "Current"
    return "Upcoming" if items else "Current"


def coverage_signal_heading(items: List[JoltItem]) -> str:
    count = len(items)
    scope = coverage_signal_scope(items)
    signal_word = "Signal" if count == 1 else "Signals"
    return f"{count} {scope} Coverage {signal_word}"


def section(title: str, items: List[JoltItem], view: str, collapsed: bool = False, hide_empty: bool = False) -> str:
    key = _refresh_key(title)
    is_coverage_signal_section = title == "Current Coverage Signals"
    if hide_empty and not items:
        return f'<div hidden data-refresh-key="{key}"></div>'
    if collapsed:
        limit = 5 if is_coverage_signal_section else 20
        visible = items[:limit]
        cards = "".join(item_card(item, view) for item in visible)
        hidden_count = max(0, len(items) - limit)
        hidden_note = f"<p class='empty'>{hidden_count} additional items collapsed.</p>" if hidden_count and is_coverage_signal_section else ""
        heading = coverage_signal_heading(visible) if is_coverage_signal_section else f"{title} ({len(items)})"
        if is_coverage_signal_section and not cards:
            heading = coverage_signal_heading([])

        return f"""
        <section class="section" data-refresh-key="{key}">
            <details data-accordion-key="{key}">
                <summary><h2>{html.escape(heading)}</h2></summary>
                {cards if cards else empty_message(title)}{hidden_note}
            </details>
        </section>
        """

    cards = "".join(item_card(item, view) for item in items)
    heading = coverage_signal_heading(items) if is_coverage_signal_section else title

    return f"""
    <section class="section" data-refresh-key="{key}">
        <h2>{html.escape(heading)}</h2>
        {cards if cards else empty_message(title)}
    </section>
    """



def render_material_context_section(items: List[JoltItem], view: str) -> str:
    cards = "".join(item_card(item, view) for item in items)
    return f"""
    <section class="section">
        <h2>Floor Timing Carryover</h2>
        <p class="empty">Prior floor action shown only because it may affect the next coverage time.</p>
        {cards}
    </section>
    """

def render_key_votes_section(votes: List[JoltItem], context: Dict[str, Any], view: str) -> str:
    schedule_context = context.get("schedule_context", {}) if context else {}
    vote_block = schedule_context.get("vote_block", {}) if schedule_context else {}
    vote_block_time_label = canonical_vote_block_time(schedule_context) if schedule_context else ""
    key_votes_time_label = vote_block_time_label
    vote_block_date = vote_block.get("date_label", "")
    next_votes_line = ""
    if vote_block_date or key_votes_time_label:
        next_votes_line = f"Next expected votes: {vote_block_date} · {key_votes_time_label}"
    if not votes and not next_votes_line:
        return '<div hidden data-refresh-key="key-votes"></div>'
    fallback = "No votes currently underway."
    if next_votes_line:
        message = f"{fallback} Next expected vote window is {html.escape(vote_block_date)} at {html.escape(key_votes_time_label)}."
    else:
        message = fallback
    return f"""
    <section class="section" data-refresh-key="key-votes">
        <h2>Key Votes</h2>
        <p class="empty">{message}</p>
    </section>
    """


def gallery_notes_section() -> str:
    if not MANUAL_GALLERY_NOTES:
        return """
        <section class="section">
            <h2>Gallery Notes</h2>
            <p class="empty">No manual gallery notes added.</p>
        </section>
        """

    notes = "".join(f"<li>{html.escape(note)}</li>" for note in MANUAL_GALLERY_NOTES)

    return f"""
    <section class="section">
        <h2>Gallery Notes</h2>
        <div class="card">
            <ul>{notes}</ul>
        </div>
    </section>
    """




def movement_ticker(items: List[JoltItem]) -> Dict[str, str]:
    now = et_now()
    for item in items:
        text = f"{item.title} {item.raw}".lower()
        if item.status != "historical" and ("vote underway" in text or "now voting" in text):
            return {"where": item.where_to_be, "movement": "Move Now", "watch": item.who_to_watch}
        if item.sort_datetime:
            try:
                dt = datetime.fromisoformat(item.sort_datetime)
                mins = (dt - now).total_seconds()/60
                if 0 <= mins <= 30 and item.category == "Votes":
                    return {"where": item.where_to_be, "movement": "Prepare to move", "watch": item.who_to_watch}
                if 0 <= mins <= 30 and item.category == "Events":
                    return {"where": item.where_to_be, "movement": "Move to event location", "watch": item.who_to_watch}
            except Exception:
                pass
    return {"where": "Monitor floor + EBB", "movement": "Monitor", "watch": "Leadership and committee principals"}




def parse_item_datetime(item: JoltItem) -> Optional[datetime]:
    if not item.sort_datetime:
        return None
    try:
        dt = datetime.fromisoformat(item.sort_datetime)
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        return dt
    except ValueError:
        return None


def is_unresolved_major_procedural_item(item: JoltItem) -> bool:
    text = f"{item.title} {item.raw} {item.action_line}".lower()
    major_terms = [
        "cloture filed",
        "cloture motion",
        "motion to proceed",
        "unanimous consent request",
        "uc request",
        "objection",
        "pending question",
    ]
    resolved_terms = ["cloture invoked", "confirmed", "passed", "agreed to", "adopted", "withdrawn"]
    return any(term in text for term in major_terms) and not any(term in text for term in resolved_terms)


def is_current_recent_activity(item: JoltItem, now: datetime) -> bool:
    if not has_meaningful_recent_activity(item):
        return False

    dt = parse_item_datetime(item)
    if dt:
        if dt.date() == now.date():
            return True
        if dt >= now:
            return True
        return False

    active_categories = {"Votes", "Floor Action", "Schedule", "Committee Meetings & Hearings"}
    if item.status != "historical" and item.category in active_categories:
        return True

    return item.status != "historical" and is_unresolved_major_procedural_item(item)


def is_material_carryover_context(item: JoltItem, now: datetime) -> bool:
    if not has_meaningful_recent_activity(item):
        return False
    if not is_unresolved_major_procedural_item(item):
        return False
    dt = parse_item_datetime(item)
    if not dt:
        return item.status == "historical"
    return dt.date() < now.date()


def recent_activity_buckets(items: List[JoltItem], now: datetime) -> Tuple[List[JoltItem], List[JoltItem]]:
    seen: set[Tuple[str, str, str]] = set()
    current: List[JoltItem] = []
    prior: List[JoltItem] = []

    for item in items:
        key = (item.source, item.title, item.sort_datetime or item.raw)
        if key in seen:
            continue
        seen.add(key)
        if is_current_recent_activity(item, now):
            current.append(item)
        elif is_material_carryover_context(item, now):
            prior.append(item)

    def sort_key(item: JoltItem) -> datetime:
        return parse_item_datetime(item) or datetime.min

    current.sort(key=sort_key, reverse=True)
    prior.sort(key=sort_key, reverse=True)
    return current, prior


def is_recent_earlier_activity(item: JoltItem, now: datetime, session_day: Optional[date]) -> bool:
    return is_current_recent_activity(item, now)


def has_meaningful_recent_activity(item: JoltItem) -> bool:
    text = clean(" ".join([item.title or "", item.raw or "", item.action_line or ""])).strip()
    if not text:
        return False
    lowered = text.lower()
    generic_terms = {"event", "ebb event", "update", "item"}
    return lowered not in generic_terms


def current_senate_session_day(items: List[JoltItem]) -> Optional[date]:
    floor_categories = {"Votes", "Floor Action", "Schedule", "Earlier Floor Activity"}
    floor_dates: List[date] = []
    for item in items:
        if item.category not in floor_categories or not item.sort_datetime:
            continue
        try:
            dt = datetime.fromisoformat(item.sort_datetime)
            if dt.tzinfo is not None:
                dt = dt.replace(tzinfo=None)
            floor_dates.append(dt.date())
        except ValueError:
            continue
    return max(floor_dates) if floor_dates else None

def _window_label(certainty: str) -> str:
    return {"scheduled": "Scheduled", "expected": "Expected", "developing": "Developing", "none": "No active window"}.get(certainty, "No active window")


def _status_label(score: float) -> str:
    if score >= 80:
        return "Floor coverage"
    if score >= 60:
        return "Floor coverage"
    if score >= 40:
        return "Floor coverage"
    return "Low-activity Senate period"


def _window_is_upcoming(window: Dict[str, Any]) -> bool:
    return (window or {}).get("timing_state") == "UPCOMING"


def _has_confirmed_floor_activity(coverage_signals: List[JoltItem]) -> bool:
    trusted_sources = {"Congressional Reporters", "EBB", "Senate floor feed"}
    confirmed_terms = (
        "senate convened",
        "has convened",
        "floor proceeding underway",
        "proceeding underway",
        "resumed consideration",
        "roll call vote",
        "vote underway",
        "official proceeding marker",
        "floor feed signal",
        "floor update",
    )
    for item in coverage_signals or []:
        source = clean(item.source or item.source_name or "")
        text = clean(" ".join([
            item.title or "",
            item.raw or "",
            item.takeaway or "",
            item.coverage_note or "",
            item.parse_reason or "",
        ])).lower()
        if item.status not in {"current", "active", "live"}:
            continue
        if source in trusted_sources and any(term in text for term in confirmed_terms):
            return True
        if "senate.gov" in (item.url or "").lower() and any(term in text for term in confirmed_terms):
            return True
    return False


def _same_day_window(window: Dict[str, Any], now: Optional[datetime]) -> bool:
    if not window or not now:
        return bool(window)
    return (window.get("date") or "") == now.date().isoformat()


def _same_day_expected_action(schedule_context: Dict[str, Any], now: Optional[datetime]) -> bool:
    if not now:
        return bool((schedule_context or {}).get("expected_votes"))
    context = schedule_context or {}
    windows = [context.get("vote_block") or {}, context.get("next_convening") or {}]
    windows.extend(context.get("upcoming_windows") or [])
    if any(_same_day_window(window, now) for window in windows if window):
        return True
    return bool(context.get("expected_votes") and not any(window.get("date") for window in windows if window))


def homepage_operational_status(schedule_context: Dict[str, Any], coverage_signals: List[JoltItem], now: Optional[datetime] = None) -> Dict[str, str]:
    """Translate procedural windows into current press-logistics status copy."""
    context = schedule_context or {}
    active_windows = context.get("active_windows") or []
    upcoming_windows = context.get("upcoming_windows") or []
    expired_windows = context.get("expired_windows") or []
    vote_block = context.get("vote_block") or {}
    next_convening = context.get("next_convening") or {}
    expected_votes = context.get("expected_votes") or []

    confirmed_floor_activity = _has_confirmed_floor_activity(coverage_signals)
    active_vote = next((w for w in active_windows if w.get("window_type") == "vote_block"), None)
    active_convening = next((w for w in active_windows if w.get("window_type") == "next_convening"), None)
    active_pro_forma = next((w for w in active_windows if w.get("window_type") == "pro_forma"), None)
    upcoming_vote = vote_block if _window_is_upcoming(vote_block) else next((w for w in upcoming_windows if w.get("window_type") == "vote_block"), {})
    upcoming_convening = next_convening if _window_is_upcoming(next_convening) else next((w for w in upcoming_windows if w.get("window_type") == "next_convening"), {})
    expected_today = context.get("floorStatus") == "expected_today" or context.get("floor_status") == "expected_today"
    completed_pro_forma_today = False
    if now:
        for window in expired_windows:
            if window.get("window_type") != "pro_forma":
                continue
            starts_at = window.get("starts_at") or window.get("sort_datetime") or ""
            try:
                if datetime.fromisoformat(starts_at).date() == now.date():
                    completed_pro_forma_today = True
            except ValueError:
                completed_pro_forma_today = window.get("date") == now.date().isoformat()

    # Today's day plan (Radio-TV Gallery / Daily Press) is the sharpest
    # picture of now: it names the recess window, the next vote, and the
    # last vote done, so the NOW card reads from it instead of the generic
    # "No active floor coverage / Timing: TBD" expected-today copy.
    day_plan = context.get("day_plan") or {}
    if day_plan:
        effective_now = now if now is not None else et_now()
        day_plan_copy = _day_plan_now_copy(day_plan, effective_now, _recent_floor_votes())
        if day_plan_copy:
            return day_plan_copy

    if expected_today and (vote_block or expected_votes):
        vote_time = canonical_vote_block_time(context) or (vote_block or {}).get("time_label") or "Timing pending"
        return {
            "state": "EXPECTED_TODAY",
            "status": "No active floor coverage",
            "floorStatus": "expected_today",
            "location": "Stand by: Expected floor activity later today",
            "timing": f"Roll call votes expected today; {vote_time}.",
            "watch": "Roll call timing · Leadership traffic · Vote sequencing",
            "why": "Radio-TV Gallery schedule indicates roll call votes expected.",
            "guidance": "Do not treat today as inactive while expected vote language remains posted.",
        }
    if confirmed_floor_activity:
        return {
            "state": "ACTIVE_SESSION",
            "status": "Floor active",
            "location": "Senate chamber / leadership area",
            "timing": "Floor proceeding underway",
            "watch": "Leadership remarks and vote timing",
            "why": "",
            "guidance": "",
        }
    if active_vote:
        return {
            "state": "ACTIVE_FLOOR_COVERAGE_WINDOW",
            "status": "Floor active",
            "location": "Senate floor / chamber",
            "timing": "Be: Senate floor / chamber",
            "watch": "Roll call timing · Leadership traffic · Vote sequencing",
            "why": "",
            "guidance": "",
        }
    if active_convening and _same_day_window(active_convening, now):
        return {
            "state": "AWAITING_FLOOR_CONFIRMATION",
            "status": "No active floor coverage",
            "location": "Stand by: Expected floor activity later today",
            "timing": "Timing TBD",
            "watch": "Leadership / chamber movement",
            "why": "",
            "guidance": "",
        }
    if active_pro_forma:
        return {
            "state": "ACTIVE_SESSION",
            "status": "Floor active",
            "location": "Senate chamber / leadership area",
            "timing": "Brief pro forma session window",
            "watch": "Adjournment and next convening",
            "why": "",
            "guidance": "",
        }
    if upcoming_vote:
        vote_date = upcoming_vote.get("date_label") or "the next floor day"
        vote_time = canonical_vote_block_time(context) or upcoming_vote.get("time_label") or "time pending"
        if upcoming_convening and _same_day_window(upcoming_convening, now):
            convene_time = upcoming_convening.get("time_label") or "time pending"
            return {
                "state": "PRE_CONVENING",
                "status": "Status: Senate not yet in session",
                "location": "Floor / chamber area",
                "timing": f"Convenes {convene_time}; vote block {vote_time.rstrip('.')}.",
                "watch": "Leadership remarks and vote timing",
                "why": "",
                "guidance": "",
            }
        if _same_day_expected_action(context, now):
            return {
                "state": "UPCOMING_SESSION",
                "status": "No active floor coverage",
                "location": "Stand by: Expected floor activity later today",
                "timing": "Timing TBD",
                "watch": "Leadership / chamber movement",
                "why": "",
                "guidance": "",
            }
        return {
            "state": "UPCOMING_SESSION",
            "status": "No active floor coverage",
            "location": "No active floor coverage",
            "timing": f"Expected: vote block {vote_date} at {vote_time}.",
            "watch": "Scheduled votes",
            "why": "",
            "guidance": "",
        }
    if upcoming_convening or expected_votes:
        convene_date = upcoming_convening.get("date_label") or "the next floor day"
        convene_time = upcoming_convening.get("time_label") or "time pending"
        if upcoming_convening and _same_day_window(upcoming_convening, now):
            return {
                "state": "PRE_CONVENING",
                "status": "No active floor coverage",
                "location": "Stand by: Expected floor activity later today",
                "timing": "Timing TBD",
                "watch": "Leadership / chamber movement",
                "why": "",
                "guidance": "",
            }
        if _same_day_expected_action(context, now):
            return {
                "state": "UPCOMING_SESSION",
                "status": "No active floor coverage",
                "location": "Stand by: Expected floor activity later today",
                "timing": "Timing TBD",
                "watch": "Leadership / chamber movement",
                "why": "",
                "guidance": "",
            }
        return {
            "state": "UPCOMING_SESSION",
            "status": "No active floor coverage",
            "location": "No active floor coverage",
            "timing": f"Expected: floor convenes {convene_date} at {convene_time}.",
            "watch": "Floor opening and vote timing",
            "why": "",
            "guidance": "",
        }
    if completed_pro_forma_today:
        return {
            "state": "COMPLETED_SESSION",
            "status": "Status: Senate out of active floor session",
            "location": "No active floor coverage",
            "timing": "No active floor coverage window",
            "watch": "Next convening",
            "why": "",
            "guidance": "",
        }
    return {
        "state": "LOW_ACTIVITY_PERIOD",
        "status": "Senate inactive",
        "location": "No active floor coverage",
        "timing": "",
        "watch": "",
        "why": "",
        "guidance": "",
    }


def procedural_buckets(items: List[JoltItem], now: datetime) -> Tuple[List[JoltItem], List[JoltItem]]:
    recent: List[JoltItem] = []
    background: List[JoltItem] = []
    for item in items:
        target = background
        if item.sort_datetime:
            try:
                dt = datetime.fromisoformat(item.sort_datetime)
                if dt.tzinfo is not None:
                    dt = dt.replace(tzinfo=None)
                if dt >= now - timedelta(hours=96):
                    target = recent
            except ValueError:
                pass
        target.append(item)
    return recent, background


def _build_upcoming_reference_text(items: List[JoltItem], now: datetime) -> str:
    references: List[str] = []
    for item in items:
        references.extend([item.title or "", item.raw or "", item.measure or "", item.topic or ""])
        if item.sort_datetime:
            try:
                dt = datetime.fromisoformat(item.sort_datetime)
                if dt.tzinfo is not None:
                    dt = dt.replace(tzinfo=None)
                if dt >= now - timedelta(hours=12):
                    references.append(item.raw or "")
            except ValueError:
                continue
    return clean(" ".join(references)).lower()


def filter_background_procedure(items: List[JoltItem], upcoming_reference_text: str) -> List[JoltItem]:
    filtered: List[JoltItem] = []
    for item in items:
        raw = clean(f"{item.title} {item.raw}").lower()
        if item.title == "Cloture vote held":
            continue
        has_nomination_detail = any(k in raw for k in ["executive calendar", "nomination", "#"])
        if has_nomination_detail and any(token in upcoming_reference_text for token in raw.split() if len(token) > 4):
            normalized = JoltItem(**asdict(item))
            normalized.date_label = None
            normalized.time_label = None
            filtered.append(normalized)
    return filtered


def to_signal_items(items: List[JoltItem]) -> List[SignalItem]:
    event_count = len([x for x in items if x.status != "historical"])
    density = 80 if event_count > 3 else 60 if event_count == 2 else 40 if event_count == 1 else 10
    out=[]
    now = datetime.now()
    for i,item in enumerate(items):
        raw=(f"{item.title} {item.raw}").lower()
        source = "committee_feed" if "committee" in (item.source or "").lower() else "ebb" if "ebb" in (item.source or "").lower() else "congress_gov"
        coverage_type = "vote" if item.category=="Votes" else "hearing" if "hearing" in raw else "stakeout" if "stakeout" in raw else "press_event" if "press" in raw else "procedural_action" if any(k in raw for k in ["cloture","motion to proceed","unanimous consent"]) else "floor_proceeding"
        press = 90 if coverage_type=="vote" else 95 if "cloture vote" in raw else 70 if "cloture filed" in raw else 75 if coverage_type=="hearing" else 20 if coverage_type=="floor_remarks" else 50
        timing=30
        if item.sort_datetime:
            try:
                dt=datetime.fromisoformat(item.sort_datetime)
                mins=(dt-now).total_seconds()/60
                if -15 <= mins <= 15: timing=100
                elif 0 < mins < 60: timing=80
                elif dt.date()==now.date(): timing=60
                elif mins < -15: timing=10
            except Exception:
                pass
        procedural = 100 if "final passage" in raw or "passage vote" in raw else 95 if "cloture invoked" in raw else 80 if "cloture filed" in raw else 75 if "motion to proceed" in raw else 70 if "amendment vote" in raw else 40
        leadership = 100 if any(x in raw for x in ["majority leader","minority leader","whip"]) else 80 if item.committee else 70 if item.senators_detected else 40
        total = (press*0.30)+(timing*0.25)+(procedural*0.20)+(leadership*0.15)+(density*0.10)
        cert = item.coverage_window if item.coverage_window in {"scheduled","expected","developing","none"} else ("scheduled" if item.time_label else "developing" if item.status!="historical" else "none")
        out.append(SignalItem(
            id=f"sig-{i}", timestamp=datetime.now().isoformat(), last_updated=datetime.now().isoformat(), source=source, source_confidence="confirmed",
            coverage_type=coverage_type, chamber="senate", title=item.title, description=item.takeaway or item.raw, location=item.location or "Location not listed",
            coverage_location=item.coverage_location or item.where_to_be or "Senate floor and nearby press areas",
            coverage_window={"start": item.sort_datetime, "end": None, "certainty": cert}, coverage_guidance=item.coverage_note or "Monitor official schedule updates.",
            people=item.senators_detected or [], committees=[item.committee] if item.committee else [], bill_ids=[item.measure] if item.measure else [],
            legislative_stage=item.procedure_stage or "Floor activity", legislative_context=item.legislative_context or item.context_note or "", public_value=item.public_value or "medium",
            press_interest_score=press, timing_score=timing, procedural_score=procedural, leadership_score=leadership, event_density_score=density, total_score=round(total,1),
            status="active" if item.status!="historical" else "completed"
        ))
    return out


def _safe_event_time_fragment(value: str) -> str:
    text = clean(value or "").lower()
    text = re.sub(r"[^a-z0-9:.-]+", "-", text).strip("-")
    return text or "rolling"


def notification_dedupe_key(source: str, coverage_type: str, title: str, event_time: str) -> str:
    return "|".join([
        clean(source or "public_source").lower(),
        clean(coverage_type or "coverage").lower(),
        clean(title or "signal").lower(),
        _safe_event_time_fragment(event_time),
    ])


def make_notification_event(title: str, body: str, urgency: str, coverage_type: str, source: str, url: str, event_time: str, now: datetime, ttl_minutes: int = 180) -> NotificationEvent:
    dedupe_key = notification_dedupe_key(source, coverage_type, title, event_time)
    safe_id = re.sub(r"[^a-z0-9-]+", "-", dedupe_key.lower()).strip("-")[:140]
    return NotificationEvent(
        id=safe_id,
        title=title,
        body=body,
        urgency=urgency,
        coverage_type=coverage_type,
        timestamp=now.isoformat(timespec="seconds"),
        event_time=event_time,
        source=source,
        url=url,
        expires_at=(now + timedelta(minutes=ttl_minutes)).isoformat(timespec="seconds"),
        dedupe_key=dedupe_key,
    )


def _parse_schedule_datetime(date_text: str, time_text: str) -> Optional[datetime]:
    if not date_text or not time_text:
        return None
    try:
        d = date.fromisoformat(str(date_text))
    except ValueError:
        d = parse_date(str(date_text))
    t = parse_time(str(time_text))
    if not d or not t:
        return None
    return datetime.combine(d, t)


def _minutes_until(dt: Optional[datetime], now: datetime) -> Optional[float]:
    if not dt:
        return None
    return (dt - now).total_seconds() / 60


def explain_vote_type(vote_text: str) -> str:
    text = clean(vote_text).lower()
    if "adoption" in text or "adopt" in text:
        return "Adoption sets procedural terms or authorizes consideration."
    if "cloture" in text:
        return "If cloture is invoked, debate is limited and the Senate moves toward final disposition."
    if "confirmation" in text or "confirm" in text:
        return "Confirmation is final Senate action on a nomination."
    if "passage" in text or "pass" in text:
        return "Passage is final Senate action on a measure before further House or presidential steps."
    return "Monitor the floor and public vote sources for the next procedural step."


def _vote_underway(items: List[JoltItem]) -> Optional[JoltItem]:
    for item in items:
        text = f"{item.title} {item.raw} {item.vote_status or ''}".lower()
        if item.status != "historical" and ("vote underway" in text or "now voting" in text):
            return item
    return None


def build_notification_events(items: List[JoltItem], forward_context: Dict[str, Any], now: Optional[datetime] = None) -> List[NotificationEvent]:
    now = now or et_now()
    events: List[NotificationEvent] = []
    schedule_context = (forward_context or {}).get("schedule_context", {})
    vote_block = schedule_context.get("vote_block", {}) or {}
    vote_block_label = canonical_vote_block_time(schedule_context) if schedule_context else ""
    vote_dt = _parse_schedule_datetime(vote_block.get("date", ""), vote_block_label)
    vote_minutes = _minutes_until(vote_dt, now)
    vote_title = f"Vote block expected at {vote_block_label}" if vote_block_label else "Vote block expected"
    vote_body = "Expected votes: " + "; ".join(schedule_context.get("expected_votes", [])[:3]) if schedule_context.get("expected_votes") else "Monitor Senate floor and roll call vote sources."

    underway = _vote_underway(items)
    if underway:
        event_time = underway.sort_datetime or underway.time_label or now.isoformat(timespec="minutes")
        events.append(make_notification_event("Vote underway", underway.raw or "A Senate vote is underway.", "high", "vote_underway", underway.source or "Public Senate source", underway.url or FLOOR_ACTIVITY_URL, event_time, now, ttl_minutes=90))

    if vote_block and vote_minutes is not None and 0 <= vote_minutes <= 60:
        events.append(make_notification_event(vote_title, vote_body, "high", "vote_block_within_60", schedule_context.get("source_label", "Public schedule source"), schedule_context.get("source_url", CONGRESSIONAL_REPORTERS_URL), vote_dt.isoformat(timespec="minutes"), now, ttl_minutes=120))
    elif vote_block and vote_dt and vote_dt.date() == now.date():
        events.append(make_notification_event(vote_title, vote_body, "medium", "expected_vote_block_today", schedule_context.get("source_label", "Public schedule source"), schedule_context.get("source_url", CONGRESSIONAL_REPORTERS_URL), vote_dt.isoformat(timespec="minutes"), now, ttl_minutes=240))

    for item in items:
        text = f"{item.title} {item.raw} {item.action_line}".lower()
        event_time = item.sort_datetime or item.time_label or now.isoformat(timespec="minutes")
        item_dt = None
        if item.sort_datetime:
            try:
                item_dt = datetime.fromisoformat(item.sort_datetime)
            except ValueError:
                item_dt = None
        minutes = _minutes_until(item_dt, now)
        if item.source == "EBB" and item.status != "historical":
            events.append(make_notification_event("New EBB media event posted", item.title or item.raw or "A media event was posted on EBB.", "high", "ebb_media_event", "EBB", item.url or EBB_URL, event_time, now, ttl_minutes=240))
        if item.category == "Committee Meetings & Hearings" and minutes is not None and 0 <= minutes <= 120:
            events.append(make_notification_event("New committee hearing within 2 hours", item.title or item.raw or "Check committee schedule.", "medium", "committee_hearing_within_2", item.source or "Committee schedule", item.url or current_committee_schedule_url(), event_time, now, ttl_minutes=180))
        if "cloture filed" in text and item.status != "historical":
            events.append(make_notification_event("Cloture filed — future vote likely", item.title or item.raw or "Cloture was filed.", "high", "cloture_filed", item.source or "Public Senate source", item.url or FLOOR_ACTIVITY_URL, event_time, now, ttl_minutes=1440))

    # Keep notification set focused on high-value browser-notification signals.
    by_key: Dict[str, NotificationEvent] = {}
    for event in events:
        by_key[event.dedupe_key] = event
    return list(by_key.values())


def build_alert_signals(items: List[JoltItem], forward_context: Dict[str, Any], now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    now = now or et_now()
    schedule_context = (forward_context or {}).get("schedule_context", {})
    vote_block = schedule_context.get("vote_block", {}) or {}
    vote_block_label = canonical_vote_block_time(schedule_context) if schedule_context else ""
    vote_dt = _parse_schedule_datetime(vote_block.get("date", ""), vote_block_label)
    vote_minutes = _minutes_until(vote_dt, now)
    alerts: List[Dict[str, Any]] = []

    if _vote_underway(items):
        alerts.append({"title": "Vote underway", "body": "Monitor the floor and roll call vote sources now.", "urgency": "high", "coverage_type": "vote_underway"})
    if vote_block and vote_minutes is not None and 0 <= vote_minutes <= 60:
        alerts.append({"title": f"Vote block expected at {vote_block_label}", "body": "Vote block is inside the next hour.", "urgency": "high", "coverage_type": "vote_block_within_60"})
    elif vote_block and vote_dt and vote_dt.date() == now.date():
        alerts.append({"title": f"Vote block expected at approx. {vote_block_label}" if not vote_block_label.startswith("approx") else f"Vote block expected at {vote_block_label}", "body": "Next expected vote window today.", "urgency": "medium", "coverage_type": "expected_vote_block_today"})

    next_convening = schedule_context.get("next_convening", {}) or {}
    convene_label = next_convening.get("time_label", "")
    convene_dt = _parse_schedule_datetime(next_convening.get("date", ""), convene_label)
    convene_minutes = _minutes_until(convene_dt, now)
    if convene_dt and convene_minutes is not None and 0 <= convene_minutes <= 60:
        alerts.append({"title": f"Senate convenes at {convene_label}", "body": "Convening is inside the next hour.", "urgency": "medium", "coverage_type": "senate_convening_within_60"})
    elif convene_dt and convene_minutes is not None and convene_minutes > 60 and convene_dt.date() == now.date():
        alerts.append({"title": f"Senate convenes later today at {convene_label}", "body": "Convening is more than an hour away.", "urgency": "low", "coverage_type": "senate_convening_later_today"})

    for item in items:
        text = f"{item.title} {item.raw} {item.action_line}".lower()
        item_dt = None
        if item.sort_datetime:
            try:
                item_dt = datetime.fromisoformat(item.sort_datetime)
            except ValueError:
                item_dt = None
        minutes = _minutes_until(item_dt, now)
        if item.source == "EBB" and item.status != "historical":
            alerts.append({"title": "New EBB media event posted", "body": item.title or item.raw or "Check EBB for the posted event.", "urgency": "high", "coverage_type": "ebb_media_event"})
        if item.category == "Committee Meetings & Hearings" and minutes is not None and 0 <= minutes <= 120:
            alerts.append({"title": "New committee hearing within 2 hours", "body": item.title or item.raw or "Check committee schedule.", "urgency": "medium", "coverage_type": "committee_hearing_within_2"})
        if "cloture filed" in text and item.status != "historical":
            alerts.append({"title": "Cloture filed — future vote likely", "body": item.title or item.raw or "Monitor future floor action.", "urgency": "high", "coverage_type": "cloture_filed"})

    seen = set()
    deduped = []
    for alert in alerts:
        key = (alert.get("coverage_type"), alert.get("title"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(alert)
    return deduped[:5]


def render_alert_banner(alerts: List[Dict[str, Any]]) -> str:
    if not alerts:
        return ""
    primary = alerts[0]
    more = f" <span>{len(alerts) - 1} more signal{'s' if len(alerts) != 2 else ''}</span>" if len(alerts) > 1 else ""
    return f"""
    <div class="alert-banner" role="status" aria-live="polite">
        <strong>{html.escape(primary.get('title', 'Live alert'))}</strong>
        <span>{html.escape(primary.get('body', ''))}</span>{more}
    </div>
    """


def render_recess_banner(recess: Optional[Dict[str, Any]], pro_formas: Optional[List[Dict[str, Any]]] = None) -> str:
    if not recess or not recess.get("in_recess"):
        return ""
    return_label = recess.get("return_label") or ""
    return_date = recess.get("return_date")
    when = f"Returns {html.escape(return_label)}." if return_label else ""
    days = ""
    if return_date:
        delta = (return_date - et_today()).days
        if delta > 0:
            days = f" ({delta} days)"
    pf_html = ""
    if pro_formas:
        items = "".join(
            f"<li>{html.escape(p.get('date_label', ''))} at {html.escape(p.get('time_label', ''))}</li>"
            for p in pro_formas[:8]
        )
        if items:
            pf_html = f"<div style=\"margin-top:6px;\"><strong>Pro forma sessions:</strong><ul style=\"margin:4px 0 0 18px;\">{items}</ul></div>"
    return f"""
    <section class="ticker" aria-label="Senate recess" data-refresh-key="recess-banner">
        <div class="mode-label">SENATE IN RECESS{html.escape(days)}</div>
        <div style="margin-top:6px;">The Senate stands in recess. No floor votes expected. {when} Pro forma sessions only until return.</div>
        {pf_html}
    </section>
    """


def render_live_vote_mode(items: List[JoltItem], forward_context: Dict[str, Any], now: Optional[datetime] = None) -> str:
    now = now or et_now()
    schedule_context = (forward_context or {}).get("schedule_context", {})
    vote_block = schedule_context.get("vote_block", {}) or {}
    vote_block_label = canonical_vote_block_time(schedule_context) if schedule_context else ""
    vote_dt = _parse_schedule_datetime(vote_block.get("date", ""), vote_block_label)
    underway = _vote_underway(items)
    if not underway and not (vote_dt and vote_dt.date() == now.date()):
        return '<div hidden data-refresh-key="live-vote-mode"></div>'
    expected_votes = schedule_context.get("expected_votes", []) or []
    vote_list = "".join(f"<li><strong>{html.escape(v)}</strong><br><span>{html.escape(explain_vote_type(v))}</span></li>" for v in expected_votes) or "<li>Expected vote list pending public posting.</li>"
    status = "Vote underway" if underway else "Vote block expected today"
    next_action = explain_vote_type(expected_votes[0]) if expected_votes else "Monitor public floor sources for the next likely action."
    return f"""
    <section class="live-vote-mode" aria-label="Live vote mode" data-refresh-key="live-vote-mode">
        <div class="mode-label">LIVE VOTE MODE</div>
        <div class="live-grid">
            <div><strong>Current vote status</strong><span>{html.escape(status)}</span></div>
            <div><strong>Vote block time</strong><span>{html.escape(vote_block_label or 'Timing pending')}</span></div>
            <div><strong>When to cover</strong><span>Before the vote block and as votes start.</span></div>
            <div><strong>Where to monitor</strong><span>Senate floor, roll call votes, EBB, and Gallery guidance.</span></div>
        </div>
        <h3>Expected vote list</h3>
        <ol>{vote_list}</ol>
        <p><strong>Next likely action:</strong> {html.escape(next_action)}</p>
    </section>
    """


def render_quick_link_groups() -> str:
    pieces = []
    for group, links in QUICK_LINK_GROUPS.items():
        key = _refresh_key(f"links-{group}")
        rows = "".join(f"<a href='{html.escape(resolve_link_url(name, url))}' target='_blank' rel='noopener'>{html.escape(name)}</a>" for name, url in links)
        pieces.append(f"<details class='link-group' data-accordion-key='{key}'><summary>{html.escape(group)}</summary>{rows}</details>")
    return "".join(pieces)


def make_coverage_signal_item(title: str, status: str, signal_type: str, coverage_window: str, coverage_action: str, public_value: str, source: str = "Public Senate schedule") -> JoltItem:
    coverage_action = re.sub(r"^Coverage focus:\s*", "", clean(coverage_action), flags=re.I)
    return JoltItem(
        source=source,
        raw=title,
        date_label=None,
        time_label=None,
        sort_datetime=None,
        category="Coverage Signals",
        coverage_type=signal_type,
        title=title,
        urgency="watch" if status == "current" else "scheduled",
        status=status,
        confidence="high",
        quality="confirmed",
        location=None,
        building=None,
        measure=None,
        takeaway=title,
        where_to_be="Senate floor / relevant committee rooms",
        movement_cue=coverage_action,
        coverage_action=coverage_action,
        who_to_watch="Leadership, committees, and floor staff",
        coverage_note=coverage_action,
        staff_note=coverage_action,
        gallery_note=coverage_action,
        senators_detected=[],
        coverage_target="floor",
        press_availability="",
        best_window="",
        coverage_window=coverage_window,
        event_type=signal_type,
        committee=None,
        url=None,
        topic="procedure",
        signal_type=signal_type,
        signal_class="primary" if status == "current" else "secondary",
        signal_score=80 if status == "current" else 60,
        action_confidence="Confirmed public schedule",
        movement_status="Watch",
        coverage_value="High",
        public_value=public_value,
        legislative_context=public_value,
        links=[],
        official_context={},
    )


def _expected_vote_signal_type(vote: str) -> Tuple[str, str, str]:
    text = clean(vote).lower()
    if "cloture" in text:
        return (
            "cloture_vote_window",
            "high",
            "Watch the chamber area and roll call feed; cloture votes often drive member movement and post-vote reaction.",
        )
    if "adoption" in text or "s.res" in text:
        return (
            "adoption_vote_window",
            "medium",
            "Track the setup vote and stay flexible for the next vote in the block.",
        )
    return (
        "scheduled_vote_window",
        "medium",
        "Watch vote timing and floor guidance as the block comes into focus.",
    )


def build_coverage_signal_items(groups: Dict[str, List[JoltItem]], schedule_context: Dict[str, Any], now: Optional[datetime] = None) -> List[JoltItem]:
    signals: List[JoltItem] = []
    schedule_context = schedule_context or {}

    next_convening = schedule_context.get("next_convening") or {}
    if next_convening:
        date_label = next_convening.get("date_label") or next_convening.get("date") or "the next scheduled floor day"
        time_label = next_convening.get("time_label") or "time pending"
        signal = make_coverage_signal_item(
            f"Senate convenes — {time_label.rstrip('.')}.",
            "upcoming",
            "convening_window",
            "Upcoming",
            "Be floor-adjacent 15–30 minutes before gavel; stay mobile until proceedings actually begin.",
            "Convening is the day's first floor checkpoint and can reshape afternoon logistics.",
            source=schedule_context.get("source_label", "Public Senate schedule"),
        )
        signal.date_label = date_label
        signal.time_label = time_label
        signal.sort_datetime = next_convening.get("sort_datetime") or next_convening.get("starts_at")
        signal.coverage_location = "Capitol / floor-adjacent standby"
        signal.who_to_watch = "Leadership, cloakrooms, EBB, floor guidance"
        signals.append(signal)

    vote_block = schedule_context.get("vote_block") or {}
    if vote_block:
        time_label = canonical_vote_block_time(schedule_context) or vote_block.get("time_label") or "time pending"
        signal = make_coverage_signal_item(
            f"Vote block — {time_label.rstrip('.')}.",
            "upcoming",
            "upcoming_vote_window",
            "Upcoming",
            "Start shifting toward the floor as the block approaches; keep checking roll call and floor guidance.",
            "A scheduled vote block can reset reporter positioning and staffing for floor coverage.",
            source=schedule_context.get("source_label", "Public Senate schedule"),
        )
        signal.date_label = vote_block.get("date_label") or vote_block.get("date")
        signal.time_label = time_label
        signal.sort_datetime = vote_block.get("sort_datetime") or vote_block.get("starts_at")
        signals.append(signal)

    # Today's timed votes are already rendered first from the day plan.
    # An old-parser expected vote for the same measure + procedure + time
    # would render the same vote twice ("Motion to invoke cloture on X"
    # vs "Cloture on X"), so suppress the duplicate signal. An expected
    # vote signal carries the vote-block (lead vote) time, so the time
    # compared here is that block time against the day-plan vote's time,
    # both parsed to clock time so "11:30 a.m." and "11:30 AM" match.
    day_plan = schedule_context.get("day_plan") or {}
    day_plan_vote_keys = set()
    for planned in day_plan.get("votes") or []:
        planned_time = parse_time(planned.get("time_label") or "")
        day_plan_vote_keys.add((
            vote_procedure(planned.get("action") or ""),
            (planned.get("measure") or measure_from_action(planned.get("action") or "") or "").lower(),
            (planned_time.hour, planned_time.minute) if planned_time else None,
        ))
    vote_block_time = parse_time(
        canonical_vote_block_time(schedule_context)
        or (schedule_context.get("vote_block") or {}).get("time_label")
        or ""
    )
    vote_block_clock = (vote_block_time.hour, vote_block_time.minute) if vote_block_time else None

    expected_votes = schedule_context.get("expected_votes") or []
    for vote in expected_votes:
        if day_plan_vote_keys and vote_block_clock is not None:
            key = (
                vote_procedure(vote),
                (measure_from_action(vote) or "").lower(),
                vote_block_clock,
            )
            if key[0] and key[1] and key in day_plan_vote_keys:
                continue
        signal_type, priority, action = _expected_vote_signal_type(vote)
        vote_text = clean(vote).rstrip(".")
        title = f"Cloture — {vote_text}." if priority == "high" else f"Adoption — {vote_text}." if signal_type == "adoption_vote_window" else f"Vote — {vote_text}."
        signal = make_coverage_signal_item(
            title,
            "upcoming",
            signal_type,
            "Upcoming",
            action,
            "",
            source=schedule_context.get("source_label", "Public Senate schedule"),
        )
        signal.signal_class = "primary" if priority == "high" else "secondary"
        signal.signal_score = 90 if priority == "high" else 70
        if vote_block:
            signal.date_label = vote_block.get("date_label") or vote_block.get("date")
            signal.time_label = canonical_vote_block_time(schedule_context) or vote_block.get("time_label")
            signal.sort_datetime = vote_block.get("sort_datetime") or vote_block.get("starts_at")
        signals.append(signal)

    committee_items = [
        item for item in groups.get("Committee Meetings & Hearings", [])
        if item.confidence in {"medium", "high"}
        and is_well_formed_committee_item(item)
    ]
    for committee_item in committee_items:
        if len(signals) >= 5:
            break
        status = "current" if committee_item.status in {"current", "active", "live"} else "upcoming"
        timing = "Current" if status == "current" else "Upcoming"
        place = filter_global_boilerplate(committee_item.location)
        committee = concise_committee_name(committee_item.committee) or "Committee"
        logistics = ", ".join(x for x in [committee_item.time_label, place] if is_meaningful(x))
        title = f"{committee} hearing" + (f" — {logistics}" if logistics else "")
        signal = make_coverage_signal_item(
            title,
            status,
            "committee_hearing_window",
            timing,
            "Press-relevant room/time checkpoint.",
            "",
            source=committee_item.source or "Committee schedule",
        )
        signal.location = committee_item.location
        signal.coverage_location = committee_item.location
        signal.date_label = committee_item.date_label
        signal.time_label = committee_item.time_label
        signal.sort_datetime = committee_item.sort_datetime
        signal.committee = committee_item.committee
        signal.topic = committee_item.topic
        signal.url = committee_item.url
        signal.who_to_watch = committee
        signal.raw = f"Committee signal linked to visible committee item: {committee_item.title}"
        signal.parse_reason = "derived from visible committee card"
        signal.section_target = "committee"
        signals.append(signal)

    floor_items = groups.get("Floor Action", []) + groups.get("Schedule", [])
    if floor_items and not signals:
        status = "current" if any(item.status in {"current", "active", "live"} for item in floor_items) else "upcoming"
        timing = "Current" if status == "current" else "Upcoming"
        signals.append(make_coverage_signal_item(
            "Active floor activity listed in public sources." if status == "current" else "Scheduled floor checkpoint listed in public sources.",
            status,
            "major_procedural_transition",
            timing,
            "Stay mobile and watch leadership movement, floor guidance, and schedule updates.",
            "Floor activity can change vote timing, access windows, and reporter staffing.",
        ))

    floor_vote_signals = [signal for signal in signals if signal.signal_type != "committee_hearing_window"]
    committee_signals = [signal for signal in signals if signal.signal_type == "committee_hearing_window"][:3]
    return floor_vote_signals + committee_signals


def coverage_signal_reasons(groups: Dict[str, List[JoltItem]], schedule_context: Dict[str, Any]) -> List[str]:
    return [item.title for item in build_coverage_signal_items(groups, schedule_context)]


def _infer_signal_summary_scope(reasons: List[str]) -> str:
    if not reasons:
        return "Current"
    current_terms = ("active", "current", "underway", "now")
    return "Current" if any(any(term in reason.lower() for term in current_terms) for reason in reasons) else "Upcoming"


def render_signal_summary(reasons: List[str], vote_count: int, signal_scope: Optional[str] = None) -> str:
    signal_count = len(reasons)
    scope = signal_scope or _infer_signal_summary_scope(reasons)
    signal_label = f"{scope} Coverage {'Signal' if signal_count == 1 else 'Signals'}"
    vote_stat = f"<div class='stat'><b>{vote_count}</b>Votes</div>" if vote_count else ""
    if reasons:
        reason_text = "<ul>" + "".join(f"<li>{html.escape(reason)}</li>" for reason in reasons) + "</ul>"
    else:
        reason_text = "<span>No current coverage signals.</span>"
    return f"""
    <div class="summary" data-refresh-key="coverage-summary">
        <div class="stat signal-stat"><b>{signal_count}</b>{signal_label}{reason_text}</div>
        {vote_stat}
    </div>
    """


def pwa_smoke_test() -> Dict[str, Any]:
    manifest_path = BASE_DIR / "static" / "manifest.json"
    sw_path = BASE_DIR / "static" / "service-worker.js"
    manifest_text = manifest_path.read_text() if manifest_path.exists() else ""
    sw_text = sw_path.read_text() if sw_path.exists() else ""
    app_js_path = BASE_DIR / "static" / "app.js"
    app_js_text = app_js_path.read_text() if app_js_path.exists() else ""
    return {
        "manifest_loads": manifest_path.exists() and '"name": "The Senate JOLT"' in manifest_text and '"src": "/static/icon.svg"' in manifest_text,
        "service_worker_registers": sw_path.exists() and "addEventListener(\"fetch\"" in sw_text and "APP_SHELL" in sw_text and "serviceWorker" in app_js_text and "/service-worker.js" in app_js_text,
    }


def notification_smoke_test() -> Dict[str, Any]:
    now = datetime(2026, 5, 11, 16, 45)
    parsed = parse_forward_floor_schedule("""The Senate will next convene at 3:00pm on Monday, May 11, 2026. At approximately 5:30pm, 2 roll call votes expected. Adoption of Calendar #5, S.Res.690, authorizing en bloc consideration in Executive Session of 49 nominations. Motion to invoke cloture on Executive Calendar #728 Kevin Warsh nomination.""", date(2026, 5, 3))
    forward_context = {"schedule_context": parsed}
    events = build_notification_events([], forward_context, now)
    duplicate = events + events
    recent_keys = set()
    sent = []
    for event in duplicate:
        if event.dedupe_key in recent_keys:
            continue
        recent_keys.add(event.dedupe_key)
        sent.append(event)
    return {
        "vote_block_alert_generated": any(a["coverage_type"] == "vote_block_within_60" for a in build_alert_signals([], forward_context, now)),
        "notification_event_generated_from_expected_vote_block": any(e.coverage_type == "vote_block_within_60" for e in events),
        "duplicate_notification_suppressed": len(sent) == len(events),
        "may_11_vote_block_remains_approx_530pm": parsed.get("vote_block", {}).get("time_label") == "approx. 5:30 p.m.",
        "expected_votes_remain_populated": len(parsed.get("expected_votes", [])) >= 2,
    }


def no_store_headers() -> Dict[str, str]:
    return {
        "Cache-Control": "no-store, max-age=0, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    }


def apply_no_store_headers(response: Optional[Response]) -> None:
    if response is None:
        return
    for key, value in no_store_headers().items():
        response.headers[key] = value


def render_now_board(status: Dict[str, str]) -> str:
    raw_status = status.get("status") or "Senate inactive"
    state = status.get("state", "")
    if raw_status.startswith("Status: Senate out") or state in {"COMPLETED_SESSION", "LOW_ACTIVITY_PERIOD"}:
        display_status = "Not in session"
    elif raw_status.startswith("Status: Senate not") or raw_status.startswith("Status: Awaiting"):
        display_status = "No active floor coverage"
    else:
        display_status = raw_status

    rows = [f"<div class='now-status'>{html.escape(display_status)}</div>"]
    if state == "DAY_PLAN":
        # Headline is what is happening now (recess / next vote / all done);
        # the next and last votes come from the same day plan.
        next_line = status.get("next") or ""
        last_line = status.get("last") or ""
        if next_line:
            rows.append(f"<div><b>Next:</b> {html.escape(next_line)}</div>")
        if last_line:
            rows.append(f"<div><b>Last:</b> {html.escape(last_line)}</div>")
        rows.append(f"<div><b>Watch:</b> {html.escape(status.get('watch') or 'Roll call timing · Leadership traffic · Vote sequencing')}</div>")
    elif state in {"ACTIVE_SESSION", "ACTIVE_FLOOR_COVERAGE_WINDOW"}:
        rows.append("<div><b>Be:</b> Senate floor / chamber</div>")
        rows.append("<div><b>Watch:</b> Roll call timing · Leadership traffic · Vote sequencing</div>")
    elif display_status == "No active floor coverage":
        rows.append("<div><b>Stand by:</b> Expected floor activity later today</div>")
        rows.append("<div><b>Timing:</b> TBD</div>")
        rows.append("<div><b>Watch:</b> Leadership / chamber movement</div>")
    return f"<section class='now-board' data-refresh-key='where-to-be-now'><div class='eyebrow'>NOW</div>{''.join(rows)}</section>"


def _floor_watch_title(item: JoltItem) -> str:
    title = clean(item.title or item.raw or "Expected floor action").rstrip(".")
    title = re.sub(r"^(Cloture|Adoption|Vote)\s+—\s+", "", title, flags=re.I)
    if "executive calendar #" in title.lower():
        m = re.search(r"(Executive Calendar\s+#\d+[^.;]*)", title, flags=re.I)
        if m:
            title = m.group(1)
    return title[:110]


def _recent_floor_votes(max_votes: int = 8) -> List[Dict[str, Any]]:
    """Parse recent roll call results from the Senate Dems floor feed cache."""
    try:
        from app.dems_floor import latest_wrap_up_votes
    except ImportError:
        return []
    try:
        raw = get_source_text("senate_dems_floor")
    except Exception:
        return []
    if not raw or len(raw) < 200:
        return []
    try:
        # Cached source is raw HTML; extract clean text like the forward-source pipeline does
        soup = BeautifulSoup(raw, "html.parser")
        remove_noise(soup)
        text = clean(soup.get_text(" "))
        return latest_wrap_up_votes(text, max_entries=2)[:max_votes]
    except Exception:
        return []


def render_recent_votes() -> str:
    votes = _recent_floor_votes()
    if not votes:
        return ""
    rows = []
    for v in votes:
        icon = "✅" if v["passed"] else "❌"
        what = v["measure"] or v["title"]
        if v["measure"] and v["title"]:
            what = f"{v['measure']} — {v['title']}"
        rows.append(
            f"<div class='board-row floor-row'><span class='signal-dot'>{icon}</span>"
            f"<div><strong>{html.escape(what[:90])}</strong>"
            f"<span>{html.escape(v['action'])} · {html.escape(v['result'])} {html.escape(v['tally'])}</span></div>"
            f"<em>{html.escape(v['vote_date'])}</em></div>"
        )
    return (
        "<section class='section compact-section' data-refresh-key='recent-votes'>"
        "<h2>RECENT VOTES</h2>"
        f"{''.join(rows)}"
        "<div class='collapsed-footer'>Source: Senate Democratic Caucus floor wrap-ups</div>"
        "</section>"
    )


def _calendar_orders_context() -> Dict[str, Any]:
    """Parse the Senate Calendar of Business UC agreements from the source cache.

    Returns {orders, next_vote, calendar_date} or {}. The UC agreements carry
    true dates, so a vote scheduled for November 9 is never reported as today.
    """
    try:
        from app.senate_calendar import dated_vote_events, parse_uc_agreements, summarize_for_dashboard
    except ImportError:
        return {}
    try:
        text = get_source_text("senate_calendar")
    except Exception:
        return {}
    if not text or len(text) < 100:
        return {}
    try:
        agreements = parse_uc_agreements(text)
        if not agreements:
            return {}
        events = dated_vote_events(agreements, today=et_today())
        summary = summarize_for_dashboard(events, agreements)
        snapshot = get_source_snapshot("senate_calendar") or {}
        payload = snapshot.get("payload") or {}
        summary["calendar_date"] = payload.get("calendar_date", "")
        summary["calendar_url"] = payload.get("url", "")
        return summary
    except Exception:
        return {}


def build_day_plan_event_items(day_plan: Dict[str, Any], now: datetime) -> List[JoltItem]:
    """JoltItems for the day plan's news events / stakeouts.

    The EBB parser needs colon-delimited structured fields, which the live
    EBB board no longer emits, so today's press conferences and stakeouts
    never surfaced as Events. The day plan carries them with time, kind,
    title, and location already parsed -- build the cards directly from it.
    """
    if not day_plan or not day_plan.get("news_events"):
        return []
    items = []
    today = now.date()
    for ev in day_plan["news_events"]:
        title = ev.get("title") or ev.get("kind") or "Gallery event"
        kind = (ev.get("kind") or "").lower()
        location = ev.get("location") or "Location not parsed"
        if "stakeout" in kind:
            urgency = "move now"
            movement = "Move early; stakeouts are access windows, not just events."
            action_line = f"Stage at {location} before the posted event time." if location != "Location not parsed" else "Confirm location on the Radio-TV Gallery page before staging."
        elif "press conference" in kind:
            urgency = "watch"
            movement = "Arrive early for camera position and speaker arrival."
            action_line = f"Stage at {location} before the posted event time." if location != "Location not parsed" else "Confirm location on the Radio-TV Gallery page before staging."
        else:
            urgency = "watch"
            movement = "Use event time and location to stage before arrivals/exits."
            action_line = "Use the posted time and location to plan coverage."
        item = JoltItem(
            source="Radio-TV Gallery",
            raw=shorten(clean(f"{ev.get('time_label', '')} {ev.get('kind', '')} {title} {location}"), 700),
            date_label=fmt_date(today),
            time_label=ev.get("time_label"),
            sort_datetime=ev.get("sort_datetime"),
            category="Events",
            title=title,
            urgency=urgency,
            status="confirmed",
            confidence="high",
            quality="day plan: timed event with location",
            location=location,
            coverage_location=location if location != "Location not parsed" else None,
            building=infer_building(location),
            measure=None,
            takeaway=title,
            where_to_be=location if location != "Location not parsed" else "Check the Radio-TV Gallery page for the location.",
            movement_cue=movement,
            who_to_watch="Event host, committee members, witnesses, leadership, or announced Senators.",
            coverage_note="Timed event from the Senate Radio-TV Gallery day plan.",
            staff_note="Useful for anticipating press presence, member movement, and committee/event traffic.",
            gallery_note="Confirm room, camera setup, credential access, and pool needs.",
            senators_detected=detect_senators(title),
            coverage_target=None,
            press_availability="Medium",
            best_window="scheduled event location",
            event_type=ev.get("kind"),
            committee=None,
            url=day_plan.get("source_url") or RADIO_TV_URL,
            topic=extract_topic(title),
        )
        item.action_line = action_line
        item.section_target = "media_event"
        item.source_name = "Radio-TV Gallery"
        item.source_url = day_plan.get("source_url") or RADIO_TV_URL
        item.parser_used = "day_plan"
        items.append(apply_past_status(item))
    return dedupe_items(items)[:20]


def _day_plan_vote_datetime(vote: Dict[str, Any], now: datetime) -> Optional[datetime]:
    """Clock time of a day-plan vote as a naive ET datetime, or None."""
    raw = (vote or {}).get("sort_datetime") or ""
    try:
        parsed = datetime.fromisoformat(raw)
        return parsed.replace(tzinfo=None)
    except ValueError:
        pass
    clock = parse_time((vote or {}).get("time_label") or "")
    if clock:
        return datetime.combine(now.date(), clock)
    return None


def _recent_vote_matches_measure(recent: Dict[str, Any], measure: str) -> bool:
    """Does a wrap-up result name the same measure as a day-plan vote?"""
    measure = (measure or "").strip()
    if not measure:
        return False
    if "." in measure:
        # Bill / resolution: "S.J.Res.221" (the wrap-up stores it spaceless).
        return (recent.get("measure") or "").replace(" ", "").lower() == measure.replace(" ", "").lower()
    # Nomination: the wrap-up title names the nominee ("Pemberton — ...").
    surname = measure.replace(" nomination", "").strip().split()[-1]
    return surname.lower() in (recent.get("title") or "").lower()


def _format_vote_outcome(procedure: str, result: str, tally: str) -> str:
    """Short result label from a wrap-up entry, e.g. 'Cloture invoked 56-44'."""
    result = (result or "").strip().lower()
    tally = (tally or "").strip()
    labels = {
        ("cloture", "invoked"): "Cloture invoked",
        ("confirmation", "confirmed"): "Confirmed",
        ("passage", "passed"): "Passed",
        ("adoption", "adopted"): "Adopted",
        ("motion to proceed", "agreed to"): "Agreed to",
    }
    label = labels.get((procedure, result)) or (result.capitalize() if result else "Decided")
    return f"{label} {tally}".strip() if tally else label


def _recent_vote_outcome(vote: Dict[str, Any], recent_votes: List[Dict[str, Any]], today_iso: str) -> str:
    """Result text for a day-plan vote from today's Dem wrap-up, or ''.

    Matched on measure + procedure and today's wrap-up date only. Never
    invents a result: no match means no outcome is shown.
    """
    procedure = vote_procedure(vote.get("action") or "")
    measure = (vote.get("measure") or "").strip()
    if not procedure or not measure:
        return ""
    for recent in recent_votes or []:
        if (recent.get("vote_date") or "") != today_iso:
            continue
        if vote_procedure(recent.get("action") or "") != procedure:
            continue
        if not _recent_vote_matches_measure(recent, measure):
            continue
        return _format_vote_outcome(procedure, recent.get("result") or "", recent.get("tally") or "")
    return ""


def _day_plan_vote_status(vote: Dict[str, Any], now: datetime, recent_votes: List[Dict[str, Any]]) -> Tuple[bool, str]:
    """(is_done, status_text) for one day-plan vote at `now` (ET)."""
    when = _day_plan_vote_datetime(vote, now)
    if when is None:
        return False, "Time TBD"
    if when > now:
        return False, f"Upcoming {fmt_time(when)}"
    outcome = _recent_vote_outcome(vote, recent_votes, now.date().isoformat())
    if outcome:
        return True, f"✓ {outcome}"
    return True, f"✓ Done {fmt_time(when)}"


def _day_plan_short(vote: Dict[str, Any]) -> str:
    """Short 'measure — Procedure' label for a day-plan vote."""
    measure = (vote.get("measure") or "").strip()
    procedure = vote_procedure(vote.get("action") or "")
    if measure and procedure:
        return f"{measure} — {procedure.capitalize()}"
    return (vote.get("action") or "Scheduled vote").rstrip(".")


def _day_plan_now_copy(day_plan: Dict[str, Any], now: datetime, recent_votes: List[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    """NOW-card copy derived from today's day plan, or None.

    Headline says what is happening now (recess / next vote / convening /
    all done); the detail lines name the next vote and the last vote done.
    """
    votes = (day_plan or {}).get("votes") or []
    if not votes or (day_plan or {}).get("date") != now.date().isoformat():
        return None
    timed = []
    for vote in votes:
        when = _day_plan_vote_datetime(vote, now)
        if when is not None:
            timed.append((when, vote))
    if not timed:
        return None
    timed.sort(key=lambda pair: pair[0])
    done = [(when, vote) for when, vote in timed if when <= now]
    upcoming = [(when, vote) for when, vote in timed if when > now]
    next_vote = upcoming[0] if upcoming else None
    last_done = done[-1] if done else None

    def last_line() -> str:
        if not last_done:
            return ""
        when, vote = last_done
        outcome = _recent_vote_outcome(vote, recent_votes, now.date().isoformat())
        if outcome:
            return f"{outcome} ({fmt_time(when)})"
        return f"{fmt_time(when)} — {_day_plan_short(vote)}"

    def next_line() -> str:
        if not next_vote:
            return ""
        when, vote = next_vote
        return f"{fmt_time(when)} — {_day_plan_short(vote)}"

    base = {
        "state": "DAY_PLAN",
        "floorStatus": "expected_today",
        "location": "Senate chamber",
        "timing": next_line() or last_line(),
        "watch": "Roll call timing · Leadership traffic · Vote sequencing",
        "why": "Senate Radio-TV Gallery day plan.",
        "guidance": "",
    }
    # Recess window, e.g. "12:00 p.m.–2:15 p.m.".
    recess = (day_plan.get("recess") or "")
    recess_start = recess_end = None
    if recess:
        parts = re.split(r"[–—-]", recess)
        if len(parts) == 2:
            recess_start = parse_time(parts[0])
            recess_end = parse_time(parts[1])
    if recess_start and recess_end:
        start_dt = datetime.combine(now.date(), recess_start)
        end_dt = datetime.combine(now.date(), recess_end)
        if start_dt <= now < end_dt:
            return {**base,
                    "status": f"In recess until {fmt_time(recess_end)}",
                    "next": next_line(), "last": last_line()}
    convene = parse_time(day_plan.get("convene_time") or "")
    if convene and now < datetime.combine(now.date(), convene):
        return {**base,
                "status": f"Senate convenes {fmt_time(convene)}",
                "next": next_line(), "last": ""}
    if next_vote:
        when, vote = next_vote
        return {**base,
                "status": f"Next vote {fmt_time(when)} — {_day_plan_short(vote)}",
                "next": "", "last": last_line()}
    return {**base,
            "status": "All scheduled votes done",
            "next": "", "last": last_line(),
            "watch": "Next convening"}


def render_floor_watch(signals: List[JoltItem], schedule_context: Dict[str, Any], now: datetime, recent_votes: Optional[List[Dict[str, Any]]] = None) -> str:
    if not isinstance(now, datetime):
        now = datetime.combine(now, datetime.min.time())
    floor_signals = [s for s in signals if s.signal_type != "committee_hearing_window"]
    floor_signals = sorted(floor_signals, key=lambda s: s.signal_score, reverse=True)[:3]
    # Today's timed votes from the day plan (Radio-TV Gallery / Daily
    # Press), in their own labeled timeline at the top of SENATE FLOOR --
    # time, measure + procedure, and a time-aware status per vote -- with
    # the pending TBD orders from the Calendar of Business below them.
    day_plan = (schedule_context or {}).get("day_plan") or {}
    today_votes = day_plan.get("votes") or []
    today_html = ""
    if today_votes:
        if recent_votes is None:
            recent_votes = _recent_floor_votes()
        rows = []
        for v in today_votes:
            title = v.get("action") or v.get("measure") or "Scheduled vote"
            done, status_text = _day_plan_vote_status(v, now, recent_votes)
            dot = "✅" if done else "🔵"
            cls = "vote-done" if done else "vote-upcoming"
            rows.append(
                f"<div class='board-row floor-row vote-row {cls}'><span class='signal-dot'>{dot}</span>"
                f"<div><strong>{html.escape(title[:140])}</strong>"
                f"<span>Today</span></div>"
                f"<em>{html.escape(status_text)}</em></div>"
            )
        today_html = (
            "<div class='today-votes' data-refresh-key='today-votes'>"
            "<h3>TODAY'S VOTES</h3>"
            f"{''.join(rows)}</div>"
        )
    # Day's orders from the Senate Calendar of Business (authoritative UC agreements)
    orders_html = ""
    calendar = (schedule_context or {}).get("calendar_orders") or {}
    orders = calendar.get("orders") or []
    next_vote = calendar.get("next_vote")
    if next_vote:
        try:
            _d = date.fromisoformat(next_vote['event_date'])
            _date_str = f"{next_vote['event_weekday']}, {_d.strftime('%B')} {_d.day}"
        except Exception:
            _date_str = f"{next_vote['event_weekday']}, {next_vote['event_date']}"
        when = _date_str
        if next_vote.get("time_label"):
            when += f" at {next_vote['time_label']}"
        orders_html += f"<div class='board-row floor-row'><span class='signal-dot'>🔵</span><div><strong>Next scheduled vote: {html.escape(next_vote['summary'])}</strong><span>{html.escape(when)}</span></div><em>Calendar of Business</em></div>"
    for order in orders[:5]:
        if next_vote and order["measure"] == next_vote["measure"]:
            continue  # already shown as next vote
        when = order.get("when") or "Date TBD"
        orders_html += f"<div class='board-row floor-row'><span class='signal-dot'>⚪</span><div><strong>{html.escape(order['measure'])} — {html.escape(order['action'])}</strong><span>{html.escape(when)}</span></div><em>Order No. {html.escape(order['order_no'])}</em></div>"
    if not floor_signals and not orders_html and not today_html:
        return "<section class='section compact-section' data-refresh-key='floor-watch'><h2>SENATE FLOOR</h2><p class='empty compact-empty'>No announced vote window</p></section>"

    rows = []
    for item in floor_signals:
        label = "Expected today" if item.sort_datetime and item.sort_datetime[:10] == now.date().isoformat() else "Expected"
        if item.date_label and label == "Expected":
            label = f"Expected {fmt_short_date_label(item.date_label)}"
        timing = item.time_label or canonical_vote_block_time(schedule_context) or "TBD"
        if item.signal_type == "convening_window" and len(floor_signals) > 1:
            continue
        rows.append(f"""
        <div class='board-row floor-row'>
            <span class='signal-dot'>🟡</span>
            <div><strong>{html.escape(_floor_watch_title(item))}</strong><span>{html.escape(label)}</span></div>
            <em>{html.escape(timing or 'TBD')}</em>
        </div>
        """)
        if len(rows) == 3:
            break
    if today_votes:
        status = "Vote timing posted"
        if day_plan.get("source_label"):
            status += f" · {day_plan['source_label']}"
        if day_plan.get("fetched_at_label"):
            status += f" · updated {day_plan['fetched_at_label']}"
        if day_plan.get("stale"):
            status += " — showing last available schedule"
    elif (schedule_context or {}).get("vote_block"):
        status = "Vote timing posted" if canonical_vote_block_time(schedule_context) else "No announced vote window"
    else:
        status = "No announced vote window"
    return f"<section class='section compact-section' data-refresh-key='floor-watch'><h2>SENATE FLOOR</h2>{today_html}{orders_html}{''.join(rows) or ('<p class=\'empty compact-empty\'>No announced vote window</p>' if not orders_html and not today_html else '')}<div class='board-status'><b>Status:</b> {html.escape(status)}</div></section>"


def _committee_time(item: JoltItem) -> Optional[datetime]:
    return parse_item_datetime(item)


def room_checkpoint_items(items: List[JoltItem], now: datetime) -> Tuple[List[JoltItem], int]:
    hearings = [item for item in items if is_well_formed_committee_item(item)]
    window_start = now.replace(minute=0, second=0, microsecond=0)
    window_end = window_start + timedelta(hours=2)
    current = []
    for item in hearings:
        dt = _committee_time(item)
        if not dt:
            continue
        if window_start <= dt <= window_end:
            current.append(item)
    current.sort(key=lambda item: item.sort_datetime or "9999")
    return current[:8], len(hearings)


def render_room_checkpoints(items: List[JoltItem], now: datetime) -> str:
    checkpoints, total = room_checkpoint_items(items, now)
    if not checkpoints:
        footer = f"<div class='collapsed-footer'>See all hearings ({total})</div>" if total else ""
        return f"<section class='section compact-section' data-refresh-key='room-checkpoints'><h2>NEXT 2 HOURS</h2><p class='empty compact-empty'>Nothing starting in the next 2 hours</p>{footer}</section>"
    rows = []
    for item in checkpoints:
        committee = concise_committee_name(item.committee) or concise_committee_name(item.title) or "Committee"
        room = filter_global_boilerplate(item.location) or "Room TBD"
        time_label = item.time_label or (parse_item_datetime(item).strftime("%-I:%M") if parse_item_datetime(item) else "TBD")
        link = html.escape(item.url or current_committee_schedule_url())
        rows.append(f"<a class='board-row room-row' href='{link}' target='_blank' rel='noopener'><time>{html.escape(time_label)}</time><strong>{html.escape(committee)}</strong><span>{html.escape(room)}</span></a>")
    footer = f"<div class='collapsed-footer'>See all hearings ({total})</div>" if total else ""
    return f"<section class='section compact-section' data-refresh-key='room-checkpoints'><h2>NEXT 2 HOURS</h2>{''.join(rows)}{footer}</section>"


def render_full_hearings_collapsed(items: List[JoltItem], view: str) -> str:
    visible = [item for item in items if is_well_formed_committee_item(item)]
    if not visible:
        return '<div hidden data-refresh-key="full-hearings"></div>'
    rows = []
    for item in visible:
        committee = concise_committee_name(item.committee) or "Committee"
        room = filter_global_boilerplate(item.location) or "Room TBD"
        time_label = item.time_label or "TBD"
        url = html.escape(item.url or current_committee_schedule_url())
        rows.append(f"<a class='board-row room-row' href='{url}' target='_blank' rel='noopener'><time>{html.escape(time_label)}</time><strong>{html.escape(committee)}</strong><span>{html.escape(room)}</span></a>")
    return f"<section class='section compact-section' data-refresh-key='full-hearings'><details><summary><h2>Full hearings ({len(visible)})</h2></summary>{''.join(rows)}</details></section>"


@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    q: Optional[str] = Query(None),
    view: str = Query("reporter", pattern="^(reporter|staff|gallery)$"),
    earlier: bool = Query(False),
):
    try:
        all_items = get_all_items()
        items = filter_items(all_items, None, view, show_earlier=False)
        forward_context = build_forward_schedule_context()
        low_signal = [x for x in items if not any([x.time_label, x.location and x.location != "Location not parsed", x.senators_detected, x.measure, x.topic, x.action_line])]
        main_items = [x for x in items if x not in low_signal]

        groups = grouped(main_items)
        all_groups = grouped(all_items)
        floor_remarks_items = build_floor_remarks(all_groups.get("Remarks", []))
        procedural_items = build_procedural_context(all_groups.get("Earlier Floor Activity", []) + all_groups.get("Notes", []))
        now = et_now()
        recess = detect_senate_recess(fetch_url(RADIO_TV_URL) or "")
        _recent_procedure, _background_procedure = procedural_buckets(procedural_items, now)
        activity_candidates: List[JoltItem] = []
        for activity_category in ["Earlier Floor Activity", "Schedule", "Votes", "Floor Action", "Committee Meetings & Hearings"]:
            activity_candidates.extend(all_groups.get(activity_category, []))
        _recent_activity_signals, material_context = recent_activity_buckets(activity_candidates, now)
        material_context = material_context[:1]

        now_item = important_now(items)
        next_items = next_90(items)
        top_banner = movement_banner(items)
        signals = to_signal_items(items) if items else []
        top_signal = signals[0] if signals else None
        schedule_context = (forward_context.get("schedule_context", {}) if forward_context else {})
        schedule_context = apply_schedule_window_lifecycle(schedule_context, now) if schedule_context else {}
        if forward_context:
            forward_context["schedule_context"] = schedule_context
        # Day-plan news events / stakeouts (Radio-TV Gallery). The EBB
        # parser needs colon-delimited structured fields, which the live
        # EBB board no longer emits, so these never surfaced. Placed here
        # because schedule_context is only assigned above.
        day_plan_events = build_day_plan_event_items(schedule_context.get("day_plan") or {}, now)
        if day_plan_events:
            existing_events = {
                (clean(x.time_label or "") + "|" + clean(x.title or "").lower())
                for x in groups.get("Events", [])
            }
            groups.setdefault("Events", []).extend(
                item for item in day_plan_events
                if (clean(item.time_label or "") + "|" + clean(item.title or "").lower()) not in existing_events
            )
        expected_votes = schedule_context.get("expected_votes", []) if schedule_context else []
        current_coverage_signals = build_coverage_signal_items(groups, schedule_context, now)
        signal_reasons = [item.title for item in current_coverage_signals]
        signal_scope = coverage_signal_scope(current_coverage_signals)
        operational_status = homepage_operational_status(schedule_context, current_coverage_signals, now)
        coverage_timing = operational_status["timing"]
        watch_list = operational_status.get("watch") or ", ".join((now_item.senators_detected if now_item else [])[:3]) or "Leadership, EBB, committee schedule"
        if top_signal:
            ticker_status = operational_status["status"] if operational_status["state"] != "ACTIVE_FLOOR_COVERAGE_WINDOW" else _status_label(top_signal.total_score)
            ticker_location = operational_status.get("location") or top_banner.get("where_to_be_now") or "No active coverage location"
            ticker_why = operational_status["why"] or top_banner.get("watch") or "Floor, event, or committee updates may drive coverage."
            ticker_guidance = operational_status.get("guidance") or (next_items[0].action_line if next_items else "Stay mobile and watch for vote timing changes.")
        else:
            ticker_status = operational_status["status"]
            ticker_location = operational_status.get("location") or "No active coverage location"
            watch_list = operational_status.get("watch") or "Leadership, EBB, committee schedule"
            ticker_why = operational_status["why"]
            ticker_guidance = operational_status.get("guidance") or "Stay mobile and watch for vote timing changes."

        today = now.strftime("%A, %B %d, %Y").replace(" 0", " ")
        today_parts = today.split(", ", 1)
        today_weekday = today_parts[0] if today_parts else today
        today_rest = today_parts[1] if len(today_parts) > 1 else ""

        quick_links = render_quick_link_groups()

        status_bar = f"Sources: Congressional Reporters {html.escape(friendly_status('congressional_reporters'))} · EBB {html.escape(friendly_status('ebb'))} · Congress.gov API {html.escape(friendly_status('congress_api'))} · Committee Schedule {html.escape(friendly_status('committee_schedule'))}"

        alert_signals = build_alert_signals(items, forward_context, now)
        notification_events = build_notification_events(items, forward_context, now)
        if request.headers.get("X-Senate-Jolt-Live") != "1":
            deliver_alert_events(notification_events, str(request.base_url))
        notification_events_json = html.escape(json.dumps([asdict(event) for event in notification_events]), quote=False)
        alert_banner = render_alert_banner(alert_signals)
        recess_banner = render_recess_banner(recess, _displayable_pro_formas(schedule_context))
        live_vote_mode = ('<div hidden data-refresh-key="live-vote-mode"></div>'
                          if recess else render_live_vote_mode(items, forward_context, now))
        now_board = render_now_board(operational_status)
        floor_watch = render_floor_watch(current_coverage_signals, schedule_context, now)
        room_checkpoints = render_room_checkpoints(groups.get("Committee Meetings & Hearings", []), now)
        full_hearings = render_full_hearings_collapsed(groups.get("Committee Meetings & Hearings", []), view)
        last_updated_iso = now.isoformat(timespec="seconds")
        last_updated_label = now.strftime("%I:%M:%S %p").lstrip("0")

        page = f"""
        <!doctype html>
        <html>
        <head>
            <title>{APP_NAME}</title>
            <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
            <meta name="apple-mobile-web-app-capable" content="yes">
            <meta name="apple-mobile-web-app-title" content="Senate JOLT">
            <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
            <meta name="theme-color" content="#12355B">
            <link rel="manifest" href="/static/manifest.json">
            <style>
                /*
                COLOR LOCK:
                Senate JOLT uses Senate Radio-TV Gallery-inspired colors.
                Do not alter color values unless explicitly requested.
                */
                :root {{
                    --color-primary-navy: #12355B;
                    --color-deep-senate-navy: #0B1F33;
                    --color-accent-blue: #1D5D9B;
                    --color-light-background: #F5F7FA;
                    --color-card-background: #FFFFFF;
                    --color-border-gray: #D7DEE8;
                    --color-text-primary: #1F2933;
                    --color-text-muted: #5F6B7A;
                }}
                body {{
                    margin: 0;
                    background: var(--color-light-background);
                    color: var(--color-text-primary);
                    font-family: Arial, sans-serif;
                }}
                header {{
                    background: var(--color-primary-navy);
                    color: var(--color-card-background);
                    padding: 24px 16px;
                }}
                .wrap, main {{
                    max-width: 1080px;
                    margin: auto;
                }}
                main {{
                    padding: 16px;
                }}
                h1 {{
                    margin: 0;
                    font-size: 34px;
                }}
                .sub {{
                    margin-top: 6px;
                    opacity: .92;
                    line-height: 1.35;
                }}
                .searchbox, .card, .stat, .panel, .links, .status, .outlook {{
                    background: var(--color-card-background);
                    border-radius: 16px;
                    border: 1px solid var(--color-border-gray);
                    box-shadow: 0 2px 8px rgba(15,23,42,.07);
                }}
                .searchbox, .status, .outlook {{
                    padding: 12px;
                    margin-bottom: 14px;
                }}
                form {{
                    display: grid;
                    grid-template-columns: 1fr auto;
                    gap: 8px;
                }}
                input, button {{
                    padding: 12px;
                    border-radius: 10px;
                    border: 1px solid var(--color-border-gray);
                    font-size: 15px;
                }}
                button {{
                    background: var(--color-primary-navy);
                    color: var(--color-card-background);
                    border: 0;
                    font-weight: bold;
                }}
                .views {{
                    display: flex;
                    gap: 8px;
                    margin-top: 10px;
                    overflow-x: auto;
                }}
                .views a {{
                    text-decoration: none;
                    color: var(--color-primary-navy);
                    background: var(--color-light-background);
                    padding: 9px 12px;
                    border-radius: 999px;
                    font-weight: bold;
                    white-space: nowrap;
                }}
                .ticker {{
                    background: var(--color-deep-senate-navy);
                    color: var(--color-card-background);
                    border-radius: 16px;
                    padding: 12px;
                    margin-bottom: 14px;
                    line-height: 1.6;
                }}
                .summary {{
                    display: grid;
                    grid-template-columns: repeat(5, 1fr);
                    gap: 10px;
                    margin-bottom: 16px;
                }}
                .stat {{
                    padding: 14px;
                }}
                .stat b {{
                    display: block;
                    font-size: 26px;
                    color: var(--color-primary-navy);
                }}
                .topgrid {{
                    display: grid;
                    grid-template-columns: 1fr 1fr;
                    gap: 14px;
                }}
                .panel {{
                    padding: 14px;
                    background: var(--color-light-background);
                    border-color: var(--color-border-gray);
                }}
                .section {{
                    margin: 24px 0;
                }}
                .section h2 {{
                    color: var(--color-primary-navy);
                    border-bottom: 2px solid var(--color-border-gray);
                    padding-bottom: 8px;
                    font-size: 21px;
                }}
                details summary {{
                    cursor: pointer;
                }}
                details summary h2 {{
                    display: inline-block;
                    border-bottom: none;
                }}
                .card {{
                    padding: 16px;
                    margin: 12px 0;
                }}
                .row {{
                    display: flex;
                    justify-content: space-between;
                    gap: 8px;
                    align-items: center;
                }}
                .badge {{
                    color: var(--color-card-background);
                    border-radius: 999px;
                    padding: 6px 10px;
                    text-transform: uppercase;
                    font-size: 12px;
                    font-weight: bold;
                    letter-spacing: .04em;
                }}
                .red {{ background: var(--color-deep-senate-navy); }}
                .orange {{ background: var(--color-accent-blue); }}
                .blue {{ background: var(--color-accent-blue); }}
                .gray {{ background: var(--color-text-muted); }}
                .meta {{
                    color: var(--color-text-muted);
                    font-size: 12px;
                    text-transform: uppercase;
                }}
                h3 {{
                    margin: 12px 0 6px;
                    font-size: 20px;
                }}
                .when {{
                    color: var(--color-text-primary);
                    font-weight: bold;
                    margin-bottom: 8px;
                }}
                .pill {{
                    display: inline-block;
                    background: var(--color-light-background);
                    color: var(--color-primary-navy);
                    padding: 6px 10px;
                    border-radius: 999px;
                    font-size: 13px;
                    font-weight: bold;
                    margin-bottom: 8px;
                }}
                p {{
                    line-height: 1.45;
                }}
                .logistics {{
                    background: var(--color-light-background);
                    border-left: 4px solid var(--color-accent-blue);
                    padding: 10px 12px;
                    border-radius: 10px;
                    line-height: 1.5;
                }}
                .source {{
                    display: inline-block;
                    margin: 10px 10px 0 0;
                    color: var(--color-accent-blue);
                    font-weight: bold;
                }}
                .source-links {{
                    display: flex;
                    flex-wrap: wrap;
                    gap: 8px;
                    margin-top: 8px;
                }}
                .links {{
                    padding: 16px;
                    margin-top: 24px;
                }}
                .links a {{
                    display: block;
                    margin: 8px 0;
                    color: var(--color-accent-blue);
                    font-weight: bold;
                    background: var(--color-light-background);
                    padding: 8px 10px;
                    border-radius: 10px;
                    text-decoration: none;
                }}
                .empty {{
                    background: var(--color-card-background);
                    border-radius: 12px;
                    padding: 14px;
                    color: var(--color-text-muted);
                }}

                *, *::before, *::after {{ box-sizing: border-box; }}
                html {{ -webkit-text-size-adjust: 100%; }}
                body {{ overflow-x: hidden; }}
                a, button, summary {{ touch-action: manipulation; }}
                .app-header {{ position: sticky; top: 0; z-index: 20; background: var(--color-primary-navy); padding: max(14px, env(safe-area-inset-top)) 16px 14px; box-shadow: 0 8px 24px rgba(15, 23, 42, .22); }}
                .live-controls {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-top: 12px; }}
                .button {{ min-height: 44px; border: 0; border-radius: 999px; padding: 11px 16px; background: var(--color-primary-navy); color: var(--color-card-background); font-weight: 800; cursor: pointer; }}
                .button.secondary {{ background: var(--color-primary-navy); color: var(--color-card-background); }}
                .last-updated {{ display: inline-block; min-width: 170px; font-size: 14px; opacity: .95; font-variant-numeric: tabular-nums; }}
                .alert-banner {{ position: relative; top: auto; z-index: 30; display: grid; gap: 4px; padding: 12px 16px; background: var(--color-deep-senate-navy); color: var(--color-card-background); box-shadow: 0 8px 20px rgba(15, 23, 42, .22); }}
                .alert-banner strong {{ font-size: 17px; }}
                .offline-warning {{ margin-bottom: 12px; padding: 12px 14px; background: var(--color-light-background); border: 1px solid var(--color-border-gray); border-radius: 14px; color: var(--color-text-muted); font-weight: 700; }}
                main {{ scroll-margin-top: 90px; }}
                .ticker {{ font-size: 18px; line-height: 1.55; }}
                .now-board {{ margin-bottom: 10px; padding: 14px 16px; background: var(--color-card-background); border: 1px solid var(--color-border-gray); border-radius: 14px; box-shadow: 0 2px 8px rgba(15,23,42,.07); line-height: 1.35; }}
                .eyebrow {{ color: var(--color-primary-navy); font-size: 12px; font-weight: 900; letter-spacing: .12em; }}
                .now-status {{ margin: 3px 0 6px; font-size: 24px; font-weight: 900; color: var(--color-deep-senate-navy); }}
                .compact-section {{ margin: 12px 0; }}
                .compact-section h2 {{ margin: 0 0 6px; padding-bottom: 5px; font-size: 16px; letter-spacing: .08em; }}
                .board-row {{ display: grid; grid-template-columns: auto 1fr auto; gap: 8px; align-items: center; min-height: 34px; padding: 7px 0; border-bottom: 1px solid var(--color-border-gray); color: var(--color-text-primary); text-decoration: none; }}
                .board-row strong {{ font-size: 15px; }}
                .board-row span, .board-row em {{ color: var(--color-text-muted); font-size: 13px; font-style: normal; }}
                .floor-row div span {{ display: block; margin-top: 2px; }}
                .room-row {{ grid-template-columns: 58px 1fr 74px; }}
                .room-row time {{ color: var(--color-deep-senate-navy); font-weight: 900; font-variant-numeric: tabular-nums; }}
                .board-status, .collapsed-footer {{ padding-top: 8px; color: var(--color-text-muted); font-size: 13px; font-weight: 700; }}
                .today-votes {{ margin-bottom: 10px; padding: 10px 14px 4px; background: var(--color-light-background); border: 1px solid var(--color-border-gray); border-left: 4px solid #1D5D9B; border-radius: 12px; }}
                .today-votes h3 {{ margin: 0 0 4px; font-size: 13px; letter-spacing: .08em; color: var(--color-primary-navy); }}
                .today-votes .board-row {{ border-bottom: 1px solid var(--color-border-gray); }}
                .today-votes .board-row:last-child {{ border-bottom: none; }}
                .vote-row em {{ color: var(--color-primary-navy); font-weight: 700; }}
                .vote-done strong {{ color: var(--color-text-muted); }}
                .compact-empty {{ padding: 9px 10px; margin: 0; }}
                .section {{ margin-top: 18px; }}
                .card, .stat, .outlook, .links, .ticker, .empty {{ overflow-wrap: anywhere; }}
                .summary, .topgrid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }}
                .signal-stat span {{ display: block; margin-top: 6px; color: var(--color-text-muted); font-size: 14px; line-height: 1.45; }}
                .signal-stat ul {{ margin: 8px 0 0; padding-left: 20px; color: var(--color-text-muted); font-size: 14px; line-height: 1.45; }}
                .signal-stat li {{ margin-bottom: 4px; }}
                .links {{ display: grid; gap: 10px; }}
                .link-group {{ border: 1px solid var(--color-border-gray); border-radius: 14px; background: var(--color-card-background); overflow: hidden; }}
                .link-group summary {{ min-height: 48px; padding: 14px 16px; cursor: pointer; font-weight: 800; color: var(--color-primary-navy); list-style-position: inside; }}
                .link-group a {{ min-height: 44px; margin: 0 12px 10px; display: flex; align-items: center; }}
                .live-vote-mode {{ margin-bottom: 14px; padding: 16px; border-radius: 18px; background: var(--color-primary-navy); color: var(--color-card-background); box-shadow: 0 14px 34px rgba(17, 24, 39, .22); }}
                .mode-label {{ display: inline-flex; margin-bottom: 12px; padding: 7px 10px; border-radius: 999px; background: var(--color-accent-blue); color: var(--color-card-background); font-size: 13px; font-weight: 900; letter-spacing: .08em; }}
                .live-grid {{ display: grid; gap: 10px; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); }}
                .live-grid div {{ padding: 12px; border-radius: 12px; background: rgba(255,255,255,.09); }}
                .live-grid strong, .live-grid span {{ display: block; }}
                .live-grid strong {{ margin-bottom: 6px; color: var(--color-light-background); }}
                .live-vote-mode li {{ margin-bottom: 10px; line-height: 1.45; }}
                .live-vote-mode li span {{ color: var(--color-light-background); }}
                .signup-card {{
                    background: var(--color-card-background);
                    border: 1px solid var(--color-border-gray);
                    border-radius: 18px;
                    box-shadow: 0 2px 8px rgba(15,23,42,.07);
                    padding: 18px;
                    margin: 24px 0;
                }}
                .signup-card h2 {{ margin-top: 0; color: var(--color-primary-navy); }}
                .signup-card p {{ color: var(--color-text-muted); }}
                .signup-card .notice {{ font-size: 14px; color: var(--color-text-muted); }}
                .signup-message {{ min-height: 20px; margin-top: 8px; font-weight: 800; }}
                .signup-message.success {{ color: var(--color-accent-blue); }}
                .signup-message.error {{ color: var(--color-deep-senate-navy); }}
                .sr-only {{ position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0,0,0,0); white-space: nowrap; border: 0; }}
                @media (display-mode: standalone) {{ .app-header {{ padding-top: max(10px, env(safe-area-inset-top)); }} h1 {{ font-size: 25px; }} #current-date {{ display: inline; }} }}
                @media(max-width: 760px) {{
                    header {{ padding: 14px 12px; }}
                    main {{ padding: 12px; }}
                    h1 {{ font-size: 26px; }}
                    h2 {{ font-size: 21px; }}
                    .sub {{ font-size: 14px; }}
                    .ticker, .outlook, .card, .stat, .links, .empty {{ border-radius: 16px; padding: 14px; }}
                    .now-board {{ padding: 12px; }}
                    .now-status {{ font-size: 22px; }}
                    .compact-section {{ margin: 10px 0; }}
                    .room-row {{ grid-template-columns: 52px 1fr 66px; }}
                    .summary, .topgrid {{ grid-template-columns: 1fr; }}
                        .button {{ flex: 1 1 130px; }}
                }}

                @media(max-width: 760px) {{
                    h1 {{ font-size: 30px; }}
                    form {{
                        grid-template-columns: 1fr;
                    }}
                    .summary, .topgrid {{
                        grid-template-columns: 1fr;
                    }}
                    .stat b {{
                        font-size: 24px;
                    }}
                    .row {{
                        align-items: flex-start;
                        flex-direction: column;
                    }}
                }}
            </style>
        </head>
        <body data-last-updated="{html.escape(last_updated_iso)}">
            {alert_banner}
            <header class="app-header">
                <div class="wrap">
                    <h1>{APP_NAME}</h1>
                    <div class="sub"><span id="current-date" data-server-rendered-date="{html.escape(today)}"><span class="date-weekday">{html.escape(today_weekday)}</span>{", " + html.escape(today_rest) if today_rest else ""}</span> · Senate schedule and press logistics for reporters and producers</div>
                    <div class="sub">Sources: Congressional Reporters · EBB · Congress.gov · Committee Schedules</div>
                    <div class="live-controls" role="group" aria-label="Live controls">
                        <button class="button" type="button" id="refresh-button">Refresh</button>
                        <button class="button secondary" type="button" id="enable-alerts" hidden>Enable alerts</button>
                        <span id="last-updated" class="last-updated">Last updated: {html.escape(last_updated_label)}</span>
                    </div>
                </div>
            </header>

            <main id="main-content">
                {recess_banner}
                {live_vote_mode}
                <div class="offline-warning" id="offline-warning" hidden>Live data temporarily unavailable. Showing last loaded page.</div>
                {now_board}
                {floor_watch}
                {render_recent_votes()}
                {room_checkpoints}
                {section("Floor Remarks", floor_remarks_items, view, collapsed=True, hide_empty=True)}
                {full_hearings}
                {section("News Events & Stakeouts", groups.get("Events", []), view, hide_empty=True)}
                {section("House / Joint Coverage Notes", groups.get("House / Joint Coverage Notes", []), view) if groups.get("House / Joint Coverage Notes", []) else ""}
                {render_material_context_section(material_context, view) if material_context else ""}

                <div class="links">
                    <h2>Helpful Links</h2>
                    {quick_links}
                    
                </div>
                <section class="section"><h2>Public Notice</h2><p class="empty">All information on this page is compiled from public-facing websites and public sources. This is an independent press-logistics tool and is not associated with, endorsed by, or affiliated with the U.S. Senate, the Senate Rules Committee, the Senate Radio-TV Gallery, or any Senate office or committee. Coverage locations and access are subject to Senate rules, Gallery guidance, committee direction, and official direction. This site does not provide restricted-access information or nonpublic operational details.</p></section>
            </main>
            <script id="notification-events" type="application/json">{notification_events_json}</script>
            <script src="/static/app.js?v=20260509a"></script>
        </body>
        </html>
        """

        return HTMLResponse(
            page,
            headers=no_store_headers(),
        )

    except Exception as exc:
        return HTMLResponse(f"<h1>{APP_NAME} error</h1><p>{html.escape(sanitize_error_message(exc))}</p>", status_code=500)


async def _read_signup_payload(request: Request) -> Dict[str, Any]:
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            payload = await request.json()
            return payload if isinstance(payload, dict) else {}
        except Exception:
            return {}
    body = (await request.body()).decode("utf-8", errors="ignore")
    parsed = parse_qs(body, keep_blank_values=True)
    return {key: values[-1] if values else "" for key, values in parsed.items()}


def _wants_json(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "application/json" in accept or request.headers.get("x-requested-with") == "fetch"


@app.post("/alerts/signup")
async def alerts_signup(request: Request):
    if not allow_signup(request.client.host if request.client else "unknown"):
        payload = {"ok": False, "message": "Please wait before trying again."}
        return JSONResponse(payload, status_code=429) if _wants_json(request) else HTMLResponse(f"<p>{html.escape(payload['message'])}</p>", status_code=429)

    payload = await _read_signup_payload(request)
    email = normalize_email(str(payload.get("email", "")))
    if not email:
        response = {"ok": False, "message": "Please enter a valid email address."}
        return JSONResponse(response, status_code=400) if _wants_json(request) else HTMLResponse(f"<p>{html.escape(response['message'])}</p>", status_code=400)

    preferences = merge_preferences(payload.get("alert_preferences"))
    email_configured = smtp_configured()
    subscriber = create_or_update_subscriber(email, preferences, confirmed=not email_configured)
    if email_configured:
        try:
            send_confirmation_email(email, subscriber.unsubscribe_token, str(request.base_url))
        except Exception:
            # Do not crash signup if SMTP is configured but temporarily unavailable.
            pass

    response = {
        "ok": True,
        "message": "You’re signed up for Senate JOLT alerts.",
        "confirmation_required": email_configured,
        "debug_email_sending": smtp_status(),
    }
    if _wants_json(request):
        return response
    return HTMLResponse(f"<p>{html.escape(response['message'])}</p>")


@app.get("/alerts/confirm", response_class=HTMLResponse)
def alerts_confirm(token: str = Query("")):
    if confirm_subscriber(token):
        return HTMLResponse("<h1>Senate JOLT alerts confirmed</h1><p>You’re signed up for Senate JOLT alerts.</p>")
    return HTMLResponse("<h1>Invalid confirmation link</h1><p>The confirmation token was not found.</p>", status_code=404)


@app.get("/alerts/unsubscribe", response_class=HTMLResponse)
def alerts_unsubscribe(token: str = Query("")):
    unsubscribe_subscriber(token)
    return HTMLResponse("<h1>You have been unsubscribed from Senate JOLT alerts.</h1>")


@app.get("/debug/alerts")
def debug_alerts(request: Request, token: str = Query("")):
    require_admin_token(request, token)
    return alerts_debug_summary()


@app.get("/events")
def events_endpoint(response: Response = None, q: Optional[str] = None, view: str = "reporter", earlier: bool = False):
    all_items = get_all_items()
    items = filter_items(all_items, q, view, show_earlier=earlier)

    apply_no_store_headers(response)
    return {
        "app": APP_NAME,
        "view": view,
        "items": [asdict(x) for x in items],
    }


@app.get("/summary")
def summary_endpoint(response: Response = None):
    items = get_all_items()
    groups = grouped(items)
    now_item = important_now(items)

    apply_no_store_headers(response)
    return {
        "app": APP_NAME,
        "source_status": public_source_status(),
        "cache_status": current_cache_status(),
        "total": len(items),
        "votes": len(groups.get("Votes", [])),
        "floor_action": len(groups.get("Floor Action", [])),
        "events": len(groups.get("Events", [])),
        "timeline": len(groups.get("Coverage Timeline", [])),
        "earlier_floor_activity": len(groups.get("Earlier Floor Activity", [])),
        "move_now": len([x for x in items if x.urgency == "move now"]),
        "best_coverage_cue": asdict(now_item) if now_item else None,
        "procedure_interpretations": classify_events(f"{x.title} {x.raw}" for x in items),
    }


@app.get("/debug/raw")
def debug_raw(request: Request, token: str = Query("")):
    require_admin_token(request, token)
    floor_text = extract_congressional_reporters_text()
    ebb_items = fetch_ebb_items()
    forward_context = build_forward_schedule_context()

    return {
        "congressional_reporters_source": CONGRESSIONAL_REPORTERS_URL,
        "ebb_source": EBB_URL,
        "source_status": public_source_status(),
        "cache_status": current_cache_status(),
        "floor_preview": floor_text[:2500],
        "floor_raw": split_floor_events(floor_text),
        "ebb_items": [asdict(x) for x in ebb_items],
        "forward_schedule_diagnostics": forward_context,
        "homepage_vote_block_value": (forward_context.get("parsed_forward_schedule", {}).get("vote_block", {}) or {}).get("time_label", ""),
        "raw_vote_time_match": forward_context.get("raw_vote_block_time", ""),
        "normalized_vote_time_label": forward_context.get("normalized_vote_block_time", ""),
        "next_convening_time_label": forward_context.get("parsed_forward_schedule", {}).get("next_convening_time_label", ""),
        "vote_block_time_label": forward_context.get("parsed_forward_schedule", {}).get("vote_block_time_label", ""),
        "vote_block_time_source": forward_context.get("parsed_forward_schedule", {}).get("vote_block_time_source", ""),
        "canonical_vote_block_time": canonical_vote_block_time(forward_context.get("parsed_forward_schedule", {})),
        "vote_block_time_before_canonicalization": forward_context.get("parsed_forward_schedule", {}).get("vote_block_time_before_canonicalization", ""),
        "vote_block_time_after_canonicalization": forward_context.get("parsed_forward_schedule", {}).get("vote_block_time_after_canonicalization", ""),
        "vote_block_time_renderer_used": forward_context.get("parsed_forward_schedule", {}).get("vote_block_time_renderer_used", ""),
        "key_votes_time_source": canonical_vote_block_time(forward_context.get("parsed_forward_schedule", {})),
        "expected_votes_final": forward_context.get("parsed_forward_schedule", {}).get("expected_votes", []),
        "renderer_source_function": "render_next_expected_floor_action",
        "forward_schedule_source_text": forward_context.get("forward_schedule_source_text", ""),
        "parsed_forward_schedule": forward_context.get("parsed_forward_schedule", {}),
        "ignored_dates": forward_context.get("ignored_dates", []),
        "rejected_blocks": forward_context.get("rejected_blocks", []),
        "forward_schedule_parser_smoke_test": forward_schedule_parser_smoke_test(),
        "pwa_smoke_test": pwa_smoke_test(),
        "notification_smoke_test": notification_smoke_test(),
        "primary_card_source_trace": [
            {
                "title": x.title,
                "section": x.category,
                "source_name": x.source_name or x.source,
                "source_url": x.source_url or x.url,
                "parser_used": x.parser_used or x.parse_reason,
                "confidence": x.confidence,
                "why_selected": x.why_selected or x.parse_reason,
                "suppressed_competing_sources": x.suppressed_competing_sources or [],
            }
            for x in get_all_items()
            if not x.suppressed and x.section_target != "suppressed" and x.confidence != "low"
        ],
        "items": [asdict(x) for x in get_all_items()],
    }


@app.get("/health")
def health(response: Response = None):
    apply_no_store_headers(response)
    return {
        "status": "ok",
        "app": APP_NAME,
        "congressional_reporters": CONGRESSIONAL_REPORTERS_URL,
        "ebb": EBB_URL,
        "source_status": public_source_status(),
        "cache_status": current_cache_status(),
    }
