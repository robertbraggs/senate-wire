"""Today's Senate day plan, parsed from the public pages JOLT already fetches.

Primary source: the Senate Radio-TV Gallery homepage (radiotv.senate.gov).
It publishes the day's floor & vote schedule, news events / stakeouts, and
committee hearings in dated sections. It is the page the Morning Jolt email
is compiled from, so what it states is the day plan.

Fallback source: the Daily Press Gallery "Senate schedule" page
(dailypress.senate.gov), which carries the same day plan as prose.

Only what a source states is returned -- no vote, time, or measure is ever
invented. A plan is returned only for the requested date; a page that
carries another day's schedule yields None, so a stale page can never
pose as today's plan.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time
from typing import Dict, List, Optional, Tuple

RADIO_TV_URL = "https://www.radiotv.senate.gov/"
DAILY_PRESS_URL = "https://www.dailypress.senate.gov/"

_WEEKDAY_DATE_RE = re.compile(
    r"(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s+"
    r"([A-Za-z]+)\s+(\d{1,2}),\s+(\d{4})",
    re.I,
)
_TIME_TOKEN_RE = re.compile(
    r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\.?",
    re.I,
)
# Room / location tokens distinctive enough to lift out of a title.
_LOCATION_RE = re.compile(
    r"(S-?\d{3}(?:/SRTVG Studio)?|SRTVG Studio|SH-\d+|SR-\d+|SD-\d+|"
    r"Ohio Clock Corridor|House Triangle)",
)
_NOMINATION_OF_RE = re.compile(
    r"nomination of\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2})",
)
_NOMINATION_SHORT_RE = re.compile(r"([A-Z][a-z]+)\s+nomination\b")
_VOTE_START_RE = re.compile(
    r"(Confirmation of|Cloture on|Motion to proceed to|"
    r"Motion to invoke cloture on|Passage of|Adoption of)",
    re.I,
)
_EVENT_KIND_RE = re.compile(
    r"(STAKEOUT|PRESS CONFERENCE|MEDIA AVAILABILITY|BRIEFING|"
    r"PHOTO SPRAY|CAMERA SPRAY)",
    re.I,
)
_COUNT_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}


def _clean(text: str) -> str:
    return " ".join((text or "").replace("\xa0", " ").split()).strip()


def _parse_time_token(raw: str) -> Optional[time]:
    m = _TIME_TOKEN_RE.search(raw or "")
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    if m.group(3).lower() == "p" and hour != 12:
        hour += 12
    if m.group(3).lower() == "a" and hour == 12:
        hour = 0
    try:
        return time(hour, minute)
    except ValueError:
        return None


def _time_label(t: Optional[time]) -> str:
    """App house style: '11:30 a.m.' (matches main.fmt_time)."""
    if not t:
        return ""
    hour = t.hour % 12 or 12
    return f"{hour}:{t.minute:02d} {'a.m.' if t.hour < 12 else 'p.m.'}"


def _sort_datetime(d: date, t: Optional[time]) -> Optional[str]:
    if not t:
        return None
    return datetime.combine(d, t).isoformat(timespec="seconds")


def _parse_weekday_date(text: str) -> Optional[date]:
    m = _WEEKDAY_DATE_RE.search(text or "")
    if not m:
        return None
    try:
        return datetime.strptime(
            f"{m.group(2)} {m.group(3)} {m.group(4)}", "%B %d %Y"
        ).date()
    except ValueError:
        return None


def _today_date_label(today: date) -> str:
    return today.strftime("%A, %B %d, %Y").replace(" 0", " ")


def _measure_from_action(action: str) -> Tuple[Optional[str], Optional[str]]:
    """Return (measure, calendar_no) named by a vote action, if any."""
    raw = action or ""
    cal = re.search(r"(?:Cal\.?|Calendar)\s*#\s*(\d+)", raw, flags=re.I)
    calendar_no = cal.group(1) if cal else None
    for pattern, fmt in [
        (r"S\.?\s*J\.?\s*Res\.?\s*(\d+)", "S.J.Res.{}"),
        (r"H\.?\s*J\.?\s*Res\.?\s*(\d+)", "H.J.Res.{}"),
        (r"H\.?\s*R\.?\s*(\d+)", "H.R.{}"),
        (r"S\.?\s*(\d+)", "S.{}"),
    ]:
        mm = re.search(pattern, raw, flags=re.I)
        if mm:
            return fmt.format(mm.group(1)), calendar_no
    if cal:
        return f"Cal. #{calendar_no}", calendar_no
    nom = _NOMINATION_OF_RE.search(raw)
    if nom:
        return f"{nom.group(1).split()[-1]} nomination", calendar_no
    short = _NOMINATION_SHORT_RE.search(raw)
    if short:
        return f"{short.group(1)} nomination", calendar_no
    return None, calendar_no


def measure_from_action(action: str) -> Optional[str]:
    """Measure named by a vote action (nomination surname or bill/resolution).

    Public wrapper for dedupe matching: "Motion to invoke cloture on the
    Pemberton nomination" and "Cloture on the Pemberton nomination" both
    name "Pemberton nomination".
    """
    measure, _ = _measure_from_action(action)
    return measure


def vote_procedure(action: str) -> str:
    """Procedure named by a vote action string.

    "Motion to invoke cloture on X" and "Cloture on X" are both cloture;
    "Confirmation of the X nomination" is confirmation.
    """
    text = _clean(action or "").lower()
    if "cloture" in text:
        return "cloture"
    if "confirmation" in text:
        return "confirmation"
    if "motion to proceed" in text:
        return "motion to proceed"
    if "passage" in text:
        return "passage"
    if "adoption" in text:
        return "adoption"
    return ""


def _dedupe_votes(votes: List[Dict]) -> List[Dict]:
    seen = set()
    unique = []
    for v in votes:
        # Same vote, different wording: the Radio-TV page states the
        # 11:30 a.m. cloture twice -- once as a ripening motion
        # ("Motion to invoke cloture on the Pemberton nomination") and
        # once in the scheduled roll-call list ("Cloture on the
        # Pemberton nomination"). Key on time + procedure + measure so
        # the vote appears once; keep the first (fuller) wording.
        procedure = vote_procedure(v.get("action") or "")
        measure = (v.get("measure") or "").lower()
        if procedure and measure:
            key = (v.get("time_label"), procedure, measure)
        else:
            key = (v.get("time_label"), (v.get("action") or "").lower())
        if key in seen:
            continue
        seen.add(key)
        unique.append(v)
    unique.sort(key=lambda v: (v.get("sort_datetime") is None, v.get("sort_datetime") or "9999"))
    return unique


def _split_action_chunk(chunk: str, when: time, today: date) -> List[Dict]:
    """Split one timed chunk into votes at action-keyword boundaries.

    A chunk like "Confirmation of the Pemberton nomination Cloture on the
    West nomination" is two votes at the same time.
    """
    votes = []
    starts = [m.start() for m in _VOTE_START_RE.finditer(chunk)]
    if not starts:
        return votes
    starts.append(len(chunk))
    for i in range(len(starts) - 1):
        action = _clean(chunk[starts[i]:starts[i + 1]]).strip(" .;")
        if len(action) < 8:
            continue
        measure, calendar_no = _measure_from_action(action)
        votes.append({
            "time": _time_label(when),
            "time_label": _time_label(when),
            "sort_datetime": _sort_datetime(today, when),
            "action": action,
            "measure": measure,
            "calendar_no": calendar_no,
            "note": "",
        })
    return votes


def _recess_label(floor_text: str) -> str:
    """'12:00–2:15 PM' style label from a 'recess from X-Y' sentence."""
    m = re.search(
        r"recess\s+from\s+(\d{1,2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?)\s*[-–]\s*"
        r"(\d{1,2}:\d{2}\s*[ap]\.?m\.?)",
        floor_text, flags=re.I)
    if not m:
        return ""
    end = _parse_time_token(m.group(2))
    if not end:
        return ""
    start = _parse_time_token(m.group(1))
    if start is None:
        # Hour-only start ("12-2:15pm") inherits the end's meridiem.
        hm = re.match(r"(\d{1,2})(?::(\d{2}))?", _clean(m.group(1)))
        if not hm:
            return ""
        hour = int(hm.group(1))
        minute = int(hm.group(2) or 0)
        if end.hour >= 12 and hour < 12:
            hour += 12
        if end.hour < 12 and hour == 12:
            hour = 0
        try:
            start = time(hour, minute)
        except ValueError:
            return ""
    return f"{_time_label(start)}–{_time_label(end)}"


def parse_radio_tv_day_plan(text: str, today: date) -> Optional[Dict]:
    """Parse the Radio-TV Gallery homepage day plan for `today`."""
    flat = _clean(text)
    if not flat:
        return None

    floor_start = flat.find("Floor & Vote Schedule")
    if floor_start < 0:
        return None
    news_start = flat.find("News Events", floor_start)
    committee_start = flat.rfind("Committee Hearings Schedule")
    gallery_end = flat.find("RADIO-TV GALLERIES", news_start) if news_start >= 0 else -1

    floor_text = flat[floor_start:news_start if news_start > floor_start else len(flat)]
    news_text = ""
    if news_start >= 0:
        news_end = gallery_end if gallery_end > news_start else (
            committee_start if committee_start > news_start else len(flat))
        news_text = flat[news_start:news_end]
    committee_text = ""
    if committee_start > floor_start:
        live_feed = flat.find("Live Floor Feed", committee_start)
        committee_text = flat[committee_start:live_feed if live_feed > committee_start else len(flat)]

    # Every dated section must be today; a stale-dated page yields no plan.
    if _parse_weekday_date(floor_text[:200]) != today:
        return None
    for section in (news_text, committee_text):
        if not section:
            continue
        header_date = _parse_weekday_date(section[:200])
        if header_date is not None and header_date != today:
            return None

    plan: Dict = {
        "date": today.isoformat(),
        "date_label": _today_date_label(today),
        "convene_time": "",
        "recess": "",
        "votes": [],
        "news_events": [],
        "committees": [],
        "source": "radio_tv",
        "source_label": "Senate Radio-TV Gallery",
        "source_url": RADIO_TV_URL,
    }

    # --- Floor & vote schedule ---
    m = re.search(
        r"(?:reconvene|convene)\s+at\s+(\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?)",
        floor_text, flags=re.I)
    if m:
        plan["convene_time"] = _time_label(_parse_time_token(m.group(1)))
    plan["recess"] = _recess_label(floor_text)

    # Cloture motions ripening: "Cloture motions filed on ..., will ripen
    # at 11:30am." The measure comes from the resume-consideration line.
    resume = re.search(
        r"resume consideration of\s+(?:the\s+)?(.+?)\s+nomination",
        floor_text, flags=re.I)
    resume_measure = None
    if resume:
        resume_measure = f"{resume.group(1).split()[-1]} nomination"
    m = re.search(r"will ripen at\s+(\d{1,2}:\d{2}\s*[ap]\.?m\.?)", floor_text, flags=re.I)
    if m:
        when = _parse_time_token(m.group(1))
        if when:
            plan["votes"].append({
                "time": _time_label(when),
                "time_label": _time_label(when),
                "sort_datetime": _sort_datetime(today, when),
                "action": "Motion to invoke cloture on the "
                            f"{resume_measure}" if resume_measure else "Motion to invoke cloture",
                "measure": resume_measure,
                "calendar_no": None,
                "note": "Cloture motion ripens.",
            })

    # Scheduled roll-call list: "The following roll call votes are scheduled:"
    m = re.search(r"The following roll call votes are scheduled:\s*(.+)", floor_text, flags=re.I)
    if m:
        rest = re.split(r"\s*\*{2,}\s*", m.group(1))[0]
        tokens = list(_TIME_TOKEN_RE.finditer(rest))
        for i, tok in enumerate(tokens):
            when = _parse_time_token(tok.group(0))
            if not when:
                continue
            chunk = rest[tok.end():tokens[i + 1].start() if i + 1 < len(tokens) else len(rest)]
            plan["votes"].extend(_split_action_chunk(chunk, when, today))

    plan["votes"] = _dedupe_votes(plan["votes"])

    # --- News events / stakeouts ---
    if news_text:
        body = re.sub(r"^News Events\s*", "", news_text, flags=re.I)
        body = re.sub(
            r"(Tuesday|Monday|Wednesday|Thursday|Friday|Saturday|Sunday),\s+"
            r"[A-Za-z]+\s+\d{1,2},\s+\d{4}\s*",
            "", body, flags=re.I)
        # Entries are anchored on their kind keyword; a time token directly
        # before the keyword ("11:30 AM PRESS CONFERENCE ...") belongs to
        # the same entry.
        kind_positions = list(_EVENT_KIND_RE.finditer(body))
        for i, km in enumerate(kind_positions):
            entry_start = km.start()
            prefix = body[max(0, entry_start - 16):entry_start]
            tm = _TIME_TOKEN_RE.search(prefix)
            entry_end = kind_positions[i + 1].start() if i + 1 < len(kind_positions) else len(body)
            chunk = body[entry_start:entry_end]
            if tm:
                chunk = tm.group(0) + " " + chunk
            chunk = _clean(chunk)
            if len(chunk) < 10:
                continue
            when = _parse_time_token(chunk)
            kind = km.group(1).upper()
            loc_m = None
            for loc in _LOCATION_RE.finditer(chunk):
                loc_m = loc  # last room-like token wins
            location = loc_m.group(0) if loc_m else ""
            title = chunk
            if loc_m:
                title = _clean(title[:loc_m.start()] + title[loc_m.end():])
            title = title.replace("*", "")
            title = re.sub(r"\d{1,2}:\d{2}\s*(?:AM|PM|a\.m\.|p\.m\.)", "", title, flags=re.I)
            title = _clean(title).rstrip(".").strip()
            title = re.sub(r"\s+at$", "", title, flags=re.I)
            title = _clean(title)
            if not title:
                continue
            plan["news_events"].append({
                "time": _time_label(when),
                "time_label": _time_label(when),
                "sort_datetime": _sort_datetime(today, when),
                "kind": kind,
                "title": title,
                "location": location,
            })

    # --- Committee hearings ---
    if committee_text:
        body = re.sub(r"^Committee Hearings Schedule\s*", "", committee_text, flags=re.I)
        body = re.sub(
            r"(Tuesday|Monday|Wednesday|Thursday|Friday|Saturday|Sunday),\s+"
            r"[A-Za-z]+\s+\d{1,2},\s+\d{4}\s*",
            "", body, flags=re.I)
        tokens = list(_TIME_TOKEN_RE.finditer(body))
        for i, tok in enumerate(tokens):
            when = _parse_time_token(tok.group(0))
            if not when:
                continue
            chunk = body[tok.end():tokens[i + 1].start() if i + 1 < len(tokens) else len(body)]
            chunk = _clean(chunk)
            if len(chunk) < 8:
                continue
            cm = re.search(
                r"^(.*?)\s+(Business meeting|Hearing|Markup|Briefing)\b(.*)$",
                chunk, flags=re.I)
            if not cm:
                continue
            committee = _clean(cm.group(1))
            title = _clean(cm.group(2) + cm.group(3))
            title = title.split(".")[0].strip() + "."
            title = re.sub(r"\s+Coverage:.*$", "", title, flags=re.I)
            loc_m = _LOCATION_RE.search(chunk)
            location = loc_m.group(0) if loc_m else ""
            if not committee or len(committee) > 80:
                continue
            plan["committees"].append({
                "time": _time_label(when),
                "time_label": _time_label(when),
                "sort_datetime": _sort_datetime(today, when),
                "committee": committee,
                "title": title,
                "location": location,
            })

    if not plan["votes"] and not plan["news_events"] and not plan["committees"]:
        return None
    return plan


def _clean_action(part: str) -> str:
    """Trim a Daily Press vote clause to the vote itself, keeping the measure."""
    part = _clean(part)
    m = re.search(
        r"^(.*?)(?:,?\s+providing for\s+.*|"
        r",?\s+authorizing\s+.*|"
        r",?\s+if cloture (?:has been|is) invoked.*|"
        r",?\s+followed by\s+.*)$",
        part, flags=re.I)
    if m and len(_clean(m.group(1))) >= 8:
        part = _clean(m.group(1))
    # Nomination actions end at the nominee's name.
    nom = _NOMINATION_OF_RE.search(part)
    if nom:
        verb = part[:nom.start()].strip()
        last = nom.group(1).split()[-1]
        if "confirmation" in verb.lower():
            part = f"Confirmation of the {last} nomination"
        elif "cloture" in verb.lower():
            part = f"Motion to invoke cloture on the {last} nomination"
        else:
            part = _clean(f"{verb} the {last} nomination")
    else:
        # Measure actions end at the measure (plus a companion measure).
        mm = re.search(
            r"\b((?:Cal\.?|Calendar)\s*#\s*\d+|S\.?\s*J\.?\s*Res\.?\s*\d+|"
            r"H\.?\s*J\.?\s*Res\.?\s*\d+|H\.?\s*R\.?\s*\d+|S\.?\s*\d+)\b",
            part, flags=re.I)
        if mm:
            end = mm.end()
            tail = part[end:end + 40]
            companion = re.search(
                r"^\s*,\s*((?:S|H)\.?\s*J\.?\s*Res\.?\s*\d+|SJRes\d+|HJRes\d+)", tail, flags=re.I)
            if companion:
                end += companion.end()
            part = _clean(part[:end])
    part = re.sub(r"\s+,", ",", part)
    part = re.sub(r",\s+", ", ", part)
    part = re.sub(r"\bCal\s+#", "Cal. #", part)
    part = re.sub(r"\bSJRes(\d+)", r"S.J.Res.\1", part)
    part = re.sub(r"\bHJRes(\d+)", r"H.J.Res.\1", part)
    part = re.sub(r"^the\s+", "", part, flags=re.I)
    if part and part[0].islower():
        part = part[0].upper() + part[1:]
    return part


def parse_daily_press_schedule(text: str, today: date) -> Optional[Dict]:
    """Parse the Daily Press Gallery 'Senate schedule' prose for `today`.

    Votes only -- the page does not carry the day's news events or hearings
    in the fetched text.
    """
    flat = _clean(text)
    if not flat:
        return None
    header = _today_date_label(today)
    pos = flat.find(header)
    if pos < 0:
        pos = flat.find(today.strftime("%B %d, %Y").replace(" 0", " "))
        if pos < 0:
            return None
    start = max(0, pos - 600)
    end = flat.find("« Previous", pos)
    if end < 0:
        end = len(flat)
    window = flat[start:end]
    # Normalize a.m./p.m. so sentence splitting on periods is safe.
    window = re.sub(r"\ba\.m\.", "AM", window, flags=re.I)
    window = re.sub(r"\bp\.m\.", "PM", window, flags=re.I)
    # "Cal. #739" and "S.J.Res.221" also end in periods; protect them from
    # the sentence splitter and re-expand them in _clean_action.
    window = re.sub(r"\bCal\.", "Cal", window)
    window = re.sub(r"\bS\.J\.Res\.", "SJRes", window)
    window = re.sub(r"\bH\.J\.Res\.", "HJRes", window)
    window = re.sub(r"\bU\.S\.", "US", window)
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", window) if s.strip()]

    plan: Dict = {
        "date": today.isoformat(),
        "date_label": header,
        "convene_time": "",
        "recess": "",
        "votes": [],
        "news_events": [],
        "committees": [],
        "source": "daily_press",
        "source_label": "Senate Daily Press Gallery",
        "source_url": DAILY_PRESS_URL,
    }

    m = re.search(
        r"The Senate (?:will convene|convenes) at\s+(\d{1,2}:\d{2}\s*(?:AM|PM))",
        window, flags=re.I)
    if m:
        plan["convene_time"] = _time_label(_parse_time_token(m.group(1)))

    m = re.search(
        r"The Senate will recess from\s+(\d{1,2}:\d{2}\s*(?:AM|PM))\s+until\s+"
        r"(\d{1,2}:\d{2}\s*(?:AM|PM))",
        window, flags=re.I)
    if m:
        plan["recess"] = (
            f"{_time_label(_parse_time_token(m.group(1)))}–"
            f"{_time_label(_parse_time_token(m.group(2)))}"
        )

    # Stated vote counts, for the integrity check below.
    stated_counts: Dict[str, int] = {}
    m = re.search(
        r"There is (one|two|three|\d+) votes? at\s+(\d{1,2}:\d{2}\s*(?:AM|PM))"
        r"(?:, (one|two|three|\d+) at\s+(\d{1,2}:\d{2}\s*(?:AM|PM)))?"
        r"(?: and (one|two|three|\d+) at\s+(\d{1,2}:\d{2}\s*(?:AM|PM)))?",
        window, flags=re.I)
    if m:
        groups = m.groups()
        for count_raw, time_raw in [(groups[0], groups[1]), (groups[2], groups[3]), (groups[4], groups[5])]:
            if not time_raw:
                continue
            count = _COUNT_WORDS.get((count_raw or "").lower())
            if count is None:
                try:
                    count = int(count_raw)
                except (TypeError, ValueError):
                    count = 1
            when = _parse_time_token(time_raw)
            if when:
                stated_counts[_time_label(when)] = count

    vote_re = re.compile(
        r"At approximately\s+(\d{1,2}:\d{2}\s*(?:AM|PM))\s*,?\s*"
        r"(?:if [^,]{0,60}?,\s*)?"
        r"(?:the Senate will vote on|a roll call vote is expected on)\s+(.+)$",
        flags=re.I)
    for sentence in sentences:
        vm = vote_re.search(sentence)
        if not vm:
            continue
        when = _parse_time_token(vm.group(1))
        if not when:
            continue
        rest = _clean(vm.group(2))
        # "....., followed by the motion to invoke cloture on ....." is a
        # second vote at the same time. Only the same-sentence clause counts;
        # a later sentence about a TBD vote another day is never included.
        parts = re.split(r",\s*followed by\s+(?:the\s+)?", rest, flags=re.I)
        for part in parts:
            part = _clean(part).strip(".")
            if len(part) < 8:
                continue
            action = _clean_action(part)
            if not action:
                continue
            measure, calendar_no = _measure_from_action(action)
            plan["votes"].append({
                "time": _time_label(when),
                "time_label": _time_label(when),
                "sort_datetime": _sort_datetime(today, when),
                "action": action,
                "measure": measure,
                "calendar_no": calendar_no,
                "note": "",
            })

    plan["votes"] = _dedupe_votes(plan["votes"])
    if stated_counts:
        parsed_counts: Dict[str, int] = {}
        for v in plan["votes"]:
            parsed_counts[v["time_label"]] = parsed_counts.get(v["time_label"], 0) + 1
        mismatches = [
            f"{label}: stated {stated} but parsed {parsed_counts.get(label, 0)}"
            for label, stated in sorted(stated_counts.items())
            if parsed_counts.get(label, 0) != stated
        ]
        if mismatches:
            plan["count_note"] = (
                "Vote-count mismatch vs Daily Press summary — " + "; ".join(mismatches)
            )
    if not plan["votes"]:
        return None
    return plan


def parse_day_plan(
    radio_tv_text: str,
    daily_press_text: str,
    today: date,
) -> Optional[Dict]:
    """Today's day plan from the Radio-TV Gallery page, Daily Press fallback."""
    plan = parse_radio_tv_day_plan(radio_tv_text, today)
    if plan and (plan.get("votes") or plan.get("news_events")):
        return plan
    fallback = parse_daily_press_schedule(daily_press_text, today)
    if fallback and fallback.get("votes"):
        return fallback
    return plan
