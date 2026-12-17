"""The case library: every real fault, kept as a test that runs before a change goes live (owner, 13 Oct 2026: "we
need a system that doesn't just patch and fix things"). A fix is not done until the case that would have caught it is
here, and a change that breaks an old case does not ship.

Each case names the incident it comes from, calls the DECISION function that went wrong (never a send, never a
write), and states what must be true. Cases marked model=True call Haiku and cost a fraction of a cent each; run
the rest alone with --fast.

    python -m cortex.regress           # everything
    python -m cortex.regress --fast    # code-only cases (no model calls)
Exit code 0 = all passed, 1 = something failed (the deploy script stops on it).
"""
from __future__ import annotations

import inspect
import os
import io
import sys
import traceback
from datetime import datetime, timezone

from . import db, store

# ---------------------------------------------------------------- fixtures (copied from the real messages)

WASL_INVITE = {
    "email": "eproc@wasl.ae", "name": "wasl eProcurement",
    "subject": "Invitation to RFQ - Request for Quotation Code 2026_1170 on Wasl Asset Management",
    "body": "Dear Supplier,\n\nwasl Asset Management invites you to participate in the following RFQ - Request for "
            "Quotation on Wasl Asset Management:\nCode: 2026_1170\nTitle: RFQ: Viya Corporate Festive Video Production "
            "Services\n- 1x full day videography 8hrs\n- 1x hero video\n\nTo view the details please click the following "
            "link and enter your Username and Password: https://eproc.wasl.ae\nClick 'Intend To Respond' ... click "
            "'Submit Response' to send the response to the Buyer.\nwasl eProcurement System URL: https://eproc.wasl.ae"}

MIKE_ENTING = {   # ABN AMRO, Tikkie deal 108: skipped on 24 Sep because Ben was copied
    "email": "mike.enting@nl.abnamro.com", "name": "Mike Enting", "from": "Mike Enting <mike.enting@nl.abnamro.com>",
    "to": "rashad@tabscanner.com, ben@tabscanner.com, hendrik-jan.staal@nl.abnamro.com, naianabezerra@nl.abnamro.com",
    "subject": "Re: Thank you for your time",
    "body": "Hi Rashas,\n\nThank you for your time and effort in setting up the report.\n\nAs I have just returned from "
            "paternity leave, I will use this and the coming week to get up to speed again.\nYou can expect a response "
            "to the report you shared in the week of 5-9 October.\n\nKind regards,\n\nMike Enting\nProduct Owner"}

ADHAM = ("Hi Sensa Team!\n\nI hope you're doing well!\n\nI recently came across your company and was really interested in "
         "the creative work you do, especially in filmmaking and production.\n\nI'm a Marketing graduate with experience "
         "at Nestle and Aster DM Healthcare, where I worked on creative projects, video production, and communications."
         "\n\nI'm currently looking for a job opportunity where I can grow, learn, and contribute to a creative team like "
         "yours. I would love to know if there are any current or upcoming opportunities at Sensa.\n\nI'd be more than "
         "happy to share my CV.")

CARD_1191 = [   # three corrections on one email; the third removed the GDPR paragraph
    ("Remove the third paragraph about GDPR and outsourcing and due diligence. They've not asked for it.",
     "Hi Naiana,\n\nWelcome back. I hope you're well and back in the swing of things.\n\nThe report is ready for your "
     "review whenever suits.\n\nOn the compliance side, since you're part of a regulated bank, your security and "
     "compliance teams will want to review our outsourcing and due diligence documentation.\n\nBest regards,",
     "Hi Naiana,\n\nWelcome back. I hope you're well and back in the swing of things.\n\nThe report is ready for your "
     "review whenever suits.\n\nBest regards,"),
]


def _co(slug):
    return store.get_company_by_slug(slug)


# ---------------------------------------------------------------- the cases

