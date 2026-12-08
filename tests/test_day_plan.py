"""Tests for the Radio-TV / Daily Press day-plan parser. No live internet.

Fixtures are excerpts of the real pages as fetched Tue Dec 8, 2026.
"""

from datetime import date, datetime

import app.main as main
from app.day_plan import (
    parse_daily_press_schedule,
    parse_day_plan,
    parse_radio_tv_day_plan,
)

TODAY = date(2026, 12, 8)

RADIO_TV = """Home - U.S. Senate Radio-TV Correspondents Gallery Skip to content About About Us Executive Committee FAQS Gallery Members For Gallery Members Coverage Rules Coverage Locations Press Secretary Contacts Committee Press Contacts Press Secretaries For Press Secretaries Gallery Regulars Membership Membership Governing Rules Menu About About Us Executive Committee FAQS Gallery Members For Gallery Members Coverage Rules Coverage Locations Press Secretary Contacts Committee Press Contacts Press Secretaries For Press Secretaries Gallery Regulars Membership Membership Governing Rules Search Search Close this search box. Home Floor & Vote Schedule TUESDAY, DECEMBER 8, 2026 The Senate will reconvene at 10am and resume consideration of the Pemberton nomination. Cloture motions filed on Thursday, December 3, will ripen at 11:30am. Then Senate will recess from 12-2:15pm to accommodate the weekly party policy luncheons. The following roll call votes are scheduled: 2:15 PM Confirmation of the Pemberton nomination Cloture on the West nomination 5:30 PM Motion to proceed to SJ Res 221 *** News Events TUESDAY, DECEMBER 8, 2026 STAKEOUT for policy luncheons ** Escort for crews from Gallery at 11:30 AM** Ohio Clock Corridor. 11:30 AM PRESS CONFERENCE Sens. Duckworth, Kaine, Merkley, and Shaheen on Iran War Funding S-325/SRTVG Studio RADIO-TV GALLERIES ELECTRONIC BULLETIN BOARD Committee Hearings Schedule Membership Temporary Press Credentials Committee Hearings Schedule TUESDAY, DECEMBER 8, 2026 9:00 AM Judiciary Business meeting to consider pending nominations. SH-216 Coverage: SRS (channel 20), C-SPAN 10:00 AM Commerce, Science, and Transportation Business meeting to consider pending nominations. SR-253 Coverage: SRS (channel 13) Live Floor Feed About Us For Gallery Members For Press Secretaries U.S. Senate Radio-TV Correspondents Gallery United States Capitol, Room S-325 Washington, D.C. (202) 224-6421 Opens in a new tab"""

DAILY_PRESS = """The Senate will convene at 10:00 a.m. There is one vote at 11:30 a.m., two at 2:15 p.m. and one at 5:30 p.m. Tuesday, December 8, 2026 The Senate convenes at 10:00 a.m. Following any Leader remarks, the Senate will proceed to Executive Session and resume consideration of the nomination of Trevor Scott Pemberton, of Oklahoma, to be United States District Judge for the Northern District of Oklahoma. At approximately 11:30 a.m. the Senate will vote on the motion to invoke cloture on the nomination of Trevor Scott Pemberton, of Oklahoma, to be United States District Judge for the Northern District of Oklahoma. The Senate will recess from 12:30 p.m. until 2:15 p.m. to allow for weekly caucus luncheons. At approximately 2:15 p.m., if cloture has been invoked, the Senate will vote on confirmation of the Pemberton nomination, followed by the motion to invoke cloture on the nomination of Zachary Paul West, of Oklahoma, to be United States District Judge for the Eastern District of Oklahoma. If cloture is invoked on the West nomination, all post-cloture time will be considered expired and the Senate will vote on confirmation at a time TBD by the Majority Leader in consultation with the Democratic Leader on Wednesday, December 9 th . Following the cloture vote on the West nomination the Senate will be in a period of Morning Business with Senators permitted to speak therein for up to 10 minutes each. At approximately 5:30 p.m. a roll call vote is expected on the motion to proceed to Cal. #739 , S.J.Res.221 , providing for congressional disapproval of the agreement for civilian nuclear cooperation between the United States and the Kingdom of Saudi Arabia pursuant to section 123 of the Atomic Energy Act of 1954. « Previous Page 1 Page 2 Page 3 … Page 1,870 Next » Senate Hearings & Meetings Follow Us @SenatePress"""


