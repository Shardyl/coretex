"""The engine — ties it together.

Loop:  process new tasks (worker -> manager -> approval/auto)  +  handle Telegram
taps and corrections (approve / correct->redraft->learn-rule / skip), updating the
trust streak and offering auto at the threshold.

Two task shapes:
  • string tasks (kind != 'blog')  -> Phase 1 path: draft text, approve = mark done.
  • blog tasks   (kind == 'blog')  -> Phase 2 path: write an article, stage it as a
    HIDDEN DRAFT on the company's WordPress, approve = publish it live. Blog tasks are
    NEVER auto-run (publishing/indexing always needs the owner's per-post tap — the
    web-page-builder golden rule), regardless of trust streak.
"""
from __future__ import annotations

import base64 as _b64
import html as _html
import json
import os
import re
import tempfile
import secrets
import threading
import time
from datetime import date, datetime, timedelta, timezone

from .schedule import _GST

from psycopg.types.json import Json

from . import (contentqueue, crm, db, deck, doctext, documents, envelope, gmail, manager, media, meetnotes, policy,
               newsletter, notifications, phishing, pipeline, profile, ppc_report, provider, quotation, reminders,
               schedule, seo_report, stages, store, threads, webauthn_auth, whatsapp, worker)
from .integrations import telegram as tg, wordpress as wp

MONEY_KINDS = {"payment", "invoice_send"}  # never auto, regardless of trust
EMAIL_KINDS = {"email_reply"}              # an inbound-reply, sent via Gmail on approval
EMAIL_SEND_KINDS = {"email_reply", "email_draft"}    # ALL kinds that actually SEND an email on approval
EMAIL_RENDER_KINDS = EMAIL_KINDS | {"email_draft"}   # rendered as an email (envelope + logo) in the Inbox
NEVER_AUTO_KINDS = {"newsletter_idea", "newsletter_review", "newsletter_send", "newsletter_test", "email_reply", "email_draft",
                    "wa_reply", "golf_booking",
                    "instantly_campaign", "instantly_reply",
                    "supersearch_plan"}  # outward sends always need the owner; a Super Search spends credits
# PUBLIC actions (go OUT to the public) — approving these needs a biometric step-up (see
# feedback_public_actions_biometric). Internal items use the normal approve. Split by where the action fires:
_APPROVE_PUBLIC = {"email_reply", "email_draft", "newsletter_idea", "blog", "social_shift", "social_action",
                   "wa_reply", "youtube_change",
                   "instantly_campaign", "instantly_reply"}   # the action happens in approve_task
_CONFIRM_PUBLIC = {"newsletter_review", "newsletter_send", "newsletter_test"}   # the action happens in confirm_send_task

# Phase 3.2 — central kind -> security class (the single source of truth for gating; merged spec §3a).
#   internal : may auto-run on an auto lane with a clean manager verdict.
#   outward  : goes OUT to the public — NEVER auto; Inbox + PIN/biometric step-up to approve.
#   money    : never auto; human + PIN.
# Existing gate constants above stay the enforcers for now; this map is wired into the unified pipeline in
# 3.4/3.5. The assertion below keeps the two in lock-step so they can never silently diverge.
KIND_CLASS = {
    "content": "internal", "draft": "internal", "research": "internal", "summary": "internal",
    "report": "internal", "seo_report": "internal", "ppc_report": "internal", "crm_update": "internal",
    "internal_note": "internal",
    "project_plan": "internal",   # the living plan for a project: never sends, arms the next steps
    "meeting_brief": "internal",  # pre-meeting research for Rashad's eyes only; nothing ever sends
    "quotation": "internal",   # a downloadable quote card; SENDING it to a client is a separate outward step
    "email_reply": "outward", "email_draft": "outward", "email_send": "outward", "blog": "outward",
    "blog_idea": "internal", "blog_scheduled": "outward",
    "blog_menu": "internal",      # a numbered menu of concepts to pick from; nothing is built until he picks
    "newsletter_idea": "outward", "newsletter_review": "outward", "newsletter_send": "outward",
    "newsletter_test": "outward",
    "social_post": "outward", "dm_reply": "outward", "sms": "outward",
    "social_shift": "outward", "social_relogin": "internal", "social_action": "outward",
    "wa_reply": "outward",     # an approved WhatsApp reply the runner types back — goes to a real person
    "golf_booking": "outward",  # a real tee booking on Rashad's own Viya account (golf.py): never auto
    "youtube_change": "outward",  # a film going public, or a public film's details (youtube.py): the owner's call
    "instantly_campaign": "outward",  # a cold email campaign launched in Instantly to real prospects (instantly.py)
    "instantly_reply": "outward",     # our reply on an Instantly cold thread, from the same outreach mailbox
    "supersearch_plan": "outward",    # the month's Super Search plan: approving RUNS the searches and spends credits, never auto
    "payment": "money", "invoice_send": "money", "refund": "money",
}


def kind_class(kind: str) -> str:
    """Security class for a task kind. Unknown kinds default to 'outward' (fail SAFE — never auto-send)."""
    return KIND_CLASS.get(kind, "outward")


# What tapping Approve ACTUALLY DOES, per kind — surfaced verbatim on the Inbox button so the consequence
# is never ambiguous (email sends, blog publishes, newsletter schedules/sends). Add a line when you add a kind.
APPROVE_ACTION = {
    "email_reply": "Approve & send", "email_draft": "Approve & send",
    "blog_idea": "Approve & build", "blog": "Approve & schedule", "blog_menu": "Build selected",
    "project_plan": "Confirm plan",
    "newsletter_idea": "Approve & build", "newsletter_review": "Approve & schedule",
    "newsletter_send": "Approve & send now",
    "newsletter_test": "Approve & send the test copy",
    "social_shift": "Approve today's run", "social_relogin": "I've logged back in",
    "social_action": "Approve & run",
    "wa_reply": "Approve & send on WhatsApp",
    "golf_booking": "Approve & book at release",
    "youtube_change": "Approve & change on YouTube",
    "instantly_campaign": "Approve & launch in Instantly",
    "instantly_reply": "Approve & send from Instantly",
    "supersearch_plan": "Approve and run these searches",
    # lead_escalation: an INTERNAL strategic-lead briefing card — nothing sends anywhere; approving only
    # acknowledges the owner is taking the lead over. Deliberately NOT in KIND_CLASS (unknown kinds fail safe
    # to 'outward' = never auto) and not in _APPROVE_PUBLIC (internal ack, no biometric).
    "lead_escalation": "Acknowledge — I'm taking it over",
    "meeting_brief": "Mark as read",
}


_REQUEST_KIND_ACTION = {"signed_quotation": "Confirm signed & issue pro forma",
                        "proforma": "Approve & draft the email",
                        "tax_invoice": "Approve & draft the email"}


def approve_label(kind: str, request: dict | None = None) -> str:
    rk = (request or {}).get("kind")
    if kind == "content" and rk in _REQUEST_KIND_ACTION:
        return _REQUEST_KIND_ACTION[rk]
    if kind == "content" and (request or {}).get("prep_action") == "proforma":
        return "Approve & issue the pro forma"
    return APPROVE_ACTION.get(kind, "Approve")


def is_money(task: dict) -> bool:
    """Money-class: only the OWNER's own step-up passes. A kind can be money (payment, invoice_send), and so
    can one card: an email that carries a pro forma invoice is marked `request.money` (21 Sep 2026)."""
    return kind_class(task.get("kind")) == "money" or bool((task.get("request") or {}).get("money"))


def is_auto_eligible(kind: str) -> bool:
    """Only 'internal' kinds may ever auto-run (and even then only on an auto lane with a clean verdict)."""
    return kind_class(kind) == "internal"


# guard: every currently-gated kind must be classed outward/money (so centralising can't loosen a gate)
assert all(kind_class(k) in ("outward", "money") for k in (NEVER_AUTO_KINDS | MONEY_KINDS)), \
    "KIND_CLASS drift: a never-auto/money kind is not classed outward/money"


def _identity_mismatch(draft: str, from_addr: str, company: dict) -> str:
    """Does this email introduce itself as somebody OTHER than the mailbox it sends from?

    The worst class of error this system can make. Card 451 opened "Rashad here, founder of Sensa" on
    an email whose From was gino@sensa.digital, and would have gone out under Gino's signature. This is
    deterministic, not a model judgement: the roster is the company's own `signatures`, and only a
    FIRST-PERSON self-introduction counts, so naming a colleague normally ("Gino sent that over on
    Monday") is untouched. Returns "" when the draft and the sender agree."""
    if not draft or not from_addr:
        return ""
    try:
        sigs = (profile.get(company.get("id")) or {}).get("signatures") or {}
    except Exception:  # noqa: BLE001
        return ""
    me = (sigs.get(from_addr.lower()) or {}).get("name") or ""
    first_me = me.split()[0].lower() if me else ""
    body = re.sub(r"\s+", " ", draft[:1500])
    # TALKING ABOUT YOURSELF IN THE THIRD PERSON. The check below only caught a draft claiming to BE a
    # colleague. Card 501 did the mirror of that: sent from gino@, it wrote "Gino has kept me across the
    # project" - never claiming to be anyone, just quietly writing as somebody else (7 Sep 2026). If the
    # sender's own first name appears as the SUBJECT of a verb, the draft is not in their voice.
    if first_me:
        third = re.search(r"\b" + re.escape(me.split()[0]) + r"\b(?!'s\b)\s+"
                          r"(?:has|have|had|is|was|will|would|can|could|said|sent|told|mentioned|"
                          r"shared|passed|kept|handled|been|and I\b)", body, re.I)
        # ...and as the OBJECT: card 1212, sent from rashad@, thanked Farheen for "the Ramadan film discussed with you
        # and Rashad this afternoon" (13 Oct 2026). Only after a preposition or "you and", never a possessive.
        third = third or re.search(r"\b(?:you and|with|to|from|by|for|and)\s+" + re.escape(me.split()[0])
                                   + r"\b(?!'s\b)", body, re.I)
        if third:
            return (f"the draft talks about {me.split()[0]} in the third person (\"{third.group(0)}...\"), "
                    f"but this email IS from {from_addr}"
                    + (f" ({me})" if me else "")
                    + ". It has been written as somebody else. Redraft it in that person's own voice.")
    for addr, sig in (sigs or {}).items():
        nm = ((sig or {}).get("name") or "").strip()
        if not nm or addr.lower() == from_addr.lower():
            continue
        first = nm.split()[0]
        if first.lower() == first_me:      # two colleagues sharing a first name is not a mismatch
            continue
        pat = (r"\b(?:" + re.escape(first) + r"\s+here\b"
               r"|(?:this is|i am|i'm|my name is)\s+" + re.escape(first) + r"\b)")
        if re.search(pat, body, re.I):
            return (f"the draft introduces itself as {nm}, but this email sends from {from_addr}"
                    + (f" ({me})" if me else "")
                    + ". Fix the sender or the wording before it goes out.")
    return ""


def _biometric_gate(is_public: bool, stepup_token: str | None, money: bool = False,
                    owner_only: bool = False) -> dict | None:
    """For a PUBLIC approval, require a fresh fingerprint/PIN step-up: returns a needs_biometric response if
    one wasn't provided, else None to proceed (consuming the step-up). Authorised TEAM members pass with
    their own PIN for outward work; MONEY-class kinds accept the OWNER's step-up only, always. No-op until
    a device/PIN is registered, so enabling this can never lock the operator out of existing flows."""
    if not (is_public or money) or not webauthn_auth.stepup_enabled():
        return None
    scope = webauthn_auth.consume_stepup(stepup_token)
    if scope and (scope == "owner" or not (money or owner_only)):
        return None
    if scope and owner_only and not money:
        return {"ok": False, "needs_biometric": True,
                "error": "This one is the owner's call: it needs Rashad's fingerprint or PIN."}
    if scope and money:
        return {"ok": False, "needs_biometric": True,
                "error": "Money approvals are owner-only — this needs Rashad's fingerprint or PIN."}
    return {"ok": False, "needs_biometric": True,
            "error": "This goes out to the public — confirm with your fingerprint or PIN to approve."}
REPORTS_DIR = "/opt/coretex/reports"       # generated report PDFs (persisted, served to the Inbox)

_PWD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no ambiguous chars, easy to type on mobile


def _gen_password(n: int = 6) -> str:
    return "".join(secrets.choice(_PWD_ALPHABET) for _ in range(n))


# ---------- formatting ----------

def _fmt(task: dict, skill: dict, company: dict, verdict: dict | None) -> str:
    head = f"[{company['name']} · {skill['name']}]  ·  needs your yes"
    draft = task.get("draft") or ""
    if len(draft) > 3500:
        draft = draft[:3500] + "\n…(truncated for preview)"
    return f"{head}\n\n{draft}{_verdict_line(verdict)}"


def _verdict_line(verdict: dict | None) -> str:
    """The Manager's review, in one line the owner reads before deciding."""
    if not verdict:
        return ""
    v = verdict.get("verdict") or ("pass" if verdict.get("aligned", True) else "revise")
    summary = (verdict.get("summary") or "").strip()
    issues = verdict.get("issues") or []
    if v == "pass":
        return f"\n\n🛠 Manager: passed" + (f" — {summary}" if summary else "")
    label = "needs your judgement" if v == "escalate" else "flagged"
    body = summary or "; ".join(issues)
    return f"\n\n⚠ Manager ({label}): {body}" if body else f"\n\n⚠ Manager: {label}"


def _html_to_text(html: str) -> str:
    text = re.sub(r"(?i)</(p|h2|h3|li|blockquote)>", "\n", html)
    text = re.sub(r"(?i)<li[^>]*>", "• ", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = (text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
                .replace("&quot;", '"').replace("&#39;", "'").replace("&nbsp;", " "))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _fmt_blog(company: dict, skill: dict, art: dict, verdict: dict | None,
              preview: str | None = None) -> str:
    head = f"[{company['name']} · {skill['name']}]  ·  blog post — WordPress draft"
    body = _html_to_text(art["html"])
    if len(body) > 2600:
        body = body[:2600] + "\n…(truncated for preview)"
    extra = _verdict_line(verdict)
    tail = "\n\n📝 Saved as an unpublished DRAFT on the site (not public, not indexed)."
    if preview:
        tail += f"\nPreview the finished page (open while logged into wp-admin):\n{preview}"
    tail += "\nTap “Publish live” to publish it, or Correct / Discard."
    return f"{head}\n\nTITLE: {art['title']}\n\n{body}{extra}{tail}"


def _approval_buttons(task_id: int) -> list[list[dict]]:
    return [[tg.button("✅ Approve", f"ap:{task_id}"),
             tg.button("✎ Correct", f"co:{task_id}"),
             tg.button("✗ Skip", f"sk:{task_id}")]]


# ---------- email replies ----------

def _notify_new_opportunity(co: dict, opp: dict, how: str) -> None:
    """ONE announcement per new opportunity: an Inbox notification card (+ phone push once a device is
    registered) and a Telegram mirror line. Fail-soft — announcing must never break the pipeline."""
    val = (f" — est. {opp.get('currency')} {float(opp['value']):,.0f} (Cortex estimate)"
           if opp.get("value") else "")
    try:
        notifications.notify(f"New opportunity: {opp.get('title')}",
                             f"{co['name']} — {how}{val}. Account linked; edit the figure or disqualify any time.",
                             priority="normal", category="lead", company_id=co.get("id"),
                             target_type="deal", target_id=opp.get("id"))
    except Exception:  # noqa: BLE001
        pass
    try:
        tg.send(f"[{co['name']}] New opportunity: {opp.get('title')}{val} ({how}).")
    except Exception:  # noqa: BLE001
        pass


def _escalation_brief(inq: dict, co: dict | None, sug: dict | None) -> str:
    """Brief the worker to write an INTERNAL owner briefing for a strategic-bucket lead (`lead_escalation`
    card). Never emailed anywhere — approving only acknowledges the takeover. Plumbing only: the facts are
    code-stamped from intake + research; what makes a lead strategic lives in the lead-qualification rules.
    DORMANT since 2026-08-14: owner-takeover mode is off (strategic leads get a normal drafted reply, per the
    trained rule); kept so the mode — and any legacy lead_escalation card — still works if re-enabled."""
    s = sug or {}
    p = s.get("person") or {}
    facts = [f"Lead: {inq.get('name') or '(unknown)'} <{inq.get('email')}>"]
    if inq.get("company_name"):
        facts.append(f"Company stated: {inq['company_name']}")
    if p.get("role"):
        facts.append(f"Role (researched, public sources): {p['role']}")
    if p.get("location"):
        facts.append(f"Based (researched): {p['location']}" + (f" — timezone {p['timezone']}" if p.get("timezone") else ""))
    if s.get("reason"):
        facts.append(f"Qualification: {s.get('verdict')} ({s.get('confidence')}) — {s['reason']}")
    return ("INTERNAL BRIEFING for the owner — NOT an email to the lead; it is never sent externally, and "
            "approving the card only acknowledges the handover. A STRATEGIC-bucket lead has come in; per the "
            "lead-qualification standing rules the owner takes this over personally. Write a concise plain-text "
            "briefing (no markdown, no greeting-to-the-lead, no sign-off): who they are, why this is strategic "
            "under the rules, the recommended next step, and — if known — their timezone for a call. Use ONLY "
            "these facts, never invent others:\n" + "\n".join(f"- {x}" for x in facts) +
            f"\n\nTheir message, verbatim:\n{(inq.get('message') or '').strip()}")


def _email_brief(inq: dict, co: dict | None = None) -> str:
    """Frame a website enquiry as a reply-drafting brief for the worker."""
    return ("Draft a reply to this website enquiry. Write it as a clean, professional plain-text email: "
            "normal sentences in short paragraphs. Do NOT use any markdown, no **bold**, no #headings, no "
            "[text](link) markdown links (write URLs plainly). Avoid bullet lists unless genuinely needed, "
            "and if so use a simple hyphen. Do NOT add any closing, sign-off, name or signature, those are "
            "appended automatically. Output ONLY the email body, no subject or headers, and never a Cc/Bcc line "
            "or any 'sending note'/'system note' (recipients and Cc/Bcc are handled by the sending system). Reply "
            "directly to the person, in the company voice, following the standing rules.\n\n"
            f"Their name: {inq.get('name') or 'there'}\n"
            f"Their email: {inq.get('email') or '(unknown)'}\n"
            f"Their message:\n{(inq.get('message') or inq.get('snippet') or '').strip()}"
            )


_EMAIL_RE = r"([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})"


class _NoBooking(Exception):
    """Send-time signal: the email goes without a calendar booking (no calendar for this company)."""


def _email_envelope(task: dict, company: dict) -> dict:
    """Who the approved reply goes to / from / cc / bcc — resolved from the inquiry, the company profile,
    AND any CC/BCC the owner set as a standing rule on the skill."""
    inq = (task.get("request") or {}).get("inquiry") or {}
    try:
        data = profile.get(company["id"]) or {}
    except Exception:  # noqa: BLE001
        data = {}
    cc_list, bcc_list = [], []
    # CC/BCC (BOTH the profile defaults AND any skill-rule "cc <addr>") apply to inquiry REPLIES only.
    # A Talk-composed OUTBOUND draft NEVER inherits a Cc/Bcc from any automatic source — it goes to its
    # single addressed recipient and nothing else. (Operator: single drafted emails don't copy anyone in.)
    if not (task.get("request") or {}).get("outbound"):
        for v in [(data.get("default_cc") or "").strip()]:
            if "@" in v:
                cc_list.append(v)
        for v in [(data.get("default_bcc") or "").strip()]:
            if "@" in v:
                bcc_list.append(v)
        try:
            # COMPILED envelope config — distilled from the skill's rules by envelope.compile_skill()
            # whenever rules change. Rules are the only source of cc behaviour; this just executes.
            _ecfg = envelope.get(store.get_skill(task.get("skill_id"))) or {}
            cc_list += [e for e in _ecfg.get("cc_add", []) if "@" in e]
            bcc_list += [e for e in _ecfg.get("bcc_add", []) if "@" in e]
        except Exception:  # noqa: BLE001
            _ecfg = {}
    req = task.get("request") or {}
    # ALWAYS-CC (company profile 'always_cc'): people who ride EVERY email this company sends, replies
    # and Talk-composed outbound alike - the one cc source that is not reply-only (owner, 30 Aug:
    # "copy Dalal into everything"). Still subject to never_cc, cc_remove and the To-dedup below.
    cc_list += [str(v).strip() for v in (data.get("always_cc") or [])
                if isinstance(v, str) and "@" in v]
    # THREAD CONTINUITY: everyone already on this conversation stays on it - replying to a multi-party
    # thread (client + their consultants + third parties) must never quietly drop half the room.
    cc_list += [str(v).strip() for v in (req.get("thread_cc") or [])
                if isinstance(v, str) and "@" in v]
    cc_list += [str(v).strip() for v in (req.get("deal_cc") or []) if isinstance(v, str) and "@" in v]
    cc_list += [e for e in (req.get("cc_extra") or []) if "@" in e]
    try:   # DEAL LOOP: deal contacts marked cc ride EVERY email on that deal (owner: Alia at MAH Gold
        # responds on the development-department address and must be looped into all communications)
        did = task.get("deal_id") or req.get("deal_id")
        if did:
            drow = db.one("select contacts from crm_projects where id=%s", (int(did),))
            for c_ in (drow or {}).get("contacts") or []:
                if isinstance(c_, dict) and c_.get("cc") and "@" in (c_.get("email") or ""):
                    cc_list.append(c_["email"].strip())
    except Exception:  # noqa: BLE001
        pass
    if req.get("high_value"):   # Director-handled opportunity: the profile's high-value cc set rides along
        cc_list += [str(v).strip() for v in (data.get("high_value_cc") or []) if isinstance(v, str) and "@" in v]
    outbound = bool(req.get("outbound"))   # a Talk-composed email_draft (not a reply) — no "Re:" prefix
    subj = inq.get("subject") or "your enquiry"
    from_addr = (req.get("from_email") or data.get("reply_from") or "").strip() or None
    if (from_addr and from_addr.lower() in {a.lower() for a in INBOXES.values()}
            and not data.get("inbox_sends")):
        # HARD policy: catch-all addresses never send — fall back to the company's reply_from person.
        # EXCEPT a company whose profile says `inbox_sends` (owner, 10 Oct 2026: Snap Rewards support replies go
        # from loyalty@snap-rewards.com, a real mailbox connected with send rights, not from Rashad).
        from_addr = (data.get("reply_from") or "").strip() or None
        req = {**req, "mailbox_rt": None}   # and never their mailbox token either
    # cc exclusions — RULE-driven via the compiled envelope config (never_cc), plus the owner's per-card
    # removals (request.cc_remove). The only mechanical part is deduping the To recipient out of cc.
    try:
        _nc = [str(x).lower() for x in (envelope.get(store.get_skill(task.get("skill_id"))) or {}).get("never_cc", [])]
    except Exception:  # noqa: BLE001
        _nc = []
    drop = {e.lower() for e in (req.get("cc_remove") or [])}
    # ALWAYS-BCC: the owner's silent copy of everything, from every company. Global setting first (so a
    # new company is covered the day it is created), then any per-company profile override. BCC because
    # the recipient must never see it (owner, 31 Aug 2026 - he reads everything in one personal inbox).
    _abcc: set = set()
    try:
        _gb = db.setting_get("always_bcc") or []
        _ab = [str(v).strip() for v in list(_gb) + list(data.get("always_bcc") or [])
               if isinstance(v, str) and "@" in v]
        bcc_list += _ab
        _abcc = {v.lower() for v in _ab}
    except Exception:  # noqa: BLE001
        pass
    # NEVER-COPY (company profile 'never_cc'): addresses the owner has ruled off every email, whatever
    # the source - team roster, thread participants, or an inherited cc. Sensa: hello@ is the catch-all
    # for first enquiries only and is never copied (owner, 31 Aug 2026).
    drop |= {str(v).strip().lower() for v in (data.get("never_cc") or []) if isinstance(v, str)}
    drop.add((inq.get("email") or "").lower())            # To-recipient in cc = duplicate mail, always deduped
    if from_addr:
        drop.add(from_addr.lower())   # the SENDER is never cc'd on their own email (team-copy rule:
        # "whoever is not sending it copies everybody else in" - owner, 30 Aug)
    if "sender" in _nc and from_addr:
        drop.add(from_addr.lower())
    drop |= {x for x in _nc if "@" in x}
    # WHO HAS LEFT: a departed contact must never be copied again, whatever put them on the list. Thread
    # continuity is the danger - reply-all re-adds everyone on the conversation, so Tim Piper would have
    # gone back onto every ITC and Contract Variation reply the day after he left EY (1 Sep 2026). This
    # is the guard that covers EVERY path, not just the auto-reply that noticed.
    try:
        _cands = [e.lower() for e in cc_list if "@" in e]
        if _cands:
            for _g in db.query("select email from crm_master where lower(email) = any(%s) and "
                               "lower(coalesce(lead_status,'')) = 'left-company'", (_cands,)):
                drop.add((_g["email"] or "").lower())
    except Exception:  # noqa: BLE001 — a lookup hiccup must never block an email
        pass
    drop.discard("")
    cc_list = [e for e in cc_list if e.lower() not in drop]
    # ALWAYS-BCC IS THE RECORD COPY, so it survives even when that person is the SENDER (owner, 11 Sep 2026:
    # Gino could not see what had gone out as him - the sender is dropped from every copy, and a send made
    # through another mailbox's token never reaches his Sent folder). Anyone already on the cc is not
    # bcc'd as well: one copy each.
    _sender = (from_addr or "").lower()
    _on_cc = {e.lower() for e in cc_list}
    bcc_list = [e for e in bcc_list
                if (e.lower() not in drop or (e.lower() in _abcc and e.lower() == _sender))
                and e.lower() not in _on_cc]
    cc = ", ".join(dict.fromkeys(cc_list))     # dedupe, keep order
    bcc = ", ".join(dict.fromkeys(bcc_list))
    # per-sender signature: a reply sent FROM a specific person (e.g. gino@sensa.digital) carries THEIR
    # signature (profile.signatures[email]); otherwise the company default.
    sender_sig = (data.get("signatures") or {}).get((from_addr or "").lower()) or {}
    sig_plain = (sender_sig.get("signature") or data.get("signature") or "").strip()
    sig_html = (sender_sig.get("signature_html") or data.get("signature_html") or "").strip()
    # ADDITIONAL ADDRESSEES the owner named ("address it to Tim and Shehryar"): they belong on the To
    # line, not quietly on cc. Deduped, never the sender, and capped by the send guard.
    _to = [(inq.get("email") or "").strip()]
    for _x in (req.get("to_extra") or []):
        _x = str(_x).strip()
        if "@" in _x and _x.lower() not in {a.lower() for a in _to} and _x.lower() != (from_addr or "").lower():
            _to.append(_x)
    cc_list = [e for e in cc_list if e.lower() not in {a.lower() for a in _to}]
    return {"to": ", ".join([a for a in _to if a]), "to_name": inq.get("name") or "", "from": from_addr,
            "cc": cc or None, "bcc": bcc or None,
            # never "Re: Re:" — a thread continuation keeps the subject verbatim so Gmail chains it
            "subject": subj if (outbound or subj.lower().startswith(("re:", "fwd:", "fw:"))) else ("Re: " + subj),
            "name": inq.get("name") or "", "signature": sig_plain, "signature_html": sig_html}


def _fmt_email(task: dict, skill: dict, company: dict, verdict: dict | None) -> str:
    env = _email_envelope(task, company)
    inq = (task.get("request") or {}).get("inquiry") or {}
    their = (inq.get("message") or inq.get("snippet") or "").strip()
    if len(their) > 800:
        their = their[:800] + "…"
    head = f"[{company['name']} · {skill['name']}]  ·  reply to {env['name'] or env['to']} — needs your yes"
    line = f"To: {env['to']}" + (f"  ·  From: {env['from']}" if env["from"] else "") + \
           (f"  ·  Cc: {env['cc']}" if env["cc"] else "") + f"\nSubject: {env['subject']}"
    their_block = f"\n\nTHEIR MESSAGE:\n“{their}”" if their else "\n\nTHEIR MESSAGE: (none provided)"
    draft = (task.get("draft") or "").strip()
    if len(draft) > 3000:
        draft = draft[:3000] + "\n…(truncated for preview)"
    return f"{head}\n\n{line}{their_block}\n\nDRAFTED REPLY:\n{draft}{_verdict_line(verdict)}"


_WD = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MON = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
        "november", "december")
_WD_RX = r"(?P<wd>(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?\.?)"
_MON_RX = r"(?P<mon>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|" \
          r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
_DATE_FORMS = (
    re.compile(r"\b" + _WD_RX + r",?\s+(?:the\s+)?(?P<d>\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MON_RX
               + r"(?:,?\s+(?P<y>20\d\d))?\b", re.I),
    re.compile(r"\b" + _WD_RX + r",?\s+" + _MON_RX + r"\s+(?P<d>\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(?P<y>20\d\d))?\b",
               re.I))


def _fix_weekdays(text: str, now: datetime | None = None) -> tuple[str, list[str]]:
    """A WEEKDAY NEXT TO A DATE IS COMPUTED, NEVER WRITTEN BY A MODEL (owner, 7 Oct 2026). Card 1110 told Al Hamra
    the RFP closes "Wednesday 12 October 2026"; it is a Monday. The Manager flagged it, but a flag does not change
    the email. Every "<weekday> <date>" pair is checked against the calendar and the weekday is replaced with the
    real one. A date with no year takes the year that puts it nearest ahead of today (up to 60 days back).
    Returns the text and a line per correction."""
    now = now or datetime.now(_GST)
    if isinstance(now, datetime):
        now = now.date()
    fixes: list[str] = []

    def _one(m):
        wd_txt, mon_txt = m.group("wd"), m.group("mon")
        try:
            mon = next(i for i, n in enumerate(_MON, 1) if n.startswith(mon_txt.lower().rstrip(".")[:3]))
            d = int(m.group("d"))
            if m.group("y"):
                real = date(int(m.group("y")), mon, d)
            else:
                cands = [date(now.year + k, mon, d) for k in (-1, 0, 1)]
                real = next((c for c in cands if (c - now).days >= -60), cands[-1])
                # A PAST DATE IS ALSO A DATE (2 Dec 2026, card 2079): "Back in February you suggested Wednesday 4th of
                # March" was "corrected" to Thursday, because the nearest-ahead 4 March is 2027. When the next
                # occurrence is more than 60 days off and the weekday is right for the same date in the past year,
                # the writer meant the past one: left alone. A near date ("Wednesday 3 December" on 2 Dec) is still fixed.
                _said = next(i for i, w in enumerate(_WD) if w.startswith(wd_txt.lower().rstrip(".")[:3]))
                _past = next((c for c in reversed(cands) if c < now), None)
                if (real - now).days > 60 and _past and (now - _past).days <= 366 and _past.weekday() == _said:
                    return m.group(0)
        except (StopIteration, ValueError):
            return m.group(0)
        want = _WD[real.weekday()]
        if want.startswith(wd_txt.lower().rstrip(".")[:3]):
            return m.group(0)
        # keep the writer's form: full or short, capitalised or not
        short = len(wd_txt.rstrip(".")) <= 4
        new = (want[:3] + ("." if wd_txt.endswith(".") else "")) if short else want
        new = new.capitalize() if wd_txt[:1].isupper() else new
        fixes.append(f"{wd_txt} -> {new} ({real.isoformat()})")
        return new + m.group(0)[len(wd_txt):]

    for rx in _DATE_FORMS:
        text = rx.sub(_one, text or "")
    return text, fixes


def _clean_email_text(s: str) -> str:
    """Strip markdown so a plain-text email reads neat and professional (no **, #, [](), stray bullets)."""
    s = s or ""
    s = re.sub(r"^\s*Subject\s*:[^\n]*\n+", "", s, flags=re.I)     # a leaked Subject: header never ships in a body
    s = _fix_weekdays(s)[0]                                         # a weekday beside a date is the real one
    s = s.replace("**", "").replace("__", "")                      # bold markers
    s = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", s)                    # markdown headings
    def _link(m):                                                 # [text](url): drop redundant URL text
        text, url = m.group(1).strip(), m.group(2).strip()
        norm = lambda x: x.rstrip("/").replace("https://", "").replace("http://", "").lower()
        return url if norm(text) == norm(url) else f"{text}: {url}"
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", _link, s)
    s = re.sub(r"(?m)^(\s*)[*+]\s+", r"\1- ", s)                   # normalise bullets to "- "
    s = s.replace(" — ", ", ").replace("—", ", ").replace(" – ", ", ").replace("–", "-")  # house: no em/en dash
    s = re.sub(r"[ \t]+\n", "\n", s)                               # trailing spaces
    s = re.sub(r"\n{3,}", "\n\n", s)                               # collapse blank runs
    return s.strip()


_SIGNOFF = re.compile(
    r"(?is)\n\s*(best regards|kind regards|warm regards|best wishes|many thanks|thank you|thanks|"
    r"best|regards|cheers|sincerely|talk soon)\s*[,.]?\s*(\n+\s*[^\n]{1,40}){0,2}\s*$")


def _strip_signoff(s: str) -> str:
    """Remove a trailing sign-off + name the worker may have added, so the real signature isn't doubled."""
    return _SIGNOFF.sub("", s or "").rstrip()


_ENQUIRY_REF_LABEL = "For your reference, here is the enquiry you sent us:"


def _inquiry_reference_block(task: dict) -> tuple[str, str]:
    """The prospect's ORIGINAL enquiry, reproduced VERBATIM after the signature, so a first-response reply
    carries the context of what they asked. Web contact-form enquiries have no email thread to reply into, so
    we quote their submitted message instead. Done HERE (not via a worker prompt) so the text is reproduced
    exactly, never paraphrased or invented by the model. Returns (plain, html); ('','') when not applicable."""
    req = task.get("request") or {}
    if req.get("outbound"):                                   # Talk-composed outbound draft, not a reply
        return "", ""
    if req.get("followup") or req.get("lead_chase") or req.get("thread_reply"):
        # CONTINUATION of an existing conversation (chase / nudge / reply in-thread): NO reference box —
        # a thread reply must read like a natural email, and these tasks' inquiry.message is an INTERNAL
        # system note ("No reply yet...") that must never appear in a customer email. First responses only.
        return "", ""
    inq = req.get("inquiry") or {}
    msg = (inq.get("message") or inq.get("snippet") or "").strip()
    if not msg:
        return "", ""
    plain = f"\n\n----------\n{_ENQUIRY_REF_LABEL}\n\n{msg}"
    html_block = ("<div style='margin-top:22px;padding:12px 14px;border-left:3px solid #d9d9d9;"
                  "background:#f6f6f6;color:#555;font-size:13px;line-height:1.55'>"
                  f"<div style='color:#888;margin-bottom:7px'>{_html.escape(_ENQUIRY_REF_LABEL)}</div>"
                  f"<div style='white-space:pre-wrap'>{_html.escape(msg)}</div></div>")
    return plain, html_block


def compose_reply_body(task: dict, company: dict) -> str:
    """The plain-text body that will be sent: the cleaned reply plus the company signature (text). Also the
    fallback part of the multipart email, so non-HTML clients still get a clean message."""
    env = _email_envelope(task, company)
    body = _strip_signoff(_clean_email_text(task.get("draft") or ""))
    sig = (env.get("signature") or "").strip()
    if sig:
        body = body + "\n\n" + sig
    body += _inquiry_reference_block(task)[0]                 # quote the original enquiry AFTER the signature
    return body


# ---- HTML email (so the footer logo + formatting render) ----

LOGO_PATH = os.environ.get("CORTEX_TAB_LOGO", "/opt/cortex/assets/tabscanner-logo.png")


def _logo_path(company: dict | None) -> str | None:
    """The local logo file for a company's email signature (attached inline via cid). Per-company file at
    /opt/cortex/assets/<slug>-logo.png; Tabscanner keeps its legacy env override + filename. The file should
    be the brand's LIGHT-BACKGROUND logo (sigs render on white), sourced from the company's Drive asset folder."""
    slug = (company or {}).get("slug") or ""
    candidates = []
    if slug == "tabscanner":
        env = os.environ.get("CORTEX_TAB_LOGO")
        if env:
            candidates.append(env)
        candidates.append("/opt/cortex/assets/tabscanner-logo.png")
    if slug:
        candidates.append(f"/opt/cortex/assets/{slug}-logo.png")
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return None


def _linkify(s: str) -> str:
    """URLs in an outgoing email become links. Trailing punctuation is NOT part of the link (13 Oct 2026: card 1208's
    'already shared (https://meet.google.com/ert-wnwx-cah).' linked to '...cah).', a dead Meet link for the client).
    A closing bracket stays in the URL only when the URL itself opened one (Wikipedia-style links)."""
    def _one(m):
        url, tail = m.group(1), ""
        while url and url[-1] in ".,;:!?)]'\"":
            if url[-1] == ")" and url.count("(") >= url.count(")"):
                break
            tail = url[-1] + tail
            url = url[:-1]
        return f'<a href="{url}" style="color:#1E9BD7">{url}</a>{tail}'
    return re.sub(r"(https?://[^\s<]+)", _one, s)


def _body_to_html(text: str) -> str:
    blocks = []
    for para in re.split(r"\n\s*\n", (text or "").strip()):
        lines = [ln for ln in para.split("\n")]
        real = [ln for ln in lines if ln.strip()]
        if real and all(ln.lstrip().startswith("- ") for ln in real):
            items = "".join(f"<li style='margin:0 0 4px 0'>{_linkify(_html.escape(ln.lstrip()[2:]))}</li>"
                             for ln in real)
            blocks.append(f"<ul style='margin:0 0 14px 0;padding-left:20px'>{items}</ul>")
        else:
            blocks.append("<p style='margin:0 0 14px 0'>"
                          + "<br>".join(_linkify(_html.escape(ln)) for ln in lines) + "</p>")
    return "".join(blocks)   # no stray newlines between tags (would show as gaps in a pre-wrap context)


def _signature_html(plain_sig: str, logo_src: str | None, alt: str = "") -> str:
    lines = (plain_sig or "").split("\n")
    while lines and (not lines[0].strip()
                     or re.match(r"(?i)^(best regards|kind regards|regards|thanks)[,.]?$", lines[0].strip())):
        lines.pop(0)
    rows, first = [], True
    for ln in lines:
        if not ln.strip():
            continue
        cell = _linkify(_html.escape(ln))
        rows.append(f"<strong>{cell}</strong>" if first else cell)
        first = False
    logo = (f"<img src='{logo_src}' alt='{_html.escape(alt)}' width='150' "
            "style='display:block;border:0;margin:0 0 10px 0'>") if logo_src else ""
    return ("<div style='margin-top:20px;font-family:Arial,Helvetica,sans-serif;font-size:13px;"
            "color:#0A1828;line-height:1.55'><p style='margin:0 0 14px 0'>Best regards,</p>"
            f"{logo}{'<br>'.join(rows)}</div>")


def compose_reply_html(task: dict, company: dict, for_preview: bool = False) -> dict:
    """Returns {plain, html, inline} — the multipart email. For preview the logo is a data-URI (renders in
    the browser); for the real send it's a cid inline image."""
    env = _email_envelope(task, company)
    clean = _strip_signoff(_clean_email_text(task.get("draft") or ""))
    ref_html = _inquiry_reference_block(task)[1]              # original enquiry, quoted after the signature
    sig_html = (env.get("signature_html") or "").strip()
    if sig_html:
        # Stored rich-HTML signature (its logo is referenced by a public URL) — render it verbatim
        # after the body. No cid attachment needed; the same markup renders in the cockpit preview.
        html_body = ("<div style='font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#0A1828;"
                     f"line-height:1.6'>{_body_to_html(clean)}"
                     f"<div style='margin-top:20px'><p style='margin:0 0 14px 0'>Best regards,</p>{sig_html}</div>"
                     f"{ref_html}</div>")
        return {"plain": compose_reply_body(task, company), "html": html_body, "inline": []}
    plain_sig = (env.get("signature") or "").strip()
    logo_file = _logo_path(company)
    logo_src, inline = None, []
    if logo_file:
        if for_preview:
            logo_src = "data:image/png;base64," + _b64.b64encode(open(logo_file, "rb").read()).decode()
        else:
            cid = re.sub(r"[^a-z0-9]", "", (company or {}).get("slug") or "company") + "logo"
            logo_src, inline = f"cid:{cid}", [(cid, logo_file)]
    html_body = ("<div style='font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#0A1828;"
                 f"line-height:1.6'>{_body_to_html(clean)}{_signature_html(plain_sig, logo_src, (company or {}).get('name') or '')}"
                 f"{ref_html}</div>")
    return {"plain": compose_reply_body(task, company), "html": html_body, "inline": inline}


# THE EMAIL IS WHAT HE APPROVES, SO THE EMAIL DECIDES THE INVITE (card 1365, 20 Oct 2026). Ahmed's RFQ named the
# shoot's own date and time (Wed 21 Oct, 11:00 to 12:00); the client-slot reader took it for a meeting he proposed and
# a guest-less Meet was booked at draft time. The owner then turned the card into a decline, the booking stayed on the
# request, and approving the decline invited Ahmed and Anas to a Meet the email never mentioned. A meeting rides on
# an email only when the email being sent carries it: its Meet link, or its clock time together with its day.
_MONTH3 = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def _email_carries_meeting(body: str, mt: dict) -> bool:
    if not mt or not (body or "").strip():
        return False
    b = body or ""
    if mt.get("meet") and mt["meet"] in b:
        return True
    try:
        start = datetime.fromisoformat(str(mt.get("start")))
    except Exception:  # noqa: BLE001
        return False
    for dt in (start, start.astimezone(_GST)):      # the time as the email states it, or in Dubai time
        h, m = dt.hour, dt.minute
        h12, ap = (h % 12 or 12), ("p" if h >= 12 else "a")
        clock = [rf"\b0?{h}[:.]{m:02d}\b", rf"\b{h12}[:.]{m:02d}\s*{ap}\.?\s*m\b"]
        if m == 0:
            clock.append(rf"\b{h12}\s*{ap}\.?\s*m\b")
        if not any(re.search(c, b, re.I) for c in clock):
            continue
        wd = dt.strftime("%A").lower()
        mon = _MONTH3[dt.month - 1]
        day = [rf"\b{wd[:3]}(?:{wd[3:]})?\b", rf"\b{dt.day}(?:st|nd|rd|th)?\s+{mon}", rf"\b{mon}[a-z]*\.?\s+{dt.day}\b"]
        _today = datetime.now(dt.tzinfo).date()
        if dt.date() == _today:
            day.append(r"\btoday\b|\bthis (?:morning|afternoon|evening)\b|\btonight\b")
        elif (dt.date() - _today).days == 1:
            day.append(r"\btomorrow\b")
        if any(re.search(d, b, re.I) for d in day):
            return True
    return False


def _invite_guests(env: dict) -> list:
    """Everyone outside our own domains on the email's To and cc lines: who an invite would go to."""
    from .identity import OWN_COMPANY_DOMAINS
    _g = [a.lower().strip(".") for a in re.findall(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}",
                                                    f"{env.get('to') or ''} {env.get('cc') or ''}")]
    return list(dict.fromkeys(g for g in _g if g.split("@")[-1] not in OWN_COMPANY_DOMAINS))


def _delete_own_event(task: dict, company: dict | None, mt: dict) -> None:
    """A card may only delete an event IT created. Two guards, both learned the hard way on 1 Sep 2026:
    dismissing the ECBD pre-meeting BRIEF deleted the real client meeting it was briefing, because the
    brief card carries the same `meeting` block and this code only asked "is there an event_id?".
      1. only a card whose own draft pre-booked a guest-less slot owns that event
      2. never delete an event that has GUESTS on it, whatever the card thinks: Google emails them a
         cancellation, and the client is left believing the meeting is off (Sunwoo Yoo was)"""
    if mt.get("event_id") and not mt.get("invited") and task.get("kind") in EMAIL_RENDER_KINDS:
        try:
            from . import calendar as gcal
            cal_co = mt.get("calendar") or (company or {}).get("slug") or "sensa"
            if gcal.event_has_guests(cal_co, mt["event_id"]):
                print(f"[meeting] task {task['id']}: event {mt['event_id']} has guests, NOT deleted", flush=True)
            else:
                gcal.delete_event(cal_co, mt["event_id"])
        except Exception as _de:  # noqa: BLE001
            print(f"[meeting] task {task['id']}: event delete skipped: {_de}", flush=True)


def drop_meeting(task_id: int, why: str, actor: str = "owner") -> dict:
    """Take the meeting off an email card: nobody is invited, the guest-less slot Cortex booked is removed, and the
    card is marked so no reader stamps one back on it (request.meeting_off). The record stays as meeting_dropped."""
    t = store.get_task(task_id)
    if not t:
        return {"ok": False, "error": "card not found"}
    req = dict(t.get("request") or {})
    mt = req.get("meeting") or {}
    if not mt:
        return {"ok": True, "note": "No meeting on this card."}
    if mt.get("invited"):
        return {"ok": False, "error": "The invite has already gone out; change it on the calendar."}
    _delete_own_event(t, store.get_company(t["company_id"]), mt)
    req.pop("meeting", None)
    req["meeting_off"] = True
    req["meeting_dropped"] = {**mt, "why": why, "by": actor, "at": datetime.now(timezone.utc).isoformat()}
    store.update_task(task_id, request=req)
    print(f"[meeting] task {task_id}: meeting removed ({why})", flush=True)
    return {"ok": True, "note": "Meeting removed: nobody will be invited."}


def _send_email_reply(task: dict, skill: dict, company: dict, actor: str, auto: bool) -> dict:
    if db.setting_get("email_sending_paused"):   # global kill-switch — keep the card, don't send
        store.update_task(task["id"], status="awaiting_approval")
        return {"blocked": True, "error": "Email sending is PAUSED. Resume it to send this reply."}
    # SAFETY (audit F2): claim the card ATOMICALLY before any side effect. Compare-and-swap means a
    # double-tap, a second device, or a concurrent supersede can never produce two sends of one card;
    # a crash mid-send leaves it stuck in 'sending' (alerted, never re-approvable) instead of duplicated.
    claimed = db.execute("update tasks set status='sending', updated_at=now() where id=%s and "
                         "status in ('awaiting_approval','awaiting_correction','new') returning id",
                         (task["id"],))
    if not claimed:
        return {"blocked": True, "error": "This card was already handled or just changed — reload it."}
    task = store.get_task(task["id"]) or task     # re-read: send exactly what the DB holds NOW
    if not re.sub(r"\s+", "", task.get("draft") or ""):
        # the last line of defence behind the approval gate: an empty body never leaves, whatever path
        # reached this function. The card is released back to the owner, not left stuck in 'sending'.
        store.update_task(task["id"], status="awaiting_correction")
        return {"blocked": True, "error": "Refusing to send: the email body is empty. Nothing went out."}
    env = _email_envelope(task, company)
    mt = (task.get("request") or {}).get("meeting")
    if mt and not mt.get("event_id") and not _email_carries_meeting(task.get("draft") or "", mt):
        drop_meeting(task["id"], "the email being sent does not carry this meeting", actor)
        task = store.get_task(task["id"]) or task
        mt = None
    if mt and not mt.get("event_id"):   # confirmed slot -> the event + Meet room must exist (still guest-less)
        from . import calendar as gcal
        _slug = (company or {}).get("slug") or ""
        cal_co = mt.get("calendar") or _slug
        if not db.setting_get(f"calendar_refresh_token:{cal_co}"):
            # NO CALENDAR IS NOT A REASON TO HOLD AN EMAIL (owner, 24 Sep 2026: "I'm not even going to use the
            # calendar, I was going to give her a call"). SkyVision has none; card 899 was blocked at send. The
            # email goes; the owner is told the slot is in his hands; never another brand's calendar.
            notifications.notify(f"{(company or {}).get('name')}: meeting on card #{task['id']} not booked",
                                 f"No calendar is connected for {(company or {}).get('name')}, so the slot in this "
                                 "email is not on any calendar. Put it in your diary yourself, or connect a calendar.",
                                 priority="high", category="reminder", company_id=task.get("company_id"),
                                 target_type="task", target_id=str(task["id"]))
            mt = None
        try:
            if not mt:
                raise _NoBooking()
            ev = gcal.create_event(cal_co, start=datetime.fromisoformat(mt["start"]),
                                   minutes=int(mt.get("minutes") or 30),
                                   summary=mt.get("summary") or "Call",
                                   description=f"Booked via Cortex approval (task #{task['id']}).", meet=True)
        except _NoBooking:
            pass
        except Exception as ex:  # noqa: BLE001 — never send an email promising a meeting we failed to book
            store.update_task(task["id"], status="awaiting_approval")
            return {"blocked": True, "error": f"Couldn't book the calendar/Meet: {ex}. Nothing was sent — approve again to retry."}
        if mt:
            mt = {**mt, "event_id": ev.get("id"), "meet": ev.get("meet") or "", "calendar": cal_co}
            task = dict(task)
            task["request"] = {**(task.get("request") or {}), "meeting": mt}
            if mt.get("meet") and mt["meet"] not in (task.get("draft") or ""):
                task["draft"] = (task.get("draft") or "").rstrip() + f"\n\nGoogle Meet: {mt['meet']}"
            store.update_task(task["id"], request=task["request"], draft=task["draft"])
    c = compose_reply_html(task, company, for_preview=False)
    req = task.get("request") or {}
    files = list(req.get("attachments") or [])            # outbound drafts carry real file attachments
    file_names = list(req.get("attachment_names") or [])  # ...with their original filenames
    if _context_only(req):   # a file he shared for Cortex to READ never leaves on the email (card 1875)
        files, file_names = [], []
    _xl = [n for n in list(file_names) + [str(r.get("filename") or "") for r in (req.get("attach_docs") or [])]
           if documents.SPREADSHEET.search(n or "")]
    if _xl:     # we never share spreadsheets (owner, 20 Oct 2026): the last line, whatever path put one on the card
        raise RuntimeError(f"'{_xl[0]}' is a spreadsheet, and we never share spreadsheets. Swap it for the PDF. "
                           "Nothing was sent.")
    for ref in (req.get("attach_docs") or []):            # library documents referenced by id -> real files
        doc = documents.get(int(ref.get("id", 0)), company_id=task.get("company_id"))
        if not doc:
            raise RuntimeError(f"attached document #{ref.get('id')} not found — remove it from the card")
        if (doc.get("kind") or "") in documents.PRIVATE_KINDS:   # the transcript record never leaves (18 Oct 2026)
            raise RuntimeError(f"'{doc['filename']}' is the internal meeting record and is never sent; attach the "
                               "meeting notes summary instead. Nothing was sent.")
        # APPROVAL PIN: Drive is the source of truth, so the canonical file can change between the
        # owner approving and this send. If it did, STOP - he must never send a document he did not
        # read (owner design, 31 Aug). The pin is taken when the document is put on the card.
        if ref.get("pin_md5"):
            st = documents.drive_state(doc)
            if st is None:
                raise RuntimeError(f"'{doc['filename']}' is no longer readable in Drive (moved, renamed "
                                   "or deleted) — nothing was sent. Re-attach the correct file.")
            if st.get("md5") and st["md5"] != ref["pin_md5"]:
                raise RuntimeError(f"'{doc['filename']}' has CHANGED in Drive since you approved this "
                                   "card — nothing was sent. Open it, check it, and re-attach.")
        files.append(f"data:{doc['mime']};base64," + _b64.b64encode(documents.read_bytes(doc)).decode())
        file_names.append(doc["filename"])
    files, file_names = (files or None), (file_names or None)
    # per-company send: a brand with its own project sends from its OWN mailbox/client (else Tabscanner legacy)
    slug = (company or {}).get("slug")
    send_company = _inbox_client_company(slug) if slug else None
    send_rt_key, from_addr = None, env["from"]
    _mrt = (task.get("request") or {}).get("mailbox_rt")
    if not (_mrt and db.setting_get(_mrt)) and from_addr:
        # A NAMED SENDER SENDS FROM THEIR OWN MAILBOX (17 Sep 2026). Card 711 carried from=rashad@ and no
        # mailbox token; the fallback below is the company send account (gino@), and Gmail sends as the
        # account owner whatever the From header says: Maricris got "Gino Palmes" over Rashad's signature.
        _own = _rt_for_sender(company, from_addr.split("<")[-1].strip(" <>"))
        if _own and db.setting_get(_own):
            _mrt = _own
        else:
            _sa = str(db.setting_get(f"gmail_send_account:{slug}") or "").strip('" ').lower()
            if from_addr.split("<")[-1].strip(" <>").lower() not in ("", _sa):
                store.update_task(task["id"], status="awaiting_approval")
                return {"blocked": True,
                        "error": f"This email is written as {from_addr}, but no connected mailbox can send as "
                                 f"that address, and sending it from {_sa or 'the company mailbox'} would "
                                 "put another name on it. Nothing was sent. Change the sender on the card, "
                                 "or connect that mailbox."}
    if _mrt and db.setting_get(_mrt):          # reply goes out from the mailbox that received the email
        send_rt_key = _mrt
    elif send_company:
        # per-company send ONLY if that brand actually has its own mailbox token; otherwise fall back to the
        # legacy global send mailbox (e.g. Tabscanner has its own OAuth client file but sends via the shared
        # gmail_send_refresh_token / read inbox — never 500 just because the :slug token was never minted).
        if db.setting_get(f"gmail_send_refresh_token:{slug}"):
            send_rt_key = f"gmail_send_refresh_token:{slug}"
        elif db.setting_get(f"gmail_refresh_token:{slug}"):
            send_rt_key = f"gmail_refresh_token:{slug}"
        if send_rt_key:
            from_addr = from_addr or db.setting_get(f"gmail_send_account:{slug}") or db.setting_get(f"gmail_account:{slug}")
        else:
            send_company = None     # no brand token -> legacy global path (_send_token uses gmail_send_refresh_token)
    th = req.get("thread") or {}               # continue THEIR Gmail thread (threadId + reply headers)
    if not th.get("id") and th.get("msg_id") and send_rt_key:
        # a thread picked by its reply headers alone: file it on the SENDING mailbox's own copy of the conversation
        # too, so it stays one thread in our Gmail as well as the client's (thread picker, 20 Nov 2026)
        _tid = threads._thread_in_mailbox(send_rt_key, th["msg_id"], send_company)
        if _tid:
            th = {**th, "id": _tid}
    try:
        res = gmail.send_message(env["to"], env["subject"], c["plain"], from_addr=from_addr, cc=env["cc"],
                                 html=c["html"], inline_images=c["inline"], bcc=env.get("bcc"),
                                 files=files, file_names=file_names, company=send_company, send_rt_key=send_rt_key,
                                 thread_id=th.get("id") or None, in_reply_to=th.get("msg_id") or None,
                                 references=th.get("references") or None)
    except Exception as ex:  # noqa: BLE001 — the send did NOT happen: release the claim so a retry is safe
        store.update_task(task["id"], status="awaiting_approval")
        return {"blocked": True, "error": f"Send failed, nothing went out: {ex}"}
    try:
        crm.log_event(env["to"], "email_sent", f"Email sent: {env['subject']}", company.get("slug"))
    except Exception:  # noqa: BLE001 — CRM history must never block the send
        pass
    try:   # our reply went out -> a PAUSED auto cadence on this deal re-arms at its normal gap
        did = (task.get("request") or {}).get("deal_id") or task.get("deal_id")
        if did:
            crm.resume_followups(int(did))
    except Exception:  # noqa: BLE001 — cadence bookkeeping must never block the send
        pass
    try:   # the guest joins the calendar event only AFTER the email genuinely went — never an invite
        # for an unsent mail (a blocked approve once invited Sunwoo to a meeting the email never confirmed)
        mt2 = (task.get("request") or {}).get("meeting")
        if mt2 and mt2.get("event_id") and not mt2.get("invited") and not _email_carries_meeting(c["plain"], mt2):
            drop_meeting(task["id"], "the email that went out does not carry this meeting", actor)
            mt2 = None
        if mt2 and mt2.get("event_id") and not mt2.get("in_person"):   # in person: on our calendar, no invite
            # EVERYONE ON THE EMAIL IS ON THE INVITE (24 Sep 2026): Farheen asked to add Sarah Shaikh to the
            # meeting invite (card 904); the reply promised it, and only the To recipient was ever added. Every
            # external address on this email's To and cc lines joins the event (merged, never replacing).
            from . import calendar as gcal
            _cal = mt2.get("calendar") or (company or {}).get("slug") or "sensa"
            _guests = _invite_guests(env)
            _done = {g.lower() for g in (mt2.get("guests") or [])}
            if mt2.get("invited") and env.get("to"):
                _done.add(env["to"].lower())
            _added = []
            for g in _guests:
                if g not in _done:
                    gcal.add_attendee(_cal, mt2["event_id"], g)
                    _added.append(g)
            if _added or not mt2.get("invited"):
                store.update_task(task["id"], request={**(task.get("request") or {}),
                                                       "meeting": {**mt2, "invited": True,
                                                                   "guests": sorted(_done | set(_added))}})
    except Exception as ex:  # noqa: BLE001 — the email is already sent; surface the invite failure instead
        notifications.notify(f"Email sent, but adding {env['to']} to the calendar event failed: {ex}. "
                             "Add them by hand on the calendar.", "Meeting invite", category="reminder",
                             company_id=task.get("company_id"))
    store.update_task(task["id"], status="done")
    store.log_decision(task["id"], skill["id"], actor, "send",
                       snapshot={"to": env["to"], "cc": env["cc"], "bcc": env.get("bcc"),
                                 "from": env["from"], "subject": env["subject"], "gmail_id": res.get("id")})
    try:   # pipeline loop: log the send on the deal timeline + track the promises this email makes
        pipeline.record_send(task, env, company)
        threading.Thread(target=_rejudge_pending_replies, args=(dict(task), dict(env), dict(company or {})),
                         daemon=True).start()
        # "close it once this goes" (owner, 19 Sep 2026: the Pyxis decline): an email card may carry the stage
        # its deal moves to WHEN IT IS SENT, so a decline closes the opportunity only if it really went out
        _oss = ((task.get("request") or {}).get("on_sent_stage") or "").strip()
        _odid = (task.get("request") or {}).get("deal_id") or task.get("deal_id")
        if _oss in crm.DEAL_STAGES and _odid:
            crm.set_project_stage(int(_odid), _oss, actor="owner")
            pipeline.log_deal(int(_odid), "note", f"Moved to {_oss} on the send of card {task['id']}"
                              + (f": {(task.get('request') or {}).get('on_sent_note')}" if (task.get("request") or {}).get("on_sent_note") else "."))
        _proforma_sent(task)     # a pro forma went out: marked sent, payment follow-up clock armed
        _tax_invoice_sent(task)  # a tax invoice went out: marked sent on its record
        # a proposal card whose deck just went out is finished: close it (it stayed open for revisions)
        _sent_ids = [int(a.get("id")) for a in ((task.get("request") or {}).get("attach_docs") or []) if a.get("id")]
        if _sent_ids:
            db.execute("update tasks set status='done', updated_at=now() where kind='content' and "
                       "request->>'kind' in ('proposal','creative_proposal') and status='awaiting_approval' and exists (select 1 from "
                       "jsonb_array_elements(request->'attach_docs') a where (a->>'id')::int = any(%s))",
                       (_sent_ids,))
    except Exception:  # noqa: BLE001 — timeline bookkeeping must never block the send
        pass
    # pre-qualification chase clock: a reply to a FUNNEL LEAD (came via intake, qual:email exists) that is NOT an
    # opportunity chase (no deal_id) -> (re)arm the silence chase, so a lead who then goes quiet gets followed up.
    # ONE CHASE SYSTEM (13 Oct 2026): a qualified funnel lead we have just answered becomes an opportunity, and the
    # deal cadence (with every check it carries) does the chasing. The separate silence-chase list is retired.
    try:
        to = (env.get("to") or "").lower()
        q = db.setting_get(f"qual:email:{to}") if to else None
        if q and q.get("company_id") == company["id"] and not req.get("deal_id") \
                and not crm.active_deals_for_email(to, company.get("slug")):
            opp = crm.auto_opportunity(to, company.get("slug"), q, req.get("inquiry") or {})
            if opp:
                pipeline.log_deal(int(opp["id"]), "email_out", f"sent (Cortex-approved) to {to}: "
                                  f"{(env.get('subject') or '')[:120]}", ref=str(res.get("id") or ""))
                crm.touch_followups(int(opp["id"]))
                _notify_new_opportunity(company, opp, "qualified lead answered")
                _start_touch(company, opp["id"], to, req.get("inquiry") or {}, [], "Enquiry")
    except Exception as _oe:  # noqa: BLE001
        print(f"[lead-opp] {type(_oe).__name__}: {_oe}", flush=True)
    if auto:
        tg.send(f"[{company['name']} · {skill['name']}] auto-sent a reply to {env['to']}. #{task['id']} done.")
    return {"sent_to": env["to"], "id": res.get("id")}


def _blog_buttons(task_id: int) -> list[list[dict]]:
    return [[tg.button("✅ Publish live", f"ap:{task_id}"),
             tg.button("✎ Correct", f"co:{task_id}"),
             tg.button("✗ Discard", f"sk:{task_id}")]]


def _site_for(task: dict, company: dict):
    """Return a WordPress connection if this task should publish, else None."""
    if task["kind"] != "blog":
        return None
    return wp.for_company(company)


# ---------- task processing ----------

# THE SLOW LANE (14 Sep 2026): long-form generation runs OFF the main loop. The loop is single-threaded and
# drafted every new card before it polled mail, so a run of FilmSpoke blog drafts (a couple of minutes each,
# retried at 24k tokens) held the inbox sweep for 20+ minutes: Honor's email asking for the proposal as a PPT
# sat unseen, and two client replies waited to be drafted. Emails and every other card stay on the loop; these
# kinds drain one at a time on their own thread, the same way the newsletter drip already runs on its own.
_SLOW_KINDS = ("blog", "blog_menu", "newsletter_idea", "seo_report", "ppc_report")
_slow_thread = None


def _start_slow_lane() -> None:
    global _slow_thread
    if _slow_thread is not None and _slow_thread.is_alive():
        return

    def _drain() -> None:
        tried: set = set()
        while True:
            nxt = [t for t in store.tasks_by_status("new") if t["kind"] in _SLOW_KINDS and t["id"] not in tried]
            if not nxt:
                return
            tried.add(nxt[0]["id"])          # a card that somehow stays 'new' is never retried in a tight loop
            print(f"[slow-lane] {nxt[0]['kind']} #{nxt[0]['id']}", flush=True)
            _process_task(nxt[0])

    _slow_thread = threading.Thread(target=_drain, name="cortex-slow-lane", daemon=True)
    _slow_thread.start()


def process_new_tasks() -> None:
    queued = store.tasks_by_status("new")
    for task in queued:
        if task["kind"] not in _SLOW_KINDS:
            _process_task(task)
    if any(t["kind"] in _SLOW_KINDS for t in queued):
        _start_slow_lane()


def _process_task(task: dict) -> None:
    try:
        _run_task(task)
    except provider.EmptyCompletion as e:
        # The model wrote nothing even after the retry with headroom. That must NOT become a silent
        # 'failed' row the owner never sees (failed cards are not in the Inbox): the card stays in the
        # Inbox, empty and unsendable - the approval gate blocks an empty body - with the reason on it.
        store.update_task(task["id"], status="awaiting_correction", draft="",
                          manager={"verdict": "escalate", "escalate": True, "aligned": False,
                                   "confidence": "low", "issues": [str(e)], "rule_refs": [],
                                   "summary": "Cortex could not write this draft - ask it to redraft."})
        notifications.notify(f"Card #{task['id']}: Cortex could not write the draft",
                             "The model ran out of room before writing anything, even with extra room "
                             "on the retry. The card is in your Inbox, empty and blocked from sending. "
                             "Ask Cortex to redraft it.",
                             category="approval", company_id=task.get("company_id"),
                             target_type="task", target_id=str(task["id"]),
                             dedup_key=f"emptydraft:{task['id']}")
    except Exception as e:  # noqa: BLE001
        # A FAILED DRAFT IS NEVER SILENT (13 Oct 2026): card 1200, an automatic chase to Heidar, failed while drafting;
        # the reason went only to Telegram and a 'failed' card is not in the Inbox, so the chase simply vanished. An
        # email card stays in the Inbox, empty and unsendable, with the reason; any card raises a notice.
        why = f"{type(e).__name__}: {str(e)[:200]}"
        print(f"[draft] task {task['id']} failed: {why}", flush=True)
        if task.get("kind") in EMAIL_RENDER_KINDS:
            store.update_task(task["id"], status="awaiting_correction", draft="",
                              manager={"verdict": "escalate", "escalate": True, "aligned": False, "confidence": "low",
                                       "issues": [why], "rule_refs": [],
                                       "summary": "Cortex could not write this draft (" + why[:120] + "). Ask it to redraft."})
        else:
            store.update_task(task["id"], status="failed", last_status=why[:120])
        notifications.notify(f"Card #{task['id']}: the draft failed", why, priority="high", category="approval",
                             company_id=task.get("company_id"), target_type="task", target_id=str(task["id"]),
                             dedup_key=f"draftfail:{task['id']}")
        tg.send(f"Task #{task['id']} failed: {e}")


def _push_approval(task: dict, skill: dict, company: dict) -> None:
    """Instant lock-screen ping that something needs the owner's yes. No extra Inbox row — the task IS the
    card (no-mirror rule); this is just the push."""
    try:
        label = (task.get("title") or (task.get("request") or {}).get("title")
                 or (skill.get("name") if skill else None) or task.get("kind") or "a task")
        notifications.push_only("Needs your yes", f"{company['name']}: {str(label)[:80]}",
                                url="/", category="approval")
    except Exception:  # noqa: BLE001
        pass


def _run_task(task: dict) -> None:
    skill = store.get_skill(task["skill_id"])
    company = store.get_company(task["company_id"])
    if task["kind"] in ("seo_report", "ppc_report"):   # a scheduled report instance — generate it, don't worker-draft it
        store.update_task(task["id"], status="drafting")
        _run_report_task(task)
        return
    if task["kind"] == "newsletter_scheduled":   # a scheduled newsletter's 1st-of-month arrived
        _run_newsletter_scheduled_task(task, skill, company)
        return
    if task["kind"] == "blog_scheduled":   # a queued blog's publishing day arrived -> publish it live
        _run_blog_scheduled_task(task, skill, company)
        return
    if not skill:   # e.g. an action reminder pointed at a skill that doesn't exist — fail cleanly
        store.update_task(task["id"], status="failed",
                          manager={"summary": "No valid skill assigned — nothing drafted.", "aligned": False})
        tg.send(f"Task #{task['id']} couldn't run: no valid skill assigned.")
        return
    store.update_task(task["id"], status="drafting")

    if task["kind"] == "blog":   # a blog request -> IDEATION: propose readable concept(s) to approve first
        _run_blog_ideation(task, skill, company)   # NO HTML built/staged yet; the build happens on approval
        return
    if task["kind"] == "blog_menu":   # the refill menu: N concepts to pick from; picks become blog cards
        _run_blog_menu(task, skill, company)
        return
    if task["kind"] == "newsletter_idea":   # a newsletter request -> plain-text IDEA card; HTML only on approval
        _run_newsletter_ideation(task, skill, company)
        return

    if task["kind"] == "supersearch_plan" and not (task.get("request") or {}).get("brief_built"):
        # THE FACTS ARE READ LIVE when the month's card runs (credits, searches already run, CRM pools), never
        # carried on the recurring template, so the plan is written from this month's numbers.
        from . import instantly
        _rq = {**(task.get("request") or {}), "brief": instantly.supersearch_brief(company), "brief_built": True}
        task = store.update_task(task["id"], request=_rq,
                                 title=f"Super Search plan: {company['name']}, {datetime.now(_GST):%B %Y}")
    dreq = _request_for_draft(task)   # inbound attachment refs -> data: URLs, drafter's eyes only
    draft = worker.draft(skill, company, dreq)
    if task["kind"] == "supersearch_plan":   # what each search would really find, counted by Instantly (free)
        try:
            from . import instantly
            draft = instantly.stamp_counts(draft, company)
        except Exception as _sc:  # noqa: BLE001
            print(f"[supersearch] count stamp: {type(_sc).__name__}: {_sc}", flush=True)
    if task.get("kind") in ("email_reply", "email_draft"):
        draft = _ensure_clean_email(skill, company, dreq, draft)
        # CAUGHT AT DRAFT TIME, NOT AT APPROVAL. This check is deterministic, so there is no reason for
        # a draft written as the wrong person to reach the Inbox at all: fix it here, once. The approval
        # gate keeps the same check as a backstop for anything that slips past.
        _mm = _identity_mismatch(draft, (dreq.get("from_email") or ""), company)
        if _mm:
            print(f"[identity] task {task['id']}: {_mm}", flush=True)
            draft = _ensure_clean_email(skill, company, dreq,
                                        worker.draft(skill, company, dreq, manager_feedback=[_mm]))
    verdict = manager.check(skill, company, draft, dreq)   # the Manager judges the SAME evidence the worker saw
    if not verdict["aligned"] and verdict["issues"]:
        draft = worker.draft(skill, company, dreq, manager_feedback=verdict["issues"])
        verdict = manager.check(skill, company, draft, dreq)

    task = store.update_task(task["id"], draft=draft, manager=verdict, attempts=task["attempts"] + 1)
    if _maybe_no_reply(task, draft, skill):   # the drafter judged that NO reply should go out
        return
    _maybe_extract_meeting(task, draft)   # a confirmed slot in the draft -> calendar+Meet booked on approval
    if any(str(m).startswith("waiting_email") for m in ((task.get("request") or {}).get("context_manifest") or [])):
        _to = ((task.get("request") or {}).get("inquiry") or {}).get("email") or ""
        threading.Thread(target=_rejudge_pending_replies, args=(dict(task), {"to": _to}, dict(company or {})),
                         daemon=True).start()
    # BOOK IT NOW, NOT AT SEND. Extraction alone only stamps the slot; booking used to happen at send,
    # by which point the body was already written and the drafter had no link to offer - so it wrote
    # "I will send the link separately" and the send tacked a bare Meet URL on the end (card 422,
    # 1 Sep 2026). Booking here means the drafter is served the REAL link (worker puts it in front of
    # it) and writes the email around it. Redraft once, and only when the link is genuinely missing.
    if task.get("kind") in EMAIL_RENDER_KINDS:
        _booked = _prebook_meeting(store.get_task(task["id"]))
        _link = (((_booked or {}).get("request") or {}).get("meeting") or {}).get("meet") or ""
        if _link and _link not in (draft or ""):
            task = _booked
            draft = worker.draft(skill, company, _request_for_draft(task))
            draft = _ensure_clean_email(skill, company, _request_for_draft(task), draft)
            verdict = manager.check(skill, company, draft, _request_for_draft(task))
            task = store.update_task(task["id"], draft=draft, manager=verdict)

    # Earned autonomy + escalation valve: even on an auto lane, the Manager's verdict must be a clean,
    # confident pass. Anything flagged, escalated, or low-confidence still goes to the owner.
    auto_ok = (skill["authority"] == "auto" and skill["stakes"] == "low"
               and not skill["paused"] and task["kind"] not in MONEY_KINDS
               and task["kind"] not in NEVER_AUTO_KINDS
               and kind_class(task["kind"]) == "internal"   # audit F4: outward NEVER auto-runs, full stop
               and verdict.get("aligned") and not verdict.get("escalate"))
    if auto_ok:
        _execute(task, skill, company, actor="cortex", auto=True)
    else:
        preview = _fmt_email(task, skill, company, verdict) if task["kind"] in EMAIL_KINDS \
            else _fmt(task, skill, company, verdict)
        msg = tg.send(preview, _approval_buttons(task["id"]))
        store.update_task(task["id"], status="awaiting_approval", tg_message_id=msg["message_id"])
        _push_approval(task, skill, company)


def _blog_digest_body(company: dict, posts: list[dict]) -> tuple[str, str]:
    n = len(posts)
    subject = f"{company['name']}: {n} blog post{'s' if n != 1 else ''} ready to review"
    lines = [f"Hi,\n\n{n} new {company['name']} blog post{'s are' if n != 1 else ' is'} staged for review. "
             "Click each link below to read the draft (you'll be asked to log in to WordPress first):\n"]
    for i, p in enumerate(posts, 1):
        lines.append(f"{i}. {p['title']}\n   {p.get('preview') or '(no preview link)'}\n")
    lines.append("\nOnce you've had a look, let Rashad know in Cortex so he can approve. Thanks.")
    return subject, "\n".join(lines)


def send_blog_review_digest(company_id: int, posts: list[dict], dry_run: bool = False) -> dict:
    """Email the company's TEST GROUP one digest of staged blog drafts (titles + wp-login preview links),
    via plain Gmail — one message per recipient (the single-send guard forbids fan-out). Used as the
    test-group review step for a batch of blog drafts; the link logs the reviewer into wp-admin then lands
    on the rendered draft."""
    company = store.get_company(company_id)
    group = newsletter.test_group(company_id)
    posts = [p for p in (posts or []) if p.get("title")]
    if not (company and group and posts):
        return {"sent": 0, "reason": "no company / test group / posts"}
    subject, body = _blog_digest_body(company, posts)
    if dry_run:
        return {"dry_run": True, "recipients": [g["email"] for g in group], "subject": subject, "body": body}
    slug = company.get("slug")
    sent = 0
    for g in group:
        try:
            gmail.send_message(g["email"], subject, body, company=slug)
            sent += 1
        except Exception:  # noqa: BLE001
            pass
    tg.send(f"{company['name']}: emailed {sent}/{len(group)} test-group reviewers about "
            f"{len(posts)} staged blog post{'s' if len(posts) != 1 else ''}.")
    return {"sent": sent, "recipients": len(group)}


def _run_blog_ideation(task: dict, skill: dict, company: dict) -> None:
    """IDEATION: turn a blog request into N FULL TEXT DRAFT cards — the whole post written out as readable
    text (no HTML, no images, nothing staged). The owner reads + iterates the WRITING for free; approving a
    draft is what triggers the formatted build (images + WordPress). One draft -> one card; six -> six cards."""
    from . import blog
    req = task.get("request") or {}
    n = max(1, int(req.get("count") or 1))
    drafts = [blog.compose(company["id"], req.get("brief", "")) for _ in range(n)]
    drafts = [c for c in drafts if c and c.get("title")]
    if not drafts:
        store.update_task(task["id"], status="failed", last_status="no blog draft generated")
        tg.send(f"[{company['name']}] couldn't generate a blog draft — try again or give a brief.")
        return
    total = len(drafts)
    # owner-provided images ride the request through every rewrite — losing them here cost task #305 its banner
    keep = ({"attachments": req["attachments"], "attachment_names": req.get("attachment_names") or []}
            if req.get("attachments") else {})
    for i, c in enumerate(drafts, 1):
        c = blog.add_internal_links(company["id"], c)   # weave contextual internal links into the draft (outbound)
        c = blog.add_service_logos(company["id"], c)    # logos for any external services mentioned + link out
        title = (c.get("title") or "Blog draft").strip()
        text = blog.content_text(c)
        body = (f"Draft {i} of {total}\n\n{text}") if total > 1 else text
        if i == 1:   # reuse the original request task for the first draft
            store.update_task(task["id"], kind="blog_idea", title=title, draft=body,
                              request={"brief": req.get("brief", ""), "content": c, **keep},
                              status="awaiting_approval")
            t = store.get_task(task["id"])
        else:
            t = store.create_task(company["id"], skill["id"], "blog_idea",
                                  {"brief": req.get("brief", ""), "content": c, **keep})
            store.update_task(t["id"], title=title, draft=body, status="awaiting_approval")
        _push_approval(t, skill, company)
    tg.send(f"[{company['name']}] {total} blog draft{'s' if total > 1 else ''} ready to read in your Inbox "
            f"(full text). Iterate the writing, then approve to build the formatted post.")


def _run_blog_menu(task: dict, skill: dict, company: dict) -> None:
    """REFILL MENU (owner, 13 Sep 2026): instead of a 'top up the queue' nudge, Cortex proposes a numbered menu
    of concepts across the skill's MENU CATEGORIES (a rule, not code). The owner replies with the numbers he
    wants (card reply, Telegram, or Talk); only those become normal `blog` cards and flow through the
    existing idea -> build -> schedule approvals. Nothing is written or staged until he picks."""
    from . import blog
    req = task.get("request") or {}
    n = int(req.get("count") or db.setting_get("queue_menu_size") or 12)
    options = blog.menu(company["id"], n=n, brief=req.get("brief", ""))
    if not options:
        store.update_task(task["id"], status="failed", last_status="no menu generated")
        tg.send(f"[{company['name']}] couldn't build the blog menu - try again from Talk.")
        return
    need = req.get("need")
    title = f"Blog menu: pick the next {company['name']} posts"
    store.update_task(task["id"], title=title, draft=blog.menu_text(company, options, need=need),
                      request={**req, "options": options}, status="awaiting_approval")
    t = store.get_task(task["id"])
    msg = tg.send(_fmt(t, skill, company, None), _approval_buttons(task["id"]))
    store.update_task(task["id"], tg_message_id=msg["message_id"])
    _push_approval(t, skill, company)


def _menu_parse_picks(text: str, options: list[dict]) -> list[int]:
    """'1, 5 and 7' / '#3' / 'number two' -> [1, 5, 7], limited to numbers that exist on the menu."""
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
             "ten": 10, "eleven": 11, "twelve": 12}
    nums = [int(x) for x in re.findall(r"\d+", text or "")]
    nums += [v for w, v in words.items() if re.search(rf"\b{w}\b", (text or "").lower())]
    valid = {int(o["n"]) for o in options}
    out: list[int] = []
    for k in nums:
        if k in valid and k not in out:
            out.append(k)
    return out


def _menu_build(task: dict, skill: dict, company: dict, picks: list[int], actor: str = "owner") -> dict:
    """Turn the picked menu numbers into normal `blog` cards (one concept each, count=1) and close the menu.
    Each pick starts the existing flow: full-text idea card -> approve & build -> approve & schedule."""
    req = task.get("request") or {}
    options = req.get("options") or []
    by_n = {int(o["n"]): o for o in options}
    chosen = [by_n[k] for k in picks if k in by_n]
    if not chosen:
        store.update_task(task["id"], status="awaiting_approval")   # the card stays open, nothing built
        return {"blocked": True, "error": "Reply with the numbers you want written (for example: 1, 5, 7)."}
    created = []
    for o in chosen:
        brief = (f"{o['title']}\n\n{o['summary']}\n\nCategory: {o.get('category') or 'general'}. "
                 f"Write this exact concept as the post.")
        t = store.create_task(company["id"], skill["id"], "blog", {"brief": brief, "count": 1, "menu_id": task["id"],
                                                                     "menu_n": o["n"]})
        created.append({"id": t["id"], "n": o["n"], "title": o["title"]})
    store.update_task(task["id"], status="done", request={**req, "picked": picks, "created": created})
    store.log_decision(task["id"], skill["id"], actor, "menu_pick", note=", ".join(str(k) for k in picks),
                       snapshot={"created": created})
    names = "; ".join(f"{c['n']}. {c['title']}" for c in created)
    tg.send(f"[{company['name']}] writing {len(created)} post{'s' if len(created) != 1 else ''} from the menu: "
            f"{names}. Full-text drafts land in your Inbox shortly.")
    return {"built_from_menu": len(created), "created": created,
            "sent_to": f"the writer - {len(created)} draft{'s' if len(created) != 1 else ''} will land in your Inbox"}


def menu_reply(task: dict, text: str) -> dict:
    """A reply on a menu card: numbers -> build those; 'more' / 'different' / 'new' -> a fresh menu (the
    unpicked options are not repeated, the exclusions cover what is queued). Never touches the trust streak:
    a menu is a choice, not a Manager-passed draft."""
    skill = store.get_skill(task["skill_id"])
    company = store.get_company(task["company_id"])
    options = (task.get("request") or {}).get("options") or []
    picks = _menu_parse_picks(text, options)
    if picks:
        return _menu_build(task, skill, company, picks)
    if re.search(r"\b(more|different|another|new|again|fresh|other)\b", (text or "").lower()):
        req = {**(task.get("request") or {}), "brief": (text or "").strip()}
        store.update_task(task["id"], request=req, status="drafting")
        _run_blog_menu(store.get_task(task["id"]), skill, company)
        return {"regenerated": True}
    store.update_task(task["id"], status="awaiting_approval")
    return {"blocked": True, "error": "Reply with the numbers you want (for example: 1, 5, 7), or say 'more' for a fresh menu."}


def menu_pick(task_id: int, picks: list[int]) -> dict:
    """Cockpit 'Build selected' on a menu card (POST /api/tasks/{id}/menu-pick)."""
    task, skill, company = _load(task_id)
    if not task or task["kind"] != "blog_menu":
        return {"ok": False, "error": "not a menu card"}
    if task["status"] not in ("awaiting_approval", "awaiting_correction"):
        return {"ok": False, "error": f"menu is '{task['status']}', not open"}
    r = _menu_build(task, skill, company, [int(k) for k in (picks or [])])
    return {"ok": not r.get("blocked"), **r}


def ensure_blog_menu(company_id: int, need: int, reason: str = "refill") -> dict | None:
    """The refill trigger (contentqueue): one OPEN menu per company at a time. If one is open, re-surface it
    (the daily nag becomes a push to the same card); otherwise create a new menu card on the blog skill."""
    company = store.get_company(company_id)
    skill = store.get_skill_by_key(company_id, "content-blog-posts")
    if not (company and skill):
        return None
    open_menu = db.one("select * from tasks where company_id=%s and kind='blog_menu' and status in "
                       "('new','drafting','awaiting_approval','awaiting_correction') order by id desc limit 1",
                       (company_id,))
    if open_menu:
        notifications.push_only("Pick the next posts", f"{company['name']}: the blog menu is waiting for your picks",
                                url="/", category="approval")
        return open_menu
    n = int(db.setting_get("queue_menu_size") or 12)
    return store.create_task(company_id, skill["id"], "blog_menu", {"brief": "", "count": n, "need": need,
                                                                    "reason": reason})


def _run_newsletter_ideation(task: dict, skill: dict, company: dict) -> None:
    """IDEATION for a newsletter request: ONE plain-text idea built from the operator's brief (working subject
    line + angle), rules-aware. Nothing is built or sent here: approving the idea card is what builds the HTML,
    sends the [TEST] issue to the test group and drops the review card. Card 590 (13 Sep 2026) went through the
    generic worker instead and arrived as a full HTML email on a content card - unreadable and off the flow."""
    from . import newsletter
    req = task.get("request") or {}
    idea = newsletter.generate_idea(company["id"], brief=req.get("brief", ""))
    if not (idea or "").strip():
        store.update_task(task["id"], status="failed", last_status="no newsletter idea generated")
        tg.send(f"[{company['name']}] couldn't generate a newsletter idea - try again or give a brief.")
        return
    first = next((ln.strip() for ln in idea.splitlines() if ln.strip()), "Newsletter idea")
    title = re.sub(r"^(working )?subject( line)?\s*[:\-]\s*", "", first, flags=re.I).strip(" *#") or "Newsletter idea"
    store.update_task(task["id"], title=title[:120], draft=idea, status="awaiting_approval")
    _push_approval(store.get_task(task["id"]), skill, company)
    tg.send(f"[{company['name']}] newsletter idea ready in your Inbox. Approve it to build the issue and send "
            f"the [TEST] to your test group.")


def _build_blog_bg(task_id: int) -> None:
    """Run the formatted build OFF the approval request (in a thread), so the concept card leaves the Inbox
    immediately and the review card reappears (via the approval push) only when the post is actually ready."""
    try:
        task = store.get_task(task_id)
        if not task:
            return
        _build_blog_from_concept(task, store.get_skill(task["skill_id"]), store.get_company(task["company_id"]))
    except Exception as e:  # noqa: BLE001 — a build error must not vanish the task silently
        try:
            store.update_task(task_id, status="failed", last_status=f"build error: {e}"[:120])
            tg.send(f"Blog build failed (#{task_id}) — concept kept, nothing sent: {e}")
        except Exception:  # noqa: BLE001
            pass


def _build_blog_from_concept(task: dict, skill: dict, company: dict) -> dict:
    """Approve a blog CONCEPT -> build the formatted post, stage it as a hidden (noindex) WordPress draft, and
    turn THIS card into the 'review the formatted post' card (kind='blog'). The card body stays readable text
    + a preview link to the formatted page — NEVER raw HTML."""
    from . import blog, brand as _brand
    site = wp.for_company(company)
    if not site:
        store.update_task(task["id"], status="failed", last_status="WordPress not connected")
        return {"error": f"WordPress not connected for {company['name']}."}
    req = task.get("request") or {}
    content = req.get("content")
    _tmpl = str((_brand.get_brand_kit(company["id"]) or {}).get("template") or "")
    rich = _tmpl.startswith("dark") or _tmpl == "light-saas"
    if content:   # the APPROVED text: render it + generate images ONCE — do NOT re-compose (what he read = what ships)
        art = blog.build_from_content(company["id"], content, attachments=req.get("attachments"),
                                      attachment_names=req.get("attachment_names"))
        verdict = manager.check(skill, company, f"TITLE: {art['title']}\n\n{art['html']}", {"brief": ""})
    elif rich:    # legacy concept card (no stored content) -> compose from the brief
        art = blog.build(company["id"], req.get("brief", ""))
        verdict = manager.check(skill, company, f"TITLE: {art['title']}\n\n{art['html']}", {"brief": req.get("brief", "")})
    else:
        art = worker.draft_article(skill, company, {"brief": req.get("brief", "")})
        verdict = manager.check(skill, company, f"TITLE: {art['title']}\n\n{art['html']}", {"brief": req.get("brief", "")})
    hero_url = (art.get("images") or {}).get("hero")     # set it as the WP featured image -> the theme banner
    _fi = (art.get("content") or {}).get("featured_image") or art.get("featured_image") or {}
    _cat = ((art.get("content") or {}).get("category") or "").split("·")[0].strip()   # WP category (the kicker)
    post = site.stage_draft(art["title"], art["html"], featured_url=hero_url,
                            featured_alt=(_fi.get("alt") or art["title"]), category=_cat)   # unpublished noindex draft
    db.setting_set(f"wp:{task['id']}", {"post_id": post["id"], "preview": post.get("preview"),
                                        "edit": post.get("edit"), "title": art["title"]})
    # stash the content + image URLs so a REVISION edits this exact post (reusing the same images), never rebuilds
    db.setting_set(f"blog_build:{task['id']}", {"content": art.get("content"), "images": art.get("images")})
    # Inbound links are seeded ONLY on publish (never on a draft URL — that would create dead links). Record the
    # PLAN now as stored knowledge + surface it on the review card so the owner sees what will happen on publish.
    inbound_note = ""
    try:
        plan = blog.seed_inbound_links(company, post["id"], post.get("link") or "", art["title"], dry_run=True)
        if plan:
            db.setting_set(f"inbound_plan:{task['id']}", {"post_id": post["id"], "links": plan})
            inbound_note = ("\n\nOn publish, these existing posts will automatically link back to this one:\n"
                            + "\n".join(f"- {p['title']} (anchor: \"{p['anchor']}\")" for p in plan))
    except Exception:  # noqa: BLE001
        pass
    dek = (art.get("dek") or "").strip() or "The formatted post is ready to review."
    store.update_task(task["id"], kind="blog", title=art["title"],
                      draft=f"{dek}\n\nThe formatted post is staged as a hidden draft. Open the preview link "
                            f"below to review it, then approve to schedule." + inbound_note,
                      manager=verdict, attempts=task["attempts"] + 1, status="awaiting_approval")
    t = store.get_task(task["id"])
    msg = tg.send(_fmt_blog(company, skill, art, verdict, post.get("preview")), _blog_buttons(task["id"]))
    store.update_task(task["id"], tg_message_id=msg["message_id"])
    _push_approval(t, skill, company)   # blog tasks ALWAYS go to the owner — never auto-publish (golden rule)
    # The build only runs on the owner's Cortex approval, so the test-group review email IS authorised — send
    # the company's reviewers the title + preview link (the designed test-group review step). The rule is "no
    # sends from a BUILD/TEST without approval"; a real operator approval through Cortex is that approval.
    try:
        send_blog_review_digest(company["id"], [{"title": art["title"], "preview": post.get("preview")}])
    except Exception:  # noqa: BLE001
        pass
    return {"built": art["title"], "preview": post.get("preview")}


def _execute(task: dict, skill: dict, company: dict, actor: str, auto: bool = False) -> dict:
    if (task.get("request") or {}).get("kind") == "deal_pick":
        return {"blocked": True, "error": "Tap the opportunity on the card, or say which one."}
    # APPROVING A QUOTATION PREP CARD BUILDS THE QUOTATION (owner, 11 Sep 2026). A prep card is kind
    # 'content', which used to fall through to "mark done": the approve button silently threw the prep
    # away. Approved WITHOUT answers, it now builds from the card's own defaults, as the quotation skill's
    # standing rules define them; ANSWERED, the correction path builds it from his words. Either way the
    # result is a quotation card for him to review: nothing is sent.
    if _is_quotation_prep(task):
        # OVERTAKEN PREP CLOSES ITSELF (28 Sep 2026): prep card 951 (a discounted revision for MBK Marine) was approved
        # after Talk had already issued that revision, and built SEN-2026-0029 from its defaults under a NEW number.
        _did0 = (task.get("request") or {}).get("deal_id") or task.get("deal_id")
        _since = db.one("select id, request->>'number' n from tasks where kind='quotation' and deal_id=%s and "
                        "created_at > %s and status not in ('rejected','cancelled') order by id desc limit 1",
                        (_did0, task.get("created_at"))) if _did0 else None
        if _since:
            store.update_task(task["id"], status="done",
                              draft=(task.get("draft") or "") + f"\n\nAlready handled: quotation {_since['n']} was issued "
                                                               f"on card #{_since['id']} after this card was made.")
            return {"approved": True, "note": f"Already handled: quotation {_since['n']} (card #{_since['id']}) was issued "
                                              "since this prep card was made, so nothing new was built."}
        text = ("APPROVED AS-IS: the owner approved this prep card without answering its questions. Build the "
                "quotation from the card's own defaults, exactly as the quotation skill's standing rules "
                "define them.\n\nTHE PREP CARD HE APPROVED:\n" + (task.get("draft") or ""))
        try:
            if _prep_build_quotation(task, skill, company, text):
                return {"built_quotation": True}
            err = "the card has nothing to build a quotation from yet"
        except Exception as _pe:  # noqa: BLE001
            err = f"{type(_pe).__name__}: {_pe}"
        store.update_task(task["id"], status="awaiting_approval")   # never silently closed
        return {"blocked": True, "error": f"Couldn't build the quotation ({err}). The card is still open: "
                                          "answer its questions on the card and it builds from those."}
    # ONE FLOW FOR EVERY PROPOSAL (owner, 25 Sep 2026): read the proposal, revise it by reply, APPROVE it; the
    # quotation comes up as its own card, check it, APPROVE it; the email with both attached is drafted once both
    # are approved, in either order. No second approval on the proposal card, no "mark as seen".
    if task.get("kind") == "quotation":
        return _approve_quotation_card(task, skill, company, actor)
    if (task.get("request") or {}).get("kind") == "storyboard":   # approving closes it; sending is its own email
        from . import storyboard
        store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"version": (task.get("request") or {}).get("version")})
        return storyboard.approve(task, actor)
    if (task.get("request") or {}).get("kind") == "creative_proposal":   # its quotation was issued in the run
        rq = task.get("request") or {}
        if not rq.get("attach_docs"):
            store.update_task(task["id"], status="awaiting_approval")
            return {"blocked": True, "error": "the creative proposal has not finished building yet"}
        store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"version": rq.get("version")})
        if rq.get("set_id"):     # one of several treatments: one email for the set once everything is approved
            from . import creative
            return creative.approve_in_set(task, company, actor)
        if rq.get("quotation_number"):
            return _proposal_approved(task, skill, company, actor, rq["quotation_number"])
        store.update_task(task["id"], status="done", request={**rq, "approved": True})
        return {"approved": True, "note": "Approved. Ask Talk to draft the email and attach the deck."}
    if (task.get("request") or {}).get("kind") == "proposal":   # approving a deck issues its quotation
        return _approve_proposal(task, skill, company, actor)
    _rk = (task.get("request") or {}).get("kind")
    if _rk == "signed_quotation":   # the owner confirms the client signed: Booked, terms recorded, pro forma issued
        return _confirm_signed(task, skill, company, actor)
    if _rk == "proforma":           # approving a pro forma drafts the (owner-only) email that carries it
        return _approve_proforma(task, skill, company, actor)
    if _rk == "tax_invoice":        # likewise a tax invoice
        return _approve_tax_invoice(task, skill, company, actor)
    if (task.get("request") or {}).get("prep_action") == "proforma":   # a stage-playbook invoice card does the work
        return _prep_build_proforma(task, skill, company, actor)
    if task["kind"] in ("newsletter_idea", "newsletter_review", "newsletter_send"):
        # EVERY outward newsletter send (the test send to reviewers, the schedule, the live send) routes
        # through the cockpit confirm — it shows exactly who it reaches + takes the PIN/fingerprint. A plain
        # approve (cockpit OR Telegram) NEVER fires one.
        n = (len(newsletter.test_group(company["id"])) if task["kind"] == "newsletter_idea"
             else len(newsletter.recipients(company["id"], task["id"])))
        who = "test-group" if task["kind"] == "newsletter_idea" else "recipient"
        return {"needs_confirm": True, "recipients": n,
                "error": f"Confirm with the {who} count ({n:,}) in the cockpit."}
    if task["kind"] in EMAIL_SEND_KINDS:   # email_reply + email_draft both SEND on approval (after the PIN gate)
        return _send_email_reply(task, skill, company, actor, auto)
    if task["kind"] == "blog_idea":   # approve the CONCEPT -> build OFF the request so the concept card LEAVES
        store.update_task(task["id"], status="drafting")   # the Inbox at once; the review card returns when ready
        threading.Thread(target=_build_blog_bg, args=(task["id"],), daemon=True).start()
        return {"building": True,
                "sent_to": "the build — the formatted post returns to your Inbox for review when ready"}
    if task["kind"] == "blog":   # approving the BUILT post QUEUES it to publish on the company's monthly day
        return _schedule_blog(task, skill, company, actor)
    if task["kind"] == "blog_menu":   # 'Build selected' with the picks on the request; nothing picked = stays open
        return _menu_build(task, skill, company, [int(k) for k in ((task.get("request") or {}).get("selected") or [])],
                           actor)
    if task["kind"] == "social_shift":   # approving CLEARS the runner to run today's governed shift, then stop
        req = task.get("request") or {}
        acct = req.get("account", "")
        db.setting_set(f"social_shift_ok:{acct}:{req.get('date', '')}",
                       {"approved": True, "plan": req.get("plan"), "by": actor})
        store.update_task(task["id"], status="done")
        store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"plan": req.get("plan")})
        return {"sent_to": f"the runner — it will work {req.get('persona', 'the account')}'s shift in working hours"}
    if task["kind"] == "social_action":   # a one-off manual action — approving QUEUES it for the runner to perform
        req = task.get("request") or {}
        store.update_task(task["id"], status="queued")
        store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"action": req.get("action")})
        return {"sent_to": f"the runner — {req.get('persona', 'Paul')} will {req.get('action', 'action')} this shortly"}
    if task["kind"] == "wa_reply":
        # Cloud API if it is configured (the supported transport, sends immediately), else queue the card for
        # the office-box runner to type into WhatsApp Web. Either way nothing moves until this approval.
        req = task.get("request") or {}
        who = req.get("recipient") or req.get("phone") or "the contact"
        text = (task.get("draft") or "").strip()
        contact_note = ""
        if whatsapp.cloud_ready():
            if not (req.get("phone") and text):
                return {"blocked": True, "error": "no phone or empty draft - nothing sent"}
            # THE WINDOW IS CHECKED BEFORE SENDING, NEVER AFTER. Outside 24h of their last message Meta
            # accepts a free-form reply, returns an id, then fails it on a status webhook - so the old
            # code marked card 1050 'done' having delivered nothing (6 Oct 2026). Refuse it instead, and
            # leave the card in the Inbox saying why.
            if not whatsapp.window_open(req["phone"]):
                why = ("WhatsApp will not deliver this: more than 24 hours since their last message, so "
                       "a plain reply is refused. They have to message again, or it needs an approved "
                       "re-engagement template.")
                rq = dict(req)
                rq["card_problem"] = why
                store.update_task(task["id"], request=rq, last_status=why[:300])
                return {"blocked": True, "error": why}
            try:
                whatsapp.send_text(req["phone"], text)
            except Exception as e:  # noqa: BLE001 - a failed send must NOT read as approved+sent
                store.update_task(task["id"], last_status=str(e)[:300])
                # 'blocked', not just ok:False - approve_wa_reply only treats 'blocked'/'needs_confirm'
                # as a failure, so a bare ok:False reported a failed send back to him as "Sent."
                return {"blocked": True, "error": f"WhatsApp send failed: {str(e)[:200]}"}
            store.update_task(task["id"], status="done")
            contact_note = _push_wa_contact(task, req, who)
        else:
            store.update_task(task["id"], status="queued")
        store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"draft": task.get("draft")})
        return {"sent_to": f"WhatsApp — {who}", "contact": contact_note}
    if task["kind"] == "golf_booking":   # approving ARMS the timed runner (golf.py run); nothing books at approval
        # 'armed', never 'queued': store.promote_queued turns key-less queued cards back into 'new', and the
        # worker then drafts and fails them (card 621, 13 Sep 2026).
        store.update_task(task["id"], status="armed")
        store.log_decision(task["id"], skill["id"], actor, "approve",
                           snapshot={"plan": (task.get("request") or {}).get("plan")})
        return {"sent_to": "the golf runner, which books the moment the day opens"}
    if task["kind"] == "youtube_change":   # a film going public, or a public film's details: applied now
        from . import youtube
        rq = task.get("request") or {}
        ch = rq.get("changes") or {}
        try:
            youtube.update(company["slug"], rq["video_id"], title=ch.get("title"), description=ch.get("description"),
                           tags=ch.get("tags"), privacy=ch.get("privacy"))
        except Exception as _ye:  # noqa: BLE001
            store.update_task(task["id"], status="awaiting_approval")
            return {"blocked": True, "error": f"YouTube refused it ({_ye}). The card is still open."}
        youtube.record_change(rq["video_id"], ch)
        store.update_task(task["id"], status="done")
        store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"changes": ch})
        return {"sent_to": f"YouTube: {rq.get('watch_url')}"}
    if task["kind"] == "supersearch_plan":   # APPROVING THE PLAN RUNS IT (owner, 2 Dec 2026): credits are spent here
        from . import instantly
        try:
            instantly.parse_searches(task.get("draft") or "")
        except ValueError as _pe:
            store.update_task(task["id"], status="awaiting_approval", last_status=str(_pe)[:300])
            return {"blocked": True, "error": f"Not run: {_pe}. Reply on the card to fix it."}
        store.update_task(task["id"], status="sending")
        store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"draft": task.get("draft")})
        instantly.run_searches_bg(task, company, actor)
        return {"sent_to": "Instantly Super Search: running the searches now; a notice follows with what ran."}
    if task["kind"] in ("instantly_campaign", "instantly_reply"):   # instantly.py: the send happens here, after the gate
        from . import instantly
        if task["kind"] == "instantly_campaign":
            try:   # the format and the merge tags are checked NOW; the upload and lead checks run on a thread
                instantly.parse_sequence(task.get("draft") or "")
            except ValueError as _pe:
                store.update_task(task["id"], status="awaiting_approval", last_status=str(_pe)[:300])
                return {"blocked": True, "error": f"Not launched: {_pe}. Reply on the card to fix it."}
            store.update_task(task["id"], status="sending")
            store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"draft": task.get("draft")})
            instantly.launch_bg(task, company, actor)
            return {"sent_to": "Instantly: launching now. Every lead is checked first; a notice follows when it is "
                               "live, or the card comes back saying why."}
        try:
            res = (instantly.launch(task, company, actor) if task["kind"] == "instantly_campaign"
                   else instantly.send_reply(task, company, actor))
        except Exception as _ie:  # noqa: BLE001 - a failed launch or send must never read as done
            store.update_task(task["id"], status="awaiting_approval", last_status=str(_ie)[:300])
            return {"blocked": True, "error": f"Instantly refused it ({str(_ie)[:240]}). The card is still open."}
        store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"draft": task.get("draft"), "result": res})
        if task["kind"] == "instantly_campaign":
            return {"sent_to": f"Instantly: '{res['name']}' is live, {res['uploaded']:,} leads on {res['senders']} "
                               f"mailboxes ({res['skipped']:,} skipped by Instantly)", "result": res}
        return {"sent_to": res["sent_to"]}
    if task["kind"] == "social_relogin":   # acknowledging the re-login clears the logged-out flag so shifts resume
        db.setting_set(f"social_loggedout:{(task.get('request') or {}).get('account', '')}", False)
        store.update_task(task["id"], status="done")
        return {}
    # Phase 1 string path: 'execute' = mark done + log.
    store.update_task(task["id"], status="done")
    _arm_on_done_reminders(task)   # e.g. an issued invoice card arms its payment follow-up clock
    store.log_decision(task["id"], skill["id"], actor, "auto" if auto else "approve",
                       snapshot={"draft": task.get("draft")})
    if auto:
        tg.send(f"[{company['name']} · {skill['name']}] auto-ran (trusted). #{task['id']} done.")
    return {}


# ---------- telegram handling ----------

def handle_updates() -> None:
    offset = db.setting_get("tg_offset")
    for u in tg.get_updates(offset=offset, timeout=15):
        db.setting_set("tg_offset", u["update_id"] + 1)
        try:
            if "callback_query" in u:
                _on_callback(u["callback_query"])
            elif "message" in u and u["message"].get("text"):
                _on_message(u["message"])
        except Exception as e:  # noqa: BLE001
            tg.send(f"(hiccup handling your tap: {e})")


def _on_callback(cq: dict) -> None:
    tg.answer_callback(cq["id"])
    data = cq.get("data", "")
    action, _, ref = data.partition(":")
    if action == "au":  # accept the auto offer
        skill = store.get_skill(int(ref))
        if skill:
            store.set_authority(skill["id"], "auto")
            tg.send(f"'{skill['name']}' is now on AUTO for low-stakes work. Pause it anytime.")
        return
    if action == "th":  # raise the bar: th:{skill_id}:{n}
        sid, _, num = ref.partition(":")
        if sid.isdigit() and num.isdigit():
            sk = store.set_threshold(int(sid), int(num))
            tg.send(f"Okay — '{sk['name']}' now needs {num} clean approvals in a row before I offer auto.")
        return
    if action == "nlauto":  # monthly newsletter send auto: nlauto:{company_id}:{0|1}
        cid, _, on = ref.partition(":")
        if cid.isdigit():
            set_newsletter_auto(int(cid), on == "1")
            tg.send("Monthly newsletter send is now " + ("AUTO (no more Stage-3 confirm)." if on == "1"
                                                         else "manual — I'll ask you to confirm each one."))
        return
    task = store.get_task(int(ref)) if ref.isdigit() else None
    if not task:
        return
    skill = store.get_skill(task["skill_id"])
    company = store.get_company(task["company_id"])
    if action == "ap":
        _approve(task, skill, company)
    elif action == "sk":
        _skip(task, skill, company)
    elif action == "co":
        store.update_task(task["id"], status="awaiting_correction")
        if task.get("tg_message_id"):
            tg.edit(task["tg_message_id"], f"✎ Correcting '{skill['name']}'. Send me your correction as a message.")
    elif action in ("ry", "rn", "ru"):   # ry=company rule, ru=universal rule, rn=no
        _confirm_rule(task, skill, yes=(action in ("ry", "ru")), universal=(action == "ru"))


def _approve(task: dict, skill: dict, company: dict, stepped_up: bool = False) -> dict:
    # SAFETY (audit F1): the Telegram button must obey the same gates as the cockpit. A stale tap on an
    # already-handled card must never re-send, and outward/money kinds never bypass the step-up once the
    # owner has a device registered — Telegram can't do biometrics, so those route to the cockpit.
    fresh = store.get_task(task["id"])
    if not fresh or fresh.get("status") not in ("awaiting_approval", "awaiting_correction"):
        if task.get("tg_message_id"):
            tg.edit(task["tg_message_id"], "Already handled — nothing sent again.")
        return {"blocked": True, "error": "already handled"}
    task = fresh
    # Telegram taps carry no biometrics, so an outward card taps through to the cockpit. The COCKPIT
    # path has already consumed a fresh step-up at the gate (stepped_up=True) - re-checking here blocked
    # legitimate approvals outright (cards 383/384 returned OK and sent nothing).
    if (not stepped_up and kind_class(task.get("kind")) in ("outward", "money")
            and webauthn_auth.is_registered()):
        if task.get("tg_message_id"):
            tg.edit(task["tg_message_id"], "This one needs your PIN/fingerprint — approve it in the cockpit.")
        return {"blocked": True, "error": "step-up required — approve in the cockpit"}
    result = _execute(task, skill, company, actor="owner")
    if result and (result.get("blocked") or result.get("needs_confirm")):
        # a guarded newsletter send did NOT go out — don't claim approval, don't bump the streak
        if task.get("tg_message_id"):
            tg.edit(task["tg_message_id"],
                    f"⚠️ Not sent — {result.get('error', 'confirmation needed')}. Confirm a live send in the cockpit.")
        return result
    if task["kind"] != "blog_menu":   # a menu pick is a choice, not a Manager-passed draft: no streak
        skill = store.bump_streak(skill["id"])
    # TELEGRAM IS THE MIRROR, NEVER THE FLOW: the mirror updates below run off the request, so the cockpit
    # gets its answer the moment the work is done (card 769 hung on the PIN screen after a finished send).
    threading.Thread(target=_mirror_approval, args=(dict(task), dict(skill), dict(result or {})),
                     daemon=True).start()
    return result or {}


def _mirror_approval(task: dict, skill: dict, result: dict) -> None:
    if task.get("tg_message_id"):
        if result and result.get("link"):
            tg.edit(task["tg_message_id"],
                    f"✅ Approved — published live: {result['link']}  (streak {skill['trust_streak']}).")
        elif result and result.get("scheduled"):
            tg.edit(task["tg_message_id"],
                    f"✅ Approved — queued to publish {result['scheduled']} (on the calendar).")
        elif result and result.get("sent_to"):
            tg.edit(task["tg_message_id"],
                    f"✅ Approved — Cortex sent it to {result['sent_to']} (streak {skill['trust_streak']}).")
        else:
            tg.edit(task["tg_message_id"], f"✅ Approved — '{skill['name']}' (streak {skill['trust_streak']}). Done.")
    # Offer auto only for non-blog skills (blog ideation + publishing must never go auto).
    if task["kind"] not in ("blog", "blog_idea", "blog_menu") and skill["authority"] == "ask" and skill["trust_streak"] >= skill["auto_threshold"]:
        higher = skill["trust_streak"] + 20
        tg.send(f"'{skill['name']}' has {skill['trust_streak']} clean approvals. "
                f"Put it on auto for low-stakes work, or raise the bar for extra confidence?",
                [[tg.button("Yes, set auto", f"au:{skill['id']}"),
                  tg.button(f"No — raise to {higher}", f"th:{skill['id']}:{higher}")]])


def _arm_on_done_reminders(task: dict) -> None:
    """A card can carry on_done_reminders: [{title, days}] — armed the moment the owner marks it done
    (e.g. 'invoice issued' -> the payment follow-up clock starts). Dates are code-computed offsets."""
    try:
        specs = (task.get("request") or {}).get("on_done_reminders") or []
        for r in specs[:5]:
            d = datetime.now(timezone.utc) + timedelta(days=int(r.get("days") or 7))
            reminders.create(str(r.get("title") or "Follow-up")[:200], d,
                             company_id=task.get("company_id"), priority="high",
                             target_type="deal" if (task.get("request") or {}).get("deal_id") else "task",
                             target_id=(task.get("request") or {}).get("deal_id") or task["id"],
                             created_by="cortex-ondone")
        if specs:
            notifications.notify(f"Card #{task['id']} done — {len(specs)} follow-up clock(s) armed.",
                                 "Follow-up armed", category="reminder", company_id=task.get("company_id"))
    except Exception:  # noqa: BLE001
        pass


def _skip(task: dict, skill: dict, company: dict) -> None:
    # Blog drafts (concept or formatted): a skip AUTO-DELETES — trash the staged WP draft AND remove the card
    # + its stashed content, so a discarded blog leaves nothing behind (Rashad: skipped drafts auto-delete).
    if task["kind"] == "blog_menu":   # dismissing a menu builds nothing and breaks no streak
        store.update_task(task["id"], status="rejected")
        store.log_decision(task["id"], skill["id"], "owner", "menu_dismissed")
        if task.get("tg_message_id"):
            tg.edit(task["tg_message_id"], "Menu dismissed - nothing written. Ask Talk for a fresh one any time.")
        return
    if task["kind"] in ("blog", "blog_idea"):
        info = db.setting_get(f"wp:{task['id']}") or {}
        note = "Discarded"
        if info.get("post_id"):
            try:
                wp.for_company(company).trash(info["post_id"])
                note = "Discarded — draft removed from the site"
            except Exception:  # noqa: BLE001
                note = "Discarded (couldn't remove the WP draft — check it manually)"
        store.reset_streak(skill["id"])
        if task.get("tg_message_id"):
            tg.edit(task["tg_message_id"], f"✗ {note} and deleted.")
        db.execute("delete from settings where key in (%s,%s)", (f"wp:{task['id']}", f"blog_build:{task['id']}"))
        db.execute("delete from tasks where id=%s", (task["id"],))
        return
    _now = store.get_task(task["id"]) or {}
    if _now.get("status") in ("done", "sent"):
        # DISMISSING A FINISHED CARD CHANGES NOTHING (19 Sep 2026): proposal card 770 had closed itself when its
        # email went; dismissed a minute later from a stale Inbox it became "rejected" and broke the streak.
        return
    store.update_task(task["id"], status="rejected")
    if task.get("kind") == "quotation" and (task.get("request") or {}).get("for_email"):
        _em = store.get_task(int(task["request"]["for_email"]))
        if _em and (_em.get("request") or {}).get("waiting_quote") == task["id"]:
            _er = dict(_em.get("request") or {})
            _er.pop("waiting_quote", None)
            _er["card_problem"] = (f"The quotation on card #{task['id']} was dismissed. Tell this card what to do "
                                   "instead, or approve it as it stands.")
            store.update_task(_em["id"], request=_er)
    _delete_own_event(task, company, (task.get("request") or {}).get("meeting") or {})
    store.reset_streak(skill["id"])   # a rejection breaks the clean-approval streak
    store.log_decision(task["id"], skill["id"], "owner", "reject", snapshot={"draft": task.get("draft")})
    _stop_chasing_on_skip(task, company)
    _cancel_owed_work(task, f"the owner skipped card #{task['id']}")
    if task.get("tg_message_id"):
        tg.edit(task["tg_message_id"], f"✗ Skipped — '{skill['name']}'.")


def _cancel_owed_work(task: dict, why: str) -> list:
    """A skipped or cancelled PREP card (a 'Next step: ...' quotation work-up) takes its owed work with it: the
    commitment reminder, the timeline entries and any twin card (obligations.cancel_matching)."""
    req = task.get("request") or {}
    did = req.get("deal_id") or task.get("deal_id")
    if not did or not (req.get("prep_action") or str(req.get("title") or "").startswith("Next step")):
        return []
    try:
        from . import obligations
        return obligations.cancel_matching(int(did), str(req.get("title") or ""), why, except_task=task["id"])
    except Exception as e:  # noqa: BLE001
        print(f"[obligations] cancel on card {task.get('id')}: {type(e).__name__}: {e}", flush=True)
        return []


_OPEN_CARD = ("queued", "new", "drafting", "awaiting_approval", "awaiting_correction")


def _card_refs(req: dict) -> tuple[set, str]:
    """The message a card is about: its Message-Id refs and its subject (without Re:/Fwd:)."""
    from . import conversation
    msgs = [m for m in ((req.get("messages") or []) + [req.get("message")]) if isinstance(m, dict)]
    refs = {str(x) for x in [req.get("mail_ref"), *[m.get("ref") for m in msgs], *[m.get("mail_ref") for m in msgs]] if x}
    subj = ((req.get("inquiry") or {}).get("subject") or next((m.get("subject") for m in msgs if m.get("subject")), "")
            or re.sub(r"^Which opportunity:\s*", "", str(req.get("title") or "")))
    return refs, conversation.subject_base(subj)


def not_interested(task_id: int, actor: str = "owner") -> dict:
    """NOT INTERESTED (owner, 15 Oct 2026: "a simple way to say no, we're not interested ... no further actions").
    One tap on a card about an incoming email closes EVERY card that email raised (the reply, the "which
    opportunity?" question, the "Next step: quote for ..." prep card), cancels what Cortex logged as owed for it, and
    records on the opportunity that it was not pursued, which counts as our answer: no "Unanswered" notice, and the
    deal's own chase carries on. Nothing is sent. Cards are CANCELLED, not rejected: declining work is not a verdict
    on the draft, so no skill loses its streak."""
    t = store.get_task(int(task_id))
    if not t:
        return {"ok": False, "error": "no such card"}
    req = t.get("request") or {}
    refs, subj = _card_refs(req)
    group = [t] if t.get("status") in _OPEN_CARD else []
    near = db.query("select * from tasks where company_id=%s and id<>%s and status = any(%s) and created_at between "
                    "%s - interval '3 minutes' and %s + interval '3 minutes'",
                    (t["company_id"], t["id"], list(_OPEN_CARD), t["created_at"], t["created_at"]))
    for c in near:
        cr = c.get("request") or {}
        crefs, csubj = _card_refs(cr)
        prep = bool(cr.get("prep_action") or str(cr.get("title") or "").startswith("Next step"))
        if (refs & crefs) or (subj and csubj == subj) or (t.get("deal_id") and c.get("deal_id") == t.get("deal_id") and prep):
            group.append(c)
    why = "Not interested (owner): no reply, nothing pursued"
    did = next((int(c["deal_id"]) for c in group if c.get("deal_id")), None)
    for c in group:
        store.update_task(c["id"], status="cancelled", request={**(c.get("request") or {}), "cancelled_reason": why})
        store.log_decision(c["id"], c.get("skill_id"), actor, "not_interested", note=why)
        _cancel_owed_work(c, why)
    sender = (req.get("inquiry") or {}).get("email") or next(
        ((m or {}).get("email") for m in (req.get("messages") or [req.get("message")]) if m), "") or ""
    if did:
        pipeline.log_deal(did, "not_pursued", f"We chose not to pursue one message: \"{subj or 'their email'}\" from {sender or 'them'}; this opportunity is unaffected. "
                          "No reply, no further action (owner).")
        try:
            crm.resume_followups(did)          # their email is dealt with: the deal's own chase carries on
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "closed": [c["id"] for c in group], "deal_id": did,
            "note": f"Not interested: {len(group)} card(s) closed, nothing sent."}


# NOT INTERESTED IN THE WHOLE OPPORTUNITY (owner, 26 Oct 2026: "there was a type of card that said not interested ...
# it doesn't keep following up ... effectively closes any opportunity that's open regarding something like this").
# RAFED's SSMC circular for flags, scarves and pins (deal 179) became a tender opportunity, and every Dismiss only hid
# one notice: the opportunity stayed open, so the morning check raised it again (21, 22, 23, 24 and 26 Oct). One tap
# now closes the opportunity as not pursued (Lost), cancels every open card on it, every reminder Cortex set (the
# closing date included), its next steps and its chase, and dismisses its notices. Nothing is sent, nothing deleted.
# The tender is remembered (setting `not_pursued`), so a reminder or re-send of it is logged on the closed opportunity
# and raises nothing, and the scope check reads the list as examples of what he does not want.
_OPEN_OR_SCHEDULED = _OPEN_CARD + ("scheduled",)


def deal_not_interested(deal_id: int, actor: str = "owner", why: str = "") -> dict:
    from . import obligations as _ob
    p = db.one("select * from crm_projects where id=%s", (int(deal_id),))
    if not p:
        return {"ok": False, "error": "no such opportunity"}
    reason = "Not interested (owner): the opportunity was not pursued"
    closed = []
    for c in db.query("select * from tasks where deal_id=%s and status = any(%s)", (p["id"], list(_OPEN_OR_SCHEDULED))):
        store.update_task(c["id"], status="cancelled", request={**(c.get("request") or {}), "cancelled_reason": reason})
        store.log_decision(c["id"], c.get("skill_id"), actor, "not_interested", note=reason)
        try:
            _cancel_owed_work(c, reason)
        except Exception:  # noqa: BLE001
            pass
        closed.append(c["id"])
    rems = _ob.close_where("target_type='deal' and target_id=%s and status in ('pending','snoozed','fired') and "
                           "coalesce(created_by,'') like 'cortex%%'", (str(p["id"]),), "cancelled",
                           _ob.evidence("owner", who=actor), "not interested: the opportunity was not pursued")
    if p.get("stage") not in ("Lost", "Rejected"):   # we declined it: Rejected (owner, 19 Nov 2026)
        crm.set_project_stage(p["id"], "Rejected", actor=actor, reason=(why or "").strip() or "not pursued")
    db.execute("update crm_projects set automation=null, next_followup=null where id=%s", (p["id"],))
    pipeline.log_deal(p["id"], "not_pursued", f"Not interested ({actor}): not pursued, closed as Rejected."
                      + (f" {why.strip()}" if (why or "").strip() else "")
                      + (f" Cancelled {len(closed)} card(s)" if closed else "")
                      + (f"{' and' if closed else ' Cancelled'} {len(rems)} reminder(s)" if rems else "")
                      + ". Nothing was sent. A repeat of it raises nothing.")
    db.execute("update notifications set state='dismissed' where target_type='deal' and target_id=%s and "
               "state in ('unread','read','snoozed')", (str(p["id"]),))
    _remember_not_pursued(p)
    return {"ok": True, "deal_id": p["id"], "cards": closed, "reminders": [r["id"] for r in rems],
            "note": f"Not interested: #{p['id']} closed as not pursued, nothing sent."}


def _subj_norm(s: str) -> str:
    s = (s or "").lower().strip()
    while True:
        t = re.sub(r"^(?:(?:reminder|urgent|fwd|fw|re)\b|\[external\]|تذكير)\s*[:\-–]?\s*", "", s)
        if t == s:
            break
        s = t
    return re.sub(r"[\W_]+", "", s)


def _remember_not_pursued(p: dict) -> None:
    title = p.get("title") or ""
    m = re.match(r"^Tender:\s*(.*)\s+\(([^()]*)\)\s*$", title)
    subj = m.group(1) if m else title
    dom = (m.group(2) if m else "") or (p.get("contact_email") or "").split("@")[-1]
    code = crm.tender_code(title)
    if not code:
        for h in (p.get("history") or []):
            code = crm.tender_code(str(h.get("text") or ""))
            if code:
                break
    lst = [x for x in (db.setting_get("not_pursued") or []) if x.get("deal_id") != p["id"]]
    lst.append({"deal_id": p["id"], "org": p.get("company") or "", "title": title[:200], "subject": subj[:200],
                "domain": (dom or "").lower(), "code": code or "", "at": datetime.now(timezone.utc).isoformat()})
    db.setting_set("not_pursued", lst[-500:])


def _not_pursued_match(slug: str, sender: str, subject: str, body: str = "") -> dict | None:
    """A tender he already said Not interested to (the same reference, or the same sender's domain and subject)."""
    lst = db.setting_get("not_pursued") or []
    if not lst:
        return None
    orgs = {crm._org(s).lower() for s in crm.sister_slugs(slug or "")}
    code = (crm.tender_code(subject or "") or crm.tender_code((body or "")[:4000]) or "").lower()
    dom = (sender or "").split("@")[-1].lower()
    ns = _subj_norm(subject)
    for x in reversed(lst):
        if (x.get("org") or "").lower() not in orgs:
            continue
        if code and (x.get("code") or "").lower() == code:
            return x
        if dom and x.get("domain") == dom and ns and _subj_norm(x.get("subject")) == ns:
            return x
    return None


def _tender_in_scope(co: dict, e: dict) -> dict | None:
    """Is this circular work we sell? The company's services, its TENDER SCOPE rules (sales-triage) and the tenders
    he marked Not interested decide. Returns the judgement when relevant, else None."""
    ctx = (co.get("context") or {}).get("products") or co.get("name") or ""
    rules = ""
    try:
        sk = store.get_skill_by_key(co["id"], "sales-triage")
        if sk:
            uni, loc = store.effective_rules(sk)
            rules = "\n".join("- " + r for r in uni + loc if str(r).upper().startswith("TENDER SCOPE"))
    except Exception:  # noqa: BLE001
        rules = ""
    orgs = {crm._org(s).lower() for s in crm.sister_slugs(co.get("slug") or "")}
    declined = [x.get("subject") for x in (db.setting_get("not_pursued") or [])
                if (x.get("org") or "").lower() in orgs][-20:]
    out = provider.think_json(
        "A company received this email. A standing rule stopped an automatic REPLY (it is a broadcast, "
        "not correspondence). Decide only whether it still contains an OPPORTUNITY worth the owner's "
        "eyes: work this company could actually bid for or supply. Company services: " + str(ctx)[:600]
        + (("\nThe company's rules on which tenders are in scope:\n" + rules) if rules else "")
        + (("\nThe owner marked these tenders NOT interested; anything of the same kind is not relevant:\n- "
            + "\n- ".join(str(d)[:140] for d in declined)) if declined else "")
        + '\nReturn JSON {"relevant": true|false, "what": "<one line: the opportunity>", '
          '"deadline": "<closing date exactly as written, or empty>"}. Be strict: false unless the '
          "subject matter is genuinely within those services. Supplying goods is not a service.",
        f"From: {e.get('name')} <{e.get('email')}>\nSubject: {e.get('subject')}\n\n"
        + (e.get("body") or e.get("snippet") or "")[:1500],
        model=provider.MODEL_ROUTER, max_tokens=200, purpose="skipped-opportunity",
        company=co.get("slug"))
    return out if isinstance(out, dict) and out.get("relevant") else None


_CANCEL_HINT = re.compile(r"\b(?:cancel|not needed|no need|don'?t need|didn'?t (?:commit|promise|agree)|did not "
                          r"(?:commit|promise|agree)|never (?:committed|promised|agreed)|not (?:requested|asked)|"
                          r"wasn'?t (?:requested|asked)|scrap|drop (?:this|it)|ignore (?:this|it)|not required)\b", re.I)


def _cancels_work(text: str) -> bool:
    """Is the owner telling a prep card that its work is NOT to be done? Words first, then one narrow question, so
    'no need to include the VO line' (an instruction for the quotation) never cancels it."""
    if not _CANCEL_HINT.search(text or ""):
        return False
    try:
        r = provider.think_json(
            "The owner wrote this on a card that prepares a piece of work (e.g. a quotation). Is he saying the WHOLE "
            "piece of work should not be done (cancel it, it was never requested or promised)? An instruction about "
            'what to include or leave out of the work is NOT a cancellation. Return {"cancel": true|false}.',
            text[:800], model=provider.MODEL_ROUTER, max_tokens=30, purpose="prep-cancel")
        return bool((r or {}).get("cancel"))
    except Exception:  # noqa: BLE001
        return False


def _maybe_propose_rule(task: dict, skill: dict, text: str, old: str, new: str) -> None:
    """Run the 'is this a standing rule?' inference OFF the request path. A correction returns as soon as
    the redraft is done; the offer (a second LLM call that can be slow) lands afterwards via Telegram and
    the Inbox (rule:{id}), so a slow/overloaded inference never hangs the cockpit."""
    threading.Thread(target=_infer_rule_offer, args=(task, skill, text, old or "", new or ""),
                     daemon=True).start()


def _infer_rule_offer(task: dict, skill: dict, text: str, old: str, new: str) -> None:
    try:
        rule = worker.infer_rule(skill, text, old, new)
    except Exception:  # noqa: BLE001 — background; never surface
        return
    if rule.get("is_rule") and rule.get("rule"):
        company = store.get_company(task["company_id"])
        co = company["name"] if company else "this company"
        places = worker.rule_places(skill.get("skill_key") or "")
        target = skill
        if places and rule.get("place") in {k for k, _l, _d in places}:
            target = store.get_skill_by_key(task["company_id"], rule["place"]) or skill
        label = next((l for k, l, _d in places if k == target.get("skill_key")), target.get("name"))
        # store the proposal SELF-CONTAINED (skill + company baked in) so it survives the task being archived/
        # deleted and can always be decided + landed in the right skill, even days later.
        db.setting_set(f"rule:{task['id']}", {
            "rule": rule["rule"], "skill_id": target["id"], "skill_key": target.get("skill_key"),
            "company_id": task["company_id"], "company": co,
            "skill_name": label, "kind": task.get("kind"), "taught_on": skill.get("skill_key"),
            "places": [{"key": k, "label": l} for k, l, _d in places]})
        tg.send(f"I'm reading your correction as a standing rule for {label}:\n\n“{rule['rule']}”\n\n"
                f"Where should it live? '{co}' only, or ALL companies? (Change the email lane on the cockpit card.)",
                [[tg.button(f"{co} only", f"ry:{task['id']}"), tg.button("All companies", f"ru:{task['id']}")],
                 [tg.button("No, just this once", f"rn:{task['id']}")]])


def _norm_proposal(task_id: int, raw) -> dict:
    """Normalise a rule:{id} proposal — a self-contained dict, or a legacy plain string enriched from the task."""
    if isinstance(raw, dict):
        return {**raw, "task_id": task_id}
    t = store.get_task(task_id)
    sk = store.get_skill(t["skill_id"]) if t else None
    co = store.get_company(t["company_id"]) if t else None
    return {"task_id": task_id, "rule": raw, "skill_id": (t or {}).get("skill_id"),
            "skill_key": (sk or {}).get("skill_key"), "company_id": (t or {}).get("company_id"),
            "company": (co or {}).get("name"), "skill_name": (sk or {}).get("name"), "kind": (t or {}).get("kind")}


def pending_rule(task_id: int) -> dict:
    """Cockpit polls this after a correction: returns the rule the background inference proposed (if any)."""
    raw = db.setting_get(f"rule:{task_id}")
    p = _norm_proposal(task_id, raw) if raw else {}
    return {"ok": True, "proposed_rule": p.get("rule"), "skill_name": p.get("skill_name"),
            "company": p.get("company"), "skill_key": p.get("skill_key"), "places": p.get("places") or []}


def pending_rules() -> list[dict]:
    """EVERY un-decided rule proposal across all companies — so a taught rule can never be silently lost. The
    cockpit surfaces these as standalone 'confirm this rule' cards until the owner decides (company/universal/no)."""
    out = []
    for r in db.query("select key from settings where key like %s", ("rule:%",)):
        tid = r["key"].split(":", 1)[1]
        if not tid.isdigit():
            continue
        raw = db.setting_get(r["key"])
        if raw:
            p = _norm_proposal(int(tid), raw)
            if p.get("rule"):
                out.append(p)
    return out


def _on_message(msg: dict) -> None:
    text = msg["text"].strip()
    if text.startswith("/"):
        return
    pending = db.query("select * from tasks where status='awaiting_correction' order by updated_at desc limit 1")
    if not pending:
        if re.fullmatch(r"[\d\s,and&#.]+", text.lower()):   # '1, 5 and 7' with no card in correction = menu picks
            menu = db.one("select * from tasks where kind='blog_menu' and status='awaiting_approval' "
                          "order by id desc limit 1")
            if menu:
                r = menu_reply(menu, text)
                if r.get("blocked"):
                    tg.send(r["error"])
        return
    apply_correction(pending[0], text)


def _is_quotation_prep(task: dict) -> bool:
    """Only a card EXPLICITLY marked as a quotation prep builds a quotation on approval. It used to match on
    wording, so card 649 (fix the video links in Honor's PowerPoint) counted because it said the quotation
    "stands", and approving it would have built a new one (14 Sep 2026)."""
    return (task.get("request") or {}).get("prep_action") == "quotation"


def _stated_numbers(text: str) -> set:
    """Every figure the owner actually wrote: 15,000 / 15000 / 15k / 15 thousand / 1.5k / 42Kaed / AED 42k.
    (8 Oct 2026: "production crew will be 42Kaed total" was never read, because the old pattern needed a word
    boundary after the k, so the crew line printed blank and every rebuild of SEN-2026-0033 was refused.)"""
    out = set()
    for m in re.finditer(r"(\d[\d,]*(?:\.\d+)?)\s*(k|thousand)?(?!\d|\.\d|,\d)", (text or "").lower()):
        try:
            v = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        out.add(round(v * (1000 if m.group(2) else 1), 2))
    return out


def _prep_quote_spec(task: dict, company: dict, text: str) -> dict:
    """His words on a quotation prep card, turned into create_quotation arguments. The model STRUCTURES
    what he said; CODE decides every price: a figure survives only if it is in his own words on this card
    or is a rate-card rate. Anything else prints blank for him to fill. Never an estimate."""
    from . import pipeline as _pl, quotation as _q, ratecard as _rc
    req = task.get("request") or {}
    did = task.get("deal_id") or req.get("deal_id")
    deal = db.one("select id, title, contact_email, account_id from crm_projects where id=%s",
                  (int(did),)) if did else None
    acct = (db.one("select name from crm_accounts where id=%s", (deal["account_id"],)) or {}).get("name") \
        if deal and deal.get("account_id") else ""
    said = [str(req.get("brief") or "")]
    said += [d["note"] for d in db.query("select note from decisions where task_id=%s and action='correct' "
                                         "order by id", (task["id"],)) if d.get("note")]
    said.append(text or "")
    words = "\n".join(s for s in said if s.strip())
    try:
        timeline = _pl.deal_context(int(did))[:4000] if did else ""
    except Exception:  # noqa: BLE001
        timeline = ""
    slug = company.get("slug") or ""
    presets = sorted((_q.presets() or {}).keys())
    # The quotation skill's own rules ride along (dumb waiter): what an approval-without-answers means,
    # file naming, payment chasing - all editable there, none of it written here.
    try:
        _rules = worker._rules_block(store.get_skill(task["skill_id"]) or {}) if task.get("skill_id") else ""
    except Exception:  # noqa: BLE001
        _rules = ""
    spec = provider.think_json(
        worker._now_line() + " You turn the OWNER'S instructions into the arguments for a quotation. JSON: "
        '{"preset": "<one of ' + ", ".join(presets) + '>", "customer": "<client company name>", '
        '"title": "<document title, or empty>", "sections": [{"header": "A ·  SECTION NAME", "items": '
        '[{"desc": "<what is delivered, naming everything the line includes>", "components": [{"item": '
        '"<rate card [key]>", "qty": <days, people or films>}], "unit": <a price ONLY if he stated that exact '
        'figure, else null>, "qty": <number he stated, else 1>}]}], '
        '"deliverables": ["<short bullet>"], "note": "<one line for under the totals, or empty>", '
        '"total": <one overall figure ONLY if he gave a total instead of line prices, else null>, '
        '"discount_pct": <a percentage off the whole ONLY if he stated one, else null>, '
        '"assumptions": ["<each default you chose that he did not state himself: for the OWNER only, it is '
        'never printed on the client document>"]}. '
        "RULES: you never price a line: list its rate-card components and code prices it; a figure he stated "
        "himself goes in unit. Never estimate. Preset: shoot-production for any live filmed shoot, "
        "ai-production for AI video. "
        "Describe the scope plainly from his words and the deal timeline; never invent counts, dates or "
        "deliverables. Headers in the house style 'A ·  STUDIO & FACILITIES'. No em dashes.",
        (f"QUOTATION SKILL {_rules}\n\n" if _rules else "")
        + f"OWNER'S INSTRUCTIONS (oldest first):\n{words}\n\nOPPORTUNITY: "
        + (f"#{deal['id']} {deal['title']} (client account: {acct or 'unknown'})" if deal else "none linked")
        + f"\n\nDEAL TIMELINE:\n{timeline or '(none)'}\n\nRATE CARD:\n{_rc.render(slug) or '(none)'}",
        model=provider.MODEL_FAST, max_tokens=6000, purpose="prep-quotation", company=slug) or {}
    allowed = _stated_numbers(words)
    for g in ((_rc.get(slug) or {}).get("groups") or []):
        for it in g.get("items") or []:
            for k in ("rate", "budget"):
                if isinstance(it.get(k), (int, float)):
                    allowed.add(round(float(it[k]), 2))
    blanked = []

    def ok(v):
        try:
            return round(float(v), 2) in allowed
        except (TypeError, ValueError):
            return False
    has_comp = False
    for s in spec.get("sections") or []:
        for it in s.get("items") or []:
            if it.get("components"):        # priced from the rate card below, by code
                has_comp = True
                continue
            if it.get("unit") not in (None, "") and not ok(it["unit"]):
                blanked.append(str(it.get("desc") or "a line")[:60])
                it["unit"] = None
            q = it.get("qty")
            if q not in (None, "", 1) and not ok(q):
                it["qty"] = 1
    if spec.get("discount_pct") not in (None, "") and not ok(spec["discount_pct"]):
        spec["discount_pct"] = None         # only a percentage he wrote is ever applied
    if spec.get("total") not in (None, "") and not ok(spec["total"]):
        blanked.append("the overall total")
        spec["total"] = None
    if has_comp:        # component lines: costed from the card, his total (if any) is a target inside the band
        from . import profile as _prof
        target, spec["total"] = spec.get("total"), None
        res = _rc.price_lines(slug, spec["sections"], allowed=allowed, target=target,
                              flex_pct=(_prof.get(company["id"]) or {}).get("quote_target_flex_pct"))
        blanked += res["blanked"]
        if target and res.get("error"):
            blanked.append(f"your figure {target}: {res['error']}")
    if spec.get("preset") not in presets:
        spec["preset"] = "shoot-production" if re.search(r"shoot|filming|crew", words, re.I) else "ai-production"
    head = re.split(r"\s*(?::|\s-\s)", (deal or {}).get("title") or "")[0].strip()
    spec["customer"] = (spec.get("customer") or acct or head or "").strip()
    spec["contact_email"] = (deal or {}).get("contact_email")
    spec["deal_id"] = int(did) if did else None
    spec["blanked"] = blanked
    return spec


def _prep_build_quotation(task: dict, skill: dict, company: dict, text: str) -> bool:
    """Build the quotation his answer describes, file it like any other, and close the prep card with a
    pointer to it. Returns False when there is nothing to build from, so the ordinary redraft runs."""
    spec = _prep_quote_spec(task, company, text)
    if not (spec.get("sections") or spec.get("total")):
        return False
    t = deliver_quotation(company["slug"], preset=spec["preset"], customer=spec["customer"],
                          total=spec.get("total"), sections=spec.get("sections") or None,
                          title=spec.get("title") or None, note=spec.get("note") or None,
                          contact_email=spec.get("contact_email"), deliverables=spec.get("deliverables") or None,
                          deal_id=spec.get("deal_id"), discount_pct=spec.get("discount_pct"),
                          number=_deal_quote_number(spec.get("deal_id"), spec.get("customer")))
    did = spec.get("deal_id")
    if did and t:   # the proposal on that number re-stamps its pricing page (no other page rebuilt)
        restamp_proposal_price(did, ((t.get("request") or {}).get("number")), t.get("id"))
    if did and t:
        db.execute("update tasks set deal_id=%s where id=%s", (did, t["id"]))
    rq = (t or {}).get("request") or {}
    msg = (f"Quotation {rq.get('number')} built from your instruction: card #{(t or {}).get('id')}. "
           f"{rq.get('summary', '')}")
    if spec.get("blanked"):
        msg += (" Left BLANK because no price was stated for: " + "; ".join(spec["blanked"])
                + ". Fill them on the quotation or tell me the figures.")
    if spec.get("assumptions"):   # what was assumed goes to HIM on the closed prep card, never on the document
        msg += " Defaults assumed: " + "; ".join(str(a) for a in spec["assumptions"][:12]) + "."
    store.update_task(task["id"], status="done", draft=msg)
    store.log_decision(task["id"], skill["id"], "owner", "correct", note=text,
                       snapshot={"built_quotation": rq.get("number"), "card": (t or {}).get("id")})
    if did:
        try:
            from . import pipeline as _pl
            _pl.log_deal(did, "note", f"Quotation {rq.get('number')} prepared from the owner's instruction on "
                                      f"card #{task['id']} (quotation card #{(t or {}).get('id')}).")
        except Exception:  # noqa: BLE001
            pass
    return True


def _card_corrections(task_id: int) -> list[tuple[str, str, str]]:
    """(note, draft before, draft after) for every correction already applied to this card, oldest first."""
    if not task_id:
        return []
    rows = db.query("select note, snapshot from decisions where task_id=%s and action='correct' "
                    "and coalesce(note,'')<>'' order by id", (int(task_id),))
    return [(r["note"], ((r.get("snapshot") or {}).get("old") or ""), ((r.get("snapshot") or {}).get("new") or ""))
            for r in rows]


def _sentences(text: str) -> list[str]:
    out = []
    for line in (text or "").split("\n"):
        out += [s for s in re.split(r"(?<=[.!?])\s+", line.strip()) if s]
    return out


def _words(s: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", (s or "").lower())


def _sim(a: str, b: str) -> float:
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return 0.0
    sa, sb = set(wa), set(wb)
    return len(sa & sb) / max(len(sa), len(sb))


def _mentions(note: str, sentence: str) -> bool:
    """The owner's words refer to this sentence: most of its content words are in what he wrote, OR three of its
    distinctive words are. "Put back the paragraph about outsourcing and due diligence" names 4 of 16 content words
    of that sentence: under a ratio alone it did not count, and the sentence he asked for back was stripped again
    (caught by the case library, 13 Oct 2026)."""
    content = {w for w in _words(sentence) if len(w) > 3}
    if not content:
        return False
    said = set(_words(note))
    return len(content & said) / len(content) >= 0.4 or len({w for w in content if len(w) > 6} & said) >= 3


def _hold_corrections(task_id: int, draft: str, now_text: str = "", corrections: list | None = None) -> str:
    """WHAT HE CORRECTED STAYS CORRECTED (owner, 13 Oct 2026: "it pulls back the same problem that I told it to
    correct two corrections ago"). Each redraft saw only the newest correction, so the thread or the deal record
    could put back a sentence he had removed two rounds earlier. From the before/after of every earlier correction
    on this card, CODE finds the sentences he removed and the ones he reworded; if one comes back in the new draft
    it is taken out again (removed) or swapped back to his version (reworded). A sentence he asks for again, in
    this correction or a later one, is his to bring back and is left alone."""
    removed, replaced = {}, {}
    for note, old, new in (corrections if corrections is not None else _card_corrections(task_id)):
        new_s = _sentences(new)
        # BACK IN A LATER ROUND IS HIS CALL: a sentence that returns in a later draft he went on correcting (card
        # 1163: the call times removed in round 2, asked back in round 4) or that his words ask for is no longer held.
        for k in [k for k in list(removed) if _mentions(note, k) or any(_sim(k, n) >= 0.8 for n in new_s)]:
            removed.pop(k, None)
        for k in [k for k in list(replaced) if _mentions(note, k) or any(_sim(k, n) >= 0.85 for n in new_s)]:
            replaced.pop(k, None)
        found = []
        for o in _sentences(old):
            if len(_words(o)) < 4:
                continue                                    # greetings, sign-offs, names
            best = max(new_s, key=lambda n: _sim(o, n), default="")
            score = _sim(o, best) if best else 0.0
            if score < 0.85:
                found.append((o, best, score))
        if len(found) > max(2, 0.5 * len([o for o in _sentences(old) if len(_words(o)) >= 4])):
            continue      # "redraft it completely": a rewrite, not a list of things he took out
        for o, best, score in found:
            if score >= 0.5:
                replaced[o] = best
            else:
                removed[o] = True
    if not (removed or replaced):
        return draft
    held = []
    lines = []
    for line in (draft or "").split("\n"):
        parts = re.split(r"(?<=[.!?])\s+", line.strip()) if line.strip() else []
        keep = []
        for s in parts:
            gone = next((r for r in removed if len(_words(s)) >= 4 and _sim(s, r) >= 0.8
                         and not _mentions(now_text, r)), None)
            if gone:
                held.append(f"removed again: {s[:80]}")
                continue
            back = next((o for o in replaced if len(_words(s)) >= 4 and _sim(s, o) >= 0.85
                         and _sim(s, replaced[o]) < 0.85 and not _mentions(now_text, o)), None)
            if back and not any(_sim(x, replaced[back]) >= 0.85 for x in _sentences(draft)):
                held.append(f"kept his wording: {replaced[back][:80]}")
                s = replaced[back]
            keep.append(s)
        if parts and not keep:
            continue                                        # the whole line was a sentence he removed
        if keep == parts:
            lines.append(line)                              # untouched lines keep their exact layout
        else:
            lines.append(line[:len(line) - len(line.lstrip())] + " ".join(keep))
    if held:
        print(f"[corrections] task {task_id}: " + " | ".join(held), flush=True)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _keep_team_names(company: dict, old: str, new: str) -> str:
    """A voice-transcribed correction mishears our own people ("Richard" for Rashad, card 1188), and the model
    copies the mishearing in. CODE puts the name back: a first name from the company's signature roster that
    was in the old text and is gone from the new one replaces the ONE capitalised word the edit introduced."""
    sigs = (profile.get(company.get("id")) or {}).get("signatures") or {}
    roster = {str(v.get("name") or "").split()[0] for v in sigs.values()
              if isinstance(v, dict) and (v.get("name") or "").strip()}
    words_old = set(re.findall(r"[A-Z][a-z]+", old))
    brand = set(re.findall(r"[A-Z][a-z]+", company.get("name") or ""))
    for first in roster:
        if re.search(rf"\b{re.escape(first)}\b", old) and not re.search(rf"\b{re.escape(first)}\b", new):
            added = [w for w in dict.fromkeys(re.findall(r"[A-Z][a-z]+", new)) if w not in words_old and w not in brand]
            if len(added) == 1:
                new = re.sub(rf"\b{added[0]}\b", first, new)
    return new


class SentAlready(Exception):
    """A correction aimed at an email that has already gone out."""


# A SENT EMAIL IS HISTORY (iTellu card 1381, 20 Oct 2026): the owner approved and sent it at 11:37:36; a correction run
# by another session four seconds later reopened the SENT card, built a quotation from its email edits and left the
# card looking unsent in the Inbox, one approval away from a second email to the client. A correction on an email or
# WhatsApp card that has gone (or is going) out changes nothing: it is refused, and the reason says so.
_SENT_STATES = ("done", "sending", "sent")


def apply_correction(task: dict, text: str, _quote_checked: bool = False, infer: bool = True) -> None:
    """Redraft a task from the owner's correction (works from Telegram OR the cockpit API). `infer=False` for a
    redraft that is not him teaching a rule (a note on the deal, a quotation now attached)."""
    _now = store.get_task(task["id"]) or task
    if _now.get("kind") in tuple(EMAIL_RENDER_KINDS) + ("wa_reply",) and _now.get("status") in _SENT_STATES:
        raise SentAlready(f"Card #{task['id']} has already been sent, so a correction cannot change it. "
                          "Ask for a follow-up email instead.")
    # a link in his words is REAL: kept on the card before anything else reads or rewrites the text
    task = _remember_owner_links(task, text)
    _rq0 = task.get("request") or {}
    _did0 = _rq0.get("deal_id") or task.get("deal_id")
    if not _quote_checked and _did0 and (task["kind"] in EMAIL_RENDER_KINDS or (
            task["kind"] == "quotation" and not _rq0.get("proposal_card"))):
        _qi = _quote_intent(text, guarded=task["kind"] in EMAIL_RENDER_KINDS)
        if _qi:
            _skill0, _co0 = store.get_skill(task["skill_id"]), store.get_company(task["company_id"])
            _for = task["id"] if task["kind"] in EMAIL_RENDER_KINDS else _rq0.get("for_email")
            try:
                r = build_quote_from_words(_co0, _did0, text, _qi, for_email=_for)
            except Exception as _bq:  # noqa: BLE001 - a failed quotation build never swallows his correction
                import traceback
                traceback.print_exc()
                r = {"ok": False, "msg": f"Quotation not rebuilt ({type(_bq).__name__}: {str(_bq)[:160]}). The email "
                                         "was redrafted from your words; say on the quotation card what to change."}
                if task["kind"] in EMAIL_RENDER_KINDS:
                    _rqx = dict((store.get_task(task["id"]) or task).get("request") or {})
                    _rqx["card_problem"] = r["msg"]
                    store.update_task(task["id"], request=_rqx)
                    _qi = None      # the email still follows his words, below
            if r.get("unchanged"):
                _qi = None     # the quotation already says it: these words are about the email, redraft it below
        if _qi:
            if task["kind"] in EMAIL_RENDER_KINDS:
                rq = dict((store.get_task(task["id"]) or task).get("request") or {})
                if r.get("ok"):
                    rq.update({"waiting_quote": r["card"], "pending_instruction": text,
                               "card_problem": f"Waiting for quotation {r['number']} on card #{r['card']}: approve it "
                                               "and this email is redrafted with it attached."})
                    store.update_task(task["id"], request=rq, status="awaiting_correction")
                else:
                    rq["card_problem"] = r.get("msg")
                    store.update_task(task["id"], request=rq)
            store.log_decision(task["id"], (_skill0 or {}).get("id"), "owner", "correct", note=text,
                               snapshot={"quotation": r.get("number"), "quotation_card": r.get("card")})
            notifications.notify(("Quotation ready to approve" if r.get("ok") else "Quotation not built"),
                                 r.get("msg") or "", priority="high", category="approval",
                                 company_id=task.get("company_id"), target_type="task",
                                 target_id=str(r.get("card") or task["id"]))
            tg.send(f"Card #{task['id']}: {r.get('msg')}")
            return
    if (task.get("request") or {}).get("kind") == "deal_pick":      # "which deal is this?" answered
        from . import events
        events.answer_which_deal(task, text)
        return
    if task["kind"] == "blog_menu":   # a reply on the menu = his picks (or 'more'); never a streak event
        r = menu_reply(task, text)
        if r.get("blocked"):
            tg.send(f"Card #{task['id']}: {r['error']}")
        return
    if (task.get("request") or {}).get("kind") == "signed_quotation" and _signed_reply(task, text):
        return      # "they signed v2": re-matched by code, the card restamped; anything else redrafts as usual
    skill = store.get_skill(task["skill_id"])
    company = store.get_company(task["company_id"])
    if (task.get("request") or {}).get("kind") == "storyboard":
        # A STORYBOARD IS REVISED IN PLACE (26 Oct 2026): the words he asks to change change, frames may be dropped
        # or reordered but never invented, and the next version is filed on this card.
        from . import storyboard
        try:
            storyboard.revise(task, text)
            return          # never the email redraft: it overwrote a storyboard card's summary (card 1480, 26 Oct)
        except Exception as _se:  # noqa: BLE001
            notifications.notify(f"Card #{task['id']}: the storyboard could not be revised",
                                 f"{type(_se).__name__}: {str(_se)[:200]}", category="approval",
                                 company_id=task.get("company_id"), target_type="task", target_id=str(task["id"]))
            return
    if (task.get("request") or {}).get("kind") == "approval_deck":
        # AN APPROVAL DECK IS REBUILT, NOT REWRITTEN (12 Nov 2026): its words are the team's own, from the guidance
        # document and the script in the Drive folder, so a reply rebuilds from the folder and every code stays
        # pinned to its item. A note asking for new copy is answered plainly, never guessed at.
        from . import approval
        try:
            if approval.revise(task, text):
                return
        except Exception as _ae:  # noqa: BLE001
            notifications.notify(f"Card #{task['id']}: the approval deck could not be rebuilt",
                                 f"{type(_ae).__name__}: {str(_ae)[:200]}", category="approval",
                                 company_id=task.get("company_id"), target_type="task", target_id=str(task["id"]))
            return
    if (task.get("request") or {}).get("kind") == "creative_proposal":
        # A CREATIVE PROPOSAL IS REVISED IN PLACE (15 Sep 2026): only the parts his words touch re-run
        # (location, concept, beats, frames, price, copy), the deck is filed as the next version on this card.
        from . import creative
        try:
            if creative.revise(task, text):
                return
        except Exception as _ce:  # noqa: BLE001
            notifications.notify(f"Card #{task['id']}: the creative proposal could not be revised",
                                 f"{type(_ce).__name__}: {str(_ce)[:200]}", category="approval",
                                 company_id=task.get("company_id"), target_type="task", target_id=str(task["id"]))
            return
    if task.get("kind") == "quotation" and _quote_card_feedback(task, skill, company, text):
        return
    if task.get("kind") == "quotation" and not re.search(
            r"\b(price|prices|priced|pricing|total|aed|quotation|quote|vat|cost|costs|figure|discount|budget|"
            r"cheaper|expensive|per day|day rate)\b|\d{2,3},?\d{3}", text, re.I):
        # DECK FEEDBACK ON THE QUOTATION CARD (17 Sep 2026): once a proposal is approved its deck rides on the
        # quotation card and the proposal card is closed, so "add a line on page four" lands here. Words
        # about the deck revise the deck of the proposal this quotation came from and re-attach it; words
        # about money stay with the quotation.
        _qn = (task.get("request") or {}).get("number")
        _p = db.one("select * from tasks where request->>'kind'='proposal' and request->>'quotation_number'=%s "
                    "order by id desc limit 1", (_qn,)) if _qn else None
        if _p:
            try:
                if _revise_proposal(_p, store.get_skill(_p["skill_id"]) or skill, company, text, quote_card=task):
                    return
            except Exception as _pe:  # noqa: BLE001
                tg.send(f"Card #{task['id']}: couldn't revise the deck ({type(_pe).__name__}: {_pe}).")
                return
    if (task.get("request") or {}).get("kind") == "proposal":
        # A PROPOSAL CARD REBUILDS ITS DECK from his feedback (15 Sep 2026); a failure is said, never a
        # worker redraft of the summary text in the deck's place.
        try:
            if _revise_proposal(task, skill, company, text):
                return
        except Exception as _pe:  # noqa: BLE001
            tg.send(f"Card #{task['id']}: couldn't revise the proposal ({type(_pe).__name__}: {_pe}).")
            notifications.notify(f"Card #{task['id']}: the proposal could not be revised",
                                 f"{type(_pe).__name__}: {str(_pe)[:200]}. The card still holds the last version.",
                                 category="approval", company_id=task.get("company_id"),
                                 target_type="task", target_id=str(task["id"]))
            return
    store.reset_streak(skill["id"])   # the owner corrected a Manager-passed draft → streak breaks
    old = task.get("draft")
    if task["kind"] in ("newsletter_review", "newsletter_send"):
        # A BUILT ISSUE IS REBUILT, never re-summarised (card 599, 13 Sep 2026): compose again from the idea
        # plus every correction, re-send the [TEST], replace artifact + title + summary. Rule inference still runs.
        r = newsletter.correct_issue(task, skill, company, text)
        if not r.get("ok"):
            tg.send(f"Card #{task['id']}: couldn't rebuild the newsletter ({r.get('error')}).")
            return
        store.log_decision(task["id"], skill["id"], "owner", "correct", note=text,
                           snapshot={"old": old, "new": r.get("subject")})
        _maybe_propose_rule(task, skill, text, old or "", r.get("subject") or "")
        return
    # A QUOTATION PREP CARD DOES THE WORK. His answer on the card is the brief: build the real quotation
    # instead of redrafting a checklist about it (owner, 11 Sep 2026). Falls through to an ordinary
    # redraft only when there is nothing to build from yet.
    if _is_quotation_prep(task) and _cancels_work(text):
        # "NOT NEEDED" ON THE PREP CARD (owner, 14 Oct 2026): the card closes and takes the owed work with it,
        # instead of his words being read as the brief for the quotation
        closed = _cancel_owed_work(task, f"owner on card #{task['id']}: {text[:120]}")
        rq = dict(task.get("request") or {})
        rq["cancelled_reason"] = text[:300]
        store.update_task(task["id"], status="cancelled", request=rq)
        store.log_decision(task["id"], skill["id"], "owner", "cancel", note=text)
        tg.send(f"Card #{task['id']} cancelled: not needed. Closed: {', '.join(closed) or 'nothing else open'}.")
        return
    if _is_quotation_prep(task):
        try:
            if _prep_build_quotation(task, skill, company, text):
                return
        except Exception as _pe:  # noqa: BLE001 — never lose his words: the redraft below still runs
            tg.send(f"Card #{task['id']}: couldn't build the quotation ({_pe}); redrafting the note instead.")
    site = _site_for(task, company)

    if site:
        from . import blog
        info = db.setting_get(f"wp:{task['id']}") or {}
        stored = db.setting_get(f"blog_build:{task['id']}") or {}
        c, imgs = stored.get("content"), stored.get("images")
        if c:   # SURGICAL revision: change ONLY what was asked, REUSE the same images, UPDATE the same WP post
            new_c = blog.revise_surgical(company["id"], c, text)
            art = blog.render(company["id"], new_c, imgs or {})
            db.setting_set(f"blog_build:{task['id']}", {"content": new_c, "images": imgs})
        else:   # legacy card with no stored content — fall back to a full redraft (old behaviour)
            art = worker.draft_article(skill, company, task["request"], correction=text)
        pid = info.get("post_id")
        if pid:
            r = site.update(pid, art["title"], art["html"])  # edit the EXISTING draft in place
            preview = r.get("preview") or info.get("preview")
        else:
            post = site.stage_draft(art["title"], art["html"])
            pid, preview = post["id"], post.get("preview")
        db.setting_set(f"wp:{task['id']}", {"post_id": pid, "preview": preview,
                                            "edit": info.get("edit"), "title": art["title"]})
        # the card body is READABLE text + the preview link — NEVER the raw post HTML (it was showing as code)
        task = store.update_task(task["id"],
                                 draft="Updated with your change. Open the preview link below to review the "
                                       "formatted post, then approve to schedule.",
                                 status="awaiting_approval", attempts=task["attempts"] + 1)
        store.log_decision(task["id"], skill["id"], "owner", "correct", note=text)
        msg2 = tg.send(_fmt_blog(company, skill, art, None, preview), _blog_buttons(task["id"]))
        store.update_task(task["id"], tg_message_id=msg2["message_id"])
        _maybe_propose_rule(task, skill, text, old or "", _html_to_text(art["html"]))   # text, not tags
        return

    if task["kind"] == "blog_idea":   # text-draft stage: SURGICALLY revise the FULL content (text), NO HTML/images
        from . import blog
        c = (task.get("request") or {}).get("content") or {}
        new_c = blog.revise_surgical(company["id"], c, text) if c else blog.compose(company["id"], text)
        new_text = blog.content_text(new_c)
        _r = task.get("request") or {}
        _keep = ({"attachments": _r["attachments"], "attachment_names": _r.get("attachment_names") or []}
                 if _r.get("attachments") else {})
        store.update_task(task["id"], title=(new_c.get("title") or task.get("title")), draft=new_text,
                          status="awaiting_approval",
                          request={"brief": _r.get("brief", ""), "content": new_c, **_keep},
                          attempts=task["attempts"] + 1)
        store.log_decision(task["id"], skill["id"], "owner", "correct", note=text, snapshot={"old": old, "new": new_text})
        _maybe_propose_rule(task, skill, text, old or "", new_text)
        return

    if task["kind"] == "newsletter_idea":   # ideation stage: refine the TEXT idea only; HTML build is a LATER stage
        new = provider.think(
            "You refine a NEWSLETTER IDEA at the ideation stage. Output ONLY a short, plain-text idea/concept "
            "(a few sentences: the suggested topic, the angle, and a CTA). NEVER write HTML, markup, or code, and do "
            "not build the email - this is just the idea; the full HTML build is a separate, later stage.",
            f"Company: {company['name']}.\nCurrent idea:\n{old}\n\nOperator's revision:\n{text}\n\n"
            "Rewrite the idea text to incorporate the revision. Plain text only.",
            model=worker._model_for(skill))   # respect the skill's model tier (Sonnet during the trial)
        store.update_task(task["id"], draft=new, status="awaiting_approval", attempts=task["attempts"] + 1)
        store.log_decision(task["id"], skill["id"], "owner", "correct", note=text, snapshot={"old": old, "new": new})
        _maybe_propose_rule(task, skill, text, old or "", new or "")   # learn from ideation feedback too
        return

    # "No email needed here" is valid feedback, not a revision request: dismiss the card instead of
    # stubbornly redrafting (bit card #330 — a tender that answers through the supplier portal), and
    # still run the rule inference so the owner gets the add-as-rule offer (universal or local).
    if task["kind"] in ("email_reply", "email_draft", "project_plan"):
        u = _understand_correction(task, text)                     # ONE reading of the owner's words
        if u.get("no_reply") and _quotes_draft(text, old or ""):
            # "no need  We will get this over to you shortly." dismissed card 701 as 'no reply needed'
            # (16 Sep 2026). Words lifted from the draft mean REMOVE THEM, never 'send nothing'.
            u["no_reply"] = False
            u["reply_instruction"] = u.get("reply_instruction") or f"Remove this from the draft: {text}"
        if u.get("no_reply"):
            store.update_task(task["id"], status="rejected")
            store.log_decision(task["id"], skill["id"], "owner", "dismiss_no_reply", note=text,
                               snapshot={"old": old})
            if task.get("tg_message_id"):
                tg.edit(task["tg_message_id"], f"\u2717 Dismissed - no reply needed ('{skill['name']}').")
            _maybe_propose_rule(task, skill, text, old or "",
                                "(no email sent - the owner said no reply is needed)")
            return
        task, text = _apply_understood(task, u, text)              # every channel applied deterministically
        if task["kind"] != "project_plan":
            task = _prebook_meeting(task) or task   # a stamped meeting -> real Meet link for the drafter
    _CORRECTION_NOW.set(text or "")     # his words on THIS redraft, not logged yet: the call-times gate reads them
    try:
        if task.get("kind") == "wa_reply" and (task.get("request") or {}).get("auto_reply") and old:
            # THE ACKNOWLEDGEMENT IS FIXED TEXT, so a correction edits it rather than redrafting: the worker
            # re-read the AUTO REPLY rule and put the same words back (card 1188: "say Rashad from Sky Vision
            # will be in touch" came back as Sensa Productions, unchanged).
            try:
                new = (provider.think(
                    "You edit a short WhatsApp acknowledgement sent on behalf of a company. Apply the owner's "
                    "instruction and keep everything else: the greeting, the phone number, the sentence shape. "
                    "If he names a different company or brand, that brand REPLACES the company everywhere in the "
                    "message, never added beside it. His words are often voice-transcribed, so a person's name in "
                    "them that SOUNDS like a name already in the message IS that person: keep the spelling already "
                    "in the message. Write brand names with their usual spacing (two words where the brand is two "
                    "words). Return the message only, no quotes, no commentary.",
                    f"MESSAGE:\n{old}\n\nOWNER'S INSTRUCTION:\n{text}", model=provider.MODEL_ROUTER,
                    max_tokens=300, purpose="wa-ack-edit", company=company.get("slug")) or "").strip().strip('"')
            except Exception as _e:  # noqa: BLE001
                print(f"[wa-ack-edit] {type(_e).__name__}: {_e}", flush=True)
                new = ""
            if new:
                new = _keep_team_names(company, old, new)
                store.update_task(task["id"], draft=new, status="awaiting_approval",
                                  attempts=task["attempts"] + 1)
                store.log_decision(task["id"], skill["id"], "owner", "correct", note=text,
                                   snapshot={"old": old, "new": new})
                return
        dreq = _request_for_draft(task)
    finally:
        _CORRECTION_NOW.set("")
    new = worker.draft(skill, company, dreq, correction=text, prev_draft=old)
    new = _ensure_clean_email(skill, company, dreq, new, prev=old, owner=text)
    _mm = _identity_mismatch(new, (dreq.get("from_email") or ""), company)
    if _mm:                                   # a correction can reintroduce it: same guard, same place
        print(f"[identity] task {task['id']} (correction): {_mm}", flush=True)
        new = _ensure_clean_email(skill, company, dreq,
                                  worker.draft(skill, company, dreq, correction=text, prev_draft=new,
                                               manager_feedback=[_mm]), prev=old, owner=text)
    new = _hold_corrections(task["id"], new, text)     # what he corrected earlier on this email stays corrected
    # corrections bypass the Manager by design (the owner is reviewing personally) — clear any verdict
    # from the PREVIOUS pass so a stale flag never scares the owner off his own corrected draft
    task = store.update_task(task["id"], draft=new, status="awaiting_approval", manager=None,
                             attempts=task["attempts"] + 1)
    _CORRECTION_NOW.set(text or "")
    try:
        _maybe_extract_meeting(task, new)
    finally:
        _CORRECTION_NOW.set("")
    # A SLOT CONFIRMED BY A CORRECTION IS BOOKED NOW, like a first draft's (23 Sep 2026): "arrange the call for
    # 3pm tomorrow" on card 876 stamped the meeting but nothing was booked, so the redraft promised "we will
    # send over the Google Meet link" with no link and no event. Same pattern as the first-draft path above:
    # book, and if the real link is not in the body, redraft once with it in front of the writer.
    if task.get("kind") in EMAIL_RENDER_KINDS:
        _booked = _prebook_meeting(store.get_task(task["id"]))
        _link = (((_booked or {}).get("request") or {}).get("meeting") or {}).get("meet") or ""
        if _link and _link not in (new or ""):
            task = _booked
            _dreq = _request_for_draft(task)
            new = _ensure_clean_email(skill, company, _dreq,
                                      worker.draft(skill, company, _dreq, correction=text, prev_draft=new),
                                      owner=text)
            new = _hold_corrections(task["id"], new, text)
            task = store.update_task(task["id"], draft=new)
    store.log_decision(task["id"], skill["id"], "owner", "correct", note=text, snapshot={"old": old, "new": new})
    msg2 = tg.send(_fmt(task, skill, company, None), _approval_buttons(task["id"]))
    store.update_task(task["id"], tg_message_id=msg2["message_id"])
    if infer:
        _maybe_propose_rule(task, skill, text, old or "", new or "")


def _deal_participants(company_id: int, deal_id, to_email: str) -> list:
    """EVERYONE ON A DEAL STAYS COPIED (owner, 24 Sep 2026): the external people who have been on ANY message of
    this deal, ours or theirs (Mounir at UAS was on two replies, then dropped from the Meet-link note because the
    adopted thread message happened to carry no cc). Sources: the deal's cards (thread participants, added cc,
    extra To, recipients) and what their sends really carried. Our own addresses and the To recipient are left
    out; the envelope's never_cc and cc_remove still apply afterwards."""
    from .identity import OWN_COMPANY_DOMAINS
    out, seen = [], {(to_email or "").lower()}
    if not deal_id:
        try:
            _co = store.get_company(company_id) or {}
            ds = crm.active_deals_for_email(to_email, _co.get("slug")) if to_email else []
            deal_id = ds[0]["id"] if len(ds) == 1 else None
        except Exception:  # noqa: BLE001
            deal_id = None
    if not deal_id:
        return []
    blob = []
    for t in db.query("select id, request from tasks where deal_id=%s and kind in ('email_reply','email_draft') "
                      "and status <> 'rejected' order by id", (int(deal_id),)):
        r = t.get("request") or {}
        blob += list(r.get("thread_cc") or []) + list(r.get("cc_extra") or []) + list(r.get("to_extra") or [])
        blob.append((r.get("inquiry") or {}).get("email") or "")
        for d in db.query("select snapshot from decisions where task_id=%s and action='send'", (t["id"],)):
            sn = d.get("snapshot") or {}
            blob += [str(sn.get("to") or ""), str(sn.get("cc") or "")]
    try:   # the cast: everyone still involved is copied, anyone who left never is (cast.py, 17 Oct 2026)
        from . import cast
        blob += cast.copied(deal_id, to_email)
        seen |= cast.left(deal_id)
    except Exception:  # noqa: BLE001
        pass
    for a in re.findall(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", " ".join(str(x) for x in blob)):
        al = a.lower().strip(".")
        if al in seen or al.split("@")[-1] in OWN_COMPANY_DOMAINS:
            continue
        if any(k in al for k in ("noreply", "no-reply", "mailer-daemon", "notifications@", "calendar-", "postmaster", "bounce")):
            continue
        seen.add(al)
        out.append(al)
    return out[:12]


def _client_contact_named(name: str, deal_id=None, contact_email: str = "") -> str:
    """The CLIENT-side person the owner just named, resolved to a real address from the CRM.

    Scoped deliberately: the people on THIS deal, then everyone at the same account, then the same
    email domain as the recipient. Never a global name search - "copy Sarah in" must never reach a
    Sarah at another client. Returns "" when nothing matches, so the caller can say so."""
    n = (name or "").strip().lower()
    if not n:
        return ""

    def _hit(full: str, email: str) -> bool:
        # SPELLING IS FORGIVEN (24 Sep 2026: "Hendrick" for Hendrik-Jan on card 889 resolved nothing): a name
        # matches when the typed word and a name token share their first five letters, or one contains the other
        toks = set(re.split(r"[^a-z]+", (full or "").lower())) | set(re.split(r"[^a-z]+", (email or "").lower().split("@")[0]))
        q = re.sub(r"[^a-z]", "", n.split()[0]) if n.split() else n
        return any(t and (t == q or t.startswith(q) or q.startswith(t) or (len(q) >= 5 and t[:5] == q[:5])) for t in toks)

    try:
        if deal_id:      # people already listed on the deal
            d = db.one("select contacts, account_id from crm_projects where id=%s", (int(deal_id),)) or {}
            for c in (d.get("contacts") or []):
                if c.get("email") and _hit(c.get("name") or "", c["email"]):
                    return c["email"]
            if d.get("account_id"):
                for r in db.query("select first_name, last_name, email from crm_master where "
                                  "account_id=%s and coalesce(email,'')<>''", (d["account_id"],)):
                    if _hit((r.get("first_name") or "") + " " + (r.get("last_name") or ""), r["email"]):
                        return r["email"]
        if contact_email:    # the recipient's own client account, whether or not the card carries a deal
            acc = db.one("select account_id from crm_master where lower(email)=lower(%s)", (contact_email.strip(),)) or {}
            if acc.get("account_id"):
                for r in db.query("select first_name, last_name, email from crm_master where account_id=%s and "
                                  "coalesce(email,'')<>''", (acc["account_id"],)):
                    if _hit((r.get("first_name") or "") + " " + (r.get("last_name") or ""), r["email"]):
                        return r["email"]
        dom = (contact_email or "").split("@")[-1].lower()      # a colleague on the same domain
        if dom:
            for r in db.query("select first_name, last_name, email from crm_master where "
                              "lower(email) like %s", ("%@" + dom,)):
                if _hit((r.get("first_name") or "") + " " + (r.get("last_name") or ""), r["email"]):
                    return r["email"]
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _stamp_when(phrase: str):
    """CODE resolves the owner's time phrase (rebuild Stage 3: one date-stamper, deterministic first).
    Weekday names, 'tomorrow', 'today' and explicit dates never touch a model — a weekday always means
    the NEXT occurrence of that day. Anything else falls back to the shared LLM parser (still validated)."""
    tz = timezone(timedelta(hours=4))
    now = datetime.now(tz)
    ph = (phrase or "").strip().lower()
    days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    for i, d in enumerate(days):
        if d in ph:
            ahead = (i - now.weekday()) % 7 or 7
            return (now + timedelta(days=ahead)).replace(hour=9, minute=0, second=0, microsecond=0)
    if "tomorrow" in ph:
        return (now + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    if "today" in ph:
        return now.replace(hour=min(now.hour + 2, 20), minute=0, second=0, microsecond=0)
    m = re.search(r"\b(\d{1,2})\s*(?:st|nd|rd|th)?\s+(january|february|march|april|may|june|july|august|"
                  r"september|october|november|december)\b", ph)
    if m:
        months = ["january", "february", "march", "april", "may", "june", "july", "august", "september",
                  "october", "november", "december"]
        mo = months.index(m.group(2)) + 1
        yr = now.year + (1 if (mo, int(m.group(1))) < (now.month, now.day) else 0)
        try:
            return datetime(yr, mo, int(m.group(1)), 9, 0, tzinfo=tz)
        except ValueError:
            return None
    try:
        return reminders.parse_when(phrase)
    except Exception:  # noqa: BLE001
        return None


def _quotes_draft(text: str, draft: str) -> bool:
    """True when the correction contains a run of five or more words that appears in the draft: the
    owner is pointing at a line, not talking about the card."""
    norm = lambda s: re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower())  # noqa: E731
    words, d = norm(text).split(), " " + " ".join(norm(draft).split()) + " "
    return any(" " + " ".join(words[i:i + 5]) + " " in d for i in range(max(0, len(words) - 4)))


def _understand_correction(task: dict, text: str) -> dict:
    """ONE reading of the owner's correction (rebuild Stage 3), replacing four sequential model calls
    that could disagree. The model splits his words into channels; CODE applies every channel
    deterministically (real mailboxes, real library files, code-stamped dates)."""
    senders = _company_senders(task["company_id"])
    roster = ", ".join(f"{w} <{v['email']}>" for w, v in senders.items()) or "(none)"
    try:
        out = provider.think_json(
            worker._now_line() + " You read the OWNER'S spoken feedback on an email draft. It may mix "
            "several channels. Split it FAITHFULLY into JSON: "
            '{"no_reply": true ONLY if he says no email should be sent at all: \'no reply needed\', \'don\'t '
            "respond', 'skip this', 'no email'. NOT when 'no need' or 'don't say' is followed by words from "
            "the draft: that means REMOVE those words, so it is a reply_instruction. "
            '"reply_instruction": "<everything that concerns the email reply content itself>", '
            f'"from": "<first name of a new sender if he asks to change who it is sent from; known team: {roster}>", '
            '"to_add": ["<first names/emails he wants ADDRESSED directly, i.e. on the To line>"], '
            '"subject": "<the new SUBJECT LINE, only if he asks to CHANGE THE SUBJECT or to start a NEW thread/email with a subject: his words for it in SENTENCE CASE (only the first word and proper names capitalised), nothing added. NEVER when he asks to put the email on an EXISTING thread: that is the thread channel>", '
            '"thread": "<ONLY when he asks to put/send/keep this email on an EXISTING email thread or conversation (\'put it on the batch 2 thread\', \'reply on our latest thread\', \'keep it in the Marasi Bay thread\'): the words he uses to name that thread, or \'latest\' when he names none>", '
            '"cc_add": ["<first names to add on cc>"], '
            '"cc_remove": ["<first names or exact emails to drop from cc>"], '
            '"attach_documents": ["<standing company documents he asks to ATTACH TO THIS EMAIL NOW, e.g. \'attach the '
            "trade licence'. NEVER a document he says we WILL send later, shortly, today or separately ('tell him we "
            "will send the deck and portfolio shortly'): that is wording for the reply, so it goes in "
            'reply_instruction and nothing is attached>"], '
            '"detach_documents": ["<attached documents he asks to REMOVE from the email, by name>"], '
            '"detach_all": true ONLY if he asks to remove EVERY attachment: \'remove any attachments\', \'no '
            "attachments', 'take all the files off', 'send it without attachments'. "
            '"reminders": [{"title": "<self-contained>", "when_phrase": "<his EXACT time words verbatim, '
            "e.g. 'Monday morning', 'tomorrow', '31 August' - never resolve it yourself\"}], "
            '"deal_context": ["<a FACT about this opportunity worth keeping for every future email on it: who decides '
            "and their roles, dates and deadlines, budget signals, what they liked or rejected, what was agreed on a "
            "call. Self-contained, one sentence each. NEVER a rule about how we write (that is a rule, offered "
            'separately), never wording for this email>"], '
            '"retract": ["<anything he says we did NOT promise, do NOT owe, or that is NOT needed (e.g. \'we never '
            "committed to a separate quote\', \'they didn't ask for the drone option\'), one item each, in his words>\"], "
            '"prep": [{"title": "<short imperative>", "brief": "<internal work to prepare, incl. stated '
            'deadline>"}]} '
            "prep is ONLY for work outside this email (build a document, research something). Changes to "
            "THIS email or card — its attachments, cc, sender, content — always go through their own "
            "channels above, NEVER into prep. "
            "- empty/false for anything not asked. Never invent dates or names.",
            (text or "")[:1200], model=provider.MODEL_FAST, max_tokens=700,
            purpose="understand-correction",   # Sonnet, owner-approved 2026-08-30: reading his mixed
            # spoken corrections is interpretation, not plumbing — Haiku repeatedly misread it
            company=(store.get_company(task["company_id"]) or {}).get("slug"))
        return out if isinstance(out, dict) else {}
    except Exception:  # noqa: BLE001 - on failure the whole text goes to the drafter, old behaviour
        return {}


_DETACH_ALL = re.compile(
    r"\b(?:remove|take (?:off|out)|drop|strip|delete|clear|detach|lose|get rid of)\b[^.?!]{0,25}?"
    r"\b(?:all|any|every|the|both|those|these)\s+(?:of the\s+)?(?:attachments?|attached files?|files|documents|pdfs?)\b|"
    r"\bno attachments?\b|\bwithout (?:any |the )?attachments?\b|\bnothing attached\b|\bdon'?t attach anything\b", re.I)
_ATTACH_VERB = re.compile(r"\battach(?!ments?\b)|\benclos", re.I)
_REMOVAL = re.compile(r"\b(?:remove|take (?:off|out)|drop|strip|delete|detach|don'?t|do not|no need to|never)\b"
                      r"(?:(?!\band\b|\bthen\b|\bbut\b)[^.?!,;]){0,60}", re.I)     # stops at "and": "remove X and attach Y"


_ON_THREAD = re.compile(r"\b(?:thread|email chain|e-?mail trail|trail|conversation)s?\b", re.I)
_NEW_THREAD = re.compile(r"\b(?:new|fresh|separate)\s+(?:e-?mail\s+)?(?:thread|chain|conversation|e-?mail)\b|"
                         r"\bstart\s+(?:a\s+)?(?:new|fresh|separate)\b", re.I)
_NOT_NEW = re.compile(r"\b(?:do\s*n[o']?t|don'?t|never|not|no)\b[^.?!]{0,25}\b(?:new|fresh|separate)\b", re.I)


def _wants_new_thread(text: str) -> bool:
    """His words ask for a NEW conversation ('create a new email thread', 'start a fresh email'), and do not
    say the opposite ('do not create a new one')."""
    t = text or ""
    return bool(_NEW_THREAD.search(t)) and not _NOT_NEW.search(t)


def _detach_all_asked(text: str) -> bool:
    return bool(_DETACH_ALL.search(text or ""))


# "INCLUDE OUR AI CAPABILITIES PDF" IS AN ATTACHMENT (Shurooq card 1488, 26 Oct 2026): only attach / enclose counted,
# so the deck was dropped and the writer promised to "separately send over" it. Include / add / put in a document
# counts too, unless the same sentence puts it in the future ("we will include the deck next week").
_INCLUDE_DOC = re.compile(r"\b(?:include|add|put in|pop in|stick in)\b[^.?!;\n]{0,60}?\b(?:pdf|deck|document|doc|file|"
                          r"profile|brochure|portfolio|presentation|licen[cs]e|certificate|quotation|proposal)s?\b", re.I)
_LATER = re.compile(r"\b(?:will|shall|going to|later|separately|shortly|soon|next week|tomorrow)\b|'ll\b", re.I)


def _attach_asked(text: str) -> bool:
    """His words ask to ATTACH something to this email ('attach the trade licence', 'enclose the profile', 'include
    our AI capabilities pdf'), outside any removal phrase. 'We will send the deck shortly' asks for nothing."""
    t = _REMOVAL.sub(" ", _DETACH_ALL.sub(" ", text or ""))
    if _ATTACH_VERB.search(t):
        return True
    return any(_INCLUDE_DOC.search(s) and not _LATER.search(s) for s in re.split(r"[.?!;\n]", t))


_ALL_FROM = re.compile(r"^(?:all|everyone|everybody|anyone|anybody|the)?\s*(?:of\s+)?(?:the\s+)?(?:people|guys|team|"
                       r"contacts|folks)?\s*(?:from|at|of)?\s*(?:the\s+)?", re.I)


def _people_matching(words: str, emails: list, deal_id=None) -> list:
    """The addresses among `emails` that his words name: an address, a domain or organisation ("Gambit" is
    gambit.ae; "everyone from Gambit"), or a person by name or by the role the deal records for them."""
    w = _ALL_FROM.sub("", (words or "").strip().lower()).strip(" .,'\"")
    ems = list(dict.fromkeys(e.lower().strip(".") for e in emails if e and "@" in e))
    if not w:
        return []
    if "@" in w:
        return [e for e in ems if e == w]
    names = {}
    if deal_id:
        try:
            for c in (db.one("select contacts from crm_projects where id=%s", (int(deal_id),)) or {}).get("contacts") or []:
                if c.get("email"):
                    names[c["email"].lower()] = f"{c.get('name') or ''} {c.get('role') or ''}".lower()
        except Exception:  # noqa: BLE001
            pass
    toks = [t for t in re.split(r"[^a-z0-9]+", w) if len(t) > 2 and t not in
            {"the", "all", "people", "guys", "team", "contacts", "folks", "everyone", "everybody", "from", "and", "copy"}]
    if not toks:
        return []
    out = []
    for e in ems:
        dom = e.split("@")[-1].split(".")[0]
        label = names.get(e, "")
        if (w.replace(" ", "") == dom or (all(t in dom or t in label.split() or
                                                       any(t == x.strip("()") for x in label.split()) for t in toks))):
            out.append(e)
    return out


def _apply_understood(task: dict, u: dict, text: str) -> tuple:
    """Deterministically apply every non-reply channel of an understood correction; returns the (possibly
    refreshed) task and the text the DRAFTER should receive."""
    req = dict(task.get("request") or {})
    changed, created = False, []
    senders = _company_senders(task["company_id"])
    frm = (u.get("from") or "").strip().lower()
    if frm and frm in senders:
        req["from_email"], req["mailbox_rt"] = senders[frm]["email"], senders[frm]["rt_key"]
        if req.get("thread"):
            # A NEW SENDER KEEPS THE THREAD (owner, 20 Nov 2026, card 1461): the thread id is mailbox-local, so it
            # used to be blanked and the email went out as a new conversation. The reply headers (Message-Id,
            # References) are what chain it for the client, and they work from any mailbox; the new sender's OWN
            # thread id is looked up by that Message-Id.
            _th = req["thread"]
            req["thread"] = {**_th, "id": threads._thread_in_mailbox(
                req["mailbox_rt"], _th.get("msg_id") or "",
                _inbox_client_company((store.get_company(task["company_id"]) or {}).get("slug") or ""))}
        changed = True
    # "PUT IT ON THE X THREAD" IS A THREAD, NOT A SUBJECT (owner, 20 Nov 2026). There was no thread channel, so the
    # reader filed the thread's name as a new SUBJECT, and a new subject starts a new conversation: D-Marin card 1464
    # ("put the email on this thread D-Marin Marasi Bay Marina Brand Video Shoot...") and HBMSU card 1642 (three times
    # "it should be in our Learn from anywhere batch 2 email thread, do not create new one") both went out on NEW
    # threads. His words decide it by code: thread words without an explicit "new thread" are a pick, never a subject.
    _tw = str(u.get("thread") or "").strip()
    if not _tw and u.get("subject") and _ON_THREAD.search(text or "") and not _wants_new_thread(text):
        _tw, u = str(u["subject"]), {**u, "subject": ""}
    if _tw and not _wants_new_thread(text):
        if u.get("subject") and not re.search(r"\bsubject\b", text or "", re.I):
            u = {**u, "subject": ""}
        _r = threads.choose(task, req, words=_tw, actor="owner")
        if _r.get("ok"):
            created.append(f"on the thread '{_r['subject']}'")
            req.pop("card_problem", None)
        else:
            req["card_problem"] = (f"Could not find an email thread with them called '{_tw}'. Pick it from the "
                                   "thread list on the card.")
        changed = True
    # HIS SUBJECT IS THE SUBJECT (21 Sep 2026): "change the subject to media content quotation" on card 837 went
    # to the body writer, who cannot touch a subject line, and the card came back unchanged. A subject he sets
    # starts its OWN conversation: the adopted thread is dropped (its subject would be written straight back,
    # and Gmail only chains a message whose subject matches) and is not adopted again; the people in copy stay.
    subj = re.sub(r"\s+", " ", str(u.get("subject") or "")).strip(" .\"'")
    if subj and len(subj) <= 160:
        subj = subj[0].upper() + subj[1:]
        req["inquiry"] = {**(req.get("inquiry") or {}), "subject": subj}
        req["new_thread"] = True
        req.pop("thread", None)
        changed = True
    tos = []
    for c in (u.get("to_add") or []):
        c = str(c).strip()
        if "@" in c:
            tos.append(c)
        else:   # a first name: match it against the people already on this email
            for pool in ((req.get("cc_extra") or []), (req.get("thread_cc") or [])):
                for a in pool:
                    if c.lower() and c.lower() in str(a).lower().split("@")[0].replace(".", " "):
                        tos.append(str(a))
    if tos:
        req["to_extra"] = sorted(set((req.get("to_extra") or []) + tos))
        req["cc_extra"] = [e for e in (req.get("cc_extra") or []) if e not in req["to_extra"]]
        changed = True
    # "Copy Hussein in" used to resolve ONLY against our own team, so naming the CLIENT's colleague
    # matched nothing and was dropped in silence - the correction reported success and the cc was
    # unchanged (card 454, 3 Sep 2026). Resolve a bare address, then our team, then the people on THIS
    # deal and account, and say so out loud when a name cannot be resolved.
    adds, unresolved = [], []
    for c in (u.get("cc_add") or []):
        if not isinstance(c, str) or not c.strip():
            continue
        c = c.strip()
        if "@" in c:
            adds.append(c)
            continue
        if c.lower() in senders:
            adds.append(senders[c.lower()]["email"])
            continue
        hit = _client_contact_named(c, task.get("deal_id") or req.get("deal_id"),
                                    (req.get("inquiry") or {}).get("email") or "")
        (adds if hit else unresolved).append(hit or c)
    if adds:
        req["cc_extra"] = sorted(set((req.get("cc_extra") or []) + adds))
        changed = True
    if unresolved:
        req["card_problem"] = ("Could not work out who to copy in: " + ", ".join(unresolved)
                               + ". Give me the email address and I will add them.")
        changed = True
    # "REMOVE EVERYONE FROM GAMBIT" (Sheraa card 1389, 21 Oct 2026): cc_remove only knew an exact address or one of our
    # team's first names, so a company, a person's name or "everyone from X" was dropped in silence and the card came
    # back unchanged. Each one is matched against the people actually on this email (and the deal's contacts) by
    # address, domain, name or the role the deal records for them; anything that matches nobody is said on the card.
    rems, unres = [], []
    try:
        _env0 = _email_envelope(task, store.get_company(task["company_id"]))
        _on = re.findall(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", f"{_env0.get('to') or ''} {_env0.get('cc') or ''}")
    except Exception:  # noqa: BLE001
        _on = []
    _on += list(req.get("deal_cc") or []) + list(req.get("cc_extra") or []) + list(req.get("thread_cc") or [])
    for c in (u.get("cc_remove") or []):
        if isinstance(c, str) and c.strip():
            c0 = c.strip().lower()
            if c0 in senders:
                rems.append(senders[c0]["email"])
                continue
            hit = _people_matching(c0, _on, task.get("deal_id") or req.get("deal_id"))
            (rems.extend(hit) if hit else unres.append(c.strip()))
    rems = sorted(set(r.lower() for r in rems if r))
    if unres:
        req["card_problem"] = ("Could not work out who to take off the email: " + ", ".join(unres)
                               + ". Give me their email address and I will remove them.")
        changed = True
    if rems:
        created.append("taken off the email: " + ", ".join(rems))
        req["cc_remove"] = sorted(set((req.get("cc_remove") or []) + rems))
        req["cc_extra"] = [e for e in (req.get("cc_extra") or []) if e.lower() not in set(rems)]
        changed = True
    missing = []
    refs = {int(r["id"]): r for r in (req.get("attach_docs") or [])}
    n_refs0 = len(refs)
    # REMOVE EVERY ATTACHMENT (DSO card 1353, 20 Oct 2026): "remove any attachments from this email" had no channel,
    # because detach only matched a FILE NAME, so both files stayed and the email kept saying "please find attached".
    # His words decide it (regex), or the reader's detach_all flag; either one clears the card's files.
    # A FILE HE UPLOADED IS REMOVABLE TOO (owner, 20 Nov 2026, card 1875): removal only ever cleared library
    # documents, so "don't attach our WhatsApp conversation" and then "remove the attachment" both rewrote the
    # body and left the file on the card, ready to go to the client. Uploads and shared files answer to the same
    # words, by name or all at once, and the card says what went.
    _up_names = list(req.get("attachment_names") or []) + list(req.get("context_file_names") or [])
    _clear_all = u.get("detach_all") is True or _detach_all_asked(text)
    _named = [str(w).lower() for w in (u.get("detach_documents") or [])]
    _drop_up = _clear_all or any(
        n and any(w in n.lower() or all(tok in n.lower() for tok in w.split() if len(tok) > 3) for w in _named)
        for n in _up_names)
    if _drop_up and (req.get("attachments") or req.get("context_files")):
        for n in _up_names:
            created.append(f"detached '{n}'")
        for k in ("attachments", "attachment_names", "context_files", "context_file_names"):
            req.pop(k, None)
        changed = True
    if refs and _clear_all:
        for rid in list(refs):
            created.append(f"detached '{refs.pop(rid)['filename']}'")
    # "WE WILL SEND X LATER" IS NEVER AN ATTACHMENT (same card): "tell him I will send the concepts ... together with
    # our AI capabilities deck and company portfolio" was read as attach_documents, two files were attached and the
    # writer, bound by the attachment rule, wrote "Please find attached". A document is attached only when his words
    # ask to ATTACH it (attach / enclose), outside a removal phrase.
    if u.get("attach_documents") and not _attach_asked(text):
        u = {**u, "attach_documents": []}
    _scope = ""
    try:   # a deal-linked card may ONLY attach that project's documents (see documents.find)
        _did = task.get("deal_id") or req.get("deal_id")
        if _did:
            _d = db.one("select title, company from crm_projects where id=%s", (int(_did),))
            _scope = (_d or {}).get("title") or ""
    except Exception:  # noqa: BLE001
        _scope = ""
    for w in (u.get("attach_documents") or [])[:6]:
        # BY ITS REAL NAME, AND ASK WHEN IT IS NOT CLEAR (same card): "AI capabilities deck" tied three
        # capabilities-deck files on kind alone and took the AI Avatar Posts deck. documents.pick scores the file
        # name above the kind and returns the tie instead of guessing.
        d, tied = documents.pick(task["company_id"], str(w), scope=_scope, deal_id=int(_did) if _did else None)
        if d:
            refs[d["id"]] = documents.card_ref(d)
        elif tied:
            missing.append(f"{w} (which one: " + " or ".join(f"'{t['filename']}'" for t in tied[:3]) + "?)")
        else:
            missing.append(str(w))
    for w in (u.get("detach_documents") or [])[:6]:   # remove-attachment verb (card 383: it didn't exist,
        wl = str(w).lower()                            # so 'remove the hero loop PDF' could never apply)
        drop = [rid for rid, r in refs.items()
                if wl in (r.get("filename") or "").lower()
                or all(tok in (r.get("filename") or "").lower() for tok in wl.split() if len(tok) > 3)]
        for rid in drop:
            created.append(f"detached '{refs.pop(rid)['filename']}'")
    if len(refs) != n_refs0 or any(c.startswith("detached") for c in created):
        req["attach_docs"] = list(refs.values())
        req.pop("attach_changes", None)     # he has changed the files himself: the last swap note is history
        changed = True
    for r in (u.get("reminders") or [])[:3]:
        try:
            d = _stamp_when(str(r.get("when_phrase") or r.get("date") or ""))
            if d and datetime.now(timezone.utc) < d < datetime.now(timezone.utc) + timedelta(days=90):
                reminders.create(str(r.get("title") or "Follow-up")[:150], d, company_id=task["company_id"],
                                 priority="high", target_type="deal" if req.get("deal_id") else None,
                                 target_id=req.get("deal_id"), created_by="rashad")   # his words on the card
                created.append(f"reminder '{r.get('title')}' on {d:%a %d %b}")
        except Exception:  # noqa: BLE001
            continue
    # OPPORTUNITY CONTEXT FROM HIS FEEDBACK (owner, 24 Sep 2026): facts he drops while correcting a draft ("Sarah is
    # the brand director", "budget is capped at 40k") are not rules and were lost once the redraft was done. They
    # are filed on the deal's timeline as [context] entries, which ride into every later draft on that deal.
    # NOT OWED (owner, 14 Oct 2026): "we didn't commit to that" on an email card closes the commitment, its reminder
    # and its prep card; the redraft then no longer carries it (the owed shelf reads only open commitments)
    for _r in [str(x).strip() for x in (u.get("retract") or []) if str(x).strip()][:3]:
        _rdid = req.get("deal_id") or task.get("deal_id")
        if _rdid:
            from . import obligations
            _closed = obligations.cancel_matching(int(_rdid), _r, f"owner on card #{task.get('id')}: not owed")
            created.append(f"not owed: {_r}" + (f" (closed {', '.join(_closed)})" if _closed else ""))
    _ctx = [str(x).strip() for x in (u.get("deal_context") or []) if str(x).strip()][:4]
    if _ctx:
        _cdid = req.get("deal_id") or task.get("deal_id")
        _cem = (req.get("inquiry") or {}).get("email") or ""
        if not _cdid and _cem:
            try:
                _ds = crm.active_deals_for_email(_cem, (store.get_company(task["company_id"]) or {}).get("slug"))
                _cdid = _ds[0]["id"] if len(_ds) == 1 else None
            except Exception:  # noqa: BLE001
                _cdid = None
        if _cdid:
            for _c in _ctx:
                pipeline.log_deal(int(_cdid), "context", f"{_c} (owner, card #{task.get('id')})")
                created.append(f"noted on the opportunity: {_c}")
        else:
            created.append("NOT noted (no opportunity on this card): " + "; ".join(_ctx))
    for p_ in (u.get("prep") or [])[:3]:
        try:
            sk = store.get_skill_by_key(task["company_id"], "sales-quotation") \
                or store.get_skill_by_key(task["company_id"], "sales-first-response")
            # THE OPPORTUNITY IS RESOLVED NOW, not only copied from the parent: card 569 was made two
            # minutes before its parent was linked to Sheraa's deal, so it asked for "the CRM deal number".
            did = req.get("deal_id") or task.get("deal_id")
            _em = (req.get("inquiry") or {}).get("email") or ""
            if not did and _em:
                _ds = crm.active_deals_for_email(_em, (store.get_company(task["company_id"]) or {}).get("slug"))
                did = _ds[0]["id"] if len(_ds) == 1 else None
            _dt = ((db.one("select title from crm_projects where id=%s", (int(did),)) or {}).get("title")
                   if did else "")
            _pt = p_.get("title") or "Prepare"
            from . import nextsteps as _nsx     # an invoice step is never a quotation (21 Oct 2026)
            _quote = (bool(re.search(r"\bquot", f"{_pt} {p_.get('brief') or ''}", re.I))
                      and not _nsx.INVOICE_STEP.search(_pt))
            store.create_card(task["company_id"], sk["id"], "content",
                              {"brief": "INTERNAL PREP (from the owner's instruction on card "
                                        f"#{task['id']}): {p_.get('brief') or p_.get('title')}",
                               "title": f"{_pt} · {_dt}" if _dt else _pt,
                               **({"deal_id": did} if did else {}),
                               **({"prep_action": "quotation"} if _quote else {})},
                              deal_id=did, contact=None if did else _em)
            created.append(f"prep card '{p_.get('title')}'")
        except Exception:  # noqa: BLE001
            continue
    notes = []
    if created:
        notes.append("set: " + "; ".join(created))
    if missing:
        notes.append("NOT in the document library (nothing attached): " + ", ".join(missing))
    if created:   # the receipt belongs ON THE CARD, not in a push notification (owner, 30 Aug: routine
        # confirmations of his own instructions are noise - the reminders are visible on the deal)
        req["correction_actions"] = (req.get("correction_actions") or []) + created
        changed = True
    if missing:   # this one is NOT routine: he believes a document is attached and it is not
        notifications.notify(
            f"Card #{task['id']}: NOT in the document library, so nothing was attached - "
            + ", ".join(missing) + ".", "Document not found", category="reminder",
            company_id=task["company_id"], target_type="task", target_id=str(task["id"]))
    if changed:
        task = store.update_task(task["id"], request=req) or task
    reply = (u.get("reply_instruction") or "").strip()
    return task, (reply if (reply and (created or changed)) else text)


_TZ_BY_TLD = {"ae": "Asia/Dubai", "sa": "Asia/Riyadh", "uk": "Europe/London", "nl": "Europe/Amsterdam",
              "de": "Europe/Berlin", "fr": "Europe/Paris", "es": "Europe/Madrid", "it": "Europe/Rome",
              "pl": "Europe/Warsaw", "pt": "Europe/Lisbon", "ch": "Europe/Zurich", "se": "Europe/Stockholm",
              "in": "Asia/Kolkata", "sg": "Asia/Singapore", "au": "Australia/Sydney", "jp": "Asia/Tokyo",
              "cn": "Asia/Shanghai", "za": "Africa/Johannesburg", "ca": "America/Toronto",
              "br": "America/Sao_Paulo", "qa": "Asia/Qatar", "kw": "Asia/Kuwait", "bh": "Asia/Bahrain",
              "om": "Asia/Muscat", "eg": "Africa/Cairo", "tr": "Europe/Istanbul"}


def _tz_for_email(email: str) -> str:
    """A reasonable timezone for a contact from their domain - the country TLD is a decent signal and
    costs nothing. Defaults to Dubai; a stated timezone in the thread always wins over this."""
    dom = (email or "").split("@")[-1].lower()
    tld = dom.rsplit(".", 1)[-1] if "." in dom else ""
    if tld in _TZ_BY_TLD:
        return _TZ_BY_TLD[tld]
    for part in dom.split("."):
        if part in _TZ_BY_TLD:
            return _TZ_BY_TLD[part]
    return "Asia/Dubai"


def _thread_participants(msg: dict, to_email: str) -> list:
    """The OTHER people already on this email thread (their side + any third parties), so continuing a
    conversation keeps everyone who was on it. Our own team is excluded here - the company's always_cc
    puts them on every email anyway. Never includes the To recipient or automated addresses."""
    from .identity import OWN_COMPANY_DOMAINS
    out, seen = [], {(to_email or "").lower()}
    blob = " ".join([str(msg.get("to") or ""), str(msg.get("cc") or ""), str(msg.get("from") or "")])
    for a in re.findall(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", blob):
        al = a.lower().strip(".")
        dom = al.split("@")[-1]
        if al in seen or dom in OWN_COMPANY_DOMAINS:
            continue
        if any(k in al for k in ("noreply", "no-reply", "mailer-daemon", "notifications@", "calendar-",
                                 "postmaster", "bounce")):
            continue
        seen.add(al)
        out.append(al)
    return out[:12]


def _company_senders(company_id: int) -> dict:
    """The real people mailboxes this company can send from: {name-or-local: {email, rt_key}}.
    Built from the per-person gmail_account:<slug>:<who> settings — never a catch-all."""
    co = store.get_company(company_id) or {}
    slug = co.get("slug") or ""
    out = {}
    for r in db.query("select key, value from settings where key like %s", (f"gmail_account:{slug}:%",)):
        who = r["key"].split(":")[-1]
        email = (r["value"] if isinstance(r["value"], str) else str(r["value"])).strip('" ')
        rt = f"gmail_refresh_token:{slug}:{who}"
        if email and db.setting_get(rt):
            out[who.lower()] = {"email": email.lower(), "rt_key": rt}
    # THE COMPANY SEND IDENTITY IS A SENDER TOO. Not every company has per-person mailboxes: Tabscanner
    # has only the catch-all (api@) and one send account (rashad@tabscanner.com), so this returned {} for
    # it. Everything keyed off "our senders" then did nothing - above all THREAD ADOPTION, which searches
    # our mailboxes for the live conversation, so EVERY Tabscanner email opened a brand-new thread
    # (card 464 to Jonathan Bobo, 4 Sep 2026). Still never a catch-all: that is a receiving address.
    sa = db.setting_get(f"gmail_send_account:{slug}")
    sa = (sa if isinstance(sa, str) else str(sa or "")).strip('" ').lower()
    if (sa and "@" in sa and sa != (INBOXES.get(slug) or "").lower()
            and db.setting_get(f"gmail_send_refresh_token:{slug}")
            and not any(v["email"] == sa for v in out.values())):
        out[sa.split("@")[0].lower()] = {"email": sa, "rt_key": f"gmail_send_refresh_token:{slug}"}
    # spoken-name aliases (voice-to-text renders Rashad as 'Richard'); config so new quirks are data
    for alias, real in (db.setting_get("sender_aliases") or {"richard": "rashad"}).items():
        if real in out and alias not in out:
            out[alias] = out[real]
    return out


def _prebook_meeting(task: dict) -> dict | None:
    """Book the stamped meeting NOW but attendee-less: the event sits on our own calendar with a real
    Google Meet room, so the draft can carry the genuine link for the owner to see. The client is only
    added (and invited by Google) when the owner APPROVES — nothing outward happens before that."""
    try:
        req = dict(task.get("request") or {})
        mt = req.get("meeting")
        if not mt or mt.get("event_id"):
            return None
        from . import calendar as gcal
        co = store.get_company(task["company_id"]) or {}
        slug = co.get("slug") or ""
        # CROSS-BRAND GUARD: a company with no calendar of its own must NOT be booked onto another
        # brand's. A Tabscanner client would have received a Sensa Productions invite from
        # hello@sensa.digital with a Sensa Meet link (owner caught this on card 407, 31 Aug 2026).
        if not db.setting_get(f"calendar_refresh_token:{slug}"):
            notifications.notify(
                f"{co.get('name')} has no calendar connected, so the meeting on card #{task['id']} was "
                "NOT booked and the email carries no link. Connect a calendar for this company (or say "
                "which calendar it should use) and approve again.",
                "Meeting not booked - no calendar", priority="high", category="reminder",
                company_id=task["company_id"], target_type="task", target_id=str(task["id"]))
            return None
        cal_co = slug
        _st, _mins = datetime.fromisoformat(mt["start"]), int(mt.get("minutes") or 30)
        _clash = _slot_clash(_st, _mins)
        if _clash and task.get("kind") == "email_reply" and not _owner_said_book(task):
            # NOTHING BOOKS INTO A BUSY SLOT (DSO card 1422, 22 Oct 2026): Alex's "tomorrow at 2:00 PM" was booked
            # straight over the owner's golf. A slot a CLIENT named is only booked when the calendars are free, or
            # when he says "book it" on the card; a time he chose himself (an outbound draft) is kept as he said.
            req.pop("meeting", None)
            req["card_problem"] = _clash_problem(_st, _clash)
            store.update_task(task["id"], request=req)
            print(f"[prebook] task {task['id']}: not booked, the calendar is busy then ({_clash})", flush=True)
            return None
        _person = bool(mt.get("in_person"))
        ev = gcal.create_event(cal_co, start=_st, minutes=_mins,
                               summary=mt.get("summary") or "Call",
                               description=(f"In person{(' at ' + mt['place']) if mt.get('place') else ''}. Booked via "
                                            f"Cortex (task #{task['id']}); nobody is invited from here."
                                            if _person else
                                            f"Pre-booked via Cortex (task #{task['id']}); "
                                            "guest added on the owner's approval."),
                               meet=not _person, location=str(mt.get("place") or "") if _person else "")
        req["meeting"] = {**mt, "event_id": ev.get("id"), "meet": ev.get("meet") or "", "calendar": cal_co}
        if _clash:      # his own time, kept: the clash is on the card, never a reason to move it
            req["card_problem"] = _clash_problem(_st, _clash, kept=True)
        elif str(req.get("card_problem") or "").startswith(("The time in this reply", "Your time in this reply")):
            req.pop("card_problem", None)
        return store.update_task(task["id"], request=req)
    except Exception as _e:  # noqa: BLE001 — best-effort, the send path books as the backstop
        # NEVER silent: a swallowed booking failure is indistinguishable from "no meeting was agreed",
        # and the draft then quietly promises a link nobody made.
        print(f"[prebook] task {task.get('id')}: {type(_e).__name__}: {_e}", flush=True)
        return None


# A draft that states a clock time is the only one worth asking about. (Deleted by mistake in the
# 29 Aug rebuild while its only use stayed - _maybe_extract_meeting then raised NameError into a bare
# except, so NO meeting was booked from any card between 29 and 31 Aug 2026.)
_TIME_HINT = re.compile(r"\b\d{1,2}(:\d{2})?\s*(am|pm)\b|\b\d{1,2}:\d{2}\b", re.I)


_NO_REPLY_RX = re.compile(r"^\s*(recommendation\s*:\s*skip|no\s+reply(\s+needed)?\s*:|do\s+not\s+reply\s*:)", re.I)


def _flag_skipped_opportunity(co: dict, e: dict, reason: str, rt_key: str | None = None,
                              client: str | None = None) -> None:
    """A no-draft rule stopped a reply - correct for broadcasts, but a tender circular can still be
    work we want. Judge relevance against what the company actually sells and, if it is in scope,
    surface it to the owner as an opportunity to consider (with its closing date) instead of letting
    it vanish silently. Never drafts anything; notification only."""
    try:
        if _not_pursued_match(co.get("slug") or "", e.get("email") or "", e.get("subject") or "", e.get("body") or ""):
            _track_tender(co, e, e.get("subject") or "", rt_key=rt_key, client=client, scoped=True)   # logged, quiet
            return
        out = _tender_in_scope(co, e)
        if not out:
            return
        what = (out.get("what") or e.get("subject") or "").strip()
        due = (out.get("deadline") or "").strip()
        # ONE CARD PER CIRCULAR, NOT ONE PER COPY OF IT. This was keyed on the Gmail id, which is unique
        # per mailbox AND per delivery, so Dubai Police's tender circular - sent three times in seven
        # minutes to three of our mailboxes - raised eight separate notifications (7 Sep 2026). The key
        # is now the OPPORTUNITY: who sent it, what it was called, and on what day. Each copy's
        # description rides along as an ITEM, so two genuinely different tenders under one generic
        # subject expand on the card instead of one hiding the other.
        _subj = re.sub(r"[^a-z0-9]+", "-", (e.get("subject") or "").lower()).strip("-")[:60]
        _day = datetime.now(timezone.utc).date().isoformat()
        _td_deal = None
        try:   # tracked FIRST, so the notice points at its deal and clears when the deal closes (audit 13 Oct)
            _td_deal = _track_tender(co, e, what, rt_key=rt_key, client=client, scoped=True)
        except Exception as _te:  # noqa: BLE001 - tracking must never lose the notification below
            print(f"[tender] {type(_te).__name__}: {_te}", flush=True)
        if _td_deal and not _td_deal.get("_fresh"):
            return     # already tracked (a re-sent invitation): it is on the deal's timeline, not a new notice
        notifications.notify(
            "Tender worth a look" + (f" - closes {due}" if due else ""),
            f"{what}\n\nFrom {e.get('email')}. No reply was drafted ({reason}) - broadcasts are bid "
            "through the issuing portal, not answered by email."
            + (f" Tracked on '{_td_deal.get('title')}'." if _td_deal else ""),
            category="crm", company_id=co.get("id"),
            **({"target_type": "deal", "target_id": str(_td_deal["id"])} if _td_deal else {}),
            dedup_key=f"skipped-opp:{(e.get('email') or '').lower()}:{_subj or _day}:{_day}",
            item={"cat": due or "tender", "name": what[:160]})
    except Exception:  # noqa: BLE001 - a relevance hiccup must never disturb the inbox sweep
        pass


def _track_tender(co: dict, e: dict, what: str, rt_key: str | None = None, client: str | None = None,
                  scoped: bool = False) -> dict | None:
    """A relevant supplier blast is PICKED UP, not merely announced: it becomes a tracked opportunity,
    with its closing date as a reminder. Owner, 10 Sep 2026: "we do get those supplier blasts from time
    to time, so definitely they should be picked up". Massar's RFP arrived by BCC, was rightly not
    replied to by email, and then existed nowhere but an FYI card.

    NEVER chased by email: a broadcast is bid through the issuer's own process, so the deal is created
    on MANUAL, not the auto cadence every new deal otherwise gets. One deal per circular (sender domain +
    subject); a repeat of the same circular lands on that deal's timeline instead of opening another.
    The closing date is read by the deadline extractor and VALIDATED by code; free text is never trusted
    as a date."""
    from datetime import timedelta as _td
    from . import pipeline as _pl
    email = (e.get("email") or "").strip().lower()
    subj = (e.get("subject") or "").strip()
    if not email or "@" not in email or not subj:
        return None
    slug = co.get("slug") or ""
    title = f"Tender: {subj} ({email.split('@')[-1]})"[:160]
    org = crm._org(slug)
    _np = _not_pursued_match(slug, email, subj, e.get("body") or "")
    if _np:     # he said Not interested to this tender: the copy is logged on that opportunity, nothing is raised
        _dd = db.one("select * from crm_projects where id=%s", (int(_np["deal_id"]),))
        if _dd:
            _pl.log_deal(_dd["id"], "tender_repeat", f"Another copy of a tender you marked Not interested, from "
                         f"{email}: {subj[:140]}. Nothing raised.", ref=gmail.mail_ref(e))
            return {**_dd, "_fresh": False, "_not_pursued": True}
    d = db.one("select * from crm_projects where company=%s and lower(title)=lower(%s) limit 1", (org, title))
    fresh = False
    if not d:
        # THE SENDER'S OPEN OPPORTUNITY IS THE DEAL (17 Sep 2026): Pyxis's formal RFQ opened deal 129 next to
        # 128, which Rashad had opened from Maricris's WhatsApp an hour earlier. A circular from someone who
        # already has an open opportunity with us lands on that opportunity.
        _code = crm.tender_code(subj) or crm.tender_code((e.get("body") or "")[:4000])
        try:   # across the sister brands: the same RFQ can reach Sensa and Sky Vision (Wasl, 13 Oct 2026)
            d = crm.find_tender_deal(slug, email, subj, e.get("body") or "")
            if not d:   # the sender's open opportunity, ONLY when it is this job (a different RFQ is a new one)
                d = crm.open_deal_for_email(email, slug) or crm.open_deal_for_domain(email, slug)
                if d and not crm.same_job(d, _code, subj):
                    d = None
        except Exception:  # noqa: BLE001
            d = None
        if d and d.get("stage") not in crm.OPEN_SALES_STAGES:
            d = None
        if d:
            try:
                crm.add_deal_contact(d["id"], email, role="issuer", primary=not d.get("contact_email"))
            except Exception:  # noqa: BLE001
                pass
    if not d and not scoped:
        try:     # a NEW tender opportunity only for work we sell (SSMC flags and pins, 26 Oct 2026)
            if not _tender_in_scope(co, e):
                print(f"[tender] not in scope, no opportunity: {subj[:100]}", flush=True)
                return {"_out_of_scope": True}
        except Exception as _se:  # noqa: BLE001 - a scope hiccup opens it as before
            print(f"[tender] scope: {type(_se).__name__}: {_se}", flush=True)
    if not d:
        try:
            # a NEW RFQ from a client we already have open work with is a second job, by its reference
            d = crm.create_deal(slug, title, stage="Opportunity", arm=False,
                                contact={"email": email, "role": "issuer"}, second_job=True)
            fresh = True
        except crm.DuplicateDeal:
            d = db.one("select * from crm_projects where company=%s and lower(title)=lower(%s) limit 1",
                       (org, title))
    if not d:
        return None
    d = {**d, "_fresh": fresh}
    if fresh:
        crm.hold_auto(d["id"])   # a portal tender: auto, but no chase until we have emailed them ourselves
        try:
            crm.add_deal_contact(d["id"], email, role="issuer", primary=True)
        except Exception:  # noqa: BLE001
            pass
    _pl.log_deal(d["id"], "tender", f"Supplier circular from {email}: {what}", ref=gmail.mail_ref(e))
    closing_reminder(co, d["id"], e, what)
    try:   # the RFP brief itself, not just the email's first lines (SEF'27: "60-90 minute" read off the email)
        _file_inbound_attachments(co, e, d["id"], rt_key, client)
    except Exception as _fe:  # noqa: BLE001
        print(f"[deal-doc] tender: {type(_fe).__name__}: {_fe}", flush=True)
    return d


def closing_reminder(co: dict, deal_id: int, e: dict, what: str, label: str = "Tender closes") -> dict | None:
    """ONE reminder for the closing date the email itself states. The extractor reads it; code validates
    it and decides the time. A date with no clock time means the END of that day: read as midnight, a
    tender closing today would count as already closed and get no reminder at all. Fires a day ahead, or
    within the hour when the deadline is nearer than that."""
    from datetime import timedelta as _td
    from . import pipeline as _pl
    now = datetime.now(timezone.utc)
    gst = timezone(_td(hours=4))
    for dl in _pl.extract_deadlines(e.get("body") or e.get("snippet") or ""):
        iso = str(dl.get("when_iso") or "")
        try:
            when = datetime.fromisoformat(iso)
        except (TypeError, ValueError):
            continue                                   # not a real date: no reminder, never a guessed one
        if "T" not in iso:
            when = when.replace(hour=23, minute=59)
        if when.tzinfo is None:
            when = when.replace(tzinfo=gst)
        if when <= now or when > now + _td(days=365):
            continue
        remind = when - _td(days=1)
        if remind <= now:
            remind = now + _td(hours=1)
        if db.one("select 1 from reminders where target_type='deal' and target_id=%s and status in ('pending','snoozed') "
                  "and title like %s", (str(deal_id), f"{label} {when.astimezone(gst):%a %d %b %Y}%")):
            return None      # that closing date already has its reminder (a re-sent invitation, 13 Oct 2026)
        return reminders.create(f"{label} {when.astimezone(gst):%a %d %b %Y}: {what[:140]} (deal {deal_id})",
                                remind, company_id=co.get("id"), target_type="deal", target_id=deal_id,
                                created_by="cortex-pipeline")
    return None


def _maybe_no_reply(task: dict, draft: str, skill: dict) -> bool:
    """The drafter is allowed to conclude that NO reply should be sent (an out-of-scope tender, a
    circular, a supplier blast). That conclusion is a DECISION, not an email - leaving it in the draft
    body left a 'RECOMMENDATION: skip...' text sitting on a sendable card addressed to Dubai Police
    (card 408, 31 Aug 2026). Close the card and tell the owner why instead."""
    try:
        if task.get("kind") not in ("email_reply", "email_draft") or not _NO_REPLY_RX.search(draft or ""):
            return False
        reason = re.sub(r"^\s*[^:]{0,40}:\s*", "", (draft or "").strip(), count=1).strip()
        store.update_task(task["id"], status="rejected", draft=draft)
        store.log_decision(task["id"], skill["id"], "cortex", "no_reply_recommended", note=reason[:400])
        to = ((task.get("request") or {}).get("inquiry") or {}).get("email") or "the sender"
        notifications.notify(
            f"No reply drafted to {to} - {reason[:300]}", "Nothing to reply to", priority="normal",
            category="crm", company_id=task.get("company_id"),
            target_type="task", target_id=str(task["id"]))
        return True
    except Exception:  # noqa: BLE001 - never lose the card on a bookkeeping hiccup
        return False


_OWNER_BOOKS = re.compile(r"\b(?:book|accept|confirm|agree|lock)\w*\b(?![^.?!]{0,30}\?)", re.I)
_OWNER_ASKS = re.compile(r"\b(?:ask|whether|if|propose|suggest|offer)\b[^.?!]{0,40}\b(?:book|accept|confirm|agree)\w*", re.I)


def _client_proposed_slot(task: dict, req: dict, email: str) -> dict | None:
    """THE CLIENT NAMED A TIME: read it from THEIR words (Haiku reads, code stamps and checks the calendar). Free ->
    `request.meeting` is stamped now, so the draft accepts it and the booking and Meet link follow through the
    normal path. Busy -> the writer is told so and offers the nearest free times instead. Card 890 (24 Sep 2026):
    Gheis wrote "Would 4:00 PM today work instead?" and the reply said "whenever suits you", twice."""
    try:
        if task.get("kind") != "email_reply" or (req.get("meeting") or {}).get("event_id") or req.get("meeting_off"):
            return None
        theirs = str((req.get("inquiry") or {}).get("message") or "")
        theirs = re.split(r"\n\s*(?:From:|On .{5,80} wrote:|-----Original)", theirs)[0]
        if not _TIME_HINT.search(theirs):
            return None
        out = provider.think_json(
            worker._now_line() + " Does the SENDER of this message propose or accept ONE specific day and clock time "
            "for a call or meeting with us? Report the time EXACTLY AS WRITTEN and its timezone; never convert. "
            'Return JSON {"proposed": true|false, "start_local": "YYYY-MM-DDTHH:MM", "tz": "<IANA zone, Asia/Dubai '
            'if none stated>", "minutes": 30, "summary": "<short meeting title naming the sender>", '
            '"in_person": true|false, "place": "<venue or address as written, for an in-person meeting>"}. '
            "Asking whether we are available at ONE named day and time (\"would you be available tomorrow at 2 PM?\") "
            "IS proposing that time: proposed:true. proposed:false only when they ask for our availability in "
            "general or give a range. in_person:true when they say where to meet (their office, HQ, a venue).",
            theirs[:2000], model=provider.MODEL_ROUTER, purpose="client-slot",
            company=(store.get_company(task["company_id"]) or {}).get("slug"))
        if not (isinstance(out, dict) and out.get("proposed") and out.get("start_local")):
            return None
        from zoneinfo import ZoneInfo
        try:
            dt = datetime.fromisoformat(str(out["start_local"])).replace(tzinfo=ZoneInfo(str(out.get("tz") or "Asia/Dubai")))
        except Exception:  # noqa: BLE001
            dt = datetime.fromisoformat(str(out["start_local"]) + "+04:00")
        if not (datetime.now(timezone.utc) < dt < datetime.now(timezone.utc) + timedelta(days=180)):
            return None
        from . import calendar as _gcal
        mins = int(out.get("minutes") or 30)
        busy = _gcal.busy_blocks(dt - timedelta(minutes=_gcal.PREP_GAP_MINUTES),
                                 dt + timedelta(minutes=mins + _gcal.PREP_GAP_MINUTES))
        free = not busy
        slot = {"start": dt.isoformat(), "minutes": mins, "free": free,
                "label": dt.astimezone(_GST).strftime("%A %-d %B, %H:%M") + " (Dubai)"}
        if free:
            req["meeting"] = {"start": dt.isoformat(), "minutes": mins,
                              "summary": str(out.get("summary") or "Call")[:80],
                              **({"in_person": True, "place": str(out.get("place") or "")[:200]}
                                 if out.get("in_person") else {})}
            store.update_task(task["id"], request={**(store.get_task(task["id"]) or {}).get("request", {}),
                                                   "meeting": req["meeting"]})
        return slot
    except Exception:  # noqa: BLE001
        return None


def _client_agreed_slot(task: dict, req: dict, dt: datetime) -> bool:
    """Did the CLIENT name this slot (their message carries that day, or that clock time), or did the owner
    say on this card that it is booked / confirmed by them? Their words, not the draft's, decide."""
    try:
        theirs = str((req.get("inquiry") or {}).get("message") or "")
        theirs = re.split(r"\n\s*(?:From:|On .{5,80} wrote:|-----Original)", theirs)[0]
        local = dt.astimezone(_GST)
        day_words = {local.strftime("%A").lower(), local.strftime("%-d %B").lower(), local.strftime("%d %B").lower(),
                     local.strftime("%B %-d").lower()}
        if local.date() == (datetime.now(_GST) + timedelta(days=1)).date():
            day_words.add("tomorrow")
        if local.date() == datetime.now(_GST).date():
            day_words |= {"today", "tonight", "this afternoon", "this morning", "this evening"}
        hour12, ap = local.strftime("%-I").lower(), local.strftime("%p").lower()
        clock = {local.strftime("%H:%M"), f"{hour12}:{local.strftime('%M')}{ap}", f"{hour12}:{local.strftime('%M')} {ap}"}
        if local.minute == 0:     # "10am" vouches for 10:00 only (card 899: her "10 AM" was read as agreeing to 10:30)
            clock |= {f"{hour12}{ap}", f"{hour12} {ap}"}
        low = " ".join(theirs.lower().split())
        if any(w in low for w in day_words) and any(c in low for c in clock):
            return True
        notes = " ".join(d["note"] for d in db.query(
            "select note from decisions where task_id=%s and action='correct' and coalesce(note,'')<>'' order by id desc limit 3",
            (task.get("id") or 0,)) if d.get("note")) + " " + _CORRECTION_NOW.get()
        return bool(_OWNER_BOOKS.search(_OWNER_ASKS.sub("", notes)))
    except Exception:  # noqa: BLE001
        return False


_LINK_ASK = re.compile(r"\b(?:meet(?:ing)?\s+link|google\s+meet|meet\s+room|calendar\s+invite|invite|book\w*)\b", re.I)
_SYS_BRIEF_KEYS = ("system_note", "followup", "next_step", "auto_source", "proposal_card", "creative_set", "commitment")


def _owner_set_slot(task: dict, req: dict, dt: datetime) -> bool:
    """On an email WE compose, the time is ours to set: book it when HIS words on this card (the brief he gave, unless
    Cortex wrote it, and his corrections) name that clock time or ask for the link / invite. An automatic chase that
    merely proposes a time is never booked: its brief is Cortex's, not his."""
    try:
        notes = " ".join(d["note"] for d in db.query(
            "select note from decisions where task_id=%s and action='correct' and coalesce(note,'')<>'' order by id desc limit 3",
            (task.get("id") or 0,)) if d.get("note")) + " " + _CORRECTION_NOW.get()
        if not any(req.get(k) for k in _SYS_BRIEF_KEYS):
            notes += " " + str(req.get("brief") or "")
        low = " ".join(notes.lower().split())
        if _LINK_ASK.search(low):
            return True
        local = dt.astimezone(_GST)
        h, ap, mm = local.strftime("%-I"), local.strftime("%p").lower(), local.strftime("%M")
        clock = {local.strftime("%H:%M"), f"{h}:{mm}{ap}", f"{h}:{mm} {ap}"}
        if local.minute == 0:
            clock |= {f"{h}{ap}", f"{h} {ap}"}
        return any(c in low for c in clock)
    except Exception:  # noqa: BLE001
        return False


def _owner_said_book(task: dict) -> bool:
    """His words on THIS card (his last corrections, and the one being applied) say book / accept / confirm it."""
    try:
        notes = " ".join(d["note"] for d in db.query(
            "select note from decisions where task_id=%s and action='correct' and coalesce(note,'')<>'' order by id desc limit 3",
            (task.get("id") or 0,)) if d.get("note")) + " " + _CORRECTION_NOW.get()
        return bool(_OWNER_BOOKS.search(_OWNER_ASKS.sub("", notes)))
    except Exception:  # noqa: BLE001
        return False


def _slot_clash(start: datetime, minutes: int) -> str:
    """'' when every calendar that owns the owner's time is free for the slot, else the busy window, in Dubai time.
    The exact slot only, no prep gap: a meeting that merely ends next to another is not a clash."""
    try:
        from . import calendar as _gcal
        busy = _gcal.busy_blocks(start, start + timedelta(minutes=int(minutes or 30)))
        if not busy:
            return ""
        s, e = busy[0]
        return f"busy {s.astimezone(_GST).strftime('%H:%M')} to {e.astimezone(_GST).strftime('%H:%M')} Dubai"
    except Exception:  # noqa: BLE001
        return ""


def _clash_problem(start: datetime, clash: str, kept: bool = False) -> str:
    lab = start.astimezone(_GST).strftime("%a %-d %b, %H:%M") + " Dubai"
    if kept:
        return f"Your time in this reply ({lab}) clashes with your calendar ({clash}). Kept as you said."
    return (f"The time in this reply ({lab}) clashes with your calendar ({clash}). Nothing was booked: correct "
            "the reply with a time that works, or say 'book it anyway' on the card.")


def _maybe_extract_meeting(task: dict, draft: str) -> None:
    """When a reply draft CONFIRMS one specific meeting slot with the client, stamp request.meeting so
    the approval that sends the email ALSO books the calendar event + Google Meet (link appended to the
    email at send). Haiku only reads what the draft states; code stamps and validates the datetime."""
    try:
        req = dict(task.get("request") or {})
        # AN EMAIL WE WRITE BOOKS ITS MEETING TOO (owner, 5 Nov 2026, Shama card 1641): this read email_reply only, so a
        # Talk-composed email_draft told "include the meeting link" never stamped a slot, nothing was booked, and every
        # redraft promised "we will send over the Google Meet link shortly".
        if task.get("kind") not in ("email_reply", "email_draft") or (req.get("meeting") or {}).get("event_id") \
                or req.get("meeting_off"):
            return
        if not _TIME_HINT.search(draft or ""):
            if req.get("meeting"):      # an earlier version confirmed a slot; this one names no time: unstamp
                req.pop("meeting", None)
                store.update_task(task["id"], request=req)
            return
        out = provider.think_json(
            worker._now_line() + " Does this email CONFIRM a specific meeting day and time with the "
            "recipient (agreed, not merely proposing options)? Report the time EXACTLY AS WRITTEN and "
            "name its timezone - never convert it yourself. Return JSON {\"confirmed\": true|false, "
            "\"start_local\": \"YYYY-MM-DDTHH:MM\" as stated in the email, "
            "\"tz\": \"<IANA zone for the timezone the email states, e.g. Europe/Amsterdam, "
            "America/New_York, Asia/Dubai; use Asia/Dubai ONLY if no other timezone is stated>\", "
            "\"minutes\": 30, \"summary\": \"short meeting title naming the counterpart\", "
            "\"in_person\": true|false, \"place\": \"<the address or venue for an in-person meeting, as written>\"} — "
            "confirmed:false unless ONE exact slot is clearly agreed in the text. in_person:true only when the "
            "email says it is held at a physical place (their office, HQ, a venue), not a call.",
            (draft or "")[:1500], model=provider.MODEL_ROUTER, purpose="meeting-extract",
            company=(store.get_company(task["company_id"]) or {}).get("slug"))
        if not (isinstance(out, dict) and out.get("confirmed")
                and (out.get("start_local") or out.get("start_iso"))):
            if req.get("meeting"):      # the redraft only asks ("would 10:30 work?"): the old stamp goes
                req.pop("meeting", None)
                store.update_task(task["id"], request=req)
            return
        s = str(out.get("start_local") or out.get("start_iso"))
        # CODE converts the timezone (never the model): '11am Amsterdam' is 13:00 in Dubai, and a
        # two-hour error books the client into the wrong slot.
        if "+" in s or s.endswith("Z"):
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        else:
            _tz = str(out.get("tz") or "Asia/Dubai").strip() or "Asia/Dubai"
            try:
                from zoneinfo import ZoneInfo
                dt = datetime.fromisoformat(s).replace(tzinfo=ZoneInfo(_tz))
            except Exception:  # noqa: BLE001 — unknown zone: fall back to Dubai local
                dt = datetime.fromisoformat(s + "+04:00")
        if dt < datetime.now(timezone.utc) or dt > datetime.now(timezone.utc) + timedelta(days=180):
            return                                     # implausible stamp -> no booking, never a wrong one
        # THE CLIENT AGREES A SLOT, NOT US (owner, 23 Sep 2026: "the client hasn't confirmed it yet, why are you
        # booking?"). A time WE propose is a question, however the draft words it. A slot is booked only when the
        # client's own message names that day and time (they proposed it, or accepted ours), or the owner said
        # "book it" / "they confirmed" on this card. Otherwise nothing is stamped and nothing is booked.
        if not (_owner_set_slot(task, req, dt) if task.get("kind") == "email_draft"
                else _client_agreed_slot(task, req, dt)):
            return
        # the SAME slot with the SAME contact may already be booked from an earlier card — reuse that
        # event and its Meet link instead of double-booking (Sunwoo got two invites, 2026-08-27)
        prior = db.one("select request->'meeting' m from tasks where company_id=%s and "
                       "lower(request->'inquiry'->>'email')=lower(%s) and "
                       "request->'meeting'->>'event_id' is not null and request->'meeting'->>'start'=%s "
                       "order by id desc limit 1",
                       (task["company_id"], (req.get("inquiry") or {}).get("email") or "", dt.isoformat()))
        if prior and prior.get("m"):
            req["meeting"] = prior["m"]
        else:
            _mins = int(out.get("minutes") or 30)
            _clash = _slot_clash(dt, _mins)
            if _clash and not _owner_said_book(task):
                # THE DRAFT ACCEPTED A TIME THE CALENDAR SAYS IS TAKEN (DSO card 1422): nothing is stamped or booked,
                # and the card says so before he approves, whichever step missed it upstream
                req.pop("meeting", None)
                req["card_problem"] = _clash_problem(dt, _clash)
                store.update_task(task["id"], request=req)
                return
            req["meeting"] = {"start": dt.isoformat(), "minutes": _mins,
                              "summary": (out.get("summary") or "Intro call")[:80],
                              **({"in_person": True, "place": str(out.get("place") or "")[:200]}
                                 if out.get("in_person") else {})}
            if str(req.get("card_problem") or "").startswith("The time in this reply"):
                req.pop("card_problem", None)
        store.update_task(task["id"], request=req)
    except Exception:  # noqa: BLE001 — booking is a bonus; the draft must never fail because of it
        pass


def reconcile_attachments(task_id: int) -> None:
    """A document was attached to (or removed from) a card that already has a draft: revise the draft
    OFF-THREAD so the wording matches reality ('please find attached' vs 'we will send'), preserving
    everything else. System reconcile — no owner decision logged, manager untouched."""
    def _run():
        try:
            t = store.get_task(task_id)
            if not t or not (t.get("draft") or "").strip() or t.get("status") not in (
                    "awaiting_approval", "awaiting_correction", "new"):
                return
            skill, company = store.get_skill(t["skill_id"]), store.get_company(t["company_id"])
            names = [r.get("filename") for r in ((t.get("request") or {}).get("attach_docs") or [])]
            note = ("(system note, not from the owner) The attachments on this email JUST CHANGED. Files now "
                    "genuinely attached: " + (", ".join(n for n in names if n) or "(none)") + ". Revise ONLY "
                    "the wording that references sending/attaching documents so it matches: a file that is now "
                    "attached is mentioned ONCE, in the body, as attached; any sentence offering to send it later or "
                    "separately is REMOVED, not kept alongside; nothing is added after the closing line. Keep every "
                    "other sentence as it is.")
            dreq = _request_for_draft(t)
            new = _ensure_clean_email(skill, company, dreq,
                                      worker.draft(skill, company, dreq, correction=note, prev_draft=t.get("draft")))
            store.update_task(task_id, draft=new)
        except Exception:  # noqa: BLE001 — reconcile is a bonus pass; the card stays usable without it
            pass
    threading.Thread(target=_run, daemon=True).start()


def refresh_from_notes(task_id: int, why: str) -> bool:
    """FULLER MEETING NOTES REWRITE THE WAITING FOLLOW-UP (13 Oct 2026, card 1212). The post-meeting email was
    drafted from Gemini's short email summary; the full notes (and the transcript) arrived after it, holding what
    was actually agreed (Thursday 11:30 at Galleria Mall). The card's brief already carries the new notes
    (meetnotes._refresh_followup); this redrafts from them. A SYSTEM redraft: no owner decision logged, no rule
    inferred, and every correction he made on the card is held (_hold_corrections). A card not drafted yet just
    drafts from the new brief."""
    t = store.get_task(task_id)
    if not t or t.get("status") not in ("awaiting_approval", "awaiting_correction") or not (t.get("draft") or "").strip():
        return False
    try:
        skill, company = store.get_skill(t["skill_id"]), store.get_company(t["company_id"])
        note = ("(system note, not from the owner) " + why + " The meeting notes in the brief are now the full "
                "notes. Rewrite this email from them: what was agreed on the call (dates, times, places, who does "
                "what) comes from the notes, and nothing already settled on the call is offered or asked again. "
                "Every correction the owner made on this card still applies.")
        dreq = _request_for_draft(t)
        new = _ensure_clean_email(skill, company, dreq,
                                  worker.draft(skill, company, dreq, correction=note, prev_draft=t.get("draft")))
        new = _hold_corrections(task_id, new, "")
        if not (new or "").strip():
            return False
        store.update_task(task_id, draft=new)
        print(f"[meetnotes] card {task_id} redrafted from the full meeting notes", flush=True)
        return True
    except Exception as e:  # noqa: BLE001 — the card keeps its old draft rather than losing it
        print(f"[meetnotes] card {task_id} not refreshed: {type(e).__name__}: {e}", flush=True)
        return False


_META_LEAK = re.compile(r"\bCORTEX\b\s*[,:]|OWNER TO CONFIRM|\bactions? to set\b|\[internal\b", re.I)

# NOTHING IS "ATTACHED" UNLESS IT IS (owner, 14 Sep 2026: "you can never say you're attaching something without
# a validation that the attachment is there"). Card 631 told Ahmad at Brandgate "please find attached our
# proposal and quotation" with nothing on it: the chase read the deal note naming the files, and follow-up
# cards never attach. These are OUR claims to attach; "the attached brief" (their file) is deliberately not one.
_ATTACH_CLAIM = re.compile(
    r"\b(?:please\s+(?:find|see)\s+(?:attached|enclosed)|find\s+(?:attached|enclosed)"
    r"|(?:i|we)\s*(?:'ve|\s+have)\s+(?:also\s+)?(?:attached|enclosed)"
    r"|(?:i|we)\s*(?:'m|\s+am|'re|\s+are)\s+(?:also\s+)?(?:attaching|enclosing)"
    r"|attached\s+(?:is|are|you\s+will\s+find|herewith|to\s+this\s+(?:e-?mail|message))"
    r"|enclosed\s+(?:is|are|please)|(?:i|we)\s+attach\b|attaching\s+(?:our|the|a|both|it|them)"
    # A LABEL IS A CLAIM TOO (card 1716, 9 Nov 2026): "Option 1: image attached", three times, with nothing on the
    # card. No "please find" anywhere in it, so the guard passed it and the card showed no problem. The noun list is
    # what WE would call our own file, so "the attached brief" (theirs) still does not match.
    r"|\b(?:image|images|photo|photos|picture|pictures|file|files|document|documents|pdf|deck|storyboard|"
    r"moodboard|treatment|script|quotation|proposal|invoice|frame|frames|option|options|visual|visuals|"
    r"version|versions|copy|artwork|reference|references)\s+(?:is\s+|are\s+)?attached\b"
    # not "the quotation attached TO your email", which is the file THEY sent us
    r"(?!\s+(?:to|with|in|on|from)\b))", re.I)


_GREET = re.compile(r"^\s*(?:hello|hi|hey|dear|good\s+(?:morning|afternoon|evening))[\s,]+"
                    r"([A-Za-z][\w'\-.]*(?:[ \t]+[A-Za-z][\w'\-.]*){0,3})", re.I)
_GENERIC_GREET = {"all", "team", "there", "everyone", "both", "sir", "madam", "sirs", "colleagues", "friends",
                  "guys", "folks", "again"}


_QUOTE_START = re.compile(r"^\s*(>|On .{4,120} wrote:|Em .{4,120} escreveu:|El .{4,120} escribió:|Le .{4,120} a écrit"
                          r"|Am .{4,120} schrieb|-{2,}\s*Original Message|From:\s)", re.I)
_MY_NAME = re.compile(r"\b(?:my name is|this is|i am|i'm)\s+([A-Z][a-z]+)", re.I)


def _self_named(message: str) -> list[str]:
    """Names the writer gives THEMSELVES in their own email: a 'my name is ...' and the sign-off lines, read above
    any quoted earlier message. Never anyone they merely mention mid-text."""
    own = []
    for ln in (message or "").splitlines():
        if _QUOTE_START.match(ln):
            break
        own.append(ln)
    out = [m.group(1) for m in _MY_NAME.finditer(" ".join(own))]
    tail = [ln.strip() for ln in own if ln.strip()][-6:]
    out += [ln for ln in tail if re.match(r"^[A-Z][A-Za-z'\-]+(?:\s+[A-Z][A-Za-z'\-]+){0,3}$", ln)]
    return out


_ANY_GREETING = re.compile(
    r"^\s*(?:hello|hi|hey|dear|good\s+(?:morning|afternoon|evening|day)|greetings|salam|salaam|assalam\w*|"
    r"as-salaam\w*|marhaba|bonjour|hola|ciao|guten\s+tag|olá|ola)\b", re.I)


def _missing_greeting(draft: str) -> bool:
    """True when an email body opens with no greeting at all (card 1796: "I hope you're well." to Sarah).
    Deterministic, the first non-empty line only. An empty draft is the empty-body guard's job, not this one."""
    first = next((ln for ln in (draft or "").splitlines() if ln.strip()), "")
    return bool(first) and not _ANY_GREETING.match(first)


def _greeting_mismatch(draft: str, req: dict) -> str:
    """'' unless the email GREETS a known person who is not who it is addressed to (card 651: "Hello Mai" on
    an email to Hussein Osman). Deterministic: the greeted first name against the To name and address;
    'known person' = someone on the thread, on the deal, or in the CRM at the recipient's own domain. A name
    we do not know (a nickname, a spelling) is never blocked."""
    first = next((ln for ln in (draft or "").splitlines() if ln.strip()), "")
    mm = _GREET.match(first)
    if not mm:
        return ""
    from . import nextsteps as _ns
    # TITLES ARE NOT NAMES (card 1471): "Dear Colonel Ibrahim" greets Ibrahim, not "Colonel"
    words = [w.strip(".") for w in mm.group(1).split() if w.strip(".")]
    while words and words[0].lower() in _ns.TITLES:
        words.pop(0)
    if not words:
        return ""
    gname = words[0]
    g = _ns._norm(gname)
    if g in _GENERIC_GREET or g in {"and", "to", "or"} or len(g) < 2:
        return ""
    req = req or {}
    inq = req.get("inquiry") or {}
    to = [inq.get("email") or ""] + [str(x) for x in (req.get("to_extra") or [])]
    names_to = [inq.get("name") or ""]
    try:   # THE RECIPIENT'S OWN CRM NAME counts even when the card carries no name (card 745: "Hello Antonio"
        # to contact@antonientertainment.com, whose CRM record is Antonio Rosello, was blocked as WRONG PERSON)
        for t in to:
            own = db.one("select first_name, last_name from crm_master where lower(email)=lower(%s)", (t,)) if "@" in t else None
            if own:
                names_to.append(f"{own.get('first_name') or ''} {own.get('last_name') or ''}")
    except Exception:  # noqa: BLE001
        pass
    # THE NAME THEY SIGN WITH IS THEIR NAME (card 1648, 5 Nov 2026): John DiBartolo wrote from y23films@gmail.com,
    # so the card's name was "Y23 Films", and "Hello John" was blocked as WRONG PERSON. Their own sign-off and a
    # "my name is ..." in their own words (above any quoted email) name the recipient.
    names_to += _self_named(inq.get("message") or "")
    for h in names_to + [t.split("@")[0] for t in to]:
        h = _ns._norm(h)
        if (g in re.split(r"[^a-z]+", h) or (len(g) >= 3 and g in re.sub(r"[^a-z]+", "", h))
                or any(_ns.name_like(g, t) for t in re.split(r"[^a-z]+", h) if t)):
            return ""
    _named_to = [t for h in names_to for t in re.split(r"[^a-z]+", _ns._norm(h)) if len(t) >= 2]
    # HIS WORDS WIN: a name he gave on this card ("greet him as Bob") is never blocked
    # the brief counts only on an email he composed: a brief Cortex wrote (a post-meeting follow-up naming "Islam
    # Salah", HBMSU card 1498) is not his words
    _sys_brief = any(req.get(k) for k in ("system_note", "followup", "next_step", "auto_source", "proposal_card",
                                          "creative_set", "commitment"))
    _his = " ".join(str(x or "") for x in (req.get("card_corrections"), req.get("pending_instruction"),
                                          _CORRECTION_NOW.get(), "" if _sys_brief else req.get("brief")))
    if g in re.split(r"[^a-z]+", _ns._norm(_his)):
        return ""
    known = any(g in re.split(r"[^a-z]+", str(a).split("@")[0].lower())
                for a in (req.get("thread_cc") or []) + (req.get("cc_extra") or []))
    try:
        dom = (inq.get("email") or "").split("@")[-1].lower()
        # a free-mail domain is not a company: every John on gmail.com is not this John's colleague
        from .newsletter import _FREEMAIL
        if not known and dom and dom not in _FREEMAIL:
            known = bool(db.one("select 1 from crm_master where lower(email) like %s and lower(first_name)=%s "
                                "limit 1", ("%@" + dom, g)))
        if not known and req.get("deal_id"):
            d = db.one("select contacts from crm_projects where id=%s", (int(req["deal_id"]),)) or {}
            known = any(g in re.split(r"[^a-z]+", str((c or {}).get("name") or "").lower())
                        for c in (d.get("contacts") or []))
    except Exception:  # noqa: BLE001
        pass
    if not known:
        # A GREETING TO SOMEONE WHO IS NOT ON THE TO LINE IS WRONG, KNOWN OR NOT (card 1471, 25 Oct 2026): when we know
        # the recipient's name, a greeted name sharing nothing with it is blocked. Nicknames that keep the first two
        # letters (Kostas / Konstantinos) pass; with no name for the recipient, nothing is blocked.
        if not _named_to or any(g[:2] == t[:2] for t in _named_to):
            return ""
    return (f"it greets '{mm.group(1).strip()}' but it is addressed to {inq.get('name') or inq.get('email')} "
            f"({inq.get('email')})")


def _context_only(req: dict) -> bool:
    """The files on this card are the drafter's EYES ONLY: the client's own inbound files, or a file the owner
    shared in a Talk turn so Cortex could read it (owner, 20 Nov 2026, card 1875). Neither is ever sent."""
    req = req or {}
    return bool(req.get("inbound_attachments") or req.get("context_files"))


def _has_outgoing_attachment(req: dict) -> bool:
    """Does this email genuinely carry a file? Library documents on the card, or our own files (never the
    client's inbound ones, nor a file he shared as context, which are the drafter's eyes only)."""
    req = req or {}
    if req.get("attach_docs"):
        return True
    return bool(req.get("attachments")) and not _context_only(req)


def _outgoing_names(req: dict) -> list[str]:
    """Every file this email will carry: library documents AND files uploaded onto the card. The read-through
    used to see only the library ones, so on card 1239 (two option PDFs uploaded by hand) it decided nothing was
    attached and changed "Please find attached our quotation" to "Please find our quotation" (14 Oct 2026)."""
    req = req or {}
    names = [r.get("filename") for r in (req.get("attach_docs") or []) if r.get("filename")]
    if req.get("attachments") and not _context_only(req):
        up = [n for n in (req.get("attachment_names") or []) if n]
        names += up or [f"uploaded file {i + 1}" for i in range(len(req["attachments"]))]
    return names


def _attachment_claim(draft: str, req: dict) -> str:
    """'' when the email is truthful; else the sentence claiming an attachment the email does not carry."""
    if _has_outgoing_attachment(req):
        return ""
    m = _ATTACH_CLAIM.search(draft or "")
    if not m:
        return ""
    start = max(draft.rfind(".", 0, m.start()), draft.rfind("\n", 0, m.start())) + 1
    end = min([i for i in (draft.find(".", m.end()), draft.find("\n", m.end())) if i >= 0] or [len(draft)])
    return re.sub(r"\s+", " ", draft[start:end + 1]).strip()[:220]


def _ensure_clean_email(skill: dict, company: dict, dreq: dict, draft: str,
                        prev: str | None = None, owner: str = "") -> str:
    """HARD output check for email drafts: system/meta text addressed to Cortex or the owner must never
    appear in a client email. One automatic retry with explicit feedback; the send-layer placeholder
    guard remains the final backstop. `owner` = his correction words on this redraft: the read-through
    may never cut what they asked for."""
    try:
        draft = _ensure_clean_email_inner(skill, company, dreq, draft, prev, owner=owner)
    finally:
        pass
    try:
        draft, _wfix = _fix_weekdays(draft)
        if _wfix:
            print(f"[weekday] corrected: {'; '.join(_wfix)}", flush=True)
    except Exception:  # noqa: BLE001
        pass
    try:
        draft = _with_slides_link(draft, dreq)
    except Exception:  # noqa: BLE001
        pass
    try:
        draft = _strip_campaign_optout(draft)
    except Exception:  # noqa: BLE001
        pass
    return draft


# THE "OUT" LINE BELONGS TO INSTANTLY CAMPAIGNS ONLY (owner, 10 Dec 2026). Card 2212, an engaged follow-up to Vikas
# from rashad@sensa.digital, ended "If you're sure you'll never need support ... just reply "out" and I won't message
# you again": it was drafted on outreach-cold-email-campaigns, whose OPT-OUT LINE rule said "every cold campaign
# email". That line is for the campaign sequences sent from the outreach mailboxes (instantly.py writes and checks
# those itself). Every email that passes through here is sent from one of OUR OWN addresses, which means they have
# already engaged, so the line never survives the clean pass, whatever a rule or a model says.
_CAMPAIGN_OPTOUT = re.compile(
    r"\b(?:reply|respond|answer|write)\b[^\n]{0,60}?[\"'“‘]out[\"'”’]"
    r"|\bwon'?t (?:message|email|contact) you again\b|\bnever (?:message|email|contact) you again\b", re.I)


def _strip_campaign_optout(draft: str) -> str:
    if not draft or not _CAMPAIGN_OPTOUT.search(draft):
        return draft
    lines = [ln for ln in draft.split("\n") if not _CAMPAIGN_OPTOUT.search(ln)]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# AN ATTACHED DECK'S SLIDES LINK IS IN THE BODY, ALWAYS (owner, 7 Dec 2026). Card 2145 (DTC) attached the AI influencer
# deck and its Google Slides twin showed beside it in the cockpit, but the email itself carried no link: his
# word-for-word text left the writer nothing to add, and the drafting instruction is only an instruction. Code now
# puts the line in after the paragraph that mentions the deck (else before the sign-off) whenever an attached deck
# has a Slides twin and the body does not already carry its link. The wording is setting `slides_link_line`
# ({url} = the link); the email-handling rule GOOGLE SLIDES LINK says the same.
SLIDES_LINK_LINE = "You can also view the deck as a Google Slides presentation, with the films playing inside it: {url}"
_SIGNOFF_PARA = re.compile(r"\s*(best|kind|warm|many thanks|thanks|thank you|regards|sincerely|cheers)\b", re.I)


def _with_slides_link(draft: str, dreq: dict) -> str:
    sl = [x for x in ((dreq or {}).get("attach_slides") or []) if isinstance(x, dict) and x.get("url")]
    if not draft or not sl:
        return draft
    tmpl = str(db.setting_get("slides_link_line") or SLIDES_LINK_LINE)
    for x in sl:
        if x["url"] in draft:
            continue
        paras = draft.split("\n\n")
        at = next((k for k, p in enumerate(paras) if k and re.search(r"\b(deck|presentation)\b", p, re.I)), None)
        if at is None:
            at = next((k - 1 for k, p in enumerate(paras) if k and _SIGNOFF_PARA.match(p)), len(paras) - 1)
        paras.insert(at + 1, tmpl.replace("{url}", x["url"]))
        draft = "\n\n".join(paras)
    return draft


def _ensure_clean_email_inner(skill: dict, company: dict, dreq: dict, draft: str,
                              prev: str | None = None, owner: str = "") -> str:
    try:
        if draft and _META_LEAK.search(draft):
            draft = worker.draft(skill, company, dreq, prev_draft=prev, manager_feedback=[
                "Your output contained system/meta text addressed to Cortex or the owner (e.g. 'CORTEX, "
                "two actions to set', 'OWNER TO CONFIRM'). The email body must contain ONLY the message "
                "the client reads. Remove every non-client line; reminders and internal work are handled "
                "by the system, never written into the email."])
    except Exception:  # noqa: BLE001
        pass
    try:   # NO GREETING AT ALL: one redraft here (card 1796, 16 Nov 2026: a chase to Sarah opened "I hope you're
        # well." with no "Hello Sarah," and nothing caught it). His own words on the card win: a correction that
        # talks about the greeting is never second-guessed.
        if draft and _missing_greeting(draft) and not re.search(r"greet|hello|salutation|\bdear\b", owner or "", re.I):
            draft = worker.draft(skill, company, dreq, prev_draft=draft, manager_feedback=[
                "Your draft has NO GREETING. An email opens with a greeting to the person it is addressed to, "
                "on its own line, in the company's usual form (e.g. 'Hello Sarah,'), then the message. Keep "
                "everything else exactly as it is."])
    except Exception:  # noqa: BLE001
        pass
    try:   # greeting someone who is not the recipient: one redraft here; the approval gate is the guarantee
        _gm = _greeting_mismatch(draft, dreq)
        if _gm:
            draft = worker.draft(skill, company, dreq, prev_draft=draft, manager_feedback=[
                f"WRONG PERSON: {_gm}. Write to the person this email is addressed to and greet them by "
                "their own name; never greet anyone else."])
    except Exception:  # noqa: BLE001
        pass
    try:   # an attachment claimed but not carried: one redraft here; the approval gate is the guarantee
        _claim = _attachment_claim(draft, dreq)
        if _claim:
            draft = worker.draft(skill, company, dreq, prev_draft=draft, manager_feedback=[
                f"Your draft says a file is attached, but NOTHING is attached to this email: \"{_claim}\". "
                "Never say anything is attached, enclosed or included unless it genuinely is. Remove that "
                "claim: offer to send it, or refer to what was sent before, in your own words."])
    except Exception:  # noqa: BLE001
        pass
    return _read_through(company, dreq, _ensure_real_links(skill, company, dreq, draft), owner=owner)


# HIS CORRECTION SURVIVES THE READ-THROUGH (Estithmar card 1405, 21 Oct 2026). He told the card to confirm the call
# and ask whether they could use our Meet link, or else send their own invite. The redraft wrote it; the read-through
# then "fixed" a repeated 'looking forward' and handed back the email with his ask collapsed into "Here is the Google
# Meet link for the call", so the correction looked ignored. The read-through is told his words, and CODE refuses any
# fix that loses a sentence carrying them.
_KEEP_STOP = frozenset("""a an and are as at be but by can could do for from have if in is it its of on or our
please so that the their them then they this to we will with would you your yes no not okay ok just also kindly
""".split())


def _content_words(s: str) -> set:
    return {w for w in re.findall(r"[a-z]{3,}", re.sub(r"https?://\S+", " ", (s or "").lower()))
            if w not in _KEEP_STOP}


def _sentences(text: str) -> list:
    return [x.strip() for x in re.split(r"(?<=[.!?])\s+|\n+", text or "") if len(x.strip()) > 2]


def _owner_ask_lost(before: str, after: str, owner: str) -> str:
    """A sentence of `before` that carries the owner's words and is gone from `after`, else ''. Carries = shares
    3+ content words with his words; gone = no sentence of `after` shares 60% of its content words."""
    want = _content_words(owner)
    if not want:
        return ""
    after_sets = [_content_words(s) for s in _sentences(after)]
    for s in _sentences(before):
        cw = _content_words(s)
        if len(cw & want) < 3:
            continue
        if not any(cw and len(cw & a) / len(cw) >= 0.6 for a in after_sets):
            return s
    return ""


def _read_through(company: dict, dreq: dict, draft: str, owner: str = "") -> str:
    """THE FINAL READ, AS A PERSON WOULD (owner, 23 Sep 2026). Card 876 went to the Inbox saying "I would also be
    glad to send over our company profile", then "Looking forward to hearing from you.", then "Please also see our
    company profile attached", because every pass edits one thing and none of them reads the whole email again.
    This pass reads the finished email top to bottom with the real attachment list and fixes ONLY what a careful
    reader would refuse to send: a sentence contradicting another, the same point made twice, a sentence sitting
    after the closing line, an offer to send a file that is attached, a claim about a file that is not. Wording
    and voice are otherwise untouched; on any doubt the draft is returned as it was."""
    try:
        if not (draft or "").strip():
            return draft
        names = _outgoing_names(dreq)
        out = provider.think_json(
            "You are the last reader of an email before it is sent, checking it as a careful colleague would. "
            "Read it top to bottom. Fix ONLY these faults, minimally, keeping every other word, the voice and the "
            "structure exactly as written: (1) two sentences that contradict each other; (2) the same point made "
            "twice; (3) a sentence placed after the closing line ('Looking forward to...', 'Best regards') that "
            "belongs in the body; (4) an offer to send a file later when that file is attached (say it is attached, "
            "once, in the body); (5) a file described as attached that is not in the attachment list; (6) words that "
            "describe how the email itself is written or what the writer was told, rather than speaking to the "
            "reader ('framed as optional', 'as instructed', 'without being pushy', 'keeping it brief'): remove "
            "just those words. Return JSON "
            '{"ok": true} when nothing needs fixing, else {"ok": false, "issues": ["<one line each>"], "email": '
            '"<the corrected email body, complete, plain text>"}. Never add new content, offers or pleasantries.',
            "ATTACHED FILES: " + (", ".join(names) or "(none)")
            + (f"\n\nTHE OWNER ASKED FOR THIS ON THIS REDRAFT (it is deliberate: keep every sentence that carries "
               f"it, never cut, merge or soften it; an offer beside a request is not a contradiction):\n{owner[:1500]}"
               if (owner or "").strip() else "")
            + "\n\nEMAIL:\n" + draft[:6000],
            model=provider.MODEL_FAST, max_tokens=3000, purpose="email-read-through", company=company.get("slug"))
        if isinstance(out, dict) and out.get("ok") is False and (out.get("email") or "").strip():
            fixed = str(out["email"]).strip()
            if 0.5 < len(fixed) / max(1, len(draft)) < 1.5:     # a fix, not a rewrite
                _lost = _owner_ask_lost(draft, fixed, owner)
                if _lost:
                    print(f"[read-through] fix refused, it cut the owner's ask: {_lost[:140]}", flush=True)
                    return draft
                print(f"[read-through] fixed: {'; '.join(str(i) for i in (out.get('issues') or [])[:4])}", flush=True)
                return fixed
    except Exception:  # noqa: BLE001 - the read-through is a check, never a blocker
        pass
    return draft


_URL_RX = re.compile(r"https?://[^\s<>\")\]]+")


def _links_in(text: str) -> list:
    """Every URL in a piece of text, trailing punctuation trimmed, in order, once each."""
    return list(dict.fromkeys(u.rstrip(".,;:!?'") for u in _URL_RX.findall(text or "")))


def _remember_owner_links(task: dict, text: str) -> dict:
    """A LINK A PERSON GIVES IS REAL (owner, 14 Sep 2026: "any link that's provided through any card, on any
    company, and through Talk, should be accepted, otherwise we can't give it the right feedback"). The
    invented-link guard only trusted links already in the card's context, so a YouTube link typed into card
    feedback was treated as made up and stripped on the redraft. Links from a person's own words are kept on
    the card as `request.owner_links`: the guard and the Manager both trust everything in the request, and
    the drafter is shown them. Returns the (refreshed) task."""
    links = _links_in(text)
    if not links or not task:
        return task
    req = dict(task.get("request") or {})
    have = list(req.get("owner_links") or [])
    new = [u for u in links if u not in have]
    if not new:
        return task
    req["owner_links"] = have + new
    return store.update_task(task["id"], request=req) or {**task, "request": req}


def _ensure_real_links(skill: dict, company: dict, dreq: dict, draft: str) -> str:
    """HARD invented-link check: every URL in an email draft must exist somewhere in the request context
    the drafter was served (media library shelf, thread history, meeting link, brief, notes) or belong to
    the company's own site. A model must never mint a must-be-real value — card 384 shipped two invented
    'library' links. One retry naming the offenders; the Manager gets the same allowlist as a backstop."""
    try:
        found = _URL_RX.findall(draft or "")
        if not found:
            return draft
        ctx = json.dumps(dreq, default=str)
        if isinstance(company, dict):   # the profile's own links (review link, live site) are real by construction
            ctx += " " + " ".join(worker.profile.trusted_links(company.get("id")))
        site = ((company.get("data") or {}).get("website") or "") if isinstance(company, dict) else ""
        bad = [u for u in found
               if u.rstrip(".,;") not in ctx
               and not (site and u.startswith(site.rstrip("/")))]
        if bad:
            return worker.draft(skill, company, dreq, prev_draft=draft, manager_feedback=[
                "Your draft contains links that DO NOT EXIST: " + ", ".join(bad[:5]) + ". You may only "
                "use links given to you in this request (the MEDIA LIBRARY list, the conversation "
                "history, a booked meeting link). Rewrite using only real links, or share no link at "
                "all and offer to send samples."])
    except Exception:  # noqa: BLE001
        pass
    return draft


def _confirm_rule(task: dict, skill: dict, yes: bool, universal: bool = False) -> None:
    raw = db.setting_get(f"rule:{task['id']}")
    rt = raw.get("rule") if isinstance(raw, dict) else raw
    if yes and rt:
        if universal:
            store.add_universal_rule(skill["skill_key"], rt)
            where = "ALL companies (universal)"
        else:
            store.add_rule(skill["id"], rt)
            where = f"'{skill['name']}'"
        store.log_decision(task["id"], skill["id"], "owner", "rule_confirmed",
                           note=("[universal] " if universal else "") + rt)
        tg.send(f"Added to {where}: “{rt}”. I'll follow it from now on.")
    else:
        tg.send("Okay — not adding a rule.")
    db.setting_set(f"rule:{task['id']}", None)


# ---------- programmatic actions (cockpit API surface) ----------

def _load(task_id: int):
    task = store.get_task(task_id)
    if not task:
        return None, None, None
    return task, store.get_skill(task["skill_id"]), store.get_company(task["company_id"])


def approve_task(task_id: int, stepup_token: str | None = None, run_at: str | None = None) -> dict:
    task, skill, company = _load(task_id)
    if not task:
        return {"ok": False, "error": "no such task"}
    if task["status"] not in ("awaiting_approval", "awaiting_correction"):
        return {"ok": False, "error": f"task is '{task['status']}', not awaiting approval"}
    _wq = (task.get("request") or {}).get("waiting_quote")
    if _wq and task["kind"] in EMAIL_RENDER_KINDS:
        _q = db.one("select status from tasks where id=%s", (int(_wq),)) or {}
        if _q.get("status") in ("new", "drafting", "awaiting_approval", "awaiting_correction"):
            return {"ok": False, "error": f"Approve the quotation on card #{_wq} first: this email is then redrafted "
                                          "with it attached."}
    # SAFEGUARD: a newsletter that touches the real list NEVER goes on a plain approve. Stage 2
    # (newsletter_review) SCHEDULES for the 1st; Stage 3 (newsletter_send) SENDS. Both require the
    # operator to echo the exact recipient count first.
    if task["kind"] == "newsletter_idea":
        # the test send goes to real people (your reviewers) — surface exactly WHO, and require the same
        # count-confirm + PIN/fingerprint as any outbound send so a plain approve never fires it.
        g = newsletter.test_group(task["company_id"])
        return {"ok": False, "needs_confirm": True, "action": "test", "company": company["name"],
                "recipients": len(g), "to": [{"email": x["email"], "name": x.get("name")} for x in g]}
    if task["kind"] == "newsletter_test":
        # A TEST COPY of a built issue to named addresses (owner, 13 Sep 2026: "send it through Cortex so I can
        # confirm it's one recipient"). Same gate as every outward send: the typed count + PIN. Nothing else.
        to = [x for x in ((task.get("request") or {}).get("to") or []) if x]
        return {"ok": False, "needs_confirm": True, "action": "test", "company": company["name"],
                "recipients": len(to), "to": [{"email": x, "name": ""} for x in to]}
    if task["kind"] in ("newsletter_review", "newsletter_send"):
        n = len(newsletter.recipients(task["company_id"], task["id"]))
        action = "schedule" if task["kind"] == "newsletter_review" else "send"
        info = {"ok": False, "needs_confirm": True, "recipients": n, "company": company["name"], "action": action,
                "audience": newsletter.audience_summary(task["company_id"], task["id"]),
                "mail_month": newsletter.usage_line(n)}
        if action == "schedule":
            info["date"] = _next_newsletter_slot(company["id"]).strftime("%-d %b %Y")
        return info
    if task["kind"] in EMAIL_RENDER_KINDS:
        _why = email_send_problem(task)
        if _why:
            return {"ok": False, "blocked": True, "error": _why}
    gate = _biometric_gate(task["kind"] in _APPROVE_PUBLIC, stepup_token, money=is_money(task),
                           owner_only=bool((task.get("request") or {}).get("owner_only")))
    if gate:
        return gate
    return _approve_after_gate(task, skill, company, run_at)


def email_send_problem(task: dict) -> str:
    """'' when an email card may send, else the reason it cannot. ONE function for the approve gate AND the card
    (owner, 5 Nov 2026: "the draft should not appear on the inbox if it's unapprovable"): card 1648 looked ready,
    and Approve did nothing visible, because these checks only ran when he tapped it."""
    if True:   # one indent kept so the checks read as they always did
        # A recipient-less email card must never look approvable. Card 398 was composed through the
        # generic task path (no inquiry block), so it sat in the Inbox with an empty To and the reply
        # fallback subject 'Re: your enquiry' (31 Aug 2026).
        _to = ((task.get("request") or {}).get("inquiry") or {}).get("email") or ""
        if "@" not in _to:
            return ("this card has NO recipient — tell me who it goes to and I'll set it, "
                    "nothing can send until then")
        # ADDRESSED TO SOMEONE WHO HAS LEFT: cc is filtered silently, but the To is not a detail to fix
        # quietly - the email would go nowhere and the chase would look answered. Stop and say so.
        # NO BODY, NO SEND. An empty draft renders as just the signature, and approving it would have
        # sent Antonio Rosello "Best regards" and nothing else (card 545, 10 Sep 2026).
        if not re.sub(r"\s+", "", task.get("draft") or ""):
            return ("this card has NO email body - nothing was drafted, so approving would send "
                             "only a signature. Ask me to redraft it; nothing can send until then.")
        # THE GREETING MATCHES THE RECIPIENT: never "Hello Mai" on an email to Hussein (card 651, MAH Gold).
        _gm = _greeting_mismatch(task.get("draft") or "", task.get("request") or {})
        if _gm:
            return (f"WRONG PERSON: {_gm}. Fix the greeting or who it goes to; nothing can send "
                             "until then.")
        # NOTHING IS "ATTACHED" UNLESS IT IS: the guarantee, whatever the drafter did (card 631, Brandgate).
        _claim = _attachment_claim(task.get("draft") or "", task.get("request") or {})
        if _claim:
            return (f"this email says something is attached, but NOTHING is attached (\"{_claim}\"). "
                             "Attach the file on the card, or ask me to take that line out; nothing can "
                             "send until then.")
        # WRONG PERSON IN THE BODY: never send an email that introduces itself as someone else.
        try:
            _cco = store.get_company(task.get("company_id")) or {}
            _frm = ((task.get("request") or {}).get("from_email") or "").strip() \
                or ((profile.get(_cco.get("id")) or {}).get("reply_from") or "").strip()
            _mm = _identity_mismatch(task.get("draft") or "", _frm, _cco)
            if _mm:
                return _mm
        except Exception:  # noqa: BLE001
            pass
        _gone = db.one("select email from crm_master where lower(email)=lower(%s) and "
                       "lower(coalesce(lead_status,''))='left-company'", (_to,))
        if _gone:
            return (f"{_to} has LEFT their company — this would send into a dead mailbox. "
                             "Tell me who it should go to instead and I'll repoint it.")
    return ""


def _approve_after_gate(task: dict, skill: dict, company: dict, run_at: str | None) -> dict:
    task_id = task["id"]
    if run_at:
        # APPROVE AND SCHEDULE (owner, 30 Aug): he authenticates NOW and the send fires later. The card
        # is parked as a one-off scheduled task carrying an approved-send marker, so the clock EXECUTES
        # it (never re-drafts). Everything he approved - draft, envelope, attachments - is frozen as is.
        try:
            when = datetime.fromisoformat(str(run_at).replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=_GST)
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "could not read that date/time"}
        if when <= datetime.now(timezone.utc):
            return {"ok": False, "error": "that time is in the past"}
        # a scheduled EMAIL gets a title that says what it is: the Calendar and the send notice used to show
        # an untitled card as 'email_draft' (owner, 13 Sep 2026)
        _r = db.one("select kind, request from tasks where id=%s", (task_id,)) or {}
        _inq = (_r.get("request") or {}).get("inquiry") or {}
        _label = None
        if _r.get("kind") in ("email_draft", "email_reply", "followup") and (_inq.get("name") or _inq.get("email")):
            _label = (f"Email to {_inq.get('name') or _inq.get('email')}"
                      + (f": {_inq.get('subject')}" if _inq.get("subject") else ""))[:200]
        db.execute("update tasks set status='scheduled', schedule_kind='once', run_at=%s, enabled=true, "
                   "title = coalesce(nullif(title, ''), %s), "
                   "request = request || '{\"approved_send\": true}'::jsonb, updated_at=now() where id=%s",
                   (when, _label, task_id))
        store.log_decision(task_id, skill["id"], "owner", "approved_scheduled",
                           note=when.astimezone(_GST).strftime("%a %-d %b %H:%M"))
        return {"ok": True, "scheduled": when.astimezone(_GST).strftime("%a %-d %b, %H:%M"),
                "task": store.get_task(task_id)}
    result = _approve(task, skill, company, stepped_up=True)
    return {"ok": True, "task": store.get_task(task_id), "result": result}


def confirm_send_task(task_id: int, count: int, stepup_token: str | None = None) -> dict:
    """Confirm a newsletter with the EXACT recipient count. Stage 2 (newsletter_review) -> SCHEDULE for the
    next free 1st; Stage 3 (newsletter_send) -> SEND now (drip). Count must match, so a misclick can't fire."""
    task, skill, company = _load(task_id)
    if not task or task["kind"] not in ("newsletter_idea", "newsletter_review", "newsletter_send", "newsletter_test"):
        return {"ok": False, "error": "not a newsletter card"}
    is_test = task["kind"] == "newsletter_idea"
    is_copy = task["kind"] == "newsletter_test"
    copy_to = [x for x in ((task.get("request") or {}).get("to") or []) if x] if is_copy else []
    n = (len(newsletter.test_group(task["company_id"])) if is_test
         else len(copy_to) if is_copy
         else len(newsletter.recipients(task["company_id"], task["id"])))
    try:
        if int(count) != n:
            label = "test group" if is_test else "list"
            return {"ok": False, "error": f"Count mismatch: you entered {count}, the {label} is {n}. Nothing done."}
    except (TypeError, ValueError):
        return {"ok": False, "error": "Enter the exact recipient count to confirm."}
    gate = _biometric_gate(True, stepup_token)   # every outward newsletter send is a public action
    if gate:
        return gate
    if is_test:   # build the issue + send the test to the (now-confirmed) reviewers + drop the review card
        return {"ok": True, "result": newsletter.execute_idea_approval(task, skill, company, "owner")}
    if is_copy:   # the stored issue, unchanged, to exactly the confirmed addresses
        return {"ok": True, "result": newsletter.send_test_copy(task, skill, company, copy_to, "owner")}
    art = db.setting_get(f"newsletter:{task_id}")
    if not art:
        return {"ok": False, "error": "no built newsletter found for this card"}
    if task["kind"] == "newsletter_review":
        return _schedule_newsletter(task, skill, company, art, n)
    cap = newsletter.check_monthly_cap(n)   # the shared Mailgun plan: never start a send that breaks it
    if not cap["ok"]:
        return {"ok": False, "error": f"Over the Mailgun monthly cap: {newsletter.usage_line(n)}. Nothing sent. "
                                      f"Raise the cap (settings.mailgun_monthly_cap) or wait for next month."}
    return _dispatch_newsletter(task, skill, company, art, n)


def _next_newsletter_slot(company_id: int, hour: int = 9) -> datetime:
    """Next free monthly newsletter slot on the company's publishing day; stacks one issue per month.
    Newsletters follow the same per-company publishing day as blogs (delegates to the universal queue)."""
    return contentqueue.next_slot(company_id, "newsletter_scheduled", hour)


def _schedule_newsletter(task, skill, company, art, n) -> dict:
    """Stage 2 confirm: put the approved issue on the calendar as a one-off task for the next free 1st-of-month."""
    slot = _next_newsletter_slot(company["id"])
    t = db.execute(
        "insert into tasks (company_id,skill_id,kind,request,status,origin,title,schedule_kind,run_at,enabled) "
        "values (%s,%s,'newsletter_scheduled',%s,'scheduled','calendar',%s,'once',%s,true) returning *",
        (company["id"], skill["id"], Json({"subject": art["subject"], "review_task_id": task["id"]}),
         art["subject"], slot))
    db.setting_set(f"newsletter:{t['id']}", art)   # the built issue, keyed by the NEW scheduled task
    store.update_task(task["id"], status="done")
    store.log_decision(task["id"], skill["id"], "owner", "newsletter_scheduled",
                       note=art["subject"], snapshot={"when": slot.isoformat(), "recipients": n})
    db.setting_set(f"newsletter:{task['id']}", None)
    when = slot.strftime("%-d %b %Y")
    return {"ok": True, "result": {"scheduled": when,
                                   "sent_to": f"scheduled for {when} ({n:,} contacts) - now on the calendar"}}


def _publish_day(company_id: int) -> int:
    """The company's fixed monthly publishing day (1-28). Canonical home is contentqueue (shared by every
    content type); kept here as a thin alias for existing callers."""
    return contentqueue.publish_day(company_id)


def _next_blog_slot(company_id: int, hour: int = 9) -> datetime:
    """Next free monthly blog slot on the company's publishing day (delegates to the universal queue)."""
    return contentqueue.next_slot(company_id, "blog_scheduled", hour)


def _schedule_blog(task: dict, skill: dict, company: dict, actor: str) -> dict:
    """Approve a blog -> QUEUE it to publish on the company's next monthly publishing day (instead of going
    live now). It shows on the calendar 'Upcoming' and auto-publishes on the date via promote_due_tasks."""
    info = db.setting_get(f"wp:{task['id']}") or {}
    slot = _next_blog_slot(company["id"])
    db.execute("update tasks set kind='blog_scheduled', status='scheduled', schedule_kind='once', "
               "origin='calendar', run_at=%s, title=%s, enabled=true where id=%s",
               (slot, info.get("title") or "Blog post", task["id"]))
    store.log_decision(task["id"], skill["id"], actor, "blog_scheduled",
                       note=info.get("title"), snapshot={"post_id": info.get("post_id"), "when": slot.isoformat()})
    when = slot.strftime("%-d %b %Y")
    tg.send(f"[{company['name']}] blog '{info.get('title','')}' queued to publish {when} — now on the calendar.")
    return {"scheduled": when, "title": info.get("title")}


def bump_blog_to_front(task_id: int) -> dict:
    """Bump a queued item to the front of its company's queue (others slide back a month). Now generic over
    every content kind — kept under this name for existing callers; delegates to the universal queue."""
    return contentqueue.bump_to_front(task_id)


def _dispatch_newsletter(task, skill, company, art, n) -> dict:
    """Stage 3 confirm: actually send (throttled drip). Counts toward earned-auto (offer at 5)."""
    cid = company["id"]
    recips = newsletter.recipients(cid, task["id"])
    per_hour = int(db.setting_get("newsletter_per_hour") or newsletter.DEFAULT_PER_HOUR)
    jid = newsletter.enqueue_send(cid, task["id"], art, recips, per_hour)
    store.update_task(task["id"], status="done", last_status=f"sending (job {jid})")
    store.log_decision(task["id"], skill["id"], "owner", "newsletter_dispatched", note=art["subject"],
                       snapshot={"job_id": jid, "recipients": len(recips), "per_hour": per_hour,
                                 "audience": newsletter.audience_summary(cid, task["id"])})
    db.setting_set(f"newsletter:{task['id']}", None)
    streak = int(db.setting_get(f"nl_streak:{cid}") or 0) + 1
    db.setting_set(f"nl_streak:{cid}", streak)
    if streak >= 5 and not db.setting_get(f"nl_auto:{cid}"):
        tg.send(f"You've confirmed {streak} monthly sends for {company['name']}. Put the monthly newsletter "
                f"send on AUTO (skip the Stage-3 confirm from now on)?",
                [[tg.button("Yes, auto", f"nlauto:{cid}:1"), tg.button("Keep confirming", f"nlauto:{cid}:0")]])
    hrs = round(len(recips) / per_hour, 1)
    return {"ok": True, "result": {"sent_to": f"the live list, drip {per_hour}/hour (~{hrs}h for {n:,})",
                                   "queued": True, "job": jid, "streak": streak}}


def newsletter_send_now(task_id: int) -> dict:
    """Owner asks for a one-off send NOW instead of waiting for the monthly slot: turn the review card (or an
    already-scheduled issue) into the Stage-3 send card. NOTHING sends here: the owner still confirms the exact
    count + PIN on that card, and the send drips as usual. The monthly cadence is untouched (13 Sep 2026)."""
    task = store.get_task(task_id)
    if not task or task["kind"] not in ("newsletter_review", "newsletter_scheduled", "newsletter_send"):
        return {"ok": False, "error": "not a built newsletter card (review / scheduled / send)"}
    art = db.setting_get(f"newsletter:{task_id}")
    if not art:
        return {"ok": False, "error": "no built newsletter found for this card"}
    cid = task["company_id"]
    summary = newsletter.audience_summary(cid, task_id)
    store.update_task(task_id, kind="newsletter_send", schedule_kind=None, run_at=None, enabled=True,
                      draft=f"Subject: {art['subject']}\n\nONE-OFF SEND NOW (owner request). Confirm the exact count to "
                            f"start the drip.\nAudience: {summary}", status="awaiting_approval")
    return {"ok": True, "task_id": task_id, "audience": summary,
            "recipients": len(newsletter.recipients(cid, task_id))}


def newsletter_test_card(source_task_id: int, emails: list[str], actor: str = "owner") -> dict:
    """Raise an Inbox card to send a TEST COPY of a built issue (review / scheduled / send card, or a finished
    send by its task id) to named addresses. The card is the gate: approve -> type the recipient count -> PIN ->
    it sends. Never sends here."""
    src = store.get_task(source_task_id)
    if not src:
        return {"ok": False, "error": "no such card"}
    art = newsletter.issue_artifact(source_task_id)
    if not art.get("html"):
        return {"ok": False, "error": "that card has no built issue"}
    to = sorted({(e or "").strip().lower() for e in emails if e and "@" in e})
    if not to:
        return {"ok": False, "error": "no valid email addresses"}
    t = store.create_task(src["company_id"], src["skill_id"], "newsletter_test",
                          {"title": f"Test copy: {art['subject']}", "subject": art["subject"],
                           "source_task_id": source_task_id, "to": to})
    store.update_task(t["id"], title=f"Test copy: {art['subject']}", status="awaiting_approval",
                      draft=f"Subject: {art['subject']}" + chr(10) + chr(10) +
                            f"Send a TEST copy of this issue to: {', '.join(to)}" + chr(10) +
                            "Approve, then type the number of recipients to confirm.")
    _push_approval(store.get_task(t["id"]), store.get_skill(src["skill_id"]), store.get_company(src["company_id"]))
    return {"ok": True, "task_id": t["id"], "to": to, "subject": art["subject"]}


def newsletter_schedule_later(task_id: int) -> dict:
    """The other half of the pair on a send card: put this issue back on the monthly queue instead of sending
    now. Converts the send card to a review card; the owner then confirms count + PIN and it takes the next
    free slot. Nothing sends (13 Sep 2026)."""
    task = store.get_task(task_id)
    if not task or task["kind"] != "newsletter_send":
        return {"ok": False, "error": "not a newsletter send card"}
    art = db.setting_get(f"newsletter:{task_id}")
    if not art:
        return {"ok": False, "error": "no built newsletter found for this card"}
    store.update_task(task_id, kind="newsletter_review", schedule_kind=None, run_at=None, enabled=True,
                      draft=f"Subject: {art['subject']}" + chr(10) + chr(10) +
                            "Approve to schedule it on the next free monthly slot.", status="awaiting_approval")
    return {"ok": True, "task_id": task_id}


def blog_publish_now(task_id: int) -> dict:
    """Publish an already-approved, queued blog post NOW instead of on its monthly slot: its run_at becomes now,
    the unified clock promotes it within a minute and go_live publishes the staged draft. The card must already
    be `blog_scheduled` (approval + PIN happened at approve), so this is a timing change, not an approval."""
    task = store.get_task(task_id)
    if not task or task["kind"] != "blog_scheduled" or task.get("status") != "scheduled":
        return {"ok": False, "error": "not a queued (approved) blog post"}
    db.execute("update tasks set run_at=now(), updated_at=now() where id=%s", (task_id,))
    store.log_decision(task_id, task.get("skill_id"), "owner", "blog_publish_now", note=task.get("title"))
    return {"ok": True, "task_id": task_id, "publishes": "within a minute"}


def set_newsletter_paused(paused: bool) -> dict:
    """Emergency stop for ALL newsletter sending: pauses in-flight drips and blocks scheduled/auto sends."""
    db.setting_set("newsletter_paused", bool(paused))
    tg.send(f"⚠️ Newsletter sending is now {'PAUSED' if paused else 'resumed'}.")
    return {"ok": True, "paused": bool(paused)}


def set_newsletter_auto(company_id: int, on: bool) -> dict:
    db.setting_set(f"nl_auto:{company_id}", bool(on))
    return {"ok": True, "auto": bool(on)}


def newsletter_status() -> dict:
    return {"ok": True, "paused": bool(db.setting_get("newsletter_paused"))}


def set_email_sending_paused(paused: bool) -> dict:
    """Emergency stop for ALL outbound Gmail email (replies from official addresses). Enforced at
    gmail.send_message, so nothing sends while paused."""
    db.setting_set("email_sending_paused", bool(paused))
    tg.send(f"⚠️ Outbound email sending is now {'PAUSED' if paused else 'resumed'}.")
    return {"ok": True, "paused": bool(paused)}


def email_status() -> dict:
    return {"ok": True, "paused": bool(db.setting_get("email_sending_paused"))}


def _start_touch(co: dict, deal_id, email: str, inq: dict, texts: list, source: str, phone: str = "") -> None:
    """A new lead became an opportunity: the personal-touch track starts (touch.py). Never costs the reply card."""
    try:
        from . import touch
        r = touch.start(co, deal_id, email=email, name=(inq or {}).get("name") or "",
                        org=(inq or {}).get("company") or "", texts=texts, phone=phone, source=source)
        if r.get("started"):
            print(f"[touch] deal {deal_id}: started, phone {r.get('phone') or 'none'}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[touch] deal {deal_id}: {type(e).__name__}: {e}", flush=True)


def _push_wa_contact(task: dict, req: dict, who: str) -> str:
    """AFTER the acknowledgement has gone, put them in his phone's address book. Returns a line to tell
    him, because the whole point is that he goes and messages them NEXT and needs to know they are there.

    His sequence, 10 Oct 2026: "after I've sent the auto reply, that needs to be added to my contacts."
    Google syncs it to the handset and WhatsApp reads the handset, so the stranger he is about to answer
    already has a name. Only for a card that carried the acknowledgement, never for spam, never twice.
    Fail-soft: the CRM row and the opportunity are the record."""
    if not req.get("push_contact"):
        return ""
    phone = req.get("phone") or ""
    name = who if who != phone else ""
    try:
        from . import contacts
        co = store.get_company(task["company_id"]) or {}
        src = (req.get("lead_source") or {}).get("line") or ""
        r = contacts.add_enquiry(
            phone, name=name, brand=co.get("name") or "",
            note=(req.get("triage") or {}).get("summary") or "",
            source=("Came from " + src) if src else "WhatsApp enquiry")
    except Exception as e:  # noqa: BLE001 - never let the address book cost us the send
        print(f"[whatsapp] contact push failed: {str(e)[:200]}", flush=True)
        return f"Could not add them to your contacts: {str(e)[:90]}"
    label = (name or phone).strip()
    if r.get("created"):
        note = f"{label} is in your contacts now ({phone}) - open WhatsApp and message them."
        mark = r["created"]
    elif r.get("exists"):
        note = f"{label} was already in your contacts ({phone})."
        mark = r["exists"]
    else:
        reason = r.get("error") or r.get("skipped") or "unknown"
        note = f"Could not add {label} to your contacts: {reason}"
        mark = reason
    try:
        rq = dict(req)
        rq["push_contact"] = False
        rq["contact_pushed"] = mark
        store.update_task(task["id"], request=rq)
    except Exception:  # noqa: BLE001
        pass
    print(f"[whatsapp] contact for {phone}: {mark}", flush=True)
    # the acknowledgement is his first response: the personal-touch track starts now (already in his contacts)
    _did = task.get("deal_id") or req.get("deal_id")
    if _did:
        try:
            from . import touch
            touch.start(store.get_company(task["company_id"]) or {}, _did, name=name, phone=phone,
                        push_contact=False, source="WhatsApp enquiry")
        except Exception as e:  # noqa: BLE001
            print(f"[touch] whatsapp deal {_did}: {type(e).__name__}: {e}", flush=True)
    return note


def approve_wa_reply(task_id: int) -> dict:
    """Approve a WhatsApp reply from WhatsApp itself, without the biometric step-up.

    THE EXEMPTION IS ONE KIND WIDE, ON PURPOSE (owner, 28 Sep 2026). A WhatsApp enquiry is a live
    back-and-forth: making him open the cockpit and present a fingerprint for every line defeats the
    channel. Every other outward kind still takes the step-up, and this refuses anything that is not a
    `wa_reply`, so widening it later has to be a deliberate change here rather than a quiet side effect
    of reusing this entry point. The sender is verified by WhatsApp itself (`whatsapp.is_owner` against
    the message's own wa_id), which is what stands in for the step-up.
    """
    task, skill, company = _load(task_id)
    if not task:
        return {"ok": False, "error": "no such task"}
    if task["kind"] != "wa_reply":
        return {"ok": False, "error": "only a WhatsApp reply can be approved from WhatsApp"}
    if task["status"] not in ("awaiting_approval", "awaiting_correction"):
        return {"ok": False, "error": f"card is '{task['status']}', not awaiting approval"}
    # `stepped_up=True` because THIS function is the step-up. There are two independent gates: the
    # `_biometric_gate` in approve_task, and `_approve`'s own check that blocks any outward kind. Passing
    # only the first one leaves the send blocked with "approve in the cockpit", which is exactly the thing
    # a WhatsApp approval exists to avoid. WhatsApp's own sender verification is what authorises it, and
    # the `wa_reply` check above is what keeps that narrow.
    result = _approve(task, skill, company, stepped_up=True)
    if result and (result.get("blocked") or result.get("needs_confirm")):
        return {"ok": False, "error": result.get("error") or "blocked"}
    return {"ok": True, "task": store.get_task(task_id), "result": result}


def _stop_chasing_on_skip(task: dict, company: dict) -> None:
    """A SKIPPED AUTOMATIC CHASE MEANS STOP CHASING THEM (owner, 13 Oct 2026). Three of Ekaterina's chases were
    rejected and the next one came anyway: nothing read a rejection. Now the deal's clock pauses, a `chase_stopped`
    event goes on its timeline (the stalled-chase net respects it), and the owner is told once. It restarts when
    they write in and we answer, or when anyone emails them from the deal."""
    req = task.get("request") or {}
    if not (req.get("lead_chase") or req.get("followup") in ("chase", "checkin", "followup", "revive")):
        return
    try:
        email = ((req.get("inquiry") or {}).get("email") or "").lower()
        if email:
            db.execute("delete from settings where key like %s", (f"lead_fu:%:{email}",))
        did = task.get("deal_id") or req.get("deal_id")
        if did:
            crm.pause_followups(int(did))
            pipeline.log_deal(int(did), "chase_stopped", "Automatic chasing stopped: the owner skipped the chase "
                              f"(card {task['id']}). It restarts when they write in or we email them.")
            t = (db.one("select title from crm_projects where id=%s", (int(did),)) or {}).get("title") or ""
            notifications.notify(f"Chasing stopped: {t[:70]}", "You skipped the automatic chase, so no more chases "
                                 "go to them. It restarts when they write in or we email them; turn it back on from "
                                 "the deal.", priority="normal", category="lead", company_id=(company or {}).get("id"),
                                 target_type="deal", target_id=str(did), dedup_key=f"chase-stopped:{did}")
    except Exception as _se:  # noqa: BLE001
        print(f"[chase-stop] {type(_se).__name__}: {_se}", flush=True)


def skip_task(task_id: int) -> dict:
    task, skill, company = _load(task_id)
    if not task:
        return {"ok": False, "error": "no such task"}
    _skip(task, skill, company)
    return {"ok": True, "task": store.get_task(task_id)}


def correct_task(task_id: int, text: str) -> dict:
    task, skill, company = _load(task_id)
    if not task:
        return {"ok": False, "error": "no such task"}
    try:
        apply_correction(task, text)
    except SentAlready as e:
        return {"ok": False, "error": str(e)}
    proposed = db.setting_get(f"rule:{task_id}")   # _maybe_propose_rule stows the inferred rule here
    return {"ok": True, "task": store.get_task(task_id),
            "proposed_rule": proposed, "skill_name": skill["name"] if skill else None,
            "company": company["name"] if company else None}


def decide_rule(task_id: int, add: bool, scope: str = "company", skill_key: str | None = None) -> dict:
    """Cockpit confirm/dismiss of the rule Cortex inferred from a correction. `scope` is the owner's
    explicit choice: 'company' (this company's skill only) or 'universal' (that skill_key on EVERY company).
    `skill_key` is the email lane he picked on the card (one of the proposal's `places`)."""
    raw = db.setting_get(f"rule:{task_id}")
    added = False
    if add and raw:
        p = _norm_proposal(task_id, raw)
        rule, skill_key_p, skill_id = p.get("rule"), p.get("skill_key"), p.get("skill_id")
        if skill_key and skill_key != skill_key_p and skill_key in {x.get("key") for x in (p.get("places") or [])}:
            _sk = store.get_skill_by_key(int(p.get("company_id") or 0), skill_key)
            if _sk:
                skill_key_p, skill_id = skill_key, _sk["id"]
        skill_key = skill_key_p
        if rule and scope == "universal" and skill_key:
            store.add_universal_rule(skill_key, rule)
            added = True
        elif rule and skill_id:
            store.add_rule(skill_id, rule)
            added = True
        if added:
            try:
                store.log_decision(task_id, skill_id, "owner", "rule_confirmed",
                                   note=("[universal] " if scope == "universal" else "") + rule)
            except Exception:  # noqa: BLE001 — the originating task may be gone; the rule still lands
                pass
    db.setting_set(f"rule:{task_id}", None)
    return {"ok": True, "added": added, "scope": scope}


# ---------- auto-intake: pull new enquiries from Gmail, draft a reply for each ----------

def poll_inquiries() -> dict:
    """The automatic intake (recent window), called on the engine loop."""
    if not EMAIL_ENQUIRY_FALLBACK:                       # sites POST enquiries direct now; email poller off
        return {"made": 0, "filtered": 0, "reason": "direct-webhook"}
    return poll_inquiries_window(days=2)


def triage_inquiry(inq: dict, company_slug: str = "tabscanner") -> dict:
    """Decide if an enquiry is a genuine potential customer/partner worth a reply, or junk (spam, bots,
    gibberish, off-topic, SEO/link-building pitches). Company-aware: each brand triages in its own context."""
    co = store.get_company_by_slug(company_slug)
    if not co:
        # NEVER judge one brand's enquiry under another brand's description. This used to fall back to a
        # hardcoded "Tabscanner, a receipt-OCR / data-extraction API", so an unresolved company had its
        # mail triaged as Tabscanner's (7 Sep 2026). No company means no verdict: it goes to a human.
        return {"genuine": True, "category": "unclear", "reason": f"unknown company '{company_slug}'"}
    ctx = worker._company_context(co)
    # WHAT COUNTS AS JUNK is judgement, and it differs per brand: it lives on the lead-qualification
    # skill, not in this function. The code fetches the shelf; the rules decide.
    _lq = store.get_skill_by_key(co["id"], "lead-qualification")
    _rules = worker._rules_block(_lq) if _lq else ""
    try:
        out = provider.think_json(
            "You triage inbound website enquiries for this company.\n" + ctx + "\n\n"
            + (_rules + "\n\n" if _rules else "")
            + "Decide if an enquiry is a GENUINE potential customer, partner, or support contact worth a "
            "human reply, or JUNK. The standing rules above define what junk means for this company; "
            "where they are silent, judge it against what this company actually does.",
            f"From: {inq.get('name')} <{inq.get('email')}>\nSubject: {inq.get('subject')}\n"
            f"Message:\n{(inq.get('message') or inq.get('snippet') or '').strip()}\n\n"
            'Return JSON: {"genuine": boolean, "category": "lead|partner|support|spam|offtopic|unclear", '
            '"reason": "short phrase"}',
            model=provider.MODEL_ROUTER, purpose="triage", company=company_slug)
        return {"genuine": bool(out.get("genuine")), "category": out.get("category") or "unclear",
                "reason": (out.get("reason") or "").strip()}
    except Exception:  # noqa: BLE001
        return {"genuine": True, "category": "unclear", "reason": "triage unavailable — defaulting to review"}


def poll_inquiries_window(days: int = 2) -> dict:
    """Pull new Tabscanner enquiries, triage out the spam, and for each GENUINE one add the contact to the
    CRM + queue a drafted reply. Deduped by Gmail id so each enquiry is handled exactly once."""
    if not gmail.connected():
        return {"made": 0, "filtered": 0, "reason": "gmail-not-connected"}
    try:
        inqs = gmail.list_inquiries(days=days)
    except Exception as e:  # noqa: BLE001
        return {"made": 0, "filtered": 0, "reason": f"list-failed: {e}"}
    co = store.get_company_by_slug("tabscanner")
    skill = store.get_skill_by_key(co["id"], "sales-first-response") if co else None
    if not (co and skill):
        return {"made": 0, "filtered": 0, "reason": "tabscanner sales-first-response skill missing"}
    seen_list = list(db.setting_get("gmail_processed") or []); seen = set(seen_list)
    filtered_log = db.setting_get("gmail_filtered") or []
    made, filtered = 0, 0
    for inq in inqs:
        gid = inq.get("gmail_id")
        if not gid or gid in seen:
            continue
        seen.add(gid)
        verdict = triage_inquiry(inq)
        if not verdict["genuine"]:                       # spam/junk: filed, NOT drafted, NOT added to CRM
            filtered_log.append({"name": inq.get("name"), "email": inq.get("email"),
                                 "category": verdict["category"], "reason": verdict["reason"]})
            filtered += 1
            continue
        try:
            crm.add_inquiry(inq, "tabscanner")           # genuine -> verified contact in the CRM
        except Exception:  # noqa: BLE001
            pass
        store.create_card(co["id"], skill["id"], "email_reply",
                          {"brief": _email_brief(inq, co), "inquiry": inq, "triage": verdict},
                          contact=inq.get("email"))
        made += 1
        if made >= 10:
            break
    db.setting_set("gmail_processed", (seen_list + [g for g in seen if g not in set(seen_list)])[-1000:])
    if filtered:
        db.setting_set("gmail_filtered", filtered_log[-200:])
    if made:
        tg.send(f"{made} genuine Tabscanner enquir{'ies' if made > 1 else 'y'} in"
                + (f" ({filtered} spam filtered out)" if filtered else "")
                + f" — drafting {'replies' if made > 1 else 'a reply'} for your approval.")
    return {"made": made, "filtered": filtered}


# ---------- generic contact-form intake (per-company, config-driven) ----------
# Some brands' website contact forms only EMAIL the catch-all inbox (no webhook). This reads those
# notification emails, parses the lead, triages spam, and routes genuine ones -> CRM + a drafted reply,
# exactly like Tabscanner's enquiry flow. Add a brand by adding a line to FORM_INTAKE.
# NOTE: all five sites now POST enquiries straight to /api/intake/enquiry (direct webhook), which triages +
# captures via the SAME intake_enquiry() core. The email pollers below are OFF (flag) to avoid double-capture;
# flip EMAIL_ENQUIRY_FALLBACK back on to use them as an email backstop.
EMAIL_ENQUIRY_FALLBACK = False
FORM_INTAKE = {
    "snaprewards": {"rt_key": "gmail_refresh_token:snaprewards", "client": "snaprewards",
                    "subject": "Site contact form", "skill": "sales-first-response"},
    "skyvision": {"rt_key": "gmail_refresh_token:skyvision", "client": "skyvision",
                  "subject": "New enquiry from", "skill": "sales-first-response"},
    # Sensa: auto-draft ON (2026-08-22) — the team (Rashad/Gino/Ayresh) approves from the Inbox.
    "sensa": {"rt_key": "gmail_refresh_token:sensa", "client": "sensa",
              "subject": "New enquiry from", "skill": "sales-first-response", "draft": True},
}


def _form_field(body: str, label: str) -> str:
    m = re.search(rf"^\s*{label}\s*:\s*(.+)$", body, re.I | re.M)
    return m.group(1).strip() if m else ""


def _parse_form_email(e: dict) -> dict:
    """Pull the lead out of a 'Name:/Email:/Phone:/Message:' contact-form notification email."""
    body = e.get("body") or e.get("snippet") or ""
    m = re.search(r"(?is)\bMessage\s*:\s*(.+?)(?:\n--\s|\Z)", body)
    return {"gmail_id": e.get("gmail_id"), "name": _form_field(body, "Name") or e.get("name"),
            "email": _form_field(body, "Email"), "phone": _form_field(body, "Phone"),
            "subject": e.get("subject"), "message": (m.group(1).strip() if m else body.strip())}


_FREE_EMAIL_DOMAINS = crm.FREE_EMAIL   # single definition (crm.py) — the domain-deal fallback uses it too


def qualify_suggest(co: dict, inq: dict) -> dict | None:
    """Run the company's `lead-qualification` skill over ONE genuine enquiry and return a suggested verdict
    {verdict, confidence, reason, bucket}. The SKILL RULES govern the judgement (dumb-waiter doctrine); the
    sender's domain is a supporting signal only. For a corporate but unfamiliar domain the model gets live web
    search so it can judge the company's standing. `bucket` is the handling bucket the rules assign (self_serve /
    conversation / strategic, '' if the rules define none) — strategic flags the owner for manual takeover.
    The owner still makes the final call (Qualify / Not qualified). Never raises into the caller."""
    skill = store.get_skill_by_key(co["id"], "lead-qualification")
    if not skill:
        return None
    email = (inq.get("email") or "").strip().lower()
    domain = email.split("@")[-1] if "@" in email else ""
    free = (domain in _FREE_EMAIL_DOMAINS) or not domain
    # the EFFECTIVE rules (universal + local), like every other skill reader: universal lead-qualification rules
    # never reached qualification before (audit step 2e)
    rules = "\n".join(f"- {r}" for r in worker._rule_lines(skill)) or (skill.get("craft") or "")
    ctx = co.get("context") or {}
    system = (
        f"You qualify inbound sales enquiries for {co.get('name')}."
        + (f" Products/services: {ctx.get('products')}." if ctx.get("products") else "")
        + f"\nApply these qualification rules exactly — they define what qualifies and how each kind of lead "
        f"is handled:\n{rules}\n\n"
        "Decide whether THIS enquiry is a qualified opportunity. The rules above govern the judgement; the "
        "sender's email domain (corporate vs free/personal) is a supporting signal, not the verdict. "
        "When you have web search, ALSO research the SENDER as a person (their name + company: LinkedIn, "
        "company site, public profiles) — their role and where they are based — because replies tailor "
        "suggested call times to the lead's timezone. Report only what you actually found; empty strings "
        "otherwise, never a guess. "
        "Return a JSON object: {\"verdict\": \"qualified\" | \"not_qualified\" | \"needs_info\", "
        "\"confidence\": \"low\" | \"medium\" | \"high\", \"reason\": one short sentence under 25 words, "
        "\"bucket\": if the rules define handling buckets, the one this lead falls in: \"self_serve\" | "
        "\"conversation\" | \"strategic\", else \"\", "
        "\"person\": {\"role\": \"their title/role as found\", \"location\": \"city/region/country they appear "
        "to be based in\", \"timezone\": \"IANA timezone or UTC offset for that location\"}, "
        "\"company_name\": the sender company's proper name if identified, else \"\", "
        "\"est\": {\"amount\": a ROUND estimated total deal value per year, ONLY when you can ground it in "
        "stated volumes, the rules' pricing, or clearly researched program scale — 0 when you cannot ground "
        "it (an ungrounded figure is worse than none), \"currency\": ISO code, \"basis\": one short line on "
        "how it was grounded}, "
        "\"ball_in_our_court\": true if their message asks US to do something next (send a proposal, quotation, "
        "pricing, samples or more info) or otherwise puts the next step on us, false if we are waiting on them}.")
    user = (
        f"Sender: {inq.get('name') or ''} <{email}>\n"
        f"Email domain: {domain or '(none)'} ({'free/personal email' if free else 'corporate domain'})\n"
        f"Company stated: {inq.get('company_name') or '(none)'}\n"
        f"Enquiry: {(inq.get('message') or '')[:1200]}")
    model = provider.resolve_model(skill.get("model"))
    try:
        if free:
            out = provider.think_json(system, user, model=model, max_tokens=240,
                                      purpose="qualify", company=co.get("slug"))
        else:                                          # corporate domain -> let it look the company + person up
            # 3,500 tokens, not 900: two web searches plus thinking spent the whole 900 before a word of the
            # answer was written, so dmg events' enquiry (16 Sep 2026) qualified as NOTHING and no opportunity
            # was created. A research call that still comes back empty falls to a plain judgement.
            out = provider.research_json(system, user, model=model, max_searches=4, max_tokens=3500)
            if not out:
                print("[qualify] research returned no JSON; judging without search", flush=True)
                out = provider.think_json(system, user, model=model, max_tokens=900,
                                          purpose="qualify", company=co.get("slug"))
    except Exception:                                  # noqa: BLE001 -- a failed suggestion must never block intake
        try:
            out = provider.think_json(system, user, model=model, max_tokens=900,
                                      purpose="qualify", company=co.get("slug"))
        except Exception:                              # noqa: BLE001
            return None
    if not isinstance(out, dict) or not out:
        print(f"[qualify] no verdict for {email}", flush=True)
        return None
    v = (out.get("verdict") or "needs_info").strip().lower()
    if v not in ("qualified", "not_qualified", "needs_info"):
        v = "needs_info"
    conf = (out.get("confidence") or "medium").strip().lower()
    bucket = (out.get("bucket") or "").strip().lower().replace("-", "_").replace(" ", "_")
    p = out.get("person") if isinstance(out.get("person"), dict) else {}
    person = {k: str(p.get(k) or "").strip()[:120] for k in ("role", "location", "timezone")}
    e = out.get("est") if isinstance(out.get("est"), dict) else {}
    try:
        est_amount = max(0.0, float(e.get("amount") or 0))
    except (TypeError, ValueError):
        est_amount = 0.0
    est = {"amount": est_amount, "currency": str(e.get("currency") or "USD").strip().upper()[:3],
           "basis": str(e.get("basis") or "").strip()[:200]}
    return {"verdict": v, "confidence": conf if conf in ("low", "medium", "high") else "medium",
            "reason": (out.get("reason") or "").strip()[:300],
            "bucket": bucket if bucket in ("self_serve", "conversation", "strategic") else "",
            "person": person, "company_name": str(out.get("company_name") or "").strip()[:120], "est": est,
            "ball_in_our_court": bool(out.get("ball_in_our_court")),
            "domain": domain, "free_email": free}


# ---------- the facts triage can check without a model (11 Sep 2026) ----------
# Form bots hit snap-rewards.com with "I would like more information. Please contact me by email" under
# fake names and 555 numbers. Each was judged alone, so an address binned five times was judged fresh
# the sixth (madamtaisia@mail.ru, 24 Aug to 6 Sep 2026: junk x5 under five names, genuine x2 under two
# more), and 13 of 15 Snap Rewards reply cards went to robots. Two facts settle it before the model runs:
# a fictional phone number, and an address this company has already filed as junk. Judgement stays on
# the lead-qualification rules; this is memory and arithmetic. The book is a plain setting
# (`enquiry_junk_senders:<slug>`), so a wrongly-binned address is un-binned by deleting its key.
_FICTIONAL_PHONE_RX = re.compile(r"(?<!\d)\(?\d{3}\)?[\s.-]?555[\s.-]?\d{4}(?!\d)")


def _junk_book(slug: str) -> dict:
    v = db.setting_get(f"enquiry_junk_senders:{slug}")
    return v if isinstance(v, dict) else {}


def remember_junk_sender(slug: str, inq: dict, reason: str = "") -> None:
    """Record that this company filed `inq['email']` as junk (called on every junk verdict, model or gate)."""
    em = (inq.get("email") or "").strip().lower()
    if not em or "@" not in em:
        return
    book = _junk_book(slug)
    ent = book.get(em) if isinstance(book.get(em), dict) else {"count": 0, "names": []}
    ent["count"] = int(ent.get("count") or 0) + 1
    ent["last"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    nm = (inq.get("name") or "").strip()[:60]
    names = [n for n in (ent.get("names") or []) if n]
    if nm and nm not in names:
        names.append(nm)
    ent["names"] = names[-8:]
    if reason:
        ent["reason"] = reason[:160]
    book[em] = ent
    if len(book) > 3000:   # keep the book bounded: drop the oldest entries
        keep = sorted(book.items(), key=lambda kv: (kv[1] or {}).get("last") or "")[-3000:]
        book = dict(keep)
    db.setting_set(f"enquiry_junk_senders:{slug}", book)


def enquiry_hard_junk(slug: str, inq: dict) -> str | None:
    """A reason string when the enquiry is junk on facts alone, else None. A free-mail address is junk after
    ONE prior junk verdict; a corporate address only after two, so a real company whose first note read badly
    is not locked out by a single call."""
    ph = (inq.get("phone") or "").strip()
    if ph and _FICTIONAL_PHONE_RX.search(ph):
        return f"fictional 555 phone number ({ph})"
    em = (inq.get("email") or "").strip().lower()
    ent = _junk_book(slug).get(em) if em else None
    if isinstance(ent, dict):
        n = int(ent.get("count") or 0)
        dom = em.split("@")[-1]
        if n >= (1 if dom in _FREE_EMAIL_DOMAINS else 2):
            names = ", ".join(ent.get("names") or []) or "no name"
            return f"address already filed as junk {n}x (as {names})"
    return None


def intake_enquiry(slug: str, inq: dict, draft: bool = True) -> dict:
    """Triage ONE website enquiry (parsed fields {name,email,phone,subject,message}) and route it: genuine ->
    CRM contact (+ optional drafted reply); spam/junk -> filed, NEVER CRM'd. Shared by the email FORM_INTAKE
    poller AND the /api/intake/enquiry webhook, so a direct-POST enquiry is classified identically to an emailed one."""
    co = store.get_company_by_slug(slug)
    if not co:
        return {"ok": False, "reason": "unknown company"}
    if not (inq.get("email") or "").strip():
        return {"ok": False, "reason": "no email"}
    hard = enquiry_hard_junk(slug, inq)              # facts first: no model call for a known robot
    verdict = {"genuine": False, "category": "spam", "reason": hard} if hard else triage_inquiry(inq, slug)
    if not verdict["genuine"]:                       # spam/junk -> filed for audit, NOT CRM'd, NOT drafted
        remember_junk_sender(slug, inq, verdict.get("reason") or "")
        flog = db.setting_get("enquiry_filtered") or []
        flog.append({"company": slug, "name": inq.get("name"), "email": inq.get("email"),
                     "category": verdict.get("category"), "reason": verdict.get("reason")})
        db.setting_set("enquiry_filtered", flog[-300:])
        return {"ok": True, "captured": False, "category": verdict.get("category"), "reason": verdict.get("reason")}
    try:
        crm.add_inquiry(inq, slug)                   # genuine -> verified CRM contact (dedup by email)
    except Exception:  # noqa: BLE001
        pass
    # ONE ENQUIRY, ONE CARD (16 Sep 2026): the website re-posted dmg events' form 11 seconds after the first
    # request (the research inside the request took 14s and the form timed out), and the second post made a
    # second card. The same sender with the same message inside an hour is that same enquiry.
    em = (inq.get("email") or "").strip().lower()
    norm = re.sub(r"\s+", " ", inq.get("message") or "").strip()[:400].lower()
    dup = db.one("select id from tasks where company_id=%s and kind='email_reply' and created_at > now()-interval "
                 "'1 hour' and lower(request->'inquiry'->>'email')=%s and lower(left(regexp_replace("
                 "coalesce(request->'inquiry'->>'message',''), '\\s+', ' ', 'g'), 400))=%s order by (status in ('new','drafting','awaiting_approval','awaiting_correction')) desc, id desc limit 1",
                 (co["id"], em, norm))
    if dup:
        return {"ok": True, "captured": True, "duplicate_of": dup["id"]}
    # AN EXISTING CLIENT USING THE WEBSITE FORM IS A CLIENT (audit step 2e). The form path had no client override and
    # no deal lookup: a client on a live deal was triaged and qualified as a brand-new lead, and their deal never heard
    # from them. Their deal hears it like any reply (events.they_wrote) and the card drafts on the deal's lane.
    _deals = crm.active_deals_for_email(em, slug)
    if not _deals:
        _dd = crm.open_deal_for_domain(em, slug)
        _deals = [_dd] if _dd else []
    if _deals:
        from . import events
        _msg = {"email": em, "name": inq.get("name") or "", "subject": inq.get("subject") or "Website enquiry",
                "body": inq.get("message") or ""}
        _deal = events.they_wrote(co, _msg, _deals)
        if draft and _deal:
            _lane = "email-handling" if _deal.get("stage") in _DELIVERY_STAGES else "sales-followup"
            skill = store.get_skill_by_key(co["id"], _lane) or store.get_skill_by_key(co["id"], "sales-first-response")
            if skill:
                store.create_card(co["id"], skill["id"], "email_reply",
                                  {"brief": _email_brief(inq, co) + f" CONTEXT: this is an existing client, on the deal "
                                   f"'{_deal.get('title')}' (stage {_deal.get('stage')}); answer as their partner on it.",
                                   "inquiry": inq, "triage": verdict, "deal_id": _deal["id"]},
                                  contact=em, deal_id=_deal["id"])
        return {"ok": True, "captured": True, "category": "client", "deal_id": (_deal or {}).get("id")}
    sug = None                                       # domain-led qualification suggestion (owner still decides)
    try:
        sug = qualify_suggest(co, inq)
        if sug:
            em = (inq.get("email") or "").strip().lower()
            db.setting_set(f"qual:{co['id']}:{em}", sug)
            db.setting_set(f"qual:email:{em}", {**sug, "company_id": co["id"]})
    except Exception:  # noqa: BLE001
        pass
    opp = None
    try:   # a qualified lead -> the pipeline entry (account + opportunity + estimate); never blocks intake, reversible
        opp = crm.auto_opportunity(inq.get("email"), slug, sug, inq)
        if opp:
            _notify_new_opportunity(co, opp, "auto-qualified from a new enquiry")
            _start_touch(co, opp["id"], inq.get("email") or "", inq,
                         [inq.get("phone") or "", inq.get("message") or ""], "Website enquiry", phone=inq.get("phone") or "")
    except Exception:  # noqa: BLE001
        pass
    strategic = bool(sug and sug.get("bucket") == "strategic")
    if draft:   # EVERY genuine enquiry gets a drafted reply for approval — strategic leads included (the
                # trained lead-qualification rule sets the senior register; nothing sends without the owner)
        skill = store.get_skill_by_key(co["id"], "sales-first-response")
        if skill:
            # the card carries the opportunity made for it (it used to be dropped) and joins the person's conveyor
            store.create_card(co["id"], skill["id"], "email_reply",
                              {"brief": _email_brief(inq, co), "inquiry": inq, "triage": verdict,
                               "qual_suggest": sug, **({"deal_id": opp["id"]} if opp else {})},
                              contact=em, deal_id=(opp or {}).get("id"))
        if strategic:   # heads-up so the owner watches this thread personally
            tg.send(f"[{co['name']}] STRATEGIC lead: {inq.get('name') or ''} <{inq.get('email')}> — "
                    f"{(sug or {}).get('reason') or 'enterprise potential'}. Reply drafted for your approval.")
    return {"ok": True, "captured": True, "category": verdict.get("category"),
            "qualification": (sug or {}).get("verdict")}


def _poll_one_form(slug: str, cfg: dict, days: int = 3) -> dict:
    co = store.get_company_by_slug(slug)
    skill = store.get_skill_by_key(co["id"], cfg.get("skill", "sales-first-response")) if co else None
    if not (co and skill):
        return {"reason": "company/skill missing"}
    key = f"form_processed:{slug}"
    seen_list = list(db.setting_get(key) or []); seen = set(seen_list)
    emails = gmail.list_recent(days=days, limit=30, rt_key=cfg["rt_key"], company=cfg.get("client"),
                               q=f'subject:"{cfg["subject"]}"', skip=seen)
    made = filtered = 0
    for e in emails:
        gid = e.get("gmail_id")
        if not gid or gid in seen:
            continue
        seen.add(gid)
        if re.match(r"(?i)^\s*(re|fwd|fw)\s*:", e.get("subject") or ""):   # a reply/forward, not a fresh enquiry
            continue
        inq = _parse_form_email(e)
        res = intake_enquiry(slug, inq, draft=cfg.get("draft", True))   # shared triage+capture core
        if not res.get("ok") or res.get("reason") == "no email":
            continue
        if res.get("captured"):
            made += 1
        else:
            filtered += 1
        if made >= 10:
            break
    db.setting_set(key, (seen_list + [g for g in seen if g not in set(seen_list)])[-1000:])
    if made:
        action = "drafting for your approval" if cfg.get("draft", True) else "added to the CRM"
        tg.send(f"{made} genuine {co['name']} contact-form enquir{'ies' if made > 1 else 'y'}"
                + (f" ({filtered} spam filtered)" if filtered else "") + f" — {action}.")
    return {"made": made, "filtered": filtered}


def poll_company_forms() -> dict:
    """Read every configured + connected company's contact-form emails; route genuine leads to a drafted
    reply in the Inbox, filter spam. Runs on the 60s loop alongside the catch-all classifier."""
    if not EMAIL_ENQUIRY_FALLBACK:                       # sites POST enquiries direct now; email poller off
        return {"reason": "direct-webhook"}
    out = {}
    for slug, cfg in FORM_INTAKE.items():
        if not db.setting_get(cfg["rt_key"]):
            continue
        try:
            out[slug] = _poll_one_form(slug, cfg)
        except Exception as ex:  # noqa: BLE001
            tg.send(f"(form intake hiccup [{slug}]: {ex})")
    return out


# ---------- website waitlist / registration intake (opt-in, NOT an enquiry) ----------
# Some brands' websites email a "New <brand> waitlist signup" notification on each signup. This reads
# those, parses the person, and captures them to the CRM as a waitlist subscriber (org-tagged, waitlist
# flag set, newsletter opt-in). NO spam triage and NO drafted reply — a signup is an explicit opt-in, not
# an enquiry. Add a brand by adding a line to WAITLIST_INTAKE.
WAITLIST_INTAKE = {
    "filmspoke": {"rt_key": "gmail_refresh_token:filmspoke", "client": "filmspoke",
                  "subject": "waitlist signup", "source": "FilmSpoke waitlist"},
}


_STALL_OPEN = "('new','drafting','queued','awaiting_approval','awaiting_correction','scheduled')"


def _rearm_stalled_chases() -> list:
    """AN AUTO DEAL NEVER SITS PAUSED WITH NOTHING PENDING (1 Oct 2026). Sheraa's SEF'27 deal (123) showed
    'arming...' for a week: Shahnawaz's 24 Sep reply paused the chase clock, our answer (card 909) went out unlinked
    because Sheraa has two open deals, so nothing re-armed it and the quotation would never have been chased.
    Every sales-stage deal on auto with no clock and no open card is settled here: when OUR email is the last word
    the clock re-arms at its normal gap; when THEIRS is and no reply card exists, the owner is told once."""
    done = []
    try:
        rows = db.query(
            "select p.id, p.title, p.contact_email, p.company, "
            "(select max(e->>'ts') from jsonb_array_elements(p.history) e where e->>'event' like 'email_out%%' "
            "or e->>'event'='not_pursued') lo, "
            "(select max(e->>'ts') from jsonb_array_elements(p.history) e where e->>'event'='email_in') li, "
            "(select max(e->>'ts') from jsonb_array_elements(p.history) e where e->>'event' in ('chase_stopped','chase_paused')) cs "
            "from crm_projects p where p.automation='auto' and p.next_followup is null "
            "and p.title not like 'Tender:%%' and not p.history @> '[{\"event\": \"tender\"}]'::jsonb "
            "and p.stage in " + stages.sql_list(stages.SALES) + " and not exists (select 1 from tasks t where t.status in "
            + _STALL_OPEN + " and (t.deal_id=p.id or (coalesce(p.contact_email,'') <> '' and "
            "lower(t.request->'inquiry'->>'email') = lower(p.contact_email))))")
        for r in rows:
            lo, li = r.get("lo"), r.get("li")
            if not lo and not li:
                continue                      # no email on record: nothing to chase from
            if r.get("cs") and r["cs"] >= max(lo or "", li or ""):
                continue                      # the owner stopped the chase and nothing has happened since
            if lo and (not li or lo >= li):
                if crm.resume_followups(int(r["id"])):
                    pipeline.log_deal(int(r["id"]), "note", "Automatic follow-up re-armed: our email was the last "
                                      "word and nothing was pending, so the chase clock restarted.")
                    done.append([r["id"], "rearmed"])
                continue
            ref = f"unanswered:{li}"
            if db.one("select 1 from crm_projects where id=%s and history @> %s::jsonb",
                      (int(r["id"]), json.dumps([{"ref": ref}]))):
                continue                      # already told once about this message
            pipeline.log_deal(int(r["id"]), "note", f"No reply pending to their email of {li[:10]}: the chase stays "
                              "paused until we answer.", ref=ref)
            notifications.notify(f"Unanswered: {r['title'][:70]}",
                                 f"Their email of {li[:10]} has no reply card and the automatic chase is paused "
                                 "until we answer it.", priority="high", category="approval",
                                 company_id=(store.get_company_by_slug(crm._slug_for_org(r.get("company"))) or {}).get("id"),
                                 target_type="deal", target_id=r["id"])
            done.append([r["id"], "unanswered"])
    except Exception as _e:  # noqa: BLE001
        print(f"[rearm] {type(_e).__name__}: {_e}", flush=True)
    return done


def run_opportunity_followups() -> dict:
    """SYSTEM-WIDE: walk every AUTO opportunity whose next follow-up is due. Each fires the cadence's action
    (chase/checkin) as a deal-linked drafted card for approval, then arms the next step; when the sequence is
    exhausted the opportunity is marked Lost. The cadence is per-company config (crm.get_cadence), not code."""
    _rearm_stalled_chases()
    due = db.query("select * from crm_projects where automation='auto' and next_followup is not null "
                   "and next_followup <= now() order by next_followup limit 50")
    fired = []
    for opp in due:
        try:
            r = crm.advance_followup(opp["id"])
            if not r:
                continue
            if r.get("action") == "quiet":     # WON work: sequence done, the project just goes quiet
                tg.send(f"'{opp['title']}': follow-up sequence finished. The project stays as it is — "
                        "no more automatic nudges until something changes.")
                continue
            if r.get("action") in ("lost", "dormant"):
                tg.send(f"Opportunity '{opp['title']}' moved to Dormant — full follow-up sequence (incl. "
                        "revivals) exhausted. It is never auto-Lost; wake it any time from the deal.")
                continue
            _spawn_followup_card(opp, r["action"])
            fired.append([opp["id"], r["action"]])
        except Exception as e:  # noqa: BLE001
            tg.send(f"(follow-up #{opp.get('id')} hiccup: {e})")
    return {"fired": fired}


def _deal_thread_msgs(co: dict, email: str, limit: int = 5) -> list:
    """The recent REAL messages with this contact, newest first, from the company's sales/send mailbox.
    Fail-soft: an unreadable mailbox returns []."""
    try:
        slug = co.get("slug")
        rt = next((k for k in (f"gmail_send_refresh_token:{slug}", f"gmail_refresh_token:{slug}")
                   if db.setting_get(k)), None)
        if not rt:
            return []
        return gmail.list_recent(days=180, limit=limit, rt_key=rt,
                                 q=f"(from:{email} OR to:{email}) newer_than:180d",
                                 company=_inbox_client_company(slug))
    except Exception:  # noqa: BLE001
        return []


def _msg_time(m: dict):
    from email.utils import parsedate_to_datetime
    try:
        dt = parsedate_to_datetime(m.get("date") or "")
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        return None


def _they_spoke_last(opp: dict, email: str, msgs: list) -> dict | None:
    """Their newest HUMAN message in the thread, when it is newer than anything we have sent them; else None.
    'What we sent' is the thread's own messages from anyone else PLUS the deal timeline's sends, because the
    mailbox the thread is read from may never see our replies (Sensa reads hello@, which is never copied)."""
    from . import autoreply as _ar
    e = (email or "").strip().lower()
    theirs = [m for m in msgs if (m.get("email") or "").strip().lower() == e and not _ar.is_auto(m) and _msg_time(m)]
    if not theirs:
        return None
    newest = max(theirs, key=_msg_time)
    ours = [_msg_time(m) for m in msgs if (m.get("email") or "").strip().lower() != e and _msg_time(m)]
    for h in (opp.get("history") or []):
        if h.get("event") in ("email_out", "email_out_manual") and not h.get("voided") and h.get("ts"):
            try:
                t = datetime.fromisoformat(str(h["ts"]).replace("Z", "+00:00"))
                ours.append(t if t.tzinfo else t.replace(tzinfo=timezone.utc))
            except ValueError:
                pass
    return newest if not ours or _msg_time(newest) > max(ours) else None


def _deal_thread_context(co: dict, email: str, limit: int = 5, msgs: list | None = None) -> str:
    """The recent REAL correspondence with this contact (newest first, trimmed), read from the company's
    sales/send mailbox — so a follow-up references what was actually said, never a generic chase. Fail-soft:
    an unreadable mailbox returns '' and the follow-up still goes out (just less informed)."""
    try:
        msgs = _deal_thread_msgs(co, email, limit) if msgs is None else msgs
        lines = []
        for m in msgs:
            body = re.sub(r"\s+", " ", (m.get("body") or m.get("snippet") or "")).strip()[:900]
            if body:
                lines.append(f"[{m.get('date') or ''} | from {m.get('email') or m.get('from') or ''} | "
                             f"{(m.get('subject') or '')[:80]}]\n{body}")
        return "\n---\n".join(lines[:limit])
    except Exception:  # noqa: BLE001
        return ""


class _SkipGate(Exception):
    """The closing gate already decided; the general chase gate does not run."""


def _working_days_since(ts: datetime, now: datetime) -> int:
    n, d = 0, ts.astimezone(_GST).date()
    end = now.astimezone(_GST).date()
    while d < end:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def _resolve_their_date(co: dict, phrase: str, base: str) -> datetime | None:
    """THEIR date, resolved from the date of THEIR message, never from today. A range resolves to its LAST day:
    "the week of 5-9 October" means they come back by Friday 9 October (Tikkie, deal 108)."""
    if not (phrase or "").strip():
        return None
    try:
        r = provider.think_json(
            f'A client wrote this in a message dated {base or "unknown"}. Resolve the phrase to ONE calendar date '
            'relative to THAT message date: a range or a week resolves to its LAST day (end of week / "the week of" = '
            'that Friday; next week = the Friday of the week after; end of month = its last day). Return '
            '{"iso": "YYYY-MM-DD"} or {"iso": null} if it cannot be resolved.', phrase, model=provider.MODEL_ROUTER,
            max_tokens=60, purpose="their-date", company=co.get("slug"))
        iso = (r or {}).get("iso") if isinstance(r, dict) else None
        return datetime.fromisoformat(iso).replace(tzinfo=_GST, hour=9) if iso else None
    except Exception:  # noqa: BLE001
        return None


def _closing_gate(co: dict, opp: dict, email: str, msgs: list, label: str) -> bool:
    """WHETHER A CLOSING CHASE GOES (12 Oct 2026). For a week the general chase gate held almost every quoted
    deal's chase ("our last email already covers it", "client is reviewing"), re-checking every two working days
    and holding again: 27 holds, two chase cards. On RAFED it wrote "waiting for their response is the reason
    for chase, not a reason to hold" and held anyway; on ValuStrat it called 3 Oct "not yet passed" on 9 Oct.
    A broad "should we send?" asks the model to weigh the rules; it does not. Now CODE decides:
      - we emailed them in the last 2 working days -> wait (from the deal timeline, not the model);
      - otherwise ONE narrow question about THEIR newest words: declined / on hold / accepted / gave a date /
        none. Declined, on hold or accepted -> no chase, the clock pauses, the owner is told once to move the
        stage. A date -> resolved from the date of THEIR message, the chase moves to the next working day after
        it (or goes now if it has passed). Anything else -> the chase goes.
    Returns True when the chase is held."""
    now = datetime.now(timezone.utc)
    did = int(opp["id"])
    hist = (db.one("select history from crm_projects where id=%s", (did,)) or {}).get("history") or []
    outs = []
    for e in hist:
        if str(e.get("event", "")).startswith("email_out"):
            try:
                outs.append(datetime.fromisoformat(str(e.get("ts")).replace("Z", "+00:00")))
            except ValueError:
                pass
    outs = [o if o.tzinfo else o.replace(tzinfo=timezone.utc) for o in outs]

    def _hold(why: str, until: datetime | None = None, pause: bool = False, notice: str = "") -> bool:
        db.execute("update crm_projects set followup_step=%s where id=%s", (opp.get("followup_step") or 0, did))
        if pause:
            crm.pause_followups(did)
            pipeline.log_deal(did, "chase_paused", f"Chasing paused: {why}.")   # a pause leaves a record that sticks
        else:
            nxt = until or crm._schedule_point({"working_days": True, "steps": [{"after_days": 2}]}, 0)
            db.execute("update crm_projects set next_followup=%s where id=%s and automation='auto'", (nxt, did))
        pipeline.log_deal(did, "note", f"No {label} drafted: {why}.")
        if notice:
            notifications.notify(f"{opp['title'][:60]}: {notice}", why, priority="high", category="lead",
                                 company_id=co.get("id"), target_type="deal", target_id=str(did),
                                 dedup_key=f"closing-gate:{did}:{notice}")
        return True

    # THE RECEIPT CHECK GOES THE NEXT WORKING DAY (owner, 13 Oct 2026: "did they even get it"): the closing rhythm's
    # step 0 follows the submission by one working day, every later step waits two since our last email
    _need = 1 if not (opp.get("followup_step") or 0) else 2
    if outs and _working_days_since(max(outs), now) < _need:
        return _hold(f"we emailed them on {max(outs).astimezone(_GST):%a %d %b}, under {_need} working day"
                     f"{'s' if _need > 1 else ''} ago")
    theirs = [m for m in (msgs or []) if (m.get("email") or "").lower() == (email or "").lower()]
    # ONLY A MESSAGE ABOUT THIS QUOTE COUNTS (MAH Gold, 13 Oct 2026: Mai's sign-off of the VIDEO was read as acceptance
    # of the SSD quotation, because her newest message was the newest message): the matcher must place it on this deal
    theirs = [m for m in theirs if _deal_for_thread(m, [opp])]
    if not theirs:
        return False
    last = theirs[0]
    said = re.sub(r"\s+", " ", last.get("body") or last.get("snippet") or "")[:1500]
    try:
        out = provider.think_json(
            "Read the client's newest message about a quotation or proposal we sent. Classify ONLY what THEY say: "
            "'declined' (they chose another supplier, cancelled, or said no), 'on_hold' (project paused or postponed "
            "with no date), 'accepted' (they approved, signed or confirmed going ahead), 'date' (they say WHEN they "
            "will come back or decide), or 'none' (anything else: reviewing, thanks, questions, silence). "
            'Return {"status": "declined|on_hold|accepted|date|none", "phrase": "<their exact words for the date, '
            'only when status is date>", "quote": "<their words, under 20 words>"}.',
            f"Message date: {last.get('date') or ''}\n\n{said}", model=provider.MODEL_ROUTER, max_tokens=200,
            purpose="closing-gate", company=co.get("slug"))
    except Exception as _e:  # noqa: BLE001 - on doubt the chase goes
        print(f"[closing-gate] {type(_e).__name__}: {_e}", flush=True)
        return False
    st = (out or {}).get("status") if isinstance(out, dict) else None
    q = ((out or {}).get("quote") or "").strip() if isinstance(out, dict) else ""
    if st == "declined":
        return _hold(f'they declined: "{q}"', pause=True, notice="they declined, move it to Lost?")
    if st == "on_hold":
        return _hold(f'they put it on hold: "{q}"', pause=True, notice="on hold, chasing paused")
    if st == "accepted":
        return _hold(f'they accepted: "{q}"', pause=True, notice="they accepted, move it to Booked?")
    if st == "date" and (out.get("phrase") or "").strip():
        when = _resolve_their_date(co, out["phrase"], last.get("date") or "")
        if when and when.date() >= now.astimezone(_GST).date():
            nxt = crm._schedule_point({"working_days": True, "steps": [{"after_days": 1}]}, 0, base=when)
            return _hold(f'they said they would come back by {when:%a %d %b} ("{out["phrase"]}"); the chase moves '
                         f'to {nxt.astimezone(_GST):%a %d %b}', until=nxt)
    return False


def _spawn_followup_card(opp: dict, action: str) -> None:
    """Create a deal-linked follow-up card. Drafts a chase via the company's first-response skill when there's a
    contact to chase; otherwise drops a nudge notification on the opportunity. Drafting quality is the skill's
    job; this code only fetches the shelves — deal notes, live reminders, the real thread — for the drafter."""
    co = store.get_company_by_slug(crm._slug_for_org(opp.get("company")))
    if not co:
        return
    contacts = opp.get("contacts") or []
    primary = next((c for c in contacts if c.get("primary")), contacts[0] if contacts else None)
    email = (primary or {}).get("email") or opp.get("contact_email")
    if not email and opp.get("account_id"):
        # Same doctrine as the quotation contact (quotation._contact_for): an explicit contact wins,
        # otherwise the deal's ACCOUNT fills in only when it has exactly ONE emailable contact.
        # Ambiguity stays blank rather than guessing which colleague to chase. Without this a deal
        # whose contact sits on the account but not on the deal (Codexa) silently never drafted.
        rows = db.query("select email from crm_master where account_id=%s and coalesce(email,'')<>''",
                        (opp["account_id"],))
        if len(rows) == 1:
            email = rows[0]["email"]
    if not email:
        # A DEAL WITH NO CONTACT STILL KNOWS WHO IT WROTE TO (owner, 24 Sep 2026: "I'd rather there just be drafts
        # to follow up than a notification"). Deal 125 (Asif Khan) was opened from Talk with no contact and no
        # account, yet its own cover email had gone to asifkhan2030800@gmail.com; every due chase became a
        # "Follow-up due" notice and nothing was drafted. The deal's own sent email is the evidence: that person
        # becomes its primary contact and the chase is drafted to them.
        email = _contact_from_deal_evidence(co, opp)
        if email:
            try:
                crm.add_deal_contact(int(opp["id"]), email, primary=True)
                pipeline.log_deal(int(opp["id"]), "note", f"Contact {email} attached from the deal's own correspondence "
                                                        "so the follow-up could be drafted.")
            except Exception:  # noqa: BLE001
                pass
    if email and db.one("select id from tasks where company_id=%s and kind='email_reply' and "
                        "status in ('new','drafting','awaiting_approval','awaiting_correction','sending') "
                        "and lower(request->'inquiry'->>'email')=lower(%s) limit 1", (co["id"], email)):
        # an email card for this contact is already in flight: never stack chases (audit F10). The step is NOT
        # consumed (audit 13 Oct: this early return used to burn a cadence step with nothing sent).
        db.execute("update crm_projects set followup_step=%s where id=%s", (opp.get("followup_step") or 0, opp["id"]))
        return
    # "something went to them in the last 3 days" (card 907) and every other may-we-contact check is gate.py now,
    # applied inside store.create_card below; a held chase restores its step there too.
    if action in ("final_notice", "final_payment") and email:
        _spawn_final_payment_card(co, opp, email, primary, action)
        return
    # a chase is a sales email after the first reply: it drafts on sales-followup (13 Oct 2026)
    skill = store.get_skill_by_key(co["id"], "sales-followup") or store.get_skill_by_key(co["id"], "sales-first-response")
    label = {"checkin": "check-in", "revive": "revival"}.get(action, "follow-up")
    if email and skill:
        stage = opp.get("stage")
        # WHICH situation this is, is plumbing (the deal's stage, read from the CRM). HOW each one is
        # written is judgement, and judgement lives on the sales-followup skill, exactly as the revival
        # branch below has always done. The tone of a payment chase and a won-work check-in used to be
        # written out here in code, where Rashad could not see or edit it (7 Sep 2026).
        if stage == "Final Payment":
            # MONEY, not readiness: the work is delivered and a balance is outstanding. Patience here
            # reads as not caring about being paid (card 394 drafted a 'where do things stand' note on a
            # 60k receivable).
            brief = (f"PAYMENT FOLLOW-UP on '{opp['title']}' — the work is DELIVERED and the final balance "
                     "is still outstanding. This is an accounts chase, not a check-in. The PAYMENT "
                     "FOLLOW-UP standing rules on the sales-followup skill govern the tone and the ask.")
        elif stage in crm.WON_STAGES:
            brief = (f"{label.title()} on the PROJECT '{opp['title']}' — this is WON work, not a pitch: we "
                     "are waiting on the client's readiness, not chasing a decision. The WON-WORK "
                     "CHECK-IN standing rules on the sales-followup skill govern the tone and shape.")
        elif (opp.get("cadence") or {}).get("name") == "closing":
            brief = (f"CLOSING CHASE on '{opp['title']}' — our quotation is with them and they have engaged with "
                     "it; we are moving them to a decision. The CLOSING CHASE standing rules on the sales-followup "
                     "skill govern the tone and the ask.")
        else:
            brief = (f"{label.title()} on the OPPORTUNITY '{opp['title']}' — not yet won. The OPPORTUNITY "
                     "CHASE standing rules on the sales-followup skill govern the tone and the goal.")
        if action == "revive":
            brief = (f"Long-gap REVIVAL of the dormant opportunity '{opp['title']}' — months since their "
                     "last reply. The REVIVAL standing rules on the sales-followup skill govern the tone "
                     "and shape; the correspondence below is what they originally asked about.")
        note = (opp.get("note") or "").strip()
        if note:
            brief += f"\nNOTES ON THE OPPORTUNITY (from the team — factor them in): {note[:800]}"
        try:
            rems = db.query("select title from reminders where target_type='deal' and target_id=%s "
                            "and status in ('pending','snoozed') order by due_at limit 3", (str(opp["id"]),))
            if rems:
                brief += "\nOPEN REMINDERS on this deal: " + "; ".join(r["title"] for r in rems)
        except Exception:  # noqa: BLE001
            pass
        # a revival hinges on WHY the deal faded, which often sits deep in the thread — serve more of it
        msgs = _deal_thread_msgs(co, email, limit=10 if action == "revive" else 5)
        # THEY SPOKE LAST: never chase an unanswered reply (14 Sep 2026). Yann Prudent answered our chase on
        # 11 Sep ("tested it, works really well, will keep you in mind") into rashad@tabscanner.com, a mailbox
        # Cortex then read for SENT mail only, so the reply never paused the cadence and a fourth chase was
        # drafted saying "they have not replied". The chase maker reads the very thread it quotes: when their
        # message is the newest, the ball is in our court, so no chase, the cadence pauses, the owner is told.
        last = _they_spoke_last(opp, email, msgs)
        if last:
            db.execute("update crm_projects set followup_step=%s where id=%s",
                       (opp.get("followup_step") or 0, opp["id"]))     # the chase that did not fire is not counted
            crm.pause_followups(opp["id"])
            try:
                pipeline.record_inbound(last, opp, co)
            except Exception:  # noqa: BLE001
                pass
            said = re.sub(r"\s+", " ", last.get("body") or last.get("snippet") or "").strip()[:220]
            who = (primary or {}).get("name") or email
            notifications.notify(
                f"{who} replied: no {label} sent",
                f"'{opp['title']}': their reply of {last.get('date') or 'recently'} is the newest message, so the "
                f"{label} was not drafted and the follow-ups are paused until we answer. They said: \"{said}\"",
                priority="high", category="lead", company_id=co.get("id"), target_type="deal",
                target_id=opp["id"], dedup_key=f"spoke-last:{opp['id']}:{gmail.mail_ref(last)}")
            return
        # IS A CHASE WARRANTED AT ALL? (owner, 28 Sep 2026: card 964 asked MAH Gold "how the final video is looking"
        # two weeks after Mai signed it off.) The clock decides WHEN, the thread decides WHETHER: Haiku reads the
        # newest messages and the deal's timeline; signed off, already answered, on hold or waiting on a date they
        # gave means no card. A sign-off on won work stops the cadence and tells the owner the next step.
        # the closing gate belongs to the STAGE's rhythm, not to a cadence a won deal may still carry
        _closing = stages.rhythm(stage) == "closing"
        if _closing:
            _hold = _closing_gate(co, opp, email, msgs, label)
            if _hold:
                return
        try:
            if _closing:
                raise _SkipGate()
            _recent = "\n---\n".join(
                f"[{x.get('date') or ''} | from {x.get('email') or x.get('from') or ''}] "
                + re.sub(r"\s+", " ", x.get("body") or x.get("snippet") or "")[:900] for x in (msgs or [])[:6])
            _tl = (pipeline.deal_context(int(opp["id"]), limit=12) or "")[:3000]
            _g = provider.think_json(
                f"Today is {datetime.now(_GST):%A %d %B %Y}. "
                f"A scheduled {label} is due on the deal '{opp['title']}' (stage {stage}). Read the newest messages and "
                "the deal record. Should we send it? No when: the client has SIGNED OFF or approved the final work; our "
                "last email already covers it; they put it on hold; they gave a date they will come back by THAT HAS NOT "
                "PASSED (a date that has passed with no word from them is the reason to send); they asked us for nothing "
                "and nothing is outstanding. When the reason is a date they gave, copy their words for it into "
                "their_date and the date of the message it is in into their_date_sent. "
                + ("This deal is CLOSING: our quotation or proposal is with them and we are waiting for their answer. "
                   "Waiting for their answer is the REASON for this chase, never a reason to hold it: 'our last email "
                   "already covers it', 'we are reviewing', 'we will get back to you', 'awaiting their response' and our "
                   "own 'we will wait to hear back' do NOT hold it. Hold ONLY for: a decision (yes or no), an on-hold, a "
                   "date they gave that has not passed, or an email from us to them in the last 2 working days. "
                   if stage == "Quote" or (opp.get("cadence") or {}).get("name") == "closing" else "")
                + 'Return {"send": true|false, "signed_off": true|false, "why": "<one line>", "their_date": "<their '
                'words or empty>", "their_date_sent": "<date of that message or empty>"}. When unsure, send.',
                f"NEWEST MESSAGES (newest first):\n{_recent or '(none)'}\n\n{_tl}",
                model=provider.MODEL_ROUTER, purpose="chase-gate", company=co.get("slug"))
            _when = None
            if isinstance(_g, dict) and _g.get("send") is False and (_g.get("their_date") or "").strip():
                # CODE checks the date the model read (Tikkie, deal 108: held on 8 Oct for "the week of 5-9 October",
                # then left to the next full gap, 22 Oct, instead of chasing on Monday 12th).
                _when = _resolve_their_date(co, _g["their_date"], _g.get("their_date_sent") or "")
                if _when and _when.date() < datetime.now(_GST).date():
                    _g["send"], _when = True, None       # their date has passed with no word: the chase goes
            if isinstance(_g, dict) and _g.get("send") is False:
                db.execute("update crm_projects set followup_step=%s where id=%s",
                           (opp.get("followup_step") or 0, opp["id"]))      # the chase that did not fire is not counted
                if _when and opp.get("automation") == "auto":
                    _nx = crm._schedule_point({"working_days": True, "steps": [{"after_days": 1}]}, 0, base=_when)
                    db.execute("update crm_projects set next_followup=%s where id=%s and automation='auto'",
                               (_nx, opp["id"]))
                    _g["why"] = (f"{_g.get('why') or 'they gave a date'}; they said {_when:%a %d %b}, so the chase "
                                 f"moves to {_nx.astimezone(_GST):%a %d %b}")
                elif stage == "Quote" and opp.get("automation") == "auto":
                    # A HELD CHASE IS RE-CHECKED IN 2 WORKING DAYS (owner, 6 Oct 2026): it used to wait for the next
                    # full gap (4 to 14 days), so one hold silenced a quoted deal for up to a fortnight.
                    _rt = crm._schedule_point({"working_days": True, "steps": [{"after_days": 2}]}, 0)
                    db.execute("update crm_projects set next_followup=%s where id=%s and automation='auto'",
                               (_rt, opp["id"]))
                pipeline.log_deal(int(opp["id"]), "note", f"No {label} drafted: {_g.get('why') or 'not warranted'}.")
                if _g.get("signed_off") and stage in crm.WON_STAGES:
                    crm.pause_followups(opp["id"])
                    pipeline.log_deal(int(opp["id"]), "chase_paused", f"Chasing paused: {_g.get('why') or 'signed off'}.")
                    notifications.notify(
                        f"{opp['title']}: signed off, check-ins stopped",
                        f"{_g.get('why') or 'The client signed off the work.'} Move the project to Final Payment if a balance "
                        "is outstanding, or to Completed.", priority="normal", category="lead", company_id=co.get("id"),
                        target_type="deal", target_id=str(opp["id"]), dedup_key=f"signed-off:{opp['id']}")
                return
        except _SkipGate:
            pass
        except Exception as _ge:  # noqa: BLE001 - on any doubt the chase is drafted as before
            print(f"[chase-gate] {type(_ge).__name__}: {_ge}", flush=True)
        thread = _deal_thread_context(co, email, msgs=msgs)
        if thread:
            brief += ("\nRECENT CORRESPONDENCE with them (newest first — reference it, stay consistent "
                      "with it, and never repeat a chase they already answered):\n" + thread[:5000])
        name = (primary or {}).get("name") or ""
        if not name:   # the CRM knows who they are even when the deal row doesn't — "Hi Brent", not "Hi there"
            c = db.one("select first_name, last_name from crm_master where lower(email)=lower(%s)", (email,))
            name = " ".join(x for x in ((c or {}).get("first_name"), (c or {}).get("last_name")) if x).strip()
        inq = {"name": name, "email": email, "message": ""}
        # the situation is SYSTEM knowledge, never 'their words' (contract: inquiry.message = client only)
        t = store.create_card(co["id"], skill["id"], "email_reply",
                              {"brief": brief, "inquiry": inq, "followup": action, "deal_id": opp["id"],
                               "followup_step": int(opp.get("followup_step") or 0),   # the step being fired (gate.py)
                               "system_note": f"Automated {label} on the opportunity '{opp['title']}'. "
                                              "They have not replied to our last message."},
                              contact=email, deal_id=opp["id"])
        if t:
            db.execute("update tasks set deal_id=%s where id=%s", (opp["id"], t["id"]))
        else:     # the contact gate held it: the step is not counted, the reason is on the deal (gate.note_hold)
            db.execute("update crm_projects set followup_step=%s where id=%s", (opp.get("followup_step") or 0, opp["id"]))
    else:
        # nobody to write to: say WHY, so the owner can fix the deal, instead of a bare "follow-up due"
        notifications.notify(f"No {label} drafted: '{opp['title']}' has no contact",
                             "Add the contact on this opportunity (Talk: 'add <name> <email> as the contact on deal "
                             f"{opp['id']}') and the chase is drafted on the next cycle.",
                             priority="high", category="reminder", company_id=co["id"], target_type="deal",
                             target_id=str(opp["id"]), dedup_key=f"no-contact:{opp['id']}")


def _final_payment_sender(co: dict) -> str:
    """Who writes the final-payment notice and reminders: profile `final_payment_sender`, else the first
    `admin_draft_senders` (Sensa: Ayresh), else "" (the deal's usual sender decides)."""
    data = profile.get(co["id"]) or {}
    s = str(data.get("final_payment_sender") or "").strip().lower()
    if not s:
        s = next((str(x).strip().lower() for x in (data.get("admin_draft_senders") or []) if str(x).strip()), "")
    return s


def _spawn_final_payment_card(co: dict, opp: dict, email: str, primary: dict | None, action: str) -> None:
    """FIRST DELIVERY -> FINAL PAYMENT (owner, 10 Dec 2026). The notice (step 0) and each 3-working-day reminder,
    drafted on finance-chasing from the finance sender, continuing the delivery thread. WHAT it says is the FIRST
    DELIVERY PAYMENT rule on that skill; code only says which one this is and hands over the facts."""
    skill = store.get_skill_by_key(co["id"], "finance-chasing")
    if not skill:
        return
    hist = opp.get("history") or []
    armed = next((h for h in reversed(hist) if h.get("event") == "final_payment_chase"), {})
    when = str(armed.get("ts") or "")[:10]
    step = int(opp.get("followup_step") or 0)
    if action == "final_notice":
        brief = (f"FIRST DELIVERY PAYMENT NOTICE on the project '{opp['title']}': we have just sent the client the "
                 f"first delivery (a WeTransfer link in our email{' of ' + when if when else ''}). Write the notice "
                 "the FIRST DELIVERY PAYMENT standing rules on this skill describe, on the same thread.")
    else:
        brief = (f"FINAL PAYMENT REMINDER {step} on the project '{opp['title']}': the first delivery went to the "
                 f"client{' on ' + when if when else ''} and the final payment has not been confirmed as received. "
                 "Write the short reminder the FIRST DELIVERY PAYMENT standing rules on this skill describe, on the "
                 "same thread.")
    note = (opp.get("note") or "").strip()
    if note:
        brief += f"\nNOTES ON THE PROJECT (from the team, factor them in): {note[:800]}"
    try:
        thread = _deal_thread_context(co, email, msgs=_deal_thread_msgs(co, email, limit=5))
        if thread:
            brief += ("\nRECENT CORRESPONDENCE with them (newest first; stay consistent with it, and never repeat "
                      "what they already answered):\n" + thread[:5000])
    except Exception:  # noqa: BLE001
        pass
    name = (primary or {}).get("name") or ""
    if not name:
        c = db.one("select first_name, last_name from crm_master where lower(email)=lower(%s)", (email,))
        name = " ".join(x for x in ((c or {}).get("first_name"), (c or {}).get("last_name")) if x).strip()
    req = {"brief": brief, "inquiry": {"name": name, "email": email, "message": ""}, "followup": action,
           "final_payment": True, "deal_id": opp["id"], "followup_step": step,
           "system_note": (f"Final-payment {'notice' if action == 'final_notice' else 'reminder'} on the project "
                           f"'{opp['title']}' after its first delivery. Tap Paid when the payment arrives.")}
    sender = _final_payment_sender(co)
    if sender:
        req["from_email"] = sender
        _rt = _rt_for_sender(co, sender)
        if _rt:
            req["mailbox_rt"] = _rt
    t = store.create_card(co["id"], skill["id"], "email_reply", req, contact=email, deal_id=opp["id"])
    if t:
        db.execute("update tasks set deal_id=%s where id=%s", (opp["id"], t["id"]))
    else:     # held by the contact gate: the step is not counted, the reason is on the deal
        db.execute("update crm_projects set followup_step=%s where id=%s", (step, opp["id"]))


def final_payment_received(deal_id: int, actor: str = "owner") -> dict:
    """THE PAID BUTTON (owner, 10 Dec 2026): the final payment arrived. Cortex cannot see a bank account, so a person
    says so: open final-payment cards on the deal are cancelled, and the project moves to Close & review, which turns
    its clock off and cancels the payment reminders (crm.set_project_stage). Nothing is sent."""
    p = db.one("select id, title, stage from crm_projects where id=%s", (int(deal_id),))
    if not p:
        return {"ok": False, "error": "project not found"}
    closed = []
    for t in db.query("select id from tasks where (deal_id=%s or request->>'deal_id'=%s) and "
                      "coalesce(request->>'final_payment','')='true' and status in "
                      "('queued','new','drafting','awaiting_approval','awaiting_correction')",
                      (int(deal_id), str(int(deal_id)))):
        store.update_task(t["id"], status="cancelled")
        closed.append(t["id"])
    if p.get("stage") in stages.DELIVERY:
        crm.set_project_stage(int(deal_id), "Close & review", actor=actor, reason="final payment received")
    db.execute("update crm_projects set automation=null, next_followup=null, updated_at=now() where id=%s and "
               "cadence->>'name'='final_payment'", (int(deal_id),))
    pipeline.log_deal(int(deal_id), "note", f"Final payment received (marked by {actor}). Final-payment reminders "
                      "stopped" + (f"; card(s) {', '.join('#' + str(i) for i in closed)} cancelled." if closed else "."))
    return {"ok": True, "closed": closed,
            "note": f"Marked paid. '{p['title']}' moved to Close & review; payment reminders stopped."}


def _rejudge_pending_replies(task: dict, env: dict, company: dict) -> None:
    """A SEND RE-JUDGES THE DRAFTS STILL WAITING FOR THAT PERSON (owner, 24 Sep 2026). Cards 904 and 898 sat in the
    Inbox repeating what a later-sent email had already said: each was drafted from an older trigger and nothing
    looked at it again once the newer email went. Every open reply card to the same recipient, made before this
    send, is checked against what just went out: fully covered -> cancelled with the reason on it; partly covered
    -> corrected to what is left; not covered -> untouched. Off-thread; fail-soft."""
    try:
        to = (env.get("to") or "").split(",")[0].strip().lower()
        if not to or task.get("kind") not in EMAIL_RENDER_KINDS:
            return
        sent = (task.get("draft") or "").strip()
        if not sent:
            return
        for t in db.query("select * from tasks where company_id=%s and kind in ('email_reply','email_draft') and id<>%s "
                          "and status in ('queued','new','drafting','awaiting_approval','awaiting_correction') and "
                          "lower(request->'inquiry'->>'email')=%s and created_at < now() order by id",
                          (task.get("company_id"), task.get("id"), to)):
            req = t.get("request") or {}
            trigger = (req.get("inquiry") or {}).get("message") or req.get("brief") or req.get("system_note") or ""
            out = provider.think_json(
                "We have just SENT an email to a person. A DRAFT reply to the same person, made earlier from an older "
                "message or reminder, is still waiting. Decide whether the email we sent already covers what that draft "
                "was for. Return {\"covered\": \"full\" | \"part\" | \"none\", \"remaining\": \"<only for part: what "
                "the draft should still say, one or two lines>\", \"why\": \"<one line>\"}. A draft that only RESTATES what the "
                "sent email already said (we are ready, we are available, take your time, we will start when you "
                "confirm) is 'full': a second email saying it again is a nag. Be strict about 'full' otherwise: "
                "the same confirmation, answer or document already given; anything genuinely new in the draft's "
                "trigger that the sent email does not address is 'part' or 'none'.",
                f"WHAT THE DRAFT WAS FOR (their message or the reminder):\n{str(trigger)[:2500]}\n\nTHE DRAFT:\n"
                f"{(t.get('draft') or '')[:2500]}\n\nEMAIL JUST SENT:\n{sent[:3000]}",
                model=provider.MODEL_ROUTER, purpose="rejudge-pending", company=company.get("slug"))
            if not isinstance(out, dict):
                continue
            cov = str(out.get("covered") or "none").lower()
            if cov == "full":
                db.execute("update tasks set status='cancelled', updated_at=now(), request = request || %s::jsonb where id=%s "
                           "and status in ('queued','new','drafting','awaiting_approval','awaiting_correction')",
                           (json.dumps({"cancelled_reason": f"superseded by card {task.get('id')} sent "
                                        f"{datetime.now(_GST):%d %b %H:%M}: {out.get('why') or ''}"}), t["id"]))
                store.log_decision(t["id"], t.get("skill_id"), "cortex", "superseded",
                                   note=f"covered by card {task.get('id')}: {out.get('why') or ''}")
                if t.get("deal_id"):
                    pipeline.log_deal(int(t["deal_id"]), "note", f"Draft {t['id']} cancelled: covered by the email sent "
                                                                 f"on card {task.get('id')}.")
            elif cov == "part" and (out.get("remaining") or "").strip() and t.get("status") in ("awaiting_approval", "awaiting_correction"):
                apply_correction(t, f"We have since sent them an email (card {task.get('id')}) that already covers most of "
                                    f"this. Rewrite so it only says what is still needed: {out['remaining']}. Short.")
    except Exception as _e:  # noqa: BLE001
        print(f"[rejudge] {type(_e).__name__}: {_e}", flush=True)


def _contact_from_deal_evidence(co: dict, opp: dict) -> str:
    """The external person this deal's OWN emails went to or came from: the newest email card on the deal, then
    the timeline's email_out / email_in lines. Our own addresses never count. Empty when there is no evidence."""
    from .identity import OWN_COMPANY_DOMAINS
    try:
        for t in db.query("select request from tasks where deal_id=%s and kind in ('email_reply','email_draft') and "
                          "status in ('done','sent','awaiting_approval') order by id desc limit 5", (int(opp["id"]),)):
            em = (((t.get("request") or {}).get("inquiry") or {}).get("email") or "").strip().lower()
            if em and "@" in em and em.split("@")[-1] not in OWN_COMPANY_DOMAINS:
                return em
        for ev in reversed(opp.get("history") or []):
            if str(ev.get("event") or "").startswith("email_"):
                m = re.search(r"(?:to|from)\s+([\w.+-]+@[\w.-]+\.[A-Za-z]{2,})", str(ev.get("text") or ""))
                if m and m.group(1).lower().split("@")[-1] not in OWN_COMPANY_DOMAINS:
                    return m.group(1).lower()
        # the deal is NAMED after its person ("Asif Khan - product video"): the one CRM contact of that name, or the
        # one email card to a person of that name in this company (card 678 carried no deal id)
        title = str(opp.get("title") or "")
        rows = db.query("select email from crm_master where coalesce(email,'')<>'' and organisation ilike %s and "
                        "length(trim(coalesce(first_name,'')||' '||coalesce(last_name,''))) > 4 and "
                        "position(lower(trim(coalesce(first_name,'')||' '||coalesce(last_name,''))) in lower(%s)) > 0",
                        (f"%{co.get('name') or ''}%", title))
        if len(rows) == 1:
            return rows[0]["email"].strip().lower()
        rows = db.query("select distinct lower(request->'inquiry'->>'email') e from tasks where company_id=%s and "
                        "kind in ('email_reply','email_draft') and coalesce(request->'inquiry'->>'name','')<>'' and "
                        "position(lower(request->'inquiry'->>'name') in lower(%s)) > 0", (co["id"], title))
        if len(rows) == 1 and rows[0]["e"] and rows[0]["e"].split("@")[-1] not in OWN_COMPANY_DOMAINS:
            return rows[0]["e"]
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _parse_waitlist_email(e: dict) -> dict:
    """Pull the signup out of a 'Name:/Email:/Company:' waitlist notification email."""
    body = e.get("body") or e.get("snippet") or ""
    return {"gmail_id": e.get("gmail_id"), "name": _form_field(body, "Name"),
            "email": _form_field(body, "Email"), "company": _form_field(body, "Company")}


def _poll_one_waitlist(slug: str, cfg: dict, days: int = 30) -> dict:
    co = store.get_company_by_slug(slug)
    if not co:
        return {"reason": "company missing"}
    key = f"waitlist_processed:{slug}"
    seen_list = list(db.setting_get(key) or []); seen = set(seen_list)
    emails = gmail.list_recent(days=days, limit=30, rt_key=cfg["rt_key"], company=cfg.get("client"),
                               q=f'subject:"{cfg["subject"]}"', skip=seen)
    cid_row = db.one("select id from companies where slug=%s", (slug,))
    made = 0
    for e in emails:
        gid = e.get("gmail_id")
        if not gid or gid in seen:
            continue
        seen.add(gid)
        reg = _parse_waitlist_email(e)
        if not reg.get("email"):                 # couldn't parse a signup email -> skip
            continue
        try:
            res, _ = crm.add_registration(reg, slug, source=cfg.get("source", f"{co['name']} waitlist"),
                                          waitlist=True)
        except Exception:  # noqa: BLE001
            continue
        if res not in ("added", "matched"):
            continue
        made += 1
        try:    # grouped FYI card in the Inbox (one rolling card per company until dismissed)
            from . import notifications
            notifications.notify(
                "New waitlist signup", f"{reg.get('name') or reg['email']} → {co['name']} waitlist",
                priority="fyi", category="lead", dedup_key=f"waitlist:{slug}",
                company_id=(cid_row["id"] if cid_row else None),
                target_type="contact", target_id=reg["email"],
                item={"name": reg.get("name") or reg["email"], "email": reg["email"], "cat": "waitlist"})
        except Exception:  # noqa: BLE001
            pass
    db.setting_set(key, (seen_list + [g for g in seen if g not in set(seen_list)])[-1000:])
    if made:
        tg.send(f"{made} new {co['name']} waitlist signup{'s' if made > 1 else ''} — added to the CRM.")
    return {"made": made}


def poll_waitlists() -> dict:
    """Read every configured + connected brand's waitlist-signup emails; capture each as a CRM waitlist
    subscriber. Runs on the 60s loop alongside the classifier and contact-form intake."""
    out = {}
    for slug, cfg in WAITLIST_INTAKE.items():
        if not db.setting_get(cfg["rt_key"]):
            continue
        try:
            out[slug] = _poll_one_waitlist(slug, cfg)
        except Exception as ex:  # noqa: BLE001
            tg.send(f"(waitlist intake hiccup [{slug}]: {ex})")
    return out


# ---------- inbox classifier (the sales-triage universal skill, on Haiku) ----------

INBOX_CATEGORIES = ["client", "lead", "partner", "support", "freelancer", "vendor", "recruitment",
                    "finance", "marketing", "spam", "personal", "automated"]
# these become CRM contacts. "client" = an existing is_client contact, set deterministically from the CRM
# (see classify_email) rather than guessed — it overrides the content-based category.
_INBOX_CRM = {"client", "lead", "partner", "support", "freelancer", "vendor", "recruitment", "finance"}
# every inbound contact we add is newsletter-eligible (Rashad 2026-06-18: they contacted us, it's a general
# newsletter, and unsubscribe + complaint->opt-out keep it self-correcting). Own knob in case we re-scope.
_INBOX_NEWSLETTER = set(_INBOX_CRM)
# each company's main catch-all inbox -> used to derive its OWN domain (never CRM our own / internal senders)
INBOXES = {"tabscanner": "api@tabscanner.com", "sensa": "hello@sensa.digital",
           "snaprewards": "loyalty@snap-rewards.com", "filmspoke": "create@filmspoke.ai",
           "skyvision": "fly@skyvision.film"}


# our own company domains (a sender on any of these is US, never a customer) — kept in sync with the scrape rules
from .identity import OWN_COMPANY_DOMAINS   # single definition (identity.py) — meetnotes shares it
_PLACEHOLDER_RE = re.compile(r"^linked\d+@")


def _internal_index() -> dict:
    """One definition of 'this is us': identity.internal_index (kept here as the name every caller uses)."""
    from . import identity
    return identity.internal_index()


def _is_internal(addr: str, own_domain: str = "", index: dict | None = None) -> bool:
    from . import identity
    return identity.is_internal(addr, own_domain, index if index is not None else {"domains": set(), "emails": set()})


_UNSUB_RE = re.compile(r"\b(unsubscribe|unsuscribe|opt[- ]?out|remove me|take me off|stop (sending|emailing)|"
                       r"no more (emails|newsletters)|delete my (email|address))\b", re.I)


def _is_unsubscribe_request(e: dict) -> bool:
    """A short inbound message whose point is to be taken off the list. Short on purpose: a long email that
    merely mentions unsubscribing is a conversation, and goes to the classifier like any other."""
    subj = (e.get("subject") or "")
    body = (e.get("body") or e.get("snippet") or "")
    text = (subj + "\n" + body).strip()
    if not text or len(body) > 600:
        return False
    return bool(_UNSUB_RE.search(text))


def _apply_unsubscribe(e: dict, company_slug: str) -> int:
    """Opt the sender out of newsletters on every CRM row with that address (the flag is one column across
    organisations), with a history line. Returns rows touched."""
    addr = (e.get("email") or "").strip().lower()
    if not addr or "@" not in addr:
        return 0
    ev = Json([{"event": "newsletter_opt_out", "text": f"Replied asking to unsubscribe ({company_slug} inbox, "
                                                       f"{datetime.now(_GST).strftime('%Y-%m-%d')})"}])
    rows = db.query("update crm_master set newsletter_opt_out=true, newsletter_subscriber='False', "
                    "history=(case when jsonb_typeof(history)='array' then history else '[]'::jsonb end) || %s::jsonb, "
                    "updated_at=now() where lower(email)=%s returning id", (ev, addr))
    store.log_decision(None, None, "system", "newsletter_opt_out", note=addr, snapshot={"rows": len(rows)}) if rows else None
    tg.send(f"[{company_slug}] {addr} asked to unsubscribe by email -> opted out ({len(rows)} CRM row(s)).")
    return len(rows)


def classify_email(company: dict, email: dict, channel_note: str = "") -> dict:
    """Classify ONE inbound email via the `sales-triage` universal skill, on Haiku. Reads the skill's rules
    + the company context, so the intelligence lives in the skill. Returns {category, to_crm, reason}."""
    skill = store.get_skill_by_key(company["id"], "sales-triage")
    system = "\n\n".join(filter(None, [
        "You are Cortex's inbox classifier for this company's main catch-all inbox.",
        worker._company_context(company),
        worker._rules_block(skill) if skill else "",
        ("Classify the email into EXACTLY ONE category from: " + ", ".join(INBOX_CATEGORIES) + ". "
         "Guidance: freelancer = a contractor/agency offering THEIR services to us; recruitment = a person "
         "seeking a JOB with us (a CV, 'are you hiring?', wants to join the team); finance = invoices, "
         "payments, statements, billing or account matters (in either direction). "
         'Return JSON {"category":"<one>","to_crm":boolean,"reason":"<short phrase>",'
         '"summary":"<1-2 sentences for the CRM note: who the sender is and what they want>",'
         '"market":"<a short industry/market label, e.g. video production, e-commerce, real estate, '
         'music/audio, hospitality; empty string if genuinely unclear>"}. to_crm is true for '
         "lead/partner/support/freelancer/vendor/recruitment, false for marketing/spam/personal/automated."),
        channel_note,          # a FACT about the channel the message came through (WhatsApp), never a judgement
    ]))
    user = (f"From: {email.get('name')} <{email.get('email')}>\nSubject: {email.get('subject')}\n\n"
            + (email.get("body") or email.get("snippet") or "").strip()[:2500])
    try:
        out = provider.think_json(system, user, model=provider.MODEL_ROUTER,
                                  purpose="inbox-classify", company=company.get("slug"), cache=True)
    except Exception:  # noqa: BLE001
        return {"category": "unclear", "to_crm": False, "reason": "classify error"}
    cat = (out.get("category") or "unclear").strip().lower()
    if cat not in INBOX_CATEGORIES:
        cat = "unclear"
    return {"category": cat, "to_crm": cat in _INBOX_CRM, "reason": (out.get("reason") or "").strip(),
            "summary": (out.get("summary") or "").strip(), "market": (out.get("market") or "").strip()}


_DELIVERY_STAGES = set(stages.DELIVERY)   # stages.py: Booked, Production, Delivered, Final Payment, Recurring


_CAL_SUBJECT = re.compile(r"^\s*(invitation|updated invitation|accepted|declined|tentatively accepted|"
                          r"invitation from google calendar|canceled event|cancelled event|new event)\b", re.I)


def _no_reply_mail(e: dict) -> bool:
    """A calendar invitation/response or a machine-sent message: nothing in it is waiting for our reply."""
    if (e or {}).get("auto_marker"):
        return True
    if _CAL_SUBJECT.search((e or {}).get("subject") or ""):
        return True
    return any((a.get("mime") or "").lower() == "text/calendar" or (a.get("filename") or "").lower().endswith(".ics")
               for a in ((e or {}).get("attachments") or []))


def manual_people(co: dict) -> set[str]:
    """People who deal with their own email by hand (owner, 14 Oct 2026: "anything Ayresh is dealing with, let her
    deal with it manually"). Profile key `manual_people` = [emails]; editable, no deploy."""
    try:
        return {str(a).strip().lower() for a in (profile.get(co["id"]) or {}).get("manual_people") or [] if a}
    except Exception:  # noqa: BLE001
        return set()


def handled_manually(co: dict, e: dict, rt_key: str | None = None, client: str | None = None) -> str:
    """The manual person an inbound email belongs to, or "". It is theirs when they are on its To line, when they
    were the last of us to write on its thread, or when they own the deal. Header and thread facts, no model.
    WHY: mail Ayresh handles kept coming back as Gino's draft (card 1233, the D-Marin permit thread: the reply took
    the last sender to that CONTACT, Gino, not the person on that thread)."""
    manual = manual_people(co)
    if not manual or not e:
        return ""
    to = {a.lower() for a in re.findall(r"[\w.+-]+@[\w.-]+\.\w+", e.get("to") or "")}
    hit = next((a for a in to if a in manual), "")
    if hit:
        return hit
    tid = e.get("thread_id")
    if tid and rt_key:
        try:
            for mid, frm in reversed(gmail.thread_from_lines(rt_key, tid, client)):
                if mid == e.get("gmail_id"):
                    continue
                a = _bare_email(frm)
                if a and _is_internal(a, "", _internal_index()):
                    if a in manual:
                        return a
                    break                     # the last of us on this thread is someone else
        except Exception as x:  # noqa: BLE001
            print(f"[manual] thread read failed: {type(x).__name__}: {x}", flush=True)
    try:
        for d in crm.active_deals_for_email(e.get("email") or "", co.get("slug")) or []:
            own = str((db.one("select owner from crm_projects where id=%s", (d["id"],)) or {}).get("owner") or "").lower()
            if own in manual:
                return own
    except Exception:  # noqa: BLE001
        pass
    return ""


def _manual_hold(co: dict, e: dict, person: str, deals: list | None = None) -> None:
    """Their email reaches the deal (clock paused, scheduled emails held, logged) but no card is drafted."""
    from . import events
    try:
        deals = deals if deals is not None else crm.active_deals_for_email(e.get("email") or "", co.get("slug"))
        if deals:
            events.they_wrote(co, e, deals)
            d = deals[0] if len(deals) == 1 else (_deal_for_thread(e, deals) or deals[0])
            pipeline.log_deal(int(d["id"]), "note", f"{(e.get('subject') or '(no subject)')[:80]} from {e.get('email')}: "
                              f"handled by {person.split('@')[0].title()} by hand, no draft.")
    except Exception as x:  # noqa: BLE001
        print(f"[manual] {type(x).__name__}: {x}", flush=True)


def _addressed_person(co: dict, e: dict, mailbox: str | None) -> dict | None:
    """The one person on OUR team an email is addressed TO, when the mailbox it was read from is only
    cc'd. Returns that sender ({email, rt_key}), or None when the swept mailbox IS on the To line, or
    when none or several of our people are. Pure header logic, no judgement."""
    to = {a.lower() for a in re.findall(r"[\w.+-]+@[\w.-]+\.\w+", (e or {}).get("to") or "")}
    if not to or (mailbox or "").strip().lower() in to:
        return None
    ours = {v["email"].lower(): v for v in _company_senders(co["id"]).values()}
    named = {ours[a]["email"].lower(): ours[a] for a in to if a in ours}
    return next(iter(named.values())) if len(named) == 1 else None


def _draft_senders(company_id) -> set[str]:
    """WHO CORTEX MAY WRITE AS (owner, 5 Nov 2026, card 1641: "it's either from myself or it's from Gino ... Ayresh is
    not really included"). Profile `draft_senders`; empty means every send identity, as before. Someone who emails by
    hand (Ayresh) is still a colleague on the thread and on the cc, just never the voice of a Cortex draft."""
    try:
        return {str(x).strip().lower() for x in ((profile.get(int(company_id)) or {}).get("draft_senders") or [])
                if str(x).strip()}
    except Exception:  # noqa: BLE001
        return set()


def _admin_card(task: dict | None) -> bool:
    """An ADMIN card: a finance lane (invoices, payments, chasing, bookkeeping) or mail triaged as finance."""
    if not task:
        return False
    try:
        sk = (store.get_skill(task.get("skill_id")) or {}).get("skill_key") or ""
    except Exception:  # noqa: BLE001
        sk = ""
    return sk.startswith("finance-") or ((task.get("request") or {}).get("category") == "finance")


def _may_draft_as(company_id, email: str, task: dict | None = None) -> bool:
    """Profile `draft_senders` write sales and client mail; `admin_draft_senders` (Sensa: Ayresh) may also write admin
    cards (owner, 5 Nov 2026: "if it's an admin type task, it's fine that it's drafted from her")."""
    allowed = _draft_senders(company_id)
    e = (email or "").strip().lower()
    if not allowed or e in allowed:
        return True
    try:
        admin = {str(x).strip().lower() for x in ((profile.get(int(company_id)) or {}).get("admin_draft_senders") or [])}
    except Exception:  # noqa: BLE001
        admin = set()
    return e in admin and _admin_card(task)


def _deal_sender(company_id, deal_id, task: dict | None = None) -> str:
    """WHO SENDS FOR THIS DEAL: the person who owns the relationship, not whoever last happened to
    email this contact.

    The deal's explicit `owner` wins when it is one of the company's send identities. Otherwise it is
    DERIVED, deterministically, from the deal's own SENT cards: the address that has actually sent on
    this deal most often, with the most recent breaking a tie. Returns "" when the deal has no history
    to learn from, leaving the existing thread-sticky and profile fallbacks in charge."""
    if not deal_id or not company_id:
        return ""
    try:
        senders = {v["email"].lower() for v in _company_senders(company_id).values()}
        if _draft_senders(company_id):
            senders = {e for e in senders if _may_draft_as(company_id, e, task)}
        if not senders:
            return ""
        row = db.one("select owner from crm_projects where id=%s", (int(deal_id),))
        own = str((row or {}).get("owner") or "").strip().lower()
        if own in senders:
            return own
        from . import cast        # WHO LEADS FOR US (cast.py, 17 Oct 2026): before any count of who sent most
        _ol = cast.our_lead(deal_id)
        if _ol and _ol in senders:
            return _ol
        counts: dict[str, list] = {}
        for r in db.query("select request->>'from_email' f from tasks where deal_id=%s and status='done' "
                          "and coalesce(request->>'from_email','') <> '' order by id desc limit 25",
                          (int(deal_id),)):
            e = (r.get("f") or "").strip().lower()
            if e in senders:
                counts.setdefault(e, [0, len(counts)])   # index 0 = the most recent sender seen
                counts[e][0] += 1
        if not counts:
            return ""
        return max(counts.items(), key=lambda kv: (kv[1][0], -kv[1][1]))[0]
    except Exception:  # noqa: BLE001 — a sender hint must never block a draft
        return ""


def _rt_for_sender(co: dict, email: str) -> str | None:
    """The mailbox token that can genuinely send AS this address: a team member's own mailbox, else the
    company send mailbox when the address is its send-as identity. None = let the send path resolve."""
    email = (email or "").lower()
    for v in _company_senders(co["id"]).values():
        if v["email"] == email:
            return v["rt_key"]
    slug = co.get("slug") or ""
    sa = db.setting_get(f"gmail_send_account:{slug}")
    if sa and str(sa).strip('" ').lower() == email and db.setting_get(f"gmail_send_refresh_token:{slug}"):
        return f"gmail_send_refresh_token:{slug}"
    if email and email == (INBOXES.get(slug) or "").lower() and (profile.get(co["id"]) or {}).get("inbox_sends"):
        for ent in inbox_registry():   # the inbox's own connected token (it reads AND sends for this company)
            if (ent.get("address") or "").lower() == email and db.setting_get(ent.get("rt_key") or ""):
                return ent["rt_key"]
    return None


def _belongs_to_other_company(e: dict, slug: str) -> bool:
    """True when this email is ADDRESSED to another of our companies and not to this one — the team's
    mailboxes alias across domains (rashad@skyvision.film delivers into the same account as
    rashad@sensa.digital), so every company's sweep sees every domain's mail. The recipients decide
    which company owns the conversation; without this, one client reply spawns a card per company
    (Dawn Christine: 4 duplicate cards across Sensa + SkyVision, 2026-08-26)."""
    rcpt = f"{e.get('to') or ''} {e.get('cc') or ''}".lower()
    if not rcpt.strip():
        return False                       # bcc/undisclosed recipients: can't tell, let it through
    own = (INBOXES.get(slug, "") or "").split("@")[-1]
    if own and ("@" + own) in rcpt:
        return False                       # addressed to us (possibly among others): ours to handle
    return any(("@" + a.split("@")[-1]) in rcpt for s, a in INBOXES.items() if s != slug)

# attachment types the drafter reads NATIVELY (image blocks + PDF document blocks); office documents
# (docx/xlsx/xls/pptx/csv/txt) are text-extracted by doctext at draft time instead
_READABLE_ATT_MIMES = {"image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif", "application/pdf"}


_SIGNATURE_IMAGE_BYTES = 120_000   # a logo or social icon in a signature; a real screenshot is bigger


def _documents_first(atts: list) -> list:
    """Documents before images, signature graphics dropped. Maricris's brief was the SEVENTH attachment
    behind six signature PNGs, so the 4-file cap held only logos and the PDF was never read or filed
    (17 Sep 2026)."""
    def _is_img(a):
        return (a.get("mime") or "").lower().startswith("image/")
    docs = [a for a in atts if not _is_img(a)]
    imgs = [a for a in atts if _is_img(a) and int(a.get("size") or 0) > _SIGNATURE_IMAGE_BYTES]
    return docs + imgs


def _inbound_att_refs(e: dict, rt_key: str | None, client: str | None) -> list[dict]:
    """LIGHT references to the readable attachments on an inbound email (no bytes in the DB — they are
    fetched fresh from Gmail at draft time by _request_for_draft). Caps: 4 files, 8MB each."""
    refs = []
    for a in _documents_first(e.get("attachments") or []):
        mime, fn = (a.get("mime") or "").lower(), a.get("filename") or ""
        readable = mime in _READABLE_ATT_MIMES or doctext.kind_for(mime, fn)
        if readable and 0 < int(a.get("size") or 0) <= 8_000_000:
            refs.append({"gmail_id": e.get("gmail_id"), "att_id": a["att_id"], "mime": a["mime"],
                         "filename": fn, "rt_key": rt_key, "client": client})
        if len(refs) >= 4:
            break
    return refs


# ---------- documents ON a deal (15 Sep 2026) ----------
# Sheraa's SEF'27 brief arrived as a PDF on a bcc'd invitation. The tender path read 1,500 characters of the
# email and never opened the file; the reply path reads attachments while drafting and then forgets them. So
# a client's documents are FILED on the deal (library row with deal_id + extracted text, the client's Drive
# folder, an event on the timeline) on every route, and Talk, the proposal writer and the quotation prep read
# them back from there.

def _deal_client_name(deal_id: int) -> str:
    d = db.one("select title, account_id from crm_projects where id=%s", (int(deal_id),)) or {}
    if d.get("account_id"):
        a = db.one("select name from crm_accounts where id=%s", (d["account_id"],)) or {}
        if a.get("name"):
            return a["name"]
    title = d.get("title") or ""
    if re.match(r"^\s*tender\s*:", title, re.I):
        return ""
    return re.split(r"\s*(?::|\s-\s)", title)[0].strip()


def _file_deal_document(co: dict, deal_id: int, filename: str, mime: str, data: bytes, *,
                        kind: str = "client-document", source: str = "", ref: str | None = None) -> dict | None:
    """File one document on a deal: library (with its text), the client's Drive folder (once, best effort),
    the deal timeline (once per ref). Idempotent on the bytes."""
    if not deal_id or not data:
        return None
    text = documents.extract_text(mime, filename, data)
    doc = documents.save(co["id"], co.get("slug") or "", filename, mime or "application/octet-stream", data,
                         kind=kind, uploaded_by=(source or "cortex")[:120], push=False,
                         deal_id=int(deal_id), text=text or None)
    if text and not doc.get("text"):
        db.execute("update company_documents set text=%s where id=%s", (documents.clean_text(text), doc["id"]))
    if not doc.get("drive_id"):
        try:
            from . import drive as _drive
            parent = ((profile.get(co["id"]) or {}).get("clients_drive_folder") or "").strip()
            client = _deal_client_name(int(deal_id))
            if parent and client:
                tok = _drive.access_token()
                f = _drive.ensure_client_folder(client, parent, token=tok)
                if f.get("id"):
                    fid = _drive.upload_to_folder(f["id"], doc["filename"], doc["mime"], data, token=tok)
                    db.execute("update company_documents set drive_id=%s, client=%s where id=%s",
                               (fid, f["name"], doc["id"]))
                    doc = {**doc, "drive_id": fid, "client": f["name"]}
        except Exception as _de:  # noqa: BLE001 — the library copy and the timeline entry still stand
            print(f"[deal-doc] drive: {type(_de).__name__}: {_de}", flush=True)
    pipeline.log_deal(int(deal_id), "document_filed",
                      f"Filed on the deal: {doc['filename']}"
                      + (f" ({len(text):,} chars of readable text)" if text else " (no readable text)")
                      + (f", {source}" if source else "") + f". Library #{doc['id']}.",
                      ref=ref or f"doc:{doc['id']}")
    return doc


def _file_inbound_attachments(co: dict, e: dict, deal_id: int, rt_key: str | None, client: str | None) -> list:
    """Every readable document on an inbound email (PDF, Word, Excel, PowerPoint; not images) filed on the
    deal it belongs to. Fetched from the mailbox that holds this copy."""
    filed = []
    for a in _documents_first(e.get("attachments") or [])[:6]:
        mime, fn = (a.get("mime") or "").lower(), a.get("filename") or ""
        if mime.startswith("image/"):
            continue
        if not (mime == "application/pdf" or fn.lower().endswith(".pdf") or doctext.kind_for(mime, fn)):
            continue
        if not 0 < int(a.get("size") or 0) <= documents.MAX_DEAL_BYTES:
            continue
        try:
            data = gmail.get_attachment(e.get("gmail_id"), a["att_id"], rt_key or "gmail_refresh_token",
                                        company=client)
        except Exception:  # noqa: BLE001
            continue
        doc = _file_deal_document(co, deal_id, fn or mime, mime, data, source=f"from {e.get('email')}'s email",
                                  ref=f"doc:{gmail.mail_ref(e)}:{fn}")
        if doc:
            filed.append(doc)
            if mime == "application/pdf" or fn.lower().endswith(".pdf"):
                try:      # a signed quotation coming back raises a confirm card; a failed check never stops mail
                    _check_signed_quotation(co, deal_id, doc, data, e)
                except Exception as _se:  # noqa: BLE001
                    print(f"[proforma] signed check: {type(_se).__name__}: {_se}", flush=True)
    return filed


def _deal_facts(co: dict, deal_id: int, budget: int = 60_000) -> str:
    """Everything Cortex holds on a deal, for the proposal writer and the quotation prep: the timeline (the
    client's emails, what we promised, meeting notes) and the full text of every document filed on it."""
    parts = []
    try:
        parts.append(pipeline.deal_context(int(deal_id), limit=40))
    except Exception:  # noqa: BLE001
        pass
    for doc in documents.for_deal(int(deal_id)):
        t = documents.text_of(doc)
        if t:
            parts.append(f"DOCUMENT #{doc['id']} {doc['filename']} (filed {doc['created_at']:%d %b %Y}):\n{t[:24000]}")
    return "\n\n".join(p for p in parts if p)[:budget]


def _request_for_draft(task: dict) -> dict:
    """_request_for_draft_base, plus the Google Slides twin of every attached deck (`attach_slides`, read live from
    the library): IN the request, so the drafter is told to share the link and the invented-link guard and the
    Manager both see it as real (owner, 23 Nov 2026: every PDF deck goes with its Slides)."""
    dreq = _request_for_draft_base(task)
    try:
        from . import slides as _slides
        refs = dreq.get("attach_docs") or []
        got = _slides.links_for(refs)
        if got:
            dreq["attach_slides"] = [{"filename": r.get("filename"), "url": got[int(r["id"])]}
                                     for r in refs if str(r.get("id") or "").isdigit() and int(r["id"]) in got]
    except Exception:  # noqa: BLE001
        pass
    return dreq


def _request_for_draft_base(task: dict) -> dict:
    """The task's request with inbound attachment refs resolved to data: URLs, for the drafter's eyes only.
    The DB row keeps just the refs; the send path never sees these bytes (so a client's own files can never
    be attached back onto our reply). A failed fetch drops that file — drafting proceeds regardless."""
    req = dict(task.get("request") or {})
    refs = req.get("inbound_attachments") or []
    ctx = [u for u in (req.get("context_files") or []) if isinstance(u, str) and u.startswith("data:")]
    if not refs and not ctx:
        return _draft_context_for_reply(task, req)
    datas = list(req.get("attachments") or []) + ctx   # his shared files: read here, never on the send path
    texts = []
    for r in refs[:4]:
        try:
            b = gmail.get_attachment(r["gmail_id"], r["att_id"],
                                     rt_key=r.get("rt_key") or req.get("mailbox_rt") or "gmail_refresh_token",
                                     company=r.get("client"))
            if not b or len(b) > 8_000_000:
                continue
            mime, fn = (r.get("mime") or "").lower(), r.get("filename") or ""
            if mime in _READABLE_ATT_MIMES:      # image/PDF -> the model reads it natively
                datas.append(f"data:{mime};base64," + _b64.b64encode(b).decode())
            elif doctext.kind_for(mime, fn):     # office doc -> extracted text block
                txt = doctext.extract(mime, fn, b)
                texts.append({"filename": fn or mime,
                              "text": txt or "(this attachment could not be read — say so rather than guessing "
                                             "its contents, and ask them to resend as PDF if it matters)"})
        except Exception:  # noqa: BLE001
            continue
    if datas:
        req["attachments"] = datas
    if texts:
        req["attachment_texts"] = texts
    return _draft_context_for_reply(task, req)


def _thread_counterpart(m: dict, ours: dict) -> str:
    """Who a thread is actually WITH: the sender when they are not us, else the first outside address we
    wrote TO on it. '' when it cannot tell."""
    from .identity import OWN_COMPANY_DOMAINS
    frm = (m.get("email") or "").lower()
    if frm and frm not in ours and frm.split("@")[-1] not in OWN_COMPANY_DOMAINS:
        return frm
    for a in re.findall(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", str(m.get("to") or "")):
        al = a.lower()
        if al not in ours and al.split("@")[-1] not in OWN_COMPANY_DOMAINS:
            return al
    return ""


def _deal_contact(deal_id, email: str) -> dict | None:
    """This person as the DEAL records them (its contacts list or main contact), with a name; else None."""
    if not deal_id or not email:
        return None
    d = db.one("select contact_email, contacts from crm_projects where id=%s", (int(deal_id),)) or {}
    e = email.lower()
    hit = next(({"email": c["email"], "name": c.get("name") or ""} for c in (d.get("contacts") or [])
                if isinstance(c, dict) and (c.get("email") or "").lower() == e), None)
    if not hit and (d.get("contact_email") or "").lower() == e:
        hit = {"email": d["contact_email"], "name": ""}
    if hit and not hit["name"]:
        c = db.one("select first_name, last_name from crm_master where lower(email)=%s", (e,)) or {}
        hit["name"] = " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x).strip()
    return hit


# A MACHINE'S NOTIFICATION IS NOT THE CONVERSATION (12 Nov 2026). Gino had replied on Google's own
# "Alex Wilfred Noronha shared the folder "DSO X SENSA VIDEO" with you", so by every rule it was a
# thread we had written on and adoption chose it: the District IO approval deck was about to go to
# DSO under that subject. The calendar and auto-reply subjects were already excluded here; a Drive
# or Docs sharing notice is the same class of thing and belongs beside them.
_NOTICE_PREFIX = ("invitation:", "accepted:", "declined:", "updated invitation:", "canceled:",
                  "cancelled:", "notes:", "automatic reply", "auto reply", "out of office",
                  "réponse automatique", "delivery status", "shared folder:", "shared file:",
                  "shared document:", "invitation to edit", "invitation to comment",
                  "invitation to view")
_NOTICE_SUBJ = re.compile(r"\bshared\b[^\"]{0,40}(?:\"[^\"]+\"|\b(?:folder|file|document|item|"
                          r"spreadsheet|presentation)\b)[^.]{0,40}\bwith you\b"
                          r"|\bhas invited you to (?:edit|comment|view)\b"
                          r"|\binvited you to (?:edit|comment on|view)\b", re.I)


def _notice_subject(subject: str | None) -> bool:
    """True when a subject is a machine's notice (a calendar invite, an auto-reply, a Drive share)
    rather than a conversation. Such a thread is never adopted as the one we write on."""
    s = re.sub(r"^\s*(?:re|fw|fwd)\s*:\s*", "", (subject or "").strip(), flags=re.I).lower()
    return bool(s.startswith(_NOTICE_PREFIX) or _NOTICE_SUBJ.search(s))


def _adopt_existing_thread(task: dict, req: dict, manifest: list) -> None:
    """THREAD ADOPTION: a follow-up or deal-linked draft to a known contact must continue the REAL Gmail
    thread from the mailbox that owns it (thread-true reply + thread-sticky sender) — never open a fresh
    conversation from the default sender. Card 383 would have started a new thread from Gino while the
    live SFORS thread sat in Rashad's mailbox. Adopted keys are PERSISTED to the task request because the
    send path reads the stored request, not the draft-time copy. Fail-soft throughout."""
    email = ((req.get("inquiry") or {}).get("email") or "").strip()
    # WHEN TO CONTINUE rather than start fresh: whenever there is established work with this person -
    # a follow-up, a deal-linked card, or an owner-composed email about a deal. A cold new topic with
    # no work context still opens its own thread (owner, 31 Aug: "continue the last relevant thread so
    # the recipients and the people in copy stay right").
    # A thread the card already carries, by id OR by reply headers alone (a picked thread the sending mailbox
    # holds no copy of), is final: adoption never second-guesses it (thread picker, 20 Nov 2026).
    _th0 = req.get("thread") or {}
    if not email or _th0.get("id") or _th0.get("msg_id"):
        return
    if req.get("new_thread"):
        return          # the owner deliberately wants a FRESH conversation, not a continuation
    # A SENT CARD IS A RECORD (12 Nov 2026). Adoption PERSISTS what it picks, so re-running it on a
    # card that has already gone rewrites the thread and the subject the client actually received:
    # card 1752's record stopped matching its own send, and the deal history then disagreed with the
    # mailbox. apply_correction has refused a sent card since September; this path did not.
    if task.get("id") and (store.get_task(task["id"]) or {}).get("status") in _SENT_STATES:
        manifest.append("already_sent(thread_kept)")
        return
    # A LIVE CONVERSATION is itself the work context: writing to someone we are mid-thread with must
    # continue that thread even when the card carries no deal (card 414 was composed in Talk, so it
    # would have opened a new conversation with a fake 'RE:' subject - owner, 31 Aug 2026). A genuinely
    # cold contact has no recent thread, so nothing changes for them.
    # HOW FAR BACK TO LOOK. A chase is BY DEFINITION about an old conversation - the quieter the deal,
    # the older its thread and the more it matters that we continue it rather than open a fresh one. 45
    # days was shorter than the 180 the drafter already reads as thread_history, so a card could be
    # written from a conversation it then refused to continue. Established work now looks back as far as
    # the drafter reads; a cold contact with no work context still keeps the short window.
    _recent_days = 180 if (req.get("followup") or req.get("deal_id")) else 21
    from email.utils import parsedate_to_datetime
    co = store.get_company(task.get("company_id")) or {}
    senders = _company_senders(task["company_id"])
    # An owner-chosen sender keeps his sender: we then look for the thread in THAT mailbox only,
    # instead of abandoning continuation altogether (which is what left card 398 with no thread).
    _chosen = (req.get("from_email") or "").strip().lower()
    pool = [v for v in senders.values() if not _chosen or v["email"] == _chosen] or list(senders.values())
    # ONE CONTACT, TWO PROJECTS. Shehryar Rahman at EY runs both the Dubai Police road-safety variation
    # and the ITC invoice. Adoption picked whichever thread was NEWEST, so a chase about the 250k
    # variation was drafted onto the ITC proforma thread, under the wrong subject and the wrong sender
    # (card 502, 7 Sep 2026). A deal-linked card prefers a thread THIS deal has already been answered
    # on: the threads of its own sent cards. Rejected cards do not count, they were never sent.
    _deal_threads = set()
    if req.get("deal_id"):
        try:
            for r in db.query("select request->'thread'->>'id' t from tasks where deal_id=%s and "
                              "status='done' and request->'thread'->>'id' is not null "
                              "order by id desc limit 20", (int(req["deal_id"]),)):
                if r.get("t"):
                    _deal_threads.add(r["t"])
        except Exception:  # noqa: BLE001
            pass
    # A NEW JOB, A NEW THREAD (14 Oct 2026, card 1239). The Merck summit quotation went out on "National Day Graphics
    # Quotation - Merck", deal #5's thread with the same contact: the summit deal had no thread of its own, so the
    # newest thread with Ricola won. A thread another deal has used, and this one has not, is that deal's, never this
    # card's; with nothing else, the email opens its own conversation under its own subject.
    _other_threads = set()
    if req.get("deal_id"):
        try:
            for r in db.query("select distinct request->'thread'->>'id' t from tasks where deal_id is not null and "
                              "deal_id<>%s and status='done' and request->'thread'->>'id' is not null and "
                              "lower(request->'inquiry'->>'email')=lower(%s)", (int(req["deal_id"]), email)):
                if r.get("t") and r["t"] not in _deal_threads:
                    _other_threads.add(r["t"])
        except Exception:  # noqa: BLE001
            pass

    # THE OWNER'S PICK FOR THIS OPPORTUNITY WINS (thread picker, 20 Nov 2026): the conversation he last chose on a
    # card for this deal, by its subject, before any other preference.
    _pick_key = threads.remembered(req.get("deal_id") or task.get("deal_id"))

    def _another_deals(tid: str) -> bool:
        if not req.get("deal_id") or not tid or tid in _deal_threads:
            return False
        if tid in _other_threads:
            return True
        bound = db.setting_get(f"thread_deal:{tid}")
        return bool(bound) and str(bound) != str(req.get("deal_id"))
    hits, seen_rt = {}, set()            # rt_key -> (dt, sender, newest message in THAT mailbox)
    _msgs_by_rt: dict = {}                # rt_key -> the messages read from that mailbox (ownership proof)
    for s in pool:
        if s["rt_key"] in seen_rt:
            continue                     # alias entries (richard->rashad) point at the same mailbox
        seen_rt.add(s["rt_key"])
        try:
            # LOOK PAST THE NOISE. This used to fetch exactly ONE message, so when the newest thing in
            # the mailbox was a calendar invite or an out-of-office, adoption gave up entirely instead
            # of looking one further back. Jonathan Bobo's French auto-reply sat on top of a live four
            # message thread, and card 464 opened a fresh conversation (4 Sep 2026).
            # A chase is written on top of our own earlier chases, so reach further back on one:
            # eight messages is easily all follow-up and none of the real exchange.
            msgs = gmail.list_recent(limit=(15 if req.get("followup") else 8), rt_key=s["rt_key"],
                                     q=f"(from:{email} OR to:{email}) newer_than:{_recent_days}d",
                                     company=_inbox_client_company(co.get("slug") or ""))

            def _real(cand) -> bool:
                return bool(cand.get("thread_id")) and not (cand.get("auto_marker")
                                                             or _notice_subject(cand.get("subject")))

            def _usable(cand) -> bool:
                return _real(cand) and not _another_deals(cand["thread_id"])
            # THE CONVERSATION THEY ANSWERED BEATS THE ONE WE STARTED. Taking the newest message
            # meant a follow-up we ourselves opened on a fresh thread became "the thread", and the
            # next chase continued THAT instead of the real exchange: Brent Woodhead's live
            # conversation ran to five messages under "New enquiry from Brent Woodhead", and card
            # 490 was pointed at a one-sided "your enquiry" we had sent a month later (7 Sep 2026).
            _replied = {c["thread_id"] for c in (msgs or [])
                        if c.get("thread_id") and (c.get("email") or "").lower() == email.lower()}
            m = (next((c for c in (msgs or []) if _pick_key and _real(c)
                       and threads.norm_subject(c.get("subject")) == _pick_key), None)
                 or next((c for c in (msgs or []) if _usable(c) and c["thread_id"] in _deal_threads), None)
                 or next((c for c in (msgs or []) if _usable(c) and c["thread_id"] in _replied), None)
                 or next((c for c in (msgs or []) if _usable(c)), None))
            # CONTINUE BY DEFAULT, EVEN ACROSS A RELATED OPPORTUNITY (owner, 20 Nov 2026: "find the latest, most
            # relevant thread and continue it, unless it truly is a new subject"). D-Marin's boat show deal 197 grew
            # out of the shoot conversation, and its revised quotation (card 1657) opened a new thread because every
            # thread with Jurgita belonged to deals 4 and 182. Another deal's thread is now the LAST resort rather
            # than forbidden; the card's thread line says whose it is, and one tap changes it.
            if not m:
                m = next((c for c in (msgs or []) if _real(c) and c["thread_id"] in _replied), None) \
                    or next((c for c in (msgs or []) if _real(c)), None)
                if m:
                    manifest.append("continued_related_deal_thread")
            if not m:
                continue
            # A CONVERSATION WE OPENED MINUTES AGO IS NOT A CONVERSATION. Card 474 sent a thank-you on a
            # fresh thread; the adoption sweep then pointed card 460, the same thank-you still awaiting
            # approval, straight at it - approving would have replied to our own email with a near
            # duplicate (4 Sep 2026). Narrow on purpose: only when they have not written back at all AND
            # our message is hours old. A chase days after our own last email still continues normally.
            try:
                _theirs = any((c.get("email") or "").lower() == email.lower() for c in (msgs or []))
                _mine_at = parsedate_to_datetime(m.get("date") or "")
                if (not _theirs and _mine_at
                        and (datetime.now(timezone.utc) - _mine_at) < timedelta(hours=6)):
                    continue
            except Exception:  # noqa: BLE001
                pass
            try:
                dt = parsedate_to_datetime(m.get("date") or "")
            except Exception:  # noqa: BLE001
                dt = None
            hits[s["rt_key"]] = (dt, s, m)
            _msgs_by_rt[s["rt_key"]] = msgs or []
        except Exception:  # noqa: BLE001
            continue
    if not hits:
        return
    # thread ids are mailbox-local, so the deal's own thread may only exist in ONE of our mailboxes and
    # a newer unrelated thread elsewhere would otherwise win on date. The deal's thread wins outright.
    _ondeal = [v for v in hits.values() if (v[2] or {}).get("thread_id") in _deal_threads]
    best = max(_ondeal or list(hits.values()), key=lambda x: (x[0] is not None, x[0]))
    # THREAD-STICKY SENDER: a cc'd copy is not ownership (card 388 went out under Gino because his
    # mailbox held a cc of Rashad's send). The owner is whoever SENT the newest our-side message —
    # its From if that is one of our senders, else the first of our senders in its To/Cc.
    _, s, m = best
    ours = {v["email"].lower(): v for v in senders.values()}
    frm = (m.get("email") or "").lower()
    if frm in ours:
        owner = ours[frm]
    else:
        owner = next((ours[a.lower()] for a in re.findall(r"[\w.+-]+@[\w.-]+",
                      (m.get("to") or "") + " " + (m.get("cc") or "")) if a.lower() in ours), None)
    if owner is None:
        # A BLIND COPY OF THEIR EMAIL IS NOT OWNERSHIP (2 Nov 2026, card 1566). XPLOR's RFP was bcc'd to hello@, gino@
        # and ayresh@ with no To line, so the reply fell back to the profile's reply_from (Rashad) - and then this
        # function found Adham's own email sitting in Gino's mailbox and made the reply Gino's, because the fallback
        # here was "whichever mailbox held the copy". Ownership is proven only by one of us having WRITTEN on the
        # thread or being named on its To/Cc. Without that proof nothing is adopted: the sender stays the default and
        # the reply still threads by its Message-Id headers.
        owner = next((ours[(c.get("email") or "").lower()] for c in _msgs_by_rt.get(s["rt_key"]) or []
                      if c.get("thread_id") == m.get("thread_id") and (c.get("email") or "").lower() in ours), None)
        if owner is None:
            manifest.append("thread_owner_unproven")
            return
    if _chosen and owner["email"] != _chosen:
        owner = next((v for v in senders.values() if v["email"] == _chosen), owner)
    if owner["rt_key"] != s["rt_key"]:
        if owner["rt_key"] not in hits:
            return                       # owner's mailbox has no local copy: no safe threadId to reply with
        _, s, m = hits[owner["rt_key"]]  # threadIds are mailbox-local: take them from the OWNER's mailbox
    s = owner
    # THE THREAD DECIDES WHO A FOLLOW-UP GOES TO (14 Sep 2026). Card 651 was addressed to Hussein, the MAH
    # Gold deal's primary contact, but continued "LBMA final revised", which is Gino's conversation with Mai
    # (Hussein only sat in its copy line): the writer followed the thread and wrote "Hello Mai" to Hussein.
    # On a follow-up, the person this thread is actually with is the recipient, provided the deal lists
    # them. If the deal does not, this thread is not continued at all.
    _rekey = {}
    _lead = None
    if req.get("followup"):
        try:
            from . import cast
            _lead = cast.lead(req.get("deal_id") or task.get("deal_id"))
        except Exception:  # noqa: BLE001
            _lead = None
    if _lead and _lead != email.lower():
        # THE CAST DECIDES WHO A FOLLOW-UP GOES TO (17 Oct 2026, Heaven card 1297): the thread was with Balazs, who
        # only made the introduction; Abraham leads. The thread is still continued, the To is the lead.
        on_deal = _deal_contact(req.get("deal_id") or task.get("deal_id"), _lead) or {"email": _lead, "name": ""}
        req["inquiry"] = {**(req.get("inquiry") or {}), "email": on_deal["email"], "name": on_deal.get("name") or ""}
        email = on_deal["email"]
        _rekey = {"serialize_key": email}
        manifest.append(f"addressed_to_lead({email})")
    elif req.get("followup") and not _lead:
        cp = _thread_counterpart(m, ours)
        if cp and cp != email.lower():
            on_deal = _deal_contact(req.get("deal_id") or task.get("deal_id"), cp)
            if not on_deal:
                return
            req["inquiry"] = {**(req.get("inquiry") or {}), "email": on_deal["email"], "name": on_deal["name"]}
            email = on_deal["email"]
            _rekey = {"serialize_key": email}
            manifest.append(f"readdressed_to_thread({email})")
    req["thread"] = {"id": m["thread_id"], "msg_id": m.get("msg_id") or "",
                     "references": m.get("references") or ""}
    req["thread_cc"] = _thread_participants(m, email)
    req["from_email"], req["mailbox_rt"] = s["email"], s["rt_key"]
    subj = re.sub(r"^(?:(?:re|fwd?)\s*:\s*)+", "", (m.get("subject") or ""), flags=re.I).strip()
    if subj:
        req["inquiry"] = {**(req.get("inquiry") or {}), "subject": subj}
    # the card's thread line reads this (thread picker, 20 Nov 2026)
    try:
        _lat = parsedate_to_datetime(m.get("date") or "").isoformat()
    except Exception:  # noqa: BLE001
        _lat = ""
    req["thread_label"] = {"subject": threads.clean_subject(subj), "last_from": m.get("name") or m.get("email") or "",
                           "last_at": _lat, "count": 0,
                           "key": threads.norm_subject(subj), "picked_by": "cortex"}
    manifest.append(f"existing_thread({s['email'].split('@')[0]})")
    try:
        if task.get("id"):
            db.execute(
                "update tasks set request = request || %s::jsonb where id=%s",
                (json.dumps({"thread": req["thread"], "from_email": req["from_email"],
                             "mailbox_rt": req["mailbox_rt"], "inquiry": req["inquiry"],
                             "thread_label": req["thread_label"], **_rekey}), task["id"]))
    except Exception:  # noqa: BLE001
        pass


import contextvars as _cv
_CORRECTION_NOW: "_cv.ContextVar[str]" = _cv.ContextVar("correction_now", default="")

_NO_CALL_TIMES = (
    "NO CALL TIMES IN THIS EMAIL. They have not asked for a call and nothing new calls for one, so do NOT propose "
    "a call, a meeting, dates or times, and do not ask them for a convenient time. If it reads naturally, ONE short "
    "line that we are available for a call whenever they are ready is the most you may say. When they have put "
    "things on hold or given a date they will come back by, acknowledge it and say we will wait for that date.")
# a REQUEST to meet, not a mention of one ("as discussed on the call", "thank you for the meeting" ask for nothing)
_ASKS_TO_MEET = re.compile(
    r"\b(?:can|could|shall|should|may|let'?s|let us|would like|want|wish|like|love|happy|keen|free|available|"
    r"arrange|schedule|organi[sz]e|set ?up|book|fix|have|join|propose|suggest|request)\b(?:\W+\w+){0,5}?\W+"
    r"(?:call|meeting|meet|zoom|teams|google meet|chat|catch[- ]?up|discussion|presentation|session)\b|"
    r"\bwalk (?:us|me|the team) through\b|\bpresent (?:it|this|the \w+) to\b|\byour availability\b|"
    r"\bwhen (?:are|can|could) (?:you|we)\b|\bwhat time(?:s)? (?:works?|suits?)\b|"
    r"\bwould\b[^.?!]{0,60}\b(?:work|suit)\b|\b(?:slot|time)\b[^.?!]{0,40}\binstead\b", re.I)
_PUT_ON_HOLD = re.compile(
    r"\bon hold\b|\bput on hold\b|\bpostpon|\bwe will (?:revert|get back|come back)|\bwill revert\b|"
    r"\bget back to you\b|\bonce (?:the|our) (?:review|decision|approval)|\bbear with us\b|"
    r"\binternal (?:review|approval|discussion)s?\b|\bnot (?:at )?this (?:time|stage)\b", re.I)


_CLOCK = re.compile(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)|\b(\d{1,2})[:.](\d{2})\b|\b(noon|midday)\b", re.I)
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december")


def _clocks_in(text: str) -> set:
    """Every clock time written in his words, as (hour, minute) in 24h: what a model's reading must match."""
    out = set()
    for m in _CLOCK.finditer(text or ""):
        if m.group(6):
            out.add((12, 0))
        elif m.group(3):
            h, mi = int(m.group(1)), int(m.group(2) or 0)
            pm = m.group(3).lower().startswith("p")
            h = (h % 12) + (12 if pm else 0)
            out.add((h, mi))
        else:
            out.add((int(m.group(4)), int(m.group(5))))
    return {(h, mi) for h, mi in out if 0 <= h < 24 and 0 <= mi < 60}


def _day_from_words(day: str, base):
    """His day words resolved BY CODE from the day he wrote them: today, tomorrow, a weekday (the next one after
    that day; 'next <weekday>' one week further), or '21 October'. None when it is anything else."""
    d = (day or "").strip().lower()
    if not d:
        return None
    if re.search(r"\btoday\b|\bthis (?:afternoon|morning|evening)\b", d):
        return base
    if re.search(r"\btomorrow\b", d):
        return base + timedelta(days=1)
    for i, w in enumerate(_WEEKDAYS):
        if re.search(rf"\b{w[:3]}(?:{w[3:]})?\b", d):
            ahead = (i - base.weekday()) % 7 or 7
            if re.search(r"\bnext\b", d) and ahead < 7:
                ahead += 7
            return base + timedelta(days=ahead)
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(" + "|".join(x[:3] for x in _MONTHS) + r")[a-z]*\b", d) or \
        re.search(r"\b(" + "|".join(x[:3] for x in _MONTHS) + r")[a-z]*\s+(\d{1,2})(?:st|nd|rd|th)?\b", d)
    if m:
        a, b = m.group(1), m.group(2)
        dd, mon = (int(a), b) if a.isdigit() else (int(b), a)
        mo = [x[:3] for x in _MONTHS].index(mon[:3]) + 1
        try:
            out = base.replace(month=mo, day=dd)
        except ValueError:
            return None
        return out if out >= base else out.replace(year=out.year + 1)
    return None


def _owner_times(task: dict) -> list:
    """THE MEETING TIMES THE OWNER NAMED on this card, newest correction that names any (his later words win).
    One narrow model reading pairs each time with HIS day words; CODE keeps only clock times that are in his words,
    resolves the day from the date he wrote it, drops times already past and checks each against the calendar.
    Returns [{iso, label, clash}] in his order, or []."""
    rows = db.query("select note, created_at from decisions where task_id=%s and action='correct' and "
                    "coalesce(note,'')<>'' order by id", (task.get("id") or 0,))
    words = [(r["note"], r["created_at"]) for r in rows]
    now_t = _CORRECTION_NOW.get()
    if now_t:
        words.append((now_t, datetime.now(timezone.utc)))
    pick = next(((t, at) for t, at in reversed(words) if _clocks_in(t)), None)
    if not pick:
        return []
    text, at = pick
    said = _clocks_in(text)
    base = at.astimezone(_GST).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        r = provider.think_json(
            "The owner named meeting times for a client. List every time he offers, in his order, each with HIS OWN "
            "day words copied verbatim (a day said once applies to every time after it until another day is named: "
            "'tomorrow 10AM or 2PM, and Thursday at 1PM' = tomorrow 10:00, tomorrow 14:00, Thursday 13:00). Times in "
            '24h HH:MM. Return {"times": [{"day": "<his words>", "time": "HH:MM"}]}; {"times": []} if he names none.',
            text[:1500], model=provider.MODEL_ROUTER, max_tokens=300, purpose="owner-times",
            company=(store.get_company(task.get("company_id")) or {}).get("slug"))
    except Exception:  # noqa: BLE001
        return []
    out, now = [], datetime.now(timezone.utc)
    for it in ((r or {}).get("times") or [])[:6] if isinstance(r, dict) else []:
        try:
            h, mi = (int(x) for x in str(it.get("time") or "").split(":")[:2])
        except Exception:  # noqa: BLE001
            continue
        if (h, mi) not in said:          # a time he did not write is never offered
            continue
        day = _day_from_words(str(it.get("day") or ""), base)
        if not day:
            continue
        dt = day.replace(hour=h, minute=mi)
        if dt <= now or any(o["iso"] == dt.isoformat() for o in out):
            continue
        clash = False
        try:
            from . import calendar as _gcal
            clash = bool(_gcal.busy_blocks(dt.astimezone(timezone.utc), (dt + timedelta(minutes=30)).astimezone(timezone.utc)))
        except Exception:  # noqa: BLE001
            clash = False
        out.append({"iso": dt.isoformat(), "label": dt.strftime("%A %-d %B, %H:%M") + " Dubai time", "clash": clash})
    return out


def _call_is_relevant(task: dict, req: dict, email: str) -> str:
    """WHEN AN EMAIL MAY PROPOSE CALL TIMES, decided on facts (owner, 21 Sep 2026: "the only next meeting should
    be when it is relevant to have a meeting"). Returns the reason, or "" when it may not:
      owner     - his brief or a correction on this card asks for a call or meeting
      accepted  - a call we already AGREED with this person is still to be arranged (a meeting commitment)
      asked     - their own message asks to meet, talk or be walked through something
      first     - our first email to this person: the first hello proposes the call
    A client who has put things on hold never gets times, even in a first reply."""
    inq = req.get("inquiry") or {}
    theirs = " ".join(str(inq.get(k) or "") for k in ("message", "subject"))
    theirs = re.split(r"\n\s*(?:From:|On .{5,80} wrote:|-----Original)", theirs)[0]     # their words, not our quoted mail
    # HIS words only: a reply card's `brief` is system text (it carries the deal timeline, where "call" always
    # appears); only an email he composed himself (Talk, outbound, not a chase or a proposal cover) has his brief
    _own_brief = req.get("outbound") and not req.get("followup") and not req.get("proposal_card")
    words = " ".join([str(req.get("brief") or "") if _own_brief else "", _CORRECTION_NOW.get()]
                     + [d["note"] for d in db.query(
        "select note from decisions where task_id=%s and action='correct' and coalesce(note,'')<>'' order by id",
        (task.get("id") or 0,))])
    if re.search(r"\b(?:call|meeting|meet|slots?|times?)\b", words, re.I) and not re.search(
            r"\b(?:no|not|don'?t|do not|never|without|stop|remove|drop)\b[^.]{0,40}\b(?:call|meeting|meet|slots?|times?)\b",
            words, re.I):
        return "owner"
    if _PUT_ON_HOLD.search(theirs):
        return ""
    did = task.get("deal_id") or req.get("deal_id")
    if did and db.one("select 1 from reminders where target_type='deal' and target_id=%s and status in "
                      "('pending','snoozed') and title like %s and lower(title) like %s limit 1",
                      (str(did), "Meeting commitment%", f"%{(email or '').lower()}%")):
        return "accepted"
    if _ASKS_TO_MEET.search(theirs):
        return "asked"
    sent = db.one("select 1 from tasks where company_id=%s and kind in ('email_reply','email_draft') and "
                  "status in ('done','sent') and lower(request->'inquiry'->>'email')=lower(%s) and id<>%s limit 1",
                  (task.get("company_id"), email or "", task.get("id") or 0))
    if not sent and did:
        sent = db.one("select 1 from crm_projects where id=%s and (history @> %s::jsonb or history @> %s::jsonb)",
                      (int(did), Json([{"event": "email_out"}]), Json([{"event": "email_out_manual"}])))
    return "" if sent else "first"


def _draft_context_for_reply(task: dict, req: dict) -> dict:
    """THE CONTEXT ASSEMBLER (rebuild Stage 1). Every email the system drafts — inbound replies,
    Talk-composed outbound, follow-ups, post-meeting, chases, reminder-spawned — passes through here at
    draft time and receives the full shelf set for its contact: the real thread (incl. our sent mail),
    Gemini meeting notes, any booked meeting, the deal timeline, and the owner's past corrections on this
    relationship. A manifest of what was served is stamped on the card, so 'what did the drafter see?'
    is always answerable. Each shelf is fail-soft: a fetch hiccup skips that shelf, never the draft."""
    email = ((req.get("inquiry") or {}).get("email") or "").strip()
    if task.get("kind") not in ("email_reply", "email_draft") or not email:
        return req
    manifest = []
    co = store.get_company(task.get("company_id")) or {}
    # THE RELATIONSHIP DECIDES THE SENDER, BEFORE ANYTHING ELSE LOOKS AT A MAILBOX. Thread-stickiness
    # picks whoever last emailed this CONTACT, which is the wrong question when one person works on two
    # deals: Ayresh had emailed Shehryar about the ITC invoice, so the Dubai Police variation chase was
    # drafted as her, and it wrote Rashad's Thursday meeting at Dubai Police as her own (8 Sep 2026).
    # Pinning it here also narrows adoption to that person's mailbox, so the thread comes from the
    # mailbox that will actually send.
    _was = (req.get("from_email") or "").strip().lower()
    if _was and not _may_draft_as(task.get("company_id"), _was, task):
        # a mailbox-local thread id belongs to the mailbox we are leaving; their Message-Id and References stay, so
        # adoption finds the same conversation in the new sender's mailbox (everyone is copied on everything)
        req.pop("from_email", None); req.pop("mailbox_rt", None)
        if isinstance(req.get("thread"), dict) and req["thread"].get("id"):
            req["thread"] = {**req["thread"], "id": ""}
        manifest.append(f"not_a_drafter({_was})")
    if not (req.get("from_email") or "").strip():
        _ds = _deal_sender(task.get("company_id"), req.get("deal_id") or task.get("deal_id"), task)
        if _ds:
            req["from_email"] = _ds
            req["mailbox_rt"] = _rt_for_sender(co, _ds)
            manifest.append("deal_owner_sender")
    _adopt_existing_thread(task, req, manifest)
    _ad = (req.get("from_email") or "").strip().lower()
    if _ad and not _may_draft_as(task.get("company_id"), _ad, task):
        req.pop("from_email", None); req.pop("mailbox_rt", None)
        if isinstance(req.get("thread"), dict):
            req["thread"] = {**req["thread"], "id": ""}
        manifest.append(f"not_a_drafter({_ad})")
        _pin = _deal_sender(task.get("company_id"), req.get("deal_id") or task.get("deal_id"), task) \
            or ((profile.get(co.get("id")) or {}).get("reply_from") or "").strip().lower()
        if _pin and not _may_draft_as(co.get("id"), _pin):
            _pin = sorted(_draft_senders(co.get("id")))[0]
        if _pin:      # the same conversation, found again in the mailbox that will really send it
            req["from_email"], req["mailbox_rt"] = _pin, _rt_for_sender(co, _pin)
            _adopt_existing_thread(task, req, manifest)
    # adoption may have re-addressed a follow-up to the person the thread is with: every shelf below is theirs
    email = ((req.get("inquiry") or {}).get("email") or "").strip() or email
    # ONE SENDER, DECIDED ONCE, BEFORE THE DRAFT. The envelope used to fall back to the company's
    # reply_from at SEND time, long after the drafter had been told nothing about who it was writing
    # as - so the model picked a person for itself. Card 451 opened "Rashad here, founder of Sensa" on
    # an email addressed FROM gino@ (1 Sep 2026), and 19 of the last 58 email cards carried no sender
    # at all. Thread adoption above sets it whenever a real thread exists; this pins the fallback for
    # everything else and PERSISTS it, so the drafter and the send path read the identical value.
    if not (req.get("from_email") or "").strip():
        try:
            _rf = ((profile.get(co.get("id")) or {}).get("reply_from") or "").strip()
            if _rf and not _may_draft_as(co.get("id"), _rf):
                _rf = sorted(_draft_senders(co.get("id")))[0]
            if _rf:
                req["from_email"] = _rf
                req["mailbox_rt"] = _rt_for_sender(co, _rf)
                manifest.append("sender_default")
                if task.get("id"):
                    db.execute("update tasks set request = request || %s::jsonb where id=%s",
                               (Json({"from_email": req["from_email"],
                                      "mailbox_rt": req["mailbox_rt"]}), task["id"]))
        except Exception:  # noqa: BLE001 — a sender hiccup must never block the draft
            pass
    if req.get("attachment_texts") or (req.get("inbound_attachments") and req.get("attachments")):
        manifest.append("inbound_files")
    if req.get("attach_docs"):
        manifest.append("outgoing_attachments")
    try:
        hist = _deal_thread_context(co, email, limit=4)
        if hist:
            req["thread_history"] = hist
            manifest.append("thread_history")
    except Exception:  # noqa: BLE001 — context is best-effort, drafting proceeds regardless
        pass
    try:   # AN EMAIL ALREADY WAITING FOR THEM (held from the clock, or a draft not yet sent): this reply absorbs what
        # still applies and never repeats it; the writer is told which card it is (25 Sep 2026)
        _w = db.query("select id, draft, request->>'card_problem' why from tasks where company_id=%s and id<>%s and "
                      "kind in ('email_reply','email_draft','followup') and status in ('awaiting_approval','awaiting_correction') "
                      "and lower(request->'inquiry'->>'email')=lower(%s) and coalesce(draft,'')<>'' order by id desc limit 2",
                      (task["company_id"], task.get("id") or 0, email))
        if _w:
            req["waiting_email"] = "\n---\n".join(
                f"[card #{x['id']}{' | ' + x['why'] if x.get('why') else ''}]\n{(x['draft'] or '')[:1500]}" for x in _w)
            manifest.append(f"waiting_email({','.join(str(x['id']) for x in _w)})")
    except Exception:  # noqa: BLE001
        pass
    try:   # WHAT WE OWE THIS CONTACT rides into every email to them: a chase must keep the promise, not repeat
        # it (Antoni, deal 121, 17 Sep 2026: "we'll schedule a call" promised on 14 Sep, promised again by the
        # chase on the 17th, never proposed)
        _did = task.get("deal_id") or req.get("deal_id")
        if _did:
            owed = db.query("select id, title, due_at from reminders where target_type='deal' and target_id=%s and "
                            "status in ('pending','snoozed') and created_by='cortex-pipeline' and title like %s "
                            "and lower(title) like %s order by due_at", (str(_did), "Commitment owed to%", f"%{email.lower()}%"))
            if owed:
                req["owed"] = ("COMMITMENTS WE ALREADY MADE TO THIS PERSON AND STILL OWE (keep them IN THIS EMAIL where an "
                               "email can: a call we AGREED to arrange is proposed from the availability list when one is given; to send "
                               "something, attach it or state exactly when; NEVER promise it again as if new):\n"
                               + "\n".join("- " + re.sub(r"^Commitment owed to \S+:\s*", "", r["title"]).split(" (deal ")[0]
                                           + f" (due {r['due_at']:%d %b})" for r in owed))
                manifest.append("owed")
    except Exception:  # noqa: BLE001
        pass
    try:
        _cdid = req.get("deal_id") or task.get("deal_id")
        if _cdid:
            from . import cast
            _who = cast.describe(_cdid)
            if _who:
                req["cast"] = _who
                manifest.append("cast")
    except Exception:  # noqa: BLE001
        pass
    try:
        mn = meetnotes.latest_for_contact(task["company_id"], email)
        _mdid = req.get("deal_id") or task.get("deal_id")
        if _mdid:     # the opportunity's own newest meeting, whoever the email is to
            mn = db.one("select title, starts_at, summary, full_text, created_at from meeting_notes where deal_id=%s "
                        "order by created_at desc limit 1", (int(_mdid),)) or mn
        if mn and mn.get("summary"):
            when = mn["starts_at"].strftime("%d %b %Y") if mn.get("starts_at") else ""
            req["meeting_notes"] = (mn.get("title") or "Meeting") + f" ({when}):\n" + mn["summary"]
            manifest.append("meeting_notes")
            # A POST-MEETING EMAIL READS THE WHOLE MEETING (17 Oct 2026): the brief had dropped who ran the call and what
            # they asked for at its close. The full notes and transcript ride with it, within a sensible budget.
            if req.get("followup") == "post-meeting" and mn.get("full_text"):
                req["meeting_full"] = mn["full_text"][:45000]
                manifest.append("meeting_full")
    except Exception:  # noqa: BLE001
        pass
    try:
        fm = db.one("select request->'meeting' m from tasks where company_id=%s and id<>%s and "
                    "lower(request->'inquiry'->>'email')=lower(%s) and "
                    "request->'meeting'->>'event_id' is not null and "
                    "(request->'meeting'->>'start')::timestamptz > now() order by id desc limit 1",
                    (task["company_id"], task.get("id"), email))
        if fm and fm.get("m"):
            req["existing_meeting"] = fm["m"]
            manifest.append("booked_meeting")
    except Exception:  # noqa: BLE001
        pass
    try:   # the deal's whole timeline — what was promised, asked, and where it stands
        did = req.get("deal_id") or task.get("deal_id")
        if not did:
            ds = crm.active_deals_for_email(email, co.get("slug"))
            did = ds[0]["id"] if len(ds) == 1 else None
        if did:
            from . import pipeline
            tl = pipeline.deal_context(int(did))
            if tl:
                req["deal_timeline"] = tl
                manifest.append("deal_timeline")
            # NOTES ADDED SINCE THIS CARD WAS LAST DRAFTED (owner, 13 Oct 2026: "update the opportunity notes, go back
            # to the draft and ask it to recheck the latest notes and redraft accordingly"). Code finds them by time;
            # the writer is told they are new and must be reflected, not just tolerated.
            if task.get("id"):
                _last = db.one("select greatest(t.created_at, coalesce((select max(d.created_at) from decisions d "
                               "where d.task_id=t.id and d.action='correct'), t.created_at)) at from tasks t where t.id=%s",
                               (int(task["id"]),))
                _since = ((_last or {}).get("at") or datetime.now(timezone.utc)).isoformat()
                _h = (db.one("select history from crm_projects where id=%s", (int(did),)) or {}).get("history") or []
                _new = [h for h in _h if h.get("event") == "context" and not h.get("voided")
                        and str(h.get("ts") or "") > _since]
                if _new:
                    req["new_notes"] = "\n".join(f"- {str(h.get('ts'))[:16]}: {h.get('text')}" for h in _new)
                    manifest.append(f"new_notes({len(_new)})")
    except Exception:  # noqa: BLE001
        pass
    try:   # notes the team saved on the CONTACT (deal notes already ride the deal_timeline shelf)
        c = db.one("select history from crm_master where lower(email)=lower(%s)", (email,))
        evs = [h for h in ((c or {}).get("history") or []) if h.get("event") == "note"][-5:]
        if evs:
            req["contact_notes"] = "\n".join(
                f"- {h.get('ts', '')[:10]}: {h.get('text', '')[:250]}" for h in evs)
            manifest.append("contact_notes")
    except Exception:  # noqa: BLE001
        pass
    try:   # the owner's past corrections on THIS relationship — a taught lesson is never re-learned
        notes = db.query(
            "select d.note from decisions d join tasks t on t.id=d.task_id where t.company_id=%s and "
            "d.action='correct' and coalesce(d.note,'')<>'' and "
            "lower(t.request->'inquiry'->>'email')=lower(%s) and d.task_id<>%s "
            "order by d.id desc limit 5", (task["company_id"], email, task.get("id") or 0))
        if notes:
            req["owner_feedback"] = "\n".join("- " + n["note"][:250] for n in notes)
            manifest.append("owner_feedback")
    except Exception:  # noqa: BLE001
        pass
    try:   # this card's OWN earlier corrections: each redraft carries all of them, not just the newest (13 Oct 2026)
        _cn = [n for n, _o, _n in _card_corrections(task.get("id") or 0)]
        if _cn:
            req["card_corrections"] = "\n".join(f"{i}. {n[:600]}" for i, n in enumerate(_cn, 1))
            manifest.append(f"card_corrections({len(_cn)})")
    except Exception:  # noqa: BLE001
        pass
    try:   # EVERYONE ON THE DEAL STAYS COPIED: the deal's whole cast rides every email on it (24 Sep 2026); not on
        # an email a next step writes to one named person on their own conversation (card 1471)
        _dcc = [] if req.get("no_deal_cc") else _deal_participants(task["company_id"], task.get("deal_id") or req.get("deal_id"), email)
        if _dcc:
            req["deal_cc"] = _dcc
            manifest.append(f"deal_cc({len(_dcc)})")
            if task.get("id"):
                db.execute("update tasks set request = request || %s::jsonb where id=%s",
                           (json.dumps({"deal_cc": _dcc}), task["id"]))
    except Exception:  # noqa: BLE001
        pass
    try:   # REAL AVAILABILITY: what we can actually offer, in the recipient's timezone. Code computes
        # it from the merged calendars; the drafter may only pick from this list (owner, 31 Aug 2026).
        # ONLY WHEN A CALL IS RELEVANT (owner, 21 Sep 2026): the slot list rode into EVERY email, so every reply
        # offered times: to Massar, who had just put the decision on hold until October (card 832), and to Emergy,
        # who had only confirmed receipt (card 841). His corrections never landed because the list was always
        # there to be used. The facts decide whether the list is given at all (_call_is_relevant); without
        # it the writer is told plainly that this email proposes no times.
        from . import calendar as _gcal
        _cs = _client_proposed_slot(task, req, email)
        if _cs:
            req["client_slot"] = _cs
            manifest.append("client_slot(free)" if _cs.get("free") else "client_slot(busy)")
        _why = _call_is_relevant(task, req, email)
        # HIS TIMES BEAT THE SLOT LIST (DSO card 1353, 20 Oct 2026): he said "tomorrow 10AM or 2PM, and Thursday at
        # 1PM" and the email offered Wed 10:00 / Thu 14:30 from the calendar, because the writer may "ONLY offer times
        # from that list". Times he names on the card are resolved by code and given INSTEAD of the list; a clash with
        # the calendar is flagged on the card, never a reason to change his time.
        _ot = _owner_times(task) if _why == "owner" else []
        if _ot:
            req["owner_times"] = _ot
            req.pop("availability", None)
            manifest.append(f"owner_times({len(_ot)})")
            _clash = [o["label"] for o in _ot if o.get("clash")]
            if _clash:
                req["card_problem"] = ("Your time clashes with something already on the calendar: "
                                       + "; ".join(_clash) + ". Kept as you said.")
            elif str(req.get("card_problem") or "").startswith("Your time clashes"):
                req.pop("card_problem", None)
            if task.get("id"):
                db.execute("update tasks set request = request || %s::jsonb where id=%s",
                           (json.dumps({"owner_times": _ot, **({"card_problem": req["card_problem"]}
                                                                if req.get("card_problem") else {})}), task["id"]))
        elif _why:
            _tz = (req.get("client_tz") or "").strip() or _tz_for_email(email)
            _av = _gcal.availability_block(tz=_tz)
            if _av:
                req["availability"] = _av
                manifest.append(f"availability({_why})")
        else:
            req["availability"] = _NO_CALL_TIMES
            manifest.append("no_call_times")
    except Exception:  # noqa: BLE001
        pass
    try:   # the media library — REAL portfolio links, so 'share sample work' can never be invented
        _w, _p = deck.library_scope(task["company_id"])     # own films + any borrowed from a sister company
        rows = db.query(
            "select distinct on (cat) cat, title, watch_url, rating from ("
            "  select title, watch_url, rating, views, jsonb_array_elements_text(categories) cat"
            f"  from media_assets where {_w} and coalesce(watch_url,'')<>'' and status='live'"
            "  and privacy in ('public','unlisted')) x "
            "where cat not in ('version-variant','internal-test') "
            "order by cat, rating desc nulls last, views desc nulls last", tuple(_p))
        if rows:   # category-balanced: the BEST film of every genre (a global top-N drowns niche
            # categories — 118 films tie at 7/10, so fashion/beauty never surfaced for a beauty client)
            req["media_library"] = "\n".join(
                f"- {r['title']} [{r['cat']}]: {r['watch_url']}" for r in rows)
            try:   # the category PLAYLISTS are real links too: a reply may share a whole genre (owner, 17 Sep 2026)
                pls = deck.playlists(task["company_id"])
                if pls:
                    req["media_library"] += "\nPLAYLISTS (share one when they want to see more of a kind):\n" + \
                        "\n".join(f"- {p['title']} playlist [{p['category']}]: {p['url']}" for p in pls)
            except Exception:  # noqa: BLE001
                pass
            manifest.append("media_library")
        # A FILM HE NAMES IS ON THE SHELF (13 Oct 2026, card 1186: "include a link to the AI drone show reel", asked
        # twice, never linked). The shelf holds the best film per category, so a named film could be missing from
        # it, and the link guard then strips it. Every film his words on this card name is served with its link.
        _said = " ".join([str(req.get("card_corrections") or ""), _CORRECTION_NOW.get() or "",
                          str(req.get("brief") or "") if req.get("outbound") else ""])
        _named = deck.films_in_text(task["company_id"], _said) if _said.strip() else []
        if _named:
            _nr = db.query("select title, watch_url from media_assets where youtube_video_id = any(%s) and "
                           "coalesce(watch_url,'')<>''", (_named,))
            if _nr:
                req["media_library"] = ("FILMS THE OWNER NAMED FOR THIS EMAIL (include these, with these exact links):\n"
                                        + "\n".join(f"- {r['title']}: {r['watch_url']}" for r in _nr)
                                        + ("\n\n" + req["media_library"] if req.get("media_library") else ""))
                manifest.append("named_films(" + "; ".join(r["title"] for r in _nr)[:200] + ")")
    except Exception:  # noqa: BLE001
        pass
    try:   # stamp the manifest on the card (field-level jsonb_set: no read-modify-write clobber)
        if task.get("id"):
            db.execute("update tasks set request = jsonb_set(request, '{context_manifest}', %s::jsonb) "
                       "where id=%s", (json.dumps(manifest), task["id"]))
    except Exception:  # noqa: BLE001
        pass
    return req


def _deal_for_thread(e: dict, deals: list) -> dict | None:
    """ONE CONTACT, SEVERAL DEALS: the email belongs to the deal its thread was answered on (24 Sep 2026: Mai at MAH
    Gold signed off the final video on the 'LBMA final revised' thread, but MAH Gold has four open deals, so the
    reply was filed on none and the production deal went on sending check-ins). The deal whose own cards carried
    this Gmail thread wins; else the deal whose timeline carries the same subject; else none."""
    try:
        ids = [int(d["id"]) for d in (deals or []) if d.get("id")]
        if not ids:
            return None
        tid = (e.get("thread_id") or "").strip()
        # THE OWNER'S ANSWER WINS (13 Oct 2026): when Cortex had to ask which deal a conversation belongs to, his
        # answer is bound to the thread, so the rest of that conversation files itself.
        for _k in [tid] + re.findall(r"<([^<>\s]+)>", f"{e.get('references') or ''} {e.get('in_reply_to') or ''}"):
            _b = db.setting_get(f"thread_deal:{_k}") if _k else None
            if _b and int(_b) in ids:
                return next((d for d in deals if int(d["id"]) == int(_b)), None)
        # A QUOTE NUMBER NAMES ITS DEAL: SEN-2026-0008 in the subject or body belongs to the deal it was issued on
        _nums = set(re.findall(r"\b[A-Z]{2,4}-\d{4}-\d{4}\b", f"{e.get('subject') or ''} {e.get('body') or ''}"))
        if _nums:
            _hits = [d for d in deals if db.one(
                "select 1 from tasks where deal_id=%s and kind='quotation' and (title ilike any(%s) or "
                "draft ilike any(%s)) limit 1", (int(d["id"]), [f"%{n}%" for n in _nums], [f"%{n}%" for n in _nums]))
                or db.one("select 1 from crm_projects where id=%s and history::text ilike any(%s)",
                          (int(d["id"]), [f"%{n}%" for n in _nums]))]
            if len(_hits) == 1:
                return _hits[0]
        if tid:
            r = db.one("select deal_id from tasks where deal_id = any(%s) and request->'thread'->>'id'=%s "
                       "order by id desc limit 1", (ids, tid))
            if r and r.get("deal_id"):
                return next((d for d in deals if int(d["id"]) == int(r["deal_id"])), None)
        # THE REFERENCES CHAIN IS GLOBAL (1 Oct 2026): a Gmail thread id belongs to one mailbox, so a reply that
        # lands in a different mailbox from the one we last answered in never matches by id. Every earlier message
        # of the conversation is named in its References header: a deal whose cards replied to one of them, or
        # whose timeline logged one of them coming in, owns the reply.
        refs = re.findall(r"<([^<>\s]+)>", f"{e.get('references') or ''} {e.get('in_reply_to') or ''}")
        if refs:
            r = db.one("select deal_id from tasks where deal_id = any(%s) and request->'thread'->>'msg_id' = any(%s) "
                       "order by id desc limit 1", (ids, [f"<{x}>" for x in refs]))
            if r and r.get("deal_id"):
                return next((d for d in deals if int(d["id"]) == int(r["deal_id"])), None)
            low = [x.lower() for x in refs]
            hits = [d for d in deals if db.one(
                "select 1 from crm_projects p, jsonb_array_elements(p.history) ev where p.id=%s and "
                "lower(ev->>'ref') = any(%s) limit 1", (int(d["id"]), low))]
            if len(hits) == 1:
                return hits[0]
        subj = re.sub(r"^(?:(?:re|fwd?|aw)\s*:\s*)+", "", (e.get("subject") or ""), flags=re.I).strip().lower()
        if len(subj) > 6:
            hits = [d for d in deals if db.one(
                "select 1 from crm_projects p, jsonb_array_elements(p.history) ev where p.id=%s and "
                "ev->>'event' like 'email_%%' and lower(ev->>'text') like %s limit 1", (int(d["id"]), f"%{subj[:80]}%"))]
            if len(hits) == 1:
                return hits[0]
    except Exception:  # noqa: BLE001
        return None
    return None


def _hold_scheduled_emails(company_id: int, sender: str, deal_ids: list, why: str) -> list:
    """AN INBOUND PULLS OUR SCHEDULED EMAIL OFF THE CLOCK (owner, 25 Sep 2026). A scheduled email used to fire as
    written even when the person had just written to us, and the new reply repeated it. Every email card scheduled
    to that person, or on one of their deals, comes back to the Inbox as awaiting_approval with the reason on its
    face; the reply to their message is then drafted with the held email in view. Returns the held card ids."""
    held = []
    try:
        rows = db.query("select id, title from tasks where company_id=%s and status='scheduled' and schedule_kind='once' "
                        "and kind in ('email_reply','email_draft','followup') and (lower(request->'inquiry'->>'email')=%s "
                        "or deal_id = any(%s))", (company_id, (sender or "").lower(), [int(d) for d in (deal_ids or [])]))
        for r in rows:
            db.execute("update tasks set status='awaiting_approval', schedule_kind=null, run_at=null, updated_at=now(), "
                       "request = (request - 'approved_send') || %s::jsonb where id=%s and status='scheduled'",
                       (json.dumps({"card_problem": f"Held, not sent: {why}. Send, redraft or dismiss it."}), r["id"]))
            store.log_decision(r["id"], None, "cortex", "held", note=why)
            held.append(r["id"])
        if held:
            notifications.notify(f"Scheduled email held: {why}",
                                 "Card" + ("s " if len(held) > 1 else " ") + ", ".join(f"#{i}" for i in held)
                                 + " came off the clock and are back in your Inbox.",
                                 priority="high", category="approval", company_id=company_id,
                                 target_type="task", target_id=str(held[0]))
    except Exception as _e:  # noqa: BLE001
        print(f"[hold] {type(_e).__name__}: {_e}", flush=True)
    return held


def _pause_or_reschedule_followups(co: dict, deals: list, sender: str, body: str, ref: str = "") -> None:
    """The contact wrote to us -> every armed auto-chase clock on their deals pauses (the ball is now in
    OUR court; it re-arms when our reply sends). If their email STATES a timeframe ('give us a couple of
    weeks', 'ready after Ramadan'), Haiku reads the phrase, CODE stamps the actual date, the clock re-arms
    for then, and a card tells the owner exactly what was decided and from which words. Fail-soft."""
    try:
        armed = [d for d in (deals or []) if d.get("automation") == "auto" and d.get("next_followup")]
        if not armed:
            return
        wait = None
        try:
            out = provider.think_json(
                "An email from a contact we are chasing. Does it STATE when we should next follow up or "
                "check back (e.g. 'give us two weeks', 'we should be ready next month', 'after the summit "
                "in October')? Return JSON {\"wait_days\": <integer days from today, conservative>, "
                "\"quote\": \"<their exact words, under 15 words>\"} — or {\"wait_days\": null} if no "
                "timeframe is stated. Never guess one that is not in the text. Only a timeframe about THIS project, "
                "our proposal or their decision counts: a general notice sent to all suppliers or customers (bank "
                "details, portal changes, policy or holiday notices) states no timeframe for us.",
                body[:2000], model=provider.MODEL_ROUTER, purpose="followup-wait", company=co.get("slug"))
            if isinstance(out, dict) and isinstance(out.get("wait_days"), int) and 0 < out["wait_days"] <= 366:
                wait = out
        except Exception:  # noqa: BLE001
            wait = None
        for d in armed:
            crm.pause_followups(d["id"])
            if wait:
                when = datetime.now(timezone.utc) + timedelta(days=wait["wait_days"])
                crm.resume_followups(d["id"], when)
                # EVERY CLOCK ON THE DEAL MOVES WITH THE CLIENT'S DATE (owner, 17 Sep 2026): BioScience
                # postponed to March 2027, the chase moved to April, but "schedule a call to walk through
                # the proposal" still nudged on Saturday. Cortex's own pending reminders on the deal that fall
                # before the new date move to it; the owner's own reminders are listed, never touched.
                moved = db.query(
                    "update reminders set due_at=%s, snooze_until=null, title = left(title || %s, 400) "
                    "where target_type='deal' and target_id=%s and status in ('pending','snoozed') "
                    "and created_by like 'cortex%%' and due_at < %s returning id, title",
                    (when, f" [moved with the client's timeframe: \"{(wait.get('quote') or '')[:60]}\"]",
                     str(d["id"]), when))
                theirs = db.query("select id, title from reminders where target_type='deal' and target_id=%s and "
                                  "status in ('pending','snoozed') and created_by not like 'cortex%%' and due_at < %s",
                                  (str(d["id"]), when))
                if moved:
                    pipeline.log_deal(d["id"], "note", f"Client timeframe \"{wait.get('quote') or ''}\": chase and "
                                      f"{len(moved)} pending reminder(s) moved to {when.strftime('%d %b %Y')}: "
                                      + "; ".join(r["title"][:70] for r in moved), ref=f"moved:{ref}" if ref else "")
                notifications.notify(
                    f"Follow-up on '{d['title']}' rescheduled to {when.strftime('%d %b %Y')} — they said "
                    f"“{wait.get('quote') or 'a timeframe'}”. Adjust on the deal if that's wrong."
                    + (f" {len(moved)} pending reminder(s) on the deal moved with it." if moved else "")
                    + ((" Yours to decide: " + "; ".join(r["title"][:60] for r in theirs)) if theirs else ""),
                    "Follow-up cadence", category="reminder", company_id=co["id"],
                    target_type="deal", target_id=str(d["id"]),
                    # the manual backfill reaches here without the inbox claim: one notice per email even then
                    dedup_key=f"reschedule:{d['id']}:{ref}" if ref else None)
            else:
                # SILENT. A client replying and the chase clock stopping is the system working exactly as
                # designed: nothing is owed, nothing is decided, and the reply draft is already in the
                # Inbox saying far more than this would (owner, 4 Sep 2026). The RESCHEDULE above still
                # speaks, because a date moved on THEIR words is a fact he may want to correct.
                print(f"[cadence] deal {d['id']} paused: {sender} replied", flush=True)
    except Exception:  # noqa: BLE001 — cadence bookkeeping must never block the reply draft
        pass


_ACK_ASK = re.compile(r"(confirm|acknowledge)\s+(?:the\s+)?(receipt|your\s+participation|participation|your\s+interest)", re.I)


def _answers_newsletter(co: dict, e: dict) -> bool:
    """True when this email replies to one of our newsletter issues: its In-Reply-To / References carry a Message-Id
    from the company's newsletter send domain (news.sensa.digital)."""
    try:
        from . import newsletter as _nl
        dom = (_nl.send_domain(co["id"]) or "").lower()
        refs = f"{e.get('in_reply_to') or ''} {e.get('references') or ''}".lower()
        return bool(dom) and ("@" + dom) in refs
    except Exception:  # noqa: BLE001
        return False


def _draft_direct_reply(co: dict, e: dict, cls: dict, rt_key: str | None, address: str | None,
                        ack_only: bool = False) -> None:
    """A substantive lead/client/finance email sent DIRECTLY to a monitored mailbox -> draft the reply as an
    approval card, from the mailbox that received it. Skips thin mail (a signature and nothing else). If the
    sender already has an OPEN reply card, the new email SUPERSEDES it: the card is updated with the latest
    message and redrafted — a fresh mail from them must never be silently swallowed (bit MAH Gold, Aug 2026)."""
    try:
        sender = (e.get("email") or "").strip()
        body = (e.get("body") or e.get("snippet") or "").strip()
        if not sender:
            return
        dup = db.one("select id, request from tasks where company_id=%s and kind='email_reply' and "
                     "status in ('new','drafting','awaiting_approval','awaiting_correction') and "
                     "lower(request->'inquiry'->>'email')=lower(%s) limit 1", (co["id"], sender))
        deals = crm.active_deals_for_email(sender, co.get("slug"))
        # machine-generated mail (bills, notifications, anything bulk/no-reply) never gets a drafted
        # reply UNLESS the sender is on an active deal (a real counterpart whose system mailed us).
        local = sender.split("@")[0].lower()
        # AN AUTO-REPLY IS NEVER ANSWERED, BUT IT IS READ. "I no longer work here, write to X" is the
        # most important thing that can come back off a chase, and discarding the whole class threw it
        # away (Tim Piper on the ITC payment chase, 1 Sep 2026). Records + repoints, never drafts.
        try:
            from . import autoreply
            if autoreply.is_auto(e):
                autoreply.handle(e, co, deals)
                return
        except Exception as _ae:  # noqa: BLE001 — never let this stop ordinary mail
            print(f"[autoreply] {type(_ae).__name__}: {_ae}", flush=True)
            return
        robot = e.get("auto_marker") or re.match(
            r"^(no[-._]?reply|do[-._]?not[-._]?reply|notifications?|alerts?|mailer|bounce|newsletter|"
            r"customer[-._]?care|billing|statements?)($|[.+_-])", local)
        if robot and not deals:
            return
        deal = deals[0] if len(deals) == 1 else _deal_for_thread(e, deals)   # unambiguous, or by its thread
        # THEY WROTE TO US: closing rhythm, chase pause or their stated date, scheduled emails held, the message and
        # its deadlines on the deal. One handler for every channel (events.py, audit step 2c), and it runs for a
        # short reply too: "Thanks, will review" used to return before any of this, so the chase went out anyway.
        from . import events
        events.they_wrote(co, e, deals)
        if len(body) < 40:
            return          # too thin to draft a reply to; the deal has still heard it
        # PROJECT correspondence (deal already in delivery) drafts on the company's general email-handling
        # skill (+ its related project skills' rules), not the sales lane — that is where project-management
        # behaviour gets trained. Opportunity-stage and no-deal mail stays on sales-first-response.
        in_delivery = bool(deal and deal.get("stage") in _DELIVERY_STAGES)
        # FIRST REPLY OR NOT IS A FACT (13 Oct 2026): only someone we have never written to gets the first-response
        # lane; anyone we are already talking to is a sales conversation in progress (sales-followup).
        _lane = "email-handling" if in_delivery else ("sales-followup" if _we_wrote_to(co["id"], sender, deals)
                                                      else "sales-first-response")
        skill = store.get_skill_by_key(co["id"], _lane) or store.get_skill_by_key(co["id"], "sales-first-response")
        if not skill:
            return
        subj = (e.get("subject") or "").strip()
        is_thread = subj.lower().startswith(("re:", "fwd:", "fw:"))
        inq = {"name": e.get("name") or "", "email": sender, "subject": subj or "your email",
               "message": body[:4000]}
        what = {"lead": "a direct enquiry", "client": "an email from an existing client",
                "finance": "a finance/billing email"}.get(cls["category"], "an email")
        brief = (f"This is {what} sent directly to {address or 'our'} mailbox. Read it and draft our reply "
                 f"in the company voice, addressing exactly what they said.")
        if ack_only:
            brief = ("TENDER ACKNOWLEDGEMENT ONLY: this is a tender invitation that asks us to confirm receipt and "
                     "participation. Write a short reply that confirms receipt, confirms we will participate and "
                     "submit by the stated closing date, and asks for any document the invitation says is attached "
                     "but is not. No pitch, no prices, no proposal content, no call offer.")
        if deal:
            brief += (f" CONTEXT: this sender belongs to the ACTIVE project/deal '{deal['title']}' "
                      f"(stage: {deal['stage']}). Reply as their project contact, consistent with that work; "
                      "do not treat them as a new lead.")
            try:   # the deal's timeline rides the brief, so the draft knows the whole flow so far
                _tl = pipeline.deal_context(deal["id"])
                if _tl:
                    brief += "\n\n" + _tl
            except Exception:  # noqa: BLE001
                pass
            try:   # pipeline loop: log the inbound + catch stated client deadlines (once per message)
                # keyed on the SENDER's Message-Id, not the per-mailbox Gmail id: the same email in
                # three of our mailboxes is one message, and used to be counted three times.
                _gid = gmail.mail_ref(e)
                if not _gid or not db.one(
                        "select 1 from tasks where company_id=%s and (request->>'mail_ref'=%s "
                        "or request->>'gmail_id'=%s) limit 1", (co["id"], _gid, _gid)):
                    pipeline.record_inbound(e, deal, co)
            except Exception:  # noqa: BLE001
                pass
        elif len(deals) > 1:
            names = "; ".join(f"'{d['title']}' (stage: {d['stage']})" for d in deals)
            brief += (f" CONTEXT: this sender's company has SEVERAL active projects with us: {names}. "
                      "Read their email to tell which one this thread is about and reply as their project "
                      "contact for THAT project; do not treat them as a new lead and do not mix projects up.")
        if cls["category"] == "finance":
            brief += (" This is a MONEY matter: acknowledge precisely, commit to nothing financial without "
                      "the owner, and never state amounts that are not in the email itself.")
        # The CATCH-ALL mailbox (hello@ etc.) never sends: replies to mail it received route through the
        # company's send mailbox + reply_from person (their token, their signature). Personal mailboxes
        # (gino@/rashad@/ayresh@) still reply as themselves.
        catchall = ((address or "").lower() == (INBOXES.get(co.get("slug"), "") or "").lower()
                    and not (profile.get(co["id"]) or {}).get("inbox_sends"))
        from_email = None if catchall else address
        mailbox_rt = None if catchall else rt_key
        # HIGH-VALUE ROUTING (config lives in the company profile; the CONDITION is code, because a
        # threshold check is a must-be-real computation): an opportunity whose deal value meets
        # data.high_value_threshold drafts FROM data.high_value_from — the Director handles it
        # personally — with data.high_value_cc copied on the send (applied in _email_envelope).
        hv = False
        try:
            _prof = profile.get(co["id"]) or {}
            _hvt = float(_prof.get("high_value_threshold") or 0)
            _hvf = (_prof.get("high_value_from") or "").strip().lower()
            if _hvt and _hvf and deal and float(deal.get("value") or 0) >= _hvt:
                hv = True
                from_email, mailbox_rt = _hvf, _rt_for_sender(co, _hvf)
        except Exception:  # noqa: BLE001
            hv = False
        # THREAD-STICKY SENDER: a conversation someone on the team is already having stays THEIRS.
        # Whoever we last sent to this contact AS is who replies — never silently switched to the
        # company default mid-thread (a Rashad<->client thread must not flip to Gino).
        if is_thread:
            last = db.one("select d.snapshot->>'from' f from decisions d join tasks t on t.id=d.task_id "
                          "where t.company_id=%s and d.action='send' and lower(d.snapshot->>'to')=lower(%s) "
                          "and d.snapshot->>'from' is not null order by d.id desc limit 1",
                          (co["id"], sender))
            lf = ((last or {}).get("f") or "").strip().lower()
            if lf and lf != (from_email or "").lower():
                from_email, mailbox_rt = lf, _rt_for_sender(co, lf)
        # THE TO LINE DECIDES WHOSE REPLY IT IS, not whose mailbox held the copy. Every team member is
        # cc'd on everything, so a client writing TO Gino lands in Rashad's inbox too, and "personal
        # mailboxes reply as themselves" made Rashad the sender of a reply to an email addressed to Gino
        # (card 545, Antoni Entertainment, 10 Sep 2026). When the mailbox being swept is NOT on the To
        # line and exactly one of our people IS, the reply is theirs, from their own mailbox. A header
        # fact, never a judgement. High-value routing (the owner's own config) still outranks it.
        if not catchall and not hv:
            _s = _addressed_person(co, e, address)
            if _s:
                from_email, mailbox_rt = _s["email"], _s["rt_key"]
        # A REPLY TO OUR NEWSLETTER IS ANSWERED BY ITS AUTHOR (owner, 5 Nov 2026, card 1648): John DiBartolo answered
        # the Open Your Eyes issue, which Rashad signs; it reached hello@ and Gino's copy claimed it, so the reply was
        # drafted as Gino. A header fact: the email answers a message from our newsletter domain. Profile
        # `newsletter_replies_from` names who answers, else `reply_from`.
        if not hv and _answers_newsletter(co, e):
            _p = profile.get(co["id"]) or {}
            _nf = (_p.get("newsletter_replies_from") or _p.get("reply_from") or "").strip().lower()
            if _nf and _rt_for_sender(co, _nf):
                from_email, mailbox_rt = _nf, _rt_for_sender(co, _nf)
        req = {"brief": brief, "inquiry": inq, "category": cls.get("category") or "",
               "from_email": from_email, "mailbox_rt": mailbox_rt,
               "gmail_id": e.get("gmail_id") or "",   # this mailbox's copy (attachments are fetched by it)
               "mail_ref": gmail.mail_ref(e)}         # the message itself -> what every dedup keys on
        if hv:
            req["high_value"] = True
            _hvd = _prof.get("high_value_attach_doc")   # RFP-class first contact: the company profile rides along
            if _hvd and not is_thread:
                _doc = db.one("select id, filename, mime, size from company_documents where id=%s", (int(_hvd),))
                if _doc:
                    req["attach_docs"] = [dict(_doc)]
        atts = _inbound_att_refs(e, rt_key, _inbox_client_company(co.get("slug")))
        if atts:
            req["inbound_attachments"] = atts
            req["brief"] += (" Their email includes attachment(s): "
                             + ", ".join(a["filename"] or a["mime"] for a in atts)
                             + " — they are provided to you; READ them before drafting and address their content.")
        if is_thread:
            req["thread_reply"] = True          # continuation: natural reply, no reference box
        if deal:
            req["deal_id"] = deal["id"]
        if e.get("thread_id"):                  # reply ON their Gmail thread, not a fresh conversation
            # threadIds are mailbox-local: when the reply routes through the send mailbox instead of the
            # catch-all that received it, thread by the global reply headers only
            req["thread_cc"] = _thread_participants(e, e.get("email") or "")
            req["thread"] = {"id": "" if catchall else e["thread_id"], "msg_id": e.get("msg_id") or "",
                             "references": e.get("references") or ""}
        # a NEW lead with no deal: qualify + auto-create the Opportunity, same as the enquiry lane —
        # "it definitely is an opportunity" should never depend on which door the email came through.
        if cls["category"] == "lead" and not deals and not dup:
            try:
                sug = qualify_suggest(co, inq)
                if sug and sug.get("verdict") == "qualified":
                    db.setting_set(f"qual:{co['id']}:{sender.lower()}", sug)
                    db.setting_set(f"qual:email:{sender.lower()}", {**sug, "company_id": co["id"]})
                    opp = crm.auto_opportunity(sender, co.get("slug"), sug, inq)
                    if opp:
                        req["deal_id"] = opp["id"]
                        _notify_new_opportunity(co, opp, "auto-qualified from direct email")
                        _start_touch(co, opp["id"], sender, inq, [e.get("body") or ""], "Email enquiry")
                    elif sug.get("confidence") == "high" and not crm.active_deals_for_email(sender, co.get("slug")):
                        notifications.notify(
                            f"Qualified lead, no opportunity: {inq.get('name') or sender}",
                            f"{sender} qualified with high confidence ({(sug.get('reason') or '')[:160]}) but no "
                            "opportunity could be created. Open one from the contact or ask Talk.",
                            priority="high", category="lead", company_id=co.get("id"),
                            dedup_key=f"qualified-no-opp:{sender.lower()}")
            except Exception as _qe:  # noqa: BLE001 — qualification is best-effort; the reply card must exist regardless
                print(f"[qualify] {sender}: {type(_qe).__name__}: {_qe}", flush=True)
        if req.get("deal_id") and atts:   # the client's documents live on the deal, not only on this reply
            try:
                _file_inbound_attachments(co, e, int(req["deal_id"]), rt_key, _inbox_client_company(co.get("slug")))
            except Exception as _fe:  # noqa: BLE001
                print(f"[deal-doc] {type(_fe).__name__}: {_fe}", flush=True)
        # RE-CHECK the open-card state at WRITE time: qualification, attachment refs and the sticky-sender
        # lookup above can take many seconds, and the same email lands in several team mailboxes — a sibling
        # copy may have written a card in that gap (bit Sunwoo/ECBD: cards #358+#359, 2026-08-27).
        dup = db.one("select id, request from tasks where company_id=%s and kind='email_reply' and "
                     "status in ('new','drafting','awaiting_approval','awaiting_correction') and "
                     "lower(request->'inquiry'->>'email')=lower(%s) order by id desc limit 1",
                     (co["id"], sender))
        if dup:
            norm = lambda s: re.sub(r"\s+", " ", s or "").strip()[:600]   # noqa: E731
            if norm(((dup.get("request") or {}).get("inquiry") or {}).get("message")) == norm(inq["message"]):
                return                          # same email, another team mailbox's copy — keep the first card
        # ONE CONVERSATION, ONE DRAFT: create_card folds this into the person's waiting draft on the same conversation
        # (reply OR outbound, waiting or queued; conversation.absorb), or opens it as its own conversation
        store.create_card(co["id"], skill["id"], "email_reply", req, contact=sender)
    except Exception as ex:  # noqa: BLE001 — NEVER silent (audit: a swallowed failure here loses a client
        # email forever once it is marked seen). Alert + tell the caller NOT to mark it seen, so it retries.
        try:
            tg.send(f"(reply-card failed for {e.get('email')}: {str(ex)[:120]} — will retry next sweep)")
        except Exception:  # noqa: BLE001
            pass
        return False
    return True


_MAIL_CLAIMS_SCHEMA = """
create table if not exists inbox_mail_claims (
  company_id bigint not null,
  mail_ref   text not null,            -- gmail.mail_ref: the sender's Message-Id, the same in every mailbox
  gmail_id   text not null,            -- the mailbox copy that claimed it (only that copy may retry)
  claimed_at timestamptz not null default now(),
  primary key (company_id, mail_ref)
);
alter table inbox_mail_claims add column if not exists handler text not null default 'inbox';
"""
_mail_claims_ready = False


_FWD_MARK = re.compile(r"^-{3,}\s*(?:Forwarded message|Original Message)\s*-{3,}\s*$|^Begin forwarded message:", re.I | re.M)
_FWD_FROM = re.compile(r"^\s*\*?From:\*?\s*(?:\"?([^\"<\n]*?)\"?\s*)?<?([\w.+-]+@[\w-]+(?:\.[\w-]+)+)>?", re.I | re.M)
_FWD_SUBJ = re.compile(r"^\s*\*?Subject:\*?\s*(.+)$", re.I | re.M)


def _forwarded_original(e: dict) -> dict | None:
    """The email inside a forward: {email, name, subject, body, ...} with the forwarder's own note kept as context,
    or None when this is not a forward of someone's email. The reply goes to the original sender as a fresh email
    (the forward's thread is ours, internal), and the claim keeps the forward's own ids so it is handled once."""
    body = e.get("body") or ""
    m = _FWD_MARK.search(body)
    if not m:
        return None
    head, rest = body[:m.start()].strip(), body[m.end():]
    f = _FWD_FROM.search(rest[:1500])
    if not f:
        return None
    s = _FWD_SUBJ.search(rest[:1500])
    # the original's body starts after its header block (the first blank line after the From/Subject lines)
    after = rest[max(f.end(), s.end() if s else 0):]
    split = re.search(r"\n\s*\n", after)
    orig = (after[split.end():] if split else after).strip()
    who = (e.get("name") or e.get("email") or "a colleague")
    return {**e, "email": f.group(2).lower(), "name": (f.group(1) or "").strip(),
            "subject": (s.group(1).strip() if s else re.sub(r"^(?:fwd?|fw)\s*:\s*", "", e.get("subject") or "", flags=re.I)),
            "body": (f"[Forwarded to us by {who}" + (f", who wrote: {head[:600]}" if head else "") + "]\n\n" + orig)[:12000],
            "snippet": orig[:200], "thread_id": "", "references": "", "in_reply_to": "",
            "forwarded_by": e.get("email") or ""}


def _seen_original(company_id: int, fw: dict) -> bool:
    """Did the forwarded email already reach us directly? Same sender and subject on a card or on a deal timeline in
    the last 45 days. Then the forward is the team passing it round for information, not news."""
    subj = re.sub(r"^(?:(?:re|fwd?|fw|aw)\s*:\s*)+", "", fw.get("subject") or "", flags=re.I).strip().lower()[:80]
    if not subj:
        return False
    return bool(db.one(
        "select 1 from tasks where company_id=%s and lower(request->'inquiry'->>'email')=%s and created_at > now()-interval "
        "'45 days' and lower(coalesce(request->'inquiry'->>'subject','')) like %s limit 1",
        (company_id, fw.get("email"), f"%{subj}%")) or db.one(
        "select 1 from crm_projects p, jsonb_array_elements(p.history) ev where ev->>'event' in ('email_in','tender') and "
        "lower(ev->>'text') like %s and lower(ev->>'text') like %s limit 1", (f"%{fw.get('email')}%", f"%{subj[:60]}%")))


def _claim_mail(company_id, ref: str, gid: str, handler: str = "inbox") -> bool:
    """ONE EMAIL, ONE HANDLING (14 Sep 2026). The team is cc'd on everything, so one client email sits in
    several of our mailboxes and every mailbox's sweep met it again. Guards were added one step at a time
    (the timeline 4 Sep, cards and tender notices 7 Sep) and each step without one repeated: HONOR's reply
    re-set deal 119's chase clock and raised the same reschedule notice three times. The first copy now
    CLAIMS the message by its Message-Id before anything runs, atomically (insert or nothing), so two
    sweeps can never both win. True = this copy handles it (first seen, or the claimant retrying)."""
    global _mail_claims_ready
    if not ref:
        return True
    if not _mail_claims_ready:
        with db.connect() as c:
            c.execute(_MAIL_CLAIMS_SCHEMA)
        _mail_claims_ready = True
    for _ in range(2):   # a claim released between the insert and the read is simply claimed again
        if db.execute("insert into inbox_mail_claims (company_id, mail_ref, gmail_id, handler) values (%s,%s,%s,%s) "
                      "on conflict (company_id, mail_ref) do nothing returning gmail_id",
                      (company_id, ref, gid or "", handler)):
            return True
        held = db.one("select gmail_id, handler from inbox_mail_claims where company_id=%s and mail_ref=%s",
                      (company_id, ref))
        if held:
            # ONLY THE SAME SWEEP RETRIES ITS OWN CLAIM (14 Oct 2026): the reply sweep read the same mailbox copy as the
            # inbox sweep, passed as "the claimant retrying", and Alex's one email became cards 1222 and 1223
            return held["gmail_id"] == (gid or "") and (held.get("handler") or "inbox") == handler
    return False


def _release_mail(company_id, ref: str, gid: str) -> None:
    """A claimant that failed lets go, so the next copy (or its own retry) handles the email: never lost."""
    if ref:
        db.execute("delete from inbox_mail_claims where company_id=%s and mail_ref=%s and gmail_id=%s",
                   (company_id, ref, gid or ""))


def _carded_by_other_company(co: dict, ref: str, sender: str) -> bool:
    """ONE EMAIL, ONE COMPANY (15 Sep 2026). _claim_mail is per company, so an email bcc'd to Sensa AND Sky
    Vision was carded by both: two replies from two businesses to one message (Jump's phishing RFP, cards
    680 + 681). When another of our companies already holds a reply card for this exact message, this copy
    stops, unless THIS company has an open deal with the sender and that one does not (then it is ours).
    Keyed on a CARD, not a claim: a company that looked at the email and decided no reply was needed must
    never swallow it for the company it was really meant for."""
    if not ref:
        return False
    other = db.one("select company_id from tasks where kind='email_reply' and company_id<>%s and "
                   "request->>'mail_ref'=%s order by id limit 1", (co["id"], ref))
    if not other:
        return False

    def _deal(slug) -> bool:
        try:
            return bool(slug and (crm.open_deal_for_email(sender, slug) or crm.open_deal_for_domain(sender, slug)))
        except Exception:  # noqa: BLE001
            return False
    return not (_deal(co.get("slug")) and not _deal((store.get_company(other["company_id"]) or {}).get("slug")))


def _phishing(e: dict, rt_key: str | None, client: str | None) -> dict | None:
    """phishing.check with our own domains excluded; never lets a failed check stop ordinary mail."""
    try:
        ours = {phishing.base_domain(a.split("@")[-1]) for a in INBOXES.values() if a and "@" in a}
        return phishing.check(e, rt_key, client, ours)
    except Exception as ex:  # noqa: BLE001
        print(f"[phishing] {type(ex).__name__}: {ex}", flush=True)
        return None


def _flag_phishing(co: dict, e: dict, ph: dict) -> None:
    """Suspected phishing: no reply, no opportunity, no card. The owner is warned once per email (every
    mailbox copy coalesces on the Message-Id) and the contact's history says why."""
    sender = e.get("email") or ""
    subj = (e.get("subject") or "(no subject)")[:120]
    why = "; ".join(ph.get("reasons") or [])
    try:
        notifications.notify(
            f"Suspected phishing from {sender}: no reply drafted",
            f"'{subj}'. {why[:1].upper() + why[1:]}. Don't open the link or sign in anywhere. If this is a real "
            "contact, their mailbox has probably been hacked: tell them by phone, not by email. If it turns out "
            "to be genuine, ask Talk to draft the reply.",
            priority="critical", category="security", company_id=co.get("id"),
            dedup_key=f"phish:{gmail.mail_ref(e)}")
    except Exception:  # noqa: BLE001
        pass
    try:
        crm.log_event(sender, "phishing", f"Suspected phishing ({co.get('name')}): '{subj}'. {why}")
    except Exception:  # noqa: BLE001
        pass


def poll_inbox(company_slug: str = "tabscanner", rt_key: str = "gmail_refresh_token",
               days: int = 2, limit: int = 40, commit: bool = True, company: str | None = None,
               address: str | None = None) -> dict:
    """Read a company's catch-all inbox (non-form mail; form notifications are handled by poll_inquiries),
    classify each email on the sales-triage skill, and route the meaningful ones into the CRM. Deduped per
    mailbox. commit=False is a dry run (classify + report, no CRM writes)."""
    co = store.get_company_by_slug(company_slug)
    if company is None:
        company = _inbox_client_company(company_slug)   # the OAuth client that minted this inbox's token
    if not co or not db.setting_get(rt_key):
        return {"processed": 0, "results": [], "reason": "no company / inbox not connected"}
    # The website-form NOTIFICATION is poll_inquiries' job, but a client's REPLY on that thread is ordinary mail:
    # the old query dropped every subject containing "New enquiry from", so "Re: New enquiry from Bohdan Bilych"
    # (SFORS pausing the hero video, 21 Sep 2026) never reached the deal. The notification is skipped in code below.
    q = f'in:inbox newer_than:{days}d'
    own_domain = INBOXES.get(company_slug, "").split("@")[-1].lower()
    intl = _internal_index()                       # own/burner domains + internal roster + test group
    key = f"inbox_processed:{company_slug}"
    seen_list = list(db.setting_get(key) or []); seen = set(seen_list)
    emails = gmail.list_recent(days=days, limit=limit, rt_key=rt_key, q=q, skip=seen, company=company)
    results, added = [], 0
    for e in emails:
        gid = e.get("gmail_id")
        if not gid or gid in seen:
            continue
        if re.match(r"\s*new enquiry from\b", e.get("subject") or "", re.I):   # the form notification itself
            if commit:
                seen.add(gid)
            continue
        if _is_internal(e.get("email"), own_domain, intl):   # our own / internal address: never classify or CRM
            # FORWARD TO CORTEX = DEAL WITH THIS (owner, 13 Oct 2026: Ayresh forwarded Wasl's RFQ and nothing
            # happened, because mail from the team is ignored). A forward from one of us of an email from OUTSIDE is
            # handled as that outside email: classified, captured, opportunity, card, exactly like a direct one.
            _fw = _forwarded_original(e)
            if _fw and _seen_original(co["id"], _fw):
                _fw = None      # an FYI forward of mail we already handled: never a second card for it
            if _fw and not _is_internal(_fw["email"], own_domain, intl):
                print(f"[forward] {e.get('email')} forwarded {_fw['email']}: {(_fw['subject'] or '')[:60]}", flush=True)
                e = _fw
            else:
                if commit:
                    seen.add(gid)
                results.append({"from": e.get("email"), "subject": (e.get("subject") or "")[:60],
                                "category": "internal", "to_crm": False, "reason": "own/internal address"})
                continue
        if _belongs_to_other_company(e, company_slug):   # another brand's conversation (aliased mailboxes)
            if commit:
                seen.add(gid)
            results.append({"from": e.get("email"), "subject": (e.get("subject") or "")[:60],
                            "category": "other-company", "to_crm": False,
                            "reason": "addressed to another of our companies"})
            continue
        if _is_unsubscribe_request(e):
            # DETERMINISTIC (13 Sep 2026): "unsubscribe / remove me / stop sending" is an opt-out, not a lead.
            # Code sets newsletter_opt_out on that address across the CRM, no reply is drafted, the classifier
            # never sees it. Needed because the first 1,900 HBMSU emails carried a dead unsubscribe link.
            if commit:
                seen.add(gid)
                try:
                    _apply_unsubscribe(e, company_slug)
                except Exception as _ue:  # noqa: BLE001
                    tg.send(f"(unsubscribe handling hiccup [{company_slug}]: {_ue})")
            results.append({"from": e.get("email"), "subject": (e.get("subject") or "")[:60],
                            "category": "unsubscribe", "to_crm": False, "reason": "opt-out request, applied"})
            continue
        # ONE EMAIL, ONE HANDLING: another mailbox's copy of an email already handled is marked seen here and
        # goes no further, so classification, the CRM, the chase clock, the timeline and the reply card run
        # once per email however many of our mailboxes it reached (see _claim_mail).
        mref = gmail.mail_ref(e)
        if commit and not _claim_mail(co["id"], mref, gid):
            seen.add(gid)
            results.append({"from": e.get("email"), "subject": (e.get("subject") or "")[:60],
                            "category": "duplicate", "to_crm": False,
                            "reason": "same email, already handled from another mailbox"})
            continue
        if commit and _carded_by_other_company(co, mref, e.get("email") or ""):   # ONE EMAIL, ONE COMPANY
            seen.add(gid)
            results.append({"from": e.get("email"), "subject": (e.get("subject") or "")[:60],
                            "category": "duplicate", "to_crm": False,
                            "reason": "same email, already carded by another of our companies"})
            continue
        # PHISHING stops the reply before anything reads the email as a brief (see phishing.py)
        _ph = _phishing(e, rt_key, company) if commit else None
        if _ph:
            seen.add(gid)
            _flag_phishing(co, e, _ph)
            results.append({"from": e.get("email"), "subject": (e.get("subject") or "")[:60],
                            "category": "phishing", "to_crm": False,
                            "reason": "suspected phishing: " + _ph["reasons"][0]})
            continue
        cls = classify_email(co, e)
        # DETERMINISTIC client override: a sender on an ACTIVE deal/project is project correspondence,
        # whatever label the model picked (Haiku filed a MAH Gold project brief as 'support' -> no draft,
        # Aug 2026). Code decides from the CRM; the model only labels what the CRM doesn't know.
        if cls["category"] not in ("client", "lead", "finance") and e.get("email"):
            try:
                if crm.open_deal_for_email(e["email"], company_slug) or \
                        crm.open_deal_for_domain(e["email"], company_slug):
                    cls = {**cls, "category": "client", "to_crm": True,
                           "reason": "active deal/project in CRM (deterministic override)"}
            except Exception:  # noqa: BLE001 — a CRM hiccup must never break classification
                pass
        if commit:
            # AN AUTO-REPLY IS READ WHOEVER SENDS IT (audit step 2e tidy-up): "I have left, write to X" was only
            # reached inside _draft_direct_reply, so one classified 'automated' from someone not on a deal was lost.
            try:
                from . import autoreply
                if autoreply.is_auto(e):
                    autoreply.handle(e, co, crm.active_deals_for_email(e.get("email") or "", company_slug))
                    seen.add(gid)
                    results.append({"from": e.get("email"), "subject": (e.get("subject") or "")[:60],
                                    "category": "automated", "to_crm": False, "reason": "auto-reply, read not answered"})
                    continue
            except Exception as _ae:  # noqa: BLE001
                print(f"[autoreply] {type(_ae).__name__}: {_ae}", flush=True)
        if commit and policy.portal_invitation(e):
            # A BUYER'S PORTAL INVITATION IS A LEAD ON THE TENDER PATH (13 Oct 2026, Wasl RFQ 2026_1170 filed as
            # "vendor"): no reply is drafted (it is bid through the portal); the scope check decides whether it is
            # work we would bid for, and if so it becomes a tracked opportunity with its closing reminder.
            cls = {**cls, "category": "lead", "to_crm": True, "reason": "invitation to bid through the buyer's portal"}
            try:
                crm.add_inbound_contact({"email": e.get("email"), "name": e.get("name")}, company_slug, "lead",
                                        stage="Engaged", newsletter=False, summary=cls.get("summary"),
                                        market=cls.get("market"))
            except Exception:  # noqa: BLE001
                pass
            _flag_skipped_opportunity(co, e, "an invitation to bid through the buyer's portal", rt_key=rt_key,
                                      client=company)
            seen.add(gid)
            results.append({"from": e.get("email"), "subject": (e.get("subject") or "")[:60], **cls})
            continue
        def _record_contact() -> None:
            nonlocal added
            if not (cls["to_crm"] and e.get("email")):
                return
            stage = "Engaged" if cls["category"] in ("lead", "partner", "support") else "Cold"
            try:
                st, _ = crm.add_inbound_contact({"email": e["email"], "name": e["name"]},
                                                company_slug, cls["category"], stage=stage,
                                                newsletter=cls["category"] in _INBOX_NEWSLETTER,
                                                summary=cls.get("summary"), market=cls.get("market"))
                if st == "added":
                    added += 1
            except Exception:  # noqa: BLE001
                pass

        card_ok = True
        if commit and cls["category"] in policy.card_categories(co):
            # NO-DRAFT POLICY: the owner's own rules can say a kind of message never gets a drafted
            # reply (support handled by Ben, etc.). That decision belongs HERE - a rule on the drafting
            # skill can never stop a card that already exists, which is why it kept being ignored.
            _cdeals = []
            try:   # the person's deals, else a colleague's at the same client (Mike Enting was not on deal 108)
                _cdeals = crm.active_deals_for_email(e.get("email") or "", company_slug) if e.get("email") else []
                if not _cdeals and e.get("email"):
                    _dd = crm.open_deal_for_domain(e["email"], company_slug)
                    _cdeals = [_dd] if _dd else []
            except Exception:  # noqa: BLE001
                _cdeals = []
            _skip = policy.should_skip(co, e, own_domain=own_domain,
                                       deal=(_cdeals[0] if _cdeals else None))
            if _skip:
                # SKIPPING THE REPLY NEVER SKIPS THE PERSON. This branch used to mark the mail seen and
                # move on BEFORE the CRM step below, so a correctly-skipped supplier blast also erased
                # the sender: Massar's RFP arrived by BCC, was rightly not replied to, and the prospect
                # never reached the CRM (9 Sep 2026).
                _record_contact()
                # A CLIENT'S EMAIL WITH NO DRAFT IS STILL ON THE DEAL AND IN FRONT OF THE OWNER (8 Oct 2026). Franco at
                # Sampras HK (recurring deal 60) wrote to Rashad about stability problems and newer AI competitors, with
                # Ben copied; the "support emails are Ben's" rule matched it and the message vanished: no card, nothing on
                # the deal, no notice. A skipped email from someone on an active deal is now logged on that deal and the
                # owner is told once, naming the rule that held the draft.
                try:
                    # a tender deal is bid through its portal: its circulars are not unanswered client mail
                    _sk_deals = [d for d in (_cdeals or []) if not str(d.get("title") or "").startswith("Tender:")]
                    if _sk_deals:
                        _sd = _sk_deals[0] if len(_sk_deals) == 1 else (_deal_for_thread(e, _sk_deals) or _sk_deals[0])
                        _snip = re.sub(r"\s+", " ", e.get("body") or e.get("snippet") or "")[:220]
                        from . import events
                        events.they_wrote(co, e, _sk_deals)       # pause, hold, log + deadlines: same as any reply
                        pipeline.log_deal(int(_sd["id"]), "note", f"No reply drafted to {e.get('email')} "
                                          f"({(e.get('subject') or '(no subject)')[:80]}): {_skip['reason']}.")
                        # A CALENDAR INVITE OR AN AUTOMATED MESSAGE NEEDS NO REPLY, SO NO NOTICE (14 Oct 2026: Farheen's
                        # invitation and its update raised two "Not drafted" notices); a real email notifies once a day
                        if not (_no_reply_mail(e) or _skip.get("by_address") or _skip.get("copied")):   # support's / copied mail: on the deal only
                            notifications.notify(
                                f"Not drafted: {e.get('name') or e.get('email')} ({(e.get('subject') or '')[:60]})",
                                f"An email from a client on '{_sd['title']}' got no draft because of the rule: {_skip['reason']}. "
                                f"It is on the deal's timeline. If it needs your reply, ask Talk to draft one.",
                                priority="high", category="client", company_id=co.get("id"),
                                target_type="deal", target_id=str(_sd["id"]),
                                dedup_key=f"skipped-client:{_sd['id']}:{datetime.now(timezone.utc).date().isoformat()}")
                except Exception as _ske:  # noqa: BLE001
                    print(f"[skip-log] {type(_ske).__name__}: {_ske}", flush=True)
                results.append({"from": e.get("email"), "subject": (e.get("subject") or "")[:60],
                                "category": cls["category"], "to_crm": cls.get("to_crm"),
                                "reason": f"no draft - {_skip['reason']}"})
                if not _cdeals and not _skip.get("copied"):   # A CLIENT'S OWN EMAIL IS NEVER A TENDER (14 Oct 2026: Sampras support -> "Tender" #165)
                    _flag_skipped_opportunity(co, e, _skip["reason"], rt_key=rt_key, client=company)   # in-scope tender -> tracked
                # A BLAST THAT ASKS US TO CONFIRM RECEIPT OR PARTICIPATION gets that acknowledgement drafted
                # (DIEZ: "Please confirm receipt of this Invitation and your participation", 16 Sep 2026).
                # Acknowledge only: no pitch, no prices; the owner decides whether it goes.
                if _ACK_ASK.search(e.get("body") or ""):
                    _draft_direct_reply(co, e, cls, rt_key=rt_key, address=address, ack_only=True)
                seen.add(gid)
                continue
            _mp = handled_manually(co, e, rt_key, company)
            if _mp:                       # hers by hand: on the deal, never a card
                _record_contact()
                _manual_hold(co, e, _mp, _cdeals or None)
                seen.add(gid)
                results.append({"from": e.get("email"), "subject": (e.get("subject") or "")[:60],
                                "category": cls["category"], "to_crm": cls.get("to_crm"),
                                "reason": f"handled manually by {_mp}"})
                continue
            # THE CONTACT EXISTS BEFORE THE REPLY IS DRAFTED (7 Oct 2026). `_draft_direct_reply` qualifies a new
            # lead and `crm.auto_opportunity` needs their crm_master row; the row was written AFTER the draft, so
            # every brand-new sender qualified "high" got no opportunity, silently (Al Hamra, Liebherr, Accor,
            # NTUC). Recording first is idempotent with the call below.
            _record_contact()
            card_ok = _draft_direct_reply(co, e, cls, rt_key=rt_key, address=address) is not False
        if commit:
            _record_contact()
            if card_ok:      # a failed card leaves the mail unseen -> retried next sweep, never lost
                seen.add(gid)
            else:            # ...and lets go of the claim, so no other copy is skipped on its behalf
                _release_mail(co["id"], mref, gid)
        results.append({"from": e.get("email"), "subject": (e.get("subject") or "")[:60], **cls})
    if commit:
        db.setting_set(key, (seen_list + [g for g in seen if g not in set(seen_list)])[-3000:])
    return {"processed": len(results), "added_to_crm": added, "results": results}


def backfill_missed_client_drafts(slug: str = "sensa", days: int = 7, limit: int = 60,
                                  cap: int = 15) -> dict:
    """One-off RECOVERY sweep for the pre-override gap: re-read a company's registered mailboxes IGNORING
    the seen-set and draft replies for mail from senders on an ACTIVE deal that never got a card.
    Drafts approval cards only — never sends, never touches the CRM or the seen-sets. Run manually."""
    co = store.get_company_by_slug(slug)
    if not co:
        return {"reason": "no company"}
    own_domain = INBOXES.get(slug, "").split("@")[-1].lower()
    intl = _internal_index()
    made, skipped = 0, []
    for entry in inbox_registry():
        if entry.get("slug") != slug or not _inbox_connected(entry):
            continue
        rt = entry.get("rt_key") or _default_rt_key(slug)
        try:
            msgs = gmail.list_recent(days=days, limit=limit, rt_key=rt,
                                     q=f'in:inbox newer_than:{days}d',
                                     company=_inbox_client_company(slug))
        except Exception as ex:  # noqa: BLE001 — one dead mailbox must not kill the sweep
            skipped.append(f"{entry.get('address')}: {ex}")
            continue
        for m in reversed(msgs):               # oldest first, so a superseding card ends on the NEWEST mail
            sender = (m.get("email") or "").strip()
            gid = m.get("gmail_id") or ""
            if not sender or _is_internal(sender, own_domain, intl):
                continue
            if gid and db.one("select id from tasks where company_id=%s and kind='email_reply' and "
                              "(request->>'gmail_id'=%s or request->>'mail_ref'=%s) limit 1",
                              (co["id"], gid, gmail.mail_ref(m))):
                continue                       # this message already has (or had) a card, from any mailbox
            try:
                deal = crm.open_deal_for_email(sender, slug) or crm.open_deal_for_domain(sender, slug)
            except Exception:  # noqa: BLE001
                deal = None
            if not deal:
                continue
            cls = {"category": "client", "to_crm": False,
                   "reason": "backfill: active deal/project in CRM"}
            _draft_direct_reply(co, m, cls, rt_key=rt, address=entry.get("address"))
            made += 1
            if made >= cap:
                return {"drafted": made, "capped": True, "skipped": skipped}
    return {"drafted": made, "skipped": skipped}


# ---------- inbox registry: data-driven, so a NEW address auto-joins the classifier loop ----------
# The 60s loop polls EVERY connected inbox in this registry. Adding an inbox is data, not code:
# the OAuth onboarding flow calls register_inbox() + stores that inbox's read token, and the loop
# picks it up on the next cycle — no edit here. (`_inbox_connected` is the access seam the OAuth
# plan fills in: today = a stored Gmail refresh token; could become domain-wide delegation.)

def _default_rt_key(slug: str) -> str:
    # Every inbox gets its own namespaced token key (Tabscanner migrated off the legacy global key 2026-06-23,
    # so it now uses its own per-company Internal OAuth client + :tabscanner token like every other company).
    return f"gmail_refresh_token:{slug}"


def _inbox_client_company(slug: str) -> str | None:
    """Which per-company OAuth client minted this inbox's token — the slug if it has its own client file on
    the box, else None (the shared Cortex-system client, e.g. Tabscanner). Auto-detects new companies."""
    return slug if os.path.exists(f"/etc/cortex/google_oauth_client_{slug}.json") else None


def inbox_registry() -> list[dict]:
    """The configured catch-all inboxes [{slug, address, rt_key}]. Stored in settings (data-driven);
    seeded from the INBOXES map the first time so existing config carries over."""
    reg = db.setting_get("inbox_registry")
    if not reg:
        reg = [{"slug": s, "address": a, "rt_key": _default_rt_key(s)} for s, a in INBOXES.items()]
        db.setting_set("inbox_registry", reg)
    return reg


def register_inbox(slug: str, address: str, rt_key: str | None = None) -> dict:
    """Plug a new inbox into the classifier (called by the OAuth onboarding flow). Idempotent."""
    entry = {"slug": slug, "address": address, "rt_key": rt_key or _default_rt_key(slug)}
    reg = [e for e in inbox_registry() if not (e.get("slug") == slug and e.get("address") == address)]
    reg.append(entry)
    db.setting_set("inbox_registry", reg)
    INBOXES.setdefault(slug, address)   # keep the own-domain lookup in sync
    return entry


def _inbox_connected(entry: dict) -> bool:
    """Does Cortex have read access to this inbox yet? (Access seam — extend for the OAuth plan.)"""
    return bool(db.setting_get(entry.get("rt_key", "")))


def poll_all_inboxes() -> dict:
    """Classify + CRM-route every CONNECTED inbox in the registry. Unconnected ones are skipped
    silently, so the loop never errors on an inbox we don't have access to yet."""
    polled = []
    for e in inbox_registry():
        if not _inbox_connected(e):
            continue
        try:
            poll_inbox(e["slug"], e.get("rt_key") or _default_rt_key(e["slug"]), address=e.get("address"))
            polled.append(e["slug"])
        except Exception as ex:  # noqa: BLE001
            tg.send(f"(inbox classify hiccup [{e.get('slug')}]: {ex})")
    return {"polled": polled}


def _bare_email(s: str) -> str:
    m = re.search(r"<([^>]+@[^>]+)>", s or "")
    if m:
        return m.group(1).strip().lower()
    m = re.search(r"[\w.+-]+@[\w.-]+\.\w+", s or "")
    return m.group(0).strip().lower() if m else ""


def _reply_followup_brief(inq: dict, co: dict | None = None) -> str:
    """Frame a lead's REPLY (ongoing thread) as a 'draft the next message' brief for the worker."""
    return ("This is a REPLY from a lead in an ONGOING sales conversation (not a new website enquiry). Read "
            "their message and draft OUR next reply, continuing the thread — the THREAD-continuation "
            "standing rules on the sales-followup skill govern how. Plain-text email body only.\n\n"
            f"Their name: {inq.get('name') or 'there'}\n"
            f"Their email: {inq.get('email') or '(unknown)'}\n"
            f"Their latest message:\n{(inq.get('message') or '').strip()}"
            )


def poll_sales_replies(slug: str = "sensa") -> dict:
    """Read the SALES mailbox where replies to our outbound land (e.g. gino@sensa.digital, via the send token) for
    NEW replies from leads we are ALREADY in conversation with, and for each: draft OUR next reply (continue the
    qualifying thread) + re-run qualification on the new info, both into the Inbox. Tightly filtered — only acts on
    a 'Re:' from a captured lead of THIS company, never the rest of the mailbox. Drafts only; nothing auto-sends."""
    co = store.get_company_by_slug(slug)
    if not co:
        return {"reason": "no company"}
    send_rt, client = f"gmail_send_refresh_token:{slug}", slug
    if not db.setting_get(send_rt):
        if slug == "tabscanner" and db.setting_get("gmail_send_refresh_token"):
            send_rt, client = "gmail_send_refresh_token", None   # legacy global Tabscanner send mailbox
        else:
            return {"reason": "no sales mailbox token"}
    seen = list(db.setting_get(f"sales_replies_seen:{slug}") or [])
    seen_set = set(seen)
    idx = _internal_index()
    own_domain = (INBOXES.get(slug, "") or "").split("@")[-1]
    try:
        msgs = gmail.list_recent(days=14, limit=30, rt_key=send_rt, company=client, q="newer_than:14d", skip=seen_set)
    except Exception as e:  # noqa: BLE001
        return {"reason": f"read failed: {e}"}
    # a reply to our own outreach is a conversation in progress, not a first response (13 Oct 2026)
    skill = store.get_skill_by_key(co["id"], "sales-followup") or store.get_skill_by_key(co["id"], "sales-first-response")
    made = 0
    for m in msgs:
        gid = m.get("gmail_id")
        if not gid or gid in seen_set:
            continue
        seen.append(gid); seen_set.add(gid)
        frm = _bare_email(m.get("from") or m.get("from_email") or "")
        subj = (m.get("subject") or "").strip()
        body = (m.get("body") or m.get("snippet") or "").strip()
        if not frm or _is_internal(frm, own_domain, idx):           # never us / internal
            continue
        if not subj.lower().startswith("re:"):                       # only a reply to a thread we started
            continue
        if _belongs_to_other_company(m, slug):                       # aliased mailboxes: not this brand's thread
            continue
        prior = db.setting_get(f"qual:email:{frm}")                  # ONLY continue threads with leads from OUR
        if not prior or prior.get("company_id") != co["id"]:         # sales funnel (came through enquiry intake) —
            continue                                                 # never cold mail / vendors pitching us
        if db.one("select id from tasks where company_id=%s and kind in ('email_reply','email_draft') and "
                  "status in ('queued','new','drafting','awaiting_approval','awaiting_correction') and "
                  "lower(request->'inquiry'->>'email')=lower(%s) limit 1", (co["id"], frm)):
            continue    # an open card for this sender already exists (queued counts) — never double up
        _ph = _phishing(m, send_rt, client)   # a hacked lead's mailbox replying on a real thread is the classic lure
        if _ph:
            _flag_phishing(co, m, _ph)
            continue
        if not _claim_mail(co["id"], gmail.mail_ref(m), m.get("id") or m.get("gmail_id") or "", handler="sales"):
            continue    # ONE EMAIL, ONE HANDLING (audit step 2e): the inbox sweep already took this message
        _mp = handled_manually(co, m, send_rt, client)
        if _mp:
            _manual_hold(co, m, _mp)
            continue
        c = db.one("select first_name, last_name from crm_master where lower(email)=lower(%s)", (frm,))
        nm = ((((c or {}).get("first_name")) or "") + " " + (((c or {}).get("last_name")) or "")).strip()
        name = nm if re.search(r"[A-Za-z]", nm) else frm.split("@")[0]
        inq = {"name": name, "email": frm, "message": body,
               "subject": subj if subj.lower().startswith("re:") else f"Re: {subj}"}
        if skill:
            fu = {"brief": _reply_followup_brief(inq, co), "inquiry": inq, "thread_reply": True,
                  "qual_suggest": prior}
            if m.get("thread_id"):
                fu["thread"] = {"id": m["thread_id"], "msg_id": m.get("msg_id") or "",
                                "references": m.get("references") or ""}
            fu_atts = _inbound_att_refs(m, send_rt, client)
            if fu_atts:
                fu["inbound_attachments"] = fu_atts
                fu["brief"] += (" Their reply includes attachment(s): "
                                + ", ".join(a["filename"] or a["mime"] for a in fu_atts)
                                + " — they are provided to you; READ them before drafting.")
                try:   # and they live on the deal from now on
                    _d = crm.open_deal_for_email(frm, slug) or crm.open_deal_for_domain(frm, slug)
                    if _d:
                        _file_inbound_attachments(co, m, _d["id"], send_rt, client)
                except Exception as _fe:  # noqa: BLE001
                    print(f"[deal-doc] reply: {type(_fe).__name__}: {_fe}", flush=True)
            _sd = crm.open_deal_for_email(frm, slug) or crm.open_deal_for_domain(frm, slug)
            if _sd:
                fu["deal_id"] = _sd["id"]
            store.create_card(co["id"], skill["id"], "email_reply", fu, contact=frm, deal_id=(_sd or {}).get("id"))
        try:
            from . import events
            events.they_wrote(co, {**m, "email": frm})   # the deal hears it: chase paused, scheduled mail held, logged
        except Exception as _ee:  # noqa: BLE001
            print(f"[events] sales reply: {type(_ee).__name__}: {_ee}", flush=True)
        try:                                                         # re-qualify on the new info
            sug = qualify_suggest(co, inq)
            if sug:
                db.setting_set(f"qual:{co['id']}:{frm}", sug)
                db.setting_set(f"qual:email:{frm}", {**sug, "company_id": co["id"]})
                opp = crm.auto_opportunity(frm, slug, sug, inq)      # idempotent — skips if a deal is open
                if opp:
                    _notify_new_opportunity(co, opp, "auto-qualified from the reply thread")
                    _start_touch(co, opp["id"], frm, inq, [m.get("body") or ""], "Email enquiry")
        except Exception:  # noqa: BLE001
            pass
        db.execute("delete from settings where key=%s", (f"lead_fu:{co['id']}:{frm}",))   # retired list: never re-create a key
        made += 1
    db.setting_set(f"sales_replies_seen:{slug}", seen[-500:])
    if made:
        tg.send(f"[{co['name']}] {made} lead repl{'y' if made == 1 else 'ies'} -> drafted the next message in your Inbox.")
    return {"drafted": made}


def poll_all_sales_replies() -> dict:
    """Read EVERY company's sales/send mailbox for lead replies -> re-qualify + draft the next message.
    A company without a send-mailbox token is skipped silently (fail-soft), so wiring a new send mailbox
    auto-joins the loop on the next cycle."""
    polled = []
    for slug in INBOXES:
        try:
            r = poll_sales_replies(slug)
            if not (r or {}).get("reason"):
                polled.append(slug)
        except Exception as ex:  # noqa: BLE001
            tg.send(f"(sales reply poll hiccup [{slug}]: {ex})")
    return {"polled": polled}


# ---------- pre-qualification SILENCE chase: don't let a captured lead fade away -----------------------
# A lead got in touch, we replied, they went quiet (and aren't qualified yet). Chase them on a cadence until
# they respond, then drop. CADENCE IS CONFIG (per-company `lead_followup_cadence` override else this default).
LEAD_CADENCE = {
    "skip_weekends": True,
    "steps": [
        {"after_days": 3, "repeat": 3, "action": "chase"},   # 3 chases, 3 days apart (skipping weekends)
        {"after_days": 7, "repeat": 2, "action": "chase"},   # then weekly for two weeks
    ],                                                       # then drop (mark dormant)
}


def _lead_cadence(co: dict) -> dict:
    cad = (profile.get(co["id"]) or {}).get("lead_followup_cadence") if co else None
    return cad if (cad and cad.get("steps")) else LEAD_CADENCE


def _arm_lead_followup(cid: int, email: str, step: int | None = None) -> None:
    """Arm/refresh the silence-chase clock for a funnel lead (we just contacted them). Keeps the current step,
    restarting the gap from now, unless a step is given. No-op once the cadence is exhausted."""
    co = store.get_company(cid)
    key = f"lead_fu:{cid}:{email.lower()}"
    cur = db.setting_get(key) or {}
    s = step if step is not None else int(cur.get("step") or 0)
    nxt = crm._schedule_point(_lead_cadence(co), s)
    if nxt is not None:
        db.setting_set(key, {"step": s, "next_at": nxt.isoformat()})


def _lead_chase_brief(inq: dict, co: dict | None = None) -> str:
    return ("This is a SILENCE CHASE: the lead got in touch, we replied, they have not responded yet. Draft "
            "the nudge — the SILENCE-chase standing rules on the sales-followup skill govern the tone and "
            "shape. Plain-text body only.\n\n"
            f"Their name: {inq.get('name') or 'there'}\n"
            f"Their email: {inq.get('email')}"
            )


def _we_wrote_to(company_id: int, email: str, deals: list | None = None) -> bool:
    """Have we already written to this person? A Cortex send to them, or our email on one of their deals' timelines."""
    if not email:
        return False
    if db.one("select 1 from decisions d join tasks t on t.id=d.task_id where t.company_id=%s and d.action='send' "
              "and lower(t.request->'inquiry'->>'email')=lower(%s) limit 1", (company_id, email)):
        return True
    for d in deals or []:
        h = (db.one("select history from crm_projects where id=%s", (int(d["id"]),)) or {}).get("history") or []
        if any(str(e.get("event", "")).startswith("email_out") for e in h):
            return True
    return False


def _spawn_lead_chase(co: dict, email: str) -> None:
    skill = store.get_skill_by_key(co["id"], "sales-followup") or store.get_skill_by_key(co["id"], "sales-first-response")
    if not skill:
        return
    c = db.one("select first_name, last_name from crm_master where lower(email)=lower(%s)", (email,))
    nm = ((((c or {}).get("first_name")) or "") + " " + (((c or {}).get("last_name")) or "")).strip()
    name = nm if re.search(r"[A-Za-z]", nm) else email.split("@")[0]
    inq = {"name": name, "email": email, "subject": "Re: your enquiry", "message": ""}
    store.create_card(co["id"], skill["id"], "email_reply",
                      {"brief": _lead_chase_brief(inq, co), "inquiry": inq, "lead_chase": True,
                       "system_note": "Silence chase: this lead has not replied to our last message."},
                      contact=email)


def run_lead_followups() -> dict:
    """RETIRED 13 Oct 2026: one chase system. Leads are chased only through an opportunity's cadence (owner: card
    1180, Ekaterina at FLC, chased four times with no opportunity open; three chases rejected and it carried on).
    Kept as a no-op so nothing that calls it breaks."""
    return {"fired": [], "retired": True}


def _run_lead_followups_retired() -> dict:
    now = datetime.now(timezone.utc)
    fired = []
    for r in db.query("select key, value from settings where key like %s", ("lead_fu:%",)):
        v = r["value"] or {}
        try:
            if not v.get("next_at") or datetime.fromisoformat(v["next_at"]) > now:
                continue
        except Exception:  # noqa: BLE001
            continue
        parts = r["key"].split(":")                       # lead_fu:{cid}:{email}
        if len(parts) < 3:
            db.setting_set(r["key"], None); continue
        cid, email = int(parts[1]), parts[2]
        co = store.get_company(cid)
        if not co:
            continue
        cl = (db.one("select classification from crm_master where lower(email)=lower(%s)", (email,)) or {}).get("classification")
        if cl == "not_qualified":                          # disqualified -> stop chasing
            db.setting_set(r["key"], None); continue
        pts = crm.cadence_points(_lead_cadence(co))
        step = int(v.get("step") or 0)
        if step >= len(pts):                               # cadence exhausted -> drop them
            db.setting_set(r["key"], None)
            try:
                crm.set_contact_stage(email, "Dormant/dead")
            except Exception:  # noqa: BLE001
                pass
            tg.send(f"[{co['name']}] lead {email} dropped — no reply after {len(pts)} chases.")
            continue
        _spawn_lead_chase(co, email)
        nstep = step + 1
        nxt = crm._schedule_point(_lead_cadence(co), nstep) or crm._roll_weekend(now + timedelta(days=7), True)
        db.setting_set(r["key"], {"step": nstep, "next_at": nxt.isoformat()})
        fired.append([email, step])
    return {"fired": fired}


# ---------- scheduled tasks (recurring jobs -> Inbox) ----------

REPORT_SKILL_KEY = "content-onpage-seo"   # the SEO report lands under the company's SEO lane


def _generate_seo_report(company: str, days: int = 28) -> dict:
    """Generate the per-company SEO/traffic report; returns the pieces needed to fill a report card."""
    os.makedirs(REPORTS_DIR, exist_ok=True)
    rep = seo_report.generate(company, days=days, out_dir=REPORTS_DIR)
    co = store.get_company_by_slug(company)
    if not co:
        raise ValueError(f"unknown company {company}")
    skill = store.get_skill_by_key(co["id"], REPORT_SKILL_KEY)
    req = {"kind": "seo_report", "company": company, "file": rep["path"],
           "title": rep["title"], "summary": rep["summary"], "days": days}
    return {"company_id": co["id"], "skill_id": skill["id"] if skill else None,
            "request": req, "summary": rep["summary"]}


def deliver_seo_report(company: str, days: int = 28) -> dict:
    """One-off path (manual 'generate now' / Talk run_report): generate the report and drop a fresh card."""
    g = _generate_seo_report(company, days)
    return db.execute(
        "insert into tasks (company_id,skill_id,kind,request,draft,status) "
        "values (%s,%s,'report',%s,%s,'awaiting_approval') returning *",
        (g["company_id"], g["skill_id"], Json(g["request"]), g["summary"]))


PPC_SKILL_KEY = "ads-google-search"   # the PPC report lands under the company's Google ads lane


def _generate_ppc_report(company: str, days: int = 1) -> dict:
    """Generate the daily Google Ads PPC report; returns the pieces needed to fill a report card."""
    os.makedirs(REPORTS_DIR, exist_ok=True)
    rep = ppc_report.generate(company, days=days, out_dir=REPORTS_DIR)
    co = store.get_company_by_slug(company)
    if not co:
        raise ValueError(f"unknown company {company}")
    skill = store.get_skill_by_key(co["id"], PPC_SKILL_KEY)
    req = {"kind": "ppc_report", "company": company, "file": rep["path"],
           "title": rep["title"], "summary": rep["summary"], "days": days}
    return {"company_id": co["id"], "skill_id": skill["id"] if skill else None,
            "request": req, "summary": rep["summary"]}


def deliver_ppc_report(company: str = "sensa", days: int = 1) -> dict:
    """One-off path: generate the PPC report now and drop a downloadable card in the Inbox."""
    g = _generate_ppc_report(company, days)
    return db.execute(
        "insert into tasks (company_id,skill_id,kind,request,draft,status) "
        "values (%s,%s,'report',%s,%s,'awaiting_approval') returning *",
        (g["company_id"], g["skill_id"], Json(g["request"]), g["summary"]))


QUOTES_DIR = "/opt/coretex/quotations"     # generated quotation PDFs (persisted, served to the Inbox)
QUOTE_SKILL_KEY = "sales-quotation"        # quotes land under the company's Sales & Inquiries lane


def deliver_rebrand(company: str, *, document: str = "", document_id: int | None = None,
                    customer: str = "", notes: str = "", deal_id: int | None = None) -> dict:
    """Re-lay an existing deck from the document library into the house format, keeping its content
    word for word, file the result and raise a review card. Photographs are lifted from the source,
    so the rebrand carries the same imagery. Like every deck this is INTERNAL and contacts nobody."""
    os.makedirs(QUOTES_DIR, exist_ok=True)
    co = store.get_company_by_slug(company)
    if not co:
        raise ValueError(f"unknown company {company}")
    doc = documents.get(int(document_id), company_id=co["id"]) if document_id else None
    if not doc and document:
        hits = documents.find(co["id"], document)
        if not hits:
            raise ValueError(f"no document in the library matches '{document}'. Attach the PDF first, "
                             "or say which library file to rebrand.")
        doc = hits[0]
    if not doc:
        raise ValueError("name the document to rebrand, or give its library id.")
    if "pdf" not in (doc.get("mime") or "").lower():
        raise ValueError(f"'{doc['filename']}' is not a PDF, so there is nothing to re-lay.")
    src = os.path.join(tempfile.mkdtemp(prefix="src-"), "source.pdf")
    with open(src, "wb") as f:
        f.write(documents.read_bytes(doc))
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out = deck.rebrand(company, src, notes=notes, out_dir=QUOTES_DIR,
                       filename=f"rebrand-{company}-{stamp}.pdf")
    safe = re.sub(r"[^A-Za-z0-9 -]", "", customer or co["name"])[:60].strip() or "Deck"
    name = f"{safe} - Proposal rebranded - {stamp}.pdf"
    data = open(out["path"], "rb").read()
    # CLIENT WORK NEVER GOES TO THE OFFICIAL DOCUMENTS FOLDER (owner, 11 Sep 2026). save() used to push
    # every document there as well, so each rebrand existed twice: once in the client folder, once in
    # SENSA CORTEX/Documents. The library records it; the client folder is its only Drive home.
    saved = documents.save(co["id"], company, name, "application/pdf", data, uploaded_by="cortex", push=False)
    filed = None
    try:                                  # same client-folder rule as quotations and proposals
        from . import drive as _drive
        prof = profile.get(co["id"]) or {}
        parent = (prof.get("clients_drive_folder") or "").strip()
        client = (customer or "").split(",")[0].strip()
        if parent and client:
            tok = _drive.access_token()
            fo = _drive.ensure_client_folder(client, parent, token=tok)
            if fo.get("id"):
                _fid = _drive.upload_to_folder(fo["id"], name, "application/pdf", data, token=tok)
                db.execute("update company_documents set drive_id=%s, client=%s where id=%s",
                           (_fid, fo["name"], saved["id"]))
                filed = fo["name"]
    except Exception:  # noqa: BLE001 — the card must survive a Drive hiccup
        pass
    skill = store.get_skill_by_key(co["id"], "sales-quotation")
    summary = (f"'{doc['filename']}' re-laid into the house format.\n\n"
               f"{out['pages']} pages in, {out['pages']} pages out. "
               f"{out['images_placed']} of {out['images_found']} photographs carried across from the "
               "source; no new imagery was generated.\n\n"
               "The content was TRANSCRIBED, not rewritten: check it against the original before it "
               "goes anywhere, because a rebrand of a deck the client already holds must not read "
               "differently.\n\n"
               + (f"Filed to the {filed} client folder on Drive. " if filed else "")
               + "Nothing has been sent.")
    req = {"brief": f"Rebranded deck for {customer or co['name']}: {out['pages']} pages.",
           "title": name, "file": out["path"], "kind": "proposal",
           "attach_docs": [{"id": saved["id"], "filename": saved["filename"], "mime": saved["mime"],
                            "size": saved["size"]}]}
    if deal_id:
        req["deal_id"] = int(deal_id)
    t = db.execute("insert into tasks (company_id, skill_id, kind, request, draft, status, title) "
                   "values (%s,%s,'content',%s,%s,'awaiting_approval',%s) returning *",
                   (co["id"], skill["id"], Json(req), summary, name))
    if t and deal_id:
        db.execute("update tasks set deal_id=%s where id=%s", (int(deal_id), t["id"]))
    return {"path": out["path"], "pages": out["pages"], "filename": name, "filed_to": filed,
            "images_found": out["images_found"], "images_placed": out["images_placed"],
            "doc_id": saved["id"], "task_id": (t or {}).get("id")}


def deliver_capabilities(company: str, *, audience: str = "", focus: str = "",
                         case_studies: list | None = None, facts: str = "",
                         modules: list | None = None, page_images: dict | None = None,
                         cover_subject: str = "", cover_palette: str = "",
                         lead_film: dict | None = None, omit: list | None = None,
                         reuse_copy: bool = False, label: str | None = None) -> dict:
    """Author + render a house-format CAPABILITY deck (what we do, how it works, named case studies
    proved with our own films), file it to the document library and drop it in the Inbox as a card.
    Like a proposal it is INTERNAL: this never contacts anyone. Films are stamped by code from the
    media library, so a case study can only ever cite work we actually hold."""
    os.makedirs(QUOTES_DIR, exist_ok=True)
    co = store.get_company_by_slug(company)
    if not co:
        raise ValueError(f"unknown company {company}")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # reuse_copy: lay out the LAST build's words again (a layout change is not a reason to rewrite them)
    spec_path = os.path.join(QUOTES_DIR, f"capabilities-{company}-{stamp}.spec.json") if reuse_copy else None
    out = deck.build_capabilities(company, audience or co["name"], focus,
                                  case_studies=case_studies or [], extra_facts=facts,
                                  modules=modules or [], page_images=page_images or {},
                                  cover_subject=cover_subject or "", cover_palette=cover_palette or "",
                                  lead_film=lead_film, omit=omit or [], spec_path=spec_path, label=label,
                                  out_dir=QUOTES_DIR,
                                  filename=f"capabilities-{company}-{stamp}.pdf")
    safe = re.sub(r"[^A-Za-z0-9 -]", "", audience or co["name"])[:60].strip() or "Capabilities"
    name = f"{safe} - Capabilities deck - {stamp}.pdf"
    data = open(out["path"], "rb").read()
    doc = documents.save(co["id"], company, name, "application/pdf", data, uploaded_by="cortex")
    skill = store.get_skill_by_key(co["id"], "sales-quotation")
    cases = "\n".join(f"  {c['client']}: " + ", ".join(c["films"]) for c in out.get("cases") or [])
    kept = [x.get("client") for x in (out.get("cases") or [])]
    missing = [c.get("client") for c in (case_studies or []) if c.get("client") not in kept]
    summary = (f"Capabilities deck built for {audience or co['name']}.\n\n"
               f"{out['pages']} pages. The PDF is attached to this card.\n\n"
               + (f"Lead film, full frame after the cover: {out['lead']}\n\n" if out.get("lead") else "")
               + (f"Module pages: {', '.join(out.get('modules') or [])}\n\n" if out.get("modules") else "")
               + (f"Case studies, with the films shown on each:\n{cases}\n\n" if cases else "")
               + (f"DROPPED, no matching film in the media library: {', '.join(missing)}\n\n"
                  if missing else "")
               + "Nothing has been sent. Read the PDF, then ask me to email it when you are happy.")
    req = {"brief": f"Capabilities deck for {audience}: {out['pages']} pages.",
           "title": name, "file": out["path"], "kind": "capabilities",
           "attach_docs": [{"id": doc["id"], "filename": doc["filename"], "mime": doc["mime"],
                            "size": doc["size"]}]}
    t = db.execute("insert into tasks (company_id, skill_id, kind, request, draft, status, title) "
                   "values (%s,%s,'content',%s,%s,'awaiting_approval',%s) returning *",
                   (co["id"], skill["id"], Json(req), summary, name))
    return {"path": out["path"], "pages": out["pages"], "cases": out.get("cases") or [],
            "modules": out.get("modules") or [], "lead": out.get("lead"), "dropped": missing, "filename": name,
            "doc_id": doc["id"], "task_id": (t or {}).get("id")}


def deliver_proposal(company: str, *, customer: str = "", brief: str = "", quotation_number: str | None = None,
                     deal_id: int | None = None, label: str | None = None, redo: bool = False,
                     films: list | None = None) -> dict:
    """Author + render a house-format PROPOSAL deck, file it to the document library and the client's
    Drive folder, and drop it in the Inbox as a card. The deck is INTERNAL until an email card sends it:
    this never contacts the client. Prices, sample films and dates are stamped by code (deck.py)."""
    os.makedirs(QUOTES_DIR, exist_ok=True)
    co = store.get_company_by_slug(company)
    if not co:
        raise ValueError(f"unknown company {company}")
    # A PROPOSAL THAT HAS ALREADY GONE OUT IS THE ONE THAT COUNTS. Building another leaves a second,
    # unversioned deck sitting in the Inbox next to the one the client actually holds - and it is built
    # from whatever the library ranks TODAY, so it can be worse: Orion's card 441 was generated two hours
    # after v5 was sent and led with three rated-7 films instead of the sports showreel Rashad had put
    # first for a boxing client (4 Sep 2026). Say so instead; `redo=True` is the deliberate override.
    if deal_id and not redo:
        sent = db.one(
            "select e->>'ts' ts, e->>'text' text from crm_projects p, jsonb_array_elements(p.history) e "
            "where p.id=%s and e->>'event' = 'email_out' and e->>'text' ilike %s "
            "order by e->>'ts' desc limit 1", (int(deal_id), "%proposal%"))
        if sent:
            raise ValueError(
                f"A proposal has ALREADY been sent on this deal ({(sent['ts'] or '')[:10]}): "
                f"{(sent['text'] or '')[:160]}. Building another would leave a second deck beside the one "
                "the client holds, and it is rebuilt from today's film ratings so it may be a weaker "
                "version. Tell Rashad what went and ask whether he wants a genuine REVISION (say redo)."
            )
    q = _quotation_facts(quotation_number)
    if not customer and deal_id:
        customer = _deal_client_name(int(deal_id))
    customer = customer or co["name"]
    # THE DECK IS WRITTEN FROM THE WHOLE DEAL (owner, 15 Sep 2026): the client's brief and clarification
    # documents filed on it, every email either way, meeting notes and research. Talk's one-line brief
    # used to be all the writer saw.
    facts = ""
    if deal_id:
        facts = _deal_facts(co, int(deal_id))
        if facts:
            facts = ("DEAL RECORD (the client's own documents and every exchange so far; the deck must answer "
                     "THIS brief, in their words where it matters):\n" + facts)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    tag = secrets.token_hex(3)
    out = deck.build(company, customer, brief, quotation=q, label=label, extra_facts=facts, films=films,
                     out_dir=QUOTES_DIR, filename=f"proposal-{company}-{stamp}-{tag}.pdf")
    name = _proposal_name(customer, quotation_number, 1, stamp)
    doc, filed = _file_proposal_pdf(co, customer, name, out["path"], deal_id, quotation_number)
    skill = store.get_skill_by_key(co["id"], "sales-quotation")
    # THE DECK IS ALREADY BUILT, so this card must be inserted READY. Created as 'new' it went to the
    # worker, which had nothing to write and invented a full HTML document instead - card 441 showed
    # Rashad 7,000 characters of raw CSS where a summary belonged, and eight earlier ones were
    # dismissed for the same reason (3 Sep 2026). Same rule as the pre-meeting brief: a card whose
    # deliverable already exists is never left for the drafter to fill.
    summary = _proposal_summary(co, customer, out, filed, quotation_number, version=1)
    req = {"brief": f"Proposal deck for {customer}: {out['pages']} pages, "
                    f"{len(out['films'])} sample films from the media library.",
           "title": name, "file": out["path"], "kind": "proposal", "customer": customer,
           "proposal_brief": brief, "deck_spec": out.get("spec") or {}, "cover": out.get("cover"),
           "quotation_number": quotation_number, "version": 1, "label": label,
           "attach_docs": [{"id": doc["id"], "filename": doc["filename"], "mime": doc["mime"],
                            "size": doc["size"]}]}
    if deal_id:
        req["deal_id"] = int(deal_id)
    t = db.execute("insert into tasks (company_id, skill_id, kind, request, draft, status, title, deal_id) "
                   "values (%s,%s,'content',%s,%s,'awaiting_approval',%s,%s) returning *",
                   (co["id"], skill["id"], Json(req), summary, name, int(deal_id) if deal_id else None))
    if t and deal_id:
        pipeline.log_deal(int(deal_id), "note",
                          f"Proposal deck built ({out['pages']} pages, films: {', '.join(out['films']) or 'none'}"
                          f"; read {len(facts):,} chars of the deal record) and filed"
                          + (f" to the {filed} client folder" if filed else "") + f". Card {t['id']}.")
    return {"path": out["path"], "pages": out["pages"], "films": out["films"], "doc_id": doc["id"],
            "filed_to": filed, "task_id": (t or {}).get("id"), "filename": name,
            "read_deal_chars": len(facts)}


def _deal_quote_number(deal_id, customer: str | None) -> str | None:
    """The deal's live quotation number (same client): a new quotation on the deal is its next VERSION, never a new
    number (MBK Marine got SEN-2026-0029 beside SEN-2026-0028 on 28 Sep 2026)."""
    if not deal_id:
        return None
    r = db.one("select request->>'number' n, request->>'customer' c from tasks where kind='quotation' and deal_id=%s and "
               "request->>'number' is not null and status not in ('rejected','cancelled') order by id desc limit 1",
               (int(deal_id),))
    return r["n"] if r and (r.get("c") or "").strip().lower() == (customer or "").strip().lower() else None


# ============ THE QUOTATION FLOW FROM ANY CARD OR NOTE (owner, 14 Oct 2026) ============
# "I would be able to talk directly to the draft, and then the next stage would be a quotation for me to look at
# ... once that quotation's approved, it just automatically redrafts ... and if he comes back and wants two rounds
# and 50/50 I can speak to the next draft and the same process can happen ... and scrap the old quotation and build
# a brand new one directly from talking to the cards."
#   1. His words on an email card, a quotation card, or a note on the deal decide something for the quotation
#      (a price, scope, revision rounds, the payment split, scrap it): `_quote_intent` (Haiku only extracts; code
#      checks every figure is one he wrote).
#   2. `build_quote_from_words`: the next VERSION of the deal's quotation (or a new number on request), priced by
#      code from the rate card and re-scoped to reach his figure (`_spec_from_words` + `ratecard.price_lines`), never
#      a discount line; rounds and split by code (quotation.set_rounds / split_lines). Only rounds/split -> the
#      stored lines are copied exactly (reissue). The card records which email it is for (`for_email`).
#   3. That email waits (`waiting_quote`, approve blocked); APPROVING THE QUOTATION makes it live
#      (`_quote_to_email`): attached to that email (or the deal's open email, or a new cover email), older versions
#      of the number retired from the library, and the email redrafted around it with his instruction.
_QUOTE_HINT = re.compile(
    r"\b(?:quot\w*|price[sd]?|pricing|aed|dirhams?|budget|discount|deposit|split|scrap|new number|"
    r"revision rounds?|rounds? of revisions?|options?\s+[a-f]|(?:second|another|alternative)\s+option|\d{2}\s*/\s*\d{2})\b|\b\d{1,3}(?:[,.]\d{3})+\b|\b\d+(?:\.\d+)?\s*k\b",
    re.I)
_ROUND_WORD = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}


# A QUOTATION DECISION MUST BE IN HIS WORDS, NOT ONLY IN A MODEL'S READING (Al Barsha card 1374, 20 Oct 2026). "Explain
# politely that the one-off quote is a bit more expensive ... the retainer comes at a considerable cost saving" is an
# instruction for the EMAIL; the reader called it a quotation revision, and the card tried to rebuild SEN-2026-0049
# (it crashed on a root-owned file, three times, and the cockpit hung). On an email card or a deal note a decision
# now needs something code can see: a figure, rounds or a split he stated, or a change verb aimed at the quotation.
_QUOTE_CHANGE = re.compile(
    r"\b(?:add|remove|drop|take (?:out|off)|include|exclude|change|reduce|increase|lower|raise|bring (?:it |the price "
    r"|the total |the quote |that )?(?:down|up)|discount|re-?quote|revise|reissue|redo|rebuild|scrap|split|swap|replace)"
    r"\b[^.?!]{0,80}\b(?:quot\w*|price|pricing|total|lines?|items?|scope|deliverables?|fees?|costs?|rates?|discount|"
    r"rounds?|payment|deposit|videos?|films?|reels?|days?)\b|"
    r"\bquote (?:them|him|her|it|this) for\b|\bbring (?:it|the price|the total|the quote|that) (?:down|up) to\b|"
    r"\b(?:quot\w*|price|total)\b[^.?!]{0,40}\b(?:should be|to be|down to|up to|at)\s*(?:aed\s*)?\d", re.I)
# an edit to the EMAIL's own words ("remove the sentence claiming the package includes the Dubai Police film"): the
# object is a sentence, not the quotation, so it is taken out before the quotation test (iTellu card 1381)
_EMAIL_EDIT = re.compile(r"\b(?:remove|drop|delete|take out|cut|lose|rephrase|reword|change)\s+(?:the|that|this|any|"
                         r"every)\s+(?:sentence|line|paragraph|mention|reference|part|bit|wording|phrase|words?|claim)"
                         r"\b[^.?!]*", re.I)
_QUOTE_OPTION_WORDS = re.compile(r"\b(?:option|alternative|second quot\w*|another quot\w*|new quot\w*|separate quot\w*|"
                                 r"scrap\w*|new number)\b", re.I)


def _quote_intent(text: str, guarded: bool = True) -> dict | None:
    """What the owner decided for the QUOTATION in these words, or None. The model only reads; every figure must be
    one he wrote (`_stated_numbers`), a split must add to 100 (its last part may be the remainder). `guarded` (an
    email card or a deal note, not a quotation card): the decision must also be visible in his words, by code."""
    if not _QUOTE_HINT.search(text or ""):
        return None
    try:
        r = provider.think_json(
            "The owner wrote this about a sales opportunity. Does HE decide something for the QUOTATION: a new price, "
            "a change of scope, the number of revision rounds, how it is paid, or scrapping it for a new one? A figure "
            "the client asked for that he has not accepted is NOT a decision; words that DESCRIBE what the quotation already contains (to correct an email so it matches the quotation) are NOT a decision; saying he will go ahead at it IS. Return "
            '{"quotation": true|false, "mode": "revise" (change the current quotation) | "scrap" (scrap it and build '
            'a new one from his words) | "new_number" (a separate quotation under a new number) | "option" (an '
            'ADDITIONAL price option offered alongside the current one: a second option, option B, an alternative), '
            '"option": "<the option letter he is changing, if he names one (A, B...), else null>", "target_net": <the '
            'price he decided, a number, else null>, "vat_inclusive": <true only if he said the figure includes VAT>, '
            '"revision_rounds": <int if he set the number of revision rounds, else null>, "payment": [{"pct": <int>, '
            '"when": "<his words for when it is paid, or empty>"}] or null, "changes": "<what to change in the scope, '
            'in his words, or empty>"}.',
            (text or "")[:2500], model=provider.MODEL_ROUTER, max_tokens=300, purpose="quote-intent")
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(r, dict) or not r.get("quotation"):
        return None
    said = _stated_numbers(text)
    out = {"mode": r.get("mode") if r.get("mode") in ("revise", "scrap", "new_number", "option") else "revise",
           "changes": str(r.get("changes") or "").strip()[:1500]}
    if re.fullmatch(r"[A-Fa-f]", str(r.get("option") or "")):
        out["option"] = str(r["option"]).upper()
    t = r.get("target_net")
    try:
        if t not in (None, "") and round(float(t), 2) in said:
            out["target"], out["inclusive"] = float(t), bool(r.get("vat_inclusive"))
    except (TypeError, ValueError):
        pass
    _rr0 = r.get("revision_rounds")
    if guarded and not out.get("target") and not r.get("payment") and not isinstance(_rr0, (int, float)):
        if out["mode"] in ("scrap", "new_number", "option"):
            if not _QUOTE_OPTION_WORDS.search(text or ""):
                return None
        elif not (_QUOTE_CHANGE.search(_EMAIL_EDIT.sub(" ", text or ""))
                  # "On option B, drop the vertical cut-down": naming the option letter IS aiming at the quotation,
                  # whatever the deliverable is called (1 Dec 2026: Haiku now reads it as a revise of B, and
                  # "cut-down" is not a word _QUOTE_CHANGE knows, so the decision was dropped)
                  or (out.get("option") and re.search(rf"\boption\s+{out['option']}\b", text or "", re.I))):
            return None
    rr = r.get("revision_rounds")
    if isinstance(rr, (int, float)) and 1 <= int(rr) <= 5 and (
            re.search(rf"\b{int(rr)}\b", text or "") or any(re.search(rf"\b{w}\b", text or "", re.I)
                                                          for w, v in _ROUND_WORD.items() if v == int(rr))):
        out["rounds"] = int(rr)
    pay = r.get("payment")
    if isinstance(pay, list) and pay:
        try:
            parts = [{"pct": int(round(float(p.get("pct")))), "when": str(p.get("when") or "")} for p in pay]
            if len(parts) == 1:        # "a 70% deposit": the balance is the rest, arithmetic not a figure to invent
                parts.append({"pct": 100 - parts[0]["pct"], "when": ""})
            pcts = [p["pct"] for p in parts]
            stated = all(re.search(rf"\b{p}\s*%?", text or "") for p in pcts[:-1])
            if stated and 0 < sum(pcts[:-1]) < 100:
                parts[-1]["pct"] = 100 - sum(pcts[:-1])
                out["payment"] = parts
        except (TypeError, ValueError, AttributeError):
            pass
    if not (out.get("target") or out.get("rounds") or out.get("payment") or out["changes"] or out["mode"] != "revise"):
        return None
    return out


# QUOTATION OPTIONS (owner, 14 Oct 2026: "sometimes we're giving them two different price options ... make it like an
# option A and option B"). Each option is its own quotation NUMBER on the deal, its card carrying `option` ("A", "B"),
# its document titled "Option B: ...". The email waits until every option is approved and then carries them all; the
# deal value is Option A's with the range logged; a words-led deck's pricing page lists the options; signing one
# withdraws the others.
def deal_options(deal_id) -> list[dict]:
    """The deal's live options, A first: the latest card per quotation number that carries an option letter."""
    if not str(deal_id or "").isdigit():
        return []
    seen, out = set(), []
    for t in db.query("select * from tasks where kind='quotation' and deal_id=%s and request->>'option' is not null "
                      "and status not in ('cancelled','rejected') order by id desc", (int(deal_id),)):
        n = (t.get("request") or {}).get("number")
        if n and n not in seen:
            seen.add(n)
            out.append(t)
    return sorted(out, key=lambda t: str((t.get("request") or {}).get("option") or "Z"))


def _option_title(letter: str, title: str | None) -> str:
    base = re.sub(r"^\s*option\s+[a-z]\s*:\s*", "", str(title or "QUOTATION"), flags=re.I).strip()
    return f"Option {letter}: {base}"


def _prepare_option(deal_id) -> tuple:
    """(letter for the new option, note). The first time a deal gets a second option, its existing quotation becomes
    Option A: its card is labelled and, when its lines are stored, it is reissued titled 'Option A: ...'."""
    opts = deal_options(deal_id)
    if opts:
        last = max(str((o.get("request") or {}).get("option") or "A") for o in opts)
        return chr(ord(last) + 1), ""
    cur = _deal_quote(int(deal_id))
    if not cur.get("number"):
        return "A", ""
    card = db.one("select * from tasks where kind='quotation' and deal_id=%s and request->>'number'=%s order by id desc "
                  "limit 1", (int(deal_id), cur["number"]))
    note = ""
    if card:
        db.execute("update tasks set request = request || %s::jsonb where id=%s", (json.dumps({"option": "A"}), card["id"]))
        try:
            if cur.get("entry"):
                sp = cur["entry"].get("spec") or {}
                t = reissue_quotation(sp.get("company") or "sensa", cur["number"], deal_id=int(deal_id),
                                      title=_option_title("A", sp.get("title")))
                if t:
                    db.execute("update tasks set request = request || %s::jsonb where id=%s",
                               (json.dumps({"option": "A"}), t["id"]))
                    note = f"Quotation {cur['number']} is now Option A (reissued as card #{t['id']} with that title)."
            else:
                note = (f"Quotation {cur['number']} is now Option A; its lines were never stored, so its document still "
                        "prints its old title.")
        except ValueError as e:
            note = f"Quotation {cur['number']} is Option A, but it could not be reissued with that title ({e})."
    return "B", note


def _deal_quote(deal_id) -> dict:
    """The deal's current quotation: {number, customer, entry (last priced stored version)}; any card status, since
    a rejected card's number is still the quotation the client knows."""
    r = db.one("select request->>'number' n, request->>'customer' c from tasks where kind='quotation' and deal_id=%s "
               "and request->>'number' is not null order by id desc limit 1", (int(deal_id),)) or {}
    n = r.get("n")
    reg = db.setting_get(f"quote_versions:{n}") or [] if n else []
    entry = next((e for e in reversed(reg) if _version_is_priced(e)), None)
    return {"number": n, "customer": r.get("c") or ((entry or {}).get("spec") or {}).get("customer") or "", "entry": entry}


def _spec_from_words(company: dict, deal: dict, customer: str, text: str, intent: dict, prev: dict | None,
                     target: float | None) -> dict:
    """The quotation his words describe, re-scoped to reach his figure. The model structures scope and says what it
    trimmed; CODE prices every line (`price_lines`), and when the scope cannot reach the figure inside the band the
    model is told the priced total once and tries again. Never a discount line."""
    import copy as _copy
    from . import pipeline as _pl, profile as _prof, quotation as _q, ratecard as _rc
    slug = company.get("slug") or ""
    try:
        timeline = _pl.deal_context(int(deal["id"]))[:5000]
    except Exception:  # noqa: BLE001
        timeline = ""
    presets = sorted((_q.presets() or {}).keys())
    prev_txt = (json.dumps({k: (prev or {}).get(k) for k in ("preset", "title", "sections", "deliverables", "note")},
                           ensure_ascii=False)[:6000] if (prev or {}).get("sections")
                else ("THE PREVIOUS QUOTATION AS PRINTED (its lines were not stored):\n" + prev["printed"][:6000]
                      if (prev or {}).get("printed") else "(none: build it from scratch)"))
    allowed = _stated_numbers(text) | _rc.rates(slug)
    flex = (_prof.get(company["id"]) or {}).get("quote_target_flex_pct")
    feedback, last_err = "", ""
    for _attempt in range(2):
        spec = provider.think_json(
            worker._now_line() + " You write the arguments for a quotation from the OWNER'S decision. JSON: "
            '{"preset": "<one of ' + ", ".join(presets) + '>", "title": "<document title or empty>", "sections": '
            '[{"header": "A ·  SECTION NAME", "items": [{"desc": "<what is delivered>", "components": [{"item": '
            '"<rate card [key]>", "qty": <n>}], "unit": <a price ONLY if he wrote that exact figure, else null>, '
            '"qty": <n>}]}], "deliverables": ["<short bullet>"], "note": "<one line or empty>", '
            '"trimmed": ["<each thing removed or reduced against the previous version, for the owner>"], '
            '"assumptions": ["<each default you chose that he did not state>"]}. '
            "RULES: never price a line yourself: list its rate-card components and code prices it. "
            + (f"The owner decided the price: AED {target:,.0f} before VAT. Re-scope the job so its rate-card price "
               f"lands at or a little above that figure (code then moves every line to exactly {target:,.0f}); trim "
               "by reducing quantities or removing the least essential parts, keep what the client cares about, and "
               "list every trim in 'trimmed'. Never add a discount line. " if target else "")
            + ("Start from the PREVIOUS VERSION below and change only what his words change. " if prev else "")
            + "Never invent counts, dates or deliverables beyond his words, the previous version and the deal record. "
            "Headers in the house style 'A ·  STUDIO & FACILITIES'. No em dashes." + feedback,
            f"OWNER'S DECISION:\n{text}\n\nCHANGES HE ASKED FOR: {intent.get('changes') or '(none stated)'}\n\n"
            f"PREVIOUS VERSION:\n{prev_txt}\n\nOPPORTUNITY: #{deal['id']} {deal.get('title')} (client: {customer})"
            f"\n\nDEAL RECORD:\n{timeline or '(none)'}\n\nRATE CARD:\n{_rc.render(slug) or '(none)'}",
            model=provider.MODEL_FAST, max_tokens=12000, purpose="quote-from-words", company=slug) or {}
        secs = _copy.deepcopy(spec.get("sections") or [])
        if not secs:
            return {"error": "Not built: the instruction did not describe any lines to quote."}
        for s in secs:
            for it in s.get("items") or []:
                if not it.get("components") and it.get("unit") not in (None, "") and \
                        round(float(it["unit"]), 2) not in allowed:
                    it["unit"] = None             # a figure he did not write is never printed
        res = _rc.price_lines(slug, secs, allowed=allowed, target=target, flex_pct=flex)
        blank = [str(i.get("desc") or "a line")[:60] for s in secs for i in (s.get("items") or [])
                 if i.get("unit") in (None, "")]
        if not res.get("error") and not blank:
            spec["sections"] = secs
            if spec.get("preset") not in presets:
                spec["preset"] = (prev or {}).get("preset") or "ai-production"
            spec["tier"] = res.get("tier")
            return spec
        last_err = res.get("error") or f"no price for {'; '.join(blank[:4])}"
        feedback = (f" YOUR LAST ATTEMPT priced at AED {float(res.get('lines_total') or 0):,.0f} on the rate card"
                    + (f" and could not reach AED {target:,.0f}: {last_err}." if target else f": {last_err}.")
                    + " Fix that: trim further (or restore scope) so it lands just above the figure, and use only "
                      "rate-card keys.")
    return {"error": f"Not built: {last_err}"}


def _quote_lines(spec: dict) -> list:
    return [(str(i.get("desc") or ""), float(i.get("qty") or 1), round(float(i.get("unit") or 0), 2))
            for s in (spec or {}).get("sections") or [] for i in (s.get("items") or [])]


def _near(a, b) -> bool:
    """Two texts that differ only in wording: most of their words shared (empty and empty are the same)."""
    def words(x):
        t = " ".join(str(v) for v in x) if isinstance(x, list) else str(x or "")
        return set(re.findall(r"[a-z0-9]{3,}", t.lower()))
    wa, wb = words(a), words(b)
    if not wa and not wb:
        return True
    if not wa or not wb:
        return False
    return len(wa & wb) / max(len(wa), len(wb)) >= 0.8


def _same_quotation(prev_entry: dict | None, sections: list, payment, rounds, other: dict | None = None) -> bool:
    """NOTHING IDENTICAL IS REISSUED (14 Oct 2026, card 1246): an email correction that described what the quotation
    already says ("casting is priced in it") was read as a quotation decision, rebuilt line for line and issued as
    SEN-2026-0043 v5, identical to v4 (AED 76,850). The same lines (count, quantities and prices, in order), the same
    payment split and revision rounds, and descriptions that differ only in wording (most words shared) = the same
    quotation. A real wording change to a line (most words different) still counts as a change."""
    if not prev_entry or not prev_entry.get("spec"):
        return False
    a, b = _quote_lines(prev_entry["spec"]), _quote_lines({"sections": sections})
    if len(a) != len(b) or any((x[1], x[2]) != (y[1], y[2]) for x, y in zip(a, b)):
        return False
    for x, y in zip(a, b):
        wa = set(re.findall(r"[a-z0-9]{3,}", x[0].lower()))
        wb = set(re.findall(r"[a-z0-9]{3,}", y[0].lower()))
        if wa and wb and len(wa & wb) / max(len(wa), len(wb)) < 0.8:
            return False
    old_pay = prev_entry.get("payment") or prev_entry["spec"].get("payment")
    if payment and [str(p).strip().lower() for p in payment] != [str(p).strip().lower() for p in (old_pay or [])]:
        return False
    if rounds and int(rounds) != int(prev_entry["spec"].get("revision_rounds") or 0):
        return False
    # ...and the rest of what prints: the preset (its terms), the title, the note, the deliverables. A change asked for
    # there ("add usage in perpetuity to the note") is a real change and is issued.
    ps = prev_entry["spec"]
    for k in ("note", "deliverables", "title"):
        if (other or {}).get(k) and not _near((other or {}).get(k), ps.get(k)):
            return False
    if (other or {}).get("preset") and (other or {}).get("preset") != ps.get("preset"):
        return False
    return True


def build_quote_from_words(company: dict, deal_id, text: str, intent: dict, for_email: int | None = None) -> dict:
    """Build the quotation his words decide (see the flow note above). Returns {ok, card, number, msg}."""
    from . import quotation as _q
    did = int(deal_id)
    deal = db.one("select id, title, contact_email, account_id from crm_projects where id=%s", (did,))
    if not deal:
        return {"ok": False, "msg": f"Not built: no opportunity #{did}."}
    cur = _deal_quote(did)
    acct = (db.one("select name from crm_accounts where id=%s", (deal["account_id"],)) or {}).get("name") \
        if deal.get("account_id") else ""
    customer = cur["customer"] or acct or re.split(r"\s*(?::|\s-\s)", deal.get("title") or "")[0].strip()
    letter, opt_note = None, ""
    if intent.get("option") and intent.get("mode") == "revise":   # "change option B": that option's own number
        _o = next((o for o in deal_options(did) if (o.get("request") or {}).get("option") == intent["option"]), None)
        if _o:
            cur = {**cur, "number": (_o.get("request") or {}).get("number")}
            _reg = db.setting_get(f"quote_versions:{cur['number']}") or []
            cur["entry"] = next((e for e in reversed(_reg) if _version_is_priced(e)), None)
            letter = intent["option"]
    if intent.get("mode") == "option":
        letter, opt_note = _prepare_option(did)
    number = None if intent.get("mode") in ("new_number", "option") else cur["number"]
    # an option is built FROM the current quotation (his words say how it differs); a scrap ignores the old lines
    prev = (cur["entry"] or {}).get("spec") if cur["entry"] and intent.get("mode") in ("revise", "option") else None
    if not prev and intent.get("mode") == "revise" and cur["number"]:
        # A QUOTATION BUILT FROM ONE TOTAL STORED NO LINES (SEN-2026-0027): its printed text is the starting point
        try:
            from . import documents as _docs
            _d = db.one("select * from company_documents where filename ilike %s and superseded_by is null "
                        "order by id desc limit 1", (f"%Quotation {cur['number']}%",))
            if _d:
                prev = {"printed": _docs.text_of(_d) or "",
                        "preset": (db.one("select request->>'preset' p from tasks where kind='quotation' and "
                                          "request->>'number'=%s order by id desc limit 1", (cur["number"],)) or {}).get("p")}
                if not prev["printed"]:
                    prev = None
        except Exception as _pe:  # noqa: BLE001
            print(f"[quote-flow] previous text: {type(_pe).__name__}: {_pe}", flush=True)
            prev = None
    try:
        pay = _q.split_lines(intent["payment"]) if intent.get("payment") else None
    except ValueError as e:
        return {"ok": False, "msg": f"Not built: {e}."}
    target = intent.get("target")
    if target and intent.get("inclusive"):
        target = round(target / (1 + _q._vat_rate(_q._profile(company["id"]))), 2)
    try:
        if prev and number and not target and not intent.get("changes"):
            # only the terms change (rounds, split): every line copies exactly, by code
            if _same_quotation(cur["entry"], (prev or {}).get("sections") or [], pay, intent.get("rounds")):
                return {"ok": False, "unchanged": True, "number": number,
                        "msg": f"Quotation {number} already says this: nothing reissued."}
            t = reissue_quotation(company["slug"], number, deal_id=did, payment_lines=pay,
                                  revision_rounds=intent.get("rounds"), for_email=for_email)
            notes = []
        else:
            spec = _spec_from_words(company, deal, customer, text, intent, prev, target)
            if spec.get("error"):
                return {"ok": False, "msg": spec["error"]}
            if (intent.get("mode") == "revise" and number and not letter
                    and _same_quotation(cur["entry"], spec.get("sections") or [], pay, intent.get("rounds"),
                                        {k: spec.get(k) for k in ("note", "deliverables", "title", "preset")})):
                return {"ok": False, "unchanged": True, "number": number,
                        "msg": f"Quotation {number} already says this: nothing reissued."}
            notes = []
            # what was trimmed is SCOPE: a claim about prices, tiers or discounts is code's to state, never the model's
            _trim = [str(x) for x in (spec.get("trimmed") or [])
                     if not re.search(r"\b(?:tier|discount|rates?|pric\w*|aed|dirhams?)\b|\d[\d,]{3,}", str(x), re.I)]
            if _trim:
                notes.append("Trimmed to reach your figure: " + "; ".join(_trim[:10]) + ".")
            if spec.get("tier") == "budget":
                notes.append("Priced on the Budget tier of the rate card to reach your figure.")
            if spec.get("assumptions"):
                notes.append("Assumed: " + "; ".join(str(x) for x in spec["assumptions"][:8]) + ".")
            if opt_note:
                notes.append(opt_note)
            t = deliver_quotation(company["slug"], preset=spec.get("preset") or "ai-production", customer=customer,
                                  sections=spec["sections"],
                                  title=(_option_title(letter, spec.get("title") or (prev or {}).get("title"))
                                         if letter else (spec.get("title") or None)), option=letter,
                                  note=spec.get("note") or None, contact_email=deal.get("contact_email"),
                                  deliverables=spec.get("deliverables") or None, deal_id=did, number=number,
                                  payment_lines=pay or ((prev or {}).get("payment")),
                                  revision_rounds=intent.get("rounds") or (prev or {}).get("revision_rounds"),
                                  for_email=for_email, owner_notes=notes)
    except ValueError as e:
        return {"ok": False, "msg": f"Not built: {e}"}
    if not t:
        return {"ok": False, "msg": "Not built: the quotation could not be rendered."}
    db.execute("update tasks set deal_id=%s where id=%s", (did, t["id"]))
    rq = t.get("request") or {}
    if intent.get("mode") in ("scrap", "new_number") and cur["number"] and rq.get("number") != cur["number"]:
        # a separate quotation replaces the old one: its open card stands down
        db.execute("update tasks set status='cancelled', updated_at=now(), request = request || "
                   "jsonb_build_object('superseded_by', %s::bigint) where kind='quotation' and deal_id=%s and "
                   "status='awaiting_approval' and request->>'number'=%s", (t["id"], did, cur["number"]))
    try:
        restamp_proposal_price(did, rq.get("number"), t["id"])
    except Exception:  # noqa: BLE001
        pass
    pipeline.log_deal(did, "note", f"Quotation {rq.get('number')} built from the owner's words "
                                   f"({'scrapped and rebuilt' if intent.get('mode') != 'revise' else 'revised'}), card "
                                   f"#{t['id']}, awaiting his approval.")
    return {"ok": True, "card": t["id"], "number": rq.get("number"),
            "msg": f"Quotation {rq.get('number')} is ready to check on card #{t['id']}: {rq.get('summary', '')}"}


def _fold_files_into_email(em: dict, refs: list, nums: list, did, why: str) -> list:
    """Put files onto an email that is already open: an older version of the same quotation leaves
    (`_replaced_attachments`), everything else stays, and the wording is reconciled off-thread. Returns what was added."""
    ereq = dict(em.get("request") or {})
    cur = list(ereq.get("attach_docs") or [])
    gone = _replaced_attachments(cur, refs, nums)
    have = {a.get("id") for a in cur if a not in gone}
    added = [r for r in refs if r.get("id") not in have]
    ereq["attach_docs"] = [a for a in cur if a not in gone] + added
    if added or gone:
        ereq["attach_changes"] = ([f"Added: {r['filename']}" for r in added]
                                  + [f"Removed (replaced): {a['filename']}" for a in gone])
        store.update_task(em["id"], request=ereq)
        reconcile_attachments(em["id"])
        if did:
            pipeline.log_deal(int(did), "note", f"Approved on {why}; added to email card #{em['id']}: "
                                                + ", ".join(r["filename"] for r in added) + ".")
    return added


def _replaced_attachments(existing: list, refs: list, nums: list) -> list:
    """The attachments a new quotation replaces: filed in the library as the SAME KIND as one coming in (quotation,
    its terms copy) and carrying its number. Never a proposal, brief or anything else, whatever its name."""
    ids = [int(a["id"]) for a in list(existing) + list(refs) if str(a.get("id") or "").isdigit()]
    kind = {int(r["id"]): r.get("kind") for r in db.query("select id, kind from company_documents where id = any(%s)",
                                                           (ids,))} if ids else {}
    incoming = {kind.get(int(r["id"])) for r in refs if str(r.get("id") or "").isdigit()} & {"quotation", "terms"}
    keep_ids = {r.get("id") for r in refs}
    return [a for a in existing if a.get("id") not in keep_ids and str(a.get("id") or "").isdigit()
            and kind.get(int(a["id"])) in incoming and any(n in str(a.get("filename") or "") for n in nums)]


def _quote_to_email(task: dict, company: dict, actor: str) -> dict:
    """APPROVING A QUOTATION MAKES IT LIVE: attached to the email it is for (else the deal's open email, else a new
    cover email to the deal's contact), every older version of the number retired from the library, and the email
    redrafted around it, with the instruction he gave on that email when there was one."""
    from . import documents
    rq = task.get("request") or {}
    number, did = rq.get("number"), task.get("deal_id") or rq.get("deal_id")
    option_line = ""
    if rq.get("option") and did:
        opts = deal_options(int(did))
        waiting = [o for o in opts if o["id"] != task["id"] and o.get("status") in ("awaiting_approval", "awaiting_correction")]
        if waiting:
            nxt = waiting[0]
            if rq.get("for_email"):      # the email keeps waiting, now for the option still to approve
                db.execute("update tasks set request = request || %s::jsonb where id=%s and kind in ('email_reply','email_draft')",
                           (json.dumps({"waiting_quote": nxt["id"]}), int(rq["for_email"])))
                db.execute("update tasks set request = request || %s::jsonb where id=%s",
                           (json.dumps({"for_email": int(rq["for_email"])}), nxt["id"]))
            return {"approved": True, "note": f"Option {rq['option']} approved. The email follows once "
                    + ", ".join(f"Option {(o.get('request') or {}).get('option')} (card #{o['id']})" for o in waiting)
                    + " is approved too."}
        # every option approved: they all travel together; the figures are stated by code
        _all = []
        for o in opts:
            orq = o.get("request") or {}
            _all += [a for a in (orq.get("attach_docs") or []) if a.get("id")]
            _reg = db.setting_get(f"quote_versions:{orq.get('number')}") or []
            from . import proforma as _pf
            _net = _pf.net_of(_reg[-1]) if _reg else 0
            option_line += f" Option {orq.get('option')} ({orq.get('number')}): AED {_net:,.0f} + VAT."
        rq = {**rq, "attach_docs": _all}
        number = " and ".join(str((o.get("request") or {}).get("number")) for o in opts)
    refs = [documents.card_ref(d) for d in (documents.get(int(a["id"]), company["id"])
                                            for a in (rq.get("attach_docs") or []) if a.get("id")) if d]
    if not refs:
        return {"approved": True, "note": f"Quotation {number} approved, but its PDF is not in the library; attach it by hand."}
    try:        # older versions of this number are never offered for an email again
        olds = [d["id"] for d in db.query("select id from company_documents where superseded_by is null and "
                                          "filename ilike %s and id <> all(%s)", (f"%Quotation {number} v%", [r["id"] for r in refs]))]
        if olds:
            documents.supersede(olds, refs[0]["id"])
    except Exception as _se:  # noqa: BLE001
        print(f"[quotation] supersede on approve: {type(_se).__name__}: {_se}", flush=True)
    if did:     # ALREADY SENT (16 Oct 2026, Shama card 1290): the quotation went out on an email before it was approved
        _ids = [r["id"] for r in refs]
        _sent = db.one("select id from tasks where deal_id=%s and kind in ('email_reply','email_draft') and status='done' "
                       "and exists (select 1 from jsonb_array_elements(coalesce(request->'attach_docs','[]'::jsonb)) a "
                       "where (a->>'id')::bigint = any(%s)) order by id desc limit 1", (int(did), _ids))
        if _sent:
            return {"approved": True, "note": f"Quotation {number} approved. It already went to the client on card "
                                              f"#{_sent['id']}, so no new email was drafted."}
    em = store.get_task(int(rq["for_email"])) if rq.get("for_email") else None
    if (not em or em.get("status") not in _OPEN_CARD) and did:
        em = db.one("select * from tasks where deal_id=%s and kind in ('email_reply','email_draft') and status = any(%s) "
                    "order by id desc limit 1", (int(did), list(_OPEN_CARD)))
    if em:
        ereq = dict(em.get("request") or {})
        _nums = re.findall(r"SEN-\d{4}-\d{4}", str(number))
        # ONLY WHAT IS BEING REPLACED GOES (14 Oct 2026, card 1246): the old filter dropped every file whose NAME held
        # the quotation number, which took "Proposal SEN-2026-0043 v4" off the email with the old quotation. A file
        # leaves only when the library files it as the SAME KIND as one coming in (a quotation, its terms copy) and
        # it carries that number; a proposal deck, a brief or any other file stays whatever it is called.
        _gone = _replaced_attachments(ereq.get("attach_docs") or [], refs, _nums)
        ereq["attach_docs"] = refs + [a for a in (ereq.get("attach_docs") or [])
                                      if a not in _gone and a.get("id") not in {r["id"] for r in refs}]
        ereq["attach_changes"] = ([f"Added: {r['filename']}" for r in refs]
                                  + [f"Removed (replaced): {a['filename']}" for a in _gone])
        instr = ereq.pop("pending_instruction", "") or ""
        ereq.pop("waiting_quote", None)
        ereq.pop("card_problem", None)
        store.update_task(em["id"], request=ereq, status="awaiting_approval")
        note = (f"Quotation {number} is now attached to this email ({refs[0]['filename']}). Write the email around it: "
                "say it is attached, reflect what was decided, and state no figure that the quotation does not print.")
        if option_line:
            note = ("The price OPTIONS are attached to this email:" + option_line + " Present them as options for the "
                    "client to choose between, explain briefly how they differ, and state no figure the quotations do not "
                    "print.")
        if instr:
            apply_correction(store.get_task(em["id"]), instr + "\n\n" + note, _quote_checked=True, infer=False)
        else:
            reconcile_attachments(em["id"])
        if did:
            pipeline.log_deal(int(did), "note", f"Quotation {number} approved; email card #{em['id']} redrafted with it attached.")
        return {"approved": True, "email_card": em["id"],
                "note": f"Quotation {number} approved. Email card #{em['id']} is redrafted with it attached; approve that to send."}
    if not did:
        return {"approved": True, "note": f"Quotation {number} approved. It is not on an opportunity, so no email was "
                                          "drafted; ask Talk to send it."}
    deal = db.one("select title, contact_email from crm_projects where id=%s", (int(did),)) or {}
    to = (deal.get("contact_email") or "").strip().lower()
    if not to:
        return {"approved": True, "note": f"Quotation {number} approved, but the opportunity has no contact to email."}
    sk = store.get_skill_by_key(company["id"], "email-handling") or store.get_skill(task.get("skill_id"))
    ereq = {"outbound": True, "deal_id": int(did), "attach_docs": refs,
            "brief": (f"Send our quotation {number} for \"{deal.get('title')}\". It is attached to this email. Continue "
                      "the conversation we already have with them and answer anything still open."),
            "inquiry": {"name": crm._name_of(to) or "", "email": to, "message": "",
                        "subject": f"Quotation {number}, {deal.get('title')}"}}
    t = store.create_task(company["id"], sk["id"], "email_draft", ereq)
    db.execute("update tasks set deal_id=%s where id=%s", (int(did), t["id"]))
    pipeline.log_deal(int(did), "note", f"Quotation {number} approved; cover email drafted as card #{t['id']}.")
    return {"approved": True, "email_card": t["id"],
            "note": f"Quotation {number} approved. The cover email is being drafted as card #{t['id']}; approve that to send."}


def note_redirect(deal_id, note: str) -> str:
    """A NOTE ON THE DEAL REDIRECTS IT (owner, 14 Oct 2026: "if I update the notes with the information ... what would
    be the way to re-trigger the next flow"). The newest open email card on the deal is redrafted from the note (and
    when the note decides the quotation, the quotation is built first: the same path as saying it on the card);
    with no open email, a quotation decision still builds the quotation. Runs on a thread; returns a line to say."""
    if not str(deal_id or "").isdigit() or not (note or "").strip():
        return ""
    em = db.one("select * from tasks where deal_id=%s and kind in ('email_reply','email_draft') and status in "
                "('awaiting_approval','awaiting_correction') and coalesce(request->>'waiting_quote','')='' "
                "order by id desc limit 1", (int(deal_id),))
    intent = None if em else _quote_intent(note)
    if not em and not intent:
        return ""

    def _run():
        try:
            if em:
                apply_correction(store.get_task(em["id"]), "NEW NOTE ON THE OPPORTUNITY (the owner's own): " + note
                                 + "\n\nRecheck the opportunity's notes and redraft this email accordingly.", infer=False)
            else:
                from . import touch
                p = db.one("select company from crm_projects where id=%s", (int(deal_id),)) or {}
                co = store.get_company_by_slug(touch._slug_for(p.get("company") or "") or "sensa")
                r = build_quote_from_words(co, int(deal_id), note, intent)
                if r.get("unchanged"):
                    return
                notifications.notify(("Quotation built from your note" if r.get("ok") else "Quotation not built from your note"),
                                     r.get("msg") or "", priority="high", category="approval",
                                     company_id=(co or {}).get("id"), target_type="task" if r.get("card") else "deal",
                                     target_id=str(r.get("card") or deal_id))
        except Exception as e:  # noqa: BLE001
            print(f"[note-redirect] deal {deal_id}: {type(e).__name__}: {e}", flush=True)
    threading.Thread(target=_run, daemon=True).start()
    return (f"Redrafting email card #{em['id']} from this note." if em
            else "Building the quotation this note decides; it lands in the Inbox for approval.")


def _quote_card_feedback(task: dict, skill: dict, company: dict, text: str) -> bool:
    """FEEDBACK ON A QUOTATION CARD NEVER LEAVES THE PROPOSAL CONTRADICTING IT, AND NEVER BUYS NEW IMAGES
    (owner, 29 Sep 2026). Haiku only CLASSIFIES his words; code does the rest:
      price  (a discount, a target figure)  -> the quotation is reissued with the discount printed as its own line
                                               (a target becomes that discount, computed by code), and ONLY the
                                               proposal's pricing page is re-stamped (restamp_proposal_price)
      scope  (add or remove deliverables, days, a shoot, a line) -> creative proposal: text-only revision that
                                               re-issues the quotation for the new scope and rewrites the copy, no
                                               location/concept/script/frames; words-led: the deck text is revised
                                               and the live quotation card stands down, so approving the proposal
                                               issues the matching next version
      wording (about the deck's words only) -> the proposal's copy is revised, text only
    Both cards come back for approval. Returns True when handled here."""
    try:
        rq = task.get("request") or {}
        number = rq.get("number")
        if not number:
            return False
        p = (store.get_task(int(rq["proposal_card"])) if rq.get("proposal_card") else None) or db.one(
            "select * from tasks where request->>'kind' in ('creative_proposal','proposal') and "
            "request->>'quotation_number'=%s and status not in ('rejected','cancelled') order by id desc limit 1", (number,))
        c = provider.think_json(
            "Classify the owner's feedback on a QUOTATION card. JSON {\"type\": \"price\" | \"scope\" | \"wording\", "
            "\"discount_pct\": <number or null, ONLY if he states a percentage>, \"target_net\": <number or null, ONLY if "
            "he states a total figure; say whether it is before VAT in target_incl_vat>, \"target_incl_vat\": false}. "
            "price = the same scope for less (a discount, a target, a round figure); scope = adding or removing "
            "deliverables, days, a shoot, crew, a line; wording = the words on the documents only.",
            text[:1500], model=provider.MODEL_ROUTER, purpose="quote-feedback-route", company=company.get("slug")) or {}
        kind = str(c.get("type") or "").lower()
        said = _stated_numbers(text)
        did = task.get("deal_id") or rq.get("deal_id") or (p or {}).get("deal_id")

        def _note(msg: str) -> None:
            store.update_task(task["id"], status="done",
                              draft=(task.get("draft") or "").split("\n\nYour change:")[0] + f"\n\nYour change: {text.strip()[:200]}\n{msg}")
            store.log_decision(task["id"], skill["id"] if skill else None, "owner", "correct", note=text)

        if kind == "price":
            pct = c.get("discount_pct")
            if pct in (None, "") and c.get("target_net") not in (None, ""):
                reg = db.setting_get(f"quote_versions:{number}") or []
                net = sum(float(i.get("unit") or 0) * float(i.get("qty") or 1)
                          for s_ in ((reg[-1].get("spec") or {}).get("sections") or []) for i in (s_.get("items") or [])) if reg else 0
                tgt = float(c["target_net"])
                if round(tgt, 2) not in said:
                    return False
                if c.get("target_incl_vat"):
                    from . import quotation as _q
                    tgt = round(tgt / (1 + _q._vat_rate(_q._profile(company["id"]))), 2)
                if not (0 < tgt < net):
                    tg.send(f"Card #{task['id']}: AED {tgt:,.0f} is not below the current total, so nothing was changed.")
                    return True
                pct = round((1 - tgt / net) * 100, 4)
                said = said | {pct}
            if pct in (None, "") or round(float(pct), 4) not in {round(float(x), 4) for x in said}:
                return False        # no figure of his own: the ordinary path handles it
            t = reissue_quotation(company["slug"], number, discount_pct=float(pct), deal_id=did, said=text + f" {pct}")
            _note(f"Reissued as the next version with a {float(pct):g}% discount line: card #{t['id']}. Only the proposal's "
                  "pricing page is being re-stamped (no new images).")
            restamp_proposal_price(did, number, t.get("id"))
            return True
        if not p:
            return False
        pk = (p.get("request") or {}).get("kind")
        if kind == "scope":
            if pk == "creative_proposal":
                from . import creative
                creative.revise(p, text, force_plan={"quote": True, "copy": True, "note": "quotation amendment: scope"})
                _note(f"Scope change sent to the proposal on card #{p['id']}: the quotation is re-issued for the new scope "
                      "and the pages' wording updated, with NO new images. Both come back for approval.")
                return True
            _revise_proposal(p, store.get_skill(p["skill_id"]) or skill, company, text, quote_card=None)
            db.execute("update tasks set status='cancelled', updated_at=now(), request = request || %s::jsonb where id=%s",
                       (json.dumps({"cancelled_reason": "scope changed: approving the revised proposal issues the next version"}),
                        task["id"]))
            pr = dict((store.get_task(p["id"]) or {}).get("request") or {})
            pr.pop("approved", None)
            store.update_task(p["id"], request=pr, status="awaiting_approval")
            return True
        if kind == "wording":
            if pk == "creative_proposal":
                from . import creative
                creative.revise(p, text, force_plan={"copy": True, "note": "wording only"})
                _note(f"Wording change sent to the proposal on card #{p['id']} (text only, no new images).")
                return True
            return False    # the words-led deck branch below handles it
    except Exception as _e:  # noqa: BLE001
        print(f"[quote-feedback] {type(_e).__name__}: {_e}", flush=True)
    return False


def _proposal_sent(p: dict) -> dict | None:
    """The sent email that carried this proposal card's deck (any version of it), or None."""
    rq = p.get("request") or {}
    num = rq.get("quotation_number") or ""
    return db.one("select id from tasks where deal_id=%s and kind in ('email_reply','email_draft') and status='done' "
                  "and (request->>'proposal_card' = %s or exists (select 1 from jsonb_array_elements("
                  "coalesce(request->'attach_docs','[]'::jsonb)) a where a->>'filename' ilike %s)) "
                  "order by id desc limit 1", (p.get("deal_id") or rq.get("deal_id"), str(p["id"]),
                                                f"%Proposal%{num}%" if num else "%Proposal%"))


def restamp_proposal_price(deal_id, number: str, quote_card: int | None = None, force: bool = False) -> int | None:
    """The proposal on this deal that carries `number` gets its pricing page re-stamped from the live version, off
    the request path. Creative decks: creative.adopt_quotation (no new images). Words-led decks: the spec is
    re-rendered with deck.investment_from_quotation. Returns the proposal card id, or None."""
    if not deal_id or not number:
        return None
    p = db.one("select * from tasks where deal_id=%s and request->>'kind' in ('creative_proposal','proposal') and "
               "request->>'quotation_number'=%s and status not in ('rejected','cancelled') order by id desc limit 1",
               (int(deal_id), number))
    if not p and any((o.get("request") or {}).get("number") == number for o in deal_options(int(deal_id))):
        # an OPTION's number is not on the deck: the deck carries Option A's, and its page lists every option
        p = db.one("select * from tasks where deal_id=%s and request->>'kind' in ('creative_proposal','proposal') and "
                   "status not in ('rejected','cancelled') order by id desc limit 1", (int(deal_id),))
    if not p:
        return None
    # A PROPOSAL THAT WENT OUT IS LEFT ALONE (owner, 16 Oct 2026, Shama card 815): a later price change re-opened the
    # approved, sent Qabilah deck and re-wrote it. A sent deck is the client's record; the owner is asked instead.
    _sent = None if force else _proposal_sent(p)
    if _sent:
        try:
            notifications.notify(f"Proposal not changed: {number} moved on after it was sent",
                                 f"The proposal on card #{p['id']} went to the client on email #{_sent['id']}. Quotation "
                                 f"{number} has changed since, and the proposal was left as sent. If a new deck should go, "
                                 f"ask Talk to update the proposal pricing on opportunity #{deal_id}.",
                                 company_id=p["company_id"], target_type="deal", target_id=int(deal_id),
                                 dedup_key=f"deal:{int(deal_id)}:proposal-sent-{number}")
        except Exception:  # noqa: BLE001
            pass
        return None

    def _go():
        try:
            if (p.get("request") or {}).get("kind") == "creative_proposal":
                from . import creative
                creative.adopt_quotation(p["id"], number, quote_card)
                return
            co = store.get_company(p["company_id"]) or {}
            req = dict(p.get("request") or {})
            spec = dict(req.get("deck_spec") or {})
            qf = _quotation_facts(number)
            if not (spec and qf):
                return
            stamped = deck.investment_from_quotation(qf)
            _opts = deal_options(int(deal_id))
            if len(_opts) > 1:      # the deck shows every option side by side, never just one of them
                _of = []
                for o in _opts:
                    orq = o.get("request") or {}
                    f = _quotation_facts(orq.get("number")) or {}
                    _of.append({"letter": orq.get("option"), "title": orq.get("title") or o.get("title"),
                                "net": f.get("net"), "currency": f.get("currency")})
                stamped = deck.investment_from_options(_of)
            spec["investment"] = {**(spec.get("investment") or {}), "rows": stamped["rows"], "headline": stamped["headline"],
                                  "blurb": ""}
            ver = int(req.get("version") or 1) + 1
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            out = deck.render(co, req.get("customer") or co.get("name"), spec, label=req.get("label"), out_dir=QUOTES_DIR,
                              filename=f"proposal-{co.get('slug')}-{stamp}-{secrets.token_hex(3)}-v{ver}.pdf",
                              cover_path=req.get("cover"))
            name = _proposal_name(req.get("customer") or co.get("name"), number, ver, stamp)
            old_ids = [d.get("id") for d in (req.get("attach_docs") or []) if d.get("id")]
            doc, _filed = _file_proposal_pdf(co, req.get("customer") or co.get("name"), name, out["path"], deal_id,
                                             number, supersede=old_ids)
            req.update({"deck_spec": spec, "version": ver, "title": name, "file": out["path"],
                        "attach_docs": [{"id": doc["id"], "filename": doc["filename"], "mime": doc["mime"], "size": doc["size"]}]})
            req.pop("approved", None)
            store.update_task(p["id"], request=req, title=name, status="awaiting_approval",
                              draft=(p.get("draft") or "").split("\n\nPricing page updated")[0]
                              + f"\n\nPricing page updated to quotation {number} ({stamped['headline']}).")
            if quote_card:
                db.execute("update tasks set request = request || %s::jsonb where id=%s",
                           (json.dumps({"proposal_card": p["id"]}), int(quote_card)))
        except Exception as _e:  # noqa: BLE001
            print(f"[restamp] {type(_e).__name__}: {_e}", flush=True)
    threading.Thread(target=_go, daemon=True).start()
    try:
        pipeline.log_deal(int(deal_id), "note", f"Quotation {number} changed outside the proposal: pricing page of card "
                                                f"{p['id']} re-stamped from it (no other page rebuilt).")
    except Exception:  # noqa: BLE001
        pass
    return p["id"]


def _quotation_facts(number: str | None) -> dict | None:
    """The real quotation's lines and net figure, so a deck can never contradict it."""
    if not number:
        return None
    reg = db.setting_get(f"quote_versions:{number}") or []
    if not reg:
        return None
    spec = (reg[-1].get("spec") or {})
    net = sum(float(i.get("unit") or 0) * float(i.get("qty") or 1)
              for sec in (spec.get("sections") or []) for i in sec.get("items", []))
    return {"number": number, "sections": spec.get("sections"), "net": round(net, 2), "currency": "AED"}


def _proposal_name(customer: str, quotation_number: str | None, version: int, stamp: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9 -]", "", customer or "")[:60].strip() or "Proposal"
    return (f"{safe} - Proposal{' ' + quotation_number if quotation_number else ''}"
            f"{' v' + str(version) if version > 1 else ''} - {stamp}.pdf")


def _file_proposal_pdf(co: dict, customer: str, name: str, path: str, deal_id, quotation_number: str | None,
                       supersede: list | None = None, archive_prefix: str | None = None,
                       kind: str = "proposal") -> tuple[dict, str | None]:
    """Library row (on the deal) + the client's Drive folder, earlier versions of this proposal into the
    folder's Archive and retired in the library. Returns (doc, client folder name or None)."""
    data = open(path, "rb").read()
    # client work: recorded in the library, filed ONLY in the client folder (never also in Documents)
    doc = documents.save(co["id"], co.get("slug") or "", name, "application/pdf", data, kind=kind,
                         uploaded_by="cortex", push=False, deal_id=int(deal_id) if deal_id else None)
    filed = None
    try:                                       # same client-folder rule as quotations
        from . import drive as _drive
        parent = ((profile.get(co["id"]) or {}).get("clients_drive_folder") or "").strip()
        client = (customer or "").split(",")[0].strip()
        if parent and client:
            tok = _drive.access_token()
            f = _drive.ensure_client_folder(client, parent, token=tok)
            if f.get("id"):
                _fid = _drive.upload_to_folder(f["id"], name, "application/pdf", data, token=tok)
                db.execute("update company_documents set drive_id=%s, client=%s where id=%s",
                           (_fid, f["name"], doc["id"]))
                try:      # latest at the top, earlier versions of THIS client's proposal in Archive
                    safe = re.sub(r"[^A-Za-z0-9 -]", "", customer or "")[:60].strip()
                    _drive.archive_superseded(f["id"], archive_prefix or f"{safe} - Proposal", {name}, token=tok)
                except Exception:  # noqa: BLE001
                    pass
                filed = f["name"]
    except Exception:  # noqa: BLE001 — the card must survive a Drive hiccup
        pass
    if filed:      # every deck PDF gets its Google Slides twin beside it, on a thread (owner, 23 Nov 2026)
        try:
            from . import slides as _slides
            _slides.start_twin(doc["id"])
        except Exception:  # noqa: BLE001
            pass
    if supersede:
        try:
            documents.supersede([int(i) for i in supersede if i], doc["id"])
        except Exception:  # noqa: BLE001
            pass
    return doc, filed


def _proposal_summary(co: dict, customer: str, out: dict, filed: str | None, quotation_number: str | None,
                      version: int = 1, changed: str = "") -> str:
    try:      # real film titles read far better than YouTube ids
        titles = [r["title"] for r in db.query(
            "select title from media_assets where youtube_video_id = any(%s)", (out["films"],))] \
            if out.get("films") else []
    except Exception:  # noqa: BLE001
        titles = []
    head = (f"Proposal deck {'revised, v' + str(version) if version > 1 else 'built'} for {customer or co['name']}"
            + (f" against quotation {quotation_number}" if quotation_number else "") + ".")
    if changed:
        head += f"\n\nYour change: {changed.strip()[:400]}"
    return (head + f"\n\n{out['pages']} pages. The PDF is attached to this card"
            + (f" and filed to the {filed} client folder on Drive" if filed else "") + ".\n\n"
            + ("Sample films included: " + ", ".join(titles) + "\n\n" if titles else
               ("Sample films: " + str(len(out.get("films") or [])) + " from the media library.\n\n"
                if out.get("films") else "No sample films were included.\n\n"))
            + "Nothing has been sent. Reply on this card (or tell Talk) with any change and I rebuild the deck. "
            + "Approve it when you are happy: the quotation then comes up as its own card for you to check and "
              "approve, and the email to the client with both attached is drafted once both are approved.")


def _revise_proposal(task: dict, skill: dict, company: dict, text: str, quote_card: dict | None = None) -> bool:
    """His feedback on a proposal card REBUILDS THE DECK (owner, 15 Sep 2026): the spec is revised from his
    words, rendered again as the next version, filed over the last one, and the same card carries it. The
    cover is kept unless the feedback is about the cover. Returns False when the card holds no spec."""
    req = dict(task.get("request") or {})
    spec = req.get("deck_spec") or {}
    if not spec:
        return False
    did = task.get("deal_id") or req.get("deal_id")
    customer = req.get("customer") or (_deal_client_name(int(did)) if did else "") or company["name"]
    qn = req.get("quotation_number")
    facts = ""
    if did:
        facts = _deal_facts(company, int(did), budget=30_000)
        if facts:
            facts = "DEAL RECORD (reference only; keep every fact true to it):\n" + facts
    new = deck.revise_spec(company, customer, spec, text, _quotation_facts(qn), facts) or spec
    # FILMS HE NAMES IN THE REPLY reach the Our work page by code (17 Sep 2026: "show China Innovation
    # Center" on card 725 could not work, the writer is barred from naming films). "drop / remove /
    # take out <film>" takes it off; otherwise the named film leads the page.
    fid = deck.drive_folder_in_text(text) or ((spec.get("photos") or {}).get("folder")
                                              if deck.photo_names_in_text(text) else None)
    folder_cover = None
    if fid:   # a Drive folder of photographs in his reply becomes a photography page (17 Sep 2026); frames he
        # names ("use MHP01150, MHT00028 ...") are taken by file name, in his order
        got = deck.fetch_drive_photos(fid, os.path.join(QUOTES_DIR, f"photos-{task['id']}"),
                                      names=deck.photo_names_in_text(text) or None)
        if got.get("missing"):
            notifications.notify(f"Card #{task['id']}: photos not found in the folder: " + ", ".join(got["missing"]),
                                 "Check the file names.", category="approval", company_id=task.get("company_id"),
                                 target_type="task", target_id=str(task["id"]))
        if got.get("cover"):   # a picture he named "cover" in that folder becomes the deck's cover (ORA, 14 Dec 2026)
            folder_cover = got["cover"]
        if got.get("images"):
            new["photos"] = {**(new.get("photos") or {}), "folder": fid, "images": got["images"],
                             "heading": (new.get("photos") or {}).get("heading") or "Event photography",
                             "intro": (new.get("photos") or {}).get("intro")
                             or f"A selection of our event photography ({got['total']} frames in the set you can view in full)."}
            if did:
                pipeline.log_deal(int(did), "note", f"Photography page added to the proposal from Drive folder "
                                                    f"'{got.get('name')}' ({len(got['images'])} of {got['total']} photos shown).")
    named = deck.films_in_text(company["id"], text)
    if named:
        sm = dict(new.get("samples") or spec.get("samples") or {})
        have = [v for v in (sm.get("video_ids") or (spec.get("samples") or {}).get("video_ids") or []) if v]
        # REMOVAL INTENT in any tense or wording (card 868, 23 Sep 2026: "I've removed that tag ... put another one
        # in there instead" named the film and did not match "remove", so the film he wanted OUT was pinned
        # to LEAD the page). Removed films are remembered on the spec so no refill brings them back.
        if re.search(r"\b(drop\w*|remov\w*|take[ns]? (?:out|off)|took (?:out|off)|without|no longer|swap\w*|"
                     r"replac\w*|instead|wrong|mistake|shouldn'?t|should not|don'?t want|not (?:be )?in)\b", text, re.I):
            sm["video_ids"] = [v for v in have if v not in named]
            sm["dropped"] = sorted(set(sm.get("dropped") or []) | set(named))
        elif deck.solo_film_asked(text):   # "only the District IO film": that one film, full frame, no refill
            sm["video_ids"] = named[:1]
            sm["named"] = sorted(set(sm.get("named") or []) | set(named[:1]))
            sm["dropped"] = sorted((set(sm.get("dropped") or []) | set(have)) - set(named[:1]))
            sm["solo"] = True
        else:
            sm["video_ids"] = (named + [v for v in have if v not in named])[:3]
            sm["named"] = sorted(set(sm.get("named") or []) | set(named))
            sm.pop("solo", None)
        new["samples"] = sm
    ver = int(req.get("version") or 1) + 1
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    same_cover = ((new.get("cover") or {}).get("image_subject") or "") == ((spec.get("cover") or {}).get("image_subject") or "")
    out = deck.render(company, customer, new, label=req.get("label"), out_dir=QUOTES_DIR,
                      filename=f"proposal-{company.get('slug')}-{stamp}-{secrets.token_hex(3)}-v{ver}.pdf",
                      cover_path=folder_cover or (req.get("cover") if same_cover else None))
    name = _proposal_name(customer, qn, ver, stamp)
    old_ids = [d.get("id") for d in (req.get("attach_docs") or []) if d.get("id")]
    doc, filed = _file_proposal_pdf(company, customer, name, out["path"], did, qn, supersede=old_ids)
    req.update({"title": name, "file": out["path"], "deck_spec": new, "cover": out.get("cover"),
                "version": ver, "customer": customer,
                "attach_docs": [{"id": doc["id"], "filename": doc["filename"], "mime": doc["mime"],
                                 "size": doc["size"]}]})
    summary = _proposal_summary(company, customer, out, filed, qn, version=ver, changed=text)
    # revised from the QUOTATION card: the proposal card keeps its status (approved stays approved) and the
    # new deck replaces the old one on the quotation card, where the email is drafted from
    if quote_card is None and qn:   # a reply on the PROPOSAL card also refreshes the deck on its live quotation card
        quote_card = db.one("select * from tasks where kind='quotation' and request->>'number'=%s and "
                            "status='awaiting_approval' order by id desc limit 1", (qn,))
    keep = "awaiting_approval"
    store.update_task(task["id"], request=req, draft=summary, title=name, status=keep,
                      attempts=(task.get("attempts") or 0) + 1)
    store.log_decision(task["id"], skill["id"], "owner", "correct", note=text,
                       snapshot={"version": ver, "doc": doc["id"]})
    try:   # an email already waiting with the old deck takes the new one
        refresh_proposal_email(task["id"])
    except Exception as _re:  # noqa: BLE001 - the revision stands
        print(f"[proposal] email refresh: {type(_re).__name__}: {_re}", flush=True)
    if quote_card:
        try:
            qreq = dict(quote_card.get("request") or {})
            keep_docs = [a for a in (qreq.get("attach_docs") or []) if "Proposal" not in str(a.get("filename") or "")]
            qreq["attach_docs"] = keep_docs + [{"id": doc["id"], "filename": doc["filename"], "mime": doc["mime"],
                                                "size": doc["size"]}]
            store.update_task(quote_card["id"], request=qreq, status="awaiting_approval",
                              draft=(quote_card.get("draft") or "").split("\n\nDeck revised")[0]
                              + f"\n\nDeck revised to v{ver} from your note ({text.strip()[:160]}): {doc['filename']} "
                                "is attached here in place of the earlier version.")
            store.log_decision(quote_card["id"], quote_card.get("skill_id"), "owner", "correct", note=text,
                               snapshot={"deck_version": ver, "doc": doc["id"]})
        except Exception as _qe:  # noqa: BLE001
            print(f"[proposal] quote card re-attach: {type(_qe).__name__}: {_qe}", flush=True)
    if did:
        pipeline.log_deal(int(did), "note", f"Proposal revised to v{ver} from the owner's feedback: "
                                            f"{text.strip()[:220]}. Card {task['id']}.")
    _maybe_propose_rule(task, skill, text, json.dumps(spec, ensure_ascii=False)[:3000],
                        json.dumps(new, ensure_ascii=False)[:3000])
    return True


_OPEN_CARD = ("new", "drafting", "awaiting_approval", "awaiting_correction", "queued")


def refresh_proposal_email(proposal_task_id: int) -> int | None:
    """A REVISED DECK REPLACES THE OLD ONE ON ITS OPEN EMAIL (21 Sep 2026). Shama: the email card (831) was already
    drafted with deck v3 and quotation v3 when the client confirmed the delivery date; revising the proposal made
    v4 of both, and the waiting email would still have sent v3. The open email card created from this proposal
    (`request.proposal_card`) gets the latest deck and the live quotation's PDF in place of the old ones; any
    other attachment on it stays. The proposal card then closes again: its email already exists. Returns the
    email card's id, or None when no such email is open."""
    from . import documents
    p = store.get_task(int(proposal_task_id)) or {}
    preq = p.get("request") or {}
    em = db.one("select * from tasks where kind in ('email_draft','email_reply') and status = any(%s) and "
                "request->>'proposal_card'=%s order by id desc limit 1", (list(_OPEN_CARD), str(proposal_task_id)))
    number = preq.get("quotation_number")
    if not em or not number:
        return None
    qcard = db.one("select * from tasks where kind='quotation' and request->>'number'=%s and status in "
                   "('awaiting_approval','done') order by id desc limit 1", (number,)) or {}
    ids = [a.get("id") for a in (preq.get("attach_docs") or [])[:1]]
    ids += [a.get("id") for a in ((qcard.get("request") or {}).get("attach_docs") or [])
            if re.search(r"quotation", a.get("filename") or "", re.I)]
    fresh = [documents.card_ref(d) for d in (documents.get(int(i), p.get("company_id")) for i in ids if i) if d]
    if len(fresh) < 2:
        return None
    ereq = dict(em.get("request") or {})
    other = [a for a in (ereq.get("attach_docs") or [])
             if number not in str(a.get("filename") or "") and int(a.get("id") or 0) not in {f["id"] for f in fresh}]
    ereq["attach_docs"] = fresh + other
    store.update_task(em["id"], request=ereq)
    reconcile_attachments(em["id"])
    store.update_task(p["id"], status="done",
                      draft=(p.get("draft") or "") + f"\n\nThe revised deck and quotation replaced the earlier versions "
                                                     f"on the waiting email, card #{em['id']}: "
                                                     + " and ".join(f["filename"] for f in fresh[:2]) + ".")
    if p.get("deal_id") or preq.get("deal_id"):
        pipeline.log_deal(int(p.get("deal_id") or preq["deal_id"]), "note",
                          f"Proposal revised on card {p['id']}; email card {em['id']} now carries "
                          + " and ".join(f["filename"] for f in fresh[:2]) + ".")
    return em["id"]


def _quotation_card_for(number: str) -> dict | None:
    return db.one("select * from tasks where kind='quotation' and request->>'number'=%s and status in "
                  "('awaiting_approval','done') order by id desc limit 1", (number,))


def _proposal_approved(task: dict, skill: dict, company: dict, actor: str, number: str) -> dict:
    """The proposal is approved. The quotation card for its number is the other half of the gate: already
    approved -> the email is drafted now; not yet -> it is (re)opened for approval and the proposal closes."""
    req = dict(task.get("request") or {})
    req["approved"] = True
    store.update_task(task["id"], request=req, status="done")
    q = _quotation_card_for(number)
    if not q:
        return {"approved": True, "note": f"Proposal approved, but no quotation card exists for {number}. Ask Talk to "
                                          "issue it, then approve that card and the email follows."}
    db.execute("update tasks set request = request || %s::jsonb where id=%s",
               (json.dumps({"proposal_card": task["id"]}), q["id"]))
    if (q.get("request") or {}).get("approved"):
        return _draft_proposal_email(task, skill, company, actor, number)
    if q.get("status") != "awaiting_approval":
        db.execute("update tasks set status='awaiting_approval', updated_at=now() where id=%s", (q["id"],))
    return {"approved": True, "note": f"Proposal approved. Now check quotation {number} on card #{q['id']} and "
                                      "approve it; the email with both attached follows."}


def _approve_quotation_card(task: dict, skill: dict, company: dict, actor: str) -> dict:
    """Approving a quotation card. Issued from a proposal: the other half of the gate (the proposal already
    approved -> the email is drafted now; else the proposal is what to approve next). A stand-alone quotation
    (Talk, a prep card) simply closes as before."""
    rq = dict(task.get("request") or {})
    rq["approved"] = True
    store.update_task(task["id"], request=rq, status="done")
    store.log_decision(task["id"], skill["id"] if skill else None, actor, "approve",
                       snapshot={"quotation": rq.get("number")})
    pid = rq.get("proposal_card")
    if not pid:      # EVERY QUOTATION'S APPROVAL MAKES IT LIVE (owner, 14 Oct 2026), not only a proposal's
        return _quote_to_email(store.get_task(task["id"]) or task, company, actor)
    p = store.get_task(int(pid))
    if not p:
        return {"approved": True, "note": "Quotation approved."}
    if (p.get("request") or {}).get("approved"):
        return _draft_proposal_email(p, store.get_skill(p["skill_id"]) or skill, company, actor, rq.get("number"))
    if p.get("status") != "awaiting_approval":
        db.execute("update tasks set status='awaiting_approval', updated_at=now() where id=%s", (p["id"],))
    return {"approved": True, "note": f"Quotation approved. Now approve the proposal on card #{p['id']} and the "
                                      "email with both attached follows."}


def _draft_proposal_email(task: dict, skill: dict, company: dict, actor: str, number: str) -> dict:
    """THE SECOND APPROVAL DRAFTS THE EMAIL (owner, 19 Sep 2026: "why would I have to go into Talk and ask it
    to draft it if I've approved it?"). First approval of a proposal card issues its quotation and restamps
    the deck with the real figures; approving the card AGAIN says the figures are right, so the cover email
    is created here exactly as Talk's draft_email would: an email_draft card to the deal's primary contact,
    the final deck and the quotation PDF attached, linked to the deal. The normal drafting path then continues
    the deal's real thread from the mailbox that owns it (_adopt_existing_thread) and writes it under the
    email-handling rules. Nothing sends until that email card is approved with the PIN. THIS CARD CLOSES the
    moment the email draft exists (owner, 21 Sep 2026: "once it's approved then no need to have a card, period":
    card 815 sat in the Inbox with an Approve button after its email 831 was already drafted). A block keeps
    it open, with the reason on its face."""
    from . import documents
    req = dict(task.get("request") or {})
    if req.get("set_id"):        # a treatment's quotation was approved: the SET's email, never one per treatment
        from . import creative
        return creative.set_email(req["set_id"], company, actor)
    did = task.get("deal_id") or req.get("deal_id")
    def keep(note: str) -> dict:
        # THE REASON GOES ON THE CARD (19 Sep 2026): card 775 was approved several times and looked unchanged
        # each time, because the block reason only travelled back as a passing message.
        base = (task.get("draft") or "").split("\n\nEMAIL NOT DRAFTED:")[0]
        store.update_task(task["id"], status="awaiting_approval", draft=f"{base}\n\nEMAIL NOT DRAFTED: {note}")
        notifications.notify(f"Email not drafted for proposal card #{task['id']}", note, priority="high",
                             category="approval", company_id=task.get("company_id"), target_type="task",
                             target_id=str(task["id"]))
        return {"blocked": True, "error": note}
    if not did:
        return keep(f"Quotation {number} is issued, but this proposal is not on an opportunity, so I do not "
                    "know who to write to. Ask Talk to draft the email and attach both.")
    deal = db.one("select id, title, contact_email from crm_projects where id=%s", (int(did),)) or {}
    to = (deal.get("contact_email") or "").strip().lower()
    if not to:
        # the deal has no contact of its own: the client ACCOUNT's one person is who we are dealing with
        acc = db.one("select account_id from crm_projects where id=%s", (int(did),)) or {}
        ppl = db.query("select email, first_name, last_name from crm_master where account_id=%s and "
                       "coalesce(email,'')<>'' order by id limit 6", (acc["account_id"],)) if acc.get("account_id") else []
        if len(ppl) == 1:
            to = ppl[0]["email"].strip().lower()
            crm.add_deal_contact(int(did), to, primary=True)
        elif ppl:
            return keep(f"Opportunity #{did} has no contact, and its client account has several people: "
                        + ", ".join(f"{(p.get('first_name') or '').strip()} {(p.get('last_name') or '').strip()} "
                                    f"<{p['email']}>" for p in ppl)
                        + ". Tell Talk which one is the contact on this opportunity, then approve again.")
        else:
            return keep(f"Opportunity #{did} has no contact to write to, and nobody is on its client account. "
                        "Tell Talk the contact's name and email for this opportunity, then approve again.")
    qcard = db.one("select * from tasks where kind='quotation' and request->>'number'=%s and status in "
                   "('awaiting_approval','done') order by id desc limit 1", (number,)) or {}
    # the deck is THIS card's latest; the quotation PDF is whatever else the quotation card carries
    ids = [a.get("id") for a in (req.get("attach_docs") or [])[:1]]
    ids += [a.get("id") for a in ((qcard.get("request") or {}).get("attach_docs") or [])
            if re.search(r"quotation", a.get("filename") or "", re.I)]
    refs, seen = [], set()
    for i in ids:
        d = documents.get(int(i), company["id"]) if i else None
        if d and d["id"] not in seen:
            seen.add(d["id"])
            refs.append(documents.card_ref(d))
    if len(refs) < 2:
        return keep(f"I could not find both PDFs for {number} in the library (found: "
                    f"{', '.join(r['filename'] for r in refs) or 'none'}), so no email was drafted.")
    _open = db.one("select id from tasks where company_id=%s and kind in ('email_reply','email_draft') and "
                   "status = any(%s) and lower(request->'inquiry'->>'email')=%s order by id desc limit 1",
                   (company["id"], list(_OPEN_CARD), to))
    if _open:
        # ONE EMAIL PER PERSON, AND THE APPROVAL STILL COUNTS (Al Barsha cards 1341 / 1351, 20 Oct 2026): the open email
        # to Randa already carried Option A's proposal and quotation, and approving Option B's proposal and quotation
        # was REFUSED ("correct or cancel that card"), so the owner could not get the retainer files onto the email at
        # all. The open email is the email: this approval adds its files to it and the wording follows.
        em = store.get_task(_open["id"]) or {}
        if em.get("status") == "drafting":
            return keep(f"The open email to {to} (card #{em['id']}) is being written right now. Approve this card again "
                        "in a minute and its files will be added to that email.")
        added = _fold_files_into_email(em, refs, re.findall(r"SEN-\d{4}-\d{4}", str(number or "")), did,
                                       f"proposal card {task['id']}")
        msg = (f"Figures confirmed. Added to the open email to {to}, card #{em['id']}: "
               + (", ".join(r["filename"] for r in added) if added else "its files were already on it")
               + ". Approve that card to send.")
        store.update_task(task["id"], status="done", draft=msg)
        store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"email_card": em["id"], "quotation": number})
        return {"approved": True, "email_card": em["id"], "note": msg}
    sk = (store.get_skill_by_key(company["id"], "email-handling")
          or store.get_skill_by_key(company["id"], "general-operations") or skill)
    name = ""
    try:
        name = crm._name_of(to) or ""
    except Exception:  # noqa: BLE001
        pass
    ereq = {"outbound": True, "deal_id": int(did), "proposal_card": task["id"], "attach_docs": refs,
            "brief": (f"Send our proposal and quotation {number} for \"{deal.get('title') or req.get('customer')}\". "
                      "Both PDFs are attached to this email: the proposal deck and the quotation. Continue the "
                      "conversation we already have with them and answer anything they asked that is still open."),
            # a first email has no thread to take its subject from (card 779 was drafted with none); an adopted
            # thread still replaces this with the conversation's own subject
            "inquiry": {"name": name, "email": to, "message": "",
                        "subject": f"Proposal and quotation {number}, {deal.get('title') or req.get('customer')}"}}
    t = store.create_task(company["id"], sk["id"], "email_draft", ereq)
    db.execute("update tasks set deal_id=%s where id=%s", (int(did), t["id"]))
    msg = (f"Figures confirmed. The email to {name or to} is being drafted as card #{t['id']} with "
           f"{refs[0]['filename']} and {refs[1]['filename']} attached. Approve that card to send.")
    store.update_task(task["id"], status="done", draft=msg)
    store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"email_card": t["id"], "quotation": number})
    pipeline.log_deal(int(did), "note", f"Proposal and quotation {number} confirmed on card {task['id']}; "
                                        f"cover email drafted as card {t['id']}.")
    return {"approved": True, "email_card": t["id"], "note": msg}


def _approve_proposal(task: dict, skill: dict, company: dict, actor: str) -> dict:
    """APPROVING A PROPOSAL ISSUES ITS QUOTATION (owner, 15 Sep 2026). The approved deck's investment page
    and the deal record become the quotation prep; code prices every line from the rate card; the deck is
    rendered once more with the quotation's real figures on its investment page and rides on the
    quotation card, so one email sends both. A deck built against an existing quotation just closes."""
    req = dict(task.get("request") or {})
    did = task.get("deal_id") or req.get("deal_id")
    customer = req.get("customer") or company["name"]
    qn_prev = req.get("quotation_number")
    if qn_prev and db.one("select id from tasks where kind='quotation' and request->>'number'=%s and "
                          "status in ('awaiting_approval','done') limit 1", (qn_prev,)):
        # a LIVE quotation card already carries this deck: nothing more to issue; the proposal is approved and
        # the quotation card is the next (or the last) approval
        store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"version": req.get("version")})
        return _proposal_approved(task, skill, company, actor, qn_prev)
    # (a quotation card for this number that was CANCELLED means a re-approval: the new one is issued as the
    # next version under the same number, never a fresh number: Rana's SEN-2026-0017, 17 Sep 2026)
    spec = req.get("deck_spec") or {}
    inv = spec.get("investment") or {}
    inv_lines = "\n".join(f"- {r.get('item')}: {r.get('detail')} = {r.get('amount')}" for r in (inv.get("rows") or []))
    # The prep words are the brief and the deck's investment rows ONLY. Feeding the whole deal record here
    # made the prep model write 8,000+ tokens of scope prose and truncate twice (first SEF'27 run); the deal
    # timeline already rides inside _prep_quote_spec, and the deck's rows are the scope he approved.
    words = ((req.get("proposal_brief") or "") + "\n\nTHE APPROVED PROPOSAL DECK'S INVESTMENT PAGE"
             + (f" (headline '{inv.get('headline')}')" if inv.get("headline") else "") + ":\n"
             + (inv_lines or "(no rows)"))
    text = ("APPROVED PROPOSAL: build the quotation that matches the approved deck. One line per investment "
            "row, in the same order, each named as the deck names it and made of rate-card components; a "
            "figure the owner stated himself is kept. Never estimate. BE BRIEF: each desc one line under 25 "
            "words, at most 10 lines in total, at most 6 short assumptions, no explanations.")
    fake = {**task, "request": {**req, "brief": words}}
    try:
        qspec = _prep_quote_spec(fake, company, text)
    except Exception as _pe:  # noqa: BLE001
        store.update_task(task["id"], status="awaiting_approval")
        return {"blocked": True, "error": f"Couldn't prepare the quotation ({type(_pe).__name__}: {_pe}). "
                                          "The proposal card is still open."}
    if not (qspec.get("sections") or qspec.get("total")):
        store.update_task(task["id"], status="awaiting_approval")
        return {"blocked": True, "error": "the proposal has no investment lines to quote from yet; add them on "
                                          "the card (reply with the lines) and approve again"}
    qspec["customer"] = qspec.get("customer") or customer
    # THE OWNER'S STATED TARGET IS APPLIED BY CODE (17 Sep 2026): the prep model priced Rana's lines at 143,000
    # and never set `total`, so "target AED 136,000" in the brief and his pricing notes went unused. Code
    # reads the target from his own words and moves the rate-card lines within the band to reach it.
    if qspec.get("sections") and qspec.get("total") in (None, ""):
        _notes = " ".join(d["note"] for d in db.query(
            "select note from decisions where task_id=%s and action='correct' order by id", (task["id"],)) if d.get("note"))
        _m = re.search(r"target(?:ed)?\s+(?:of\s+)?(?:AED\s*)?([\d,]{5,})", words + " " + _notes, re.I)
        if _m:
            from . import ratecard as _rc
            _tgt = float(_m.group(1).replace(",", ""))
            _res = _rc.price_lines(company["slug"], qspec["sections"],
                                   allowed=_stated_numbers(words + " " + _notes) | _rc.rates(company["slug"]),
                                   target=_tgt, flex_pct=(profile.get(company["id"]) or {}).get("quote_target_flex_pct"))
            if _res.get("error"):
                qspec.setdefault("blanked", []).append(f"your figure {_tgt:,.0f}: {_res['error']}")
            elif _res.get("scaled") is not None:
                qspec.setdefault("assumptions", []).append(
                    f"rate-card lines moved {_res['scaled']:+.1f}% to reach the stated target AED {_tgt:,.0f}")
    # A TARGET THE BAND CANNOT REACH STOPS THE QUOTATION (17 Sep 2026): Rana's deck said 136,000, the lines
    # came to 173,100, and the quote was issued at 173,100 with the gap buried in the card text. Now the
    # card stays open and says what it would take; nothing is issued until the owner decides.
    _gap = next((b for b in (qspec.get("blanked") or []) if str(b).lower().startswith("your figure")), None)
    if _gap:
        store.update_task(task["id"], status="awaiting_approval")
        return {"blocked": True, "error": f"Quotation NOT issued: {_gap}. Change the scope or the rates on the "
                                          "card, adjust the target, or raise the company's band, then approve again."}
    t = deliver_quotation(company["slug"], preset=qspec["preset"], customer=qspec["customer"],
                          total=qspec.get("total"), sections=qspec.get("sections") or None,
                          title=qspec.get("title") or None, note=qspec.get("note") or None,
                          contact_email=qspec.get("contact_email"), deliverables=qspec.get("deliverables") or None,
                          deal_id=int(did) if did else None, number=qn_prev)
    if did and t:
        db.execute("update tasks set deal_id=%s where id=%s", (int(did), t["id"]))
    rq = (t or {}).get("request") or {}
    number = rq.get("number")
    # the FINAL deck: the same spec, its investment page stamped from the quotation just issued
    final = None
    try:
        qf = {"number": number, "sections": qspec.get("sections"), "currency": rq.get("currency") or "AED"}
        stamped = deck.investment_from_quotation(qf)
        qf["net"] = stamped["net"]
        new = dict(spec)
        # the writer's blurb ("within your stated budget range") only survives if its headline figure is
        # the figure the quotation actually stamped; otherwise it is dropped, never left contradicting
        _said = re.sub(r"[^\d.]", "", str(inv.get("headline") or "").split("+")[0])
        _keep_blurb = bool(_said) and abs(float(_said or 0) - float(stamped["net"] or 0)) <= 0.01 * max(1.0, float(stamped["net"] or 1))
        new["investment"] = {**inv, "rows": stamped["rows"], "headline": stamped["headline"],
                             "blurb": inv.get("blurb") if _keep_blurb else "",
                             "kicker": inv.get("kicker") or "05 - The investment"}
        ver = int(req.get("version") or 1) + 1
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        out = deck.render(company, customer, new, label=req.get("label"), out_dir=QUOTES_DIR,
                          filename=f"proposal-{company.get('slug')}-{stamp}-{secrets.token_hex(3)}-final.pdf",
                          cover_path=req.get("cover"))
        name = _proposal_name(customer, number, ver, stamp)
        old_ids = [d.get("id") for d in (req.get("attach_docs") or []) if d.get("id")]
        doc, filed = _file_proposal_pdf(company, customer, name, out["path"], did, number, supersede=old_ids)
        final = {"id": doc["id"], "filename": doc["filename"], "mime": doc["mime"], "size": doc["size"]}
        if t:   # the deck rides on the quotation card, so the email that sends the quote sends the deck
            db.execute("update tasks set request = request || jsonb_build_object('attach_docs', "
                       "coalesce(request->'attach_docs', '[]'::jsonb) || %s::jsonb) where id=%s",
                       (Json([final]), t["id"]))
        req.update({"title": name, "file": out["path"], "deck_spec": new, "version": ver,
                    "quotation_number": number, "attach_docs": [final]})
    except Exception as _fe:  # noqa: BLE001 — the quotation stands; the deck just keeps its open figures
        print(f"[proposal] final deck: {type(_fe).__name__}: {_fe}", flush=True)
    msg = (f"Approved. Quotation {number} issued from this proposal: card #{(t or {}).get('id')}. "
           f"{rq.get('summary', '')}"
           + (f" The final deck ({final['filename']}) carries the quotation's figures and is attached to that "
              "card, so approving the email from it sends both." if final else "")
           + ((" Left BLANK, no approved price: " + "; ".join(qspec["blanked"]) + ".") if qspec.get("blanked") else "")
           + ((" Defaults assumed: " + "; ".join(str(a) for a in qspec["assumptions"][:10]) + ".")
              if qspec.get("assumptions") else ""))
    msg += (f" Now check the quotation on card #{(t or {}).get('id')} and approve it; the email to the client "
            "with the deck and the quotation attached is drafted as soon as it is approved. Reply on the quotation "
            "card to change figures or the deck.")
    req["approved"] = True
    store.update_task(task["id"], request=req, status="done", draft=msg)
    if t:
        db.execute("update tasks set request = request || %s::jsonb where id=%s",
                   (json.dumps({"proposal_card": task["id"]}), t["id"]))
    store.log_decision(task["id"], skill["id"], actor, "approve",
                       snapshot={"quotation": number, "card": (t or {}).get("id"), "deck": final})
    if did:
        pipeline.log_deal(int(did), "note", f"Proposal approved on card {task['id']}; quotation {number} issued "
                                            f"from it (card {(t or {}).get('id')})"
                                            + (f"; final deck {final['filename']} attached to it." if final else "."))
    return {"built_quotation": True, "quotation": number, "card": (t or {}).get("id"), "deck": final}


def deliver_quotation(company: str, *, preset: str = "ai-production", customer: str = "",
                      total: float | None = None, total_inclusive: bool = False, sections: list | None = None,
                      title: str | None = None, note: str | None = None, fmt: str = "both",
                      contact_email: str | None = None, number: str | None = None,
                      deliverables: list | None = None, deal_id: int | None = None,
                      discount_pct: float | None = None, payment_lines: list | None = None,
                      revision_rounds: int | None = None, for_email: int | None = None,
                      owner_notes: list | None = None, option: str | None = None) -> dict:
    """Render a quotation and drop it in the Inbox as a downloadable card (kind='quotation'). `fmt` = 'both'
    (default: editable .xlsx + ready-to-send .pdf), 'xlsx', or 'pdf'; both share one quote number. Delivery
    copies stored in R2 under <slug>/quotations/draft/. Prices come from the request (a stated total split by
    weight, or explicit line units); the model never invents a figure. See quotation.py."""
    os.makedirs(QUOTES_DIR, exist_ok=True)
    co = store.get_company_by_slug(company)
    if not co:
        raise ValueError(f"unknown company {company}")
    if number:      # a NEW VERSION of an existing quotation - never another client's number
        _reg = db.setting_get(f"quote_versions:{number}") or []
        _who = ((_reg[-1].get("spec") or {}).get("customer") or "").strip() if _reg else ""
        if _who and _who.lower() != (customer or "").strip().lower():
            raise ValueError(f"{number} is {_who}'s quotation; a new version must be for the same client.")
        # A NEW VERSION OF A PRICED QUOTATION IS NEVER ISSUED WITH BLANK LINES (21 Sep 2026). Talk rebuilt
        # Cloudlink's SEN-2026-0019 five times with typed prices the guard had blanked: nine of ten lines empty,
        # AED 5,460 where v1 said 168,000, each one issued, filed to the client's Drive folder and numbered.
        # Nothing is rendered, filed or numbered here; the caller is told what to do instead.
        _blank = [str(i.get("desc") or "a line")[:60] for s in (sections or []) for i in (s.get("items") or [])
                  if i.get("unit") in (None, "")]
        if _reg and _blank and total in (None, ""):
            raise ValueError(
                f"NOT issued: {len(_blank)} line(s) of this new version of {number} have no price "
                f"({'; '.join(_blank[:4])}). Typed prices are dropped unless they are rate-card rates or figures "
                "the owner wrote. To send the SAME quotation again (a changed contact name, a corrected "
                "deliverables list), use reissue_quotation: code copies the stored version exactly.")
    kw = dict(customer=customer, total=total, total_inclusive=total_inclusive, sections=sections,
              title=title, note=note, contact_email=contact_email, number=number,
              deliverables=deliverables, out_dir=QUOTES_DIR, discount_pct=discount_pct,
              payment_lines=payment_lines or None, revision_rounds=revision_rounds or None)
    want_pdf = fmt in ("both", "pdf")
    want_xlsx = fmt in ("both", "xlsx")
    # The house-format .xlsx is the single source of truth; the PDF is that same sheet converted by
    # LibreOffice, so both files match exactly (fonts + layout). Always render the xlsx (it's the PDF source).
    x = quotation.generate_xlsx(company, preset, **kw)
    number = x["number"]
    pdf_path = None
    if want_pdf:
        try:
            pdf_path = quotation.xlsx_to_pdf(x["path"], QUOTES_DIR)
        except Exception as e:  # noqa: BLE001 — never lose the card if the converter hiccups
            tg.send(f"Quotation {number} PDF conversion failed ({e}); the spreadsheet is still delivered.")
    # the card shows the PDF only (owner, 4 Nov 2026); the xlsx is still the source and is still filed on Drive.
    # It reaches the card only when asked for by name (fmt='xlsx') or when the PDF conversion failed.
    xlsx_path = x["path"] if (want_xlsx and (fmt == "xlsx" or not pdf_path)) else None

    def _r2(path, kind):
        if not path:
            return None
        try:   # R2 is the delivery library (Company Standard); never let an upload hiccup lose the Inbox card
            return media.put_file(company, "quotations", path, status="draft")
        except Exception as e:  # noqa: BLE001
            tg.send(f"Quotation {number} {kind} rendered but R2 upload failed ({e}); the Inbox download works.")
            return None

    drive_note = _push_quote_to_client_drive(co, customer, number, x, pdf_path)
    _doc = None
    # ...and straight into the DOCUMENT LIBRARY, so it can be attached to an email card immediately
    # instead of waiting for the hourly client-folder sync (owner, 31 Aug: "update the quotation to
    # today's date and share them both").
    try:
        if pdf_path:
            # The library row is named, client-tagged and on the deal WHETHER OR NOT Drive filing worked: a
            # failed Drive step left "quotation-sensa-SEN-2026-0016.pdf" with no client, invisible to the
            # deal-scoped lookup, so the ChainX cover email went out without its quotation (16 Sep 2026).
            _reg = db.setting_get(f"quote_versions:{number}") or []
            _v = int(((_reg[-1] if _reg else {}).get("v") or 1) or 1)
            _stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            _safe = re.sub(r"[^A-Za-z0-9 -]", "", customer or "")[:60].strip()
            _name = ((drive_note or {}).get("file_name")
                     or f"{_safe + ' - ' if _safe else ''}Quotation {number} v{_v} - {_stamp}.pdf")
            with open(pdf_path, "rb") as _fh:
                _doc = documents.save(co["id"], co.get("slug") or company, _name, "application/pdf", _fh.read(),
                                      kind="quotation", uploaded_by=f"quotation:{number}", push=False,
                                      deal_id=int(deal_id) if deal_id else None)
            if _doc:
                db.execute("update company_documents set client=coalesce(client, %s) where id=%s",
                           ((drive_note or {}).get("client") or customer or None, _doc["id"]))
            # DRIVE IS THE CANONICAL HOME: point the library row at the file just filed in the client
            # folder, so the box copy is only a cache of it (owner, 31 Aug) - not a second original.
            _fid = (drive_note or {}).get("file_id") or (drive_note or {}).get("id")
            if _doc and _fid:
                db.execute("update company_documents set drive_id=%s, client=%s, verified_at=now() "
                           "where id=%s", (_fid, (drive_note or {}).get("client") or customer, _doc["id"]))
    except Exception as _de:  # noqa: BLE001 — the card and the Drive copy still stand
        print(f"[quotation] library filing: {type(_de).__name__}: {_de}", flush=True)
    # HIGH-VALUE: the sheet carries numbers and scope only, so the Master Terms go with it as their
    # own document, stamped with this quotation's reference - each document names the other.
    terms_doc = None
    if x.get("master_terms"):
        try:
            terms_doc = _issue_master_terms_copy(co, customer, number, x["master_terms"], drive_note)
        except Exception as e:  # noqa: BLE001 — the quotation card must survive a terms hiccup
            tg.send(f"Quotation {number}: the Master Terms copy failed ({e}); attach them by hand.")
    skill = store.get_skill_by_key(co["id"], QUOTE_SKILL_KEY)
    req = {"kind": "quotation", "company": company, "client_drive": drive_note,
           "file": pdf_path, "r2_url": _r2(pdf_path, "pdf"),
           "xlsx_file": xlsx_path, "xlsx_r2_url": _r2(xlsx_path, "xlsx"),
           "number": number, "title": x["title"], "summary": x["summary"], "customer": customer,
           "preset": preset, "total": x["total"], "currency": x["currency"], "blanks": x["blanks"],
           "master_terms": x.get("master_terms"),
           **({"for_email": int(for_email)} if for_email else {}),
           **({"payment_lines": list(payment_lines)} if payment_lines else {}),
           **({"revision_rounds": int(revision_rounds)} if revision_rounds else {}),
           **({"option": option} if option else {})}
    _att = [d for d in (_doc, terms_doc) if d]
    if _att:
        req["attach_docs"] = [{"id": d["id"], "filename": d["filename"], "mime": d["mime"],
                               "size": d["size"]} for d in _att]
    _draft = x["summary"] + (f" The Terms and Conditions issued with it: {terms_doc['filename']}."
                             if terms_doc else "")
    for _n in (owner_notes or []):      # what was trimmed or assumed: for the OWNER on the card, never on the document
        _draft += "\n\n" + str(_n)
    t = db.execute(
        "insert into tasks (company_id,skill_id,kind,request,draft,status,origin,title) "
        "values (%s,%s,'quotation',%s,%s,'awaiting_approval','talk',%s) returning *",
        (co["id"], skill["id"] if skill else None, Json(req), _draft, x["title"]))
    # THE CARD BELONGS TO THE DEAL IT WAS BUILT FOR (17 Oct 2026). deal_id was used for the library
    # row and the Drive filing but never written to the card, so every one of the five callers
    # patched it with its own `update tasks set deal_id` afterwards and a direct call produced a
    # quotation card detached from its deal: invisible on the deal page, and missed by
    # proforma.deal_quotations, deal_options and _quote_to_email, which all look it up by deal.
    if t and deal_id:
        db.execute("update tasks set deal_id=%s where id=%s", (int(deal_id), t["id"]))
        t["deal_id"] = int(deal_id)
    # ONE OPEN CARD PER QUOTATION NUMBER. A new version closes the older open cards for the same number
    # as 'cancelled', never 'rejected': nobody rejected them, and a rejection reads as a judgement on
    # the skill. They stay on record, pointing at the card that replaced them (11 Sep 2026: SEN-2026-0011
    # left three open cards for one quotation in a single morning).
    if t and number:
        db.execute("update tasks set status='cancelled', updated_at=now(), "
                   "request = request || jsonb_build_object('superseded_by', %s::bigint) "
                   "where kind='quotation' and company_id=%s and status='awaiting_approval' "
                   "and id <> %s and request->>'number' = %s "
                   "and lower(coalesce(request->>'customer', '')) = lower(%s)",   # never another client's card
                   (t["id"], co["id"], t["id"], number, customer or ""))
    return t


def _version_is_priced(entry: dict) -> bool:
    items = [i for s in ((entry.get("spec") or {}).get("sections") or []) for i in (s.get("items") or [])]
    return bool(items) and all(i.get("unit") not in (None, "") for i in items)


def reissue_quotation(company: str, number: str, *, version: int | None = None, deliverables: list | None = None,
                      contact_email: str | None = None, deal_id: int | None = None,
                      add_sections: list | None = None, discount_pct: float | None = None,
                      preset: str | None = None, title: str | None = None, note: str | None = None,
                      said: str = "", payment_lines: list | None = None, revision_rounds: int | None = None,
                      for_email: int | None = None) -> dict:
    """THE SAME QUOTATION AGAIN, BY CODE (owner, 21 Sep 2026). Cloudlink's contact was renamed and he asked for
    the same quotation with the new name: Talk's only tool builds a quotation from scratch, its typed prices
    were blanked by the price guard, and five broken versions were issued. A reissue copies a STORED version's
    lines and prices exactly (`quote_versions:<number>`, the last fully priced one unless `version` is given);
    no model touches a figure. What may change: the contact person (read from the CRM at render time, so a
    renamed contact prints under the new name; `contact_email` points it at someone else) and the
    deliverables list (the owner's words). Broken versions issued AFTER the chosen one (any blank line) are
    WITHDRAWN first: taken off the registry into `quote_versions_withdrawn:<number>` so the reissue takes
    the next real version, their library rows superseded (kept, never offered again), their Drive files
    replaced or archived by the normal filing step. Returns the new quotation card.

    THE SAME QUOTATION PLUS A CHANGE (owner, 26 Sep 2026: UAS SEN-2026-0026 v5 added a half-day shoot to the
    issued AI film and took 10% off the whole). Every stored line still copies exactly; on top of it:
    `add_sections` = new blocks whose lines carry rate-card `components` (priced here by `price_lines`) or a
    `unit` the owner wrote (`said` = his words); a block that cannot be fully priced stops the reissue, nothing
    is issued with a blank line. Headers are lettered on from the stored blocks. `discount_pct` = his
    percentage, computed and printed by quotation.py as its own line. `preset`, `title` and `note` replace the
    stored ones only when given (a filmed block moves the job onto the shoot terms)."""
    import copy as _copy
    key = f"quote_versions:{number}"
    reg = db.setting_get(key) or []
    if not reg:
        raise ValueError(f"No stored versions of {number}: there is nothing to reissue.")
    if version:
        entry = next((e for e in reg if int(e.get("v") or 0) == int(version)), None)
        if not entry or not _version_is_priced(entry):
            raise ValueError(f"{number} v{version} is not a fully priced version, so it cannot be reissued.")
    else:
        entry = next((e for e in reversed(reg) if _version_is_priced(e)), None)
        if not entry:
            raise ValueError(f"No fully priced version of {number} is on record.")
    idx = reg.index(entry)
    later = reg[idx + 1:]
    # A VERSION HE NAMES IS COPIED (16 Oct 2026, Shama SEN-2026-0021: "put it back to the 44,000 and add 10%" was
    # refused four times because v5 existed, though the message itself said "say which version by number"). The guard
    # only stops an UNNAMED reissue from silently picking an older version.
    if not version and any(_version_is_priced(e) for e in later):
        raise ValueError(f"{number} has a later priced version than v{entry.get('v')}; reissue that one, or "
                         "say which version by number.")
    # Only BROKEN later versions are withdrawn. A priced later version stays on record, so copying v4 over a priced
    # v5 issues v6, never a second v5.
    broken = [e for e in later if not _version_is_priced(e)]
    if broken:
        gone = (db.setting_get(f"quote_versions_withdrawn:{number}") or []) + [
            {**e, "withdrawn": datetime.now(timezone.utc).isoformat(), "reason": "issued with blank lines"}
            for e in broken]
        db.setting_set(f"quote_versions_withdrawn:{number}", gone)
        db.setting_set(key, [e for e in reg if e not in broken])
    sp = entry.get("spec") or {}
    sections = _copy.deepcopy(sp.get("sections") or [])
    if add_sections:
        from . import quotation as _q, ratecard as _rc
        slug = sp.get("company") or company
        add = _copy.deepcopy(add_sections)
        res = _rc.price_lines(slug, add, allowed=_stated_numbers(said) | _rc.rates(slug))
        blank = [str(i.get("desc") or "a line")[:60] for x in add for i in (x.get("items") or [])
                 if i.get("unit") in (None, "")]
        if res.get("blanked") or blank:
            raise ValueError(f"NOT issued: the added block has no price for {'; '.join((res.get('blanked') or blank)[:4])}"
                             + (f" (not on the rate card: {', '.join(res['missing'][:4])})" if res.get("missing") else "")
                             + ". Use rate-card keys, or a figure the owner wrote.")
        keep = [x for x in sections if not any(_q.is_discount(i) for i in (x.get("items") or []))]
        disc = [x for x in sections if x not in keep]
        for x in add:       # lettered on from the stored blocks: 'I · HALF-DAY SHOOT'
            h = re.sub(r"^\s*[A-Z]\s*·\s*", "", str(x.get("header") or "ADDITIONAL")).strip().upper()
            x["header"] = f"{chr(ord('A') + len(keep))} · {h}"
            keep.append(x)
        sections = keep + disc
    t = deliver_quotation(sp.get("company") or company, preset=preset or sp.get("preset") or "ai-production",
                          customer=sp.get("customer") or "", sections=sections,
                          title=title or sp.get("title"), note=note if note is not None else sp.get("note"),
                          contact_email=contact_email or sp.get("contact_email"), number=number,
                          deliverables=deliverables or sp.get("deliverables"),
                          deal_id=int(deal_id) if deal_id else None, discount_pct=discount_pct,
                          # an agreed split and revision rounds stay with the quotation until changed again
                          payment_lines=payment_lines or sp.get("payment"),
                          revision_rounds=revision_rounds or sp.get("revision_rounds"), for_email=for_email)
    if deal_id and t:
        db.execute("update tasks set deal_id=%s where id=%s", (int(deal_id), t["id"]))
    try:   # the broken versions' library rows: kept on record, never offered for an email again
        new_ids = [int(a["id"]) for a in ((t or {}).get("request") or {}).get("attach_docs") or [] if a.get("id")]
        if new_ids:
            olds = []   # every business's copy: the shared clients folder is synced into more than one library
            for d in db.query("select id, filename from company_documents where superseded_by is null "
                              "and filename ilike %s", (f"%Quotation {number} v%",)):
                m = re.search(r" v(\d+) - ", d["filename"])
                if m and int(m.group(1)) > int(entry.get("v") or 0) and d["id"] not in new_ids:
                    olds.append(d["id"])
            if olds:
                documents.supersede(olds, new_ids[0])
    except Exception as _se:  # noqa: BLE001 - the reissued quotation stands
        print(f"[quotation] reissue supersede: {type(_se).__name__}: {_se}", flush=True)
    return t


def _terms_execution_page(d, number: str | None = None, client: str | None = None) -> bool:
    """The execution page of a terms .docx: on its own page, Customer beside Sky Vision, one row per field
    with a line to write on and a box for each company stamp.

    A TEMPLATE THAT ALREADY CARRIES THE TABLE (Master Terms v1.4 on) is only FILLED: the quotation number
    in the signing line and the client's company name. An older template's run-on signature lines are
    converted into the table, reading the fields and our own signatory FROM THOSE LINES, so the document
    stays the source of who signs for us. With no number or client (building the master itself) the
    customer side stays blank. Returns False when the document has no signature section."""
    import copy as _copy
    from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt, RGBColor
    from docx.table import Table as _Table
    from docx.text.paragraph import Paragraph as _Para
    INK, MUTE, TEAL, RULE = (RGBColor(0x1A, 0x1A, 0x1A), RGBColor(0x77, 0x77, 0x77),
                             RGBColor(0x0A, 0x7C, 0x8C), "9A9A9A")

    def put(p, s):
        runs = p.runs or [p.add_run("")]
        runs[0].text = s
        for r in runs[1:]:
            r.text = ""
        return runs[0]

    def text(cell, s, size=10.5, bold=False, color=INK, font=None):
        p = cell.paragraphs[0]
        p.paragraph_format.space_after = Pt(2)
        run = p.add_run(s)
        run.bold, run.font.size, run.font.color.rgb = bold, Pt(size), color
        if font:
            run.font.name = font

    paras = d.paragraphs
    k = next((i for i in range(len(paras) - 1, -1, -1)
              if paras[i].text.strip().lower() in ("signature", "signatures")), None)
    if k is None:
        return False
    sig = paras[k]
    statement = ("Signed by the authorised representative of each party, accepting "
                 + (f"Quotation {number}" if number else "the Quotation")
                 + " and these Terms and Conditions, which together form the Contract.")

    # ---- already laid out: fill it
    el = sig._p.getnext()
    while el is not None and el.tag != qn("w:tbl"):
        el = el.getnext()
    if el is not None:
        for p in paras[k + 1:]:
            if p.text.strip().lower().startswith("signed by"):
                put(p, statement)
                break
        if client:
            for row in _Table(el, sig._parent).rows:
                if row.cells[0].text.strip().lower() == "company name" and not row.cells[1].text.strip():
                    text(row.cells[1], client)
        return True

    # ---- the run-on signature lines become the table
    tail = paras[k + 1:]
    lines = [p.text.strip() for p in tail if p.text.strip()]
    cust_line = next((t for t in lines if t.lower().startswith("customer")), "")
    ours_line = next((t for t in lines if not t.lower().startswith("customer")), "")
    fields = [f.strip() for f in cust_line.split(":", 1)[-1].split("/") if f.strip()] or \
        ["Name", "Authorising person", "Position", "Date", "Signature", "Company stamp"]
    fields = ["Company name" if f.lower() == "name" else f for f in fields]
    order = {"company name": 0, "authorising person": 1, "position": 2, "signature": 3,
             "date": 4, "company stamp": 5}
    fields.sort(key=lambda f: order.get(f.lower(), 9))
    ours_party, _, ours_rest = ours_line.partition(":")
    who = (ours_rest.split("/")[0] if ours_rest else "").strip()
    ours_name, _, ours_role = who.partition(",")
    ours = {"company name": ours_party.strip(), "authorising person": ours_name.strip(),
            "position": ours_role.strip()}
    theirs = {"company name": client} if client else {}
    body = _copy.deepcopy(tail[0]._p) if tail else _copy.deepcopy(sig._p)
    for p in tail:
        if p._p.find(".//" + qn("w:sectPr")) is None:      # never remove the page setup
            p._p.getparent().remove(p._p)
    sig.paragraph_format.page_break_before = True
    sig._p.addnext(body)
    stmt = _Para(body, sig._parent)
    put(stmt, statement)
    stmt.paragraph_format.space_after = Pt(14)

    sec = d.sections[-1]
    usable = sec.page_width - sec.left_margin - sec.right_margin
    widths = [Cm(3.3), None, Cm(0.6), None]
    widths[1] = widths[3] = int((usable - widths[0] - widths[2]) / 2)
    tbl = d.add_table(rows=0, cols=4)
    tbl.autofit = False

    def border(cell, edges, sz=6, color=RULE):
        tcPr = cell._tc.get_or_add_tcPr()
        b = OxmlElement("w:tcBorders")
        for edge in edges:
            e_ = OxmlElement(f"w:{edge}")
            for a, v in (("val", "single"), ("sz", str(sz)), ("space", "0"), ("color", color)):
                e_.set(qn(f"w:{a}"), v)
            b.append(e_)
        tcPr.append(b)

    def add_row(height):
        rw = tbl.add_row()
        rw.height, rw.height_rule = height, WD_ROW_HEIGHT_RULE.AT_LEAST
        rw._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
        for i, c in enumerate(rw.cells):
            c.width = widths[i]
            c.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.BOTTOM
        return rw.cells

    c = add_row(Cm(1.0))
    text(c[1], "Customer", size=12, bold=True, color=TEAL, font="Poppins")
    text(c[3], "Sky Vision", size=12, bold=True, color=TEAL, font="Poppins")
    for f in fields:
        key = f.lower()
        stamp = key == "company stamp"
        if stamp:       # air first, or the box's top edge sits on the Date line and reads as it
            add_row(Cm(0.6))
        c = add_row(Cm(3.4) if stamp else Cm(1.6) if key == "signature" else Cm(1.0))
        if stamp:
            for cc in c:
                cc.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
        text(c[0], f, size=9, color=MUTE)
        for col, vals in ((1, theirs), (3, ours)):
            if vals.get(key):
                text(c[col], vals[key])
            border(c[col], ("top", "left", "bottom", "right") if stamp else ("bottom",))
    for i, col in enumerate(tbl.columns):
        col.width = widths[i]
    return True


def _issue_master_terms_copy(co: dict, customer: str, number: str, mt: dict,
                             drive_note: dict | None) -> dict | None:
    """The Master Terms AS ISSUED WITH ONE QUOTATION: the client's copy.

    "Master Terms" is OUR name for the long-form template, and its version line and "applies to tenders
    at or above AED 250,000" note are internal (owner, 11 Sep 2026). The client's copy is titled Terms
    and Conditions and names only what it belongs to: the quotation number exactly as the quotation
    prints it, and the client. Which master version it came from lives in the PDF metadata and on the
    card, never on the page. The execution page is `_terms_execution_page`, filled with the quotation
    number and the client. Falls back to the plain PDF when no .docx is on file."""
    import io as _io
    import subprocess as _sp
    import docx as _docx
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor
    n = (drive_note or {}).get("version") or len(db.setting_get(f"quote_versions:{number}") or []) or 1
    now = datetime.now(timezone.utc)
    client = (customer or "").split(",")[0].strip() or co["name"]
    name = f"{client} - Terms and Conditions - Quotation {number} v{n} - {now:%Y-%m-%d}.pdf"
    src = re.sub(r"\.pdf$", ".docx", mt.get("filename") or "", flags=re.I)
    row = db.one("select id from company_documents where company_id=%s and filename=%s "
                 "order by id desc limit 1", (co["id"], src))
    if not row:
        data = documents.read_bytes(documents.get(int(mt["doc_id"])))
    else:
        d = _docx.Document(_io.BytesIO(documents.read_bytes(documents.get(row["id"]))))

        def put(p, text):
            runs = p.runs or [p.add_run("")]
            runs[0].text = text
            for r in runs[1:]:
                r.text = ""
            return runs[0]

        # ---- the top: the title, then what this copy belongs to - nothing internal
        head = d.paragraphs[:10]
        title = next((p for p in head if "TERMS AND CONDITIONS" in p.text.upper()), None)
        if title is not None:
            put(title, "TERMS AND CONDITIONS")
        ver = next((p for p in head if p.text.strip().lower().startswith("version")), None)
        if ver is not None:
            r = put(ver, f"Quotation {number}  ·  {client}")
            r.bold, r.italic = True, False
            r.font.size, r.font.color.rgb = Pt(11), RGBColor(0x1A, 0x1A, 0x1A)
        for p in [p for p in head if p.text.strip().lower().startswith(("applies to", "issued with"))]:
            if p._p.find(".//" + qn("w:sectPr")) is None:
                p._p.getparent().remove(p._p)

        _terms_execution_page(d, number=number, client=client)

        d.core_properties.title = f"Terms and Conditions - Quotation {number} - {client}"
        d.core_properties.subject = f"Issued from {mt.get('label') or 'the Master Terms'}"
        d.core_properties.keywords = number
        tmp = tempfile.mkdtemp(prefix="terms-")
        dpath = os.path.join(tmp, "terms.docx")
        d.save(dpath)
        _sp.run(["soffice", "--headless", "--convert-to", "pdf", "--outdir", tmp, dpath],
                capture_output=True, timeout=180, env={**os.environ, "HOME": tmp})
        data = open(os.path.join(tmp, "terms.pdf"), "rb").read()
    doc = documents.save(co["id"], co.get("slug"), name, "application/pdf", data, kind="terms",
                         uploaded_by=f"quotation:{number}", push=False)
    folder = (drive_note or {}).get("folder_id")
    if folder:
        try:
            from . import drive as _drive
            fid = _drive.upsert_in_folder(folder, name, "application/pdf", data, token=_drive.access_token())
            if doc and fid:
                db.execute("update company_documents set drive_id=%s, client=%s, verified_at=now() "
                           "where id=%s", (fid, (drive_note or {}).get("client") or client, doc["id"]))
        except Exception:  # noqa: BLE001 — the library copy still stands
            pass
    return doc


# ---------- pro forma invoices against a SIGNED quotation (owner, 21 Sep 2026) ----------
# A client signs a quotation and emails it back. The returned PDF is matched BY CODE to the stored version it
# was issued as; the owner confirms on a card; the deal is Booked with that version's payment stages; the pro
# forma for the first stage is issued (proforma.py: every figure from the stored version, the number by code).
# Approving the pro forma card drafts the email that carries it, on the finance-invoice-sending lane, and that
# email is MONEY: only the owner's own step-up sends it. Wording and numbering are the PROFORMA = {...} line
# on the finance-quote-to-invoice craft.

def _pf_money(v, cur: str = "AED") -> str:
    return f"{cur} {float(v):,.2f}"


def _vat_words(rec: dict) -> str:
    """How an invoice total is described: 'including VAT', or '(VAT at 0%)' on a zero-rated invoice (16 Dec 2026),
    so no card, timeline entry or email brief tells the client VAT is included when none was charged."""
    r = (rec or {}).get("vat_rate")
    return "(VAT at 0%)" if r is not None and float(r) == 0 else "including VAT"


def _proforma_billed_to(deal_id, customer: str) -> list:
    """The COMPANY a pro forma is made out to, never a person (owner, 21 Sep 2026): the client account's
    billing block when one has been recorded (legal name, address lines, TRN), else the account's name."""
    try:
        db.execute("alter table crm_accounts add column if not exists billing jsonb")
        d = db.one("select account_id from crm_projects where id=%s", (int(deal_id),)) if deal_id else None
        a = db.one("select name, billing from crm_accounts where id=%s", (d["account_id"],)) \
            if d and d.get("account_id") else None
        if a:
            b = a.get("billing") or {}
            lines = [b.get("name") or customer or a.get("name")] + list(b.get("address") or [])
            if b.get("trn"):
                lines.append(f"TRN {b['trn']}")
            return [x for x in lines if x]
    except Exception:  # noqa: BLE001
        pass
    return [customer] if customer else []


def _signed_record(deal_id) -> dict | None:
    """The quotation this deal's client SIGNED, as confirmed by the owner (a timeline fact)."""
    d = db.one("select history from crm_projects where id=%s", (int(deal_id),)) or {}
    for ev in reversed(d.get("history") or []):
        m = re.match(r"quotation-signed:([A-Z]{2,5}-\d{4}-\d{3,5}):v(\d+)", str(ev.get("ref") or ""))
        if m and not ev.get("voided"):
            return {"number": m.group(1), "v": int(m.group(2))}
    return None


def deliver_proforma(company: str, number: str, *, version: int | None = None, stage: int | None = None,
                     deal_id: int | None = None, billed_to: list | None = None, replace: str | None = None,
                     vat_pct=None, vat_note: str = "", actor: str = "") -> dict:
    """Issue one pro forma against a stored quotation version and raise it as a card for review. Nothing is
    sent. `replace` = a pro forma number to VOID first (its number is never reused; the record is kept).
    `vat_pct` = a VAT rate a person stated (0 for a zero-rated invoice): it is remembered for this quotation, so
    later stages and the tax invoice carry the same rate (proforma.vat_for)."""
    from . import proforma
    co = store.get_company_by_slug(company)
    if not co:
        raise ValueError(f"unknown company {company}")
    data = profile.get(co["id"]) or {}
    if not deal_id:
        _row = db.one("select deal_id from tasks where kind='quotation' and request->>'number'=%s and "
                      "deal_id is not null order by id desc limit 1", (number,))
        deal_id = (_row or {}).get("deal_id")
    if replace:
        old = next((p for p in proforma.issued(number) if p.get("pi") == replace), None)
        if not old:
            raise ValueError(f"{replace} is not a live pro forma of {number}")
        if old.get("status") == "sent":
            raise ValueError(f"{replace} has already been sent to the client, so it is not replaced silently. "
                             "Decide with the owner how to correct it with the client first.")
        stage = stage or old.get("stage")
        version = version or old.get("v")
        proforma.update_record(number, replace, status="void", voided=datetime.now(timezone.utc).isoformat())
        if old.get("doc_id"):
            try:
                db.execute("update company_documents set filename = 'VOID ' || filename where id=%s and "
                           "filename not like 'VOID %%'", (int(old["doc_id"]),))
            except Exception:  # noqa: BLE001
                pass
        db.execute("update tasks set status='cancelled', updated_at=now() where kind='content' and "
                   "request->>'kind'='proforma' and request->'proforma'->>'pi'=%s and status='awaiting_approval'",
                   (replace,))
    if billed_to and deal_id:      # his words name the legal entity: kept on the client account for later stages
        try:
            db.execute("alter table crm_accounts add column if not exists billing jsonb")
            acc = db.one("select account_id from crm_projects where id=%s", (int(deal_id),)) or {}
            if acc.get("account_id"):
                lines = [str(x).strip() for x in billed_to if str(x).strip()]
                trn = next((re.sub(r"(?i)^trn[:\s]*", "", x) for x in lines if re.match(r"(?i)^trn\b", x)), "")
                rest = [x for x in lines if not re.match(r"(?i)^trn\b", x)]
                db.execute("update crm_accounts set billing=%s where id=%s",
                           (Json({"name": rest[0] if rest else "", "address": rest[1:], "trn": trn}),
                            acc["account_id"]))
        except Exception:  # noqa: BLE001
            pass
    entry = proforma.entry_for(number, version)
    customer = (((entry or {}).get("spec") or {}).get("customer") or "")
    row = proforma.issue(co, data, number, version=version, stage=stage, deal_id=deal_id,
                         billed_to=billed_to or _proforma_billed_to(deal_id, customer),
                         vat_pct=vat_pct, vat_note=vat_note)
    if vat_pct is not None and str(vat_pct).strip() != "":
        proforma.remember_vat(number, float(row["vat_rate"]), row.get("vat_note") or "", by=actor)
    safe = re.sub(r"[^A-Za-z0-9 -]", "", customer)[:60].strip()
    name = f"{safe + ' - ' if safe else ''}Pro forma invoice {row['pi']} - {row['date']}.pdf"
    with open(row["path"], "rb") as fh:
        blob = fh.read()
    doc = documents.save(co["id"], co.get("slug") or company, name, "application/pdf", blob, kind="proforma",
                         uploaded_by=f"proforma:{row['pi']}", push=False, deal_id=int(deal_id) if deal_id else None)
    filed = None
    try:      # client work lives in the client's Drive folder, beside the quotation it is raised against
        from . import drive as _drive
        parent = (data.get("clients_drive_folder") or "").strip()
        client = (customer or "").split(",")[0].strip()
        if parent and client:
            tok = _drive.access_token()
            f = _drive.ensure_client_folder(client, parent, token=tok)
            if f.get("id"):
                fid = _drive.upload_to_folder(f["id"], name, "application/pdf", blob, token=tok)
                db.execute("update company_documents set drive_id=%s, client=%s where id=%s", (fid, f["name"], doc["id"]))
                filed = f["name"]
    except Exception as _de:  # noqa: BLE001 - the card and the library copy survive a Drive hiccup
        print(f"[proforma] drive: {type(_de).__name__}: {_de}", flush=True)
    proforma.update_record(number, row["pi"], doc_id=doc["id"])
    cur = row["currency"]
    draft = (f"PRO FORMA INVOICE {row['pi']} for {customer or 'the client'}\n\n"
             f"{row['description']}\n"
             f"Quotation {number} v{row['v']}: {_pf_money(row['net'], cur)} before VAT. "
             f"Stage {row['stage']} of {row['stages']} ({row['pct']:g}%, {row['due_text'] or 'per the signed terms'}).\n\n"
             f"Subtotal {_pf_money(row['amount'], cur)}\nVAT ({float(row['vat_rate']) * 100:g}%) "
             f"{_pf_money(row['vat'], cur)}\n"
             + (f"VAT note: {row['vat_note']}\n" if row.get("vat_note") else "") +
             f"Amount due {_pf_money(row['total'], cur)}\n\n"
             f"The PDF is attached to this card" + (f" and filed to the {filed} client folder on Drive" if filed else "")
             + ". Nothing has been sent. Approve it and I draft the email to the client with it attached; that "
               "email needs your own PIN to send. To change who it is billed to, tell Talk the legal name, "
               f"address and TRN and ask it to replace {row['pi']}.")
    skill = store.get_skill_by_key(co["id"], proforma.SKILL_KEY) or store.get_skill_by_key(co["id"], QUOTE_SKILL_KEY)
    req = {"kind": "proforma", "company": company, "proforma": {k: v for k, v in row.items() if k != "path"},
           "number": number, "customer": customer, "deal_id": int(deal_id) if deal_id else None,
           "file": row["path"], "attach_docs": [documents.card_ref(doc)],
           "title": f"Pro forma invoice {row['pi']}: {customer}"}
    t = db.execute(
        "insert into tasks (company_id,skill_id,kind,request,draft,status,origin,title,deal_id) "
        "values (%s,%s,'content',%s,%s,'awaiting_approval','cortex',%s,%s) returning *",
        (co["id"], skill["id"] if skill else None, Json(req), draft, req["title"], int(deal_id) if deal_id else None))
    proforma.update_record(number, row["pi"], task_id=t["id"])
    if deal_id:
        pipeline.log_deal(int(deal_id), "proforma_issued",
                          f"Pro forma {row['pi']} issued: {row['description']}, {_pf_money(row['total'], cur)} "
                          f"{_vat_words(row)}. Card {t['id']}.", ref=f"proforma:{row['pi']}")
    return t


def _approve_proforma(task: dict, skill: dict, company: dict, actor: str) -> dict:
    """Approving a pro forma card drafts the email that carries it (the same last step as a proposal), on the
    finance-invoice-sending lane. The email is MONEY (`request.money`): only the owner's own step-up sends it.
    The payment follow-up clock arms when that email is SENT, never before."""
    from . import proforma
    req = dict(task.get("request") or {})
    pf = req.get("proforma") or {}
    did = task.get("deal_id") or req.get("deal_id")

    def keep(note: str) -> dict:
        base = (task.get("draft") or "").split("\n\nEMAIL NOT DRAFTED:")[0]
        store.update_task(task["id"], status="awaiting_approval", draft=f"{base}\n\nEMAIL NOT DRAFTED: {note}")
        return {"blocked": True, "error": note}
    if not did:
        return keep("this pro forma is not on an opportunity, so I do not know who to write to. Ask Talk to "
                    "draft the email and attach it.")
    deal = db.one("select id, title, contact_email from crm_projects where id=%s", (int(did),)) or {}
    to = (deal.get("contact_email") or "").strip().lower()
    if not to:
        return keep(f"opportunity #{did} has no contact to write to. Tell Talk who the contact is, then approve again.")
    refs = [a for a in (req.get("attach_docs") or []) if a.get("id")][:1]
    if not refs:
        return keep("the pro forma PDF is not in the library, so no email was drafted.")
    _open = db.one("select id from tasks where company_id=%s and kind in ('email_reply','email_draft') and "
                   "status = any(%s) and lower(request->'inquiry'->>'email')=%s order by id desc limit 1",
                   (company["id"], list(_OPEN_CARD), to))
    if _open:
        return keep(f"there is already an open email to {to}: card #{_open['id']}. Send, correct or cancel that "
                    "card, then approve this one again.")
    sk = (store.get_skill_by_key(company["id"], proforma.SEND_SKILL_KEY)
          or store.get_skill_by_key(company["id"], "email-handling") or skill)
    name = ""
    try:
        name = crm._name_of(to) or ""
    except Exception:  # noqa: BLE001
        pass
    cur = pf.get("currency") or "AED"
    title = deal.get("title") or req.get("customer") or ""
    ereq = {"outbound": True, "deal_id": int(did), "proforma_card": task["id"], "money": True,
            "proforma": {"pi": pf.get("pi"), "number": pf.get("number")}, "attach_docs": refs,
            "brief": (f"Send pro forma invoice {pf.get('pi')} for \"{title}\". The PDF is attached to this email. "
                      f"These are the only figures you may state, exactly as written: {pf.get('description')}; "
                      f"amount due {_pf_money(pf.get('total') or 0, cur)} {_vat_words(pf)}; payment by bank transfer "
                      "to the account on the pro forma. They signed and returned the quotation: acknowledge it. "
                      "The INVOICE EMAIL standing rules on this skill govern the rest. Continue the conversation "
                      "we already have with them."),
            "inquiry": {"name": name, "email": to, "message": "",
                        "subject": f"Pro forma invoice {pf.get('pi')}, quotation {pf.get('number')}"},
            "on_done_reminders": [
                {"title": f"Payment follow-up (gentle): pro forma {pf.get('pi')} for '{title}'", "days": 8},
                {"title": f"Payment follow-up (firmer, attach statement): pro forma {pf.get('pi')} '{title}'", "days": 15},
                {"title": f"Payment ESCALATION: pro forma {pf.get('pi')} '{title}' still unpaid", "days": 22}]}
    t = store.create_task(company["id"], sk["id"], "email_draft", ereq)
    db.execute("update tasks set deal_id=%s where id=%s", (int(did), t["id"]))
    msg = (f"Pro forma {pf.get('pi')} approved. The email to {name or to} is being drafted as card #{t['id']} with "
           f"{refs[0].get('filename')} attached. That card needs your own PIN to send.")
    store.update_task(task["id"], status="done", draft=msg)
    store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"email_card": t["id"], "proforma": pf.get("pi")})
    pipeline.log_deal(int(did), "note", f"Pro forma {pf.get('pi')} approved on card {task['id']}; "
                                        f"cover email drafted as card {t['id']}.")
    return {"approved": True, "email_card": t["id"], "note": msg}


def _proforma_sent(task: dict) -> None:
    """The email carrying a pro forma went out: mark it sent and start the payment follow-up clock."""
    pf = (task.get("request") or {}).get("proforma") or {}
    if not pf.get("pi"):
        return
    from . import proforma
    proforma.update_record(pf.get("number") or "", pf["pi"], status="sent",
                           sent=datetime.now(timezone.utc).isoformat(), email_card=task["id"])
    _did = task.get("deal_id") or (task.get("request") or {}).get("deal_id")
    if _did and crm.final_payment_active(_did):
        # ONE CHASE, NOT TWO (owner, 10 Dec 2026): the first-delivery reminders already run every 3 working days on
        # this project, so the pro forma's 8/15/22-day payment reminders are not armed on top of them
        pipeline.log_deal(int(_did), "note", f"Pro forma {pf['pi']} sent; the final-payment reminders already running "
                                             "on this project cover it, so no separate payment reminders were set.")
        return
    _arm_on_done_reminders(task)


# THE TAX INVOICE (owner, 21 Oct 2026): "there's no need to sign a tax invoice ... it doesn't need any terms on it".
# Card 1401 ("Tax invoice for quotation SEN-2026-0021") was a quotation prep card, because its words said "quotation",
# and approving it built quotation SEN-2026-0055 with the acceptance block and the 24 terms. A tax invoice is its own
# document (`taxinvoice.py`): figures from the stored quotation version, number from the owner-seeded sequence, no
# signature, no terms. Raised as a card; approving it drafts the (money) email, exactly as a pro forma does.
def deliver_tax_invoice(company: str, number: str, *, version: int | None = None, deal_id: int | None = None,
                        billed_to: list | None = None, paid: float = 0.0, supply_date: str = "",
                        replace: str | None = None, vat_pct=None, vat_note: str = "", actor: str = "") -> dict:
    from . import taxinvoice
    co = store.get_company_by_slug(company)
    if not co:
        raise ValueError(f"unknown company {company}")
    data = profile.get(co["id"]) or {}
    if not deal_id:
        _row = db.one("select deal_id from tasks where kind='quotation' and request->>'number'=%s and "
                      "deal_id is not null order by id desc limit 1", (number,))
        deal_id = (_row or {}).get("deal_id")
    if not version and deal_id:
        _sr = _signed_record(int(deal_id))
        version = _sr["v"] if _sr and _sr.get("number") == number else None
    key = f"tax_invoices:{number}"
    reg = db.setting_get(key) or []
    live = [r for r in reg if r.get("status") != "void"]
    if replace:
        old = next((r for r in live if r.get("no") == replace), None)
        if not old:
            raise ValueError(f"{replace} is not a live tax invoice of {number}")
        if old.get("status") == "sent":
            raise ValueError(f"{replace} has already been sent. A sent tax invoice is corrected with a credit note, "
                             "agreed with the accountant, never silently replaced.")
        old["status"] = "void"
        db.execute("update tasks set status='cancelled', updated_at=now() where kind='content' and "
                   "request->>'kind'='tax_invoice' and request->'tax_invoice'->>'no'=%s and status='awaiting_approval'",
                   (replace,))
        if old.get("doc_id"):
            db.execute("update company_documents set filename = 'VOID ' || filename where id=%s and "
                       "filename not like 'VOID %%'", (int(old["doc_id"]),))
        live = [r for r in live if r.get("no") != replace]
    elif live:
        raise ValueError(f"tax invoice {live[-1]['no']} is already issued for {number}. Ask to replace it "
                         "(replace=<number>) if it is wrong and not yet sent.")
    if billed_to and deal_id:      # remembered on the client account, the same block the pro forma reads
        try:
            db.execute("alter table crm_accounts add column if not exists billing jsonb")
            acc = db.one("select account_id from crm_projects where id=%s", (int(deal_id),)) or {}
            if acc.get("account_id"):
                ls = [str(x).strip() for x in billed_to if str(x).strip()]
                _t = next((re.sub(r"(?i)^trn[:\s]*", "", x) for x in ls if re.match(r"(?i)^trn\b", x)), "")
                _r = [x for x in ls if not re.match(r"(?i)^trn\b", x)]
                db.execute("update crm_accounts set billing=%s where id=%s",
                           (Json({"name": _r[0] if _r else "", "address": _r[1:], "trn": _t}), acc["account_id"]))
        except Exception:  # noqa: BLE001
            pass
    lines = [str(x).strip() for x in (billed_to or _proforma_billed_to(deal_id, "")) if str(x).strip()]
    trn = next((re.sub(r"(?i)^trn[:\s]*", "", x) for x in lines if re.match(r"(?i)^trn\b", x)), "")
    rest = [x for x in lines if not re.match(r"(?i)^trn\b", x)]
    inv = taxinvoice.build(co, number, version=version, billed_to=rest[0] if rest else "", billed_address=rest[1:],
                           billed_trn=trn, paid=float(paid or 0), supply_date=supply_date or "",
                           vat_pct=vat_pct, vat_note=vat_note)
    if vat_pct is not None and str(vat_pct).strip() != "":
        from . import proforma as _pfr
        _pfr.remember_vat(number, float(inv["vat_rate"]), inv.get("vat_note") or "", by=actor)
    customer = inv["billed_to"]
    safe = re.sub(r"[^A-Za-z0-9 -]", "", customer)[:60].strip()
    name = f"{safe + ' - ' if safe else ''}Tax invoice {inv['no']} - {inv['date']}.pdf"
    with open(inv["path"], "rb") as fh:
        blob = fh.read()
    doc = documents.save(co["id"], co.get("slug") or company, name, "application/pdf", blob, kind="tax-invoice",
                         uploaded_by=f"taxinvoice:{inv['no']}", push=False, deal_id=int(deal_id) if deal_id else None)
    filed = None
    try:
        from . import drive as _drive
        parent = (data.get("clients_drive_folder") or "").strip()
        client = customer.split(",")[0].strip()
        if parent and client:
            tok = _drive.access_token()
            f = _drive.ensure_client_folder(client, parent, token=tok)
            if f.get("id"):
                fid = _drive.upload_to_folder(f["id"], name, "application/pdf", blob, token=tok)
                db.execute("update company_documents set drive_id=%s, client=%s where id=%s", (fid, f["name"], doc["id"]))
                filed = f["name"]
    except Exception as _de:  # noqa: BLE001
        print(f"[taxinvoice] drive: {type(_de).__name__}: {_de}", flush=True)
    cur = inv["currency"]
    rec = {k: inv[k] for k in ("no", "date", "quotation", "net", "vat", "total", "paid", "due_amount", "currency",
                                "vat_rate", "vat_note")}
    draft = (f"TAX INVOICE {inv['no']} for {customer or 'the client'}\n\n"
             f"Against quotation {inv['quotation']}: {_pf_money(inv['net'], cur)} before VAT, "
             f"VAT ({float(inv['vat_rate']) * 100:g}%) {_pf_money(inv['vat'], cur)}, total {_pf_money(inv['total'], cur)}"
             + (f" ({inv['vat_note']})" if inv.get("vat_note") else "")
             + (f", paid {_pf_money(inv['paid'], cur)}" if inv.get("paid") else "")
             + f". Amount due {_pf_money(inv['due_amount'], cur)}.\n\n"
             + ("" if trn else "Billed To carries no TRN: if the client is VAT registered, tell Talk their TRN and "
                                f"ask it to replace {inv['no']}.\n\n")
             + "The PDF is attached to this card" + (f" and filed to the {filed} client folder on Drive" if filed else "")
             + ". Nothing has been sent. Approve it and I draft the email to the client with it attached; that "
               "email needs your own PIN to send.")
    skill = store.get_skill_by_key(co["id"], "finance-quote-to-invoice") or store.get_skill_by_key(co["id"], QUOTE_SKILL_KEY)
    req = {"kind": "tax_invoice", "company": company, "tax_invoice": rec, "number": number, "customer": customer,
           "deal_id": int(deal_id) if deal_id else None, "file": inv["path"], "attach_docs": [documents.card_ref(doc)],
           "title": f"Tax invoice {inv['no']}: {customer}"}
    t = db.execute(
        "insert into tasks (company_id,skill_id,kind,request,draft,status,origin,title,deal_id) "
        "values (%s,%s,'content',%s,%s,'awaiting_approval','cortex',%s,%s) returning *",
        (co["id"], skill["id"] if skill else None, Json(req), draft, req["title"], int(deal_id) if deal_id else None))
    # `reg` holds the voided row too (marked in place above): a number is never reused or dropped from the record
    db.setting_set(key, [*reg, {**rec, "status": "issued", "doc_id": doc["id"], "task_id": t["id"]}])
    if deal_id:
        pipeline.log_deal(int(deal_id), "tax_invoice_issued",
                          f"Tax invoice {inv['no']} issued against {inv['quotation']}: {_pf_money(inv['total'], cur)} "
                          f"{_vat_words(inv)}. Card {t['id']}.", ref=f"taxinvoice:{inv['no']}")
    return t


def _approve_tax_invoice(task: dict, skill: dict, company: dict, actor: str) -> dict:
    """Approving a tax invoice card drafts the email that carries it; the email is MONEY (owner's own PIN)."""
    req = dict(task.get("request") or {})
    ti = req.get("tax_invoice") or {}
    did = task.get("deal_id") or req.get("deal_id")

    def keep(note: str) -> dict:
        base = (task.get("draft") or "").split("\n\nEMAIL NOT DRAFTED:")[0]
        store.update_task(task["id"], status="awaiting_approval", draft=f"{base}\n\nEMAIL NOT DRAFTED: {note}")
        return {"blocked": True, "error": note}
    if not did:
        return keep("this tax invoice is not on an opportunity, so I do not know who to write to.")
    deal = db.one("select id, title, contact_email from crm_projects where id=%s", (int(did),)) or {}
    to = (deal.get("contact_email") or "").strip().lower()
    if not to:
        return keep(f"opportunity #{did} has no contact to write to. Tell Talk who the contact is, then approve again.")
    refs = [a for a in (req.get("attach_docs") or []) if a.get("id")][:1]
    if not refs:
        return keep("the tax invoice PDF is not in the library, so no email was drafted.")
    _open = db.one("select id from tasks where company_id=%s and kind in ('email_reply','email_draft') and "
                   "status = any(%s) and lower(request->'inquiry'->>'email')=%s order by id desc limit 1",
                   (company["id"], list(_OPEN_CARD), to))
    if _open:
        return keep(f"there is already an open email to {to}: card #{_open['id']}. Send, correct or cancel that "
                    "card, then approve this one again.")
    from . import proforma
    sk = (store.get_skill_by_key(company["id"], proforma.SEND_SKILL_KEY)
          or store.get_skill_by_key(company["id"], "email-handling") or skill)
    name = ""
    try:
        name = crm._name_of(to) or ""
    except Exception:  # noqa: BLE001
        pass
    cur = ti.get("currency") or "AED"
    title = deal.get("title") or req.get("customer") or ""
    due = float(ti.get("due_amount") or 0)
    ereq = {"outbound": True, "deal_id": int(did), "tax_invoice_card": task["id"], "money": True,
            "tax_invoice": {"no": ti.get("no"), "number": req.get("number")}, "attach_docs": refs,
            "brief": (f"Send tax invoice {ti.get('no')} for \"{title}\". The PDF is attached to this email. These are "
                      f"the only figures you may state, exactly as written: total {_pf_money(ti.get('total') or 0, cur)} "
                      f"{_vat_words(ti)}; " + (f"amount due {_pf_money(due, cur)}, payable by bank transfer to the account "
                                            "on the invoice" if due > 0 else "nothing further is due")
                      + ". The INVOICE EMAIL standing rules on this skill govern the rest. Continue the conversation "
                        "we already have with them."),
            "inquiry": {"name": name, "email": to, "message": "",
                        "subject": f"Tax invoice {ti.get('no')}, quotation {req.get('number')}"}}
    t = store.create_task(company["id"], sk["id"], "email_draft", ereq)
    db.execute("update tasks set deal_id=%s where id=%s", (int(did), t["id"]))
    msg = (f"Tax invoice {ti.get('no')} approved. The email to {name or to} is being drafted as card #{t['id']} with "
           f"{refs[0].get('filename')} attached. That card needs your own PIN to send.")
    store.update_task(task["id"], status="done", draft=msg)
    store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"email_card": t["id"], "tax_invoice": ti.get("no")})
    pipeline.log_deal(int(did), "note", f"Tax invoice {ti.get('no')} approved on card {task['id']}; "
                                        f"cover email drafted as card {t['id']}.")
    return {"approved": True, "email_card": t["id"], "note": msg}


def _tax_invoice_sent(task: dict) -> None:
    ti = (task.get("request") or {}).get("tax_invoice") or {}
    if not ti.get("no") or not ti.get("number"):
        return
    key = f"tax_invoices:{ti['number']}"
    reg = db.setting_get(key) or []
    for r in reg:
        if r.get("no") == ti["no"]:
            r.update(status="sent", sent=datetime.now(timezone.utc).isoformat(), email_card=task["id"])
    db.setting_set(key, reg)


def _signed_card_text(co: dict, deal: dict, m: dict, seen: dict, data: dict, filename: str, sender: str) -> str:
    from . import proforma
    entry, cur = m["entry"], (data.get("currency") or "AED").upper()
    net = proforma.net_of(entry)
    try:
        splits = proforma.splits_of(entry)
        stages = "; ".join(f"{s['pct']:g}% {s['due']}" for s in splits)
        first = (f"the pro forma for stage 1 ({splits[0]['pct']:g}% = "
                 f"{_pf_money(round(net * splits[0]['pct'] / 100, 2), cur)} + VAT) is issued as a card for your review")
    except ValueError as e:
        stages, first = f"NOT READABLE: {e}", "no pro forma can be issued until you state the payment split"
    yes = lambda b: "yes" if b else "no"  # noqa: E731
    who = ", ".join(x for x in (seen.get("signer_name"), seen.get("signer_position"), seen.get("signed_date")) if x)
    flags = "\n".join(f"- {f}" for f in m["flags"]) or "- nothing: the returned copy matches what we issued."
    return (f"SIGNED QUOTATION RECEIVED\n\n"
            f"{(entry.get('spec') or {}).get('customer') or deal.get('title')} returned quotation {m['number']} "
            f"({filename}" + (f", from {sender}" if sender else "") + ").\n\n"
            f"Matched to our stored v{m['v']} ({m['how']}): {_pf_money(net, cur)} + VAT = "
            f"{_pf_money(proforma.gross_of(entry, data), cur)}.\n"
            f"Payment stages it printed: {stages}.\n"
            f"On the returned copy: signature {yes(seen.get('signature_visible'))}, company stamp "
            f"{yes(seen.get('stamp_visible'))}" + (f", signed by {who}" if who else "") + ".\n\n"
            f"CHECK BEFORE CONFIRMING\n{flags}\n\n"
            f"Approve to confirm it is signed: opportunity #{deal.get('id')} moves to Booked, these payment stages "
            f"are recorded on it, and {first}. Nothing is sent to the client. If they signed a different "
            "version, reply on this card with it (for example: they signed v2).")


def _check_signed_quotation(co: dict, deal_id: int, doc: dict, data_bytes: bytes, e: dict) -> dict | None:
    """A PDF just arrived on a deal: is it one of our quotations, signed and returned? Code gates the model
    call (the deal has a quotation, none confirmed signed yet, the PDF is a scan or names a quotation), a
    Haiku pass READS the pages, code matches the stored version, and a confirm card is raised. Never acts."""
    from . import proforma
    if not proforma.deal_quotations(int(deal_id)) or _signed_record(int(deal_id)):
        return None
    if db.one("select id from tasks where kind='content' and request->>'kind'='signed_quotation' and deal_id=%s "
              "and (status = any(%s) or request->'signed'->>'doc_id' = %s) limit 1",
              (int(deal_id), list(_OPEN_CARD), str(doc["id"]))):
        return None
    text = ""
    try:
        text = documents.text_of(doc) or ""
    except Exception:  # noqa: BLE001
        pass
    if not proforma.worth_reading(doc.get("filename") or "", text, len(data_bytes or b"")):
        return None
    seen = proforma.read_returned(data_bytes, co.get("slug"))
    if not seen.get("is_quotation") or not (seen.get("signature_visible") or seen.get("stamp_visible")
                                            or seen.get("acceptance_filled")):
        return None
    pdata = profile.get(co["id"]) or {}
    m = proforma.match_signed(int(deal_id), seen, pdata)
    if not m:
        notifications.notify("A signed quotation may have come back, but I could not match it",
                             f"{doc.get('filename')} on opportunity #{deal_id} reads as a signed quotation "
                             f"(number seen: {seen.get('quotation_number') or 'none'}) and matches none of this "
                             "opportunity's quotations. Tell Talk which quotation they signed.",
                             priority="high", category="approval", company_id=co["id"],
                             target_type="deal", target_id=str(deal_id), dedup_key=f"signed-unmatched:{doc['id']}")
        return None
    db.execute("update company_documents set kind='signed-quotation' where id=%s", (int(doc["id"]),))
    deal = db.one("select id, title from crm_projects where id=%s", (int(deal_id),)) or {"id": deal_id}
    return _raise_signed_card(co, deal, m, seen, pdata, doc, e.get("email") or "")


def _raise_signed_card(co: dict, deal: dict, m: dict, seen: dict, pdata: dict, doc: dict | None, sender: str) -> dict:
    from . import proforma
    skill = store.get_skill_by_key(co["id"], proforma.SKILL_KEY) or store.get_skill_by_key(co["id"], QUOTE_SKILL_KEY)
    fn = (doc or {}).get("filename") or "reported to Talk, no file read"
    req = {"kind": "signed_quotation", "company": co.get("slug"), "deal_id": int(deal["id"]),
           "signed": {"number": m["number"], "v": m["v"], "doc_id": (doc or {}).get("id"), "seen": seen,
                      "flags": m["flags"], "sender": sender, "filename": fn},
           "title": f"Signed quotation {m['number']} v{m['v']}: confirm ({deal.get('title') or ''})"[:180]}
    if doc:
        req["attach_docs"] = [documents.card_ref(doc)]
    t = db.execute(
        "insert into tasks (company_id,skill_id,kind,request,draft,status,origin,title,deal_id) "
        "values (%s,%s,'content',%s,%s,'awaiting_approval','cortex',%s,%s) returning *",
        (co["id"], skill["id"] if skill else None, Json(req),
         _signed_card_text(co, deal, m, seen, pdata, fn, sender), req["title"], int(deal["id"])))
    pipeline.log_deal(int(deal["id"]), "note", f"A signed copy of quotation {m['number']} came back ({fn}); "
                                               f"matched to v{m['v']}. Waiting for the owner to confirm on card {t['id']}.",
                      ref=f"signed-seen:{(doc or {}).get('id') or t['id']}")
    notifications.notify(f"Signed quotation {m['number']} is back", f"{deal.get('title')}: confirm it on card "
                         f"#{t['id']} and the pro forma is issued." + (" CHECK: " + "; ".join(m["flags"]) if m["flags"] else ""),
                         priority="high", category="approval", company_id=co["id"], target_type="task",
                         target_id=str(t["id"]), dedup_key=f"signed:{deal['id']}:{m['number']}")
    return t


def mark_quotation_signed(company: str, number: str, *, version: int | None = None, deal_id: int | None = None) -> dict:
    """The owner or the team TELLS Cortex a quotation was signed (on paper, by WhatsApp, in a meeting): the
    same confirm card as a detected return, so the confirmation step is never skipped."""
    from . import proforma
    co = store.get_company_by_slug(company)
    if not co:
        raise ValueError(f"unknown company {company}")
    entry = proforma.entry_for(number, version)
    if not entry:
        raise ValueError(f"no stored quotation {number}" + (f" v{version}" if version else ""))
    if not deal_id:
        _row = db.one("select deal_id from tasks where kind='quotation' and request->>'number'=%s and "
                      "deal_id is not null order by id desc limit 1", (number,))
        deal_id = (_row or {}).get("deal_id")
    if not deal_id:
        raise ValueError(f"quotation {number} is not on an opportunity; tell me which opportunity it belongs to")
    if _signed_record(int(deal_id)):
        raise ValueError(f"opportunity #{deal_id} already has a confirmed signed quotation: {_signed_record(int(deal_id))}")
    if version is None:      # the last version actually SENT, when the timeline knows it
        q = next((x for x in proforma.deal_quotations(int(deal_id)) if x["number"] == number), None)
        if q and q["sent"]:
            entry = proforma.entry_for(number, max(q["sent"])) or entry
    deal = db.one("select id, title from crm_projects where id=%s", (int(deal_id),)) or {"id": deal_id}
    m = {"number": number, "v": int(entry.get("v") or 1), "how": "as reported to Talk", "entry": entry,
         "flags": ["no returned copy was read: this was reported by hand, so check the signed copy yourself"]}
    return _raise_signed_card(co, deal, m, {}, profile.get(co["id"]) or {}, None, "")


def _signed_reply(task: dict, text: str) -> bool:
    """A reply on a signed-quotation card that names a version ('they signed v2') re-matches it by code."""
    from . import proforma
    mm = re.search(r"\bv(?:ersion)?\s*(\d{1,2})\b", text or "", re.I)
    req = dict(task.get("request") or {})
    sg = dict(req.get("signed") or {})
    entry = proforma.entry_for(sg.get("number") or "", int(mm.group(1))) if mm else None
    if not entry:
        return False
    co = store.get_company(task["company_id"])
    pdata = profile.get(co["id"]) or {}
    deal = db.one("select id, title from crm_projects where id=%s", (int(req["deal_id"]),)) or {"id": req["deal_id"]}
    m = {"number": sg["number"], "v": int(entry["v"]), "how": "the version you named", "entry": entry,
         "flags": [f for f in (sg.get("flags") or []) if "signed v" not in f and "matches no stored" not in f]}
    sg.update(v=m["v"], flags=m["flags"])
    req["signed"] = sg
    req["title"] = re.sub(r" v\d+:", f" v{m['v']}:", req.get("title") or "")
    store.update_task(task["id"], request=req, status="awaiting_approval", title=req["title"],
                      draft=_signed_card_text(co, deal, m, sg.get("seen") or {}, pdata, sg.get("filename") or "",
                                              sg.get("sender") or ""))
    return True


def _confirm_signed(task: dict, skill: dict, company: dict, actor: str) -> dict:
    """The owner confirms the quotation is signed: payment stages onto the deal, the deal's value set from the
    SIGNED version, the first pro forma issued, then Booked (which starts the project: kickoff card, plan)."""
    from . import proforma
    req = dict(task.get("request") or {})
    sg = req.get("signed") or {}
    did = int(req.get("deal_id") or task.get("deal_id"))
    entry = proforma.entry_for(sg.get("number") or "", sg.get("v"))

    def keep(note: str) -> dict:
        base = (task.get("draft") or "").split("\n\nNOT CONFIRMED:")[0]
        store.update_task(task["id"], status="awaiting_approval", draft=f"{base}\n\nNOT CONFIRMED: {note}")
        return {"blocked": True, "error": note}
    if not entry:
        return keep(f"quotation {sg.get('number')} v{sg.get('v')} is not in the version registry.")
    try:
        splits = proforma.splits_of(entry)
    except ValueError as e:
        return keep(f"{e}. Tell Talk the payment split for this job (for example 50/25/25) and confirm again.")
    crm.set_deal_terms(did, [{"pct": s["pct"], "due": s["due"]} for s in splits])
    net = proforma.net_of(entry)
    cur = ((profile.get(company["id"]) or {}).get("currency") or "AED").upper()
    db.execute("update crm_projects set value=%s, currency=%s, updated_at=now() where id=%s", (net, cur, did))
    pipeline.log_deal(did, "quotation_signed",
                      f"Quotation {sg['number']} v{sg['v']} SIGNED by the client, confirmed by {actor}: "
                      f"{_pf_money(net, cur)} + VAT, " + "; ".join(f"{s['pct']:g}% {s['due']}" for s in splits) + ".",
                      ref=f"quotation-signed:{sg['number']}:v{sg['v']}")
    card, note = None, ""
    try:
        card = deliver_proforma(company["slug"], sg["number"], version=sg["v"], stage=1, deal_id=did)
    except ValueError as e:          # already issued for stage 1, or unpriced: the confirmation still stands
        note = f" No new pro forma: {e}."
    _withdrawn = []
    for o in deal_options(did):        # the client chose: every other option is withdrawn, kept on record
        orq = o.get("request") or {}
        if orq.get("number") and orq.get("number") != sg["number"]:
            if o.get("status") in ("awaiting_approval", "awaiting_correction"):
                store.update_task(o["id"], status="cancelled",
                                  request={**orq, "cancelled_reason": f"the client signed {sg['number']}"})
            try:
                from . import documents as _docs
                _olds = [r["id"] for r in db.query("select id from company_documents where superseded_by is null and "
                                                   "filename ilike %s", (f"%Quotation {orq['number']}%",))]
                _keep = db.one("select id from company_documents where filename ilike %s order by id desc limit 1",
                               (f"%Quotation {sg['number']}%",))
                if _olds and _keep:
                    _docs.supersede(_olds, _keep["id"])
            except Exception:  # noqa: BLE001
                pass
            _withdrawn.append(f"Option {orq.get('option')} ({orq['number']})")
    if _withdrawn:
        pipeline.log_deal(did, "note", f"The client signed {sg['number']}: withdrawn " + ", ".join(_withdrawn) + ".")
    d = db.one("select stage from crm_projects where id=%s", (did,)) or {}
    if d.get("stage") in crm.FORECAST_STAGES:
        crm.set_project_stage(did, "Booked", actor=actor)
    msg = (f"Confirmed signed: quotation {sg['number']} v{sg['v']}. Opportunity #{did} is Booked with its payment "
           "stages recorded." + (f" Pro forma card #{card['id']} is in the Inbox." if card else note))
    store.update_task(task["id"], status="done", draft=msg)
    store.log_decision(task["id"], skill["id"], actor, "approve",
                       snapshot={"signed": {"number": sg["number"], "v": sg["v"]}, "proforma_card": (card or {}).get("id")})
    return {"approved": True, "note": msg, "proforma_card": (card or {}).get("id")}


def _prep_build_proforma(task: dict, skill: dict, company: dict, actor: str) -> dict:
    """An 'Advance invoice' / 'Balance invoice' card from the stage playbook (crm._stage_patterns) is
    ACTIONABLE: approving it issues the pro forma for that stage against the deal's signed quotation."""
    from . import proforma
    req = task.get("request") or {}
    did = req.get("deal_id") or task.get("deal_id")
    sr = _signed_record(int(did)) if did else None
    if not sr:
        qs = proforma.deal_quotations(int(did)) if did else []
        if len(qs) == 1 and qs[0]["sent"]:
            sr = {"number": qs[0]["number"], "v": max(qs[0]["sent"])}
    if not sr:
        store.update_task(task["id"], status="awaiting_approval")
        return {"blocked": True, "error": "no signed quotation is recorded on this opportunity. Tell Talk which "
                                          "quotation the client signed, then approve this card again."}
    try:
        entry = proforma.entry_for(sr["number"], sr["v"])
        n = len(proforma.splits_of(entry))
        stage = n if req.get("proforma_stage") == "last" else 1
        card = deliver_proforma(company["slug"], sr["number"], version=sr["v"], stage=stage, deal_id=int(did))
    except ValueError as e:
        store.update_task(task["id"], status="awaiting_approval")
        return {"blocked": True, "error": str(e)}
    store.update_task(task["id"], status="done",
                      draft=(task.get("draft") or "") + f"\n\nIssued as pro forma card #{card['id']}.")
    store.log_decision(task["id"], skill["id"], actor, "approve", snapshot={"proforma_card": card["id"]})
    return {"approved": True, "proforma_card": card["id"]}


def _push_quote_to_client_drive(co: dict, customer: str, number: str, x: dict, pdf_path: str | None) -> dict:
    """House filing rule: every quotation version lands in the client's folder under SENSA CLIENTS on the
    shared drive, named `<number> vN - YYYY-MM-DD`, so the team can review and relabel amendments. The
    client folder is found-or-created with duplicate protection; a near-duplicate name blocks filing and
    is reported on the card instead. Fail-soft: a Drive hiccup never loses the quotation card."""
    from . import drive as _drive
    try:
        prof = profile.get(co["id"]) or {}
        parent = (prof.get("clients_drive_folder") or "").strip()
        client = (customer or "").split(",")[0].strip()
        if not parent or not client:
            return {"filed": False, "reason": "no clients_drive_folder configured" if not parent else "no client name"}
        tok = _drive.access_token()
        f = _drive.ensure_client_folder(client, parent, token=tok)
        if not f.get("id"):
            return {"filed": False, "reason": "near-duplicate client folders — pick one and file manually",
                    "candidates": f.get("candidates")}
        # version = count of existing files for this quote number, + 1
        import httpx as _hx
        r = _hx.get(f"{_drive.API}/files", params={
            "q": f"'{f['id']}' in parents and name contains '{number}' and trashed=false",
            "includeItemsFromAllDrives": "true", "supportsAllDrives": "true", "fields": "files(id)"},
            headers={"Authorization": f"Bearer {tok}"}, timeout=30)
        n = (len(r.json().get("files", [])) // 2) + 1 if r.status_code == 200 else 1
        # the VERSION REGISTRY is the truth for vN; a reissued number, a PDF-only render or a trashed
        # file throws the folder count off, so the count is only the fallback
        _reg = db.setting_get(f"quote_versions:{number}") or []
        if _reg:
            n = int(_reg[-1].get("v") or n)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        # House naming convention (searchable in Drive): Client - Project - Quotation <number> vN - date
        project = (x.get("project") or "").strip()
        if not project:
            d = db.one("select title from crm_projects p join crm_master m on m.account_id=p.account_id "
                       "where lower(m.email)=lower(%s) and p.stage not in ('Lost','Rejected','Close & review') "
                       "order by p.id desc limit 1", ((x.get("contact_email") or ""),)) if x.get("contact_email") else None
            project = ((d or {}).get("title") or "").split(" - ")[-1].strip()
        base = " - ".join(v for v in (client, project, f"Quotation {number}") if v)
        uploaded = []
        pdf_id = pdf_name = None
        _XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        for path, mime, ext in ((x.get("path"), _XLSX, "xlsx"),
                                (pdf_path, "application/pdf", "pdf")):
            if path and os.path.exists(path):
                name = f"{base} v{n} - {stamp}.{ext}"
                # same name = same version, same day: replace it in place rather than duplicate it
                _fid = _drive.upsert_in_folder(f["id"], name, mime, open(path, "rb").read(), token=tok)
                uploaded.append(name)
                if ext == "pdf":     # the library points at THIS file as the canonical original
                    pdf_id, pdf_name = _fid, name
        try:   # LATEST AT THE TOP, HISTORY IN ARCHIVE (owner, 11 Sep 2026): the version just filed stays in
            # the client folder; every earlier version of this quote moves into the folder's Archive. The
            # quote's companion terms document is never swept up with it.
            _drive.archive_superseded(f["id"], f"Quotation {number}", set(uploaded), token=tok,
                                      exclude="Terms and Conditions")
        except Exception:  # noqa: BLE001
            pass
        try:   # the living ALL VERSIONS workbook is the history, so it lives in Archive
            vp = quotation.build_versions_workbook(x.get("company") or co.get("slug"), number, QUOTES_DIR)
            if vp:
                _drive.upsert_in_folder(_drive.ensure_subfolder(f["id"], "Archive", tok),
                                        f"{base} - ALL VERSIONS.xlsx", _XLSX, open(vp, "rb").read(), token=tok)
                uploaded.append("ALL VERSIONS workbook updated")
        except Exception:  # noqa: BLE001 — the per-version files are already filed
            pass
        return {"filed": True, "folder": f["name"], "folder_id": f["id"], "client": f["name"],
                "folder_created": f.get("created"), "version": n, "files": uploaded,
                "file_id": pdf_id, "file_name": pdf_name}
    except Exception as e:  # noqa: BLE001
        return {"filed": False, "reason": str(e)[:120]}


def _run_report_task(task: dict) -> None:
    """A scheduled report INSTANCE (a 'seo_report'/'ppc_report' child spawned by the unified clock): generate
    the report and turn THIS task into the finished report card in place — one row per occurrence."""
    req = task.get("request") or {}
    company = req.get("company") or (store.get_company(task["company_id"]) or {}).get("slug")
    if task["kind"] == "ppc_report" or req.get("kind") == "ppc_report":
        g = _generate_ppc_report(company, req.get("days", 1))
    else:
        g = _generate_seo_report(company, req.get("days", 28))
    store.update_task(task["id"], kind="report", skill_id=g["skill_id"],
                      request=g["request"], draft=g["summary"], status="awaiting_approval")


def _run_newsletter_scheduled_task(task: dict, skill: dict | None, company: dict | None) -> None:
    """A scheduled newsletter's 1st-of-month arrived (this one-off task was promoted to 'new'). If the company
    is on AUTO, drip it out now; else turn THIS task into the Stage-3 'confirm to send' card in the Inbox."""
    company = company or store.get_company(task["company_id"])
    cid = task["company_id"]
    art = db.setting_get(f"newsletter:{task['id']}")
    if not art:
        store.update_task(task["id"], status="failed", last_status="no built newsletter found")
        return
    if db.setting_get(f"nl_auto:{cid}") and newsletter.check_monthly_cap(len(newsletter.recipients(cid, task["id"])))["ok"]:
        recips = newsletter.recipients(cid, task["id"])
        per_hour = int(db.setting_get("newsletter_per_hour") or newsletter.DEFAULT_PER_HOUR)
        newsletter.enqueue_send(cid, task["id"], art, recips, per_hour)
        store.update_task(task["id"], kind="newsletter_send", schedule_kind=None, run_at=None,
                          status="done", last_status="auto-sent")
        tg.send(f"📤 Auto-sending {company['name']} newsletter '{art['subject']}' to {len(recips):,} "
                f"contacts (drip {per_hour}/hr).")
        return
    summary = newsletter.audience_summary(cid, task["id"])
    store.update_task(task["id"], kind="newsletter_send", schedule_kind=None, run_at=None,
                      draft=f"Subject: {art['subject']}\n\nScheduled for today. Confirm to send.\n"
                            f"Audience: {summary}", status="awaiting_approval")
    tg.send(f"🗓 {company['name']} newsletter due today: '{art['subject']}'. Confirm the send in your Inbox.")


def _run_blog_scheduled_task(task: dict, skill: dict | None, company: dict | None) -> None:
    """A queued blog's publishing day arrived -> publish the staged WordPress draft live (go_live)."""
    info = db.setting_get(f"wp:{task['id']}") or {}
    pid = info.get("post_id")
    site = wp.for_company(company) if company else None
    try:
        result = site.go_live(pid) if (site and pid) else {}
    except Exception as e:  # noqa: BLE001
        # A failed publish must say WHY and reach the Inbox. Snap Rewards 122 + 124 (Jul/Aug 2026) failed with an
        # empty last_status; every authenticated call was a 401 and nobody saw. The cause was a renamed WordPress
        # login (<SLUG>_WP_USER still held the old username), not the app password.
        why = f"{type(e).__name__}: {str(e)[:100]}"
        store.update_task(task["id"], status="failed", last_status=f"publish failed: {why}"[:120])
        name = company["name"] if company else "?"
        notifications.notify(f"Blog did not publish: {info.get('title', '')[:60]}",
                             f"{name}: the scheduled publish failed ({why}). The staged draft is untouched; fix "
                             "the site connection (a 401 means WordPress refused the login: check the username in "
                             "cortex.env still matches the site before replacing the application password) "
                             "and re-run the card from the Calendar.",
                             priority="high", category="approval", company_id=(company or {}).get("id"),
                             target_type="task", target_id=str(task["id"]), dedup_key=f"pubfail:{task['id']}")
        tg.send(f"[{name}] blog '{info.get('title', '')}' did NOT publish: {why}")
        return
    store.update_task(task["id"], status="done", last_status="published")
    store.log_decision(task["id"], task.get("skill_id"), "system", "blog_published",
                       snapshot={"post_id": pid, "link": result.get("link"), "title": info.get("title")})
    if company:
        tg.send(f"🗓 [{company['name']}] blog '{info.get('title','')}' published live on schedule. "
                f"{result.get('link','')}")
        # INBOUND internal linking: now it is a real published URL, seed back-links from relevant existing posts.
        if pid and result.get("link"):
            try:
                from . import blog
                rep = blog.seed_inbound_links(company, pid, result["link"], info.get("title") or "")
                title = info.get("title", "")
                if rep:
                    lines = "\n".join(f"- {r['title']} (anchor: \"{r['anchor']}\")" for r in rep)
                    body = f"{len(rep)} existing post(s) now link to '{title}':\n{lines}"
                    tg.send(f"🔗 [{company['name']}] {body}")
                    notifications.notify(f"Internal links seeded: {len(rep)} post(s) now link to '{title}'",
                                         body, category="report", company_id=company["id"],
                                         target_type="task", target_id=str(task["id"]))
                else:
                    tg.send(f"🔗 [{company['name']}] no inbound links seeded for '{title}' (no clearly relevant posts).")
            except Exception as e:  # noqa: BLE001
                tg.send(f"(inbound link seeding hiccup: {e})")


# ---------- Phase 3: the unified clock (scheduled tasks live in `tasks`, not scheduled_tasks) ----------

def _spawn_recurring_child(template: dict, force: bool = False) -> dict:
    """One occurrence of a recurring template -> a fresh immediate task that flows through the normal
    draft -> manager -> Inbox pipeline (its own approval + history). The template itself never executes.
    The clock never stacks a second occurrence on one still open (audit step 2e); a manual run (force) may."""
    if not force:
        _open = db.one("select * from tasks where parent_id=%s and status in ('new','drafting','queued',"
                       "'awaiting_approval','awaiting_correction') order by id desc limit 1", (template["id"],))
        if _open:
            return _open
    return db.execute(
        "insert into tasks (company_id,skill_id,kind,request,status,origin,title,parent_id) "
        "values (%s,%s,%s,%s,'new',%s,%s,%s) returning *",
        (template["company_id"], template["skill_id"], template["kind"],
         Json(template.get("request") or {}), template.get("origin") or "calendar",
         template.get("title"), template["id"]))


def run_template_now(tid: int) -> dict | None:
    """Manually fire a scheduled/recurring task template right now: spawn a child the engine picks up
    (its schedule/next_run is untouched — a manual run doesn't move the cadence)."""
    t = store.get_task(tid)
    if not t or t.get("schedule_kind") is None:
        return None
    return _spawn_recurring_child(t, force=True)


def promote_due_tasks() -> None:
    """Unified clock (60s tick): turn DUE scheduled tasks (held in `tasks` with status='scheduled') into work.
      one-off   (schedule_kind='once', run_at<=now)  -> flip to 'new' (runs once via process_new_tasks).
      recurring (schedule_kind='recurring', next_run<=now) -> spawn a child 'new' task + bump next_run.
    No-op until the Calendar/Talk (or the 3.4 migration) creates scheduled tasks."""
    for t in db.query("select id, coalesce((request->>'approved_send')::bool, false) ap from tasks "
                      "where schedule_kind='once' and status='scheduled' and coalesce(enabled,true)=true "
                      "and run_at is not null and run_at <= now()"):
        if t["ap"]:      # already owner-approved (approve & schedule): EXECUTE the frozen draft
            try:
                task, skill, company = _load(t["id"])
                _did = task.get("deal_id") or (task.get("request") or {}).get("deal_id")
                _st = (db.one("select stage from crm_projects where id=%s", (int(_did),)) or {}).get("stage") if _did else None
                _to = ((task.get("request") or {}).get("inquiry") or {}).get("email") or ""
                _p = db.one("select lead_status, classification from crm_master where lower(email)=lower(%s)", (_to,)) or {}
                if _p.get("lead_status") == "left-company" or _p.get("classification") == "not_qualified":
                    _st = "a recipient who has left their company" if _p.get("lead_status") == "left-company" \
                        else "a recipient marked not qualified"
                if _st in ("Lost", "Rejected", "Completed", "Dormant") or str(_st or "").startswith("a recipient"):
                    # THE DEAL CLOSED AFTER IT WAS SCHEDULED (13 Oct 2026 map: nothing stopped a scheduled chase on a
                    # deal moved to Lost). Parked for the owner, never sent blind and never silently dropped.
                    db.execute("update tasks set status='awaiting_approval', schedule_kind=null, run_at=null, "
                               "updated_at=now(), request = (request - 'approved_send') || %s::jsonb where id=%s",
                               (json.dumps({"card_problem": f"Held, not sent: since it was scheduled, "
                                                            + (f"the deal moved to {_st}" if not str(_st).startswith("a recipient") else f"it is going to {_st}")
                                                            + ". Approve to send anyway, or skip it."}), t["id"]))
                    continue
                db.execute("update tasks set status='awaiting_approval', last_run=now(), updated_at=now() "
                           "where id=%s", (t["id"],))
                task = store.get_task(t["id"])
                res = _approve(task, skill, company, stepped_up=True)
                tg.send(f"⏱ Scheduled send fired: {(task.get('title') or 'card')[:60]} — "
                        f"{(res or {}).get('sent_to') or 'done'}")
            except Exception as e:  # noqa: BLE001 — never lose the card: park it back for manual approval
                db.execute("update tasks set status='awaiting_approval', updated_at=now() where id=%s", (t["id"],))
                tg.send(f"⚠️ Scheduled send FAILED for card {t['id']}: {e}. It is back in the Inbox.")
            continue
        db.execute("update tasks set status='new', last_run=now(), updated_at=now() where id=%s", (t["id"],))
    for t in db.query("select * from tasks where schedule_kind='recurring' and coalesce(enabled,true)=true "
                      "and next_run is not null and next_run <= now()"):
        try:
            _spawn_recurring_child(t)
            nr = schedule.next_run(t.get("cadence") or "weekly", t.get("weekday") or 0,
                                   8 if t.get("hour") is None else t["hour"], t.get("minute") or 0)
            db.execute("update tasks set last_run=now(), next_run=%s, last_status='ok', updated_at=now() "
                       "where id=%s", (nr, t["id"]))
        except Exception as e:  # noqa: BLE001 — one bad template must not stall the rest
            db.execute("update tasks set last_status=%s where id=%s", (f"error: {e}"[:120], t["id"]))


_DRIP_LOCK = threading.Lock()
_DRIP_STARTED = False


def _start_drip_thread() -> None:
    """Run the newsletter drip on a daemon thread with its own 60s clock. The main loop is single-threaded and
    a blog build with two 4-minute model calls starved the HBMSU send for 25 minutes (14 Sep 2026). The drip
    only reads/writes the jobs table and Mailgun, so it is safe beside the loop; the lock keeps exactly one
    drain running at a time (two drains on the same `sent` offset would mail the same batch twice)."""
    global _DRIP_STARTED
    if _DRIP_STARTED:
        return
    _DRIP_STARTED = True

    def _loop() -> None:
        while True:
            try:
                drain_newsletter_sends()
            except Exception as e:  # noqa: BLE001
                try:
                    tg.send(f"(newsletter drip hiccup: {e})")
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(60)
    threading.Thread(target=_loop, name="newsletter-drip", daemon=True).start()


def drain_newsletter_sends() -> None:
    """Push the next throttled batch of any in-flight newsletter, and alert when one finishes or auto-pauses."""
    if not _DRIP_LOCK.acquire(blocking=False):
        return   # a drain is already running (thread + manual call): never double-send a batch
    try:
        _drain_locked()
    finally:
        _DRIP_LOCK.release()


def _drain_locked() -> None:
    for ev in newsletter.drain_send_jobs():
        co = store.get_company(ev["company_id"])
        coname = co["name"] if co else ""
        if ev["status"] == "done":
            t = store.get_task(ev["task_id"]) if ev.get("task_id") else None
            if t:
                store.log_decision(ev["task_id"], t["skill_id"], "owner", "newsletter_sent",
                                   note=ev["subject"], snapshot={"recipients": ev["sent"]})
            try:
                line = newsletter.stats_line(ev["company_id"], ev.get("job_id"))
            except Exception:  # noqa: BLE001
                line = ""
            tg.send(f"✅ Newsletter fully sent: '{ev['subject']}' -> {ev['sent']:,}/{ev['total']:,} {coname} contacts. "
                    f"{line}")
        elif ev["status"] == "paused":
            tg.send(f"⚠️ Newsletter PAUSED (bounce spike): '{ev['subject']}' at "
                    f"{ev['sent']:,}/{ev['total']:,} {coname}, {ev.get('bounces')} bounces. Check the list/domain.")


def _recover_stranded_tasks() -> None:
    """On startup, rescue any task orphaned in 'drafting' by the previous process. The engine restarts on every
    deploy; a long compose caught mid-flight would otherwise sit in 'drafting' forever and never reach the Inbox.
    Already has a draft -> surface it for approval; nothing drafted yet -> requeue it to run again cleanly."""
    rows = db.query("select id, draft, request->>'kind' rk from tasks where status='drafting'")
    for r in rows:
        if r.get("rk") == "creative_proposal":
            # its "Building..." line is not a deliverable: surfacing it for approval would show an unbuilt deck
            # as ready. The run saved its state after every stage, so a reply resumes it where it stopped.
            store.update_task(r["id"], status="awaiting_correction",
                              draft="The creative proposal was interrupted by a restart. Reply 'resume' on this "
                                    "card and it continues from the last finished stage.")
            continue
        store.update_task(r["id"], status="awaiting_approval" if (r.get("draft") or "").strip() else "new")
    if rows:
        tg.send(f"Recovered {len(rows)} task(s) stranded in 'drafting' by a restart.")
    # a card stuck in 'sending' means a crash happened MID-SEND: the email may or may not have left.
    # Never auto-retry that (a duplicate to a client is worse than a delay) — surface it for a human check.
    # A card stranded in 'sending' is RESOLVED from the Sent folder, not announced. This used to raise a
    # fresh un-deduped notification on EVERY engine restart and never change the status, so one stuck
    # card (437) produced nine identical "interrupted mid-send" alerts over three days while the card
    # itself sat untouched (4 Sep 2026). sweep_stuck_sends settles it and dedups per card.
    try:
        r = sweep_stuck_sends(older_than_minutes=0)
        if any(r.values()):
            tg.send(f"Stranded sends resolved on startup: {r}")
    except Exception as e:  # noqa: BLE001
        tg.send(f"(stuck-send recovery hiccup: {e})")


def sweep_stuck_sends(older_than_minutes: int = 5) -> dict:
    """A card left in 'sending' is a hole, and it silently blocks every later card for that contact.

    Claiming the card sets 'sending' before any side effect, so a crash or a restart mid-send strands
    it there. The startup recovery only shouted about it and left the status alone, so card 437 sat in
    'sending' for two days: it never sent, it never retried, and the conveyor held the next email to
    that client behind it (3 Sep 2026).

    This RESOLVES the state instead of announcing it, and it does so on evidence: the mailbox's own
    Sent folder is the only thing that knows whether the email left. Found -> the card is done. Not
    found -> back to awaiting_approval so the owner can approve it again. It NEVER re-sends by itself;
    a duplicate to a client is worse than a delay."""
    from email.utils import parsedate_to_datetime
    out = {"sent": [], "returned": [], "unknown": []}
    rows = db.query("select * from tasks where status='sending' and "
                    "updated_at < now() - (%s || ' minutes')::interval", (str(int(older_than_minutes)),))
    for t in rows:
        req = t.get("request") or {}
        to = ((req.get("inquiry") or {}).get("email") or "").strip()
        rt = req.get("mailbox_rt") or ""
        subj = ((req.get("inquiry") or {}).get("subject") or "").strip()
        went = None
        if to and rt and db.setting_get(rt):
            try:    # did it actually leave? search the sending mailbox, since the card was claimed
                claimed_at = t.get("updated_at")
                msgs = gmail.list_recent(days=7, limit=10, rt_key=rt,
                                         q=f"in:sent to:{to} newer_than:7d",
                                         company=_inbox_client_company(
                                             (store.get_company(t.get("company_id")) or {}).get("slug") or ""))
                went = False
                for m in msgs:
                    try:
                        when = parsedate_to_datetime(m.get("date") or "")
                    except Exception:  # noqa: BLE001
                        continue
                    if claimed_at and when and when >= claimed_at - timedelta(minutes=2):
                        if not subj or subj.lower()[:40] in (m.get("subject") or "").lower():
                            went = True
                            break
            except Exception:  # noqa: BLE001 — an unreadable mailbox means we simply do not know
                went = None
        if went is True:
            # SILENT ON PURPOSE. The email went, the card is closed, nothing is owed and no decision is
            # his to make: telling him would be Cortex narrating its own housekeeping (4 Sep 2026). Only
            # the two cases that genuinely need a person reach the Inbox.
            store.update_task(t["id"], status="done")
            out["sent"].append(t["id"])
            print(f"[stuck-send] task {t['id']} was already in Sent, closed silently", flush=True)
        elif went is False:
            store.update_task(t["id"], status="awaiting_approval")
            out["returned"].append(t["id"])
            notifications.notify(
                f"Card #{t['id']} never sent, it is back in your Inbox",
                f"The send to {to} was interrupted and nothing reached the Sent folder. Nothing was "
                "re-sent automatically. Approve it again when you are ready.",
                priority="high", category="approval", company_id=t.get("company_id"),
                target_type="task", target_id=str(t["id"]), dedup_key=f"stucksend:{t['id']}")
        else:
            out["unknown"].append(t["id"])
            notifications.notify(
                f"Card #{t['id']} is stuck mid-send and I cannot tell if it went",
                f"Check the Sent folder for {to or 'the recipient'} yourself. It will NOT retry on its own.",
                priority="high", category="reminder", company_id=t.get("company_id"),
                target_type="task", target_id=str(t["id"]), dedup_key=f"stucksend:{t['id']}")
    return out


# ---------- every email card on its opportunity (owner, 5 Nov 2026) ----------
_LINKABLE = ("email_reply", "email_draft", "wa_reply")
_OPEN_CARD = ("new", "queued", "drafting", "awaiting_approval", "awaiting_correction")


def _card_deal_id(t: dict):
    return t.get("deal_id") or (t.get("request") or {}).get("deal_id")


def card_deal_options(t: dict) -> list[dict]:
    """The sender's ACTIVE opportunities for this card's company, newest first: one means the card belongs on it,
    several means he picks, none means he may create one. A fact from the CRM, never a guess."""
    if t.get("kind") not in _LINKABLE or _card_deal_id(t):
        return []
    em = (((t.get("request") or {}).get("inquiry") or {}).get("email") or "").strip()
    co = store.get_company(t.get("company_id")) or {}
    if "@" not in em or not co.get("slug"):
        return []
    return [{"id": d["id"], "title": d.get("title") or "", "stage": d.get("stage") or ""}
            for d in crm.active_deals_for_email(em, co["slug"])]


def link_card_to_deal(task_id: int, deal_id: int, actor: str = "owner") -> dict:
    """Put a card on an opportunity: the deal column and request.deal_id (the drafter and the send path read either),
    and one line on the deal's timeline. Linking never redrafts or sends anything."""
    t = store.get_task(task_id)
    d = db.one("select id, title, stage from crm_projects where id=%s", (int(deal_id),))
    if not t or not d:
        return {"ok": False, "error": "no such card or opportunity"}
    rq = dict(t.get("request") or {}); rq["deal_id"] = d["id"]
    store.update_task(task_id, request=rq)
    db.execute("update tasks set deal_id=%s where id=%s", (d["id"], task_id))
    try:
        pipeline.log_deal(d["id"], "note", f"Card #{task_id} linked to this opportunity ({actor}).",
                          ref=f"cardlink:{task_id}")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "deal": {"id": d["id"], "title": d.get("title") or "", "stage": d.get("stage") or ""}}


def create_deal_for_card(task_id: int, actor: str = "owner") -> dict:
    """'Create opportunity' on an unlinked email card: the same qualify path as the CRM screen, then linked."""
    t = store.get_task(task_id)
    if not t:
        return {"ok": False, "error": "no such card"}
    em = (((t.get("request") or {}).get("inquiry") or {}).get("email") or "").strip()
    co = store.get_company(t.get("company_id")) or {}
    if "@" not in em:
        return {"ok": False, "error": "this card has no email address to open an opportunity for"}
    d = crm.qualify_opportunity(em, co.get("slug") or "")
    if not d:
        return {"ok": False, "error": f"{em} is not in the CRM yet"}
    return link_card_to_deal(task_id, d["id"], actor)


_LINK_SWEEP = {"at": 0.0}


def autolink_open_cards(min_gap: float = 300) -> int:
    """Open email/WhatsApp cards on no opportunity whose sender has exactly ONE active one are put on it. Two or
    more stay for him to pick on the card; none stay as they are, saying so."""
    if time.time() - _LINK_SWEEP["at"] < min_gap:
        return 0
    _LINK_SWEEP["at"] = time.time()
    n = 0
    for r in db.query("select id from tasks where kind = any(%s) and status = any(%s) and deal_id is null "
                      "and coalesce(request->>'deal_id','') = '' order by id desc limit 200",
                      (list(_LINKABLE), list(_OPEN_CARD))):
        try:
            t = store.get_task(r["id"])
            opts = card_deal_options(t)
            if len(opts) == 1:
                link_card_to_deal(t["id"], opts[0]["id"], "Cortex: their only open opportunity")
                n += 1
        except Exception as _e:  # noqa: BLE001
            print(f"[autolink] card {r['id']}: {type(_e).__name__}: {_e}", flush=True)
    return n


def run(poll_idle: float = 1.0) -> None:
    tg.send("\U0001F9E0 Cortex engine online.")
    try:
        _recover_stranded_tasks()
    except Exception as e:  # noqa: BLE001
        tg.send(f"(startup recovery hiccup: {e})")
    last_poll = 0.0
    last_wa = 0.0
    # WATCHDOG: the loop is single-threaded, so ONE hung network call freezes everything - inbox
    # polling, reminders, sweeps. A calendar urlopen with no timeout stalled it for an hour on
    # 31 Aug 2026 and nothing said so. A heartbeat lets the API surface a stall instead.
    def _beat(where: str) -> None:
        try:
            db.setting_set("engine_heartbeat", {"at": datetime.now(timezone.utc).isoformat(),
                                                "where": where})
        except Exception:  # noqa: BLE001
            pass
    _beat("start")
    _start_drip_thread()   # the newsletter drip ticks on its own clock, never behind a slow model call
    try:
        from . import youtube
        youtube.recover()     # a film that was mid-upload when the engine stopped goes back on the queue
    except Exception as _ye:  # noqa: BLE001
        print(f"[youtube] recover: {_ye}", flush=True)
    try:
        from . import flow
        flow.start_thread()   # every event on a deal re-checks its open items (flow.py)
    except Exception as _fe:  # noqa: BLE001
        print(f"[flow] not started: {_fe}", flush=True)
    while True:
        _beat("tasks")
        try:
            process_new_tasks()
        except Exception as e:  # noqa: BLE001 — a single bad task / model timeout must NEVER kill the engine
            tg.send(f"(process hiccup: {e})")
        try:
            handle_updates()
        except Exception as e:  # noqa: BLE001
            tg.send(f"(updates hiccup: {e})")
        now = time.time()
        if now - last_wa >= 10:
            # WhatsApp alerts deliberately wait for a burst of messages to settle, so they ring once per
            # enquiry rather than once per line. That needs a tick far faster than the 60s poll below.
            last_wa = now
            try:
                whatsapp.flush_alerts()
            except Exception:  # noqa: BLE001 - an unsent alert is waiting in the Inbox either way
                pass
        if now - last_poll >= 60:        # check Gmail for new enquiries + run any due scheduled tasks
            last_poll = now
            _beat("poll_inquiries")
            try:
                poll_inquiries()
            except Exception as e:  # noqa: BLE001
                tg.send(f"(enquiry poll hiccup: {e})")
            _beat("poll_all_inboxes")
            try:
                poll_all_inboxes()  # classify + CRM-route EVERY connected inbox (data-driven registry)
            except Exception as e:  # noqa: BLE001
                tg.send(f"(inbox classify hiccup: {e})")
            try:
                poll_company_forms()  # per-company contact-form intake -> triage -> CRM + drafted reply
            except Exception as e:  # noqa: BLE001
                tg.send(f"(form intake hiccup: {e})")
            try:
                poll_waitlists()  # website waitlist signups -> CRM waitlist subscribers (opt-in, no reply)
            except Exception as e:  # noqa: BLE001
                tg.send(f"(waitlist intake hiccup: {e})")
            try:
                reminders.fire_due()    # fire due reminders -> nudge notification or spawn an action task
            except Exception as e:  # noqa: BLE001
                tg.send(f"(reminder fire hiccup: {e})")
            try:
                from . import youtube
                youtube.kick()          # films sent through the Claude connector: to YouTube on their own thread
            except Exception as _ye:  # noqa: BLE001
                print(f"[youtube] kick: {_ye}", flush=True)
            try:
                documents.sync_all()    # hourly: pick up files hand-dropped into any CORTEX/Documents folder
            except Exception:  # noqa: BLE001 — background sync; never noisy
                pass
            try:
                # PRIMARY (every 10 min): Gemini emails the notes to every participant, and that mail
                # cannot be deleted out from under us the way a calendar event can. Costs nothing to run
                # often - the only paid step is distilling a NEW write-up, once per meeting.
                meetnotes.sweep_email()
            except Exception:  # noqa: BLE001
                pass
            try:
                meetnotes.sweep()       # SECONDARY (hourly): notes attached to the calendar event
            except Exception:  # noqa: BLE001
                pass
            try:
                # a card stranded in 'sending' blocks every later card for that contact - resolve it
                # from the Sent folder rather than leaving it there (card 437 sat stuck for two days)
                sweep_stuck_sends()
            except Exception:  # noqa: BLE001
                pass
            try:
                store.promote_queued()  # conveyor: a dealt-with step releases the next queued card
            except Exception:  # noqa: BLE001
                pass
            try:
                pipeline.sweep_sent()   # sent folders: manual sends -> deal timelines, untracked flagged
            except Exception:  # noqa: BLE001
                pass
            try:
                from . import nurture
                nurture.sweep()         # account-level keep-warm touches (silent while live work exists)
            except Exception:  # noqa: BLE001
                pass
            try:
                from . import nextsteps
                nextsteps.tick()        # an item of OURS falling due: the drafted email, or one "To do" notice
            except Exception as _nte:  # noqa: BLE001
                print(f"[nextsteps] tick: {type(_nte).__name__}: {_nte}", flush=True)
            try:
                from . import instantly
                instantly.tick()        # cold-email replies in our Instantly mailboxes; the Super Search credit watch
            except Exception as _ie:  # noqa: BLE001
                print(f"[instantly] tick: {type(_ie).__name__}: {_ie}", flush=True)
            try:
                autolink_open_cards()   # an open email card whose sender has one live opportunity goes on it
            except Exception:  # noqa: BLE001
                pass
            try:
                from . import invariants
                invariants.maybe_run()  # nightly: things that must never be true, safe repairs applied
            except Exception:  # noqa: BLE001
                pass
            try:
                from . import helpdocs
                helpdocs.maybe_sync()   # each company's published help pages, re-read weekly
            except Exception:  # noqa: BLE001
                pass
            try:
                from . import meetingprep
                meetingprep.sweep()     # T-24h: research + write the brief for tomorrow's meetings
            except Exception:  # noqa: BLE001 — self-throttled; a bad meeting never stops the loop
                pass
            try:
                run_opportunity_followups()   # advance AUTO opportunities' chase cadence -> drafted follow-up cards
            except Exception as e:  # noqa: BLE001
                tg.send(f"(opportunity follow-up hiccup: {e})")
            try:
                poll_all_sales_replies()   # every company's sales mailbox: lead replies -> draft the next message
            except Exception as e:  # noqa: BLE001
                tg.send(f"(sales reply poll hiccup: {e})")
            try:
                run_lead_followups()   # chase funnel leads who went silent BEFORE qualifying -> drafted nudge
            except Exception as e:  # noqa: BLE001
                tg.send(f"(lead follow-up hiccup: {e})")
            try:
                promote_due_tasks()   # the one unified clock — recurring templates + one-off scheduled tasks
            except Exception as e:  # noqa: BLE001
                tg.send(f"(promote hiccup: {e})")
            try:
                contentqueue.check_refills()   # rolling-N: nudge to ideate more when any content queue runs low
            except Exception as e:  # noqa: BLE001
                tg.send(f"(queue refill hiccup: {e})")
        time.sleep(poll_idle)
