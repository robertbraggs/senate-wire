"""Tests for the Radio-TV / Daily Press day-plan parser. No live internet.

Fixtures are excerpts of the real pages as fetched Tue Dec 8, 2026.
"""

from datetime import date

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