def test_radio_tv_parses_today_votes():
    plan = parse_radio_tv_day_plan(RADIO_TV, TODAY)
    assert plan is not None
    assert plan["date"] == "2026-12-08"
    assert plan["convene_time"] == "10:00 a.m."
    assert plan["recess"] == "12:00 p.m.–2:15 p.m."
    assert plan["source"] == "radio_tv"
    votes = plan["votes"]
    assert [(v["time_label"], v["action"]) for v in votes] == [
        ("11:30 a.m.", "Motion to invoke cloture on the Pemberton nomination"),
        ("2:15 p.m.", "Confirmation of the Pemberton nomination"),
        ("2:15 p.m.", "Cloture on the West nomination"),
        ("5:30 p.m.", "Motion to proceed to SJ Res 221"),
    ]
    assert votes[0]["measure"] == "Pemberton nomination"
    assert votes[3]["measure"] == "S.J.Res.221"


def test_radio_tv_parses_news_events():
    plan = parse_radio_tv_day_plan(RADIO_TV, TODAY)
    assert plan is not None
    events = plan["news_events"]
    assert len(events) == 2
    stakeout, presser = events
    assert stakeout["kind"] == "STAKEOUT"
    assert stakeout["time_label"] == "11:30 a.m."
    assert stakeout["location"] == "Ohio Clock Corridor"
    assert "policy luncheons" in stakeout["title"]
    assert presser["kind"] == "PRESS CONFERENCE"
    assert presser["time_label"] == "11:30 a.m."
    assert presser["location"] == "S-325/SRTVG Studio"
    assert "Duckworth" in presser["title"] and "Iran War Funding" in presser["title"]


def test_radio_tv_parses_committees():
    plan = parse_radio_tv_day_plan(RADIO_TV, TODAY)
    assert plan is not None
    committees = plan["committees"]
    assert [(c["time_label"], c["committee"], c["location"]) for c in committees] == [
        ("9:00 a.m.", "Judiciary", "SH-216"),
        ("10:00 a.m.", "Commerce, Science, and Transportation", "SR-253"),
    ]


def test_radio_tv_wrong_date_returns_none():
    assert parse_radio_tv_day_plan(RADIO_TV, date(2026, 12, 9)) is None


def test_radio_tv_no_floor_section_returns_none():
    assert parse_radio_tv_day_plan("Nothing here at all.", TODAY) is None


def test_daily_press_parses_today_votes():
    plan = parse_daily_press_schedule(DAILY_PRESS, TODAY)
    assert plan is not None
    assert plan["convene_time"] == "10:00 a.m."
    assert plan["recess"] == "12:30 p.m.–2:15 p.m."
    assert plan["source"] == "daily_press"
    assert "count_note" not in plan
    votes = plan["votes"]
    assert [(v["time_label"], v["action"]) for v in votes] == [
        ("11:30 a.m.", "Motion to invoke cloture on the Pemberton nomination"),
        ("2:15 p.m.", "Confirmation of the Pemberton nomination"),
        ("2:15 p.m.", "Motion to invoke cloture on the West nomination"),
        ("5:30 p.m.", "Motion to proceed to Cal. #739, S.J.Res.221"),
    ]
    assert votes[3]["measure"] == "S.J.Res.221"
    assert votes[3]["calendar_no"] == "739"


def test_daily_press_tbd_vote_another_day_not_included():
    # "the Senate will vote on confirmation at a time TBD ... on Wednesday,
    # December 9th" must never become a vote.
    plan = parse_daily_press_schedule(DAILY_PRESS, TODAY)
    assert plan is not None
    assert len(plan["votes"]) == 4
    assert all("TBD" not in v["action"] for v in plan["votes"])
    assert all(v["time_label"] for v in plan["votes"])


def test_daily_press_wrong_date_returns_none():
    assert parse_daily_press_schedule(DAILY_PRESS, date(2026, 12, 9)) is None


def test_parse_day_plan_prefers_radio_tv():
    plan = parse_day_plan(RADIO_TV, DAILY_PRESS, TODAY)
    assert plan is not None
    assert plan["source"] == "radio_tv"
    assert len(plan["news_events"]) == 2


def test_parse_day_plan_falls_back_to_daily_press():
    plan = parse_day_plan("", DAILY_PRESS, TODAY)
    assert plan is not None
    assert plan["source"] == "daily_press"
    assert len(plan["votes"]) == 4


def test_parse_day_plan_none_when_both_empty():
    assert parse_day_plan("", "", TODAY) is None


# --- Dedupe: day-plan votes vs old-parser expected votes -----------------
#
# Live Dec 8 board showed the 11:30 a.m. Pemberton cloture twice: once
# from the day-plan block ("Motion to invoke cloture on the Pemberton
# nomination") and once from the old forward-schedule expected-votes path
# ("Cloture on the Pemberton nomination"). The old-parser strings below
# are the live expected_votes for Dec 8 (Warsh + Exec. Cal. #5 are the
# May-era fallback names the old parser still emits).