def _cases():
    from . import deck, engine, policy, reminders, whatsapp, worker
    C = []

    def case(name, incident, fn, model=False):
        C.append({"name": name, "incident": incident, "fn": fn, "model": model})

    # --- portal invitations are leads on the tender path (Wasl RFQ 2026_1170 filed as "vendor", 13 Oct)
    case("portal invitation recognised", "Wasl RFQ 2026_1170", lambda: policy.portal_invitation(WASL_INVITE) is True)
    case("a person's RFQ by email is not a portal invitation", "Wasl RFQ 2026_1170",
         lambda: policy.portal_invitation({"subject": "RFQ: drone filming",
                                           "body": "Please quote for the below and email it back to me."}) is False)
    case("an ordinary enquiry is not a portal invitation", "Wasl RFQ 2026_1170",
         lambda: policy.portal_invitation({"subject": "Video", "body": "We need a corporate video."}) is False)

    # --- a client on an open deal is never skipped because Ben is copied (Mike Enting, 24 Sep)
    def _mike():
        co = _co("tabscanner")
        deal = {"id": 108, "title": "Tikkie - receipt scanning solution"}
        return policy.should_skip(co, MIKE_ENTING, own_domain="tabscanner.com", deal=deal) is None
    case("client email with Ben copied is not skipped", "Mike Enting, deal 108", _mike, model=True)

    def _ben_only():
        co = _co("tabscanner")
        e = {**MIKE_ENTING, "to": "ben@tabscanner.com"}
        return (policy.should_skip(co, e, own_domain="tabscanner.com", deal={"id": 108, "title": "Tikkie"}) is None
                and policy.should_skip(co, e, own_domain="tabscanner.com") is not None)
    case("To Ben only: a client is answered, a stranger is Ben's", "Mike Enting / Franco", _ben_only, model=True)

    # --- a client's date resolves to the last day of the range (Tikkie chase pushed to 22 Oct)
    def _date():
        d = engine._resolve_their_date(_co("tabscanner"), "the week of 5-9 October", "Thu, 24 Sep 2026")
        return d is not None and d.date().isoformat() == "2026-10-09"
    case("'week of 5-9 October' means Fri 9 Oct", "Tikkie deal 108", _date, model=True)

    # --- WhatsApp is sorted like email (Adham Amr job application became opportunity 159)
    def _wa(msg, want, src=None, earlier=None):
        def f():
            cls, _e = whatsapp.sort_message(_co("sensa"), "+971500000000", "", msg, src, earlier or [], [])
            return cls["category"] in want
        return f
    case("job application on WhatsApp is recruitment", "Adham Amr, card 1190", _wa(ADHAM, {"recruitment"}), model=True)
    case("a model offering her services is not a lead", "Kimia, card 1094",
         _wa("Hi, I hope you're doing well. My name is Kimia, I'm a Dubai-based model. I'd love to collaborate on your "
             "upcoming shoots.", {"freelancer", "vendor", "partner"}), model=True)
    case("a website-button message is a lead however bare", "card 1117 read as spam",
         _wa("Hi Sensa, I need a video produced in Dubai. My project: (ref RSHCS)", {"lead"},
             src={"ref": "RSHCS", "line": "website button"}), model=True)
    case("a bare greeting waits for the next line", "card 1127",
         _wa("Hi", {"greeting"}), model=True)
    case("a follow-up line is read with what came before", "card 1137",
         _wa("No we want to capture indoor in a big restaurant..", {"lead"},
             earlier=["Hi, do you do drone filming for restaurants?"]), model=True)

    # --- the enquiry names the brand (Sky Vision enquiries acknowledged as Sensa, card 1188)
    def _brand():
        lane = whatsapp._brand_lane(whatsapp.routing("sensa-uk"),
                                    "Hi Sky Vision, I would like to enquire about drone filming. (ref ECFCB)", None)
        return bool(lane) and lane["co"]["slug"] == "skyvision"
    case("a Sky Vision message routes to Sky Vision", "card 1188", _brand)
    case("a Sensa message stays Sensa", "card 1188",
         lambda: whatsapp._brand_lane(whatsapp.routing("sensa-uk"), "Hi Sensa, I need a video", None) is None)

    # --- a misheard team name is put back ("Richard" for Rashad, card 1188)
    case("voice-transcribed name keeps its spelling", "card 1188",
         lambda: "Rashad" in engine._keep_team_names(
             _co("skyvision"), "Rashad will be in touch with you shortly.",
             "Richard will be in touch with you shortly.") and "Richard" not in engine._keep_team_names(
             _co("skyvision"), "Rashad will be in touch with you shortly.", "Richard will be in touch with you shortly."))

    # --- what he corrected stays corrected (a removed paragraph came back two rounds later)
    case("a removed sentence that comes back is removed again", "card 1191",
         lambda: "outsourcing and due diligence" not in engine._hold_corrections(
             0, CARD_1191[0][2].replace("Best regards,", "On the compliance side, since you're part of a regulated "
                                        "bank, your security and compliance teams will want to review our outsourcing "
                                        "and due diligence documentation.\n\nBest regards,"),
             "", corrections=CARD_1191))
    case("an untouched draft passes through unchanged", "card 1191",
         lambda: engine._hold_corrections(0, CARD_1191[0][2], "", corrections=CARD_1191).strip()
         == CARD_1191[0][2].strip())
    case("a sentence he asks for again is left alone", "card 1163",
         lambda: "outsourcing and due diligence" in engine._hold_corrections(
             0, CARD_1191[0][2] + "\n\nOn the compliance side, since you're part of a regulated bank, your security and "
             "compliance teams will want to review our outsourcing and due diligence documentation.",
             "put back the paragraph about outsourcing and due diligence documentation for compliance", corrections=CARD_1191))

    # --- named films, by meaning (AI drone showreel never linked on Sky Vision card 1186)
    case("'AI drone show reel' finds the showreel (Sky Vision)", "card 1186",
         lambda: "zFM7OW-9Iqk" in deck.films_in_text(4, "Can you include a link to the AI drone show reel?"))
    case("'the Mercedes video with Al Rahba' finds it", "film matching",
         lambda: any("Mercedes" in (db.one("select title from media_assets where youtube_video_id=%s", (i,)) or {})
                     .get("title", "") for i in deck.films_in_text(3, "add the Mercedes video we did with Al Rahba")),
         model=True)
    case("words with no film in them find no film", "film matching",
         lambda: deck.films_in_text(3, "thanks for the call today") == [])

    # --- figures read as he writes them (SEN-2026-0033 crew line blank, 8 Oct)
    case("'42Kaed' is 42,000", "SEN-2026-0033", lambda: 42000 in {int(x) for x in engine._stated_numbers(
        "production crew will be 42Kaed total, camera 4K total")})
    case("'15,000.' is 15,000", "SEN-2026-0033", lambda: 15000 in {int(x) for x in engine._stated_numbers(
        "the budget is 15,000.")})

    # --- a weekday beside a date is computed (Al Hamra ack said Wednesday 12 October)
    case("weekday corrected against the calendar", "card 1110",
         lambda: "Monday 12 October 2026" in engine._fix_weekdays(
             "The deadline is Wednesday 12 October 2026.", datetime(2026, 10, 7, tzinfo=timezone.utc))[0])
    case("a past date's right weekday is left alone (no year, nearest-ahead is next year)", "card 2079",
         lambda: "Wednesday the 4th of March" in engine._fix_weekdays(
             "Back in February you suggested Wednesday the 4th of March at 13:00.",
             datetime(2026, 12, 2, tzinfo=timezone.utc))[0]
         and "Thursday 3 December" in engine._fix_weekdays("I have Wednesday 3 December free.",
                                                            datetime(2026, 12, 2, tzinfo=timezone.utc))[0])

    # --- structural guarantees
    case("the silence-chase list is retired", "Ekaterina, card 1180",
         lambda: engine.run_lead_followups().get("retired") is True)
    case("a reminder is Cortex's unless a person set it", "Liebherr reminder 311",
         lambda: inspect.signature(reminders.create).parameters["created_by"].default == "cortex")
    case("chases draft on sales-followup, not first response", "first-response rules",
         lambda: "sales-first-response" not in worker._RELATED_SKILLS_DEFAULT.get("sales-followup", ()))
    case("a rule about sign-offs goes to every email", "rule placement",
         lambda: worker.infer_rule(store.get_skill_by_key(3, "sales-first-response"),
                                   "Never sign off with Warm regards, always Best regards.", "", "")
         .get("place") == "email-handling", model=True)

    # --- a person's deal-page reminder is theirs (regression from the 13 Oct created_by change)
    case("deal-page reminder is filed as the person", "13 Oct map: api crm_project_reminder",
         lambda: "created_by=_person(u)" in inspect.getsource(__import__("cortex.api", fromlist=["x"]).crm_project_reminder))
    case("the owner is filed as rashad, a team member by name", "13 Oct map",
         lambda: __import__("cortex.api", fromlist=["x"])._person({"role": "owner"}) == "rashad"
         and __import__("cortex.api", fromlist=["x"])._person({"role": "member", "name": "Gino Palmes"}) == "gino")
    # --- a scheduled email on a deal that closed is parked, never sent
    case("scheduled send checks the deal stage first", "13 Oct map: scheduled chase on a Lost deal",
         lambda: "THE DEAL CLOSED AFTER IT WAS SCHEDULED" in inspect.getsource(engine.promote_due_tasks))

    # --- what a stage means is one table (audit step 2a)
    from . import stages
    case("Nurture and Close & review have no chase rhythm", "audit 2a: double contact / chasing a wrap-up",
         lambda: not stages.chases("Nurture") and not stages.chases("Close & review"))
    case("Quote chases on the closing rhythm, won work never does", "audit 2a: booked client on the quote rhythm",
         lambda: stages.rhythm("Quote") == "closing" and all(stages.rhythm(s) != "closing" for s in stages.WON))
    case("Dormant gets revivals only", "audit 2a: Dormant kept chasing",
         lambda: stages.rhythm("Dormant") == "revival"
         and all(s["action"] == "revive" for s in stages.REVIVAL_CADENCE["steps"]))
    case("a client's mail attaches to every stage but Lost and Rejected", "audit 2a: Close & review replies never matched",
         lambda: stages.NO_CORRESPONDENCE == ("Lost", "Rejected"))
    case("delivery stages include Delivered", "audit 2a: _DELIVERY_STAGES lacked it",
         lambda: "Delivered" in engine._DELIVERY_STAGES and "Delivered" in __import__("cortex.pipeline", fromlist=["x"]).PLAN_STAGES)
    case("closing gate follows the stage, not a leftover cadence", "audit 2a",
         lambda: "stages.rhythm(stage) == \"closing\"" in inspect.getsource(engine._spawn_followup_card))

    # --- one contact gate for every automatic email (audit step 2b)
    from . import gate
    case("an email a person asked for is never gated", "audit 2b",
         lambda: gate.purpose({"brief": "reply to their email"}) is None
         and gate.check(3, "someone@example.com", 154, {"brief": "x"}) is None)
    case("no automatic email on a Lost deal", "Liebherr / Codexa",
         lambda: "Lost" in (gate.check(3, "someone@example.com", 154, {"followup": "chase"}) or ""))
    case("a Dormant deal gets revivals, not chases", "audit 2a/2b",
         lambda: "revival" in (gate.check(3, "someone@example.com", 94, {"followup": "chase"}) or ""))
    case("nobody who has left their company is contacted", "Tim Piper, EY",
         lambda: "left" in (gate.check(3, "tim.piper@ae.ey.com", None, {"followup": "nurture"}) or ""))
    case("a reminder email Cortex raised is gated, the owner's is not", "audit 2b",
         lambda: gate.purpose({"auto_source": "reminder"}) == "reminder" and gate.purpose({"system_note": "From reminder #5"}) is None)
    case("cards are gated where they are created and where they are released", "audit 2b",
         lambda: "gate.check(" in inspect.getsource(store.create_card) and "gate.check(" in inspect.getsource(store._release_gate))

    # --- one "they wrote to us" handler for every channel (audit step 2c)
    case("every inbound path tells the deal through events.they_wrote", "audit 2c",
         lambda: all("events.they_wrote(" in inspect.getsource(f) for f in (
             engine._draft_direct_reply, engine.poll_inbox, engine.poll_sales_replies,
             __import__("cortex.whatsapp", fromlist=["x"])._process_message)))
    case("a short reply still reaches the deal before the length check", "audit 2c: 'Thanks, will review'",
         lambda: inspect.getsource(engine._draft_direct_reply).index("events.they_wrote(")
         < inspect.getsource(engine._draft_direct_reply).index("len(body) < 40"))
    case("a colleague matched by domain finds the deal", "Mike Enting / deal 108",
         lambda: any(int(d["id"]) == 108 for d in __import__("cortex.events", fromlist=["x"])._deals(
             _co("tabscanner"), "someone.new@nl.abnamro.com", None)))

    # --- what Cortex owes completes itself (audit step 2d)
    from . import obligations
    case("every owed-reminder title has a kind", "MENA Water reminder 334",
         lambda: obligations.kind_of({"title": "Prepare and send the proposal — X"}) == "proposal_owed"
         and obligations.kind_of({"title": "Client deadline 2026-10-20: x"}) == "client_deadline"
         and obligations.kind_of({"title": "anything", "created_by": "cortex-commitment"}) == "conversation_commitment")
    case("sending a quotation settles 'send the proposal'", "MENA Water reminder 334",
         lambda: bool(obligations._QUOTE_RX.search("MENA Water - Quotation SEN-2026-0035 v1.pdf")))
    case("a sent email, a stage change, a closed card and a new contact all settle", "audit 2d",
         lambda: "obligations.on_sent(" in inspect.getsource(__import__("cortex.pipeline", fromlist=["x"]).record_send)
         and "obligations.on_stage(" in inspect.getsource(__import__("cortex.crm", fromlist=["x"]).set_project_stage)
         and "obligations.on_task_closed(" in inspect.getsource(store.update_task)
         and "obligations.on_contact_added(" in inspect.getsource(__import__("cortex.crm", fromlist=["x"]).add_deal_contact))
    case("same-day reminders never merge across authors or actions", "audit 13 Oct",
         lambda: "coalesce(created_by,'')=%s and action is null" in inspect.getsource(reminders.create))

    # --- one intake: the same steps on every channel (audit step 2e, batch 1)
    case("an existing client on the web form is treated as a client", "audit 2e",
         lambda: "events.they_wrote(" in inspect.getsource(engine.intake_enquiry)
         and "deal_id=(opp or {}).get(\"id\")" in inspect.getsource(engine.intake_enquiry))
    case("the no-draft policy reads every email lane", "audit 2e: rules moved off first response",
         lambda: set(policy.NO_DRAFT_LANES) == {"sales-first-response", "sales-followup", "email-handling"})
    case("a sales-mailbox reply is claimed once like any email", "audit 2e",
         lambda: "_claim_mail(" in inspect.getsource(engine.poll_sales_replies))
    case("qualification reads the universal rules too", "audit 2e",
         lambda: "worker._rule_lines(skill)" in inspect.getsource(engine.qualify_suggest))

    # --- one intake, batch 2 (audit step 2e)
    case("a second open prep card for the same deal returns the first", "audit 2e",
         lambda: "ONE OPEN PREP CARD PER DEAL AND PURPOSE" in inspect.getsource(store.create_card))
    case("a recurring job never stacks an occurrence on an open one", "audit 2e",
         lambda: "parent_id=%s and status in" in inspect.getsource(engine._spawn_recurring_child))
    case("LinkedIn uses the one classifier", "audit 2e",
         lambda: "engine.classify_email(" in inspect.getsource(__import__("cortex.social_dm", fromlist=["x"])._classify_dm))
    case("a WhatsApp card carries its opportunity", "audit 2e",
         lambda: '"deal_id": deal_id} if deal_id' in inspect.getsource(__import__("cortex.whatsapp", fromlist=["x"])._process_message))

    # --- tidy-up (audit step 2e)
    from . import identity
    case("one definition of 'this address is us'", "audit 2e tidy-up",
         lambda: identity.is_internal("gino@sensa.digital") and not identity.is_internal("client@abnamro.com")
         and not identity.is_internal("a.client@gmail.com") and identity.is_internal("rashadalsafar@gmail.com")
         and engine._is_internal("ayresh@sensa.digital", "", engine._internal_index()))
    case("a departure auto-reply is read whoever sends it", "audit 2e tidy-up",
         lambda: "AN AUTO-REPLY IS READ WHOEVER SENDS IT" in inspect.getsource(engine.poll_inbox))

    # --- a tender reaching a sister brand lands on the existing deal (Wasl RFQ 2026_1170, deals 162/163)
    from . import crm as _crm
    case("the buyer's RFQ code is read from the subject", "Wasl RFQ 2026_1170",
         lambda: _crm.tender_code("Invitation to RFQ - Request for Quotation Code 2026_1170 on Wasl Asset Management") == "2026_1170"
         and _crm.tender_code("TENDER INVITATION DUBAI POLICE-RFQ- 815902,2 (Visitor counting)") == "815902"
         and _crm.tender_code("Rafed Invitation To Proposal #RAF-REQ-0000161100") == "RAF-REQ-0000161100"
         and _crm.tender_code("Video production enquiry") == "")
    case("Sensa, Sky Vision and FilmSpoke are sister brands", "Wasl RFQ 2026_1170",
         lambda: set(_crm.sister_slugs("skyvision")) == {"sensa", "skyvision", "filmspoke"} and _crm.sister_slugs("tabscanner") == ["tabscanner"])
    case("a Sky Vision invitation finds the Sensa tender deal", "Wasl RFQ 2026_1170",
         lambda: (_crm.find_tender_deal("skyvision", "eproc@wasl.ae",
                  "Invitation to RFQ - Request for Quotation Code 2026_1170 on Wasl Asset Management") or {}).get("id") == 162)

    # --- remaining map items (13 Oct)
    case("a meeting counts as contact in the gate", "audit map: chase the day after a call",
         lambda: "A MEETING IS CONTACT" in inspect.getsource(gate._check)
         and "_meeting_touches_clock(" in inspect.getsource(__import__("cortex.pipeline", fromlist=["x"]).record_meeting))
    case("a scheduled email re-checks its recipient when it fires", "audit map",
         lambda: "left-company" in inspect.getsource(engine.promote_due_tasks))
    case("the tender notice is linked to its deal", "Wasl notice 1130",
         lambda: "target_type\": \"deal\"" in inspect.getsource(engine._flag_skipped_opportunity))

    # --- the notification policy (owner, 13 Oct: one per deal and topic; covered by a card; daily summary)
    from . import notifications as _nt
    case("contact-captured notices go to the daily summary", "notification audit",
         lambda: _nt._treatment("New vendor captured", "fyi", "contact", None, None) == "digest"
         and _nt._treatment("New opportunity: X", "normal", "lead", "deal", "1") == "digest")
    case("security notices always stand alone", "notification audit",
         lambda: _nt._treatment("Suspected phishing from x", "critical", "security", None, None) == "keep")
    case("a client-deadline notice is kept, one per deal and topic", "notification audit",
         lambda: _nt._treatment("Client deadline 2026-10-14: X", "high", "reminder", "deal", "133") == "keep"
         and _nt._topic("Client deadline 2026-10-14: X") == _nt._topic("Client deadline 2026-10-20T15:00: Y") == "client-deadline")
    case("a next step is announced once, tender deals never 'Unanswered'", "notification audit",
         lambda: "Next step (reminder)" not in inspect.getsource(__import__("cortex.pipeline", fromlist=["x"]).suggest_next_step)
         and "Tender:" in inspect.getsource(engine._rearm_stalled_chases))
    case("our reply clears 'Unanswered'", "Rakez notice 1125",
         lambda: "obligations.on_reply_sent(" in inspect.getsource(__import__("cortex.pipeline", fromlist=["x"]).record_send))

    # --- forward to Cortex (owner, 13 Oct: Ayresh's Wasl forward did nothing)
    _fw_body = ("FYI please see below\n\n---------- Forwarded message ---------\nFrom: wasl eProcurement <eproc@wasl.ae>\n"
                "Date: Mon, Oct 12, 2026 at 7:49 PM\nSubject: Invitation to RFQ - Request for Quotation Code 2026_1170\n"
                "To: <fly@skyvision.film>\n\nDear Supplier,\n\nwasl Asset Management invites you to participate...")
    case("a forward is handled as the email inside it", "Wasl forward by Ayresh",
         lambda: (engine._forwarded_original({"email": "ayresh@sensa.digital", "name": "Ayresh", "subject": "Fwd: x",
                                              "body": _fw_body}) or {}).get("email") == "eproc@wasl.ae"
         and "Invitation to RFQ" in (engine._forwarded_original({"email": "a@sensa.digital", "body": _fw_body}) or {}).get("subject", ""))
    case("an ordinary internal email is not a forward", "forward to Cortex",
         lambda: engine._forwarded_original({"email": "gino@sensa.digital", "body": "Hi team, lunch at 1?"}) is None)
    case("the owner's other businesses are internal", "card 1211, Flixton Manor",
         lambda: __import__("cortex.identity", fromlist=["x"]).is_internal("rashad@flixtonmanor.com"))
    case("a card link never swallows a closing bracket", "card 1208 Meet link",
         lambda: 'href="https://meet.google.com/ert-wnwx-cah"' in engine._linkify("already shared (https://meet.google.com/ert-wnwx-cah).")
         and "cah)" not in engine._linkify("(https://meet.google.com/ert-wnwx-cah)").split('href="')[1].split('"')[0])
    case("the quote check only reads messages about this deal", "MAH Gold deal 112",
         lambda: "theirs = [m for m in theirs if _deal_for_thread(m, [opp])]" in inspect.getsource(engine._closing_gate))
    case("several open deals: never the first, ask instead", "MAH Gold deal 112",
         lambda: "ask_which_deal(" in inspect.getsource(__import__("cortex.pipeline", fromlist=["x"])._sweep_mailbox)
         and "ask_which_deal(" in inspect.getsource(__import__("cortex.events", fromlist=["x"]).they_wrote))

    # --- a meeting linked to its deal (Shama Ramadan call, 13 Oct)
    from . import meetnotes as _mn
    case("a meeting with a two-deal contact goes to the deal its title names", "Shama Ramadan meeting",
         lambda: (_mn._bound_deal("", "Ramadan Meeting", "2000-01-01", [{"id": 1, "title": "Shama - Qabiala launch film"},
                                                                          {"id": 2, "title": "Shama - Ramadan commercial"}]) or {}).get("id") == 2
         and _mn._bound_deal("", "Catch up", "2000-01-01", [{"id": 1, "title": "A film"}, {"id": 2, "title": "B shoot"}]) is None)

    # --- WhatsApp is a door into Talk (owner, 13 Oct)
    case("the owner's pictures and longer messages go to Talk", "Farheen screenshot dropped",
         lambda: "_talk_buffer(" in inspect.getsource(__import__("cortex.whatsapp", fromlist=["x"])._owner_control)
         and "_talk_turn(" in inspect.getsource(__import__("cortex.whatsapp", fromlist=["x"])._talk_flush)
         and hasattr(__import__("cortex.api", fromlist=["x"]), "talk_from_whatsapp"))
    case("a caption is read with the picture", "WhatsApp Talk",
         lambda: __import__("cortex.whatsapp", fromlist=["x"])._owner_text(
             {"type": "image", "image": {"id": "x", "caption": "Farheen's number"}}) == "Farheen's number")

    case("a picture and a voice note sent together are one Talk turn", "Farheen screenshot + voice note",
         lambda: "_talk_buffer(" in inspect.getsource(__import__("cortex.whatsapp", fromlist=["x"])._owner_control)
         and "_TALK_RUN" in inspect.getsource(__import__("cortex.whatsapp", fromlist=["x"])._talk_flush))

    # --- the full meeting notes, not the email summary (card 1212, Ramadan meeting, 13 Oct)
    import base64 as _b64
    _html = ('<p>Notes</p><a href="https://docs.google.com/document/d/1ENkEIrmaogZ9rY2WGLMYBa9AzM6wjGHK1MAT-hRlNxw/'
             'edit?usp=meet_tnfm_email">Open meeting notes</a>')
    _payload = {"mimeType": "multipart/alternative", "parts": [
        {"mimeType": "text/plain", "body": {"data": _b64.urlsafe_b64encode(b"Notes from the meeting").decode()}},
        {"mimeType": "text/html", "body": {"data": _b64.urlsafe_b64encode(_html.encode()).decode()}}]}
    case("the notes email's document is found from its button", "card 1212",
         lambda: _mn._doc_in_email(_payload, "Notes from the meeting") == "1ENkEIrmaogZ9rY2WGLMYBa9AzM6wjGHK1MAT-hRlNxw")
    case("a Gmail message id is not a notes document; a doc id is", "every meeting stored twice",
         lambda: not _mn._is_doc_id("1a1353a14969790e") and _mn._is_doc_id("1ENkEIrmaogZ9rY2WGLMYBa9AzM6wjGHK1MAT-hRlNxw"))
    case("the email path reads the document and waits for it", "card 1212",
         lambda: all(k in inspect.getsource(_mn.sweep_email) for k in ("_full_notes(", "FULL_NOTES_WAIT_MIN", "_upgrade_notes(")))
    case("the calendar path upgrades a short record, never twins it", "every meeting stored twice",
         lambda: "_short_copy_of(" in inspect.getsource(_mn.sweep) and "_upgrade_notes(" in inspect.getsource(_mn.sweep))
    case("fuller notes redraft the waiting follow-up as the system, not as the owner", "card 1212",
         lambda: "refresh_from_notes(" in inspect.getsource(_mn._refresh_followup)
         and "apply_correction" not in inspect.getsource(_mn._resumed_session)
         and "_hold_corrections(" in inspect.getsource(engine.refresh_from_notes))
    case("a date-only notes subject is the meeting's Dubai day", "Ramadan Meeting row 32",
         lambda: _mn._dubai_day("2026-10-12 20:00:00+00:00") == "2026-10-13"
         and _mn._dubai_day("2026-10-13T16:00:00+04:00") == "2026-10-13")
    case("a client on Gmail is an attendee; our own Gmail is not", "Learning App meeting",
         lambda: not _mn._is_us("lunamansour92@gmail.com") and _mn._is_us("hello@sensa.digital"))

    # --- the draft names its own sender (card 1212: sent from rashad@, "discussed with you and Rashad")
    _sensa = _co("sensa")
    _r1212 = ("Hello Farheen,\n\nThank you for the time today, it was a pleasure to have the Ramadan film discussed "
              "with you and Rashad this afternoon.\n\nBest regards,")
    case("a draft naming its own sender as someone else is caught", "card 1212",
         lambda: bool(engine._identity_mismatch(_r1212, "rashad@sensa.digital", _sensa))
         and not engine._identity_mismatch(_r1212, "gino@sensa.digital", _sensa)
         and not engine._identity_mismatch("Hello Farheen,\n\nThank you for the time today.\n\nBest regards,",
                                           "rashad@sensa.digital", _sensa))

    # --- Talk can edit an opportunity (deal 156: no rename, no way to add the meeting's people)
    case("Talk can rename an opportunity and add a meeting's people", "deal 156, Learning App meeting",
         lambda: "update_opportunity" in {t["name"] for t in __import__("cortex.api", fromlist=["x"]).SKILL_TOOLS}
         and "update_opportunity" in inspect.getsource(__import__("cortex.capabilities", fromlist=["x"]))
         and 'e["title"] or e.get("attendees")' in inspect.getsource(__import__("cortex.api", fromlist=["x"])._meeting_on))
    case("a file sent on WhatsApp is kept for the next message", "iTellu brief PDF",
         lambda: "save_data_url(" in inspect.getsource(__import__("cortex.api", fromlist=["x"]).talk_from_whatsapp))

    # --- personal touch: WhatsApp and calls beside the email track (owner, 13 Oct)
    from . import touch as _t
    _sig = ("Thanks,\nSarah Khan\nMarketing Manager | Emaar\nT: +971 4 366 1688\nM: +971 50 123 4567\n"
            "Quote ref SEN-2026-0021, 13/10/2026\n\nOn Mon, 12 Oct 2026, Gino <gino@sensa.digital> wrote:\n"
            "> call me on +971 55 999 8888")
    case("the mobile is picked from a signature, not the office line", "personal touch",
         lambda: (_t.pick(_t.numbers_in(_sig)) or {}).get("e164") == "+971501234567")
    case("a number in the quoted reply below is not theirs", "personal touch",
         lambda: "+971559998888" not in {n["e164"] for n in _t.numbers_in(_sig)})
    case("a local UAE mobile becomes +971; a quote number is not a phone", "personal touch",
         lambda: (_t.normalise("050 123 4567") or {}).get("e164") == "+971501234567"
         and _t.numbers_in("Quotation SEN-2026-0021 dated 13/10/2026, total 236,250") == [])
    case("a landline is call-only", "personal touch",
         lambda: (_t.normalise("+971 4 366 1688") or {}).get("mobile") is False)
    case("touch reminders fire their own notice and move on", "personal touch",
         lambda: "touch.fire(" in inspect.getsource(reminders.fire)
         and "touch_made" in inspect.getsource(__import__("cortex.gate", fromlist=["x"])._check)
         and "cortex-touch" in inspect.getsource(__import__("cortex.obligations", fromlist=["x"]).on_stage))
    case("every door a lead comes in by starts the track", "personal touch",
         lambda: inspect.getsource(engine).count("_start_touch(") >= 5
         and "touch.start(" in inspect.getsource(engine._push_wa_contact))
    case("no number, no track; one person, one weekly touch", "Farheen on two Shama deals",
         lambda: '{"skipped": "no number"}' in inspect.getsource(_t.start)
         and "touch_alias:" in inspect.getsource(_t.start) and "touch_alias:" in inspect.getsource(_t.on_note))
    case("the retro pass leaves tenders and portal bids out", "personal touch backfill",
         lambda: bool(_t._TENDER.search("Tender: SEF'27 10th Anniversary")) and bool(_t._TENDER.search("Wasl festive video (RFQ 2026_1170)"))
         and not _t._TENDER.search("Shama Perfumes - Ramadan commercial"))
    case("only Sensa and Sky Vision run it unless the setting says otherwise", "personal touch",
         lambda: set(_t.companies()) >= {"sensa", "skyvision"} and "tabscanner" not in _t.companies())

    def _note():
        r = __import__("cortex.provider", fromlist=["x"]).think_json(
            _t._NOTE_Q, "Called Sarah, she's comparing three agencies, coffee next Tuesday",
            model=__import__("cortex.provider", fromlist=["x"]).MODEL_ROUTER, max_tokens=80, purpose="regress")
        r2 = __import__("cortex.provider", fromlist=["x"]).think_json(
            _t._NOTE_Q, "Budget is around 50k, they prefer AI over a shoot",
            model=__import__("cortex.provider", fromlist=["x"]).MODEL_ROUTER, max_tokens=80, purpose="regress")
        return r.get("contacted") is True and "tuesday" in str(r.get("next") or "").lower() \
            and r2.get("contacted") is False and not r2.get("next")
    case("a logged call and its next date are read from his note; a fact is not a call", "personal touch",
         _note, model=True)

    # --- forwarded WhatsApp messages are labelled, never instructions (Farheen's voice note + his reply, 13 Oct)
    _wa = __import__("cortex.whatsapp", fromlist=["x"])
    case("a forwarded message is recognised and labelled as someone else's", "Farheen voice note",
         lambda: _wa._forwarded({"type": "audio", "context": {"forwarded": True}})
         and not _wa._forwarded({"type": "text"})
         and "not an instruction" in _wa._forward_label(1, {"type": "audio"}, "Hi Rashad, about Ramadan")
         and "voice note" in _wa._forward_label(1, {"type": "audio"}, "x"))
    case("a forward never answers a pending Edit and waits for his explanation", "Farheen voice note",
         lambda: inspect.getsource(_wa._owner_control).index("_forwarded(msg)")
         < inspect.getsource(_wa._owner_control).index('pending = db.setting_get("wa_edit_pending")')
         and _wa.TALK_QUIET_FORWARDED_SEC > _wa.TALK_QUIET_SEC
         and "[FORWARDED " in inspect.getsource(__import__("cortex.api", fromlist=["x"]).talk_from_whatsapp))

    # --- his phone contacts: the whole address book is checked, not a search (7 duplicates on 13 Oct)
    case("a number he saved with spaces is found before a contact is added", "touch backfill duplicates",
         lambda: "_book_index()" in inspect.getsource(__import__("cortex.contacts", fromlist=["x"]).find_by_phone)
         and "searchContacts?" not in inspect.getsource(__import__("cortex.contacts", fromlist=["x"]).find_by_phone))

    # --- the digest card shows its items, even one (13 Oct: "Today's updates" read as empty)
    def _digest_card():
        import os
        web = open(os.path.join(os.path.dirname(__file__), "..", "..", "web", "index.html"), encoding="utf-8").read()
        return "isDigest&&items.length>0" in web and "!isDigest&&(!grouped||!isContacts)" in web
    case("a one-item digest card shows the item, not the generic line", "Today's updates card", _digest_card)

    # --- follow-up audit (13 Oct): quoted deals on the closing rhythm; a failed draft stays visible
    case("a quoted deal off the closing rhythm is repaired by the health check", "Gulf Cryo 147, Unified Robotics 149",
         lambda: any(c["key"] == "quote_deal_off_closing_rhythm" and c.get("fix") == "crm.repair_quote_rhythm"
                     for c in __import__("cortex.invariants", fromlist=["x"]).CHECKS)
         and callable(getattr(__import__("cortex.crm", fromlist=["x"]), "repair_quote_rhythm", None)))
    case("a draft that fails stays in the Inbox with its reason", "card 1200",
         lambda: "A FAILED DRAFT IS NEVER SILENT" in inspect.getsource(engine)
         and 'dedup_key=f"draftfail:' in inspect.getsource(engine))

    # --- the follow-up rhythm (owner, 13 Oct): receipt check next working day, then weekly, then fortnightly until
    # they answer; he can set the next chase himself
    _crm = __import__("cortex.crm", fromlist=["x"])
    def _rhythm():
        pts = _crm.cadence_points(_crm.CLOSING_CADENCE)
        d = _crm.cadence_points(_crm.DEFAULT_CADENCE)
        rv = _crm.cadence_points(__import__("cortex.stages", fromlist=["x"]).REVIVAL_CADENCE)
        # owner, 19 Oct: the push after a quote (2 to 3 working days for two weeks) before the weekly step
        # owner, 5 Nov 2026 (supersedes 19 Oct's 2/3 alternation): every 2 working days after the receipt check
        return (pts[0]["after_days"] == 1 and [p["after_days"] for p in pts[1:8]] == [2] * 7
                and pts[8]["after_days"] == 5 and pts[-1]["after_days"] == 10
                and len(pts) >= 30 and _crm.CLOSING_CADENCE.get("working_days")
                and max(p["after_days"] for p in d) <= 14 and all(p["after_days"] <= 14 for p in rv))
    case("submitted: receipt check next day, then every 2 working days, then weekly, then every two weeks",
         "owner, follow-up audit + 19 Oct", _rhythm)
    case("a reply restarts at the weekly step; his own rhythm is never reset", "owner, follow-up audit",
         lambda: "followup_step=1" in inspect.getsource(_crm.enter_closing)
         and 'was == "owner"' in inspect.getsource(_crm.enter_closing))
    case("the receipt check is not held by the two-day waits", "owner, follow-up audit",
         lambda: "_need = 1 if not (opp.get(\"followup_step\") or 0) else 2" in inspect.getsource(engine._closing_gate)
         and "quiet = 0.8" in inspect.getsource(__import__("cortex.gate", fromlist=["x"])._check))
    case("he can set the next chase: deal page, note, Talk", "owner, follow-up audit",
         lambda: callable(getattr(_crm, "set_next_chase", None))
         and "set_next_chase(" in inspect.getsource(_t.on_note)
         and "set_next_chase(" in inspect.getsource(__import__("cortex.api", fromlist=["x"])._update_opportunity)
         and hasattr(__import__("cortex.api", fromlist=["x"]), "crm_project_next_chase"))

    # --- an offer is never a commitment (MENA Water deal 155, cards 1220/1221, 14 Oct)
    _pl = __import__("cortex.pipeline", fromlist=["x"])
    _mena = ("If you would prefer a physical drone shoot with real licensed cinema aerials instead, that remains an option, "
             "though it runs on a longer timeline. We would be glad to quote that route separately alongside this one, so "
             "you can see both side by side.")
    case("'we would be glad to quote' is an offer; 'we will send it tomorrow' is a promise", "card 1221",
         lambda: _pl._is_offer("We would be glad to quote that route separately alongside this one")
         and _pl._is_offer("that remains an option") and _pl._is_offer("Happy to walk you through it on a call")
         and not _pl._is_offer("We will send the revised quotation tomorrow")
         and not _pl._is_offer("I'll send the storyboard across by Thursday"))
    case("a commitment must quote a sentence that is really in the email", "card 1221",
         lambda: _pl._in_email("We would be glad to quote that route separately", _mena)
         and not _pl._in_email("We will send a separate drone quotation by Thursday", _mena))
    case("deadlines and next steps read only their new words, not ours quoted below", "MENA Water deadline",
         lambda: __import__("cortex.gmail", fromlist=["x"]).new_part(
             "Dear Gino,\nThank you for the quotation. We will review it.\nThanks\nFrom: gino@sensa.digital <gino@sensa.digital>\n"
             "Sent: Monday\napprovals come back within one working day at each gate").endswith("We will review it.\nThanks")
         and "new_part(" in inspect.getsource(_pl.record_inbound) and "new_part(" in inspect.getsource(_pl.suggest_next_step))
    case("not needed closes the chain: skip, a word on the prep card, or the email card", "card 1221",
         lambda: "_cancel_owed_work(" in inspect.getsource(engine._skip)
         and "_cancels_work(text)" in inspect.getsource(engine.apply_correction)
         and '"retract"' in inspect.getsource(engine._understand_correction)
         and "cancel_matching(" in inspect.getsource(engine._apply_understood))
    case("the same work is matched on three meaningful words, never one", "card 1221",
         lambda: __import__("cortex.obligations", fromlist=["x"])._same(
             "Commitment owed to a@b.com: Provide separate quotation for drone shoot option with real licensed cinema aerials",
             "Next step: Separate quotation for drone shoot option with licensed cinema aerials")
         and not __import__("cortex.obligations", fromlist=["x"])._same("Send the quotation", "Revised quotation for Rakez"))

    def _mena_extract():
        cs = _pl.extract_commitments("Hello Alanraj,\n\n" + _mena + "\n\nBest regards,", stage="Quote")
        return all(c.get("offer") for c in cs)
    case("the MENA email owes nothing", "card 1221", _mena_extract, model=True)

    # --- the quotation flow from any card or note (owner, 14 Oct: Heidar at 25,000, one round, 50/50)
    from . import quotation as _qq
    case("revision rounds are restated everywhere, in good grammar", "quotation flow",
         lambda: _qq.set_rounds("Revisions: Two revision rounds are included per project", 1)
         == "Revisions: One revision round is included per project"
         and _qq.set_rounds("Rounds beyond the two included", 1) == "Rounds beyond the one included"
         and _qq.set_rounds("two rounds of revisions are included per Contract", 3)
         == "three rounds of revisions are included per Contract")
    def _split():
        ok = _qq.split_lines([{"pct": 50}, {"pct": 50}])[0].startswith("50% on confirmation")
        try:
            _qq.split_lines([{"pct": 60}, {"pct": 30}])
            return False
        except ValueError:
            return ok and "50% down payment" in str(_qq.set_split_terms({"a": "70% down payment is required"}, 50))
    case("a payment split must make 100%, and the terms' deposit follows it", "quotation flow", _split)
    case("words with nothing for the quotation never cost a model call", "quotation flow",
         lambda: not engine._QUOTE_HINT.search("Make the opening warmer and drop the last line")
         and engine._QUOTE_HINT.search("go ahead at 25,000 + VAT") and engine._QUOTE_HINT.search("50/50 split")
         and engine._QUOTE_HINT.search("On option B, drop the vertical cut-down")
         and engine._QUOTE_HINT.search("add another option without the voice over"))
    case("every quotation card is approved, and approval makes it live", "quotation flow",
         lambda: "_quote_to_email(" in inspect.getsource(engine._approve_quotation_card)
         and "'Mark as seen'" not in open(__import__("os").path.join(__import__("os").path.dirname(__file__), "..", "..",
                                                                      "web", "index.html"), encoding="utf-8").read()
         .split("function quotationCard")[1].split("function ")[0])
    case("a decision on an email card builds the quotation; the email waits for it", "quotation flow",
         lambda: "build_quote_from_words(" in inspect.getsource(engine.apply_correction)
         and '"waiting_quote"' in inspect.getsource(engine.apply_correction)
         and "_wq" in inspect.getsource(engine.approve_task))
    case("a note on the deal redirects it", "quotation flow",
         lambda: "note_redirect(" in inspect.getsource(__import__("cortex.crm", fromlist=["x"]).add_project_note))
    case("a quote built from one total is revised from its printed text; trims never claim prices", "SEN-2026-0027",
         lambda: '"printed"' in inspect.getsource(engine.build_quote_from_words)
         and "tier|discount" in inspect.getsource(engine.build_quote_from_words))
    case("a reissue keeps an agreed split and the revision rounds", "quotation flow",
         lambda: 'sp.get("payment")' in inspect.getsource(engine.reissue_quotation)
         and 'sp.get("revision_rounds")' in inspect.getsource(engine.reissue_quotation))

    def _intent():
        i = engine._quote_intent("He's sticking hard at 25,000. We'll go ahead at 25,000 + VAT with a 70% deposit "
                                 "and one revision round.")
        n = engine._quote_intent("He asked for 20,000 but I haven't agreed to anything yet, just acknowledge it.")
        return bool(i) and i.get("target") == 25000 and i.get("rounds") == 1 and \
            [p["pct"] for p in i.get("payment") or []] == [70, 30] and not (n and n.get("target"))
    case("his decision is read: 25,000, one round, 70/30; a client's ask is not a decision", "quotation flow",
         _intent, model=True)

    # --- no opportunity without a contact; a quotation always belongs to one (Merck 161, 14 Oct)
    _cr = __import__("cortex.crm", fromlist=["x"])
    case("an opportunity cannot be created without a contact", "Merck Future Health Summit",
         lambda: not _cr.valid_contact({}) and not _cr.valid_contact({"name": "Ricola"})
         and _cr.valid_contact({"email": "a@b.com"}) and _cr.valid_contact({"phone": "+971 50 123 4567"})
         and "DealNeedsContact" in inspect.getsource(_cr.create_deal))
    case("every creation path passes its contact", "Merck Future Health Summit",
         lambda: "contact=" in inspect.getsource(_cr.qualify_opportunity)
         and 'contact={"email": email, "role": "issuer"}' in inspect.getsource(engine)
         and "contact=" in inspect.getsource(__import__("cortex.whatsapp", fromlist=["x"])))
    case("Talk asks for the designated contact and ties a quotation to its opportunity", "Merck Future Health Summit",
         lambda: "designated contact" in inspect.getsource(__import__("cortex.api", fromlist=["x"])._exec_skill_tool)
         and "which opportunity is it for" in inspect.getsource(__import__("cortex.api", fromlist=["x"])._exec_skill_tool))

    # --- one conversation, one draft, kept current (DSO cards 1219 / 1222 / 1223, 14 Oct)
    _cv = __import__("cortex.conversation", fromlist=["x"])
    _c1219 = {"inquiry": {"email": "con_anoronha@dso.ae", "subject": "Dubai Silicon Oasis - Video production enquiry"},
              "thread": {"id": "1a11aec4096dfe7a", "msg_id": "<ours@mail.gmail.com>"}}
    _alex = {"inquiry": {"email": "con_anoronha@dso.ae", "subject": "RE: Dubai Silicon Oasis - Video production enquiry",
                         "message": "Thank you for the update and looking forward to your proposal."},
             "thread": {"id": "1a11ad664699b526", "msg_id": "<theirs@outlook.com>", "references": "<x> <ours@mail.gmail.com>"},
             "gmail_id": "1a13893336e93c7e", "thread_reply": True}
    _other = {"inquiry": {"email": "con_anoronha@dso.ae", "subject": "Invoice query for September",
                          "message": "Can you resend the September invoice?"}, "thread": {"id": "zz", "references": ""},
              "gmail_id": "x", "thread_reply": True}
    case("his reply on the same thread is the same conversation; a new subject is not", "DSO 1219/1222",
         lambda: _cv.same_thread(_c1219, _alex) and not _cv.same_thread(_c1219, _other)
         and _cv.is_inbound(_alex) and not _cv.is_inbound({"inquiry": {"email": "a@b.com"}, "followup": "chase"}))
    case("a folded reply keeps the card's own thread id and takes their reply headers", "DSO 1219",
         lambda: "THREAD IDS ARE MAILBOX-LOCAL" in inspect.getsource(_cv.absorb))
    case("two conversations with one person get two queues; one conversation one", "two threads",
         lambda: _cv.thread_key(_alex) == _cv.thread_key({"inquiry": {"email": "CON_anoronha@dso.ae",
                                                                      "subject": "Re: Re: Dubai Silicon Oasis - Video production enquiry"}})
         and _cv.thread_key(_alex) != _cv.thread_key(_other))
    case("every card creation folds into the waiting conversation", "DSO 1219/1222",
         lambda: "conversation.absorb(" in inspect.getsource(store.create_card)
         and "conversation.thread_key(" in inspect.getsource(store.create_card)
         and "recheck_deal(" in inspect.getsource(__import__("cortex.events", fromlist=["x"]).they_wrote))
    case("only the same sweep may retry its claim; queued cards count as open", "DSO 1222/1223",
         lambda: 'handler="sales"' in inspect.getsource(engine.poll_sales_replies)
         and "('queued','new','drafting'" in inspect.getsource(engine.poll_sales_replies)
         and "'queued'" in inspect.getsource(engine._rejudge_pending_replies))

    # --- quotation options: Option A and Option B (owner, 14 Oct)
    case("an option is titled by its letter, never twice", "quotation options",
         lambda: engine._option_title("B", "AI brand film") == "Option B: AI brand film"
         and engine._option_title("A", "Option B: AI brand film") == "Option A: AI brand film")
    case("the pricing page lists every option, headline the lowest", "quotation options",
         lambda: deck.investment_from_options([{"letter": "A", "title": "Option A: Full film", "net": 40000},
                                               {"letter": "B", "title": "Option B: Lite", "net": 25000}])["headline"]
         == "From AED 25,000 + VAT")
    case("a creative deck's pricing page lists every option too", "quotation options",
         lambda: 'q.get("options")' in inspect.getsource(__import__("cortex.creative", fromlist=["x"]).Job.quote_rows)
         and "deal_options(" in inspect.getsource(__import__("cortex.creative", fromlist=["x"]).adopt_quotation))
    case("the email waits for every option; signing one withdraws the others", "quotation options",
         lambda: "deal_options(" in inspect.getsource(engine._quote_to_email)
         and "deal_options(" in inspect.getsource(engine._confirm_signed)
         and "deal_options(" in inspect.getsource(__import__("cortex.pipeline", fromlist=["x"]).record_quotation_sent))

    def _opt_intent():
        i = engine._quote_intent("Keep the current quote, and add a second option at 18,000 + VAT without the voice over.")
        j = engine._quote_intent("On option B, drop the vertical cut-down.")
        return bool(i) and i.get("mode") == "option" and i.get("target") == 18000 and bool(j) and j.get("option") == "B"
    case("'add a second option' is an option; 'on option B' targets B", "quotation options", _opt_intent, model=True)

    # --- an open cockpit never runs old code against a newer server (Gino's New deal form, 14 Oct 2026)
    import re as _re_b
    _web = __import__("os").path.join(__import__("os").path.dirname(__import__("os").path.dirname(
        __import__("os").path.dirname(__import__("os").path.abspath(__file__)))), "web")
    _sw = open(_web + "/sw.js", encoding="utf-8").read()
    _ix = open(_web + "/index.html", encoding="utf-8").read()
    _api = __import__("cortex.api", fromlist=["x"])
    case("the app's build equals the service worker's cache and the server reads it", "Gino 14 Oct",
         lambda: bool(_api.cockpit_build()) and f"const CACHE = '{_api.cockpit_build()}'" in _sw
         and "'X-Cortex-Build':APP_BUILD" in _ix and "checkBuild(true)" in _ix)
    case("a write from another build is refused with a reload message; an old form is told it is out of date",
         "Gino 14 Oct",
         lambda: "stale_build" in inspect.getsource(_api._refuse_stale_cockpit)
         and "model_fields_set" in inspect.getsource(_api.crm_create_deal))
    case("it is an opportunity, never a deal, on the create form and in Talk", "owner 14 Oct",
         lambda: "New deal" not in _ix and "Create deal" not in _ix and "Deal name" not in _ix
         and any(t["name"] == "create_opportunity" for t in _api.SKILL_TOOLS)
         and not any(t["name"] == "create_deal" for t in _api.SKILL_TOOLS))

    # --- a team member talks to Cortex on WhatsApp as themselves (owner, 14 Oct 2026: Gino)
    _wa = __import__("cortex.whatsapp", fromlist=["x"])
    case("a team member's number goes to Talk as them, with their scope, answered on their phone", "Gino WhatsApp",
         lambda: "_team_message(" in inspect.getsource(_wa.ingest_cloud)
         and "user=" in inspect.getsource(_wa._talk_turn) and "to=to" in inspect.getsource(_wa._talk_turn)
         and "user if team else owner" in inspect.getsource(__import__("cortex.api", fromlist=["x"]).talk_from_whatsapp)
         and _wa.team_member("") is None)

    # --- Ayresh's mail is hers by hand (owner, 14 Oct 2026)
    _co3 = {"id": -1, "slug": "x"}
    _orig_mp = engine.manual_people
    engine.manual_people = lambda co: {"ayresh@sensa.digital"}
    try:
        _hm = engine.handled_manually(_co3, {"to": "Ayresh <ayresh@sensa.digital>", "email": "jlion@d-marin.com"})
        _hn = engine.handled_manually(_co3, {"to": "gino@sensa.digital", "email": "nobody@example.invalid"})
    finally:
        engine.manual_people = _orig_mp
    case("an email to a manual person never becomes a card; their deals are never auto-chased", "D-Marin 1233",
         lambda: _hm == "ayresh@sensa.digital" and _hn == ""
         and "handled_manually(" in inspect.getsource(engine.poll_inbox)
         and "handled_manually(" in inspect.getsource(engine.poll_sales_replies)
         and "_manual_owner(" in inspect.getsource(__import__("cortex.gate", fromlist=["x"])._check))
    # --- a big PDF sent to Talk is read as text, never dropped (13 Oct, 21MB brief on WhatsApp)
    import base64 as _b64
    _big = "data:application/pdf;base64," + _b64.b64encode(b"%PDF-1.4 " + b"0" * (11 * 1024 * 1024)).decode()
    _blk = __import__("cortex.api", fromlist=["x"])._image_blocks([_big], ["brief.pdf"])
    case("a PDF over the page limit becomes a text block saying so", "21MB brief",
         lambda: len(_blk) == 1 and _blk[0]["type"] == "text" and "too large" in _blk[0]["text"]
         and "cap=documents.MAX_DEAL_BYTES" in inspect.getsource(__import__("cortex.api", fromlist=["x"]).talk_from_whatsapp))

    # --- invites raise no notice; the digest arrives at the end of the day (owner, 14 Oct 2026)
    from datetime import datetime as _dtn, timezone as _tzn
    _nt = __import__("cortex.notifications", fromlist=["x"])
    _d1, _due1 = _nt.digest_slot(_dtn(2026, 10, 14, 10, 0, tzinfo=_tzn.utc))    # 14:00 Dubai
    _d2, _due2 = _nt.digest_slot(_dtn(2026, 10, 14, 15, 0, tzinfo=_tzn.utc))    # 19:00 Dubai
    case("a calendar invitation is not mail that waits for a reply; a client's question is", "Farheen invite x2",
         lambda: engine._no_reply_mail({"subject": "Updated invitation: Shama x Sensa @ Thu Oct 15, 2026"})
         and engine._no_reply_mail({"subject": "Hello", "attachments": [{"mime": "text/calendar"}]})
         and not engine._no_reply_mail({"subject": "Re: the quotation", "attachments": []}))
    case("the digest is delivered at 18:00 Dubai; later items go to the next day's", "digest end of day",
         lambda: _d1 == "2026-10-14" and _due1.hour == 14 and _d2 == "2026-10-15" and _due2.day == 15
         and "'snoozed'" in inspect.getsource(_nt.notify))

    # --- "which opportunity?" can be answered, once per person, never for an invite (14 Oct 2026)
    _evm = __import__("cortex.events", fromlist=["x"])
    _req = {"candidates": [{"id": 164, "title": "Shama - Ramadan", "stage": "Opportunity"},
                           {"id": 130, "title": "Shama - Qabilah", "stage": "Quote"}]}
    _coS = {"id": 3, "slug": "sensa"}
    case("the card answers by tap, by its number, by a deal number, 'none' or 'a new job'", "Shama 1230/1231",
         lambda: _evm._resolve_pick(_coS, _req, "1")[1]["id"] == 164 and _evm._resolve_pick(_coS, _req, "3")[0] == "none"
         and _evm._resolve_pick(_coS, _req, "none of these")[0] == "none"
         and _evm._resolve_pick(_coS, _req, "it's a new job: Ramadan billboard") == ("new", "Ramadan billboard")
         and "dealPickCard(" in open(_web + "/index.html", encoding="utf-8").read()
         and "pick_id" in inspect.getsource(_evm.answer_which_deal))
    case("an invite never asks; a second message joins the open question", "Shama 1230/1231",
         lambda: "_no_reply_mail(message)" in inspect.getsource(_evm.ask_which_deal)
         and "ONE QUESTION PER PERSON" in inspect.getsource(_evm.ask_which_deal))
    case("an automatic email is held when a meeting with them is booked", "Shama #164 chase",
         lambda: "next_meeting_with(" in inspect.getsource(__import__("cortex.gate", fromlist=["x"])._check))

    # --- uploaded files count as attached; a new job opens its own thread; one copy of a core document (14 Oct)
    case("the read-through sees files uploaded onto the card", "Merck 1239",
         lambda: engine._outgoing_names({"attachments": [{"x": 1}], "attachment_names": ["OPTION 1.pdf"]}) == ["OPTION 1.pdf"]
         and "_outgoing_names(dreq)" in inspect.getsource(engine._read_through))
    case("a deal-linked card never continues a thread another deal owns", "Merck 1239 on #5's thread",
         lambda: "_another_deals(" in inspect.getsource(engine._adopt_existing_thread))
    case("a new build of a core document retires the earlier copies with its name", "Body Double x5",
         lambda: "retire_same_name(" in inspect.getsource(__import__("cortex.documents", fromlist=["x"]).save))

    # --- a file he SHARES in Talk is context, never an attachment, and any attachment can be removed (card 1875,
    #     MERED: a WhatsApp screenshot sent so the opportunity notes could be updated was queued to go to the
    #     client, and two corrections ("don't attach our WhatsApp conversation", "remove the attachment") left it
    #     on the card, because removal only ever reached library documents, 20 Nov 2026)
    WA = {"context_files": ["data:image/jpeg;base64,AAAA"],
          "context_file_names": ["Screenshot_20261119_164903_WhatsApp.jpg"]}
    case("a file shared for context is not an attachment", "card 1875, MERED",
         lambda: engine._has_outgoing_attachment(WA) is False and engine._outgoing_names(WA) == [])
    case("a file he asked to attach still is", "card 1875, MERED",
         lambda: engine._outgoing_names({"attachments": ["data:x"], "attachment_names": ["Quotation.pdf"]})
         == ["Quotation.pdf"])
    case("Talk files are context unless his words ask to attach", "card 1875, MERED",
         lambda: engine._attach_asked("Thank him for the WhatsApp messages and confirm the call") is False
         and engine._attach_asked("attach the company profile") is True)
    case("'remove the attachment' reaches an uploaded file", "card 1875, MERED",
         lambda: engine._detach_all_asked("Remove the attachment and say confirming the call for today") is True
         and "context_file_names" in inspect.getsource(engine._apply_understood))
    case("a shared file never reaches the send path", "card 1875, MERED",
         lambda: "_context_only(req)" in inspect.getsource(engine._send_email_reply))
    case("a card names what sends and what was only read", "card 1875, MERED",
         lambda: all(s in inspect.getsource(__import__("cortex.api", fromlist=["x"])._enrich_action_card)
                     for s in ("att_sends", "att_context")))

    # --- mail to the support mailbox is support, client or not; a client's email is never a tender (Sampras, 14 Oct)
    _pol = __import__("cortex.policy", fromlist=["x"])
    case("a role mailbox decides even for a client on a deal; a person's address does not", "Sampras 1232 / #165",
         lambda: bool(_pol._ROLE_LOCAL.match("support")) and not _pol._ROLE_LOCAL.match("ben")
         and "by_address" in inspect.getsource(engine.poll_inbox)
         and "if not _cdeals and not _skip.get(\"copied\"):" in inspect.getsource(engine.poll_inbox))

    # --- one record of what is owed; deliverables get lead time and never draft an email (owner, 14 Oct 2026)
    _rm = __import__("cortex.reminders", fromlist=["x"])
    _ob = __import__("cortex.obligations", fromlist=["x"])
    from datetime import datetime as _dtw, timezone as _tzw
    case("every Cortex reminder on a deal is checked against what is already open", "Shama #164 x3",
         lambda: "obligations.check_new(" in inspect.getsource(_rm.create)
         and "deliver_by" in inspect.getsource(_rm._commitment_action))
    case("a deliverable owed Friday reminds two working days before (Wednesday)", "Shama treatments",
         lambda: _ob.working_days_before(_dtw(2026, 10, 16, 12, tzinfo=_tzw.utc), 2).day == 14
         and _ob.working_days_before(_dtw(2026, 10, 19, 12, tzinfo=_tzw.utc), 2).day == 15)

    # --- an identical quotation is never reissued; a new quotation replaces only quotation files (card 1246, 14 Oct)
    _qe = {"spec": {"sections": [{"items": [{"desc": "Ideation, storyboard and shot list", "qty": 1, "unit": 7500.0},
                                            {"desc": "Shoot day, crew of four", "qty": 1, "unit": 20000.0}]}]},
           "payment": ["50% on confirmation", "50% on delivery"]}
    _sec = lambda d, u: [{"items": [{"desc": d, "qty": 1, "unit": 7500.0}, {"desc": "Shoot day, crew of four", "qty": 1, "unit": u}]}]  # noqa: E731
    case("a rebuild with the same lines and prices is the same quotation; a changed price or a new line is not",
         "SEN-2026-0043 v5 = v4",
         lambda: engine._same_quotation(_qe, _sec("Ideation, storyboard and the shot list", 20000.0), None, None)
         and not engine._same_quotation(_qe, _sec("Ideation, storyboard and shot list", 18000.0), None, None)
         and not engine._same_quotation(_qe, _sec("Ideation, storyboard and shot list", 20000.0), ["70% now", "30% later"], None)
         and not engine._same_quotation(_qe, _sec("Drone aerial package with licensed pilot", 20000.0), None, None)
         and not engine._same_quotation({**_qe, "spec": {**_qe["spec"], "note": "Usage 12 months GCC online."}},
                                        _sec("Ideation, storyboard and shot list", 20000.0), None, None,
                                        {"note": "Usage in perpetuity, worldwide, all media."})
         and "unchanged" in inspect.getsource(engine.apply_correction))
    _db = __import__("cortex.db", fromlist=["x"])
    _qd = _db.one("select id, filename from company_documents where kind='quotation' and filename ~ 'SEN-2026-0043 v4'")
    _pd = _db.one("select id, filename from company_documents where kind='proposal' and filename ~ 'SEN-2026-0043 v4'")
    _qn = _db.one("select id, filename from company_documents where kind='quotation' and filename ~ 'SEN-2026-0043 v5'")
    case("approving a new quotation takes off the old quotation, never the proposal deck", "Shamal 1246",
         lambda: not (_qd and _pd and _qn) or engine._replaced_attachments([_qd, _pd], [_qn], ["SEN-2026-0043"]) == [_qd])

    # --- a confirmed ad click is a lead; only their own words are judged (A.Yousef, 14 Oct 2026)
    _wam = __import__("cortex.whatsapp", fromlist=["x"])
    case("our pre-filled text and ref are not their words; a confirmed click opens the opportunity", "Waheguru NFFQ5",
         lambda: _wam.their_words("Hi Sensa, I need a video produced in Dubai. My project: (ref NFFQ5)") == ""
         and _wam.their_words("Hi Sensa, I need a video produced in Dubai. My project: (ref NFFQ5) a hotel launch film") == "a hotel launch film"
         and "verified or (sug or {}).get" in inspect.getsource(_wam._process_message))

    # --- "not interested" closes everything an email raised and counts as our answer (owner, 15 Oct 2026)
    case("one tap closes the reply, its question and its next step; the deal's chase carries on", "1276-1279",
         lambda: "not_pursued" in inspect.getsource(engine.not_interested)
         and "resume_followups(" in inspect.getsource(engine.not_interested)
         and "not_pursued" in inspect.getsource(__import__("cortex.gate", fromlist=["x"])._check)
         and "not_pursued" in inspect.getsource(engine._rearm_stalled_chases)
         and "notInterested(" in open(_web + "/index.html", encoding="utf-8").read())

    # --- one flow per opportunity: every event re-checks its open items (owner, 15 Oct 2026)
    _fl = __import__("cortex.flow", fromlist=["x"])
    _gt = __import__("cortex.gate", fromlist=["x"])
    from datetime import datetime as _dtf, timezone as _tzf
    _deal_m = {"cadence": {"name": "closing", "working_days": True, "steps": [{"after_days": 1, "repeat": 1},
                                                                             {"after_days": 5, "repeat": 8}]},
               "followup_step": 1, "company": "Sensa"}
    _fl_floor = _gt._rhythm_floor(_deal_m, [{"event": "email_out", "ts": "2026-10-13T05:36:18Z"}])
    case("every timeline event and every closed card queues the deal for a re-check", "Inbox 15 Oct",
         lambda: "flow.mark(" in inspect.getsource(__import__("cortex.pipeline", fromlist=["x"]).log_deal)
         and "flow.mark(" in inspect.getsource(store.update_task)
         and "reconcile_rows" in inspect.getsource(_fl))
    case("a chase waits its full step from our last email (Massar: 13 Oct -> 20 Oct, not 15 Oct)", "Massar 1262",
         lambda: _fl_floor is not None and _fl_floor.date().isoformat() == "2026-10-20"
         and "_rhythm_floor(" in inspect.getsource(_gt._check))
    case("a held reminder waits silently; a real failure names its deal", "Shamal reminder 363",
         lambda: "gate.last_hold()" in inspect.getsource(__import__("cortex.reminders", fromlist=["x"]).fire)
         and "reminder-fail:" in inspect.getsource(__import__("cortex.reminders", fromlist=["x"]).fire))
    case("the day's calls are one card; the cockpit reloads when the flow changes the Inbox", "7 call notices",
         lambda: "touch-day:" in inspect.getsource(__import__("cortex.touch", fromlist=["x"]).fire)
         and "checkInboxRev" in open(_web + "/index.html", encoding="utf-8").read())

    case("a 'declined' read needs the client's own no; our decision not to pursue a message is not it", "Unified Robotics 149",
         lambda: _fl._client_said_no({"history": [{"event": "email_in", "text": "We have decided to go with another supplier."}]})
         and not _fl._client_said_no({"history": [{"event": "email_in", "text": "Dear Supplier, please quote for the below"},
                                                  {"event": "not_pursued", "text": "We chose not to pursue one message"}]}))

    case("a version he names is copied even when a later version exists", "Shama SEN-2026-0021 v4",
         lambda: "if not version and any(_version_is_priced(e) for e in later)" in inspect.getsource(engine.reissue_quotation)
         and "broken = [e for e in later if not _version_is_priced(e)]" in inspect.getsource(engine.reissue_quotation))

    case("a proposal that went to the client is never re-stamped by a quotation change", "Shama card 815",
         lambda: "_sent = None if force else _proposal_sent(p)" in inspect.getsource(engine.restamp_proposal_price))
    case("a price re-stamp of a creative deck runs no copy writer", "Shama card 815",
         lambda: "stage_copy" not in inspect.getsource(__import__("cortex.creative", fromlist=["x"]).adopt_quotation))
    case("approving a quotation that already went out drafts no second email", "Shama card 1290",
         lambda: "so no new email was drafted" in inspect.getsource(engine._quote_to_email))

    def _review():
        from . import review
        d = db.one("select id from crm_projects where stage in ('Opportunity','Quote') order by id desc limit 1")
        r = review.summary(d["id"]) if d else {"steps": [{"id": "CHASE"}]}
        return bool(r and r["steps"] and r["steps"][0]["id"] == "CHASE" or any(x["id"] == "CHASE" for x in r["steps"]))
    case("the pipeline review lists each opportunity's chase and next steps", "pipeline review", _review)

    from . import provider, api
    case("Talk: reading a card is not a creation claim; a tool result naming a card is proof", "Talk audit 16 Oct",
         lambda: not provider._claims_action("Card #1287 is in your Inbox waiting for you.")
         and provider._claims_action("I've drafted the email for you.")
         and bool(provider._CARD_IN_RESULT.search("Drafting an email ... as task #1287")))
    case("Talk: only the final round's text is the reply", "Talk audit 16 Oct",
         lambda: "final_text = round_text" in inspect.getsource(provider.chat_tools_stream))
    case("Talk: answer style rule is first in the always-on rules", "Talk audit 16 Oct",
         lambda: "ANSWER STYLE (owner, absolute" in api._shared_behaviour())

    from . import find as _fd
    case("Talk finds what he says aloud: Kabila -> Qabilah, Wealth -> WELF, ticky -> Tikkie", "Talk audit 16 Oct",
         lambda: (_fd.deals("Kabila") or [{}])[0].get("id") == 130 and (_fd.deals("Alexander at Wealth") or [{}])[0].get("id") == 167
         and (_fd.deals("ticky") or [{}])[0].get("id") == 108)
    case("Talk finds an email-less WhatsApp contact by a mis-heard name", "Rhonda Alhamad / Randa Al Hammad",
         lambda: any((c.get("first_name") or "").lower() == "randa" for c in _fd.contacts("Rhonda Alhamad")))
    case("a sound-alike needs some shared spelling: 'form' is not 'farheen'", "Talk audit 16 Oct",
         lambda: (_fd._phon(["form", "farheen"]) or True) and _fd.word_score("farheen", "form") < 0.6)

    def _owed_guard():
        """The database refuses to close owed work without proof (Shama R350). Run inside a rolled-back transaction."""
        from psycopg.types.json import Json as _J
        from . import obligations
        obligations.ensure_guard()

        class _Back(Exception):
            pass
        got = {}
        try:
            with db.connect() as c:
                with c.transaction():
                    r = c.execute("insert into reminders (title, due_at, created_by, target_type) values "
                                  "('Meeting commitment: regress guard test', now() + interval '9 days', "
                                  "'cortex-pipeline', 'none') returning id, owed").fetchone()
                    got["owed"] = r["owed"]
                    try:
                        with c.transaction():
                            c.execute("update reminders set status='cancelled' where id=%s", (r["id"],))
                        got["blocked"] = False
                    except Exception as e:  # noqa: BLE001
                        got["blocked"] = "OWED_GUARD" in str(e)
                    c.execute("update reminders set status='done', closed_evidence=%s where id=%s",
                              (_J({"kind": "owner", "who": "regress"}), r["id"]))
                    got["closed"] = True
                    raise _Back
        except _Back:
            pass
        return bool(got.get("owed") and got.get("blocked") and got.get("closed"))
    case("owed work cannot be closed without proof; with proof it can", "Shama R350, 16 Oct", _owed_guard)
    from . import flow as _flw
    case("the Inbox tidy only flags owed work, never closes or moves it", "Shama R350, 16 Oct",
         lambda: "obligations.flag(r[\"id\"], why)" in inspect.getsource(_flw._cancel_rem)
         and "could wait until" in inspect.getsource(_flw._apply))
    case("a model's 'it was delivered' must quote words really in the email", "Shama R350, 16 Oct",
         lambda: __import__("cortex.obligations", fromlist=["x"]).quote_in("please find attached the three creative options",
                                                                            "Hi, please find attached the three creative options.")
         and not __import__("cortex.obligations", fromlist=["x"]).quote_in("the meeting was the deliverable checkpoint",
                                                                           "We met on Thursday."))

    case("owed work whose email is held still shows as a notice", "D-Marin R336, 16 Oct",
         lambda: "owed-held:" in inspect.getsource(reminders.fire))
    case("a card holding several due items says how many", "Shama 1200, 16 Oct",
         lambda: "things due" in inspect.getsource(__import__("cortex.notifications", fromlist=["x"]).notify))

    case("the tidy never judges a reminder's own notice while the reminder is open", "iTellu N1164, 16 Oct",
         lambda: "r.last_notification_id=n.id" in inspect.getsource(_flw._open_items))

    from . import cast as _cst
    case("a follow-up goes to the opportunity's lead, whoever the thread was with", "Heaven card 1297, 17 Oct",
         lambda: "addressed_to_lead" in inspect.getsource(engine._adopt_existing_thread)
         and "cast.our_lead" in inspect.getsource(engine._deal_sender))
    case("an owner's word on who's who is pinned; a read never invents a person or role", "cast list, 17 Oct",
         lambda: "his word stands" in inspect.getsource(_cst._apply) and "never invented" in inspect.getsource(_cst._apply)
         and set(_cst.ROLES) == {"lead", "decision", "member", "cc", "support", "left"})
    case("a post-meeting email reads the full meeting, not the brief", "Heaven card 1297, 17 Oct",
         lambda: "meeting_full" in inspect.getsource(engine._draft_context_for_reply))

    # --- meeting notes to a client: the summary only (owner, 18 Oct, Heaven card 1301)
    from . import meetnotes as _mn, documents as _docs
    _TABBED = ("﻿✍️ Quick notes\nPlease rate the new Quick notes tab by taking a short survey.\nSensa and Heaven\n\n"
               "Oct 16, 2026\nabraham@heavenproperties.com balazs@heavenproperties.com\n\n"
               "Company introductions and AI production capabilities reviewed.\n\nPricing and service packages\n"
               "* Packages include 30 second primary videos.\n\nNext steps\n"
               "* [Abraham Kovacs] Provide Hungarian Data: Send the voice samples.\n\n"
               "Want to see more? View the full notes\n📝 Full notes\nSummary\nLonger summary.\nDetails\n"
               "Pricing: they utilize expensive top models like Kling 3 (00:32:42).\n📖 Transcript\n00:00:01\n"
               "Balazs: Thank you very much.")
    _EMAIL = ("Notes from “Call”\nThese notes have been sent to invited guests in your organization.\n"
              "Quick Notes\nProject Parameters and Budget\nThe estimated project budget is 80,000 to 100,000 AED to  \n"
              "cover 2 influencers.\nSuggested next steps\n[Shahnaz] Send Options: Compile and email a list.\n"
              "Meeting records Document Notes by Gemini\nIs the content of this email helpful?")

    def _summary_only():
        a = " ".join(_mn.summary_lines(_TABBED, "Sensa and Heaven"))
        b = _mn.summary_lines(_EMAIL)
        return ("Provide Hungarian Data" in a and "30 second primary videos" in a and "Kling" not in a
                and "Thank you very much" not in a and "survey" not in a and "@" not in a and "Sensa and Heaven" not in a
                and "to cover 2 influencers." in " ".join(b) and "Is the content" not in " ".join(b))
    case("meeting notes for a client are Gemini's summary and next steps, never Details or the transcript",
         "Heaven card 1301, 18 Oct", _summary_only)

    def _private_refused():
        try:
            _docs.card_ref({"id": 0, "kind": "meeting-notes", "filename": "x.txt", "path": "/x", "drive_id": None})
            return False
        except ValueError:
            return True
    case("the internal meeting record (with the transcript) can never go on a card or be sent", "18 Oct",
         lambda: _private_refused() and "PRIVATE_KINDS" in inspect.getsource(_docs.find)
         and "PRIVATE_KINDS" in inspect.getsource(engine._send_email_reply))
    # --- ONE next-steps list per opportunity (owner, 18 Oct: seven cases, Shama/Heaven/Workspace/HBMSU/Brent/Shamal/DSO)
    from . import nextsteps as _ns, gate as _gt, reminders as _rm, pipeline

    def _ns_rules():
        same = _ns._same("Send Farheen three ideas and three treatments for the Ramadan film",
                         "Send 3 ideas and 3 treatments for the Ramadan film to Farheen")
        tools = (_ns.tool_for("3 ideas and 3 treatments for the Ramadan commercial") == "creative_treatments"
                 and _ns.tool_for("Send the tailored proposal with packages and pricing") == "create_proposal"
                 and _ns.tool_for("Issue the pro forma invoice") == "issue_proforma")
        offer = pipeline._is_offer("We are happy to prepare sample extraction output if needed.")
        theirs_no_date = _ns._due("none", whose="them") is None and _ns._due("none", whose="us") is not None
        proof = _ns._in("We look forward to your consolidated feedback by 19 October",
                        "Thanks. We look forward to your consolidated feedback by 19 October.") and not _ns._in(
                            "they sent the signed quotation", "Lets do it. Send me bank details.")
        return same and tools and offer and theirs_no_date and proof
    case("next steps: a re-mention matches, work names its tool, an offer is never owed, theirs has no invented date",
         "seven cases, 18 Oct", _ns_rules)
    case("every event RE-PLANS the whole opportunity: each change carries a quote checked by code, the owner's items "
         "are his, only his note dismisses, an offer is never owed",
         "owner 18 Oct: 'look at the entire opportunity ... create the correct next step' (Estithmar #172)",
         lambda: all(x in inspect.getsource(_ns._replan) for x in (
             "_in(q, corpus)", 'it.get("source") == "owner"', 'st == "dismissed"', "pipeline._is_offer(q)",
             "_timeline(deal_id)")) and "_deal_lock" in inspect.getsource(_ns.observe)
         and _ns.REPLAN_MODEL_DEFAULT == "claude-opus-5")
    case("a To do card can be dismissed (the step stays on the list); a call about a quotation names no build tool",
         "Welf #167, 19 Oct",
         lambda: _ns.tool_for("Hold the call with Alexander tomorrow to run through the proposal and quotation") is None
         and _ns.tool_for("Send the revised quotation") == "create_quotation"
         and "todoTalkOpen(${t.id},false)\">Type</button><button class=\"btn sm\" onclick=\"notifAct(${t.id},'dismiss')\">Dismiss"
         in open(os.path.join(os.path.dirname(__file__), "..", "..", "web", "index.html"), encoding="utf-8").read())
    def _ref_routing():
        from . import crm as _c
        ok_codes = (_c.tender_code("RE: Salma MARKETING-STUDIO ( RAF-REQ-0000127782/ SALMA-PR-0000006721)") == "RAF-REQ-0000127782"
                    and _c.tender_code("RFQ for a promotional campaign for DAWAK, ( RAF-REQ-0000162089/ TLC-PR-26015197)")
                    == "RAF-REQ-0000162089"
                    and _c.tender_code("Re: Quotation SEN-2026-0024 for the SAKINA films") == ""
                    and _c.tender_code("Wasl, Viya corporate festive video (RFQ 2026_1170)") == "2026_1170")
        tool = _ns.tool_for("Prepare the two quotations for the DAWAK campaign covering concept, filming") == "create_quotation"
        return ok_codes and tool and "find_tender_deal(company.get(\"slug\")" in inspect.getsource(
            __import__("cortex.events", fromlist=["x"]).they_wrote)
    case("an email with an RFQ reference goes to that RFQ's opportunity, or opens a new one; a quote step says quotation",
         "RAFED #136, 20 Oct", _ref_routing)

    case("after a correction the card reloads and the box clears, rule offer or not", "Al Barsha card 1374, 20 Oct",
         lambda: "THE REDRAFT ALWAYS SHOWS" in open(os.path.join(os.path.dirname(__file__), "..", "..", "web",
                                                                  "index.html"), encoding="utf-8").read())

    def _people_off():
        from . import nextsteps as _n, crm as _c
        on = ["shahnawaz.khan@sheraa.ae", "a.farhan@sheraa.ae", "jamal@gambit.ae", "shahnaz@gambit.ae", "procurement@sheraa.ae"]
        g = engine._people_matching("all people from Gambit", on)
        return (sorted(g) == ["jamal@gambit.ae", "shahnaz@gambit.ae"]
                and engine._people_matching("everyone at gambit", on) == g
                and engine._people_matching("jamal@gambit.ae", on) == ["jamal@gambit.ae"]
                and engine._people_matching("Sheraa", on) == ["shahnawaz.khan@sheraa.ae", "a.farhan@sheraa.ae",
                                                              "procurement@sheraa.ae"]
                and not engine._people_matching("Unknown Agency", on)
                and bool(_n._EMAIL_STEP.search("Email Luna to propose another call to go through the proposal"))
                and not _n._EMAIL_STEP.search("Send the tailored proposal with pricing, packages and specifications")
                and "role\": \"left\", \"pinned\": True" in inspect.getsource(_c.remove_deal_contact))
    case("'remove everyone from Gambit' takes them off the email; a person removed from an opportunity stays off; an "
         "email step is an email", "Sheraa card 1389 / iTellu #113, 21 Oct", _people_off)

    def _owner_chase():
        from . import gate as _g
        h = [{"event": "email_out", "ts": "2026-10-15T08:00:00+00:00"},
             {"event": "chase_set", "ts": "2026-10-21T04:54:00+00:00", "text": "Next chase set to Wed 21 Oct"}]
        return (_g.owner_set_chase(h) and _g._rhythm_floor({"cadence": None}, h) is None
                and not _g.owner_set_chase([h[1], {"event": "email_out", "ts": "2026-10-21T06:00:00+00:00"}]))
    case("a chase date the owner set beats the rhythm floor", "MBK Marine #141, 21 Oct", _owner_chase)

    def _hundreds():
        from . import ratecard
        lines = [{"unit": 1800.0, "qty": 1}, {"unit": 4200.0, "qty": 1}, {"unit": 900.0, "qty": 1}]
        rem = ratecard._spread_in_steps(lines, -300.0, 100)
        ok_spread = (rem == 0 and all(float(x["unit"]) % 100 == 0 for x in lines)
                     and sum(float(x["unit"]) for x in lines) == 6600.0)
        return (ratecard._round(870, 100) == 900.0 and ok_spread
                and "_spread_in_steps(ones, drift, step)" in inspect.getsource(ratecard.price_lines))
    case("lines moved to reach the owner's figure are priced in whole hundreds", "owner, 22 Oct", _hundreds)

    def _no_busy_booking():
        from . import calendar as _c
        pre, ext = inspect.getsource(engine._prebook_meeting), inspect.getsource(engine._maybe_extract_meeting)
        slot = inspect.getsource(engine._client_proposed_slot)
        send = inspect.getsource(engine._send_email_reply)
        return ("_slot_clash(" in pre and "_slot_clash(" in ext and "meet=not _person" in pre
                and "location" in inspect.signature(_c.create_event).parameters
                and "IS proposing that time" in slot and 'not mt2.get("in_person")' in send)
    case("nothing books into a busy slot; an in-person meeting gets no Meet link and no invite", "DSO card 1422, 22 Oct",
         _no_busy_booking)

    def _meeting_finds_its_job():
        from . import meetnotes, events
        ds = [{"id": 107, "title": "HBMSU - Learn From Anywhere (PART 2)", "stage": "Booked"},
              {"id": 32, "title": "HBMSU - Learn From Anywhere (PART 1)", "stage": "Close & review"},
              {"id": 24, "title": "HBMSU Graduation 2026 Video", "stage": "Close & review"}]
        two_live = [dict(ds[0]), {"id": 99, "title": "HBMSU other", "stage": "Opportunity"}]
        return ((meetnotes._bound_deal("", "Sensa Productions and Islam Salah", "", ds) or {}).get("id") == 107
                and meetnotes._bound_deal("", "Sensa Productions and Islam Salah", "", two_live) is None
                and "_ask_meeting(" in inspect.getsource(meetnotes.sweep)
                and "meeting_key" in inspect.getsource(events.answer_which_deal)
                and "file_meeting_on_deal" in inspect.getsource(events.answer_which_deal))
    case("a meeting files on the live job, or asks which; never left unlinked in silence", "HBMSU meeting 36, 27 Oct",
         _meeting_finds_its_job)

    def _notes_email_sees_every_calendar():
        from . import meetnotes
        cals = meetnotes._meeting_calendars()
        keys = {(c["company"], c["id"]) for c in cals}
        reg = {(e.get("company") or "sensa", e.get("id") or "primary") for e in (db.setting_get("availability_calendars") or [])}
        att = inspect.getsource(meetnotes._attendees_at)
        sweep = inspect.getsource(meetnotes.sweep)
        return (("sensa", "primary") in keys and reg <= keys and len(keys) == len(cals)
                and "_meeting_calendars()" in att and "availability_calendars" not in att
                and "_meeting_calendars()" in sweep and "_attribute_stored(" in sweep
                and sweep.count("_home_for(") == 1
                and "_home_for(" in inspect.getsource(meetnotes._attribute_stored))
    case("the notes email checks the same calendars as the sweep (hello@ included); a meeting stored unfiled is "
         "filed when its event is reached", "Qabilah meeting 38, 31 Oct", _notes_email_sees_every_calendar)

    def _post_meeting_to_the_right_person():
        from . import meetnotes
        ppl = {"as.alzarooni@hbmsu.ac.ae": "Aseela AlZarooni", "i.salah@hbmsu.ac.ae": "Islam Salah"}
        req = {"inquiry": {"name": "Aseela AlZarooni", "email": "as.alzarooni@nonexistent-regress.test"},
               "followup": "post-meeting", "brief": "POST-MEETING FOLLOW-UP after 'Sensa Productions and Islam Salah'."}
        return (meetnotes.named_in_title("Sensa Productions and Islam Salah", ppl) == "i.salah@hbmsu.ac.ae"
                and meetnotes.named_in_title("Weekly sync", ppl) is None
                and bool(engine._greeting_mismatch("Hello Islam,\n\nThank you for your time.", req))
                and "_pick_meeting_contact(" in inspect.getsource(meetnotes._spawn_post_meeting_followup)
                and "cc_extra" in inspect.getsource(meetnotes._spawn_post_meeting_followup))
    case("a post-meeting email goes to the person the meeting was with; a system brief is not the owner's words",
         "HBMSU card 1498, 27 Oct", _post_meeting_to_the_right_person)

    def _include_is_attach():
        return (engine._attach_asked("remove this paragraph\n\nand also include our ai capabilities pdf")
                and engine._attach_asked("add the company profile")
                and not engine._attach_asked("tell him I will send the concepts together with our AI capabilities deck")
                and not engine._attach_asked("we'll include the deck next week")
                and not engine._attach_asked("add a sentence thanking her"))
    case("'include our AI capabilities pdf' attaches it; a later send never does", "Shurooq card 1488, 26 Oct",
         _include_is_attach)

    def _not_interested_deal():
        from . import obligations as ob, invariants as inv, events as ev
        return (engine._subj_norm("Reminder: RE: SSMC RFQ for UAE Flag Day") == engine._subj_norm("SSMC RFQ for UAE Flag Day")
                and "Tender closes" not in ob._owed_sql() and "Commitment owed to" in ob._owed_sql()
                and 'set_project_stage(p["id"], "Rejected"' in inspect.getsource(engine.deal_not_interested)
                and "_not_pursued_match(" in inspect.getsource(engine._track_tender)
                and "_tender_in_scope(" in inspect.getsource(engine._track_tender)
                and "_not_pursued_match(" in inspect.getsource(engine._flag_skipped_opportunity)
                and '"dismissed"' in inspect.getsource(inv._owner_notices)
                and "_out_of_scope" in inspect.getsource(ev.they_wrote))
    case("not interested closes the whole opportunity; repeats stay quiet; dismissed health notices stay dismissed",
         "SSMC tender deal 179, 26 Oct", _not_interested_deal)

    def _step_for_a_person():
        from . import nextsteps as ns
        step = "Message Colonel Ebrahim at Dubai Police directly to find out where the submitted BAFO stands"
        to_ey = {"inquiry": {"name": "Shehryar Rahman", "email": "shehryar@nonexistent-regress.test"}}
        return (ns.personal_channel(step)
                and not ns.personal_channel("Email Luna to propose another call to go through the proposal")
                and not ns.personal_channel("Email Alex directly with the revised deck")
                and ns.personal_channel("WhatsApp Shahnawaz about the shoot date")
                and ("Ebrahim", True) in ns.named_people(step)
                and ns.named_people("Email Luna to propose another call")[:1] == [("Luna", False)]
                and ns.name_like("Ebrahim", "Ibrahim") and not ns.name_like("Ibrahim", "Shehryar")
                and bool(engine._greeting_mismatch("Dear Colonel Ibrahim,\n\nI hope you are well.", to_ey))
                and not engine._greeting_mismatch("Dear Shehryar,\n\nThanks.", to_ey)
                and not engine._greeting_mismatch("Hi Kostas,\n\nThanks.",
                                                  {"inquiry": {"name": "Konstantinos Kanellaidis", "email": "k@x.test"}})
                and not engine._greeting_mismatch("Dear Colonel Ibrahim,", {"inquiry": {"email": "a@x.test"}})
                and "personal_channel(what)" in inspect.getsource(ns.add)
                and "route_for(it, lead)" in inspect.getsource(ns._draft_email))
    case("a step for someone else is done with them, or is a To do; a greeting must match the To line",
         "Dubai Police card 1471, 25 Oct", _step_for_a_person)

    def _an_email_opens_with_a_greeting():
        real = ("I hope you're well. I wanted to add something to our last note on Sharjah Sustainable City II: "
                "please take a look at the latest piece we've created.\n\nThe quotation SEN-2026-0057 is still with you.")
        src = inspect.getsource(engine._ensure_clean_email_inner)
        return (engine._missing_greeting(real)
                and engine._missing_greeting("Thanks for getting in touch.")
                and not engine._missing_greeting("Hello Sarah,\n\nI hope you're well.")
                and not engine._missing_greeting("Dear Colonel Ibrahim,\n\nI hope you are well.")
                and not engine._missing_greeting("Good morning, Adham, I hope you're keeping well.")
                and not engine._missing_greeting("Hi,\n\nThanks.")
                and not engine._missing_greeting("\n\nHello Dominik,\n\nThanks.")
                and not engine._missing_greeting("")          # empty is the empty-body guard's job
                and "_missing_greeting(draft)" in src and "NO GREETING" in src)
    case("an email opens with a greeting: a draft with none is redrafted once before the Inbox",
         "Shurooq card 1796, 16 Nov 2026", _an_email_opens_with_a_greeting)

    def _signed_name_is_theirs():
        from . import api, engine
        msg = ("Hello, my name is John DiBartolo, and I'm a producer here in Brazil. What's the cost per minute?\n\n"
               "Grateful\n\njdi\n\nJohn DiBartolo\nProducer <https://pro.imdb.com/name/nm1916756>\n\n"
               "Em ter., 3 de nov. de 2026 08:31, Sensa Productions <news@news.sensa.digital> escreveu:\n> Rashad\n")
        y23 = {"inquiry": {"name": "Y23 Films", "email": "y23films@gmail.com", "message": msg}}
        quoted = {"inquiry": {"name": "Y23 Films", "email": "y23films@gmail.com",
                              "message": "What's the cost?\n\nOn Tue, Sensa wrote:\n> Best regards\n> Rashad Al-Safar"}}
        src = inspect.getsource(engine.approve_task)
        return (not engine._greeting_mismatch("Hello John,\n\nThanks for writing.", y23)
                and bool(engine._greeting_mismatch("Hello Rashad,\n\nThanks.", quoted))   # a quoted name is not theirs
                and engine._self_named(msg)[:1] == ["John"]
                and "dom not in _FREEMAIL" in inspect.getsource(engine._greeting_mismatch)
                and "email_send_problem(task)" in src
                and "engine.email_send_problem(t)" in inspect.getsource(api._enrich_action_card))
    def _composed_email_books():
        from . import engine
        from datetime import datetime as _dt
        slot = _dt(2026, 11, 6, 15, 0, tzinfo=engine._GST)
        his = {"brief": "Very short confirmation email to Farheen, Friday at 11:00."}
        chase = {"brief": "Chase them and propose Friday 3pm.", "followup": True}
        tok = engine._CORRECTION_NOW.set("Reschedule this for 3PM. On Friday and include the meeting link.")
        try:
            moved = engine._owner_set_slot({"id": 0}, his, slot)
        finally:
            engine._CORRECTION_NOW.reset(tok)
        src = inspect.getsource(engine._maybe_extract_meeting)
        return (moved
                and engine._owner_set_slot({"id": 0}, his, _dt(2026, 11, 6, 11, 0, tzinfo=engine._GST))
                and not engine._owner_set_slot({"id": 0}, chase, slot)            # Cortex's own brief books nothing
                and not engine._owner_set_slot({"id": 0}, {"brief": "Say thanks."}, slot)
                and '("email_reply", "email_draft")' in src and "_owner_set_slot(task, req, dt)" in src)
    def _newsletter_reply_from_author():
        from . import engine, newsletter as nl
        co = store.get_company(3) or {}
        dom = nl.send_domain(3) or "news.sensa.digital"
        john = {"references": f"<20261103113152.760311312748a4d5@{dom}>"}
        src = inspect.getsource(engine._draft_direct_reply)
        return (engine._answers_newsletter(co, john)
                and not engine._answers_newsletter(co, {"references": "<abc@mail.gmail.com>"})
                and not engine._answers_newsletter(co, {})
                and "_answers_newsletter(co, e)" in src and "newsletter_replies_from" in src)
    def _card_names_its_deal():
        from . import api
        import pathlib
        html = (pathlib.Path(__file__).resolve().parents[2] / "web" / "index.html").read_text(encoding="utf-8")
        row = db.one("select id from tasks where deal_id is not null and kind in ('email_reply','email_draft') "
                     "order by id desc limit 1")
        live = True
        if row:
            t = api._enrich_action_card(dict(store.get_task(row["id"])))
            live = bool((t.get("deal_link") or {}).get("id"))
        return (live and "${dealLine(t,isEmail)}" in html and "No opportunity linked" in html
                and '"deal_link"' in inspect.getsource(api._enrich_action_card))
    def _issue_opens_in_app():
        import pathlib
        html = (pathlib.Path(__file__).resolve().parents[2] / "web" / "index.html").read_text(encoding="utf-8")
        return ("function showHtmlOverlay(" in html and "window.open(''" not in html
                and html.count("showHtmlOverlay(await r.text()") >= 2)
    case("a newsletter issue opens inside Cortex, never in a popup the browser blocks",
         "Open Your Eyes View issue, 5 Nov", _issue_opens_in_app)

    def _next_move_tag():
        from . import api
        import pathlib
        html = (pathlib.Path(__file__).resolve().parents[2] / "web" / "index.html").read_text(encoding="utf-8")
        rows = [dict(r) for r in db.query("select id from crm_projects where automation='auto' and next_followup is not null "
                                          "order by id desc limit 3")]
        api._next_moves(rows)
        ok_live = all((r.get("next_move") or {}).get("at") for r in rows)
        return (ok_live and "${nextMoveTag(x)}" in html
                and "_next_moves(rows)" in inspect.getsource(api.crm_opportunities)
                and "_next_moves(rows)" in inspect.getsource(api.crm_projects))
    case("every opportunity and project row shows its next chase, to-do or reminder and when",
         "owner, 5 Nov", _next_move_tag)

    def _quote_chase_every_two_days():
        from . import crm, gate, engine
        cad = crm.CLOSING_CADENCE
        pts = [s["after_days"] for s in cad["steps"]]
        emailed_rfp = {"title": "XPLOR - cinematic promotional film", "history": [
            {"event": "email_in", "text": "from adham@xplor.world: Request for Proposal – XPLOR National Resilience"}]}
        portal = {"title": "Tender: Video Production RFP", "history": [{"event": "tender", "text": "circular"}]}
        from datetime import datetime as _dt, timezone as _tz
        hist = [{"event": "email_out", "ts": "2026-11-04T04:32:24Z"}]
        deal = {"cadence": cad, "followup_step": 1, "company": "Sensa"}     # the row has already moved on to step 1
        due = gate._rhythm_floor(deal, hist, 0)                               # the receipt check being fired
        return (pts[:2] == [1, 2] and cad["steps"][1]["repeat"] >= 5
                and not crm.is_formal_tender(emailed_rfp) and crm.is_formal_tender(portal)
                and due is not None and due.date() <= _dt(2026, 11, 5, tzinfo=_tz.utc).date()
                and '"followup_step": int(opp.get("followup_step") or 0)' in inspect.getsource(engine._spawn_followup_card)
                and '(request or {}).get("followup_step")' in inspect.getsource(gate._check))
    case("after a quote: receipt check next working day, then every 2; only a portal tender is weekly; the chase being "
         "fired is measured by its own step", "XPLOR deal 190, 5 Nov", _quote_chase_every_two_days)

    def _who_cortex_writes_as():
        from . import engine, profile as _pf
        p = _pf.get(3) or {}
        fin = db.one("select id from skills where company_id=3 and skill_key like 'finance-%%' order by id limit 1")
        sales_card = {"company_id": 3, "skill_id": None, "request": {"category": "client"}}
        admin_card = {"company_id": 3, "skill_id": (fin or {}).get("id"), "request": {"category": "finance"}}
        src = inspect.getsource(engine._draft_context_for_reply)
        return ("ayresh@sensa.digital" not in [x.lower() for x in (p.get("draft_senders") or [])]
                and engine._may_draft_as(3, "rashad@sensa.digital", sales_card)
                and engine._may_draft_as(3, "gino@sensa.digital", sales_card)
                and not engine._may_draft_as(3, "ayresh@sensa.digital", sales_card)
                and engine._may_draft_as(3, "ayresh@sensa.digital", admin_card)
                and "not_a_drafter(" in src and src.count("_adopt_existing_thread(task, req, manifest)") >= 2)
    case("Cortex writes sales and client mail as Rashad or Gino; Ayresh only on admin cards, copied on the rest",
         "Shama card 1641, 5 Nov", _who_cortex_writes_as)

    def _cards_get_their_deal():
        from . import engine
        src = inspect.getsource(engine.autolink_open_cards)
        return ("len(opts) == 1" in src and "autolink_open_cards()" in inspect.getsource(engine.run)
                and engine.card_deal_options({"kind": "blog", "request": {}}) == []
                and engine.card_deal_options({"kind": "email_reply", "deal_id": 1, "request": {}}) == [])
    case("an open email card whose sender has one live opportunity goes on it; several are his pick; none can create",
         "owner, 5 Nov", _cards_get_their_deal)

    case("every Inbox card names the opportunity it is on, and a tap opens it",
         "Shama card 1641, 5 Nov", _card_names_its_deal)

    case("a reply to our newsletter is answered by its author, not whichever mailbox claimed it",
         "Y23 Films card 1648, 5 Nov", _newsletter_reply_from_author)

    case("an email we compose books its meeting when the owner names the time or asks for the link",
         "Shama Perfumes card 1641, 5 Nov", _composed_email_books)

    case("the name they sign with is theirs, a free-mail domain is not a company, and a card shows why it cannot send",
         "Y23 Films card 1648, 5 Nov", _signed_name_is_theirs)

    def _owner_ask_kept():
        said = ("Yes. This is good. You can confirm that you're avail happy to meet. However, if you could kindly ask if "
                "it's possible, we could do the call on the following meeting link. And then say, if not, it's okay. "
                "Please share the... Your your invite.")
        before = ("Hello Bernadette,\n\nTomorrow at 12:00 PM Doha time works well for us.\n\nWould it be possible to hold "
                  "the call on the following Google Meet link: https://meet.google.com/vpk-fuvi-jbv? If that is not "
                  "convenient, it is no problem at all, please do send through your own invitation and we will join."
                  "\n\nWe are looking forward to the call. We look forward to speaking with you then.")
        cut = ("Hello Bernadette,\n\nTomorrow at 12:00 PM Doha time works well for us.\n\nHere is the Google Meet link "
               "for the call: https://meet.google.com/vpk-fuvi-jbv\n\nWe look forward to speaking with you then.")
        kept = before.replace("We are looking forward to the call. ", "")
        return (bool(engine._owner_ask_lost(before, cut, said)) and not engine._owner_ask_lost(before, kept, said)
                and "owner=text" in inspect.getsource(engine.apply_correction))
    case("the final read-through never cuts what the owner's correction asked for", "Estithmar card 1405, 21 Oct",
         _owner_ask_kept)

    def _tax_invoice():
        from . import nextsteps, taxinvoice
        src = inspect.getsource(taxinvoice.render)
        return (nextsteps.tool_for("Tax invoice for quotation SEN-2026-0021 at final agreed amount") == "issue_tax_invoice"
                and nextsteps.INVOICE_STEP.search("Tax invoice for quotation SEN-2026-0021")
                and "TAX INVOICE" in src and "Signature" not in src and "Terms" not in src
                and "INVOICE_STEP" in inspect.getsource(__import__("cortex.pipeline", fromlist=["x"]).suggest_next_step))
    case("an invoice next step is a tax invoice, never a quotation; the tax invoice carries no signature or terms",
         "Shama card 1401, 21 Oct", _tax_invoice)

    def _deal_email():
        html = open(os.path.join(os.path.dirname(__file__), "..", "..", "web", "index.html"), encoding="utf-8").read()
        return ("keep_email(int(did)" in inspect.getsource(pipeline.record_send)
                and "extra={\"email_id\": _eid}" in inspect.getsource(pipeline.record_send)
                and "h.email_id?emailLine(p,h.email_id)" in html and "/api/crm/deal-email/" in html)
    case("every email we send is kept on the opportunity with a one-line summary and opens in full", "owner, 21 Oct",
         _deal_email)

    def _star():
        from . import crm as _c, api as _a
        html = open(os.path.join(os.path.dirname(__file__), "..", "..", "web", "index.html"), encoding="utf-8").read()
        return ("set_star(project_id, False" in inspect.getsource(_c.set_project_stage)
                and "stage\") in FORECAST_STAGES" in inspect.getsource(_c.set_star)
                and "starred_currencies" in inspect.getsource(_a.crm_opportunities)
                and "Starred value" in html and "o.starred" in html and "starBtn(p,16)" in html)
    case("a starred opportunity sits at the top by value, its value beside the forecast; it drops off when it leaves "
         "the sales stages", "owner, 21 Oct", _star)

    def _bare_wa():
        sk = {"rules": ["AUTO REPLY: Hi {name}, thanks for getting in touch with {company}. Rashad will be in touch.",
                        "AUTO REPLY NO DETAILS: Hi {name}, thanks for getting in touch with {company}. Can you give us a "
                        "short description of the video you are looking for?\n(guidance)"]}
        co = {"name": "Sensa Productions"}
        return (whatsapp.bare_enquiry("Hi Sensa, I need a video produced in Dubai. My project: (ref LENB3)")
                and not whatsapp.bare_enquiry("Hi Sensa, I need a video produced in Dubai. My project: a 60 second "
                                              "launch film for our perfume (ref LENB3)")
                and whatsapp.bare_enquiry("Hi Sky Vision, I would like to enquire about drone filming. (ref ABCDE)")
                and "short description" in whatsapp.auto_reply_text(sk, co, "Rajanya", bare=True)
                and "(guidance)" not in whatsapp.auto_reply_text(sk, co, "Rajanya", bare=True)
                and "Rashad will be in touch" in whatsapp.auto_reply_text(sk, co, "Rajanya", bare=False)
                and "Rashad will be in touch" in whatsapp.auto_reply_text({"rules": sk["rules"][:1]}, co, "R", bare=True))
    case("a WhatsApp enquiry that is only our pre-filled text gets the acknowledgement that asks what the video is for",
         "Rajanya, ref LENB3, 21 Oct", _bare_wa)

    def _sent_1381():
        edit = ("Remove the sentence claiming the package 'includes the Dubai Police Innovation film and the AI legal "
                "services presenter concept'. Those are sample films shown inside the proposal.")
        return (not engine._QUOTE_CHANGE.search(engine._EMAIL_EDIT.sub(" ", edit))
                and bool(engine._QUOTE_CHANGE.search(engine._EMAIL_EDIT.sub(" ", "remove two films from the quotation")))
                and "SentAlready" in inspect.getsource(engine.apply_correction)
                and "SentAlready" in inspect.getsource(engine.correct_task))
    case("a sent email cannot be corrected (no reopened card, no second send); 'remove the sentence ...' is an email "
         "edit, never a quotation change", "iTellu card 1381, 20 Oct", _sent_1381)

    def _xlsx_1378():
        from . import documents as _docs
        return (bool(_docs.SPREADSHEET.search("Dubai Silicon Oasis _DSO_ - Quotation SEN-2026-0038 v1 - 2026-10-13.xlsx"))
                and not _docs.SPREADSHEET.search("Dubai Silicon Oasis _DSO_ - Quotation SEN-2026-0038 v1 - 2026-10-13.pdf")
                and "pdf_twin(doc)" in inspect.getsource(_docs.card_ref)
                and "we never share spreadsheets" in inspect.getsource(engine._send_email_reply)
                and _docs._identity("X - Quotation SEN-2026-0038 v1 - 2026-10-13.xlsx")
                == _docs._identity("X - Quotation SEN-2026-0038 v1 - 2026-10-13.pdf"))
    case("an email never carries a spreadsheet: the PDF goes instead, and the send refuses one", "DSO card 1378, 20 Oct",
         _xlsx_1378)

    def _qi_1374():
        email_words = ("Redraft this. Don't put a scheduled call in. We've attached two proposals, one for the one off "
                       "eight videos and one for the retainer contract. The retainer contract comes at a considerable "
                       "cost saving. Explain politely that the one off quote is a bit more expensive as far as the "
                       "initial setup cost to create the AI characters. Don't ask for the script.")
        return (not engine._QUOTE_CHANGE.search(email_words)
                and bool(engine._QUOTE_CHANGE.search("remove the voice over from the quotation"))
                and bool(engine._QUOTE_CHANGE.search("bring it down to 28,000"))
                and bool(engine._QUOTE_CHANGE.search("quote them for 10 videos instead of 8"))
                and bool(engine._QUOTE_OPTION_WORDS.search("add a second option without the voice over"))
                and "guarded=task[\"kind\"] in EMAIL_RENDER_KINDS" in inspect.getsource(engine.apply_correction)
                and "a failed quotation build never swallows" in inspect.getsource(engine.apply_correction))
    case("an email instruction that talks about price is not a quotation change; a failed quotation build still "
         "redrafts the email", "Al Barsha card 1374, 20 Oct", _qi_1374)

    def _fold_1374():
        from . import documents as _docs
        labels = {"SEN-2026-0049": "Option A: AI PRESENTER VIDEOS QUOTATION option A",
                  "SEN-2026-0050": "Option B: AI CONTENT RETAINER QUOTATION option B"}
        rows = [{"id": 1140, "kind": "proposal", "deal_id": 170,
                 "filename": "Al Barsha Private Notary - AI content retainer - Proposal v4 - 2026-10-20.pdf"},
                {"id": 1110, "kind": "quotation", "deal_id": 170,
                 "filename": "Al Barsha Private Notary - Quotation SEN-2026-0049 v4 - 2026-10-20.pdf"},
                {"id": 1101, "kind": "quotation", "deal_id": None,
                 "filename": "Al Barsha Private Notary - Quotation SEN-2026-0050 v2 - 2026-10-19.pdf"},
                {"id": 1115, "kind": "quotation", "deal_id": None,
                 "filename": "Al Barsha Private Notary - Quotation SEN-2026-0050 v3 - 2026-10-20.xlsx"},
                {"id": 1107, "kind": "quotation", "deal_id": 170,
                 "filename": "Al Barsha Private Notary - Quotation SEN-2026-0050 v3 - 2026-10-20.pdf"},
                {"id": 1122, "kind": "quotation", "deal_id": None,
                 "filename": "Al Barsha Private Notary - Quotation SEN-2026-0050 v3 - 2026-10-20.pdf"}]
        q = "AI content retainer quotation"
        hits = sorted([r for r in rows if _docs._score(r, q, labels) > 0], key=lambda r: -_docs._score(r, q, labels))
        got, tied = _docs._choose(hits, q, labels, 170)
        deck = [r for r in rows if _docs._score(r, "the retainer proposal", labels) > 0]
        both, tie2 = _docs._choose(sorted(rows, key=lambda r: -_docs._score(r, "the quotation", labels)),
                                   "the quotation", labels, 170)
        return ((got or {}).get("id") == 1107 and not tied and [r["id"] for r in deck] == [1140]
                and both is None and len({_docs._identity(r["filename"]) for r in tie2}) == 2
                and "_fold_files_into_email(em, refs" in inspect.getsource(engine._draft_proposal_email))
    case("a quotation is matched by its card's name, never a proposal; approving a proposal adds its files to the "
         "open email instead of refusing", "Al Barsha card 1374, 20 Oct", _fold_1374)

    def _meet_1365():
        from . import api as _api
        mt = {"start": "2026-10-21T11:00:00+04:00", "minutes": 60, "event_id": "x",
              "meet": "https://meet.google.com/tki-jykz-xvs"}
        decline = ("Hello Ahmed,\n\nThank you for sending over the brief for the EuroLeague One Team Programme media "
                   "coverage.\n\nPreparing a quotation takes us real time on each occasion, and having had no feedback "
                   "or engagement so far on the proposals we have already submitted, including quotation SEN-2026-0033, "
                   "we would like to respectfully step back from submitting on this one.\n\nBest regards,")
        gheis = "Hello Gheis,\n\nYes, 4:00 PM today works well. Here is the link: https://meet.google.com/tki-jykz-xvs"
        words = "Hello Mai,\n\nWednesday 21 October at 11:00 Dubai time works for us; the invitation follows."
        twelve = "Hello Mai,\n\nWould Wed 21 Oct at 11am suit you?"
        bare = {"start": "2026-10-21T11:00:00+04:00", "minutes": 30}
        return (not engine._email_carries_meeting(decline, mt) and engine._email_carries_meeting(gheis, mt)
                and engine._email_carries_meeting(words, bare) and engine._email_carries_meeting(twelve, bare)
                and not engine._email_carries_meeting("Thanks, we will be in touch on the 21st.", bare)
                and "_email_carries_meeting" in inspect.getsource(engine._send_email_reply)
                and "meeting_invite" in inspect.getsource(_api._enrich_action_card)
                and "meeting_off" in inspect.getsource(engine._client_proposed_slot)
                and "meetingLine(t)" in open(os.path.join(os.path.dirname(__file__), "..", "..", "web",
                                                          "index.html"), encoding="utf-8").read())
    case("a meeting rides on an email only when the email carries it, and the card shows the invite before approval",
         "Special Olympics card 1365, 20 Oct", _meet_1365)

    def _dso_1353():
        from . import documents as _docs
        later = ("In the second paragraph, tell him that I will send over the concepts and the quotation also today, "
                 "together with our AI capabilities deck that outlines our previous experience with AI production, "
                 "and also our company portfolio ahead of the meeting.")
        remove = ("On the second paragraph, tell him we will send these over shortly. And remove any attachments "
                  "from this email. We'll send them in a short while. You know?")
        ok_attach = (not engine._attach_asked(later) and not engine._attach_asked(remove)
                     and engine._attach_asked("attach the trade licence and the company profile")
                     and engine._attach_asked("remove the quote and attach the profile instead"))
        ok_detach = (engine._detach_all_asked(remove) and engine._detach_all_asked("send it without attachments")
                     and engine._detach_all_asked("no attachments please")
                     and not engine._detach_all_asked("remove the quotation attachment")
                     and not engine._detach_all_asked(later))
        rows = [{"kind": "capabilities-deck", "filename": "Sensa - AI Avatar Posts.pdf"},
                {"kind": "capabilities-deck", "filename": "Sensa - Body Double - AI Character Social.pdf"},
                {"kind": "capabilities-deck", "filename": "Sensa - AI Production Capabilities Deck.pdf"}]
        best = max(rows, key=lambda r: _docs._score(r, "AI capabilities deck"))
        ok_doc = (best["filename"] == "Sensa - AI Production Capabilities Deck.pdf"
                  and _docs._score({"kind": "document", "filename": "Dubai Municipality - deck.pdf"}, "ai") == 0)
        clocks = engine._clocks_in("tomorrow, 10AM or 2PM, and Thursday at 1PM")
        from datetime import datetime as _dt
        base = _dt(2026, 10, 20, tzinfo=engine._GST)      # a Tuesday
        ok_time = (clocks == {(10, 0), (14, 0), (13, 0)}
                   and engine._day_from_words("tomorrow", base).day == 21
                   and engine._day_from_words("Thursday", base).day == 22
                   and engine._day_from_words("next Monday", base).day == 2
                   and engine._day_from_words("21 October", base).day == 21
                   and "owner_times" in inspect.getsource(worker.draft))
        return ok_attach and ok_detach and ok_doc and ok_time
    case("'we will send X later' never attaches; 'remove any attachments' clears them; a deck is matched by its real "
         "name; the owner's own meeting times beat the slot list", "DSO card 1353, 20 Oct", _dso_1353)

    def _push_rhythm():
        from . import crm as _c
        gaps = [p["after_days"] for p in _c.cadence_points(_c.CLOSING_CADENCE)][:7]
        tg = [p["after_days"] for p in _c.cadence_points(_c.TENDER_CLOSING_CADENCE)][:3]
        # owner, 5 Nov 2026: only a PORTAL tender (a circular on the deal) is weekly; an emailed RFP is an ordinary quote
        return (gaps == [1, 2, 2, 2, 2, 2, 2] and tg == [1, 5, 5]
                and _c.is_formal_tender({"title": "Tender: Video Production RFP", "history": [{"event": "tender"}]})
                and not _c.is_formal_tender({"title": "Al Hamra RAK IN MOTION", "history": [
                    {"event": "email_out", "text": "sent to kiran: RFP Invitation - RAK IN MOTION"}]})
                and not _c.is_formal_tender({"title": "Dubai Silicon Oasis - brand film", "history": []})
                and "restart_after_quote" in inspect.getsource(pipeline.record_quotation_sent)
                and "their_dates()" in inspect.getsource(_ns.tick))
    case("after a quote: receipt check, then every 2 working days (weekly only for a portal tender); "
         "their date wins", "owner 19 Oct: DSO / Al Hamra 'too slow'", _push_rhythm)

    def _tender_job():
        from . import crm as _c
        d = {"title": "Wasl, Viya corporate festive video (RFQ 2026_1170)", "history": []}
        return (not _c.same_job(d, "2026_1165", "Invitation to RFQ 2026_1165")
                and _c.same_job(d, "2026_1170", "RFQ 2026_1170 deadline extended")
                and not _c.same_job(d, "", "Digital Transformation Content Creation Agency - Hero Photography for Viya Corporate")
                and _c.same_job(d, "", "Viya festive video: clarification on the festive shoot")
                and "second_job=True" in inspect.getsource(engine._track_tender))
    case("a new RFQ from a client with an open RFQ is a new opportunity, never filed on the other job",
         "Wasl 2026_1165 on 2026_1170, RAFED, 19 Oct", _tender_job)
    case("every newsletter card in the Inbox opens its issue before approval",
         "owner, 19 Oct (card 602)",
         lambda: 'issue_link' in inspect.getsource(__import__("cortex.api", fromlist=["x"])._enrich_action_card)
         and "function viewIssue(" in open(os.path.join(os.path.dirname(__file__), "..", "..", "web", "index.html"),
                                           encoding="utf-8").read())

    def _contact_card():
        from . import whatsapp as _wa, crm as _crm
        m = {"type": "contacts", "contacts": [{"name": {"formatted_name": "Matt Brooke"},
                                               "phones": [{"phone": "+971 50 123 4567", "wa_id": "971501234567"}],
                                               "emails": [], "org": {"company": "White & Co"}}]}
        t = _wa._owner_text(m)
        return ("[SHARED CONTACT CARD] Name: Matt Brooke; Phone: +971 50 123 4567; Company: White & Co" == t
                and "add_deal_phone_contact" in inspect.getsource(__import__("cortex.api", fromlist=["x"])._update_opportunity)
                and "phone_key" in inspect.getsource(_crm.add_deal_phone_contact))
    case("a contact card shared on WhatsApp reaches Talk, and a number alone can go on an opportunity",
         "Matt Brooke #124, 19 Oct", _contact_card)

    def _byline_day():
        from .integrations import wordpress as _wpx
        html = ('<div><a href="x">Ben Smith</a> &nbsp;&middot;&nbsp; CTO &nbsp;&middot;&nbsp; 2026-06-24 &nbsp;&middot;&nbsp; '
                '7 min read</div><p>On 2026-05-01 we &nbsp;&middot;&nbsp; 2026-05-02 &nbsp;&middot;&nbsp;</p>')
        out = _wpx.restamp_byline(html, "2026-10-17")
        return ("CTO &nbsp;&middot;&nbsp; 2026-10-17 &nbsp;&middot;&nbsp; 7 min read" in out and "2026-05-02" in out
                and "2026-05-01" in out and "restamp_byline(" in inspect.getsource(_wpx.WordPress.go_live))
    case("a queued post goes live with the publish day in its byline, not the day it was built",
         "Snap Rewards 'Points vs Cashback', 18 Oct", _byline_day)

    def _keeps_place():
        root = os.path.join(os.path.dirname(__file__), "..", "..")
        web = open(os.path.join(root, "web", "index.html"), encoding="utf-8").read()
        end = chr(10) + "}" + chr(10)

        def body(head):
            return web.split(head, 1)[1].split(end, 1)[0]
        r = body("async function render(){")
        ib = body("async function renderInbox(v){")
        ni = body("async function notInterested(id){")
        dn = body("async function dealNotInterested(id, el){")
        return ("v.style.minHeight=v.offsetHeight" in r and "await renderInbox(v)" in r and "finally" in r
                and "pageScroller()" in r and "sc.scrollTop=_y" in r   # the page scrolls in <body>, never the window
                and "window.scrollTo(0,_y)" not in r
                and "setTimeout(_restore, 0)" not in r
                and ib.index("await api('/api/inbox'") < ib.index('<div class="ibhead">')   # fetch BEFORE the redraw
                and "const refreshing=" in ib and "${prevRules}" in ib
                and "cardGone(card); render();" in ni and "cardGone(card)" in dn
                and "dealNotInterested(${p.id},this)" in web and "dealNotInterested(${+t.target_id},this)" in web
                and "if(card) card.remove();" not in body("async function act("))
    def _deal_sheet():
        web = open(os.path.join(os.path.dirname(__file__), "..", "..", "web", "index.html"), encoding="utf-8").read()
        return ("function openDeal(" in web and "function closeDealSheet(" in web and "viewStash" in web
                and "addEventListener('popstate'" in web and 'onclick="dealBack()" aria-label="Back"' in web
                and "if(tab==='deal')" in web
                and "go('crm');setTimeout(()=>openProject(" not in web)   # no deal link leaves the card's tab any more
    def _slides_in_body():
        from . import engine as _en
        url = "https://docs.google.com/presentation/d/X/view"
        body = ("Dear Ashiq,\n\nThank you for confirming.\n\nPlease find attached our commercial quotation, along with "
                "our AI Influencer Deck for your reference.\n\nWe have produced six cinema grade films.\n\nBest regards,")
        dreq = {"attach_slides": [{"filename": "Sensa - AI influencer deck.pdf", "url": url}]}
        out = _en._with_slides_link(body, dreq)
        paras = out.split("\n\n")
        ok_place = paras[3].startswith("You can also view the deck as a Google Slides presentation") and url in paras[3]
        once = _en._with_slides_link(out, dreq) == out
        plain = _en._with_slides_link("Hello,\n\nShort note.\n\nBest regards,", dreq).split("\n\n")
        src = inspect.getsource(_en._ensure_clean_email)
        return (ok_place and once and plain[2].startswith("You can also view") and plain[3] == "Best regards,"
                and _en._with_slides_link(body, {}) == body and "_with_slides_link(draft, dreq)" in src)
    case("an email that attaches a deck with a Google Slides twin carries the Slides link in its body",
         "owner 7 Dec: card 2145 (DTC) showed the Slides link beside the attached deck but the email body had none: "
         "'I would have thought that the link would be in the body of the email'",
         _slides_in_body)
    def _zero_vat_invoices():
        from . import engine as _en, proforma as _pf, taxinvoice as _ti
        num = "ZZZ-REGRESS-0VAT"
        db.execute("delete from settings where key=%s", (f"quote_vat:{num}",))
        prof = _pf.vat_for(num, {"vat": "5%"})[0] == 0.05 and _pf.vat_rate({"vat": 0}) == 0.0 \
            and _pf.vat_rate({}) == 0.05
        zero = _pf.vat_for(num, {"vat": "5%"}, 0) == (0.0, "")
        try:
            _pf.vat_for(num, {}, 150)
            bad = False
        except ValueError:
            bad = True
        _pf.remember_vat(num, 0.0, "Zero-rated supply.", by="regress")
        kept = _pf.vat_for(num, {"vat": "5%"}) == (0.0, "Zero-rated supply.")
        db.execute("delete from settings where key=%s", (f"quote_vat:{num}",))
        words = (_en._vat_words({"vat_rate": 0.0}) == "(VAT at 0%)" and _en._vat_words({"vat_rate": 0.05}) == "including VAT"
                 and _en._vat_words({}) == "including VAT")
        wired = ("vat_for(number, data, vat_pct)" in inspect.getsource(_pf.issue)
                 and "vat_for(number, data, vat_pct)" in inspect.getsource(_ti.build)
                 and "remember_vat(" in inspect.getsource(_en.deliver_proforma)
                 and "remember_vat(" in inspect.getsource(_en.deliver_tax_invoice)
                 and "row.get(\"vat_rate\"" in inspect.getsource(_pf.render))
        return prof and zero and bad and kept and words and wired
    case("a pro forma or tax invoice can be issued at 0% VAT, and the rate stays with that quotation",
         "owner 16 Dec: 'fix Cortex so that it can create 0% VAT invoices if need be'",
         _zero_vat_invoices)
    def _single_film_full_frame():
        th = None
        film = {"youtube_video_id": "abc123XYZ00", "title": "One film", "label": "One film", "caption": "c"}
        d = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        d.casestudy("04 - Case study", "Atlantis The Royal", "A day told as a dream", "Body.", ["b"],
                    [{**film, "thumb": th}])
        d.samples("K", "Heading", "Intro.", [{**film, "thumb": th}])
        two = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        two.casestudy("K", "C", "H", "B", [], [{**film, "thumb": th}, {**film, "thumb": th}])
        lone = d.pages[0]
        return (len(d.pages) == 2 and "width:1280px;height:720px;display:block" in lone
                and "Atlantis The Royal" in lone and "A day told as a dream" in lone
                and "watch?v=abc123XYZ00" in lone and "width:1280px;height:720px;display:block" in d.pages[1]
                and "width:1280px;height:720px;display:block" not in two.pages[0])
    case("a page with one film shows it full frame, never tucked left beside blank space",
         "owner 17 Dec: 'never should there be one single video tucked over to the left'",
         _single_film_full_frame)

    def _first_delivery_payment():
        from . import crm as _crm, engine as _en, gate as _gate, pipeline as _pl
        rx = _crm._FIRST_DELIVERY_LINK
        links = (rx.search("Here are the files: https://we.tl/t-AbC123") and
                 rx.search("Download: https://wetransfer.com/downloads/abc/def") and
                 not rx.search("https://transfer.com/x") and not rx.search("we will transfer the files"))
        cad = _crm.FINAL_PAYMENT_CADENCE
        pts = _crm.cadence_points(cad)
        base = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)     # a Thursday
        third = _crm._schedule_point(cad, 1, base=base)
        rhythm = (pts[0]["action"] == "final_notice" and pts[1]["action"] == "final_payment"
                  and _crm._schedule_point(cad, 0, base=base) == base and third.weekday() == 1)   # Thu + 3 wd = Tue
        gated = (_gate.purpose({"followup": "final_notice"}) is None
                 and _gate.purpose({"followup": "final_payment"}) == "final_payment")
        wired = ("arm_final_payment(" in inspect.getsource(_pl.record_send)
                 and "gmail.new_part(" in inspect.getsource(_pl.record_send)
                 and "FIRST DELIVERY PAYMENT" in inspect.getsource(_crm.arm_final_payment)
                 and "_spawn_final_payment_card(" in inspect.getsource(_en._spawn_followup_card)
                 and "final_payment_active(" in inspect.getsource(_en._proforma_sent))
        rule = db.one("select 1 from skills s join companies c on c.id=s.company_id, jsonb_array_elements_text(s.rules) r "
                      "where c.slug='sensa' and s.skill_key='finance-chasing' and r like 'FIRST DELIVERY PAYMENT%%'")
        return bool(links and rhythm and gated and wired and rule)
    case("a first delivery (a WeTransfer link in our email) starts the final-payment notice and 3-working-day reminders",
         "owner 10 Dec: 'whenever Cortex sees an email go out, usually with a WeTransfer link on first delivery ... "
         "draft an email from [Ayresh] ... we require final payment on approval before releasing any unwatermarked "
         "files ... followed up every 3 or 4 days'",
         _first_delivery_payment)
    def _no_out_line_from_us():
        from . import engine as _en
        d = ("Hello Vikas,\n\nI wanted to check back in after sharing the pricing.\n\nBest regards,\nRashad\n\n"
             "If you're sure you'll never need support with production in the future, just reply \"out\" and I "
             "won't message you again.")
        out = _en._strip_campaign_optout(d)
        keep = "Hello,\n\nIs it out yet? We are working on it.\n\nBest regards,"
        src = inspect.getsource(_en._ensure_clean_email)
        return ("out\"" not in out and out.endswith("Rashad") and "check back in" in out
                and _en._strip_campaign_optout(keep) == keep and "_strip_campaign_optout(draft)" in src)
    case("an email sent from our own address never carries the campaign 'reply out' line",
         "owner 10 Dec: card 2212, an engaged follow-up from rashad@ to Vikas, ended 'just reply \"out\" and I won't "
         "message you again': the out option is only for Instantly campaign emails",
         _no_out_line_from_us)
    def _optout_silent():
        from . import instantly as _ins
        src = open(os.path.join(os.path.dirname(__file__), "instantly.py"), encoding="utf-8").read()
        h = src[src.index("def _handle("):src.index("ENGAGED_TAG = ")]
        quiet = h.index("if is_optout(text):", h.index("verdict='not_interested' where id")) < h.index("notifications.notify(")
        return (_ins.is_optout('"out"') and _ins.is_optout("Out") and not _ins.is_optout("out of office until Monday")
                and quiet and "cold replies read as not interested" in h)
    case("a cold reply of just 'out' suppresses the contact silently; only a judged 'no' raises the daily notice",
         "owner 7 Dec: Dennis de Rond replied \"out\" and a 'cold replies marked Not interested' notice appeared: "
         "'as long as it's working, I don't need to see notifications for that'",
         _optout_silent)
    def _instantly_price_on_skill():
        src = open(os.path.join(os.path.dirname(__file__), "instantly.py"), encoding="utf-8").read()
        rc = src[src.index("def _reply_card("):src.index("# ---------------------------------------------------------------- the engaged")]
        rule = db.one("select 1 from skills s join companies c on c.id=s.company_id, jsonb_array_elements(s.rules) r "
                      "where c.slug='sensa' and s.skill_key='outreach-cold-email-campaigns' and "
                      "r::text like '%%PRICING, TIMELINE AND REVISIONS%%' limit 1")
        return "no prices" not in rc and "never anything free" in rc and bool(rule)
    case("a cold-campaign reply card takes what to say about price from the skill, not from code",
         "owner 7 Dec: card 2123 (Vikas) asked about pricing, timelines and revisions; the reply brief said 'no prices' "
         "while the skill now gives the range, retainers and the storyboard process",
         _instantly_price_on_skill)
    def _nurture_dated():
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        from . import nurture as _nu
        now = _dt(2026, 12, 3, 9, tzinfo=_tz.utc)
        n = {"note": "TIMELY ANGLE: congratulate on the public launch + Central Bank licence",
             "note_at": _dt(2026, 8, 30, 9, tzinfo=_tz.utc)}
        prev = [{"id": 1603, "status": "rejected, NOT sent", "when": now - _td(days=30),
                 "opening": "Congratulations on the public launch and on securing the Central Bank licence"},
                {"id": 1055, "status": "rejected, NOT sent", "when": now - _td(days=60), "opening": "x"},
                {"id": 469, "status": "rejected, NOT sent", "when": now - _td(days=90), "opening": "x"}]
        nb, tb = _nu.note_block(n, prev, now=now), _nu.touches_block(prev)
        src = open(os.path.join(os.path.dirname(__file__), "nurture.py"), encoding="utf-8").read()
        rule = db.one("select 1 from universal_skill_rules, jsonb_array_elements(rules) r where "
                      "skill_key='sales-followup' and r::text like '%%REPEAT-NURTURE%%'")
        return ("written 30 Aug 2026, 95 days ago" in nb and "already in front of 3 earlier touches" in nb
                and "background, not news" in nb and "#1603, rejected, NOT sent" in tb and "Central Bank" in tb
                and _nu.note_block({"note": ""}, prev) == "" and _nu.touches_block([]) == ""
                and "touches_block(_prev) + note_block(n, _prev)" in src and bool(rule))
    case("a nurture touch sees its note's age and the earlier touches, so it never repeats a used angle",
         "owner 3 Dec: card 2088 (Huru) congratulated on an August launch for the fourth month running; 469, 1055, "
         "1603 opened the same way and were all rejected",
         _nurture_dated)
    def _notice_company():
        from . import invariants as _inv
        want = {"Sensa": "sensa", "Tabscanner": "tabscanner", "Sky Vision": "skyvision", "Snap Rewards": "snaprewards"}
        for name, slug in want.items():
            d = db.one("select id from crm_projects where company=%s order by id limit 1", (name,))
            if d and _inv.notice_company(d["id"]) != (store.get_company_by_slug(slug) or {}).get("id"):
                return False
        nt = open(os.path.join(os.path.dirname(__file__), "notifications.py"), encoding="utf-8").read()
        iv = open(os.path.join(os.path.dirname(__file__), "invariants.py"), encoding="utf-8").read()
        return (_inv.notice_company(None) is None and "company_id=coalesce(%s, company_id)" in nt
                and "company_id=notice_company(deal)" in iv)
    case("a health notice about a deal is filed under that deal's company, not shown in every company",
         "owner 1 Dec: Sensa deal 164 'nothing planned' showed in the Tabscanner Inbox: 'how did this end up in Tabscanner?'",
         _notice_company)
    def _crm_sheet():
        web = open(os.path.join(os.path.dirname(__file__), "..", "..", "web", "index.html"), encoding="utf-8").read()
        od = web[web.index("function openDeal("):]
        od = od[:od.index(chr(10) + "}" + chr(10))]
        return ("if(tab==='crm') return openProject(id);" not in od      # the CRM list is kept under the deal too
                and "async function crmListRefresh(" in web and "else crmListRefresh(ds.y);" in web)
    case("a deal opened from the Opportunities or Projects list opens over it; Back returns to the same place",
         "owner 1 Dec: 'if I click into one and I go back, it takes me back to the same place on the page'",
         _crm_sheet)
    case("a card's opened list stays open through a refresh and a trip to a deal",
         "owner 1 Dec: 'it takes me back to where the card is, but the card closes again'",
         lambda: "const OPEN_ND=new Set()" in open(os.path.join(os.path.dirname(__file__), "..", "..", "web",
                                                                "index.html"), encoding="utf-8").read()
         and "OPEN_ND.has(did))?'':'hidden'" in open(os.path.join(os.path.dirname(__file__), "..", "..", "web",
                                                                   "index.html"), encoding="utf-8").read())
    case("a deal opened from the Inbox or Calendar opens over it; Back returns to the same card",
         "owner 1 Dec: 'open in a new page so that I can just go there and deal with it and still stay on the same card'",
         _deal_sheet)
    case("every line on the calls card has a Deal button that opens its opportunity",
         "owner 1 Dec: 'include a link to the deal so that I can click through and update it'",
         lambda: "Open the opportunity to update it" in open(os.path.join(os.path.dirname(__file__), "..", "..", "web",
                                                                           "index.html"), encoding="utf-8").read()
         and '"deal_id": deal_id' in inspect.getsource(__import__("cortex.touch", fromlist=["x"]).fire))
    case("an action on a card keeps the page where it is: the card folds away, the list refreshes without a jump",
         "owner 27 Nov: 'I don't want it to refresh the page and go all the way to the top again'", _keeps_place)

    def _todo_talk():
        root = os.path.join(os.path.dirname(__file__), "..", "..")
        web = open(os.path.join(root, "web", "index.html"), encoding="utf-8").read()
        return ("function todoTalk(" in web and "About the To do on opportunity #" in web and "'To do'" in web
                and 'category="todo"' in inspect.getsource(_ns._todo_notice)
                and "_nsx.started_from_tool" in inspect.getsource(__import__("cortex.api", fromlist=["x"])._chat_prepare))
    case("a To do card is labelled To do, and Tap to talk sends the step to Talk; a started job shows on the card",
         "owner, 18 Oct", _todo_talk)

    def _voice_survives():
        root = os.path.join(os.path.dirname(__file__), "..", "..")
        web = open(os.path.join(root, "web", "index.html"), encoding="utf-8").read()
        unit = open(os.path.join(root, "deploy", "cortex-api.service"), encoding="utf-8").read()
        src = inspect.getsource(__import__("cortex.api", fromlist=["x"]).voice_stream)
        return ("function vRetry()" in web and "w.onclose=" in web and "vFinal();" in web and "vEnd();" in web
                and "ping_timeout=60" in src and "[voice] stream ended" in src and "--ws-ping-timeout 60" in unit)
    case("a voice stream that drops reconnects and replays the audio since the last phrase; the server tolerates a stall",
         "owner 18 Oct: 'detecting it ... then suddenly stops' (keepalive ping timeout)", _voice_survives)
    case("a sent email's history entry names what it carried, so a re-plan sees a quotation went out",
         "Merck #166, 18 Oct", lambda: "[attached:" in inspect.getsource(pipeline.record_send))
    case("a proposal step is never made from 'they asked for a proposal' alone; Quote needs an attached file",
         "Estithmar #172, 18 Oct",
         lambda: "Prepare and send the proposal" not in inspect.getsource(__import__("cortex.crm", fromlist=["x"]).qualify_opportunity)
         and "subject" not in inspect.getsource(pipeline.maybe_advance_on_send).split("names =")[1].split("if ")[0])
    case("no chase while WE owe the next step; no owed reminder is ever created again (it goes on the list)",
         "Shama #164 chase armed while we owed her, 18 Oct",
         lambda: "_ours and not any(i[\"whose\"] == \"them\" for i in _open)" in inspect.getsource(_gt._check)
         and "nextsteps.add(int(tid)" in inspect.getsource(_rm.create)
         and "for c in []:" in inspect.getsource(pipeline.record_send)
         and "nextsteps.observe_async" in inspect.getsource(pipeline.record_meeting))

    case("everything WE owe that is overdue or due within a week is a To do card in the Inbox, with Done / Not needed",
         "owner, 18 Oct: 'where's all the stuff on the inbox that should still be there'",
         lambda: _ns.TODO_AHEAD_DAYS == 7 and "_todo_notice(it)" in inspect.getsource(_ns.tick)
         and "todoAct(" in open(os.path.join(os.path.dirname(__file__), "..", "..", "web", "index.html"), encoding="utf-8").read())

    # --- creative treatments as building blocks (owner, 18 Oct: "three treatments ... without a quotation", "a
    # quotation for this proposal or that proposal, or for all three")
    from . import creative as _crv
    import types as _types

    def _treat_blocks():
        a = _crv._treatment_name("Heaven Global", "A", "The Glass Villa", None, 1, "2026-10-18")
        b = _crv._treatment_name("Heaven Global", "B", "Sky Tour", "SEN-2026-0050", 2, "2026-10-18")
        names_ok = (a == "Heaven Global - Treatment A - The Glass Villa - 2026-10-18.pdf"
                    and b.startswith(_crv._treatment_prefix("Heaven Global", "B")) and not a.startswith(
                        _crv._treatment_prefix("Heaven Global", "B")) and "Proposal" not in a)
        rows_ok = _crv.Job.quote_rows(_types.SimpleNamespace(s={"quote": {"skipped": True, "spec": {}}})) == ([], 0.0)
        miss = _crv._set_missing([
            {"letter": "A", "status": "done", "approved": True, "number": "SEN-1", "quote_approved": False},
            {"letter": "B", "status": "awaiting_approval", "approved": False, "number": None},
            {"letter": "C", "status": "cancelled", "approved": False, "number": None}])
        return names_ok and rows_ok and miss == ["quotation SEN-1 (treatment A)", "treatment B"]
    case("treatments: own file names, no price page without a quotation, the set waits for every approval",
         "owner, 18 Oct", _treat_blocks)
    case("a treatment never quotes unasked, files only over its own decks, and its set sends ONE email",
         "owner, 18 Oct",
         lambda: "skip_quote" in inspect.getsource(_crv._run)
         and "not (job.s.get(\"quote\") or {}).get(\"skipped\")" in inspect.getsource(_crv.revise)
         and "archive_prefix=prefix" in inspect.getsource(_crv.Job.stage_file)
         and "creative.set_email" in inspect.getsource(engine._draft_proposal_email)
         and "approve_in_set" in inspect.getsource(engine._execute))

    # --- a series of product films gets its own section after the hero film (owner, 18 Nov 2026, Calidus 211)
    def _product_section():
        calidus = {"deliverables": ["20 product films, one per product (13 video shoot combined with AI, 7 AI only), "
                                    "40 seconds to 1 minute each", "Corporate/hero film running across many products"],
                   "summary": "an IDEX 2027 content package of 20 product films plus a corporate film"}
        single = {"deliverables": ["One 60 second brand film"], "summary": "a hero film for the launch"}
        named = {"deliverables": ["A Wahash product film"], "summary": ""}
        job = _crv.Job.__new__(_crv.Job)
        job.s = {"brief": calidus, "copy": {}}
        untouched = job._product_pages(None, 7, lambda i: None) == 7     # no section written: nothing printed
        return (_crv.product_film_count(calidus) == 20 and _crv.product_film_count(single) == 0
                and _crv.product_film_count(named) == 0 and untouched
                and "self._product_pages(d, n, bgi)" in inspect.getsource(_crv.Job.render)
                and "product_film_count(self.s.get(\"brief\"))" in inspect.getsource(_crv.Job.stage_copy))
    case("a series of product films gets its own deck section, counted from the brief by code", "Calidus deal 211",
         _product_section)

    # --- health check: his notices are actionable, repairs are a log, repeats are root causes (owner, 18 Oct)
    from . import invariants as _inv, flow as _flow

    def _health_owner():
        c = next(x for x in _inv.CHECKS if x["key"] == "opportunity_without_contact")
        lines = _inv.owner_lines(c, [{"id": "124", "title": "Matt Brooke real estate agent AI social content",
                                      "stage": "Opportunity"}])
        key, title, body, deal = lines[0]
        sweeps = [x["key"] for x in _inv.CHECKS if x.get("sweep")]
        return (deal == 124 and key == "health:opportunity_without_contact:124" and "no contact" in title
                and "add the contact" in body and set(sweeps) == {"stale_inbox_items", "duplicate_obligations"}
                and "notifications.notify(\n                f\"Health check" not in inspect.getsource(_inv.run))
    case("the health check tells the owner only what he can act on, per opportunity, in plain words",
         "health card 1214, 18 Oct", _health_owner)

    def _flag_waits():
        deal = {"history": [{"event": "email_in", "ts": "2026-10-17T10:00:00Z"}]}
        from datetime import datetime as _dt, timezone as _tz
        return (_flow._awaiting_owner({"suspect": {"why": "x"}}, deal)
                and _flow._awaiting_owner({"owner_kept_at": _dt(2026, 10, 18, tzinfo=_tz.utc)}, deal)
                and not _flow._awaiting_owner({"owner_kept_at": _dt(2026, 10, 16, tzinfo=_tz.utc)}, deal)
                and not _flow._awaiting_owner({}, deal))
    case("a 'may be done' flag waits for his answer; 'still owed' holds until something new happens",
         "Heaven R439/R440 re-flagged 8 times, 18 Oct", _flag_waits)

    case("a post-meeting email carries the summary PDF, refreshed when fuller notes arrive", "Heaven card 1301, 18 Oct",
         lambda: "_attach_summary_to_request" in inspect.getsource(_mn._spawn_post_meeting_followup)
         and "rebuild=True" in inspect.getsource(_mn._refresh_followup))

    # --- the SaaS page builders (Heaven retainer deck, owner 17 Oct)
    def _saas_pages():
        d = deck._Deck(_co("sensa"), "Test", "#2BB3E8", "", "")
        d.pricing("K", "H", "i", [{"name": "Tier 1", "price": "AED 10,000", "period": "per month",
                                   "features": ["one", "two"], "highlight": True}], "n", "s")
        d.flow("K", "H", "i", [{"label": "1", "title": "t", "body": "b"},
                               {"label": "2", "title": "t", "body": "b"}], "", "s")
        d.faq("K", "H", [{"q": "q", "a": "a"}], "", "s")
        # a showcase with no readable image adds nothing rather than an empty page
        d.showcase("K", "H", "i", [{"image": "/no/such/file.jpg", "title": "t"}], "s")
        return (len(d.pages) == 3 and "Recommended" in d.pages[0]
                and "AED 10,000" in d.pages[0] and "&rarr;" in d.pages[1])
    case("the pricing, flow and faq pages build; showcase needs a real image",
         "Heaven retainer deck, 17 Oct", _saas_pages)

    def _solo_pricing_fills_the_page():
        d = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        d.pricing("K", "H", "i", [{"name": "One", "price": "AED 1", "period": "p", "blurb": "b",
                                   "features": ["a", "b", "c", "d", "e", "f", "g", "h"],
                                   "highlight": True}], "n", "s")
        solo = d.pages[0]
        # a lone card at 420px left two thirds of the page empty and pushed the note into the footer
        ok = "width:1136px" in solo and solo.count("display:inline-block;vertical-align:top") == 2
        # and the 8th feature is no longer silently dropped (the cap was [:7])
        ok = ok and ">h</span>" in solo
        three = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        three.pricing("K", "H", "i", [{"name": str(i), "price": "AED 1", "period": "p",
                                       "features": ["a", "b"]} for i in range(3)], "", "s")
        return ok and "width:352px" in three.pages[0] and "width:1136px" not in three.pages[0]
    case("a single pricing plan fills the page and keeps every feature",
         "iTellu one package, 20 Oct", _solo_pricing_fills_the_page)

    def _samples_six_in_two_rows():
        co = _co("sensa")
        ids = [r["youtube_video_id"] for r in __import__("cortex.db", fromlist=["x"]).query(
            "select youtube_video_id from media_assets where company_id=%s and youtube_video_id is not null "
            "limit 6", (co["id"],))]
        if len(ids) < 6:
            return True                      # nothing to prove on a library this small
        films = deck.films_by_ids(co["id"], ids)
        d = deck._Deck(co, "T", "#00DAFF", "", "")
        d.samples("K", "H", "i", films, "s")
        pg = d.pages[0]
        # six at 362px is nearly twice the 1136px the pad allows, so they wrap three to a row
        rows = pg.count('display:flex;gap:24px;margin-top')
        three = deck._Deck(co, "T", "#00DAFF", "", "")
        three.samples("K", "H", "i", films[:3], "s")
        return (rows == 2 and 'class="pg six"' in pg
                and three.pages[0].count('display:flex;gap:24px;margin-top') == 1
                and 'class="pg six"' not in three.pages[0])
    case("a samples page carries six films in two rows", "iTellu page 3, 20 Oct",
         _samples_six_in_two_rows)

    def _site_style():
        # tokens read off sensa.digital/ai-video-production, 17 Oct 2026
        ok = (deck.SITE["accent"] == "#00DAFF" and deck.SITE["accent2"] == "#FF6A2C"
              and "JetBrains Mono" in deck.MONO)
        # a headline accents one phrase, and the copy either side is still escaped
        hl = deck._hl("We give you *control* & more", "#00DAFF")
        ok = ok and '<span style="color:#00DAFF">control</span>' in hl and "&amp;" in hl
        ok = ok and deck._hl("plain <b>", "#00DAFF") == "plain &lt;b&gt;"
        # spec bars clamp a silly percentage rather than drawing off the card
        bars = deck._bars([{"label": "WARDROBE", "pct": 400}], "#00DAFF", "#FF6A2C")
        return ok and "width:100%" in bars and "WARDROBE" in bars
    case("the deck speaks the website's visual language", "sensa.digital styling, 17 Oct",
         _site_style)

    def _hl_everywhere():
        # the accent word reached four OLD builders and missed the new ones on the first pass
        src = inspect.getsource(deck)
        import re as _re
        plain = _re.findall(r"\{_esc\(heading\)\}</h2>", src)
        for fn in (deck._Deck.pricing, deck._Deck.flow, deck._Deck.showcase, deck._Deck.faq):
            if "_hl(heading, self.accent)" not in inspect.getsource(fn):
                return False
        return not plain
    case("every page heading can accent a word", "sensa.digital styling, 17 Oct", _hl_everywhere)

    def _showcase_bars():
        d = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        import os as _os
        p = _os.path.join("/tmp", "_rg_bar.jpg")
        open(p, "wb").write(b"not-a-real-jpeg" * 8)   # only isfile + read are used
        d.showcase("K", "H", "", [{"image": p, "label": "L", "title": "t", "body": "b",
                                   "bars": [{"label": "DETAIL", "pct": 60}]}], "s")
        pg = d.pages[0]
        # the frames carry the page, so the still is never smaller than it was when the spec
        # bars were dropped from it (owner, 17 Oct 2026)
        import re as _re_sc
        m = _re_sc.search(r"width:(\d+)px;height:(\d+)px;object-fit:cover", pg)
        return ("DETAIL" in pg and "width:60%" in pg
                and m and int(m.group(2)) >= 200)
    case("a showcase card can carry the module spec bars", "sensa.digital styling, 17 Oct",
         _showcase_bars)

    def _faq_icon_inline():
        d = deck._Deck(_co("sensa"), "Test", "#2BB3E8", "", "")
        d.faq("K", "H", [{"q": "q", "a": "a", "icon": "clock"}], "", "s")
        pg = d.pages[0]
        # the icon sits on the question's own line; stacked above it overflowed a 720px page
        return "display:flex;gap:12px;align-items:center" in pg and "<svg" in pg
    case("a Q&A icon sits beside its question, not above it", "Heaven Q&A overflow, 17 Oct",
         _faq_icon_inline)

    case("render_spec reports a page that overflowed", "Heaven Q&A overflow, 17 Oct",
         lambda: "has overflowed" in inspect.getsource(deck.render_spec))

    # --- the comparison deck is its own split format (owner, 28 Oct: "don't copy the retainer format")
    def _versus_split():
        from . import versus as _vs
        v = _vs._Versus(_co("sensa"), {"left": {"label": "AI production", "colour": "#00DAFF"},
                                       "right": {"label": "Traditional shoot", "colour": "#FF6A2C"}}, "T")
        v.scorecard("K", "H", [{"label": "Cost", "left": "AED 1", "right": "AED 3", "edge": "left"}])
        v.cost("K", "H", [{"label": "Crew", "left": 0, "right": 300}, {"label": "Gen", "left": 100, "right": 0}])
        v.process("K", "H", [{"title": "a"}], [{"title": "b", "wait": True}])
        v.verdict("K", "H", ["x"], ["y"], {"title": "t", "body": "b"})
        pg = v.pages
        # every page names both sides, in their own colours, so a reader opening anywhere knows which is which
        ok = all("AI production" in p and "Traditional shoot" in p and "#00DAFF" in p and "#FF6A2C" in p for p in pg)
        # the cost bars are drawn from the figures: the dearer side is the longer bar, a zero prints Not needed
        ok = ok and "Not needed" in pg[1] and "width:380px" in pg[1] and "AED 200" in pg[1]
        # a wait on someone else is drawn as one; an unknown page type is refused, never guessed
        ok = ok and "dashed" in pg[2]
        try:
            _vs.render("sensa", {"pages": [{"type": "investment"}]}, out_dir="/tmp")
            return False
        except ValueError:
            return ok
    case("the comparison deck splits every page into its two sides", "D-Marin comparison, 28 Oct",
         _versus_split)

    def _chunky_optin():
        # chunky is per deck: a deck that does not ask for it keeps the 27px headings it was laid out for
        plain = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        plain.faq("K", "H", [{"q": "q", "a": "a"}], "", "s")
        if "font-weight:800" in plain.html():
            return False
        big = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        big.extra_css = deck._CHUNKY_CSS.replace("MONOFAM", deck.MONO)
        big.faq("K", "H", [{"q": "q", "a": "a"}], "", "s")
        h = big.html()
        return ("font-size:44px" in h and "font-weight:800" in h and "MONOFAM" not in h
                and "JetBrains Mono" in h
                and 'spec.get("chunky")' in inspect.getsource(deck.render_spec))
    case("chunky website headings are opted into per deck, never global",
         "Heaven deck v6, 17 Oct", _chunky_optin)

    def _flow_icons_not_dots():
        d = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        d.flow("K", "H", "", [{"label": "01", "title": "t", "body": "b", "icon": "phone"},
                              {"label": "02", "title": "t", "body": "b", "icon": "bulb"}], "", "s")
        pg = d.pages[0]
        # the meaningless corner dot is gone; a real 40px icon sits in its own panel
        return ("width:7px;height:7px" not in pg and "width:72px;height:72px" in pg
                and pg.count('width="40" height="40"') == 2 and "&rarr;" in pg)
    case("a flow step carries a big framed icon, not a coloured dot",
         "Heaven deck v6, 17 Oct", _flow_icons_not_dots)

    def _flow_without_arrows():
        d = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        d.flow("K", "H", "", [{"label": "a", "title": "t", "body": "b"},
                              {"label": "b", "title": "t", "body": "b"}], "", "s", arrows=False)
        return ("&rarr;" not in d.pages[0]
                and 'pg.get("arrows", True)' in inspect.getsource(deck.render_spec))
    case("a row of cards that is not a sequence takes no arrows",
         "Heaven deck v6 page 3, 17 Oct", _flow_without_arrows)

    def _cta_page():
        d = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        d.cta("NEXT", "Let's get your content *up and online*",
              "Four markets, one pipeline.",
              [{"title": "Choose a tier", "body": "b", "icon": "check"},
               {"title": "Send the captures", "body": "b", "icon": "phone"}],
              {"label": "REPLY TO THIS", "line": "hello@sensa.digital", "sub": "s"},
              "n", "Next")
        pg = d.pages[0]
        # the ask is the size of an ask: a 72px headline, not the 27px h2 closing() uses
        return ("font-size:72px" in pg and "up and online</span>" in pg
                and "hello@sensa.digital" in pg and "Step 1" in pg and "Step 2" in pg
                and "<svg" in pg
                and 'elif t == "cta"' in inspect.getsource(deck.render_spec))
    case("the last page asks for the decision at the size of an ask",
         "Heaven deck v6 page 12, 17 Oct", _cta_page)

    def _flow_fills_page():
        d = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        d.flow("K", "H", "", [{"label": "a", "title": "t", "body": "b"}], "", "s")
        # short steps in 300px boxes left a dead band above the footer on both Heaven flow pages.
        # A flex column is NOT the fix: WeasyPrint gives the free space to the heading, not to a
        # flex:1 row, so the page came out worse. The card floor is taller instead.
        import re as _re_ff
        m = _re_ff.search(r"min-height:([0-9]+)px", d.pages[0])
        return (m and int(m.group(1)) >= 340
                and "flex-direction:column" not in d.pages[0])
    case("a flow page reaches the foot of its frame", "Heaven deck v6 p3 and p10, 17 Oct",
         _flow_fills_page)

    def _saas_type_is_readable():
        # owner, 17 Oct 2026: "the writing just is a bit small". The body copy a client reads on
        # the SaaS pages is at least 13.5px; the grey #7A7A84 footnotes may stay small.
        d = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        d.pricing("K", "H", "i", [{"name": "T", "price": "AED 1", "period": "p", "blurb": "b",
                                   "features": ["one"]}], "n", "s")
        d.flow("K", "H", "i", [{"label": "a", "title": "t", "body": "b"}], "n", "s")
        import re as _re_rd
        for pg in d.pages:
            for style in _re_rd.findall(r'style="([^"]*)"', pg):
                if "#7A7A84" in style:
                    continue
                m = _re_rd.search(r"font-size:([0-9.]+)px", style)
                if m and 10.5 < float(m.group(1)) < 13.5:
                    return False
        return True
    case("the body copy on a SaaS page is at least 13.5px",
         "Heaven deck v6, 17 Oct", _saas_type_is_readable)

    def _split_panel_hugs():
        d = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        d.split("K", "H", [{"title": "t", "body": "b"}],
                {"title": "p", "cells": [{"title": "c", "sub": "s"}]}, "n", "s")
        # Stretched to a flex row, the panel printed an empty box under its last cell.
        # WeasyPrint honours neither align-items:flex-start nor a flex auto margin here, so the
        # columns are inline-block. Keep it that way.
        pg = d.pages[0]
        return ("display:inline-block;vertical-align:top" in pg
                and "display:flex;gap:40px" not in pg)
    case("a split panel hugs its content instead of stretching",
         "Heaven deck v6 p2, 17 Oct", _split_panel_hugs)

    def _split_band():
        d = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        d.split("K", "H", [{"title": "t", "body": "b"}], {"title": "p", "cells": []}, "",
                "s", {"label": "CONTENT AS A SERVICE", "title": "A platform, not a *company*",
                      "body": "b", "items": [{"title": "one", "body": "b"},
                                             {"title": "two", "body": "b"}]})
        pg = d.pages[0]
        # a split with no band is exactly what it was
        plain = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        plain.split("K", "H", [{"title": "t", "body": "b"}], {"title": "p", "cells": []}, "", "s")
        return ("CONTENT AS A SERVICE" in pg and "A platform, not a" in pg
                and '<span style="color:#00DAFF">company</span>' in pg
                and "one" in pg and "two" in pg
                and "border-top:1px solid #23232A" not in plain.pages[0])
    case("a split page can carry a full-width band under its columns",
         "Heaven deck p2, 17 Oct", _split_band)

    def _mono_style_is_well_formed():
        # MONO goes into a style="..." ATTRIBUTE: a double quote in the font stack closed the
        # attribute, so every kicker rendered as plain white body text (17 Oct 2026).
        out = deck._mono("Week 1", "#00DAFF")
        return ('"' not in deck.MONO and "'JetBrains Mono'" in out
                and out.count('"') == 2                      # only the attribute's own quotes
                and "color:#00DAFF" in out and "letter-spacing" in out)
    case("a mono label's style attribute survives the font stack",
         "every deck kicker rendered plain, 17 Oct", _mono_style_is_well_formed)

    case("a quotation card carries the deal it was built for", "Heaven SEN-2026-0048, 17 Oct",
         lambda: "update tasks set deal_id=%s where id=%s" in inspect.getsource(engine.deliver_quotation))

    def _caption_keeps_its_casing():
        # .capitalize() lowercases the rest: "AI production" printed "Ai production" on every
        # Heaven sample caption. Same fault as creative._label() on 23 Sep.
        cap = deck.film_caption({"categories": ["ai", "social-cut", "presenter"],
                                 "client": "Jumeirah Golf Estates"})
        return (cap == "AI production, social cut, presenter-led for Jumeirah Golf Estates"
                and deck.film_caption({"categories": ["2d-animation"]}) == "2D animation"
                and deck.film_caption({"categories": ["interviews"]}) == "Interviews")
    case("a film caption keeps the casing of its own labels",
         "Heaven deck p5, 17 Oct", _caption_keeps_its_casing)

    def _cta_icon_reads_on_a_photo():
        d = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        d.cta("K", "H", "s", [{"title": "t", "body": "b", "icon": "check"}], {}, "", "Next")
        # a bare stroked icon vanished over the bright half of the background photograph
        return "background:rgba(10,10,12,.72)" in d.pages[0] and "<svg" in d.pages[0]
    case("a cta step icon stays legible over a background photograph",
         "Heaven deck v6 p12, 17 Oct", _cta_icon_reads_on_a_photo)

    def _icons_are_not_black():
        # stroke="currentColor" is NOT resolved by the PDF renderer: every icon in the Heaven
        # v5 and v6 decks rendered black on black, and the tinted panel behind it hid the fault.
        got = deck.icon("bulb", 40, "#00DAFF")
        if 'stroke="#00DAFF"' not in got or "currentColor" in got or 'width="40"' not in got:
            return False
        if deck.icon("bulb") == "" or "currentColor" not in deck.icon("bulb"):
            return False          # the attribute stays for anything rendering in a browser
        d = deck._Deck(_co("sensa"), "T", "#00DAFF", "", "")
        d.flow("K", "H", "", [{"label": "a", "title": "t", "body": "b", "icon": "bulb"}], "", "s")
        d.faq("K", "H", [{"q": "q", "a": "a", "icon": "clock"}], "", "s")
        d.cta("K", "H", "s", [{"title": "t", "body": "b", "icon": "check"}], {}, "", "N")
        # every page builder that draws an icon names the colour it is drawn in
        return all('stroke="#00DAFF"' in p and 'stroke="currentColor"' not in p for p in d.pages)
    case("a deck icon is drawn in the accent, never left to currentColor",
         "Heaven deck icons invisible, 17 Oct", _icons_are_not_black)

    def _icons():
        return (len(deck.ICONS) >= 16 and deck.icon("bulb").startswith("<svg")
                and deck.icon("nope") == "" and deck.icon("") == ""
                and deck.icon("<svg/>") == "<svg/>"
                and all('stroke="currentColor"' in v for v in deck.ICONS.values()))
    case("the house icon set is named, stroked and drops an unknown name",
         "Sensa deck icons, 17 Oct", _icons)

    def _flow_title_wraps():
        d = deck._Deck(_co("sensa"), "Test", "#2BB3E8", "", "")
        d.flow("K", "H", "", [{"label": "BUILD", "title": "The month in one run",
                               "body": "Every film produced together.", "icon": "layers"}], "", "s")
        pg = d.pages[0]
        # the overlap on Heaven p9 was a two-line title with no line-height. The card floor
        # must also clear the 72px icon panel, so read it rather than pin a number here.
        import re as _re_fl
        m = _re_fl.search(r"min-height:(\d+)px", pg)
        return "line-height:1.3" in pg and "<svg" in pg and m and int(m.group(1)) >= 300
    case("a wrapping step title cannot overlap its body", "Heaven deck p9 overlap, 17 Oct",
         _flow_title_wraps)

    def _faq_fills():
        d = deck._Deck(_co("sensa"), "Test", "#2BB3E8", "", "")
        d.faq("K", "H", [{"q": "q%d" % i, "a": "a"} for i in range(4)], "", "s")   # one column, big
        d.faq("K", "H", [{"q": "q%d" % i, "a": "a"} for i in range(6)], "", "s")   # two columns
        return ("grid-template-columns:1fr;" in d.pages[0] and "font-size:23px" in d.pages[0]
                and "grid-template-columns:1fr 1fr;" in d.pages[1])
    case("a short Q&A fills the page in one column", "Heaven deck black space, 17 Oct", _faq_fills)

    def _lead_play():
        d = deck._Deck(_co("sensa"), "Test", "#2BB3E8", "", "")
        d.lead("K", "T", "c", None, "", "s", play=True)
        d.lead("K", "T", "c", None, "", "s", play=False)
        return "border-left:66px solid #FFFFFF" in d.pages[0] and "66px solid" not in d.pages[1]
    case("a lead page can show a picture that is not a film", "Heaven avatar sheet, 17 Oct",
         _lead_play)

    case("render_spec can reach every SaaS page type", "Heaven retainer deck, 17 Oct",
         lambda: all('elif t == "%s"' % t in inspect.getsource(deck.render_spec)
                     for t in ("pricing", "flow", "showcase", "faq", "photos", "samples")))

    # --- a deck that sells content has to be able to show it (Heaven retainer deck, 17 Oct)
    def _spec_pages():
        src = inspect.getsource(deck.render_spec)
        return 'elif t == "photos"' in src and 'elif t == "samples"' in src
    case("render_spec can lay out a picture grid and a films page", "Heaven retainer deck, 17 Oct",
         _spec_pages)
    case("render_spec still refuses a page type it does not know", "Heaven retainer deck, 17 Oct",
         lambda: 'unknown page type' in inspect.getsource(deck.render_spec))

    # --- client approval deck (9 Nov 2026) -----------------------------------------------
    def _approval_types():
        """The three page types an approval deck needs, wired into render_spec. Without the
        wiring the pages are silently skipped and the deck renders short."""
        src = inspect.getsource(deck)
        want = ["def scene(self", "def approval(self", "def signoff(self",
                'elif t == "scene":', 'elif t == "approval":', 'elif t == "signoff":']
        return all(x in src for x in want)

    case("an approval deck has scene, approval and signoff pages",
         "client approval deck 9 Nov", _approval_types)

    def _approval_two_rows():
        """Five items means a second row, and at full size its captions landed on the footer."""
        src = inspect.getsource(deck._Deck.approval)
        return "two = len(got) > cols" in src and "4: 252" in src

    case("a second row of approval items shrinks to clear the footer",
         "characters page overflowed 9 Nov", _approval_two_rows)

    def _scene_single():
        """A lone frame sits BESIDE its words; stacked above them it left half the page empty."""
        src = inspect.getsource(deck._Deck.scene)
        return "if n == 1:" in src and "744, 419" in src

    case("a one-shot scene page puts the frame beside the words",
         "empty single-shot pages 9 Nov", _scene_single)

    def _signoff_printable():
        """A page someone signs is printed, and you cannot write on black (owner, 9 Nov 2026).
        Light is the DEFAULT, so an approval deck is signable without anyone remembering to
        ask for it."""
        import inspect as _i
        src = _i.getsource(deck._Deck.signoff)
        sig = _i.signature(deck._Deck.signoff)
        return (sig.parameters["light"].default is True
                and "background:#FFFFFF;" in src
                and "self.co.get(\"name\")" in src)

    case("the sign-off page prints black on white", "cannot sign on black 9 Nov",
         _signoff_printable)

    # --- approval decks built from a Drive folder (9 Nov 2026) ---------------------------
    def _approval_labels():
        """The label is the filename, and the labels arrive exactly as a person types them:
        brackets or none, one space or three, and at least one unclosed bracket in the first
        real folder. Every one of these is a file Gino actually sent."""
        from . import approval as ap
        want = [("Daughter (Character).png", "character", "Daughter"),
                ("DIO Aerial 2 (Location.png", "location", "DIO Aerial 2"),
                ("DSO HQ  Location.png", "location", "DSO HQ"),
                ("Blueprint Effect (Prop).png", "prop", "Blueprint Effect"),
                ("Daughter (Wardrobe).png", "wardrobe", "Daughter"),
                ("Guidance.docx", None, "Guidance")]
        return all(ap.parse_label(f) == (k, n) for f, k, n in want)

    case("every approval plate label Gino sends is parsed",
         "approval deck folder 9 Nov", _approval_labels)

    def _approval_scene_numbers():
        from . import approval as ap
        return (ap.scene_of("Scene 1 - 1.png") == (1, 1)
                and ap.scene_of("Scene 9 -1.png") == (9, 1)
                and ap.scene_of("Scene 10.png") == (10, 0)
                and ap.scene_of("Daughter (Character).png") is None)

    case("a storyboard frame is filed by its scene number",
         "approval deck folder 9 Nov", _approval_scene_numbers)

    def _approval_codes_stable():
        """The code is pinned to the NAME, so replacing an image keeps CH-01 meaning the same
        person, and a code belonging to a removed item is never reissued: the client may already
        have written it down."""
        from . import approval as ap
        k = "approval:__regress__"
        db.setting_set(k + ":codes", {})
        a = ap.assign_codes(k, [{"kind": "character", "name": "Daughter"},
                                {"kind": "character", "name": "Father"}])
        first = {i["name"]: i["code"] for i in a}
        # the daughter's plate is replaced and the father's is withdrawn; a new face arrives
        b = ap.assign_codes(k, [{"kind": "character", "name": "Daughter"},
                                {"kind": "character", "name": "Host"}])
        second = {i["name"]: i["code"] for i in b}
        db.execute("delete from settings where key = any(%s)",
                   ([k + ":codes"],))
        return (first["Daughter"] == "CH-01" and first["Father"] == "CH-02"
                and second["Daughter"] == "CH-01" and second["Host"] == "CH-03")

    case("an approval code stays pinned to its item when the plate is replaced",
         "approval deck rebuild 9 Nov", _approval_codes_stable)

    def _approval_film_frames():
        """Shama's Approval Asset folder (9 Nov 2026): one subfolder per film, frames named
        "NN - caption", hand-copied as "Copy of ..." and one "....jpg.png". The frame number is
        the code (MJ-07), films sharing an initial still get distinct prefixes, and a picture with
        no number (Sadaf Model 1) is an extra, not frame 1. These are the real filenames."""
        from . import approval as ap
        ok = (ap.frame_of("Copy of 16 - Today on the bow of a modern yacht.jpg.png")
              == (16, "Today on the bow of a modern yacht")
              and ap.frame_of("01 - Open on the weave.jpg") == (1, "Open on the weave")
              and ap.frame_of("Sadaf Model 1.png") is None
              and ap.frame_of("Scene 4 - 2.png") is None)
        taken = set()
        pres = []
        for n in ("Majlis", "Sadaf", "Saqarah"):
            pres.append(ap.film_prefix(n, taken))
            taken.add(pres[-1])
        k = "approval:__regress_films__"
        db.setting_set(k + ":films", {})
        f = ap.film_codes(k, [{"name": "Sadaf", "frames": [{"n": 9}],
                               "extras": [{"name": "Sadaf Model 1"}]}])
        db.execute("delete from settings where key = any(%s)", ([k + ":films"],))
        return (ok and pres == ["MJ", "SD", "SQ"]
                and f[0]["frames"][0]["code"] == "SD-09" and f[0]["extras"][0]["code"] == "SD-M1")

    case("an approval folder of numbered film frames is coded by film and frame number",
         "Shama Approval Asset folder 9 Nov", _approval_film_frames)

    def _approval_deck_size():
        """4K PNG masters in the folder made a 93 MB deck the library refused. Every picture
        pulled is embedded from a copy capped at DECK_PX, the original left alone."""
        import inspect as _i, tempfile
        from PIL import Image
        from . import approval as ap
        src = _i.getsource(ap.sync)
        d = tempfile.mkdtemp()
        p = os.path.join(d, "01 - big.png")
        Image.new("RGB", (5504, 3072), (40, 30, 20)).save(p)
        out = ap._deck_copy(p, fresh=True)
        w = Image.open(out).width
        return ("_deck_copy(dest" in src and out.endswith(".deck.jpg") and w == ap.DECK_PX
                and os.path.exists(p))

    case("an approval deck embeds pictures at deck size, never the 4K master",
         "93 MB Shama approval deck 9 Nov", _approval_deck_size)

    def _approval_grounded():
        """Captions come from Gino's guidance document and the storyboard from the script.
        Neither writer may invent, and an item the guidance misses gets no caption."""
        import inspect as _i
        from . import approval as ap
        cap = _i.getsource(ap.captions)
        sc = _i.getsource(ap.scene_pages)
        return ("Use ONLY the guidance document" in cap
                and "rather than writing something plausible" in cap
                and "Use ONLY the script" in sc
                and "fast=True" in cap)

    case("approval copy is grounded in what the team supplied",
         "no invented facts", _approval_grounded)

    # --- a step that sends something attaches it (card 1716, 9 Nov 2026) ----------------
    def _label_is_a_claim():
        """The real draft. "Option 1: image attached" three times, no "please find" anywhere, nothing on the
        card: the guard passed it and the card showed no problem, so Approve would have sent it."""
        from . import engine
        bad = ("Option 1: image attached\nOption 2: image attached\nOption 3: image attached",
               "The deck is attached.", "Three options attached.", "Photos attached below.")
        ok = ("Thank you for the quotation attached to your email.",
              "I have read the attached brief.",
              "We will send the three options across tomorrow.")
        return (all(engine._attachment_claim(d, {}) for d in bad)
                and not any(engine._attachment_claim(d, {}) for d in ok)
                # ... and it is silent the moment the email really carries the file
                and not engine._attachment_claim(bad[0], {"attach_docs": [{"id": 1, "filename": "deck.pdf"}]}))

    case("a label claiming an attachment is a claim", "card 1716 9 Nov", _label_is_a_claim)

    def _step_wants_a_file():
        """Which steps are an instruction to send something we hold. The first is the real step #262."""
        from . import nextsteps as ns
        yes = ["Email Farheen 3 image options for the Sadaf lady with her wardrobe updated to a modern "
               "traditional style",
               "Send the revised storyboard to Alex", "Share the quotation with Salman",
               "Issue the pro forma invoice"]
        no = ["Call Farheen to agree the shoot dates", "Rework the Majlis frames: traditional-materials hero shot",
              "Chase them for the signed quotation"]
        return all(ns._SENDS_FILE.search(s) for s in yes) and not any(ns._SENDS_FILE.search(s) for s in no)

    case("a next step that says send them something is recognised", "card 1716 9 Nov", _step_wants_a_file)

    def _nothing_attached_says_so():
        """With no file filed on the deal the brief must FORBID the claim, not leave the writer to guess:
        the step's own words ("email 3 image options") read as an instruction to say "attached"."""
        import inspect as _i
        from . import nextsteps as ns
        src = _i.getsource(ns._draft_email)
        return ("NOTHING IS ATTACHED TO THIS EMAIL" in src and "THIS EMAIL CARRIES" in src
                and "_step_attachments" in src)

    case("a send-them-something step either carries the file or forbids the claim",
         "card 1716 9 Nov", _nothing_attached_says_so)

    def _step_files_are_the_deals_own():
        """The model never chooses the file. Code takes what was filed on THIS deal after the step was set,
        skips the internal meeting record, and never re-sends what the deal has already sent."""
        import inspect as _i
        from . import nextsteps as ns
        src = _i.getsource(ns._step_attachments)
        return ("deal_id=%s" in src and "superseded_by is null" in src and "created_at >= %s" in src
                and "PRIVATE_KINDS" in src and "status='done'" in src and "card_ref" in src)

    case("the files on a reminder email are the deal's own, by code", "card 1716 9 Nov",
         _step_files_are_the_deals_own)

    # --- the approval deck is a Talk tool, and reads the team's folder (12 Nov 2026) ------
    def _approval_is_a_tool():
        """Gino asked Cortex for an approval deck three times on 11 Nov and got three
        STORYBOARDS (docs 1606, 1608, 1609): approval.py existed but nothing exposed it, so the
        model reached for the nearest tool it could see. A capability nobody can call is not one."""
        from . import api, approval, capabilities

        def approval_in_manifest():
            return "create_approval_deck" in capabilities.manifest()

        names = [t["name"] for t in api.SKILL_TOOLS]
        tool = next((t for t in api.SKILL_TOOLS if t["name"] == "create_approval_deck"), None)
        return bool(tool and "create_storyboard" in names
                    and set(tool["input_schema"]["required"]) == {"company", "deal_id", "production"}
                    and "never create_storyboard" in tool["description"]
                    and hasattr(approval, "start") and hasattr(approval, "revise")
                    and approval_in_manifest())

    case("the approval deck is a tool Talk can actually call", "Gino 11 Nov, three storyboards",
         _approval_is_a_tool)

    def _folder_roles():
        """The two shapes the team actually uses. DSO: APPROVAL ASSET (singular) holding SCENES
        and ASSETS. Shama: a folder per film. Neither was readable, and renaming a person's
        folder to suit the code is the wrong way round."""
        from . import approval as ap
        return (ap._role("SCENES") == "scenes" and ap._role("STORYBOARD") == "scenes"
                and ap._role("ASSETS") == "assets" and ap._role("Approval Assets") == "assets"
                and ap._role("Majlis") == "" and ap._role("Sadaf") == "")

    case("a working subfolder is told apart from a film folder", "DSO + Shama folders 12 Nov",
         _folder_roles)

    def _dso_files_parse():
        """Every file name is one Gino really sent, copied off the live Drive folder on 12 Nov:
        the unclosed bracket, the double space, the missing space before a shot number."""
        from . import approval as ap
        plates = [("Daughter (Character).png", "character", "Daughter"),
                  ("DIO Aerial 2 (Location.png", "location", "DIO Aerial 2"),
                  ("DSO Street  Location.png", "location", "DSO Street"),
                  ("Robodog (Prop).png", "prop", "Robodog"),
                  ("Lab Researcher (Character).png", "character", "Lab Researcher")]
        frames = [("Scene 1 - 1.jpeg", (1, 1)), ("Scene 6 -1.png", (6, 1)),
                  ("Scene 10.png", (10, 0)), ("Scene 13 - 2.png", (13, 2))]
        return (all(ap.parse_label(f) == (k, n) for f, k, n in plates)
                and all(ap.scene_of(f) == s for f, s in frames)
                # the VO script in the same folder is the script, not a plate and not guidance
                and ap.parse_label("DSO_VO_by_Scene-v2.pdf")[0] is None)

    case("every file in the DSO approval folder is read correctly", "DSO folder 12 Nov",
         _dso_files_parse)

    def _rebuild_not_rewrite():
        """A reply on the card rebuilds from the folder; it never rewrites copy, because the words
        belong to the guidance document and the script. A note that asks for something else is
        answered rather than silently treated as a rebuild."""
        from . import approval as ap
        yes = ["rebuild", "I have replaced the daughter plate, rebuild please",
               "rewrite the captions", "new images are in the folder"]
        no = ["make the intro punchier", "send this to Alex"]
        return (all(ap._REBUILD.search(t) or ap._RECAPTION.search(t) for t in yes)
                and not any(ap._REBUILD.search(t) or ap._RECAPTION.search(t) for t in no)
                and ap._RECAPTION.search("rewrite the captions") is not None)

    case("a reply on an approval deck card rebuilds it, and never rewrites the client's words",
         "approval deck revise 12 Nov", _rebuild_not_rewrite)

    def _deck_must_fit():
        """The first DSO build came out at 15.9 MB against the library's 15 MB cap and the whole
        run was thrown away at the last step. A deck that cannot be filed cannot be sent either,
        so the build re-encodes its own pictures until it fits, and a page is only 1280 px wide."""
        import inspect as _i
        from . import approval as ap, documents
        src = _i.getsource(ap.build)
        return (ap.DECK_PX <= 1280 and hasattr(ap, "shrink")
                and "documents.MAX_BYTES" in src and "shrink(out, px)" in src
                and documents.MAX_BYTES >= 15_000_000)

    case("an approval deck is re-encoded until it fits, never refused at the last step",
         "DSO build 12 Nov, 15.9 MB", _deck_must_fit)

    def _script_is_the_script():
        """`DSO_VO_by_Scene-v2.pdf` failed \bvo\b outright, because an underscore IS a word
        character. The voice-over script was filed as the guidance document, so all 18 DSO scene
        pages printed with no title, no action and no voice over, and the plate captions were
        written from the wrong file. Real names from the folder, both ways round."""
        import re as _re
        from . import approval as ap

        def kind(n):
            return ("script" if ap._SCRIPT_NAME.search(_re.sub(r"[^a-z0-9]+", " ", n.lower()))
                    else "guidance")
        return (kind("DSO_VO_by_Scene-v2.pdf") == "script"
                and kind("DSO 60 second script draft 4 - 2026-11-03.pdf") == "script"
                and kind("Qabilah-VoiceOver.docx") == "script"
                and kind("Guidance.docx") == "guidance"
                and kind("Approval notes.docx") == "guidance")

    case("the voice-over script is read as the script, not as the guidance document",
         "DSO scene pages blank 12 Nov", _script_is_the_script)

    def _captions_name_their_source():
        """A caption is always from a document the TEAM wrote, and the card says which one. With no
        guidance document the script stands in, rather than the items going out bare or Cortex
        filling the gap itself."""
        import inspect as _i
        from . import approval as ap
        src = _i.getsource(ap.build)
        return ('synced["guidance"] or synced["script"]' in src and "caption_source" in src
                and "voice-over script, because the folder holds no guidance document" in src
                and "Use ONLY the guidance document" in _i.getsource(ap.captions))

    case("an approval caption names the document it came from", "DSO captions 12 Nov",
         _captions_name_their_source)

    def _notice_is_not_the_conversation():
        """Gino had replied on Google's own "Alex Wilfred Noronha shared the folder ... with you",
        so by every rule it was a thread we had written on and adoption chose it: the District IO
        approval deck (card 1752) was about to go to DSO under that subject. Real subjects, both
        ways round: a sharing notice is the same class as the calendar invites already excluded,
        and a conversation that merely says "shared" is untouched."""
        from . import engine
        notice = ['Alex Wilfred Noronha shared the folder "DSO X SENSA VIDEO" with you',
                  'Re: Alex Wilfred Noronha shared the folder "DSO X SENSA VIDEO" with you',
                  'Rawdha shared "District IO brief" with you',
                  "Klim Popov has invited you to edit the file",
                  "Invitation: Qabilah review @ Fri Nov 14",
                  'Notes: "Call with Mai" Sep 1, 2026']
        real = ["RE: Brand Video: Dubai Silicon Oasis and District io",
                "District IO: final approval deck",
                "Shared services update for the district",
                "Re: D-Marin - revised quotation SEN-2026-0062"]
        return (all(engine._notice_subject(x) for x in notice)
                and not any(engine._notice_subject(x) for x in real))

    case("a Drive sharing notice is never the thread we answer on", "card 1752 12 Nov",
         _notice_is_not_the_conversation)

    def _sent_card_is_a_record():
        """Adoption PERSISTS what it picks, so re-running it on a card that has already gone
        rewrites the thread and the subject the client actually received. On 12 Nov card 1752 was
        approved and sent while the thread fix was being deployed; running adoption again left the
        card's record disagreeing with its own send and with the mailbox. apply_correction has
        refused a sent card since September, this path had no guard at all."""
        import inspect as _i
        from . import engine
        src = _i.getsource(engine._adopt_existing_thread)
        return ("already_sent(thread_kept)" in src
                and engine._SENT_STATES == ("done", "sending", "sent")
                # and the guard sits BEFORE the mailbox is read or anything is written
                and src.index("_SENT_STATES") < src.index("gmail.list_recent")
                and src.index("_SENT_STATES") < src.index("update tasks set request"))

    case("a card that has already sent is never re-threaded", "card 1752 12 Nov",
         _sent_card_is_a_record)

    def _their_numbering_is_the_order():
        """Gino numbered the HBMSU nurse characters 1 to 6 with the nurse first, and the deck put
        "6 - Collegue (Senior)" on the cover: the number was part of the NAME and the order was
        whatever Drive listed first. Real file names from his folder."""
        from . import approval as ap
        want = [("1 - Nurse ( Hospital) (Character).png", "character", "Nurse ( Hospital)", 1),
                ("2 -  Nurse ( Home) (Character).png", "character", "Nurse ( Home)", 2),
                ("6 - Collegue (Senior) (Character).png", "character", "Collegue (Senior)", 6),
                ("Ward (Location).png", "location", "Ward", None),
                ("Daughter (Character).png", "character", "Daughter", None)]
        return all(ap.parse_label(f) == (k, n) and ap.order_of(f) == o for f, k, n, o in want)

    case("the number the team puts on a file is their running order, not its name",
         "HBMSU cover 13 Nov", _their_numbering_is_the_order)

    def _renumbering_keeps_the_code():
        """Renaming "Ward" to "8 - Ward" minted a SECOND code and stranded the first: HBMSU Nurse
        carries four orphaned LOC codes from exactly that. The registry slot now ignores the order
        number, the spacing, the case and the punctuation, so a renumber is the same item."""
        from . import approval as ap
        same = ap._slot("location", "Ward")
        return (same == ap._slot("location", "8 - Ward") == ap._slot("location", "ward ")
                == ap._slot("location", "08. Ward")
                and ap._slot("location", "Ward") != ap._slot("location", "Staff room")
                and ap._slot("character", "Ward") != ap._slot("location", "Ward"))

    case("renumbering a file never mints a second code", "HBMSU orphan LOC codes 13 Nov",
         _renumbering_keeps_the_code)

    def _a_code_is_never_reissued():
        """Collapsing the duplicates must not free a number for someone else: a code the client may
        already have written on can never come back meaning a different thing."""
        from . import approval as ap, db
        k = "approval:__regress_cover__"
        db.setting_set(k + ":codes", {"location/ward": "LOC-01", "location/8 - ward": "LOC-03",
                                      "location/home": "LOC-02"})
        out = ap.assign_codes(k, [{"kind": "location", "name": "8 - Ward", "order": 8},
                                  {"kind": "location", "name": "Hospital Entrance", "order": 10}])
        by = {i["name"]: i["code"] for i in out}
        db.execute("delete from settings where key = any(%s)", ([k + ":codes"],))
        return by["8 - Ward"] == "LOC-01" and by["Hospital Entrance"] == "LOC-04"

    case("a collapsed duplicate never frees its code for someone else",
         "HBMSU orphan LOC codes 13 Nov", _a_code_is_never_reissued)

    def _the_cover_is_theirs():
        """Three ways to say it, in the order they beat each other, and a code that is not in the
        deck is SAID, never silently ignored."""
        from . import approval as ap
        items = [{"kind": "character", "name": "Nurse ( Hospital)", "code": "CH-01",
                  "image": "/n.jpg", "order": 1},
                 {"kind": "character", "name": "Collegue (Senior)", "code": "CH-06",
                  "image": "/c.jpg", "order": 6}]
        named = ap.cover_image({"items": items}, "CH-06")[0]
        by_name = ap.cover_image({"items": items}, "collegue")[0]
        plate = ap.cover_image({"items": items, "cover": "/p.jpg"})[0]
        first = ap.cover_image({"items": items})[0]
        missing = ap.cover_image({"items": items}, "CH-99")
        return (named == "/c.jpg" and by_name == "/c.jpg" and plate == "/p.jpg"
                and first == "/n.jpg" and missing[0] == "" and "not an item" in missing[1]
                and ap.cover_from_words("make the cover CH-02") == "CH-02"
                and ap.cover_from_words("cover: the nurse") == "nurse"
                and ap.cover_from_words("rebuild please") == "")

    case("the cover is the team's to choose, three ways", "HBMSU cover 13 Nov", _the_cover_is_theirs)

    def _no_control_characters_in_source():
        """A patch script that writes a regex through a shell heredoc turns the two characters of a
        word boundary into ONE control character, and the pattern then matches nothing while looking
        perfect in a terminal. It has happened twice: the reminder date-phrase regex ("31 August"
        never parsed) and, on 13 Nov, four regexes in approval.py at once, including the one that
        reads "cover CH-02" off a card. Invisible to the eye, cheap for code, so code checks it.
        The characters are built with chr() so this case cannot be corrupted the same way."""
        import glob
        import os as _os
        ctrl = {chr(n) for n in (0, 7, 8, 11, 12, 27)}
        bad = []
        for f in glob.glob(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "*.py")):
            txt = io.open(f, encoding="utf-8").read()
            hit = ctrl & set(txt)
            if hit:
                bad.append("%s: %s" % (_os.path.basename(f), sorted(ord(c) for c in hit)))
        if bad:
            raise AssertionError("control characters in source: " + "; ".join(bad))
        return True

    case("no runtime source file carries a control character", "backspace regexes 13 Nov",
         _no_control_characters_in_source)

    def _codes_run_down_the_page():
        """HBMSU Nurse printed CH-05 Nurse (Hospital), CH-04 Nurse (Home) ... CH-01 Collegue
        (Senior): the team's order on the page, the codes running backwards down it, because codes
        were issued in Drive's listing order and only sorted afterwards. A client reading a deck
        whose codes run backwards does not trust the codes. His six real characters, shuffled the
        way Drive served them."""
        from . import approval as ap, db
        k = "approval:__regress_order__"
        db.setting_set(k + ":codes", {})
        served = [("Collegue (Senior)", 6), ("Nurse ( Home)", 2), ("Patient (Out)", 4),
                  ("Nurse ( Hospital)", 1), ("Collegue Nurse", 5), ("Patient (Hospital)", 3)]
        out = ap.assign_codes(k, [{"kind": "character", "name": n, "order": o}
                                  for n, o in served])
        db.execute("delete from settings where key = any(%s)", ([k + ":codes"],))
        return ([(i["code"], i["order"]) for i in out]
                == [("CH-01", 1), ("CH-02", 2), ("CH-03", 3),
                    ("CH-04", 4), ("CH-05", 5), ("CH-06", 6)])

    case("a code is issued in the order the item prints", "HBMSU codes backwards 13 Nov",
         _codes_run_down_the_page)

    def _media_opens_on_newest():
        """The media page's default sort is the `selected` option in its own HTML, and the page reads
        #sort's value at render, so that attribute IS the default. It moved from Highest rated to
        Newest on 1 Dec 2026; a stray `selected` on a second option would silently take it back."""
        import os as _os
        import re as _re
        p = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(
            _os.path.abspath(__file__)))), "web", "media", "index.html")
        html = io.open(p, encoding="utf-8").read()
        block = _re.search(r'<select id="sort".*?</select>', html, _re.S)
        if not block:
            raise AssertionError("no sort menu on the media page")
        picked = _re.findall(r'<option value="([a-z]+)"[^>]*\bselected\b', block.group(0))
        reads = "getElementById('sort').value" in html.replace('"', "'")
        return picked == ["newest"] and reads

    case("the media page opens on newest", "owner 1 Dec 2026", _media_opens_on_newest)

    # --- every health check query runs
    def _invariants():
        from . import invariants
        for c in invariants.CHECKS:
            db.query(c["sql"])
        return True
    # --- fitness: a warm-up waits for the 4x4 after it to settle (19 Oct 2026)
    _fit = __import__("cortex.fitness", fromlist=["x"])
    case("a watch warm-up is held while the session after it is still running", "fitness warm-up 19 Oct",
         lambda: "hold.add(" in inspect.getsource(_fit.reconcile_watch)
         and "running" in inspect.getsource(_fit.reconcile_watch))
    case("a custom watch exercise titled incline walk is filed on the Incline Walk preset", "incline walk 28 Oct",
         lambda: _fit._titled_preset("Incline Treadmil Walking") == "id_jge_incline_walk"
         and _fit._titled_preset("") is None and '"titled"' in inspect.getsource(_fit.reconcile_watch))
    case("the lift and cardio forms roll to today when the app comes back", "lifts filed under yesterday 28 Oct",
         lambda: (lambda h: "rollFormDates();syncNow(false)" in h and "getTimezoneOffset()*60000" in h
                  and "liftDateIn').value=new Date().toISOString()" not in h)(
             open(_web + "/fitness/index.html", encoding="utf-8").read()))
    def _hr_4x4():
        """A synthetic 4x4: 3 min warm at 120, then four 4-min efforts at 165 with 3-min recoveries at 125."""
        pts, t = [], 0
        for bpm, secs in [(120, 180)] + [(165, 240), (125, 180)] * 4:
            for _ in range(secs // 5):
                pts.append([t, bpm]); t += 5
        a = _fit._hr_analyse(pts)
        return (len(a["efforts"]) == 4 and all(e["seconds"] == 240 and e["peak"] == 165 and e["z5Seconds"] == 240
                                               for e in a["efforts"]) and a["zones"]["5"] == 16.0
                and all(e["kind"] == "interval" for e in a["efforts"])
                and _fit._hr_analyse([[t * 5, 150 if t < 14 else 110] for t in range(40)])["efforts"][0]["kind"] == "burst")
    case("a heart-rate trace splits a 4x4 into its four intervals with zone minutes", "HR trace 29 Oct", _hr_4x4)
    case("the heart-rate view compares a session with the previous one on its preset", "HR full view 3 Nov",
         lambda: 'out["prev"]' in inspect.getsource(_fit.hr_trace) and "c.day < %s" in inspect.getsource(_fit.hr_trace)
                 and "openHrView(" in open(_web + "/fitness/index.html", encoding="utf-8").read())
    case("the Bridge's heart-rate trace is checked and a sync without one keeps what is held", "HR trace 29 Oct",
         lambda: (_fit._hr_series([[0, 120], [5, "x"], [10, 400], [15, 150.4]]) == "[[0, 120], [15, 150]]"
                  and _fit._hr_series(None) is None
                  and "coalesce(excluded.hr, fitness.health_sessions.hr)" in inspect.getsource(_fit.ingest_health)))
    def _mobility():
        from . import fitness_mobility as fm
        pike = next(p for p in fm.DEFAULT_PILLARS if p["id"] == "pike")
        return (len(fm.DEFAULT_PILLARS) == 8
                and [t["name"] for t in pike["tests"]] == ["Standing Forward Fold", "Elbow/Head To Toe",
                    "Standing Leg Lift", "Sciatic Nerve Level", "Hip Internal Rotation Length Test"]
                and not fm.MEDIA_DIR.startswith("/opt/cortex-knowledge")   # never multiplied by the nightly tar
                and fm.CHUNK_MAX < 100_000_000                              # under Cloudflare's request cap
                and "mobility.js?v=" in open(_web + "/fitness/index.html", encoding="utf-8").read())
    case("the mission strip shows body fat now as a big number of its own, not small print", "body fat bigger 8 Nov",
         lambda: 'class="fd-fatnow" style="font-size:19px' in open(_web + "/fitness/food.js", encoding="utf-8").read())
    def _mob_overview():
        from . import fitness_mobility as fm
        pike = next(p for p in fm.DEFAULT_PILLARS if p["id"] == "pike")
        t = {x["id"]: x for x in pike["tests"]}
        js = open(_web + "/fitness/mobility.js", encoding="utf-8").read()
        return ([p["id"] for p in fm.DEFAULT_PILLARS][:3] == ["shoulder_flexion", "shoulder_extension", "pike"]
                and t["fold"]["measures"][1]["angle"]["mode"] == "flex" and t["leg_lift"]["measures"][0]["angle"]["mode"] == "inside"
                and t["hip_ir"]["measures"][0]["angle"]["mode"] == "vertical"
                and pike["gap"]["active"]["test"] == "leg_lift" and pike["gap"]["passive"]["test"] == "fold"
                and fm._E2T[0] == "Elbow can't reach shakka"
                and "function cellState(" in js and "function todos(" in js and "function gapFor(" in js
                and "sp.mode==='flex'?180-a:a" in js and "provisional" in js and "x.side==='both'" in js)
    case("mobility shows what is done per test and side, the next to-dos, the active vs passive gap, and measures each "
         "test's angle its own way", "mobility overview 9 Nov", _mob_overview)
    def _mob_auto():
        # 9 Nov 2026: a standing leg read as ~170 deg "hip flexion" because the leg lift used flex (180 minus the angle
        # between the legs). The angle between the legs IS the hip flexion of the lifted leg: 0 standing, ~90 at hip height.
        from . import fitness_mobility as fm
        import math
        pike = next(p for p in fm.DEFAULT_PILLARS if p["id"] == "pike")
        t = {x["id"]: x for x in pike["tests"]}
        ll = t["leg_lift"]["measures"][0]["angle"]
        def inside(a, b, c):
            v1, v2 = (a[0]-b[0], a[1]-b[1]), (c[0]-b[0], c[1]-b[1])
            return math.degrees(math.acos((v1[0]*v2[0]+v1[1]*v2[1]) / (math.hypot(*v1)*math.hypot(*v2))))
        standing, lifted = inside((0, 100), (0, 0), (2, 100)), inside((0, 100), (0, 0), (100, 0))
        js = open(_web + "/fitness/mobility.js", encoding="utf-8").read()
        return (ll["mode"] == "inside" and standing < 5 and 85 < lifted < 95
                and ll["pose"]["joints"] == ["low:ankle", "mid:hip", "high:ankle"]
                and t["fold"]["measures"][1]["angle"]["pose"]["side"] == "visible"
                and t["hip_ir"]["measures"][0]["angle"]["pose"]["side"] == "each"
                and "lm.detect(_cv)" in js and "runningMode:'IMAGE'" in js and "function bestOf(" in js and "auto-detected" in js
                and "tasks-vision@'+MP_VER" in js and "MP_VER='0.10.14'" in js)
    case("a meal photo gets 90 seconds before the app gives up (one took 27 s and was cut off at the 25 s default)",
         "meal photo timeout 13 Nov",
         lambda: ("timeoutMs:90000" in open(_web + "/fitness/food.js", encoding="utf-8").read()
                  and "ms=o.timeoutMs||25000" in open(_web + "/fitness/index.html", encoding="utf-8").read()))
    def _mob_form():
        # 9 Nov 2026: the scales are the program builder form's own steps, and every measured still has a clean twin
        from . import fitness_mobility as fm
        pike = next(p for p in fm.DEFAULT_PILLARS if p["id"] == "pike")
        t = {x["id"]: x for x in pike["tests"]}
        js = open(_web + "/fitness/mobility.js", encoding="utf-8").read()
        e2t = t["elbow_head"]["measures"]
        return (t["fold"]["measures"][0]["options"][7] == "Knuckles to floor" and len(fm._TOUCH) == 10
                and len(e2t) == 1 and e2t[0]["options"][-1] == "Chin to toe" and len(fm._E2T) == 21
                and fm._E2T[9] == "Elbow to toe" and "Head to bent thumbs up" in fm._E2T
                and "CLEAN_NOTE" in js and "Clean frame" in js)
    def _mob_library():
        # 14 Nov 2026: pancake + shoulder tests and the drill library are data from the course notes; lessons play
        # inside the app through a signed link, and a bad lesson id can never reach the filesystem
        import json as _j
        from . import fitness_course as fc, fitness_mobility as fm
        P = {p["id"]: p for p in fm.DEFAULT_PILLARS}
        lib = _j.load(open(fm.DRILLS_FILE, encoding="utf-8"))
        ids = [d["id"] for d in lib["drills"]]
        tree = lib["rules"]["pancake_phase1"]
        used = [a["drill_id"] for a in tree["always"]] + [a["drill_id"] for b in tree["branches"] for a in b["add"]]
        bad = 0
        for s in ("../etc/passwd", "32-pike/../x", "", "x" * 200):
            try:
                fc._slug(s)
            except ValueError:
                bad += 1
        js = open(_web + "/fitness/mobility.js", encoding="utf-8").read()
        return (len(P["pancake"]["tests"]) >= 6 and len(P["shoulder_flexion"]["tests"]) >= 12
                and P["pike"]["lesson_slug"] == "32-pike_assessment" and len(ids) == len(set(ids)) >= 40
                and all(u in ids for u in used) and bad == 4 and fc._slug("67-pancake-drill_standing-pancake-hang-cr")
                and all(fc._SLUG.fullmatch(d["lesson_slug"]) for d in lib["drills"] if d.get("lesson_slug"))
                and not any(t["id"] in ("time_budget", "healthcare_approval") for t in P["shoulder_flexion"]["tests"])
                and "mobLessonN" in js and "drillBlock" in js and "video_url" in js)
    def _mob_program():
        # 14 Nov 2026: Smith's pancake tree answered from the results by code; doses only from notes or his design
        # rules; the progression ladder: deeper -> same dose, not deeper -> more time, then sets, then stalled;
        # strength drills progress by load
        import json as _j
        from . import fitness_mobility as fm, fitness_program as fp
        lib = _j.load(open(fm.DRILLS_FILE, encoding="utf-8"))
        res = {"tailors_pose": {"both": {"calves_floor": "No"}}, "pancake_natural": {"both": {"angle": 100}},
               "pancake_narrow": {"both": {"angle": 110}}, "pancake_lift": {"both": {"angle": 80}}}
        a, missing = fp.pancake_answers(res, {"pancake_sport": "no"})
        items, _ = fp._pancake_items(lib, a)
        got = {i["code"]: i["drill_id"] for i in items}
        a2, miss2 = fp.pancake_answers({}, {})
        hold = {"dose": {"sets": "2", "hold_s": "60"}}
        steps = [fp.target(hold, [{"deeper": "no"}] * k)["hold_s"] for k in range(1, 5)]
        deeper = fp.target(hold, [{"deeper": "no"}, {"deeper": "yes", "marker": "3 blocks"}])
        stren = {"method": "strength", "dose": {"sets": "3", "reps": "5-8"}}
        up = fp.target(stren, [{"sets": [{"reps": 8, "kg": 2}, {"reps": 8, "kg": 2}]}])
        rolling = fp.dose(next(d for d in lib["drills"] if d["id"] == "rolling_feet"))
        return (a == {"q1_calves_floor": "no", "q2_pancake_type": "more_than_90", "q3_lift_gap": "yes",
                      "pancake_sport": "no", "q4_sport": "no"} and not missing
                and got.get("B1") == "tailors_pose" and got.get("C1") == "straddle_jefferson_curl"
                and got.get("D1") == "pancake_lifts" and len(miss2) == 3
                and steps == [75, 90, 105, 120] and deeper["hold_s"] == 60 and "3 blocks" in deeper["text"]
                and up["step"] == "load" and not rolling.get("hold_s") and not rolling.get("reps"))
    case("a pancake program is Smith's phase 1 tree answered from the results by code, and each drill's next target "
         "follows his ladder: deeper keeps the dose, no new depth adds time, strength adds weight", "mobility programs 14 Nov",
         _mob_program)
    def _mob_all():
        # 14 Nov 2026 (owner: "the whole app fully ready"): every pillar's rules are data the engine evaluates; every
        # drill gets a warm-up ladder (lesson 06); the handstand programs and milestones are data and every reference
        # in them resolves
        import json as _j
        from . import fitness_mobility as fm, fitness_program as fp, fitness_calisthenics as fc
        lib = _j.load(open(fm.DRILLS_FILE, encoding="utf-8"))
        ids = {d["id"] for d in lib["drills"]}
        ok_rules = True
        for pid, rs in lib["rules"].items():
            if not fp.ruleset(lib, pid):
                continue
            mids = {m["id"] for m in rs["metrics"]} | set(rs.get("questions") or [])
            used = [a["drill_id"] for a in rs.get("always", [])] + [a["drill_id"] for r in rs.get("rules", [])
                                                                   for a in r.get("add", [])]
            ok_rules &= all(u in ids for u in used) and all(c["metric"] in mids for r in rs.get("rules", [])
                                                           for c in r.get("when", []))
        hs = _j.load(open(fc.DATA_FILE, encoding="utf-8"))
        exs = {e["id"] for e in hs["exercises"]}
        msi = {m["id"] for m in hs["milestones"]}
        refs = all(i["exercise_id"] in exs for st in hs["stages"] for p in st["programs"] for i in p["items"])
        reqs = all(r in msi for m in hs["milestones"] for r in m.get("requires") or [])
        warm = fp.warmup({"method": "loaded", "dose": {"reps": "8"}, "load": {"uses_weight": True}}, True)
        sw = fp.warmup({"method": "strength", "dose": {"reps": "5-8"}, "last": {"sets": [{"reps": 6, "kg": 8}]}}, True)
        gen = fp.build_generic("x", {"drills": [{"id": "a", "name": "A", "slot": "main", "method": "passive"}]},
                               {"metrics": [{"id": "t", "kind": "worst", "test": "t", "measure": "deg"}], "require": ["t"],
                                "always": [{"drill_id": "a"}]}, {}, {})
        return (ok_rules and "side_split" in fp.program_pillars(lib) and refs and reqs and len(hs["stages"]) >= 6
                and len(warm) == 4 and warm[0]["label"] == "Low" and sw[0]["do"].startswith("4 kg")
                and not fp.warmup({"method": "soft_tissue", "dose": {}}, True) and gen["ready"] is False
                and "bridge" in fp.BLOCKS
                and "function bestHeld(" in open(_web + "/fitness/mobility.js", encoding="utf-8").read()
                and "window.mobMeasureBoth" in open(_web + "/fitness/mobility.js", encoding="utf-8").read()
                # ER 14 Nov: a hold survives frames the model lost; impossible readings are misses; short-hold fallback
                and "const need=0.7*(holdS/step+1)" in open(_web + "/fitness/mobility.js", encoding="utf-8").read()
                and "if(b)b.short=true" in open(_web + "/fitness/mobility.js", encoding="utf-8").read()
                and all(t["measures"][0]["angle"]["pose"].get("range") == [-90, 90] for p in fm.DEFAULT_PILLARS
                        for t in p.get("tests") or [] if t["id"] == "er_length")
                and all((m.get("angle") or {}).get("pose") for p in fm.DEFAULT_PILLARS for t in p.get("tests") or []
                        for m in t["measures"] if m.get("angle")))
    case("every pillar's program rules are data the engine evaluates, every drill has a warm-up ladder, and the "
         "handstand programs and milestones resolve", "whole app 14 Nov", _mob_all)

    def _physio():
        # 14 Nov 2026 (owner): the physio section's five ranked issues are data; every test has a known kind and a
        # cue, a Mobility-hosted test points at a real pillar test with those measures, every lesson resolves, and
        # the knee's caution is what Mobility shows
        import json as _j
        from . import fitness_mobility as fm, fitness_physio as ph, fitness_course as fcs
        d = _j.load(open(ph.DATA_FILE, encoding="utf-8"))
        its = sorted(d["items"], key=lambda i: i["rank"])
        ranks = [i["rank"] for i in its] == [1, 2, 3, 4, 5] and its[0]["id"] == "calves" and its[1]["id"] == "foot_lift"
        tests_ok = all(t.get("kind") in ph.KINDS and t.get("cue") and t.get("sides") for i in its for t in i["tests"])
        mob_ok = True
        for i in its:
            for t in i["tests"]:
                if t["kind"] != "mobility":
                    continue
                p = next((p for p in fm.DEFAULT_PILLARS if p["id"] == t["pillar"]), None)
                mt = next((x for x in (p or {}).get("tests") or [] if x["id"] == t["test"]), None)
                mob_ok = mob_ok and bool(mt) and set(t["measures"]) <= {m["key"] for m in mt["measures"]}
        lessons = all(fcs.note(dr["lesson"]["course"], dr["lesson"]["slug"]) is not None or not os.path.isdir("/opt/cortex-knowledge")
                      for i in its for dr in i["drills"] if dr.get("lesson"))
        drill_ids = all(len({dr["id"] for dr in i["drills"]}) == len(i["drills"]) for i in its)
        caution = any("knee" in (i.get("caution") or "") for i in its)
        js = open(_web + "/fitness/physio.js", encoding="utf-8").read()
        html = open(_web + "/fitness/index.html", encoding="utf-8").read()
        return (ranks and tests_ok and mob_ok and lessons and drill_ids and caution and "window.renderPhysio" in js
                and 'data-section="physio"' in html and "physio.js?v=" in html
                and "physioBanner()" in open(_web + "/fitness/mobility.js", encoding="utf-8").read())
    case("the physio section's ranked issues are data whose tests, Mobility links and lessons all resolve",
         "physio 14 Nov", _physio)

    def _plyo():
        # 14 Nov 2026 (owner): plyometrics live in Strength (was Lifting); a jump is scored in cm, never as kg load,
        # and the exercises are added to his plan only where missing (plans sync as one document)
        h = open(_web + "/fitness/index.html", encoding="utf-8").read()
        return ('data-section="lifts">Strength<' in h and "function ensurePlyo(" in h and "id:'pc_broad'" in h
                and "if(metricDef(r.exercise))return null;" in h and "if(ensurePlyo())" in h
                and h.count("try{if(ensurePlyo())") == 2)
    case("plyometric jumps are measured in cm in the Strength section and added to the plan only where missing",
         "plyo 14 Nov", _plyo)

    def _ir_floor():
        # 15 Nov 2026 (owner): IR length is elbow to wrist against a floor line drawn flat from the elbow (no head point),
        # forearm up = 90, flat = 180; the screen stays on while auto-measure reads the frames
        m = open(_web + "/fitness/mobility.js", encoding="utf-8").read()
        fm = __import__("cortex.fitness_mobility", fromlist=["x"])
        ir = next(t for p in fm.DEFAULT_PILLARS for t in p["tests"] if t["id"] == "ir_length")
        ang = ir["measures"][0]["angle"]
        return (ang["mode"] == "floor" and ang["pose"]["joints"] == ["elbow", "wrist"]
                and "const floorAngle=(e,w)=>Math.min(180,270-fromVertical(e,w));" in m
                and "if(sp.mode==='floor')return floorAngle(pts[0],pts[1]);" in m
                and "navigator.wakeLock.request('screen')" in m and "wake.release()" in m
                and "closed fists" in ir["cue"])
    case("internal rotation length reads elbow to wrist against a floor line from the elbow, and the screen stays on "
         "during auto-measure", "IR floor line 15 Nov", _ir_floor)

    def _fc_calc():
        # 15 Nov 2026 (owner): Smith's force couple calculator, numbers as data, computed by code; his own examples
        # (100 kg flat 6 reps -> 8.4/9.1/8.8; 100 kg dip +20 kg 1 rep -> 11.0/11.9/11.6) must reproduce
        m = open(_web + "/fitness/mobility.js", encoding="utf-8").read()
        fm = __import__("cortex.fitness_mobility", fromlist=["x"])
        fc = next(t for p in fm.DEFAULT_PILLARS for t in p["tests"] if t["id"] == "force_couple_push")
        C = fc["calculator"]
        def tg(load, reps, kind):
            orm = load / C["rep_factor"][str(reps)]
            return [round(orm * C["pct"][kind][k] * 10) / 10 for k in ("er", "trap3", "powell")]
        return (tg(100 * C["pushup_elevation"]["flat"], 6, "push") == [8.4, 9.1, 8.8]
                and tg(120, 1, "dip") == [11.0, 11.9, 11.6]
                and set(C["targets"]) == {"eok_er_reps", "trap3_reps", "powell_reps"} and C["pass_reps"] == 5
                and "function fcCalc(p)" in m and "${fcBlock(p,t)}" in m)
    case("every tempo code shows as the same four-digit graphic with a line under each number, in mobility, "
         "calisthenics and on the force couple test", "tempo graphic 15 Nov",
         lambda: (lambda h, m, c, fm: "window.tempoGraphic=function(code)" in h and "s down" in h
                  and m.count("tempoGraphic(d.tempo)") == 2 and "t.tempo?tempoGraphic(t.tempo)" in m
                  and "tempoGraphic(it.tempo)" in c and "'tempo '+" not in m and "'tempo '+" not in c
                  and next(t for p in fm.DEFAULT_PILLARS for t in p["tests"] if t["id"] == "force_couple_push")["tempo"] == "4010")
         (open(_web + "/fitness/index.html", encoding="utf-8").read(), open(_web + "/fitness/mobility.js", encoding="utf-8").read(),
          open(_web + "/fitness/calisthenics.js", encoding="utf-8").read(), __import__("cortex.fitness_mobility", fromlist=["x"])))
    def _recorder():
        # 15 Nov 2026 (owner): film the test inside the app with a get-ready countdown, the test's own hold called out,
        # auto-stop and upload; auto-measure reads only the recorded hold window; WebM is converted to MP4 on the box
        m = open(_web + "/fitness/mobility.js", encoding="utf-8").read()
        fm = __import__("cortex.fitness_mobility", fromlist=["x"])
        src = open(__file__.replace("regress.py", "fitness_mobility.py"), encoding="utf-8").read()
        return (next(p for p in fm.DEFAULT_PILLARS if p["id"] == "pancake").get("recorder") is True
                and "window.mobRecord=async function(pid,tid,side)" in m and "'In-app recording, hold '+a+'-'+b+' s'" in m
                and "async function poseScan(video,sp,prog,holdS,win)" in m and r"hold ([\d.]+)-([\d.]+) s" in m
                and m.index("'video/mp4;codecs=avc1'") < m.index("'video/webm;codecs=vp9'")
                and "def _to_mp4(uid: str)" in src and set(fm.CUES) >= {"get_ready", "hold", "done", "n1", "n3"}
                and "screen.orientation.lock('landscape')" in m and "unland();ov.remove();" in m
                and "await openCam();await land();" in m and "'Try camera again'" in m)
    case("the shoulder builder skips the lats when round-back beats flat-back, adds Smith's example-phase drills for a "
         "short pec and short ER, and trap-3 for a big active gap", "shoulder rules 17 Nov",
         lambda: (lambda fp, lib: (lambda ids: "lat_stretch_standing_lying" not in ids
                  and {"wall_pec_stretch", "pec_stretch_flyes", "er_contract_relax", "stick_er", "trap3_raise",
                       "elbow_on_knee_er", "powell_raise"} <= set(ids)
                  and next(x for x in lib["drills"] if x["id"] == "pec_stretch_flyes")["dose"]["tempo"] == "3310")
                  ([i["drill_id"] for i in fp._shoulder_items(lib, {
                      "leahy": {"L": {"angle": 135.5}, "R": {"angle": 140.7}},
                      "flexion_passive": {"both": {"angle": 170.5}},
                      "flexion_active": {"L": {"angle": 162.2}, "R": {"angle": 151.2}},
                      "lat_flat": {"both": {"angle": 147.1}}, "lat_round": {"both": {"angle": 173}},
                      "pec_major": {"L": {"angle": 30.7}, "R": {"angle": 24.2}},
                      "er_length": {"L": {"angle": 12}, "R": {"angle": 13}},
                      "ir_length": {"L": {"angle": 145}, "R": {"angle": 143}},
                      "trap3_reps": {"L": {"reps_exact": 9}, "R": {"reps_exact": 9}},
                      "eok_er_reps": {"L": {"reps_exact": 2}, "R": {"reps_exact": 4}},
                      "powell_reps": {"L": {"reps_exact": 3}, "R": {"reps_exact": 4}}}, {})[0]]))
                  (__import__("cortex.fitness_program", fromlist=["x"]),
                   __import__("json").load(open(os.path.join(os.path.dirname(__file__), "fitness_mobility_drills.json"), encoding="utf-8"))))
    case("the Food section opens with its Add food button, above the entries", "add food on top 18 Nov",
         lambda: (lambda f: (lambda c: c.index("fd-actions-top") < c.index("sorted.map(e=>"))
                  (f[f.index("function foodCard(list)"):f.index("window.foodPressStart")]))
         (open(_web + "/fitness/food.js", encoding="utf-8").read()))
    case("the Full body calisthenics routine is data (11 exercises, 2 sets, 2 min rest, the curl and side raise "
         "superset), has its own screen with guide images, and logs as program routine:<id>", "full body routine 19 Nov",
         lambda: (lambda fc, m: (lambda r: len(r["items"]) == 10 and all(x["dose"].startswith("3 x") for x in r["items"])
                  # owner, 22 Nov 2026: 3 sets, 2 minutes rest on everything (the superset goes straight through)
                  and all(x["rest_s"] == 120 for x in r["items"] if not x.get("superset"))
                  and "_cali.deleted_sessions" in m and '"deleted_sessions": gone' in open(fc.__file__, encoding="utf-8").read()
                  and [x["n"] for x in r["items"] if x.get("superset")] == [9]
                  # owner, 22 Nov 2026: hardest compound first, deep push-ups dropped, ring rows after pseudo planche
                  and [x["name"].split()[0] for x in r["items"][:3]] == ["Ring", "Pseudo", "Ring"]
                  and r["items"][0]["name"].startswith("Ring chin-ups")
                  # owner, 22 Nov 2026: done on the parallettes, as the picture shows
                  and r["items"][1]["name"] == "Pseudo planche push-ups on parallettes"
                  and "z.split('|')[0]===x.code" in m
                  and not any("Deep push-ups" in x["name"] for x in r["items"])
                  and [x["n"] for x in r["items"]] == list(range(1, 11))
                  and 'ROUTINE_PREFIX = "routine:"' in open(fc.__file__, encoding="utf-8").read()
                  and "function renderRoutine(el,id)" in m and "cgImg(r.id,it.n,true)" in m
                  and "caliLadderSave('routine:${r.id}')" in m)
                  (next(x for x in __import__("json").load(open(fc.GOALS_FILE, encoding="utf-8"))["routines"]
                        if x["id"] == "fullbody")))
         (__import__("cortex.fitness_calisthenics", fromlist=["x"]),
          open(_web + "/fitness/calisthenics.js", encoding="utf-8").read()))
    case("a steam room session from the watch is never filed as a cardio entry (owner: remove them from the app)",
         "steam not filed 22 Nov",
         lambda: (lambda p: 'if "steam" in title.lower():\n            # Owner, 22 Nov 2026' in p
                  and 'n["steam"] += 1\n            continue' in p)
         (open(_web + "/../runtime/cortex/fitness.py", encoding="utf-8").read()))
    case("guide images are revalidated, so a renumbered or regenerated picture shows at once", "guide image cache 22 Nov",
         lambda: (lambda m, a: "{cache:'no-cache',headers:{'Authorization'" in m
                  and 'headers={"Cache-Control": "private, no-cache"})' in a and "max-age=86400" not in a.split("cali/img")[1][:900])
         (open(_web + "/fitness/calisthenics.js", encoding="utf-8").read(),
          open(_web + "/../runtime/cortex/api.py", encoding="utf-8").read()))
    case("a calisthenics workout is kept on the phone as it is typed and saved to Cortex per exercise into ONE "
         "session (updated by uid), so closing the app loses nothing", "save as you go 22 Nov",
         lambda: (lambda m, fc, a: "window.cgDraftSave=function()" in m and "window.caliSaveEx=async function(k)" in m
                  and "uid:_sessUid" in m and "cgRestore('routine:'+r.id);" in m and "cgRestore(w.day);" in m
                  and m.count('oninput="cgDraftSave()"') >= 3 and "Finish workout" in m
                  and "s.id!==_sessUid" in m
                  and 'uid: str | None = None) -> dict:' in fc and "update fitness.cali_sessions set day=%s, items=%s" in fc
                  and "body.note or \"\", body.uid)" in a)
         (open(_web + "/fitness/calisthenics.js", encoding="utf-8").read(),
          open(_web + "/../runtime/cortex/fitness_calisthenics.py", encoding="utf-8").read(),
          open(_web + "/../runtime/cortex/api.py", encoding="utf-8").read()))
    case("every calisthenics exercise has its own notes box, saved with its sets, autosaved and shown next time",
         "exercise notes 22 Nov",
         lambda: (lambda m, fc: 'data-cgnote="${key}"' in m and "note:cgNote(k)" in m and "notes[itemId(x)]=cgNote(k)" in m
                  and "last.it.note?" in m and '"note": str(it.get("note") or "")[:300]' in fc)
         (open(_web + "/fitness/calisthenics.js", encoding="utf-8").read(),
          open(_web + "/../runtime/cortex/fitness_calisthenics.py", encoding="utf-8").read()))
    case("today's food logged after 16:00 defaults to now; before 16:00 or another day it is 16:00", "eat default after 4pm 11 Dec",
         lambda: "return day===localDay(new Date())&&n>EAT_DEFAULT?n:EAT_DEFAULT;" in open(_web + "/fitness/food.js", encoding="utf-8").read())
    case("the morning Hume reading fills the day's weigh-in only when he has not logged one", "hume auto weigh-in 11 Dec",
         lambda: "on conflict (day) do nothing returning day" in open(_web + "/../runtime/cortex/fitness.py", encoding="utf-8").read()
         and 'n["auto_weighins"] = hume_morning_to_log()' in open(_web + "/../runtime/cortex/fitness.py", encoding="utf-8").read())
    case("a goal weigh-in is a star on the chart and never a weigh-in; body fat shown is the Hume 7-day morning average, calories stay on DEXA lean", "goal weigh-in 10 Dec",
         lambda: "create table if not exists fitness.weight_milestones" in open(_web + "/../runtime/cortex/fitness.py", encoding="utf-8").read()
         and "weight_milestones" not in open(_web + "/../runtime/cortex/fitness.py", encoding="utf-8").read().split("def _bw_log")[1].split("\n\n")[0]
         and "const hf=humeFat(), fat=hf?hf.avg:" in open(_web + "/fitness/food.js", encoding="utf-8").read()
         and "pointStyle:'star'" in open(_web + "/fitness/food.js", encoding="utf-8").read()
         and "pointStyle:'star'" in open(_web + "/report/index.html", encoding="utf-8").read())
    case("only the morning Hume weigh-in is shown (first before noon, Dubai); every reading stays stored", "hume morning 10 Dec",
         lambda: "extract(hour from at at time zone 'Asia/Dubai') < 12" in open(_web + "/../runtime/cortex/fitness.py", encoding="utf-8").read()
         and "extract(hour from at at time zone 'Asia/Dubai') < 12" in open(_web + "/../runtime/cortex/fitreport.py", encoding="utf-8").read())
    case("the fitness app is always dark (report look) and green/amber/red stay the target signal", "dark app 9 Dec",
         lambda: "--bg:#0b1416;" in open(_web + "/fitness/index.html", encoding="utf-8").read()
         and "@media(prefers-color-scheme:dark){:root{" not in open(_web + "/fitness/index.html", encoding="utf-8").read()
         and "const RAG={g:'var(--teal)',a:'var(--amber)',r:'var(--red)'};" in open(_web + "/fitness/food.js", encoding="utf-8").read())
    case("a fitness report link is private, read-only and shows only its own sections; managing links is owner-only", "report links 9 Dec",
         lambda: "if r is None:\n        raise HTTPException(status_code=404" in open(_web + "/../runtime/cortex/api.py", encoding="utf-8").read()
         and "def _fit_owner(" in open(_web + "/../runtime/cortex/api.py", encoding="utf-8").read()
         and "secs = [k for k in SECTIONS if k in set(link[\"sections\"] or [])]" in open(_web + "/../runtime/cortex/fitreport.py", encoding="utf-8").read()
         and "\"labs\": (\"Blood tests\", False)" in open(_web + "/../runtime/cortex/fitreport.py", encoding="utf-8").read()
         and "noindex, nofollow" in open(_web + "/report/index.html", encoding="utf-8").read()
         and "location.hash" in open(_web + "/report/index.html", encoding="utf-8").read()
         and "const url=t=>'https://coretex.uk/report/#'+t;" in open(_web + "/fitness/share.js", encoding="utf-8").read()
         and "if mn is not None and (mn < 180 or mn > 16 * 60):" in open(_web + "/../runtime/cortex/fitreport.py", encoding="utf-8").read())
    case("copy-day goes forward (this day to the next), confirms first and keeps each time a day later", "copy forward 9 Dec",
         lambda: "const src=entriesFor(foodDay), next=shiftDay(foodDay,1);" in open(_web + "/fitness/food.js", encoding="utf-8").read()
         and "new Date(e.at).getTime()+864e5" in open(_web + "/fitness/food.js", encoding="utf-8").read()
         and "if(!confirm('Copy '+src.length" in open(_web + "/fitness/food.js", encoding="utf-8").read())
    case("a new food entry defaults to 16:00 on the logged day, with a Now override (meals are logged the day before)", "eat default 9 Dec",
         lambda: "const EAT_DEFAULT='16:00';" in open(_web + "/fitness/food.js", encoding="utf-8").read()
         and "foodTimeNow('fdAtT')" in open(_web + "/fitness/food.js", encoding="utf-8").read()
         and "at:nowAt(),meal:mealFor(nowAt())" not in open(_web + "/fitness/food.js", encoding="utf-8").read())
    case("the weight chart x axis is time to scale (a gap takes its real width; 30d/90d/1y/5y/All windows)", "weight time scale 9 Dec",
         lambda: "scales:{x:{type:'linear',min:xMin,max:xMax" in open(_web + "/fitness/food.js", encoding="utf-8").read()
         and "[1826,'5y']" in open(_web + "/fitness/food.js", encoding="utf-8").read())
    case("a walk counts once, through its steps; burn splits into BMR / steps / other movement / workouts", "steps split 7 Dec",
         lambda: "&&!isWalk(s)&&s.kcal!=null" in open(_web + "/fitness/food.js", encoding="utf-8").read()
         and "function stepsOutside(day)" in open(_web + "/fitness/food.js", encoding="utf-8").read()
         and "Other movement ${fmtN(bp.other)}" in open(_web + "/fitness/food.js", encoding="utf-8").read())
    case("foods and meals can be starred from the add list (his stars only)", "food star 7 Dec",
         lambda: "foodStarMine('${f.id}')" in open(_web + "/fitness/food.js", encoding="utf-8").read()
         and "foodStarMeal('${m.id}')" in open(_web + "/fitness/food.js", encoding="utf-8").read())
    case("a cardio session marked not comparable stays in history but is never a PR or a PR peer", "no pr 7 Dec",
         lambda: "m:r.noPR?[null,null]:prMarker(r,exDef)" in open(_web + "/fitness/index.html", encoding="utf-8").read()
         and "no_pr=coalesce(excluded.no_pr, cardio_sessions.no_pr)" in open(_web + "/../runtime/cortex/fitness.py", encoding="utf-8").read()
         and "id=\"wcNoPR\"" in open(_web + "/fitness/food.js", encoding="utf-8").read())
    case("today's burn counts the full day's BMR from midnight, not pro rata to the clock", "full day bmr 6 Dec",
         lambda: "frac=(n.getHours()" not in open(_web + "/fitness/food.js", encoding="utf-8").read()
         and "const p={bmr:Math.round(bmr)," in open(_web + "/fitness/food.js", encoding="utf-8").read())
    case("the phone back button steps back through the app (overlay, page Back, previous tab)", "back button 3 Dec",
         lambda: "addEventListener('popstate'" in open(_web + "/fitness/index.html", encoding="utf-8").read()
         and "data-bigback" in open(_web + "/fitness/index.html", encoding="utf-8").read())
    case("weight dates show the year", "weight year 3 Dec",
         lambda: "fmtDateFull(w.date)" in open(_web + "/fitness/food.js", encoding="utf-8").read())
    case("steam room sessions are hidden from the day's Activity list", "steam hidden 3 Dec",
         lambda: "sess=sess.filter(s=>!/steam/i.test(s.title||''))" in open(_web + "/fitness/food.js", encoding="utf-8").read())
    case("the weekly Zone 2 target is 2 hours", "zone 2 120 2 Dec",
         lambda: "const ZONE2_WEEK_MIN=120;" in open(_web + "/fitness/index.html", encoding="utf-8").read())
    case("a 15 minute watch elliptical files on the 15-minute JGE preset, 30 on the 30", "elliptical 15 1 Dec",
         lambda: [_fit._elliptical_preset(m) for m in (15.2, 22.9, 30.0, 45.0, 67.5)]
         == ["id_jge_z2_15", "id_jge_z2_15", "id_1kgluk8k", "id_88zxee26", "id_n6yi12xi"])
    case("a watch weights session counts at most 400 kcal; cardio keeps the watch figure", "weights 400 24 Nov",
         lambda: (lambda d: _fit._kcal_served({**d, "type_name": "WEIGHT_MACHINE"}) == 400.0
                  and _fit._kcal_served({**d, "type_name": "WEIGHT_MACHINE", "kcal": 300}) == 300.0
                  and _fit._kcal_served({**d, "type_name": "TREADMILL"}) == 541.0)
         ({"start_at": __import__("datetime").datetime(2026, 11, 24, 11, 49), "trim_min": None,
           "end_at": __import__("datetime").datetime(2026, 11, 24, 12, 48), "kcal": 541}))
    case("steam room calories never count in the cardio reports total", "steam kcal 16 Nov",
         lambda: (lambda m: "cardioSessions.filter(s=>!isSteam(s))" in m and "const isSteam=" in m)
         (open(_web + "/fitness/index.html", encoding="utf-8").read()))
    case("cardio records are like for like: same machine tag and same settings; an untagged session on a tagged "
         "preset is never a record", "machine tags 16 Nov",
         lambda: (lambda m, f, p: "function cardioPRFlags" in m and "(tagged&&!a.tag)" in m
                  and "if(/speed/i.test(label))return 0.05;" in m and "sameSettings(a.set,b.set)" in m
                  and "cardioHistMach" in m and "machineTag:machineSelValue('cardioMachine')" in m
                  and "machineSelectHtml('wcMach'" in f and "machine_tag=case when excluded.machine_tag is null" in p
                  and "def _like_for_like" in p and '"machineTag": r.get("machine_tag")' in p)
         (open(_web + "/fitness/index.html", encoding="utf-8").read(),
          open(_web + "/fitness/food.js", encoding="utf-8").read(),
          open(_web + "/../runtime/cortex/fitness.py", encoding="utf-8").read()))
    case("the rung number buttons follow the card in view while swiping (it stayed on 1)", "rung buttons follow swipe 15 Nov",
         lambda: (lambda m: "function rungInView()" in m and "data-rb=" in m and "addEventListener('scroll'" in m)
         (open(_web + "/fitness/calisthenics.js", encoding="utf-8").read()))
    case("the calisthenics goals page shows each skill's final goal picture (the perfect form), labelled GOAL",
         "goal picture on goals page 15 Nov",
         lambda: (lambda m: "cgImg(s.id,goalN(s),true)" in m and "const goalN=s=>" in m and ">GOAL</span>" in m)
         (open(_web + "/fitness/calisthenics.js", encoding="utf-8").read()))
    case("a calisthenics rung passes only when every pass mark is met on every side, all sets where it has sets, and "
         "FILMED; the current rung is the lowest not passed", "skill ladders 15 Nov",
         lambda: (lambda fc: (lambda g, t: (
             fc.rung_passed(g, [], "x") is False
             and fc.rung_passed(g, [t("a", "both", 10, True, True), t("b", "L", 15, False, True), t("b", "R", 15, False, True)], "x") is True
             and fc.rung_passed(g, [t("a", "both", 10, True, False), t("b", "L", 15, False, True), t("b", "R", 15, False, True)], "x") is False
             and fc.rung_passed(g, [t("a", "both", 10, False, True), t("b", "L", 15, False, True), t("b", "R", 15, False, True)], "x") is False
             and fc.rung_passed(g, [t("a", "both", 10, True, True), t("b", "L", 15, False, True)], "x") is False
             and fc.rung_passed(g, [t("a", "both", 9, True, True), t("b", "L", 15, False, True), t("b", "R", 15, False, True)], "x") is False
             and len(__import__("json").load(open(fc.GOALS_FILE, encoding="utf-8"))["skills"]) == 5))(
             {"pass": [{"id": "a", "kind": "reps", "value": 10, "sets": 3, "sides": "both"},
                       {"id": "b", "kind": "hold", "value": 15, "sets": 1, "sides": "each"}]},
             lambda test, side, value, all_sets, filmed: {"skill": "x", "test": test, "side": side, "value": value,
                                                          "all_sets": all_sets, "filmed": filmed}))
         (__import__("cortex.fitness_calisthenics", fromlist=["x"])))
    case("force couple targets round to a real dumbbell (nearest 2 kg step, a tie goes up), exact target still shown",
         "dumbbell rounding 15 Nov",
         lambda: (lambda m, fm: "db[tid]=Math.max(step," in m and "Use the ${c.db[t.id]} kg dumbbell" in m
                  and next(t for p in fm.DEFAULT_PILLARS for t in p["tests"] if t["id"] == "force_couple_push")["calculator"].get("dumbbell_step_kg") == 2)
         (open(_web + "/fitness/mobility.js", encoding="utf-8").read(), __import__("cortex.fitness_mobility", fromlist=["x"])))
    case("a mobility test with a needed field empty is refused, the missing fields named in the toast and outlined red; "
         "angle fields are exempt (Auto-measure fills them)", "required fields refuse save 15 Nov",
         lambda: (lambda m: "needed(t,rs).filter(m=>!m.angle&&!(m.key in values))" in m and "toast('Not saved. Missing: '" in m
                  and "outline='2px solid var(--red)'" in m)
         (open(_web + "/fitness/mobility.js", encoding="utf-8").read()))
    case("typed mobility values survive a redraw (an upload finishing wiped the dip numbers) and an empty save says so, "
         "never 'Saved'", "typed values kept 15 Nov",
         lambda: (lambda m: "const _mobTyped={};" in m and "mobKeepTyped();" in m and "renderPillar(el,pillar(_mobView));mobRestoreTyped();" in m
                  and "mobForgetTyped(tid);_mobEdit.delete(tid)" in m and "toast('Nothing filled in, so nothing was saved')" in m
                  and "if(!saved){toast(" in m)
         (open(_web + "/fitness/mobility.js", encoding="utf-8").read()))
    case("weight RAG: amber up to 1 kg over, red beyond, on today's pace, weekly checkpoints, recap and 7-day avg",
         "weight amber 1 kg 15 Nov",
         lambda: (lambda f: "const AMBER_KG=1.0;" in f and f.count("AMBER_KG?") + f.count("<=AMBER_KG") >= 4
                  and "d<=0.2?RAG.a" not in f and "avg-target<=0.3" not in f)
         (open(_web + "/fitness/food.js", encoding="utf-8").read()))
    case("measures sharing a group are alternatives (pancake angle or touchpoint completes the test) and the hold "
         "shows as a big graphic", "either/or + hold graphic 15 Nov",
         lambda: (lambda m, fm: "const needed=(t,rs)=>{" in m and "g[0]===m" in m and "holdGraphic(holdOf(t))" in m
                  and all(sum(1 for x in t["measures"] if x.get("group") == "depth") == 2
                          for p in fm.DEFAULT_PILLARS for t in p["tests"] if t["id"] in ("pancake_max", "pancake_natural", "pancake_narrow", "ss_pancake")))
         (open(_web + "/fitness/mobility.js", encoding="utf-8").read(), __import__("cortex.fitness_mobility", fromlist=["x"])))
    case("the pancake floor line is held level with the hip in both measure screens (level: true)", "level floor 15 Nov",
         lambda: (lambda m, fm: m.count("if(sp.level&&") == 2 and all(t["measures"][0]["angle"].get("level") is True
                  for p in fm.DEFAULT_PILLARS for t in p["tests"] if t["id"] in ("pancake_max", "pancake_natural", "pancake_narrow")))
         (open(_web + "/fitness/mobility.js", encoding="utf-8").read(), __import__("cortex.fitness_mobility", fromlist=["x"])))
    case("a test can be filmed in the app: countdown, the hold called out, auto-stop, upload, MP4 kept, and auto-measure "
         "reads only the recorded hold", "in-app recorder 15 Nov", _recorder)
    case("every pancake test's picture is Smith's filming guide with his lines and notes, and the pillar opens his "
         "assessment and measuring pages", "pancake filming guides 15 Nov",
         lambda: (lambda m, fm: (lambda pk: pk["sheets"]["pages"][0] == "pancake_sheet_a01.jpg" and len(pk["sheets"]["pages"]) == 20
                  and all(t["position"]["img"].startswith("pancake_film_") and t["position"]["caption"].startswith("FILM FROM THE")
                          for t in pk["tests"] if t["id"] in ("pancake_max", "pancake_natural", "pancake_narrow",
                                                               "standing_pancake", "pancake_lift", "tailors_pose"))
                  and "window.mobSheets=function(pid)" in m and "then Auto-measure" in m)
                  (next(p for p in fm.DEFAULT_PILLARS if p["id"] == "pancake")))
         (open(_web + "/fitness/mobility.js", encoding="utf-8").read(), __import__("cortex.fitness_mobility", fromlist=["x"])))
    case("a test with nothing measured from the video takes an optional form clip: the upload says so, the phone makes a "
         "thumbnail still from it, and the saved result shows the thumbnail that plays the clip", "form clips 15 Nov",
         lambda: (lambda m: "const formOnly=t=>!!t&&!t.no_media&&angleMeasures(t).length===0;" in m
                  and "async function clipThumb(file)" in m and "note:THUMB_NOTE" in m and "Film your form (optional)" in m
                  and "!isThumb(y)" in m and "typed in, form clip saved" in m)
         (open(_web + "/fitness/mobility.js", encoding="utf-8").read()))
    case("the three force couple stabiliser tests show the 4010 tempo with our-reading note and ask for the reps "
         "managed at the target weight", "stabiliser tempo 15 Nov",
         lambda: (lambda fm: all(t["tempo"] == "4010" and t["tempo_note"].startswith("Our reading")
                  and t["measures"][0]["label"] == "Reps you managed at the target weight"
                  for p in fm.DEFAULT_PILLARS for t in p["tests"] if t["id"] in ("trap3_reps", "eok_er_reps", "powell_reps")))
         (__import__("cortex.fitness_mobility", fromlist=["x"])))
    case("back buttons in Mobility and Calisthenics are the big full-width bigBack button, never the small link",
         "big back button 15 Nov",
         lambda: (lambda h, m, c: "window.bigBack=(onclick,label)=>" in h and "bigBack('mobBack()','All pillars')" in m
                  and "&lsaquo;" not in m and "bigBack('caliBack()'" in c)
         (open(_web + "/fitness/index.html", encoding="utf-8").read(), open(_web + "/fitness/mobility.js", encoding="utf-8").read(),
          open(_web + "/fitness/calisthenics.js", encoding="utf-8").read()))
    case("no provisional tick box anywhere in Mobility: every saved result is final (owner: right, or do it again)",
         "no provisional 15 Nov",
         lambda: (lambda m: "Provisional (needs a proper retest)" not in m and "provL" not in m and "mobprov_" not in m
                  and m.count("provisional:false})") == 2 and "const provisional=false;" in m)
         (open(_web + "/fitness/mobility.js", encoding="utf-8").read()))
    case("a measure that depends on a choice (show_if) is shown, saved and required only when it applies: Dip hides the "
         "push-up hand height, Push up hides the dip weight", "show_if fields 15 Nov",
         lambda: (lambda m, fm: "const showIf=(m,get)=>" in m and "window.mobShowIf=function" in m
                  and "if(!showIf(m,domGet(t,s)))return;" in m and "missing=needed(t,rs)" in m
                  and {x["key"]: x.get("show_if") for x in next(t for p in fm.DEFAULT_PILLARS for t in p["tests"]
                       if t["id"] == "force_couple_push")["measures"]}["elevation"] == {"measure": "method", "in": ["Push up"]})
         (open(_web + "/fitness/mobility.js", encoding="utf-8").read(), __import__("cortex.fitness_mobility", fromlist=["x"])))
    case("the force couple calculator turns the push test into each stabiliser's dumbbell target exactly as Smith's "
         "calculator does, and names the weakest one or two under 5 reps", "force couple calculator 15 Nov", _fc_calc)
    case("pancake and shoulder tests and every drill come from the course notes as data, each lesson plays inside the "
         "app through a short-lived signed link, and a bad lesson id is refused", "course library 14 Nov", _mob_library)
    case("the fold and elbow/head scales are the program builder's own steps, and a measured frame is saved clean "
         "as well as marked up", "program builder form 9 Nov", _mob_form)
    case("the pike tests say no shoes, and the nerve test uses Smith's own level names and says stop at the first "
         "nervy sensation", "pike notes 9 Nov",
         lambda: (lambda fm: (lambda pk: pk["setup"].startswith("Barefoot or socks, no shoes")
                  and fm._NERVE[5] == "6 Flex hip" and fm._NERVE[9].startswith("10 Pull together")
                  and "first nervy sensation" in next(t for t in pk["tests"] if t["id"] == "nerve")["cue"])
                  (next(p for p in fm.DEFAULT_PILLARS if p["id"] == "pike")))(__import__("cortex.fitness_mobility", fromlist=["x"])))
    case("auto-measure finds the joints in the browser, picks the end-range frame per side by code, and a leg lift reads "
         "the angle between the legs (0 standing, 90 at hip height)", "mobility auto-measure 9 Nov", _mob_auto)
    case("tap-to-measure computes the angle at the middle point and saves it with its marked-up frame",
         "mobility angles 8 Nov",
         lambda: (lambda m: "function angleAt(a,b,c)" in m and "values[key]=a" in m and "toBlob" in m
                  and "kind==='number'&&m.unit==='deg'" in m)(open(_web + "/fitness/mobility.js", encoding="utf-8").read()))
    case("the mobility tab carries the 8 pillars, Smith's pike tests, chunked private video outside the backup",
         "mobility assessments 8 Nov", _mobility)
    case("the weight page: today's weigh-in, then the chart, then the last 7; photos swipe in one row", "weight layout 2 Nov",
         lambda: (lambda f: f.index('id="fdWtDay"') < f.index('id="fdWtChart"') < f.index("slice(0,7).map(w=>")
                  < f.index('id="fdPhotoCard"') < f.index("${waistCard()}`;") and "scroll-snap-type:x" in f)(
             open(_web + "/fitness/food.js", encoding="utf-8").read()))
    case("the food page leads with protein, carbs and fat for reference, week balance in the spare slot", "macros + week balance 4 Nov",
         lambda: (lambda f: "Protein is the one that counts" in f and "Carbs <b" in f and "function weekBalance(" in f
                           and "weekBalance(foodDay)" in f and "WEEK_DEFICIT_GREEN=500" in f and "new Date(day+'T12:00:00').getDay())" in f
                           and "b=fullDayBurn(d)" in f)(
             open(_web + "/fitness/food.js", encoding="utf-8").read()))
    case("an incline treadmill walk counts toward the weekly Zone 2", "incline walk zone 2 29 Oct",
         lambda: r"/zone\s*2|incline\s*walk/i" in open(_web + "/fitness/index.html", encoding="utf-8").read())
    case("every cardio and lifting row carries its start time", "fitness times 20 Oct",
         lambda: '"startAt"' in inspect.getsource(_fit.pull))
    case("the fitness app pushes only rows changed since its last pull", "stale browser 21 Oct",
         lambda: (lambda h: "recordFp(state)" in h and "h!==fpHash(r)" in h and "if(!loadFp())" in h)(
             open(_web + "/fitness/index.html", encoding="utf-8").read()))
    # --- drone: the gear, crew and post rates were missing from the card, so every drone line
    #     blanked; and the shoot preset printed 50/25/25 under a 70% deposit note (22 Oct 2026)
    def _drone_emergy():
        """The card must reproduce the issued Emergy quotation: one Dubai day, Option A = 31,520."""
        from . import ratecard
        sec = [{"header": "X", "items": [
            {"desc": "g", "components": [{"item": "drone-inspire-3", "qty": 1}]},
            {"desc": "c", "components": [{"item": "drone-licensed-operator", "qty": 1},
                                         {"item": "drone-camera-operator-assistant", "qty": 1}]},
            {"desc": "p", "components": [
                {"item": "dxb-dubai-film-and-tv-commission", "qty": 1},
                {"item": "dxb-dubai-civil-aviation-authority", "qty": 1},
                {"item": "dxb-general-civil-aviation-authority", "qty": 1},
                {"item": "dxb-ministry-of-defence", "qty": 1},
                {"item": "dxb-administrative-fee", "qty": 1}]},
            {"desc": "d", "components": [{"item": "drone-raw-files-ssd", "qty": 1}]}]}]
        r = ratecard.price_lines("skyvision", sec)
        return not r["blanked"] and abs(r["lines_total"] - 31520) < 1

    case("a drone quotation prices off the card and matches the issued Emergy figure",
         "drone lines all blanked 22 Oct", _drone_emergy)

    def _drone_preset():
        """An aerial job holds a permit, not a studio: 70/30, never the shoot preset's 50/25/25."""
        from . import quotation
        p = quotation.presets().get("drone-aerial") or {}
        pay = " ".join(p.get("payment_lines") or [])
        terms = str(p.get("terms") or {})
        return (pay.startswith("70%") and "50%" not in pay and "25%" not in pay
                and "six hours per day inclusive of travel" in terms
                and "doubled for a twelve-hour day" in terms)

    case("the drone preset pays 70/30 and states the six-hour day",
         "50/25/25 printed under a 70% note 22 Oct", _drone_preset)

    def _samples_four():
        """Four films in ONE row: split 2+2 they made the page overflow under a chunky heading
        (Wasl technical proposal rendered 15 pages for 12, 22 Oct 2026)."""
        src = inspect.getsource(deck._Deck.samples)
        return "rows = [films] if n <= 4 else" in src and "4: 260" in src

    case("a samples page puts four films in one row", "Wasl proposal overflowed 22 Oct",
         _samples_four)

    def _permit_units():
        """Ayresh, 22 Oct 2026: the RATE was right and the UNIT was wrong, which is worse, because a
        unit error scales with the job. A civil-aviation clearance is ONE per application however
        many locations; a filming permit is per location; the MOD is per day and doubles on an
        extended day; the risk assessment is once per emirate, not once per shoot day."""
        from . import ratecard
        idx = ratecard.index("skyvision")
        want = {"dxb-dubai-civil-aviation-authority": "application",
                "dxb-general-civil-aviation-authority": "application",
                "dxb-administrative-fee": "application",
                "auh-gcaa": "application",
                "auh-administrative-fee": "application",
                "dxb-dubai-film-and-tv-commission": "location",
                "auh-nmc": "location",
                "dxb-ministry-of-defence": "day",
                "auh-mod": "day",
                "auh-department-of-transport": "day",
                "drone-risk-assessment-twilight": "emirate"}
        return all((idx.get(k) or {}).get("unit") == u for k, u in want.items())

    case("drone permit fees carry the unit that decides their quantity",
         "Ayresh's Wasl corrections 22 Oct", _permit_units)

    def _mod_double():
        """The MOD fee doubles on an extended day; the note on both MOD lines has to say so."""
        from . import ratecard
        idx = ratecard.index("skyvision")
        got = [idx.get(k) for k in ("dxb-ministry-of-defence", "auh-mod")]
        return all(g and g["rate"] == 2500 and "DOUBLED" in (g.get("note") or "")
                   and "extended" in (g.get("note") or "") for g in got)

    case("both Ministry of Defence lines carry the extended-day doubling",
         "MOD doubling unrecorded 22 Oct", _mod_double)

    case("a watch session whose log entry was deleted is not served to the burn", "false start 22 Oct",
         lambda: "c.deleted and c.watch->>'uid' = hs.uid" in inspect.getsource(_fit))
    case("a trimmed watch session serves the trimmed minutes and pro-rata kcal", "timer left on 22 Oct",
         lambda: (lambda r: r[2] == 50 and r[1] == 400.0)(_fit._trim({"start_at": __import__("datetime").datetime(2026,10,22,12,31),
             "end_at": __import__("datetime").datetime(2026,10,22,13,31), "kcal": 480, "trim_min": 50})))
    case("a watch session stopped early is lengthened to his minutes with pro-rata kcal", "weights stopped early 4 Nov",
         lambda: (lambda r: r[2] == 50 and r[1] == 427.0)(_fit._trim({"start_at": __import__("datetime").datetime(2026,11,3,11,41),
             "end_at": __import__("datetime").datetime(2026,11,3,11,59), "kcal": 153.72, "trim_min": 50})))
    case("the nightly backup streams to disk and uploads in chunks", "backup OOM 23 Oct",
         lambda: (lambda b: "uploadType=resumable" in b and 'f"/tmp/' not in b and "backup_last_ok" in b)(
             open(__import__("os").path.join(__import__("os").path.dirname(__import__("os").path.dirname(
                 __import__("os").path.abspath(__file__))), "backup_drive.py"), encoding="utf-8").read()))
    from . import storyboard as _sb

    def _sb_times():
        t9, t8 = _sb.timecodes(9, 30), _sb.timecodes(8, 30)
        ok = lambda t: t[0][0] == 0 and t[-1][1] == 30 and all(a < b for a, b in t) and             all(t[i][1] == t[i + 1][0] for i in range(len(t) - 1))
        return ok(t9) and ok(t8) and len(t9) == 9 and t9[-1] == (25, 30) and _sb.tc(65) == "1:05"
    case("storyboard timecodes are contiguous, whole seconds, end on the running time", "Qabilah storyboards 26 Oct",
         _sb_times)
    case("a storyboard voice over is printed only from the owner's words or a deal document", "Qabilah storyboards 26 Oct",
         lambda: _sb.vo_source("The door is open.", 'use "The door is open." at the end', None) == "the owner's words"
         and _sb.vo_source("A line nobody wrote", "make it heartfelt", None) is None)
    case("a storyboard's 9:16 cut is reframed on the subject and stays inside the frame", "Majlis shot 9 bottle cut",
         lambda: _sb.StoryboardDeck._window(5)[0] == 0 and _sb.StoryboardDeck._window(95)[0] == 360 - 114
         and _sb.StoryboardDeck._window(50)[0] == 123 and _sb._x("x") == 50)

    # --- a team member's Claude reaches Cortex only as Talk, as them (the Claude connector, 28 Oct)
    def _connector_is_talk_as_them():
        from . import api, connector as cx
        seen = {}
        h = {"talk": lambda u, m, n, c: seen.setdefault("talk", (u["email"], m, n, c)) and "ok",
             "file_url": lambda u, i: {"filename": "a.pdf", "size": 1, "mime": "application/pdf", "url": "u"},
             "upload_link": lambda u, w, a: {"id": 9, "company": "Sensa Productions", "script": "s"},
             "upload_status": lambda u, i: "s", "youtube_guide": lambda u, c: "g",
             "video_update": lambda u, v, a: "ok"}
        who = {"id": 1, "email": "gino@sensa.digital", "companies": ["sensa"]}
        init = cx.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2025-06-18"}}, who, h)
        names = [t["name"] for t in cx.handle({"id": 2, "method": "tools/list"}, who, h)["result"]["tools"]]
        call = cx.handle({"id": 3, "method": "tools/call", "params": {"name": "cortex_talk",
                                                                      "arguments": {"message": "make a deck"}}}, who, h)
        bad = cx.handle({"id": 4, "method": "tools/call", "params": {"name": "run_shell", "arguments": {}}}, who, h)
        return (init["result"]["protocolVersion"] == "2025-06-18"
                and sorted(names) == ["cortex_get_document", "cortex_talk", "cortex_upload_link", "cortex_upload_status",
                                      "cortex_video_update", "cortex_youtube_guide"]
                and call["result"]["isError"] is False and seen["talk"] == ("gino@sensa.digital", "make a deck", False, None)
                and bad["result"]["isError"] is True
                and cx.handle({"method": "notifications/initialized"}, who, h) is None
                and cx.user_for("") is None and cx.user_for("not-a-connector-token") is None
                and "_chat_prepare(body, user)" in inspect.getsource(api.talk_for_connector)
                and "connector.user_for(" in inspect.getsource(api.connector_mcp))
    case("a team member's Claude reaches Cortex only as Talk, as them, and nothing else",
         "Claude connector for Gino, 28 Oct", _connector_is_talk_as_them)

    # --- files go up by link, never through the model; a film goes up unlisted and public is the owner's card
    def _connector_uploads_by_link():
        from . import api, connector as cx, youtube as yt
        h = dict.fromkeys(("talk", "file_url", "upload_status", "youtube_guide"), lambda *a: "x")
        h["upload_link"] = lambda u, w, a: {"id": 9, "company": "Sensa Productions", "script": "s"}
        h["video_update"] = lambda u, v, a: "ok"
        who = {"id": 1, "email": "gino@sensa.digital", "companies": ["sensa"]}

        def call(name, args):
            return cx.handle({"id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
                             who, h)["result"]["isError"]
        props = [p for t in cx.TOOLS for p in t["inputSchema"].get("properties", {})]
        script = cx.push_script("https://x/u/1?k=a", "https://x/u/1/done?k=a")
        try:
            yt.upload("sensa", 3, "/nonexistent.mp4", "video/mp4", "t", "", None, "public")
            refused_public = False
        except ValueError:
            refused_public = True
        from . import engine as e
        return ("data_base64" not in props
                and call("cortex_upload_link", {"what": "document", "filename": "a.pdf"}) is False
                and call("cortex_upload_link", {"what": "video", "filename": "a.mp4"}) is True          # no title
                and call("cortex_upload_link", {"what": "video", "filename": "a.mp4", "title": "t",
                                                "privacy": "public"}) is True
                and call("cortex_video_update", {"video_id": "abc", "rating": 9}) is True
                and "offset=$off" in script and "32MB" in script and "(Invoke-RestMethod -Uri $url).size" in script
                and refused_public
                and e.kind_class("youtube_change") == "outward" and "youtube_change" in e._APPROVE_PUBLIC
                and "owner_only" in inspect.getsource(e._biometric_gate)
                and "owner_only=bool(" in inspect.getsource(e.approve_task)
                and '"owner_only": True' in inspect.getsource(api._youtube_change_card)
                and 'row.get("privacy") == "public"' in inspect.getsource(api._connector_video_update))
    case("a file reaches Cortex by link, a film goes up unlisted, and going public is the owner's card",
         "Gino's PC: uploads and YouTube, 29 Oct", _connector_uploads_by_link)

    # --- an email written to someone else is not ours to answer (D-Marin cards 1536 + 1562, 2 Nov 2026)
    def _copied():
        from . import nextsteps, pipeline
        jurgita = {"email": "jlion@d-marin.com", "subject": "Re: November 10  - Styling & Requirements",
                   "to": "AMIT MAIN <amitmain@hotmail.com>, Dalal Al Alawi <dalal@sensa.digital>", "cc": "",
                   "body": "Hi Amit,\r\n\r\nPlease see below my feedback on the wardrobe.\r\n\r\nMALE - SWIM\r\n\r\n"
                           "Why swimming shorts are not returnable and do we have to pay for it additionally?"}
        co = _co("sensa")
        skip = policy.should_skip(co, jurgita, own_domain="sensa.digital", deal={"id": 4, "title": "D-Marin (Marasi Bay)"})
        to_us = {**jurgita, "to": "Ayresh <ayresh@sensa.digital>, AMIT MAIN <amitmain@hotmail.com>",
                 "body": "Hi Ayresh,\r\n\r\nPlease share your valid trade license."}
        both = {**jurgita, "body": "Hi Amit and Dalal,\r\n\r\nPlease see below."}
        header_cc = {**jurgita, "to": "AMIT MAIN <amitmain@hotmail.com>", "cc": "Dalal Al Alawi <dalal@sensa.digital>",
                     "body": "Thanks, noted."}
        xplor = {"email": "adham@xplor.world", "to": "", "cc": "Youssef Elattar <y.attar@xplor.world>",
                 "body": "Dear Production Team,\r\n\r\nXPLOR is inviting selected Dubai-based production companies"}
        return (bool(skip) and skip.get("copied")
                and "amitmain@hotmail.com" in policy.copied_only(jurgita)
                and policy.copied_only(to_us) == ""            # greeted one of ours: written to us
                and policy.copied_only(both) == ""             # greets us too
                and policy.copied_only(header_cc) != ""        # we are only on the Cc
                and policy.copied_only(xplor) == ""            # bcc'd RFP, no To line: judged as usual
                and nextsteps._asks_us("Dalal, could Gino send the call sheet", co["id"])
                and not nextsteps._asks_us("Why swimming shorts are not returnable", co["id"])
                and "COPIED_MARK" in inspect.getsource(pipeline.record_inbound)
                and "copied and not _asks_us" in inspect.getsource(nextsteps._replan))
    case("an email written to someone else is not ours to answer, and its questions are not our next steps",
         "D-Marin: Jurgita to Amit the stylist, cards 1536 + 1562", _copied)

    def _bcc_not_owner():
        src = inspect.getsource(engine._adopt_existing_thread)
        return ("thread_owner_unproven" in src and "if a.lower() in ours), None)" in src
                and "if a.lower() in ours), s)" not in src)
    case("a blind copy of their email in a colleague's mailbox does not make the reply theirs",
         "XPLOR RFP drafted from Gino, card 1566", _bcc_not_owner)

    def _film_title():
        from . import newsletter as _nl
        brief = "Feature: https://www.youtube.com/watch?v=fR-UJ5Zb8Lk"
        named = _nl.featured_films(3, brief, "idea\n\nOWNER CORRECTIONS:\n- FILM TITLE: Open Your Eyes")
        plain = _nl.featured_films(3, brief, "idea")
        return (named[0]["title"] == "Open Your Eyes" and named[0]["id"] == "fR-UJ5Zb8Lk"
                and "atlantis" not in named[0]["title"].lower()
                and plain[0]["title"] != "Open Your Eyes")
    case("the operator's name for a film beats a library title that names the client",
         "Open Your Eyes issue, card 1585, 2 Nov 2026", _film_title)

    def _watch_first():
        from . import newsletter as _nl
        yt, site = "https://www.youtube.com/watch?v=fR-UJ5Zb8Lk", "https://sensa.digital/ai-video-production/"
        c = {"headline": "H", "intro": "Intro.", "primary_cta": {"label": "", "url": ""},
             "sections": [{"heading": "The work", "body": "Body."}], "films": [],
             "closing_cta": {"use": True, "heading": "See it", "subtext": "One minute.", "label": "Watch the film",
                             "url": yt, "secondary_label": "See our AI work", "secondary_url": site}}
        html, text = _nl.render_filmspoke(3, c, None), _nl.render_text_filmspoke(3, c)
        top = html.split("<h2", 1)[0]
        return (site not in top and yt not in top
                and html.index("Watch the film") < html.index("See our AI work")
                and f"Watch the film: {yt}" in text and f"See our AI work: {site}" in text
                and text.index("Watch the film") < text.index("See our AI work"))
    case("the newsletter lets them read first, then the button is the film and our site is the quiet link",
         "owner, 2 Nov 2026 (Open Your Eyes issue)", _watch_first)

    def _film_button_above():
        from . import newsletter as _nl
        yt = "https://www.youtube.com/watch?v=fR-UJ5Zb8Lk"
        c = {"headline": "H", "intro": "Intro.", "sections": [{"heading": "The work", "body": "Body."}],
             "films": [{"title": "Open Your Eyes", "url": yt, "cid": "film0.jpg"}], "closing_cta": {}}
        html, text = _nl.render_filmspoke(3, c, None), _nl.render_text_filmspoke(3, c)
        card = html.split("The work", 1)[1]
        return ("on YouTube" not in html and "on YouTube" not in text
                and card.index("Watch the film") < card.index("cid:film0.jpg")
                and f"Watch the film: {yt}" in text)
    def _half_second_beats():
        from . import creative as _cr
        appr = ["0:00-0:04", "0:04-0:07", "0:07-0:11", "0:11-0:14.5", "0:14.5-0:18.5", "0:18.5-0:22.5",
                "0:22.5-0:26.5", "0:26.5-0:30"]   # Treatment C's locked APPROVED timings, card 1617
        a = [{"time": t} for t in appr]
        b = [{"time": t.replace("-", " to ")} for t in appr]
        gap = [{"time": t} for t in appr[:3] + ["0:12-0:14.5"] + appr[4:]]
        return (_cr._timing_problem(a, 30) == "" and [x["time"] for x in a] == appr
                and _cr._timing_problem(b, 30) == "" and [x["time"] for x in b] == appr
                and _cr._timing_problem(gap, 30) == "beat 4 does not start where beat 3 ends"
                and _cr._timing_problem([{"time": "0:00-0:30"}], 31).startswith("the beats end at 30s")
                and _cr._timing_problem([{"time": "opening"}], 30) == "the beat timings could not be read"
                and _retimed(_cr))

    def _retimed(_cr):   # owner, 3 Nov 2026: bad timings are re-laid by code and the job carries on
        bad = [{"time": "0:00-0:05"}, {"time": "the middle"}, {"time": "0:06-0:09"}, {"time": "0:09 - 0:12"}]
        _cr._retime(bad, 30)
        return _cr._timing_problem(bad, 30) == ""
    case("a locked script's half-second timings pass the script's timing check, and a real gap still fails",
         "owner, 3 Nov 2026 (HBMSU Treatment C stopped at the script, card 1617)", _half_second_beats)

    def _quote_pdf_only():
        import inspect
        from . import engine as _en
        web = open(os.path.join(os.path.dirname(__file__), "..", "..", "web", "index.html"), encoding="utf-8").read()
        return ("""${r.file?`<button class="btn go" onclick="openQuotation(${t.id},'pdf')">""" in web
                and """:(r.xlsx_file?`<button""" in web
                and 'fmt == "xlsx" or not pdf_path' in inspect.getsource(_en.deliver_quotation))
    case("a quotation card shows the PDF only; the spreadsheet appears only when asked for or the PDF failed",
         "owner, 4 Nov 2026", _quote_pdf_only)

    def _shot_list():
        import inspect
        from . import creative as _cr
        txt = ('BEAT 1, 0:00 to 0:05\nVO: "Every district starts as a line\nsomeone drew."\n'
               "1.1, 0:00 to 0:02. Macro, static. A line snaps alive. AI generated.\n"
               "1.2, 0:02 to 0:05. Close on Alia, tracking. #1448,\nAI generated.\nPage 1 of 3\n"
               "BEAT 2, 0:05 to 0:09\nVO: no narration\n2.1, 0:05 to 0:09. Her hand enters the twin. #1439, #1440.\n"
               "NOTES AND ASSUMPTIONS\nReference ids are #9999.")
        s = _cr.parse_shot_list(txt)
        people = [{"name": "Alia (child)", "tag": "@char_alia_child", "cast": True, "refs": ["a"]},
                  {"name": "Alia (grown)", "tag": "@char_alia_grown", "cast": True, "refs": ["b"]}]
        return ([x["id"] for x in s] == ["1.1", "1.2", "2.1"]
                and s[0]["vo"] == s[1]["vo"] == "Every district starts as a line someone drew."
                and s[2]["vo"] == "" and s[1]["refs"] == [1448] and s[2]["refs"] == [1439, 1440]
                and s[1]["time"] == "0:02-0:05" and s[0]["beat_time"] == "0:00-0:05"
                and [p["name"] for p in _cr._cast_in_beat({"assets": ["@char_alia_grown"]}, people)] == ["Alia (grown)"]
                and "self._ref_paths(b.get(\"refs\"))" in inspect.getsource(_cr.Job.stage_frames))
    case("a locked shot list becomes one frame per shot with its beat's narration verbatim, library photo ids "
         "are real references, and a grown character takes her own cast sheet",
         "owner, 4 Nov 2026 (DSO 31-shot breakdown #1463; treatment #1468 had dropped every client photo)", _shot_list)

    def _note_author():
        from . import api as _api
        return (_api._talk_author({"role": "owner", "name": "Owner"}) == "owner"
                and _api._talk_author({"role": "team", "name": "Gino Palmes", "email": "gino@sensa.digital"})
                == "Gino Palmes" and _api._talk_author(None) == "owner")
    case("a note a team member writes through Talk is filed under their name, never as the owner's",
         "owner, 3 Nov 2026 (Gino's 'no further builds' note on deal 107 read back as Rashad's hold)", _note_author)

    case("the film card is a 'Watch the film' button above the picture, with no text link under it",
         "owner, 2 Nov 2026 (Open Your Eyes issue, screenshot)", _film_button_above)

    def _recorded_language():
        from . import creative as _cr
        L = _cr.vo_native_language
        # the XPLOR RFP: "Emirati Arabic VO ... English subtitles" -> the voice is Arabic, the subtitles are not
        return (L({"brief": {"vo_language": "Emirati Arabic with English subtitles"}}) == "Emirati Arabic"
                and L({"brief": {"vo_language": "Emirati Arabic voiceover"}}) == "Emirati Arabic"
                and L({"brief": {"vo_language": "English"}}) == ""
                and L({"brief": {"vo_language": "British English VO"}}) == ""
                and L({"brief": {"vo_language": None}}) == ""
                and L({"brief": {}}) == ""
                and L({"vo_language": "Arabic", "brief": {"vo_language": "English"}}) == "Arabic"
                and "adapt" in _cr.STAGES and _cr.STAGES.index("adapt") == _cr.STAGES.index("script") + 1)
    case("an Arabic voice over with English subtitles is adapted into Arabic; English never is",
         "owner, 3 Nov 2026 (XPLOR deal 190, card 1600)", _recorded_language)

    def _arabic_above_english():
        d = deck.CreativeDeck(_co("sensa"), "T", "#00DAFF", "", "")
        d.beat("Film", 1, 9, "0:00-0:08", "", "cap", None, "Storyboard",
               vo="No one is born knowing how to cross a dune.", vo_native="لا أحد يولد وهو يعرف")
        d.beat("Film", 2, 9, "0:08-0:18", "", "cap", None, "Storyboard", vo="English only.")
        d.voscript("K", "H", "s", [{"time": "0:00-0:08", "line": "No one is born.", "native": "لا أحد يولد"},
                                   {"time": "0:08-0:18", "line": ""}])
        p1, p2, vs = d.pages
        return (p1.index('dir="rtl"') < p1.index("No one is born knowing") and "bstack bi" in p1
                and 'dir="rtl"' not in p2 and "bstack bi" not in p2
                and 'class="n" dir="rtl"' in vs and "No narration" in vs)
    case("the recorded-language narration sits above the English on the beat and beside it on the script page",
         "owner, 3 Nov 2026 (XPLOR deal 190)", _arabic_above_english)

    def _boat_year():
        from datetime import date as _d
        from . import yolo as _y
        # the owner's cost sheets run spring to spring, anchored on the March berth renewal: Apr-Mar.
        # The berth paid 26 Mar 2025 belongs to 2024-2025; fuel in May 2025 to 2025-2026.
        return (_y.boat_year(_d(2025, 3, 26)) == "2024-2025"
                and _y.boat_year(_d(2025, 4, 1)) == "2025-2026"
                and _y.boat_year(_d(2026, 2, 1)) == "2025-2026"
                and _y.boat_year(_d(2026, 10, 28)) == "2026-2027"
                and _y.boat_year(None) is None)
    case("a boat cost lands in the Apr-Mar boat year its date belongs to",
         "owner, 11 Nov 2026 (YOLO boat book: berth renewals were missing because the year was ambiguous)", _boat_year)

    def _rejected_is_ours():
        from . import api as _api, crm as _crm, engine as _eng, stages as _st
        r = _st.STAGES.get("Rejected") or {}
        return ("Rejected" in _crm.DEAL_STAGES and _crm.REJECTED_STAGE == "Rejected"
                and r.get("group") == "closed" and r.get("rhythm") is None
                and "Rejected" in _st.CANCEL_ON_ENTRY and "Rejected" in _st.NO_RHYTHM
                and "Rejected" in _st.NO_CORRESPONDENCE and "Rejected" in _crm.CLOSED_STAGES
                and "Rejected" in _crm.NO_CHASE_STAGES and not _st.chases("Rejected")
                and "Rejected" not in _crm.FORECAST_STAGES and "Rejected" not in _crm.WON_STAGES
                and "reason" in inspect.signature(_crm.set_project_stage).parameters
                and "reason" in _api.ProjectStageBody.model_fields
                and '"rejected": rejected' in inspect.getsource(_api.crm_opportunities)
                and '"Rejected"' in inspect.getsource(_eng.deal_not_interested))
    case("Rejected is ours: we turned it down; it never chases, cancels Cortex's reminders and keeps the reason",
         "owner, 19 Nov 2026 (a stage after Lost for opportunities we do not qualify)", _rejected_is_ours)

    # --- THE THREAD PICKER (owner, 20 Nov 2026): D-Marin nine threads, HBMSU two 'batch 2' threads
    def _thread_picker():
        from . import threads as _th
        n = _th.norm_subject
        same = (n("Re: [EXTERNAL]Re: Request for Creative Approach – Graduation 2026 Video Production")
                == n("[EXTERNAL]Re: Request for Creative Approach - Graduation 2026 Video Production")
                == n("request for creative approach – graduation 2026 video production")
                and n("D-Marin Marasi Bay marina brand video shoot - 2025/2026")
                == n("RE: D-Marin Marasi Bay Marina Brand Video Shoot - 2025/2026"))
        opts = [  # newest first, the order options() returns
                {"key": n("Learn from anywhere batch 2"), "subject": "Learn from anywhere batch 2", "_ms": 2,
                 "msg_id": "<b2>", "references": "<b1>", "mailboxes": {}, "last_from": "Rashad", "last_at": "",
                 "count": 2, "head": {"to": "i.salah@hbmsu.ac.ae", "cc": "", "from": "", "email": ""}},
                {"key": n("Request for Creative Approach - Graduation 2026"), "subject": "Request for Creative "
                 "Approach - Graduation 2026", "_ms": 3, "msg_id": "<g9>", "references": "", "mailboxes": {},
                 "last_from": "Islam", "last_at": "", "count": 19,
                 "head": {"to": "", "cc": "", "from": "", "email": ""}}]
        opts.sort(key=lambda o: -o["_ms"])
        words_ok = (_th.match_words(opts, "our Learn from anywhere batch 2 email thread")["key"] == n("Learn from anywhere batch 2")
                    and _th.match_words(opts, "our latest thread of email")["key"] == opts[0]["key"]
                    and _th.match_words(opts, "the Dubai Police tender") is None)
        # card 1642's words are a thread, never a new one; card 1629's ask IS a new one; card 1464 names a thread
        intent_ok = (not engine._wants_new_thread("it should be in our Learn from anywhere batch 2 email thread, do "
                                                  "not create new one")
                     and not engine._wants_new_thread("put it in our latest thread of email")
                     and engine._wants_new_thread('can you create a new email thread and Subject is as "Learn from '
                                                  'Anywhere Batch 2"')
                     and bool(engine._ON_THREAD.search("put the email on this thread D-Marin Marasi Bay Marina "
                                                        "Brand Video Shoot - 2025/2026 not D Marin - Marasi Bay")))
        # a pick rewrites the card in place: the thread's subject, the newest message's headers, no new_thread
        _orig = _th.options
        try:
            _th.options = lambda task, fresh=False: opts
            co = store.get_company_by_slug("sensa") or {}
            req = {"inquiry": {"email": "i.salah@hbmsu.ac.ae", "subject": "Learn from anywhere batch 2"},
                   "new_thread": True}
            r = _th.choose({"company_id": co.get("id"), "request": req}, req, words="batch 2 thread")
            pick_ok = (r.get("ok") and req["thread"]["msg_id"] == "<b2>" and "new_thread" not in req
                       and req["inquiry"]["subject"] == "Learn from anywhere batch 2"
                       and _th.current({"request": req})["mode"] == "continue")
        finally:
            _th.options = _orig
        src_u, src_a = inspect.getsource(engine._apply_understood), inspect.getsource(engine._adopt_existing_thread)
        wired = ("threads.choose(" in src_u and "_thread_in_mailbox(" in src_u      # sender change keeps the thread
                 and '_th0.get("msg_id")' in src_a and "_pick_key" in src_a
                 and "continued_related_deal_thread" in src_a
                 and "_thread_in_mailbox(" in inspect.getsource(engine._send_email_reply)
                 and "threadLine(" in open(_web + "/index.html", encoding="utf-8").read()
                 and '"new_thread"' in inspect.getsource(__import__("cortex.api", fromlist=["x"])))
        return same and words_ok and intent_ok and pick_ok and wired
    case("an email card says which thread it sends on, and 'put it on the X thread' picks X, never a new subject",
         "owner, 20 Nov 2026 (D-Marin 1464/1657, HBMSU 1642/1461)", _thread_picker)

    def _slides_twin():
        import inspect, io, tempfile
        from pypdf import PdfWriter
        from pypdf.annotations import Link
        from . import slides as _sl, engine as _en, worker as _wk, api as _api, capabilities as _cap
        # the PDF's link boxes come out in render pixels, top-left origin (a 960x540 pt page renders 2x)
        w = PdfWriter()
        w.add_blank_page(width=960, height=540)
        w.add_annotation(0, Link(rect=(96, 54, 480, 270), url="https://www.youtube.com/watch?v=Vfi5xhXGci4"))
        f = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
        w.write(f)
        f.close()
        _, _, pages = _sl.pdf_links(f.name)
        os.unlink(f.name)
        r = pages[0][0]["rect"]
        geom = all(abs(a - b) < 0.5 for a, b in zip(r, [192, 540, 960, 972]))
        # page 13 of the Real Estate deck: three tiles, the nurse film still processing on YouTube, plus a site link
        links = [{"url": "https://www.youtube.com/watch?v=Vfi5xhXGci4", "rect": [108, 311, 651, 616]},
                 {"url": "https://www.youtube.com/watch?v=e5KVA8OTJsQ", "rect": [688, 311, 1231, 616]},
                 {"url": "https://www.youtube.com/watch?v=tcI0AfGytuc", "rect": [1268, 311, 1811, 616]},
                 {"url": "https://sensa.digital", "rect": [100, 1000, 300, 1050]}]
        plan = _sl.plan_page(links, playable=lambda v: v != "Vfi5xhXGci4")
        vids = [e["id"] for e in plan if e["type"] == "video"]
        boxes = [e["url"] for e in plan if e["type"] == "link"]
        plan_ok = (vids == ["e5KVA8OTJsQ", "tcI0AfGytuc"]                       # processing film is never a video
                   and "https://www.youtube.com/watch?v=Vfi5xhXGci4" in boxes      # ...it links to the film instead
                   and "https://sensa.digital" in boxes
                   and all(e["type"] != "mask" or e["rect"][1] >= 0 for e in plan))
        # a full-page film keeps its title band on top
        full = _sl.plan_page([{"url": "https://youtu.be/fR-UJ5Zb8Lk", "rect": [0, 0, 1920, 1080]}])
        full_ok = [e["type"] for e in full][0] == "video" and full[-1]["type"] == "band"
        reqs = _sl.requests_for({"slides": [{"page": 1, "bg": "p-01.png", "elements": plan}]}, lambda x: "u:" + x)
        req_ok = (sum(1 for q in reqs if "createVideo" in q) == 2
                  and all(q["updateVideoProperties"]["videoProperties"]["outline"]["propertyState"] == "NOT_RENDERED"
                          for q in reqs if "updateVideoProperties" in q)
                  and _sl.title_for("Sensa - Real Estate AI Production.pdf")
                  == "Sensa - Real Estate AI Production (Google Slides)")
        wired = ("start_twin" in inspect.getsource(_en._file_proposal_pdf)
                 and "attach_slides" in inspect.getsource(_en._request_for_draft)
                 and "attach_slides" in inspect.getsource(_wk)
                 and '"make_slides"' in inspect.getsource(_api)
                 and "slides_url" in inspect.getsource(_api)
                 and "make_slides" in inspect.getsource(_cap))
        return geom and plan_ok and full_ok and req_ok and wired
    case("every deck PDF Cortex files gets its Google Slides twin, films playable, and the email carries its link",
         "owner, 23 Nov 2026 (MERED deal 213, Real Estate AI Production deck)", _slides_twin)

    # --- Instantly through Cortex (owner, 1 Dec 2026: campaigns, replies, the monthly Super Search)
    def _instantly_sequence():
        from . import instantly as _in
        out = "\n\nIf you're sure you'll never need support with production in the future, just reply \"out\" and I won't message you again."
        card = ("EMAIL 1 | DAY 0\nSUBJECT: AI films for your next launch\nBODY:\n{{greeting}}\n\nIf {{companyRef}} has "
                "a launch coming, see https://www.youtube.com/watch?v=abc123def45 for one.\n\nRashad" + out + "\n\n"
                "EMAIL 2 | DAY 3\nSUBJECT: A launch film in a week\nBODY:\n{{greeting}}\n\nA different film." + out
                + "\n\nEMAIL 3 | DAY 7\nSUBJECT: Coffee, shot without a camera\nBODY:\n{{greeting}}\n\nAnother.\n\n"
                "Not for you? Reply with 'out' and that is the last you hear from us.\n\n"
                "EMAIL 4 | DAY 11\nSUBJECT: One chair, three ways\nBODY:\n{{greeting}}\n\nA product story." + out)
        st = _in.parse_sequence(card)
        seq = _in.build_sequence(st)[0]["steps"]
        html = seq[0]["variants"][0]["body"]
        ok = ([s["day"] for s in st] == [0, 3, 7, 11] and st[1]["subject"] == "A launch film in a week"
              and st[3]["subject"] == "One chair, three ways"
              and [s["delay"] for s in seq] == [3, 4, 4, 1]
              and '<a href="https://www.youtube.com/watch?v=abc123def45">' in html and "{{greeting}}" in html
              and "<div><br /></div>" in html)
        bad = 0
        g = "EMAIL 1 | DAY 0\nSUBJECT: x\nBODY:\n"
        for broken in ("Hello there, no blocks at all", g,
                       "EMAIL 1 | DAY 0\nSUBJECT:\nBODY:\n{{greeting}}\nno subject on the first email",
                       "EMAIL 1 | DAY 5\nSUBJECT: a\nBODY:\n{{greeting}}\nx\nEMAIL 2 | DAY 2\nSUBJECT:\nBODY:\n{{greeting}}\ny",
                       # the owner's "Hello company name" fault: a tag Instantly leaves blank never launches
                       g + "Hello {{firstName}},\n\nx", g + "{{greeting}}\n\nFor {{companyName}} we can help.",
                       "EMAIL 1 | DAY 0\nSUBJECT: For {{companyRef}}\nBODY:\n{{greeting}}\n\nx",
                       g + "Hi there,\n\n{{greeting}}",
                       # the owner's ethics rule: an email without the opt-out never launches
                       g + "{{greeting}}\n\nA film for {{companyRef}}.\n\nRashad",
                       # ...and it sits at the very bottom, after the sign-off (owner, 1 Dec 2026)
                       g + "{{greeting}}\n\nA film.\n\nJust reply \"out\" and we will not message you again.\n\nRashad",
                       # every email is a FRESH email (owner, 1 Dec 2026): its own subject, never a chase
                       g + "{{greeting}}\n\nA.\n\nRashad" + out + "\n\nEMAIL 2 | DAY 3\nSUBJECT:\nBODY:\n{{greeting}}"
                       "\n\nB.\n\nRashad" + out,
                       g + "{{greeting}}\n\nA.\n\nRashad" + out + "\n\nEMAIL 2 | DAY 3\nSUBJECT: Re: x\nBODY:\n"
                       "{{greeting}}\n\nB.\n\nRashad" + out,
                       g + "{{greeting}}\n\nFollowing up on my note from last week, here is another film.\n\nRashad"
                       + out):
            try:
                _in.parse_sequence(broken)
            except ValueError:
                bad += 1
        chase_free = not any(_in._CHASE.search(x) for x in (
            "A short call to show you how.", "Here is what Lavazza did with one product shot.",
            "If you're sure you'll never need support with production in the future, just reply \"out\" and I won't message you again.")) and all(
            _in._CHASE.search(x) for x in ("Still worth a look", "Here is one more reference either way",
                                           "Just following up on my note", "Circling back on this"))
        optout = (all(_in.is_optout(x) for x in ("out", "Out.", "OUT", " out ", "Stop", "unsubscribe", "remove me",
                                                 "Please remove me!", "not interested"))
                  is False)   # "Please remove me!" is a sentence: the model judges it, the code only takes the bare word
        bare = (all(_in.is_optout(x) for x in ("out", "Out.", "OUT", " out ", "Stop", "unsubscribe", "remove me",
                                               "not interested", "no thanks"))
                and not any(_in.is_optout(x) for x in ("out of office until Monday", "Sounds good, send it out",
                                                       "Can you tell me more?", "I'm out this week, call me Monday")))
        return ok and bad == 13 and optout and bare and chase_free
    case("a campaign card is read into Instantly steps by code, and a card that breaks the format never launches",
         "owner, 1 Dec 2026 (Instantly build)", _instantly_sequence)

    def _instantly_vars():
        from . import instantly as _in
        # real values from the Dubai Marketing Managers draft (1 Dec 2026)
        names = {"Dr. Swetha": "Swetha", "Rovie (rob)": "Rovie", "Evans M.": "Evans", "Ala'a": "Ala'a",
                 "Sales1": "", "M": "", "Abdul_basheer": "", "SAM": "Sam", "": "", None: "", "marketing": ""}
        cos = {"Golden Hats Technical Works L.l.c": "Golden Hats Technical Works",
               "Advertium Technologies . L.l.c": "Advertium Technologies", "Infobay (smc Pvt.)": "Infobay",
               "Continuum Media L.l.c-fz": "Continuum Media", "Juma Al Majid Holding Group L.l.c":
               "Juma Al Majid Holding Group", "Slipstream.agency": "", "dubaigolf.com": "", "Majid Al Futtaim":
               "Majid Al Futtaim", "": "", None: "", "123": "", "Sabha Advertising Company L.l.c":
               "Sabha Advertising Company"}
        n_ok = all(_in.clean_first(k) == v for k, v in names.items())
        c_ok = all(_in.clean_company(k) == v for k, v in cos.items())
        a, b = _in.lead_vars("Dr. Swetha", "Firstpoint L.l.c"), _in.lead_vars("M", "")
        return (n_ok and c_ok and a == {"greeting": "Hello Swetha,", "companyRef": "Firstpoint"}
                and b == {"greeting": "Hello,", "companyRef": "your team"})
    case("no first name means no name in the greeting, no company means no company: never a blank merge field",
         "owner, 1 Dec 2026 ('Hello company name' not inserted; Dubai MM draft data)", _instantly_vars)

    def _instantly_reply_flow():
        from . import crm as _crm, instantly as _in
        rc = inspect.getsource(_in._reply_card)
        hd = inspect.getsource(_in._handle)
        return ('"email_reply"' in rc and "from_email" in rc and '"msg_id"' in rc and "references" in rc
                and "ENGAGED_TAG" in hd and '"inbound_email"' in hd and "instantly_reply\"" not in rc
                and "ENGAGED_TAG" in inspect.getsource(_crm.auto_opportunity)
                and "engaged_tick()" in inspect.getsource(_in.tick)
                and "next_meeting_with" in inspect.getsource(_in.engaged_tick)
                and '"followup": "chase"' in inspect.getsource(_in.engaged_tick))
    case("a cold reply comes back as an email card from our own address on their thread, tagged Instantly engaged, "
         "with no opportunity until a call or a real need; quiet engaged contacts get follow-up cards",
         "owner, 1 Dec 2026 (reply flow)", _instantly_reply_flow)

    def _instantly_real_need():
        from . import instantly as _in
        no = ["Looks great, send me more info.", "Thanks, not right now but maybe later in the year.",
              "Nice work. Who else have you done this for?"]
        yes = ["We have a product launch in March, budget around AED 40k. Can we talk Thursday?",
               "Yes, happy to have a call next week. We need a 30 second film for our new store opening."]
        return not any(_in.real_need(t)["real"] for t in no) and all(_in.real_need(t)["real"] for t in yes)
    case("interest alone is not an opportunity; a brief, budget, date or a call is", "owner, 1 Dec 2026 (reply flow)",
         _instantly_real_need, model=True)

    def _instantly_gates():
        from . import engine as _en
        return (_en.kind_class("instantly_campaign") == "outward" and _en.kind_class("instantly_reply") == "outward"
                and {"instantly_campaign", "instantly_reply"} <= _en.NEVER_AUTO_KINDS
                and {"instantly_campaign", "instantly_reply"} <= _en._APPROVE_PUBLIC
                and _en.kind_class("supersearch_plan") == "outward" and "supersearch_plan" in _en.NEVER_AUTO_KINDS
                and _en.approve_label("instantly_campaign") == "Approve & launch in Instantly")
    case("a cold campaign and a cold reply are outward: never auto, always the step-up",
         "owner, 1 Dec 2026 (Instantly build)", _instantly_gates)

    def _instantly_suppression():
        from . import instantly as _in
        co = _co("sensa")
        rows = _in.audience(co, {}, limit=5000)
        if not rows:
            return False
        em = [r["email"].lower() for r in rows]
        leak = db.one(
            "select count(*) n from crm_master m where lower(m.email) = any(%s) and (coalesce(m.is_client,false) "
            "or coalesce(m.newsletter_bounced,false) or coalesce(m.stage,'') = 'Not interested' "
            "or coalesce(m.do_not_market,'[]'::jsonb) @> '[\"sensa\"]'::jsonb "
            "or coalesce(m.instantly_lead_status,'') ilike 'active%%' "
            # anyone who ever replied to an Instantly campaign (owner, 1 Dec 2026: 135 were still counted cold)
            "or coalesce(m.instantly_lead_status,'') ilike '%%reply%%' "
            "or coalesce(m.instantly_interest_status,'') in ('Interested','Reply received','Not interested') "
            "or exists (select 1 from crm_projects p where "
            "(lower(p.contact_email)=lower(m.email) or (m.account_id is not null and p.account_id=m.account_id))) "
            # anyone we have dealt with before (owner, 1 Dec 2026)
            "or coalesce(m.classification,'') in ('past_client','past_opportunity','lead','partner','client') "
            "or coalesce(m.quote_sent,false) "
            "or exists (select 1 from jsonb_array_elements(case when jsonb_typeof(m.history)='array' then m.history "
            "else '[]'::jsonb end) e where e->>'event' in ('inbound_email','email_sent','reply_sent','scrape_merge',"
            "'inbound_whatsapp','enquiry','meeting_notes')))",
            (em,))
        own = any(e.split("@")[-1] in ("sensa.digital", "skyvision.film", "tabscanner.com") for e in em)
        return (leak or {}).get("n") == 0 and not own
    case("a cold audience never holds a client, any deal (Lost and Rejected too), anyone we have corresponded with, "
         "anyone quoted, a bounce, a no, a do-not-market or our own people",
         "owner, 1 Dec 2026 (Instantly build; 2 past clients, 5 quoted, 21 Lost/Rejected found in card 2069)",
         _instantly_suppression)

    def _supersearch_runs():
        from . import instantly as _in
        draft = ("PLAN\n1. Hospitality\n\nSEARCHES:\n"
                 '{"phase": 2, "name": "UAE marketing, finance", "industry": ["Financial Services"], "limit": 1500}\n'
                 '{"phase": 1, "name": "UAE marketing, hospitality", "subIndustry": ["Hospitality", "Restaurants"], '
                 '"limit": 2000}\n')
        ss = _in.parse_searches(draft)
        stamped = _in.parse_searches(draft + "\nAVAILABLE NOW (counted by Instantly just now):\n- x: 5 available")
        if len(stamped) != 2:
            return False
        bad = 0
        for b in ('SEARCHES:\n{"phase": 1, "name": "x", "industry": ["Real Estate Agencies"], "limit": 5}',
                  'SEARCHES:\n{"phase": 1, "name": "x", "limit": 5}', "no block here",
                  'SEARCHES:\n{"phase": 1, "name": "x", "industry": ["Retail"], "limit": 0}'):
            try:
                _in.parse_searches(b)
            except ValueError:
                bad += 1
        d = {"locations": [{"place_id": "P1", "label": "United Arab Emirates"}], "titles": ["Marketing Manager"],
             "exclude_industry": ["Real Estate & Construction"]}
        f1 = _in.search_filters(d, ss[0])
        f2 = _in.search_filters(d, {"industry": [], "subIndustry": []})
        ex = inspect.getsource(engine._execute)
        return (bad == 4 and [s["phase"] for s in ss] == [1, 2]
                and f1["locations"] == {"include": [{"place_id": "P1", "label": "United Arab Emirates"}]}
                and f1["skip_owned_leads"] is True and f1["subIndustry"] == {"include": ["Hospitality", "Restaurants"]}
                and f1["industry"] == {"exclude": ["Real Estate & Construction"]}
                and f2["industry"] == {"exclude": ["Real Estate & Construction"]}
                and "NOT RUNNABLE YET" in _in.stamp_counts("no block", {"id": 0})
                and "run_searches_bg(" in ex and engine.kind_class("supersearch_plan") == "outward")
    case("a Super Search plan card carries its searches as data: locations by place id (a bare country is ignored "
         "by Instantly), people we hold skipped, real estate never searched; approving it runs them",
         "owner, 2 Dec 2026 (the searches had to be run by hand in the Instantly app)", _supersearch_runs)

    def _instantly_move():
        from . import instantly as _in
        calls = []
        fake = [{"id": "1", "email": "a@x.com", "campaign": "OLD", "status": 3},
                {"id": "2", "email": "b@x.com", "campaign": "OLD", "status": -1},     # bounced: never moved
                {"id": "3", "email": "c@x.com", "campaign": None, "list_id": "L1", "status": 0},
                {"id": "4", "email": "d@x.com", "campaign": "LIVE", "status": 1},    # already in: left alone
                {"id": "5", "email": "a@x.com", "campaign": None, "list_id": "L1", "status": 0}]
        o_ws, o_api, o_wait = _in.workspace_leads, _in.api, _in._wait_job
        try:
            _in.workspace_leads = lambda: fake
            _in.api = lambda m, p, b=None, **k: calls.append((p, b)) or {"id": "j"}
            _in._wait_job = lambda j, timeout=900: "success"
            r = _in.move_into("LIVE", ["A@x.com", "b@x.com", "c@x.com", "d@x.com"])
        finally:
            _in.workspace_leads, _in.api, _in._wait_job = o_ws, o_api, o_wait
        bodies = [b for p, b in calls if p == "/leads/move"]
        src = inspect.getsource(_in.launch)
        return (r["moved"] == 2 and r["refused"] == ["b@x.com"]
                and {"ids": ["1"], "campaign": "OLD", "to_campaign_id": "LIVE"} in bodies
                and {"ids": ["3"], "list_id": "L1", "to_campaign_id": "LIVE"} in bodies and len(bodies) == 2
                and "move_into(" in src and "was NOT started" in src and "emails = sorted(inside)" in src)
    case("people Instantly already holds are MOVED into a new campaign (never a bounced one), and a campaign that "
         "holds fewer people than its card is not started",
         "card 2069, 2 Dec 2026 (3,999 agency heads skipped, launched with 1,099, reported as success)",
         _instantly_move)

    def _instantly_verify():
        from . import instantly as _in
        v = _in.check_verdict
        mapping = (v({"verification_status": "invalid", "catch_all": True}) == "invalid"
                   and v({"verification_status": "verified", "catch_all": True}) == "catch_all"
                   and v({"verification_status": "verified", "catch_all": False}) == "valid"
                   and v({"verification_status": "pending"}) == "unknown" and v({}) == "unknown")
        hold = (_in.held_checks({}) == ["invalid", "catch_all"]
                and _in.held_checks({"verify": {"hold": ["invalid", "junk"]}}) == ["invalid"])
        # a live campaign: dead, catch-all and unknown leads come out; bounced and replied ones are left alone
        fake = [{"id": "1", "email": "ok@x.com", "status": 1}, {"id": "2", "email": "dead@x.com", "status": 1},
                {"id": "3", "email": "all@x.com", "status": 1}, {"id": "4", "email": "b@x.com", "status": -1},
                {"id": "5", "email": "r@x.com", "status": 1, "email_reply_count": 1},
                {"id": "6", "email": "q@x.com", "status": 1}]
        verd = {"ok@x.com": "valid", "dead@x.com": "invalid", "all@x.com": "catch_all", "q@x.com": "unknown"}
        deleted, asked = [], []
        o = (_in.campaign_leads, _in.api, _in.verify_emails)
        try:
            _in.campaign_leads = lambda cid: fake
            _in.api = lambda m, p, b=None, **k: deleted.append(p) if m == "DELETE" else {}

            def _ve(cid, emails):
                asked.extend(emails)
                held = [e for e in emails if verd.get(e) in ("invalid", "catch_all", "unknown")]
                return {"verdicts": verd, "checked": len(emails), "held": held, "counts": {}, "credits_used": 1}
            _in.verify_emails = _ve
            r = _in.verify_campaign("C", {"id": 3})
        finally:
            _in.campaign_leads, _in.api, _in.verify_emails = o
        where, params = _in._where({"id": 3, "slug": "sensa", "name": "Sensa Productions"}, {})
        src = inspect.getsource(_in.launch)
        return (mapping and hold and r["removed"] == 3 and sorted(deleted) == ["/leads/2", "/leads/3", "/leads/6"]
                and "b@x.com" not in asked and "r@x.com" not in asked
                and "m.email_check" in where and ["invalid", "catch_all"] in params
                and src.index("verify_emails(") < src.index('"/leads/add"')
                and "stamp_checks(chunk)" in inspect.getsource(_in.verify_emails))
    def _instantly_no_booking():
        from . import instantly as _in
        opt = 'If you are sure you will never need us, just reply "out" and I will not message you again.'
        ok = ("EMAIL 1 | DAY 0\nSUBJECT: A different way\nBODY:\n{{greeting}}\n\nA film.\n\nIf it is worth a "
              "short conversation, just reply to this email.\n\nBest regards,\n\nRashad\n\n" + opt)
        bad = [ok.replace("just reply to this email.", "pick a time here: https://calendar.app.google/6BbiqvvaEReLTXij8"),
               ok.replace("just reply to this email.", "book a call: https://calendly.com/x"),
               ok.replace("just reply to this email.", "would it be possible to schedule a short call this week?")]
        refused = 0
        for b in bad:
            try:
                _in.parse_sequence(b)
            except ValueError as e:
                refused += "booking" in str(e)
        good = len(_in.parse_sequence(ok)) == 1
        src = inspect.getsource(_in.plan_campaign)
        return good and refused == 3 and "meeting_link" not in src and "NO BOOKING LINK" in src
    case("a cold campaign email never carries or mentions a booking link: it invites a reply, and the link is "
         "offered only in our reply",
         "owner, 17 Dec 2026 (card 2069 had the calendar link in all four emails; 'we don't know who we're "
         "communicating with')", _instantly_no_booking)

    case("every address is checked before a campaign sends to it: dead and catch-all addresses are stamped on the "
         "contact, never carved again and taken out of the campaign (bounced and replied leads left alone)",
         "card 2069, 3 Dec 2026 (1,101 unchecked June Super Search addresses, 12% bounced, Instantly paused it)",
         _instantly_verify)

    def _instantly_lists():
        from . import instantly as _in
        co = _co("sensa")
        one = _in._where(co, {"campaign_name": "A"})
        two = _in._where(co, {"campaign_name": ["A", "B"]}, "T")
        src = inspect.getsource(_in.plan_campaign) + inspect.getsource(_in.launch)
        return (_in._spec_lists({"campaign_name": ["A", " ", "B"]}) == ["A", "B"]
                and _in._spec_lists({"campaign_name": "A"}) == ["A"] and _in._spec_lists({}) == []
                and ["A"] in one[1] and ["T", "A", "B"] in two[1] and ["A", "B"] in two[1]
                and src.count("stale_lists(") == 2 and _in.stale_lists([]) == [])
    case("a campaign can combine several lists; a list whose campaign is still running in Instantly is refused, a "
         "deleted or finished one is free whatever the CRM's stale 'Active' says",
         "owner, 1 Dec 2026 (Dubai marketing managers + Sensa Agencies Decision Makers, whose campaign was deleted)",
         _instantly_lists)

    def _instantly_reengage():
        from . import instantly as _in
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        # a Friday start: four a working day, the weekend skipped, ten people over three working days
        fri = _dt(2026, 12, 4, 6, 0, tzinfo=_tz.utc)
        days = _in._working_days(fri.astimezone(_tz(_td(hours=4))), 3)
        hist = [{"event": "newsletter_list", "text": "x"},
                {"event": "instantly_reply", "ts": "2026-02-27T08:44:40.000Z",
                 "text": "Replied to 'Sensa Agencies Decision Makers' (interested: wants a call): Hi Rashad,\n\nWhat "
                         "is your availability next week?\n\nOn Thu, Feb 26, 2026 at 6:31 PM Timofei <t@k.ae>\nwrote:"}]
        rep = _in.their_replies(hist)
        films = [{"title": "Lavazza", "url": "https://youtu.be/abc", "summary": ""},
                 {"title": "Atlantis", "url": "https://youtu.be/xyz", "summary": ""}]
        brief = _in._reengage_brief("Timofei Sednev", "Kanpeki", rep, ["https://youtu.be/abc"], films)
        src = inspect.getsource(_in.engaged_tick)
        return ([d.weekday() for d in days] == [4, 0, 1]
                and len(rep) == 1 and rep[0]["campaign"] == "Sensa Agencies Decision Makers"
                and rep[0]["text"].startswith("Hi Rashad") and "wrote:" not in rep[0]["text"]
                and "availability next week" in brief and "never claim" in brief and "youtu.be/xyz" in brief and "youtu.be/abc" not in brief
                and "Do NOT quote it back" in brief and "_reengage_skill(" in inspect.getsource(_in.reengage_due)
                and "never apologise" in brief and "never heard back" not in brief
                and "RE-ENGAGING AN EARLIER REPLY" in brief and "LIGHT TOUCH" in _in._light_brief("A", 1, [])
                and "reengage_due(" in src and "status='rejected'" in src and "on_light" in src)
    case("an earlier cold-campaign replier gets ONE re-engagement email built from their own words, staggered on "
         "working days, then a light touch every quarter; skipping one stops their track",
         "owner, 2 Dec 2026 (the Feb-Mar 2026 Instantly repliers who never heard back)",
         _instantly_reengage)

    def _instantly_reply_text():
        from . import instantly as _in
        t = ("Thanks, send me the rates and a couple of samples.\n\nOn Tue, 1 Dec 2026 at 10:02, Rashad Alsafar "
             "<rashad.a@puresensaproductions.org> wrote:\n> Hello Sam,\n> We make AI films.")
        b = _in._text({"body": "{'text': 'Hey there,\\n\\nyes please', 'html': ''}"})
        return (_in.strip_quoted(t) == "Thanks, send me the rates and a couple of samples."
                and b.startswith("Hey there") and "yes please" in b)
    def _instantly_plan():
        from . import instantly as _in
        live = {"subscriptions": {"outreach": {"total_lead_limit": 25000, "current_lead_count": 16186},
                                  "credits": {"total_credits": 7500, "available_credits": 15000,
                                              "current_period_end": 1797328808}},
                "crm": {"available_credits": None}}
        p = _in.parse_plan(live)
        return (p["credits_available"] == 15000 and p["credits_monthly"] == 7500 and p["lead_limit"] == 25000
                and p["lead_count"] == 16186 and p["credits_renew"] and _in.parse_plan({"credits": None}) == {})
    def _instantly_films():
        from . import instantly as _in
        films = [{"id": 343, "title": "Open Your Eyes - Atlantis The Royal", "url": "https://youtu.be/a", "client":
                  "Atlantis The Royal", "ai": True, "summary": "A dreamlike promotional film"},
                 {"id": 344, "title": "Dubai Silicon Oasis, District IO", "url": "https://youtu.be/b", "client":
                  "Dubai Silicon Oasis", "ai": False, "summary": ""}]
        blk = _in.films_block(films)
        old = ("Write it.\n\nREAL SAMPLE LINKS you may use (from the media library; never any other link):\n"
               "- media 334: Lavazza: https://youtu.be/c\n\nBOOKING LINK: x")
        new = _in._FILMS_RX.sub(lambda m: blk, old, count=1)
        return (blk.index("343") < blk.index("344") and "in this order" in blk and "A dreamlike" in blk
                and "AI production: yes" in blk and "334" not in new and "BOOKING LINK: x" in new
                and new.startswith("Write it.") and "No sample" in _in.films_block([]))
    case("a cold sequence shows a different film in each email, in the owner's order, described from the library",
         "owner, 1 Dec 2026 (card 2069 repeated Chair obsession and Lavazza)", _instantly_films)
    case("the Super Search credits are read from subscriptions.credits, the real shape of plan-details",
         "1 Dec 2026 (the first read came back empty: credits are not top-level)", _instantly_plan)
    case("a cold reply is judged on their own words, never on our quoted email under it",
         "owner, 1 Dec 2026 (Instantly emails API body shape)", _instantly_reply_text)

    def _instantly_wired():
        from . import api as _api, capabilities as _cap, engine as _en
        src = inspect.getsource(_api)
        return ('"cold_campaign"' in src and '"instantly_status"' in src and '"supersearch_plan"' in src
                and "/api/instantly/webhook/" in src and "instantly.tick()" in inspect.getsource(_en.run)
                and "instantly.launch" in inspect.getsource(_en._execute)
                and "supersearch_brief" in inspect.getsource(_en._run_task)
                and "cold_campaign" in inspect.getsource(_cap))
    case("the Instantly tools, the reply poll and the monthly plan are all reachable",
         "owner, 1 Dec 2026 (a capability nobody can call is not one)", _instantly_wired)

    def _nul_text():
        # doc #1910 (bilingual Arabic/English PDF printed by headless Edge) extracted with 1,746 NULs; caching it
        # raised "PostgreSQL text fields cannot contain NUL bytes" and create_proposal on deal 225 crashed 3 times
        import pypdf
        from . import doctext, documents as _docs
        raw = "\u0639\u0631\u0636\x00 Proposal\x00\x00 brief\x00"

        class _Page:
            def extract_text(self):
                return raw

        class _Reader:
            def __init__(self, *_a, **_k):
                self.pages = [_Page(), _Page()]

        writes = []
        o_reader, o_full, o_bytes, o_exec = pypdf.PdfReader, _docs._full, _docs.read_bytes, _docs.db.execute
        try:
            pypdf.PdfReader = _Reader
            pdf = _docs.extract_text("application/pdf", "1910.pdf", b"%PDF-1.4")
            _docs._full = lambda d: dict(d)
            _docs.read_bytes = lambda d: b"%PDF-1.4"
            _docs.db.execute = lambda sql, params=None: writes.append(params)
            cached = _docs.text_of({"id": 1910, "mime": "application/pdf", "filename": "1910.pdf", "text": None})
        finally:
            pypdf.PdfReader, _docs._full, _docs.read_bytes, _docs.db.execute = o_reader, o_full, o_bytes, o_exec
        plain = _docs.extract_text("text/plain", "notes.txt", "a\x00b".encode())
        office = doctext.extract("text/csv", "x.csv", b"a,\x00b")
        stored = [p for w in writes for p in (w or ()) if isinstance(p, str)]
        wired = ("clean_text(text)" in inspect.getsource(_docs.save)
                 and "documents.clean_text(text)" in inspect.getsource(engine._file_deal_document))
        return (pdf and "\x00" not in pdf and "Proposal" in pdf and cached == pdf and stored == [pdf]
                and plain == "ab" and "\x00" not in office and _docs.clean_text(None) == "" and wired)
    case("extracted document text with NUL bytes is stored without them", "library doc #1910, deal 225 proposal",
         _nul_text)

    def _ora_deck_controls():
        # ORA deal 225, 14 Dec 2026: the owner's 7 style frames could not reach the proposal (no cover from his own
        # picture) and "only the DSO film" still printed three Jumeirah Golf Estates films refilled by rating
        cov = deck._COVER_NAME
        names_ok = (cov.search("1 - cover.png") and cov.search("Cover_garden.jpg") and cov.search("COVER.png")
                    and not cov.search("discovery.png") and not cov.search("coverage day 2.jpg"))
        solo = (deck.solo_film_asked("Our work: only the Dubai Silicon Oasis film, full page.")
                and deck.solo_film_asked("Just show that one video")
                and not deck.solo_film_asked("Show the DSO film. Only change the cover.")
                and not deck.solo_film_asked("Add the District IO film"))
        src = inspect.getsource(engine._revise_proposal)
        wired = ("folder_cover" in src and "solo_film_asked" in src and 'sm["solo"] = True' in src
                 and 'sm.get("solo")' in inspect.getsource(deck.render))
        return bool(names_ok and solo and wired)
    case("a folder picture named cover is the deck cover, and 'only' one film prints that film alone",
         "ORA Iraq proposal, deal 225", _ora_deck_controls)

    def _backup_unreadable_table():
        # 23 Nov to 14 Dec 2026: fitness._steam_hidden_2026_11_22, made by hand as postgres with no grant for the
        # app role, failed pg_dump every night ("permission denied ... LOCK TABLE") and no backup reached Drive
        import importlib.util
        from . import invariants as _inv
        spec = importlib.util.spec_from_file_location(
            "backup_drive_case", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                              "backup_drive.py"))
        bd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bd)
        bad = [{"schema": "fitness", "name": "_steam_hidden_2026_11_22"}, {"schema": "odd", "name": 'a"b'}]
        args = bd._exclude_args(bad)
        seen = {}

        class _P:
            returncode = 0
            stderr = b""

        def _run(cmd, **kw):
            seen["cmd"] = cmd
            return _P()
        o_run, o_un = bd.subprocess.run, bd._unreadable_tables
        try:
            bd.subprocess.run = _run
            bd._unreadable_tables = lambda: bad[:1]
            bd._dump_db("20261214-000000")
        finally:
            bd.subprocess.run, bd._unreadable_tables = o_run, o_un
        cmd = seen.get("cmd") or []
        live = db.query(bd._UNREADABLE_SQL)      # the query itself must run, as the app role, on the real catalog
        return (args == ['--exclude-table="fitness"."_steam_hidden_2026_11_22"', '--exclude-table="odd"."a""b"']
                and '"$@"' in cmd[4] and cmd[5:] == ["bash", args[0]] and isinstance(live, list)
                and any(c["key"] == "table_unreadable_by_app" for c in _inv.CHECKS))
    case("one table the app cannot read is left out of the backup, never fails the whole run",
         "backup off Drive 23 Nov to 14 Dec 2026 (fitness._steam_hidden_2026_11_22)", _backup_unreadable_table)
    return C


def run(fast: bool = False) -> dict:
    results = []
    for c in _cases():
        if fast and c["model"]:
            continue
        try:
            ok = bool(c["fn"]())
            err = ""
        except Exception as e:  # noqa: BLE001
            ok, err = False, f"{type(e).__name__}: {e}"
            traceback.print_exc()
        results.append({"name": c["name"], "incident": c["incident"], "ok": ok, "error": err})
    return {"passed": sum(r["ok"] for r in results), "failed": [r for r in results if not r["ok"]],
            "total": len(results)}


if __name__ == "__main__":
    res = run(fast="--fast" in sys.argv)
    for f in res["failed"]:
        print(f"FAIL  {f['name']}  [{f['incident']}]  {f['error']}")
    print(f"{res['passed']}/{res['total']} passed")
    sys.exit(1 if res["failed"] else 0)