def _dec8_context(time_label="11:30 a.m."):
    plan = parse_day_plan(RADIO_TV, DAILY_PRESS, TODAY)
    assert plan is not None
    return {
        "day_plan": plan,
        "vote_block": {
            "date": "2026-12-08",
            "date_label": "Tuesday, December 8, 2026",
            "time": time_label,
            "time_label": time_label,
            "raw_time_text": time_label,
            "roll_call_votes_expected": len(plan["votes"]),
            "measure": "Pemberton nomination",
            "action": "Motion to invoke cloture on the Pemberton nomination",
            "source": "Senate Radio-TV Gallery",
        },
        "vote_block_time_label": time_label,
        "expected_votes": [
            "Cloture on the Pemberton nomination",
            "Motion to invoke cloture on Kevin Warsh nomination",
            "Adoption of Executive Calendar #5, S.Res.690 — en bloc nominations",
        ],
        "calendar_orders": {
            "orders": [
                {"measure": "H.R. 2913", "action": "cloture vote", "when": "Date TBD", "order_no": "462"},
                {"measure": "H.R. 3633", "action": "motion to proceed", "when": "Date TBD", "order_no": "423"},
                {"measure": "S. 4784", "action": "motion to proceed", "when": "Date TBD", "order_no": "436"},
                {"measure": "H.R. 4016", "action": "cloture vote", "when": "Date TBD", "order_no": "136"},
                {"measure": "S. 2882", "action": "cloture vote", "when": "Date TBD", "order_no": "167"},
            ],
            "next_vote": None,
        },
    }


def test_day_plan_vote_suppresses_old_parser_duplicate():
    signals = main.build_coverage_signal_items({}, _dec8_context())
    titles = [s.title for s in signals]
    # The Pemberton cloture is already rendered from the day plan; its
    # old-parser twin ("Cloture on ..." vs "Motion to invoke cloture
    # on ...") must not mint a signal.
    assert not any("Pemberton" in t for t in titles)
    # Non-duplicates are untouched.
    assert any("Warsh" in t for t in titles)
    assert any("Executive Calendar #5" in t for t in titles)


def test_dedupe_matches_across_time_label_styles():
    # "11:30 AM" (vote block) and "11:30 a.m." (day plan) are the same
    # clock time, so the duplicate is still suppressed.
    signals = main.build_coverage_signal_items({}, _dec8_context("11:30 AM"))
    assert not any("Pemberton" in s.title for s in signals)


def test_floor_watch_renders_day_plan_vote_once():
    context = _dec8_context()
    signals = main.build_coverage_signal_items({}, context)
    html = main.render_floor_watch(signals, context, datetime(2026, 12, 8, 13, 0))
    # "Pemberton" appears exactly twice: the 11:30 cloture row and the
    # 2:15 confirmation row, both from the day plan. A third mention
    # would be the old-parser duplicate row.
    assert html.count("Pemberton") == 2
    assert "Motion to invoke cloture on the Pemberton nomination" in html
    assert "Warsh" in html
    assert "Executive Calendar #5" in html
    assert "Vote timing posted" in html
    assert "Senate Radio-TV Gallery" in html


# --- Dedupe inside the day-plan parser itself ---------------------------
#
# During Dec 8 the live Radio-TV page added the 11:30 a.m. cloture to its
# scheduled roll-call list as well as the ripen line, so the parser
# emitted the same vote twice ("Motion to invoke cloture on ..." and
# "Cloture on ..."). Both wordings are the same vote.

def test_radio_tv_dedupes_ripen_and_scheduled_list_votes():
    afternoon = RADIO_TV.replace(
        "The following roll call votes are scheduled: 2:15 PM",
        "The following roll call votes are scheduled: 11:30 AM Cloture on the Pemberton nomination 2:15 PM",
    )
    plan = parse_day_plan(afternoon, DAILY_PRESS, TODAY)
    assert plan is not None
    assert len(plan["votes"]) == 4
    cloture_1130 = [v for v in plan["votes"] if v["time_label"] == "11:30 a.m."]
    assert len(cloture_1130) == 1
    # The fuller ripen-line wording is the one kept.
    assert cloture_1130[0]["action"] == "Motion to invoke cloture on the Pemberton nomination"


# --- Time-aware vote states ---------------------------------------------
#
# Verified against the clock at 2:04 p.m. ET Dec 8: the 11:30 a.m. vote
# is done, the 2:15 p.m. and 5:30 p.m. votes are upcoming. An outcome is
# shown only when today's Dem wrap-up names the same measure +
# procedure; otherwise a done vote shows done with no invented result.

def _dec8_votes():
    plan = parse_day_plan(RADIO_TV, DAILY_PRESS, TODAY)
    assert plan is not None
    return plan["votes"]


def test_vote_status_done_without_outcome_at_204pm():
    votes = _dec8_votes()
    done, status = main._day_plan_vote_status(votes[0], datetime(2026, 12, 8, 14, 4), [])
    assert done is True
    assert status == "✓ Done 11:30 a.m."


def test_vote_status_upcoming_at_204pm():
    votes = _dec8_votes()
    for vote in votes[1:]:
        done, status = main._day_plan_vote_status(vote, datetime(2026, 12, 8, 14, 4), [])
        assert done is False
        assert status.startswith("Upcoming ")
    assert main._day_plan_vote_status(votes[1], datetime(2026, 12, 8, 14, 4), [])[1] == "Upcoming 2:15 p.m."
    assert main._day_plan_vote_status(votes[3], datetime(2026, 12, 8, 14, 4), [])[1] == "Upcoming 5:30 p.m."


def test_vote_status_shows_wrap_up_outcome_when_known():
    votes = _dec8_votes()
    recent = [{
        "action": "cloture",
        "calendar_no": "",
        "measure": "Pemberton nomination",
        "title": "Pemberton — United States District Judge for the Northern District of Oklahoma",
        "result": "invoked",
        "tally": "56-44",
        "passed": True,
        "vote_date": "2026-12-08",
    }]
    done, status = main._day_plan_vote_status(votes[0], datetime(2026, 12, 8, 14, 4), recent)
    assert done is True
    assert status == "✓ Cloture invoked 56-44"


def test_vote_status_ignores_stale_wrap_up():
    # The latest wrap-up in the feed is Ballou, confirmed 53-46 on
    # Dec 1: it must not supply an outcome for a Dec 8 vote.
    votes = _dec8_votes()
    recent = [{
        "action": "confirmation",
        "calendar_no": "",
        "measure": "",
        "title": "Daniel Lewis Ballou — United States District Judge",
        "result": "confirmed",
        "tally": "53-46",
        "passed": True,
        "vote_date": "2026-12-01",
    }]
    done, status = main._day_plan_vote_status(votes[0], datetime(2026, 12, 8, 14, 4), recent)
    assert done is True
    assert status == "✓ Done 11:30 a.m."


def test_floor_watch_todays_votes_section_at_204pm():
    context = _dec8_context()
    signals = main.build_coverage_signal_items({}, context)
    html = main.render_floor_watch(signals, context, datetime(2026, 12, 8, 14, 4), recent_votes=[])
    assert "TODAY'S VOTES" in html
    assert "✓ Done 11:30 a.m." in html
    assert "Upcoming 2:15 p.m." in html
    assert "Upcoming 5:30 p.m." in html
    # The 11:30 cloture still appears exactly once.
    assert html.count("Motion to invoke cloture on the Pemberton nomination") == 1
    assert "Cloture on the Pemberton nomination" not in html


# --- NOW card from the day plan -----------------------------------------

def test_now_card_in_recess_at_204pm(monkeypatch):
    monkeypatch.setattr(main, "_recent_floor_votes", lambda: [])
    context = _dec8_context()
    status = main.homepage_operational_status(context, [], datetime(2026, 12, 8, 14, 4))
    assert status["state"] == "DAY_PLAN"
    assert status["status"] == "In recess until 2:15 p.m."
    assert status["next"] == "2:15 p.m. — Pemberton nomination — Confirmation"
    assert status["last"] == "11:30 a.m. — Pemberton nomination — Cloture"
    board = main.render_now_board(status)
    assert "In recess until 2:15 p.m." in board
    assert "Next:</b> 2:15 p.m." in board
    assert "Last:</b> 11:30 a.m." in board
    assert "No active floor coverage" not in board
    assert "Timing: TBD" not in board


def test_now_card_before_convene(monkeypatch):
    monkeypatch.setattr(main, "_recent_floor_votes", lambda: [])
    context = _dec8_context()
    status = main.homepage_operational_status(context, [], datetime(2026, 12, 8, 9, 30))
    assert status["state"] == "DAY_PLAN"
    assert status["status"] == "Senate convenes 10:00 a.m."
    assert status["next"] == "11:30 a.m. — Pemberton nomination — Cloture"


def test_now_card_after_last_vote(monkeypatch):
    monkeypatch.setattr(main, "_recent_floor_votes", lambda: [])
    context = _dec8_context()
    status = main.homepage_operational_status(context, [], datetime(2026, 12, 8, 18, 0))
    assert status["state"] == "DAY_PLAN"
    assert status["status"] == "All scheduled votes done"
    assert status["last"] == "5:30 p.m. — S.J.Res.221 — Motion to proceed"
