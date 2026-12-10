"""Sales-loop integrity — the closed loop between communications and the pipeline.

Every sales email (sent by Cortex OR sent manually by the team) is anchored to its deal, logged on
that deal's timeline, mined for the promises it makes (commitments -> reminders) and the deadlines
the client states (deadlines -> reminders). Drafting reads the same timeline back, so every card is
proposed with the full flow of the opportunity behind it. Policy (cadence, tone, what to promise)
lives in skills; this module is plumbing only — and every must-be-real value (dates, ids) is
computed and stamped by code, never invented by a model.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from psycopg.types.json import Json

from . import crm, db, gmail, notifications, provider, reminders, store


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log_deal(deal_id: int, event: str, text: str, ref: str = "", extra: dict | None = None) -> None:
    """Append one event to the deal's timeline. The timeline is the deal's memory: drafting,
    follow-ups and the cockpit all read it.

    `ref` is the SOURCE identity of the event (a Gmail message id). One email lands in several of our
    connected mailboxes, and each poll logged it again: ChainX's reply appears THREE times, seconds
    apart, and the drafter reads that as three messages (4 Sep 2026). A ref that is already on the
    timeline is not appended twice."""
    if not deal_id:
        return
    if ref and db.one("select 1 from crm_projects where id=%s and history @> %s::jsonb",
                      (int(deal_id), Json([{"ref": ref}]))):
        return
    ev = {"ts": _now_iso(), "event": event, "text": (text or "")[:1200], **(extra or {})}
    if ref:
        ev["ref"] = ref
    db.execute("update crm_projects set history = history || %s::jsonb, updated_at=now() where id=%s",
               (Json([ev]), int(deal_id)))
    if not str(text or "").startswith(("Inbox tidy", "No ")):   # its own bookkeeping never re-triggers it
        from . import flow
        flow.mark(deal_id, f"{event}")


def deal_context(deal_id: int, limit: int = 12) -> str:
    """The deal's recent timeline as a brief block, so a draft is written with the whole flow in
    view (what we promised, what they asked, where the deal stands)."""
    d = db.one("select title, stage, value, currency, note, history from crm_projects where id=%s",
               (int(deal_id),))
    if not d:
        return ""
    # a VOIDED entry stays on the record (nothing is deleted from a deal) but is never read back into
    # a draft: it is there because it was filed against the wrong client and corrected.
    hist = [h for h in (d.get("history") or []) if not h.get("voided")]
    lines = [f"- {h.get('ts', '')[:16]} [{h.get('event', '')}] {h.get('text', '')}" for h in hist[-limit:]]
    out = (f"DEAL TIMELINE for '{d['title']}' (stage {d['stage']}"
           + (f", value {d['currency']} {d['value']}" if d.get("value") else "") + "):\n")
    try:     # the opportunity's next-steps list: what is owed, and by whom (nextsteps.py)
        from . import nextsteps
        _ns = nextsteps.describe(int(deal_id))
        if _ns:
            out += "NEXT STEPS (the owner-kept list; OURS = we owe it, THEIRS = we are waiting on them):\n" + _ns + "\n"
    except Exception:  # noqa: BLE001
        pass
    if d.get("note"):
        out += f"Note: {d['note']}\n"
    ctx = [h for h in hist if h.get("event") == "context"]
    if ctx:   # the owner's own notes on this opportunity: every one, however old (they are facts, not events)
        out += "CONTEXT ON THIS OPPORTUNITY (the owner's notes; treat as fact in every email):\n" + "\n".join(
            f"- {h.get('ts', '')[:10]} {h.get('text', '')}" for h in ctx[-20:]) + "\n"
    out += "\n".join(lines) if lines else "- (no events logged yet)"
    try:   # the client's documents filed on the deal (brief, RFP, clarifications): read with read_document
        from . import documents as _docs
        rows = _docs.for_deal(int(deal_id))
        if rows:
            out += "\nDOCUMENTS ON THIS DEAL (read_document <id> for the full text):\n" + "\n".join(
                f"- #{r['id']} {r['filename']} [{r['kind']}, {r['created_at']:%d %b %Y}"
                + (f", {r['chars']:,} chars of text" if r.get("chars") else ", no readable text") + "]"
                for r in rows)
    except Exception:  # noqa: BLE001
        pass
    return out


# ---------- commitments (what WE promised in an outbound email) ----------

_DUE_DAYS = {"today": 1, "tomorrow": 1, "week": 5, "none": 3}


_CONDITIONAL = re.compile(
    r"\b(?:on|upon|following|after)\s+(?:receipt|receiving|confirmation|approval|sign(?:ature|ing)|payment)\b|"
    r"\bonce\s+(?:we|you|they|the|it|your|their)\b|\bas soon as\s+(?:we|you|they|the|your|their)\b|"
    r"\bwhen(?:ever)?\s+(?:you|they|the client|your team)\b|\bsubject to\b|\bif (?:you|they|the client)\b|"
    r"\b(?:the )?moment\s+(?:the|you|they|we)\b", re.I)


# AN OFFER IS NOT A COMMITMENT, AND CODE DECIDES WHICH (14 Oct 2026). The extractor's prompt already said so, with
# examples, and still filed "We would be glad to quote that route separately alongside this one" (MENA Water, deal
# 155) as "Commitment owed: provide separate quotation". From that one misreading Cortex set a reminder, raised a
# quotation-prep card (1221) and wrote "As committed, we are finalising the separate quotation" into the next reply
# (1220). The model now only QUOTES the sentence; code checks the quote is really in the email and decides offer or
# promise from its wording. An offer is kept on the deal as context, owes nothing and sets no reminder.
_OFFER = re.compile(
    r"\b(?:would|'d)\s+be\s+(?:glad|happy|pleased|delighted)\b|\b(?:happy|glad|pleased|delighted)\s+to\b|"
    r"\bif\s+(?:you|they|the client|your team)(?:'d|\s+would)?\s+(?:like|prefer|want|wish|need)\b|\bshould\s+you\b|"
    r"\b(?:remains?|is|as)\s+an?\s+(?:option|alternative)\b|\bon\s+request\b|\bwe\s+(?:could|may|might)\b|"
    r"\blet\s+us\s+know\s+if\b|\bif\s+(?:it\s+)?(?:helps|useful|helpful)\b|\bavailable\s+to\b|\bwhenever\s+you\b|"
    r"\b(?:do\s+)?let\s+me\s+know\s+if\b|\bfeel\s+free\b|\bcan\s+(?:also\s+)?(?:arrange|provide|prepare|quote)\s+.*\bif\b",
    re.I)


def _is_offer(sentence: str) -> bool:
    """True when the sentence offers something they may take up, rather than promising it."""
    return bool(_OFFER.search(sentence or ""))


def _in_email(quote: str, email: str) -> bool:
    """The extractor's quote must be in the email (whitespace and case aside): an invented promise is dropped."""
    norm = lambda s: re.sub(r"\s+", " ", (s or "").lower()).strip(" .,'\"")
    q = norm(quote)
    return len(q) >= 12 and q in norm(email)


def _commitment_due(hint: str) -> datetime:
    """Code computes the reminder date from the extractor's hint. An explicit ISO date is used as
    stated; vague hints map to fixed windows; no hint means a 3-day check-in."""
    h = (hint or "none").strip().lower()
    m = re.match(r"^days:(\d{1,2})$", h)
    if m:
        return datetime.now(timezone.utc) + timedelta(days=min(int(m.group(1)), 30))
    try:
        d = datetime.fromisoformat(h)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        if d > datetime.now(timezone.utc):
            return d
    except ValueError:
        pass
    return datetime.now(timezone.utc) + timedelta(days=_DUE_DAYS.get(h, 3))


def extract_commitments(draft: str, stage: str = "") -> list[dict]:
    """Promises this email makes to the recipient (things WE now owe). Extraction only - the model
    quotes the email; it never invents obligations or dates.

    STAGE MATTERS (owner, 31 Aug 2026): on an UNCLOSED opportunity, the deliverables described in a
    quotation or proposal are NOT owed - they are scope we would perform if they buy, and nobody starts
    them before the deal closes. Tracking '40 images' as a to-do the day after a proposal goes out is
    noise on exactly the deal that should be quiet. Only PROCESS commitments count until Booked; the
    scope becomes real work at Booked, where the project plan card owns it."""
    if not (draft or "").strip():
        return []
    unclosed = (stage or "") in ("Opportunity", "Quote", "")
    scope_rule = (
        "This email is on an UNCLOSED opportunity. Deliverables, line items or scope described in an "
        "attached/quoted proposal or quotation are NOT commitments - they are what we would do IF they "
        "buy (e.g. 'X images', 'the shoot', 'N videos', 'edit and delivery'). NEVER extract those. "
        "Extract ONLY what we said we would do NEXT to move the sale along: send a revised quotation, "
        "call on a stated day, share samples or documents, arrange a meeting. If the email only presents "
        "a proposal and asks for their decision, return an EMPTY list. "
    ) if unclosed else (
        "This deal is WON and in delivery, so production deliverables we commit to ARE real commitments. "
    )
    try:
        out = provider.think_json(
            scope_rule +
            "Extract the concrete promises/commitments THIS email makes to its recipient - deliverables or "
            "actions the sender now owes (e.g. 'revised quotation coming', 'will send samples', 'will call "
            "Tuesday'). Politeness ('happy to help', 'any questions, ask') is NOT a commitment. AN OFFER IS "
            "NOT A COMMITMENT: 'we could set up a call', 'happy to walk you through it', 'would Wednesday "
            "work?', 'let us know a convenient time', 'we remain available for a call' leave the next move "
            "with THEM, so never extract them. A call or meeting counts only when the email says we WILL do "
            "it or confirms one both sides agreed. Return "
            '{"commitments":[{"text":"<short restatement>","quote":"<the EXACT sentence from the email that makes '
            'it, copied character for character>","due_hint":"<ISO date/datetime ONLY if the email '
            "states one; else one of: today | tomorrow | week | days:N | none>\"}]}. Empty list when there "
            "are none. Never invent dates.",
            draft[:3000], model=provider.MODEL_ROUTER, purpose="commitment-extract")
        out_list = []
        for c in (out or {}).get("commitments", [])[:5]:
            if not (c.get("text") or "").strip() or not _in_email(c.get("quote") or "", draft):
                continue                       # no sentence in the email makes it: not a commitment
            c["offer"] = _is_offer(c["quote"])  # code, not the model, decides offer or promise
            out_list.append(c)
        return out_list
    except Exception:  # noqa: BLE001 — extraction is best-effort; the send already happened
        return []


# WHAT WE SAID, ON THE OPPORTUNITY (owner, 21 Oct 2026: "do I get to see when we send an email ... and just a summary of
# the email that we've sent them?"). The timeline line carried who, when, the subject and the files, never what the
# email said. Every email out (Cortex-approved or sent by hand) is kept in `deal_emails` with its body; one Haiku line
# summarises it, off the send path; the timeline entry carries `email_id` so the opportunity page shows the summary
# and opens the full email.
def _ensure_emails() -> None:
    db.execute("create table if not exists deal_emails (id bigserial primary key, deal_id bigint not null, "
               "ts timestamptz not null default now(), direction text not null default 'out', ref text, subject text, "
               "sender text, recipient text, body text, summary text)")
    db.execute("create index if not exists deal_emails_deal on deal_emails(deal_id)")


def keep_email(deal_id: int, subject: str, sender: str, recipient: str, body: str, ref: str = "",
               direction: str = "out", at=None) -> int | None:
    """Store an email on the opportunity (once per ref) and summarise it on a thread. Returns its id."""
    try:
        _ensure_emails()
        if ref:
            ex = db.one("select id from deal_emails where deal_id=%s and ref=%s", (int(deal_id), ref))
            if ex:
                return ex["id"]
        r = db.one("insert into deal_emails (deal_id, ts, direction, ref, subject, sender, recipient, body) "
                   "values (%s, coalesce(%s, now()), %s, %s, %s, %s, %s, %s) returning id",
                   (int(deal_id), at, direction, ref or None, (subject or "")[:300], (sender or "")[:200],
                    (recipient or "")[:300], (body or "")[:20000]))
        eid = r["id"]
        import threading
        threading.Thread(target=summarise_email, args=(eid,), daemon=True).start()
        return eid
    except Exception as e:  # noqa: BLE001 - keeping a copy never stands in the way of the send's bookkeeping
        print(f"[deal-email] keep: {type(e).__name__}: {e}", flush=True)
        return None


def summarise_email(eid: int) -> str:
    row = db.one("select * from deal_emails where id=%s", (int(eid),)) or {}
    if not (row.get("body") or "").strip() or row.get("summary"):
        return row.get("summary") or ""
    try:
        s = (provider.think(
            "Summarise an email WE sent to a client in ONE plain line under 22 words: what it gave them, asked them or "
            "offered them. No greeting, no sign-off, no names of our own team, no quotation marks. Only what the email "
            "says.", f"Subject: {row.get('subject') or ''}\n\n{(row.get('body') or '')[:6000]}",
            model=provider.MODEL_ROUTER, max_tokens=120, purpose="email-summary") or "").strip().strip('"')
    except Exception as e:  # noqa: BLE001
        print(f"[deal-email] summary {eid}: {type(e).__name__}: {e}", flush=True)
        return ""
    s = re.sub(r"\s+", " ", s)[:240]
    if s:
        db.execute("update deal_emails set summary=%s where id=%s", (s, int(eid)))
    return s


def record_send(task: dict, env: dict, company: dict, *, manual: bool = False,
                deal_id: int | None = None, draft: str | None = None, ref: str = "") -> None:
    """An outbound sales email went out (Cortex-approved, or detected in a sent folder). Log it on
    the deal timeline and turn its promises into tracked commitments with reminders."""
    req = (task or {}).get("request") or {}
    did = deal_id or req.get("deal_id") or (task or {}).get("deal_id")
    body = draft if draft is not None else ((task or {}).get("draft") or "")
    to = (env.get("to") or "").strip()
    subj = (env.get("subject") or "").strip()
    frm = (env.get("from") or "").strip()
    if not did and to:
        # AN UNLINKED CARD STILL BELONGS TO ITS DEAL (owner, 12 Sep 2026). Talk drafted the Massar and Sheraa
        # quotation emails without a deal, so this returned at once, AND the sent sweep skips Cortex's own
        # sends: both quotations fell through both nets and neither deal heard about them. Resolve it the
        # way the sweep does, from the recipient, when exactly one active deal is theirs.
        try:
            _ds = crm.active_deals_for_email(to, (company or {}).get("slug"))
            if len(_ds) == 1:
                did = _ds[0]["id"]
            elif len(_ds) > 1:   # several open deals: the thread it was sent on decides (card 909, Sheraa, 24 Sep)
                from . import engine as _eng
                _th = req.get("thread") or {}
                _d = _eng._deal_for_thread({"thread_id": _th.get("id") or "", "subject": subj,
                                            "references": f"{_th.get('references') or ''} {_th.get('msg_id') or ''}"},
                                           _ds)
                did = _d["id"] if _d else None
            if did:
                if (task or {}).get("id"):
                    db.execute("update tasks set deal_id=%s where id=%s and deal_id is null", (did, task["id"]))
        except Exception:  # noqa: BLE001
            pass
    if not did:
        return
    who = "manually sent" if manual else "sent (Cortex-approved)"
    # One sent email is visible in every mailbox that was cc'd, so the sent sweep meets it more than
    # once: the Message-Id makes the timeline entry idempotent (this call passed no ref at all before).
    # WHAT IT CARRIED IS PART OF THE RECORD (18 Oct 2026, Merck #166): the summit quotation went out on an old thread's
    # subject, the entry showed only that subject, and the next-steps review re-added "send the quotation".
    _carried = [str((a or {}).get("filename") or "") for a in (req.get("attach_docs") or [])]         + [str(x) for x in (req.get("attachment_names") or [])] + [str(x) for x in (env.get("attachment_names") or [])]
    _carried = [x for x in dict.fromkeys(_carried) if x]
    _eid = keep_email(int(did), subj, frm, to, body, ref=ref or (f"task:{task['id']}" if (task or {}).get("id") else ""))
    log_deal(did, "email_out_manual" if manual else "email_out",
             f"{who} from {frm or 'company mailbox'} to {to}: {subj or '(no subject)'}"
             + (f" [attached: {'; '.join(_carried)[:400]}]" if _carried else ""), ref=ref,
             extra={"email_id": _eid} if _eid else None)
    try:   # WHO'S WHO (cast.py): one of us writing BY HAND leads for us now; any email out may add or hand over people
        from . import cast
        _frm = (re.findall(r"[\w.+-]+@[\w.-]+", frm) or [""])[0].lower()
        if manual and _frm:
            cast.we_spoke(int(did), _frm, f"email by hand: {subj[:60]}")
        cast.read_async(int(did), f"From: {frm}\nTo: {to}\nCc: {env.get('cc') or ''}\nSubject: {subj}\n\n{body[:6000]}",
                        kind="email", source=f"our email: {subj[:60]}", ours=manual)
    except Exception as _ce:  # noqa: BLE001
        print(f"[cast] send {did}: {type(_ce).__name__}: {_ce}", flush=True)
    try:   # FIRST settle what this email completes (obligations.py, audit 2d), THEN track the new promises it makes
        from . import obligations
        _names = [str((a or {}).get("filename") or "") for a in (req.get("attach_docs") or [])] \
            + [str(x) for x in (env.get("attachment_names") or [])]
        obligations.on_sent(int(did), body, to, subj, _names)
        obligations.on_reply_sent(int(did))
    except Exception as _oe:  # noqa: BLE001
        print(f"[obligations] {type(_oe).__name__}: {_oe}", flush=True)
    try:   # a QUOTATION going out: logged with its amount, and the deal's value becomes that quotation
        record_quotation_sent(int(did), task, env, company)
    except Exception:  # noqa: BLE001
        pass
    try:   # a quotation/proposal going out advances Opportunity -> Quote
        maybe_advance_on_send(int(did), task, env)
    except Exception:  # noqa: BLE001
        pass
    # THE NEXT-STEPS LIST READS IT (nextsteps.py, 18 Oct 2026): what this email delivers is closed with its quote,
    # what it promises is added, offers and promises that wait on the client are never owed by us. The owed-reminder
    # extraction below is retired: every email that restated a promise minted another reminder (Heaven: four copies).
    try:
        from . import nextsteps
        _att = [str((a or {}).get("filename") or "") for a in (req.get("attach_docs") or [])] \
            + [str(x) for x in (env.get("attachment_names") or [])]
        nextsteps.observe_async(int(did), "email_out",
                                f"To: {to}\nSubject: {subj}\n" + (f"Attached: {', '.join(a for a in _att if a)}\n" if any(_att) else "")
                                + f"\n{body[:8000]}", company_id=(company or {}).get("id"))
    except Exception as _ne:  # noqa: BLE001
        print(f"[nextsteps] send {did}: {type(_ne).__name__}: {_ne}", flush=True)
    dues = []
    for c in []:      # retired 18 Oct 2026: the next-steps list owns what we owe (see above)
        if c.get("offer"):
            log_deal(did, "context", f"Offered, not promised (nothing owed, no reminder): \"{c.get('quote')}\"")
            continue
        if _CONDITIONAL.search(c.get("text") or ""):
            # A PROMISE THAT WAITS ON THEM HAS NO DATE (1 Oct 2026): "begin production on receipt of the signed
            # quotation and deposit" became a reminder due the next day and spawned an email (card 1004) to keep a
            # promise that only falls due when THEY sign and pay. It is recorded as context, never as a reminder.
            log_deal(did, "context", f"Conditional on the client (no reminder): {c['text']}")
            continue
        due = _commitment_due(c.get("due_hint"))
        dues.append(due)
        # THE SAME PROMISE MADE AGAIN IS ONE PROMISE (17 Sep 2026): Antoni's "schedule a call" was logged on
        # 14 Sep and again by the chase on the 17th. A new commitment whose words overlap an open one on the
        # deal extends that reminder to the new date instead of opening a twin.
        twin = None
        if twin:
            db.execute("update reminders set due_at=%s, snooze_until=null where id=%s", (due, twin["id"]))
            log_deal(did, "commitment", f"OWED to {to} (repeated, still open): {c['text']} (check-in {due.date().isoformat()})")
            continue
        log_deal(did, "commitment", f"OWED to {to}: {c['text']} (check-in {due.date().isoformat()})")
        try:
            reminders.create(f"Commitment owed to {to}: {c['text']} (deal {did})", due,
                             company_id=(company or {}).get("id"), target_type="deal", target_id=did,
                             created_by="cortex-pipeline")
        except Exception:  # noqa: BLE001
            pass
    try:   # this email restarts the chase clock, and no chase lands before the promises it made are due
        crm.touch_followups(int(did), not_before=(max(dues) + timedelta(days=1)) if dues else None)
    except Exception:  # noqa: BLE001
        pass
    try:   # FIRST DELIVERY (owner, 10 Dec 2026): our own words carry a WeTransfer link -> the final-payment clock
        _ours = gmail.new_part(body or "")
        if crm._FIRST_DELIVERY_LINK.search(_ours):
            if crm.arm_final_payment(int(did), f"{who} from {frm or 'company mailbox'} to {to} with a WeTransfer "
                                               f"link ({subj or 'no subject'})"):
                print(f"[final-payment] deal {did} armed on first delivery", flush=True)
    except Exception as _fe:  # noqa: BLE001
        print(f"[final-payment] {did}: {type(_fe).__name__}: {_fe}", flush=True)


_STOP = {"the", "a", "an", "to", "and", "of", "for", "with", "on", "in", "our", "their", "we", "will", "you", "your", "them"}


def _same_commitment(title: str, text: str) -> bool:
    """Two commitment wordings mean the same promise when most of their meaningful words overlap."""
    def words(s):
        s = re.sub(r"^Commitment owed to \S+:\s*", "", s or "").split(" (deal ")[0]
        return {w for w in re.findall(r"[a-z]{3,}", s.lower()) if w not in _STOP}
    a, b = words(title), words(text)
    if not a or not b:
        return False
    return len(a & b) / min(len(a), len(b)) >= 0.6


# ---------- client deadlines (what THEY stated in an inbound email) ----------

def extract_deadlines(body: str) -> list[dict]:
    """Deadlines the CLIENT explicitly states ('respond by 1 Sep 3pm', 'need it before Friday's
    board meeting'). Explicit statements only — never inferred urgency."""
    if not (body or "").strip():
        return []
    today = datetime.now(timezone.utc).strftime("%A %Y-%m-%d")
    try:
        out = provider.think_json(
            f"Today is {today}. Extract deadlines this email EXPLICITLY states (a date, day or time by which "
            "the sender needs something). Return "
            '{"deadlines":[{"what":"<what is due>","when_iso":"YYYY-MM-DD or YYYY-MM-DDTHH:MM"}]}. '
            "Resolve weekday names to the next such date. Empty list when no deadline is stated. Never "
            "infer or invent a deadline.",
            body[:3000], model=provider.MODEL_ROUTER, purpose="deadline-extract")
        return [d for d in (out or {}).get("deadlines", []) if d.get("when_iso")][:3]
    except Exception:  # noqa: BLE001
        return []


def record_inbound(e: dict, deal: dict | None, company: dict) -> None:
    """An inbound email on an active deal: log it on the timeline and catch any stated deadline as
    a reminder (fires a day ahead, or same-day when the deadline is nearer than that)."""
    if not deal:
        return
    did = deal.get("id") if isinstance(deal, dict) else int(deal)
    sender = (e.get("email") or "").strip()
    subj = (e.get("subject") or "").strip()
    snippet = re.sub(r"\s+", " ", (e.get("body") or e.get("snippet") or ""))[:220]
    gid = gmail.mail_ref(e)          # the sender's Message-Id, identical in every mailbox it reached
    before = db.one("select jsonb_array_length(history) n from crm_projects where id=%s", (did,)) or {}
    log_deal(did, "email_in", f"from {sender}: {subj or '(no subject)'} - {snippet}", ref=gid)
    after = db.one("select jsonb_array_length(history) n from crm_projects where id=%s", (did,)) or {}
    if gid and (after.get("n") == before.get("n")):
        return          # already logged from another mailbox: its deadlines were captured then too
    try:   # THE NEXT-STEPS LIST READS THEIR NEW WORDS (nextsteps.py, 18 Oct 2026); deadline reminders are retired
        from . import nextsteps, policy
        # COPIED MAIL IS SOMEONE ELSE'S CONVERSATION (2 Nov 2026, D-Marin #188): the re-plan is told who it is addressed to
        _copied = policy.copied_only(e)
        nextsteps.observe_async(int(did), "email_in",
                                (f"{nextsteps.COPIED_MARK} it is addressed to {_copied}.\n" if _copied else "")
                                + f"From: {sender}\nTo: {e.get('to') or ''}\nCc: {e.get('cc') or ''}\nSubject: {subj}\n\n"
                                + gmail.new_part(e.get("body") or "")[:8000], company_id=(company or {}).get("id"))
    except Exception as _ne:  # noqa: BLE001
        print(f"[nextsteps] inbound {did}: {type(_ne).__name__}: {_ne}", flush=True)
    for d in []:      # retired 18 Oct 2026 (the DSO case: our own words quoted back became "their deadline" for us)
        try:
            when = datetime.fromisoformat(d["when_iso"])
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        if when <= now:
            continue
        remind_at = max(when - timedelta(days=1), now + timedelta(minutes=30))
        log_deal(did, "deadline", f"CLIENT DEADLINE {d['when_iso']}: {d['what']} (from {sender})")
        try:
            reminders.create(f"Client deadline {d['when_iso']}: {d['what']} ({sender}, deal {did})",
                             remind_at, company_id=(company or {}).get("id"), target_type="deal",
                             target_id=did, priority="high", created_by="cortex-pipeline")
        except Exception:  # noqa: BLE001
            pass
    try:   # does this email need a deliverable PREPARED (quote revision, proposal...), not just a reply?
        suggest_next_step(e, deal, company)
    except Exception:  # noqa: BLE001
        pass


# ---------- sent-folder sweep (manual sends must not escape the loop) ----------

def _own_domains() -> set[str]:
    """Our own and internal domains: the one definition in identity.internal_index (audit step 2e tidy-up)."""
    from . import identity
    return identity.internal_index()["domains"]


def _sweep_mailbox(co: dict, mailbox: str, rt_key: str, client: str | None, own: set[str]) -> int:
    """One mailbox's sent folder: log manual sends against their deals; surface sales mail that has
    no deal. Cortex's own sends are recognised by their gmail id and skipped."""
    seen_key = f"sent_seen:{rt_key}"
    seen = set(db.setting_get(seen_key) or [])
    try:
        msgs = gmail.list_recent(days=2, limit=25, rt_key=rt_key, company=client,
                                 q="in:sent newer_than:2d", skip=seen)
    except Exception:  # noqa: BLE001 — one dead mailbox must not kill the sweep
        return 0
    handled = 0
    for m in msgs:
        gid = m.get("gmail_id")
        seen.add(gid)
        if db.one("select 1 from decisions where snapshot->>'gmail_id'=%s limit 1", (gid,)):
            continue                                 # Cortex sent this one itself — already recorded
        to_hdr = (m.get("to") or "")
        m_to = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", to_hdr)
        to = (m_to.group(0) if m_to else "").lower()
        if not to or to.split("@")[-1] in own:
            continue                                 # internal mail is not deal correspondence
        # CORTEX'S OWN SEND SEEN FROM ANOTHER MAILBOX (7 Oct 2026): card 1060 went out from rashad@skyvision.film and
        # its copy in Rashad's personal Gmail (connected 3 Oct) has a different gmail id there, so it was reported as a
        # "manual" email. A Cortex send to the same person with the same subject in the last 2 hours is that send.
        _subj = re.sub(r"^(?:(?:re|fwd?|aw)\s*:\s*)+", "", (m.get("subject") or ""), flags=re.I).strip().lower()
        if db.one("select 1 from decisions where action='send' and lower(snapshot->>'to') like %s and "
                  "created_at > now() - interval '2 hours' and regexp_replace(lower(coalesce(snapshot->>'subject','')), "
                  "'^((re|fwd?|aw) *: *)+', '') = %s limit 1", (f"%{to}%", _subj)):
            continue
        slug = co.get("slug")
        deals = crm.active_deals_for_email(to, slug)
        if len(deals) > 1:   # several open deals: the matcher decides, else the owner is asked (never the first one)
            from . import engine as _eng, events as _ev
            deal = _eng._deal_for_thread({"thread_id": m.get("thread_id") or "", "subject": m.get("subject") or "",
                                          "body": m.get("body") or "", "references": m.get("references") or "",
                                          "in_reply_to": m.get("in_reply_to") or ""}, deals)
            if not deal:
                _ev.ask_which_deal(co, {"to": to, "subject": m.get("subject") or "", "body": m.get("body") or "",
                                        "thread_id": m.get("thread_id") or "", "msg_id": m.get("msg_id") or "",
                                        "mail_ref": gmail.mail_ref(m), "references": m.get("references") or ""},
                                   deals, "out")
                continue
        else:
            deal = deals[0] if deals else crm.open_deal_for_domain(to, slug)
        dco = co                                     # the company that owns the deal (may differ from the mailbox's)
        if not deal:
            # A MAILBOX THAT SPANS COMPANIES (the owner's personal Gmail) finds the deal under whichever company owns
            # it: Dawn Christine's deal is Sky Vision, and the personal sweep only looked under "Personal".
            for _c in db.query("select id, slug from companies where slug <> %s order by id", (slug or "",)):
                _ds = crm.active_deals_for_email(to, _c["slug"])
                if _ds:
                    deal, dco = _ds[0], (store.get_company(_c["id"]) or co)
                    break
        env = {"to": to, "subject": m.get("subject") or "", "from": mailbox}
        if deal:
            # the attachment names travel too, so a quotation sent BY HAND is recognised and valued as well
            record_send({"request": {"attachment_names": [a.get("filename") for a in m.get("attachments") or []
                                                          if a.get("filename")]}},
                        env, dco, manual=True, deal_id=deal["id"], draft=m.get("body") or "",
                        ref=gmail.mail_ref(m))
            try:
                crm.resume_followups(int(deal["id"]))   # a human replied — cadence re-arms at its gap
            except Exception:  # noqa: BLE001
                pass
            handled += 1
        else:
            q = db.setting_get(f"qual:email:{to}")
            known = db.one("select 1 from crm_master where lower(email)=lower(%s) "
                           "and coalesce(lead_status,'') <> '' limit 1", (to,))
            if q or known:
                notifications.notify(
                    "Untracked sales email",
                    f"{mailbox} manually emailed {to} ('{(m.get('subject') or '')[:80]}') but this contact "
                    "has NO open opportunity. If this is a live sales conversation, create the opportunity "
                    "so the flow is tracked.", category="crm", company_id=co.get("id"),
                    dedup_key=f"untracked-sales:{to}")
                handled += 1
    db.setting_set(seen_key, sorted(seen)[-500:])
    return handled


def sweep_sent(min_gap_minutes: int = 30) -> int:
    """All companies' sending mailboxes: pick up mail the team sent by hand so the pipeline never
    loses a thread. Self-rate-limited; called from the engine loop."""
    last = db.setting_get("sent_sweep_at")
    now = datetime.now(timezone.utc)
    if last:
        try:
            if now - datetime.fromisoformat(last) < timedelta(minutes=min_gap_minutes):
                return 0
        except ValueError:
            pass
    db.setting_set("sent_sweep_at", now.isoformat())
    own = _own_domains()
    handled = 0
    for r in db.query("select key, value from settings where key like %s", ("gmail_account:%",)):
        parts = r["key"].split(":")                      # gmail_account:<slug>[:<who>]
        slug = parts[1]
        rt_key = "gmail_refresh_token:" + ":".join(parts[1:])
        if not db.setting_get(rt_key):
            continue
        co = store.get_company_by_slug(slug)
        if not co:
            continue
        mailbox = (r["value"] if isinstance(r["value"], str) else str(r["value"] or "")).strip('" ')
        try:
            handled += _sweep_mailbox(co, mailbox, rt_key, slug, own)
        except Exception:  # noqa: BLE001
            continue
    return handled


# ---------- stage engine (deterministic transitions; the model never moves a stage) ----------

_QNUM = re.compile(r"\b([A-Z]{2,5}-\d{4}-\d{3,5})\b(?:[^\n]{0,12}?\bv(\d+)\b)?")


def record_quotation_sent(deal_id: int, task: dict, env: dict, company: dict | None = None) -> dict | None:
    """A QUOTATION went out on this deal (owner, 12 Sep 2026). Which one is a FACT: its number in an attached
    file's name, or in the subject. The timeline gets 'Quotation SEN-2026-0014 v2 sent: AED 74,850 + VAT', and
    while the deal is still being sold (Opportunity / Quote) its VALUE becomes that quotation's total BEFORE
    VAT, the revenue. The amount is summed by code from the version registry, never read from the email or
    a model. Before this, nothing set a deal's value from a quotation: deals carried hand-typed figures."""
    req = (task or {}).get("request") or {}
    names = [a.get("filename") or "" for a in req.get("attach_docs") or []] + list(req.get("attachment_names") or [])
    hay = [n for n in names if "quot" in n.lower()] + [(env or {}).get("subject") or ""]
    found, every = None, []
    for h in hay:
        m = _QNUM.search(h or "")
        if m and db.setting_get(f"quote_versions:{m.group(1)}"):
            every.append((m.group(1), int(m.group(2)) if m.group(2) else None))
            found = found or every[-1]
    if not found:
        return None
    for _n, _v in every[1:]:     # every OPTION sent is on the record, so the signed copy can be matched to any of them
        _r = db.setting_get(f"quote_versions:{_n}") or []
        _e = (next((e for e in _r if e.get("v") == _v), None) if _v else None) or (_r[-1] if _r else {})
        if _e:
            log_deal(int(deal_id), "quotation_sent", f"Quotation {_n} v{_e.get('v')} sent (an option)",
                     ref=f"quotation-sent:{_n}:v{_e.get('v')}")
    num, ver = found
    reg = db.setting_get(f"quote_versions:{num}") or []
    entry = (next((e for e in reg if e.get("v") == ver), None) if ver else None) or reg[-1]
    from . import proforma as _pf
    net = _pf.net_of(entry)     # ONE sum for a version's value before VAT: the deal value and the pro forma share it
    if net <= 0:
        return None
    cur = "AED"
    try:
        from . import profile as _prof
        cur = (((_prof.get(company["id"]) or {}).get("currency") if company else None) or "AED").upper()
    except Exception:  # noqa: BLE001
        pass
    d = db.one("select stage, value from crm_projects where id=%s", (int(deal_id),)) or {}
    text = f"Quotation {num} v{entry.get('v')} sent: {cur} {net:,.0f} + VAT"
    try:          # OPTIONS: the deal's value is Option A's, the range is said (owner, 14 Oct 2026)
        from . import engine as _eng
        _opts = _eng.deal_options(int(deal_id))
        if len(_opts) > 1 and any((o.get("request") or {}).get("number") == num for o in _opts):
            _nets = []
            for o in _opts:
                _r = db.setting_get(f"quote_versions:{(o.get('request') or {}).get('number')}") or []
                _nets.append(((o.get("request") or {}).get("option"), _pf.net_of(_r[-1]) if _r else 0.0))
            for letter, n in _nets:
                text += f"; Option {letter} {cur} {n:,.0f}"
            net = next((n for letter, n in _nets if letter == "A" and n), net)
            text += f" (range {cur} {min(n for _l, n in _nets if n):,.0f} to {max(n for _l, n in _nets):,.0f})"
    except Exception:  # noqa: BLE001
        pass
    if d.get("stage") in crm.FORECAST_STAGES:
        old = d.get("value")
        db.execute("update crm_projects set value=%s, currency=%s, updated_at=now() where id=%s",
                   (net, cur, int(deal_id)))
        text += "; deal value set from it" + (f" (was {cur} {float(old):,.0f})"
                                               if old not in (None, "") and float(old) != net else "")
    log_deal(int(deal_id), "quotation_sent", text, ref=f"quotation-sent:{num}:v{entry.get('v')}")
    try:   # the receipt check is the next chase, counted from this send (crm.restart_after_quote)
        crm.restart_after_quote(int(deal_id))
    except Exception:  # noqa: BLE001
        pass
    return {"number": num, "v": entry.get("v"), "net": net}


def maybe_advance_on_send(deal_id: int, task: dict, env: dict) -> None:
    """A quotation/proposal going out moves a forecast deal Opportunity -> Quote. The trigger is a
    fact (a Quotation/Proposal document attached to the send, or named in the subject), never a guess."""
    d = db.one("select stage from crm_projects where id=%s", (int(deal_id),))
    if not d or d.get("stage") != "Opportunity":
        return
    req = (task or {}).get("request") or {}
    # FILES ONLY (18 Oct 2026, Estithmar #172): the client's own subject "Request for ... Proposal" moved a deal to
    # Quote when we had only sent our company profile and asked questions.
    names = " ".join([a.get("filename") or "" for a in req.get("attach_docs") or []]
                     + list(req.get("attachment_names") or [])
                     + list((env or {}).get("attachment_names") or [])).lower()
    if "quotation" in names or "proposal" in names:
        try:
            crm.set_project_stage(int(deal_id), "Quote")   # logs the stage_change on the timeline itself
        except Exception:  # noqa: BLE001
            pass


from . import stages as _stages
PLAN_STAGES = _stages.DELIVERY


def plan_request(deal_id: int, title: str, stage: str, why: str) -> dict:
    """The brief behind a PROJECT PLAN card - the living plan for one project. It is never sent anywhere:
    it says where the project stands and WHAT HAPPENS NEXT with dates, and confirming it arms those steps.
    Rebuilt from the deal timeline + notes each time, so a note or a WhatsApp update re-plans it."""
    d = db.one("select note from crm_projects where id=%s", (int(deal_id),)) or {}
    rems = db.query("select id, title, to_char(due_at,'DD Mon HH24:MI') w from reminders where "
                    "target_type='deal' and target_id=%s and status in ('pending','snoozed') order by due_at",
                    (str(int(deal_id)),))
    open_steps = "\n".join(f"- [reminder {r['id']}] {r['title']} - due {r['w']}" for r in rems) or "(none)"
    brief = (
        f"PROJECT PLAN for '{title}' (deal {deal_id}, stage {stage}) - triggered because {why}. This is an "
        "INTERNAL plan for Rashad and is never sent to anyone. Write it tight and scannable:\n"
        "1) WHERE IT STANDS - two or three lines of fact from the record below.\n"
        "2) WHAT WE OWE - outstanding deliverables/commitments, with dates where the record states them.\n"
        "3) NEXT STEPS - each a single line naming WHO does it, WHAT it is and WHEN. If we are waiting on "
        "the client, say what for and when we would chase.\n"
        "4) RISKS - only real ones visible in the record (missing brief, slipped date, unpaid invoice).\n"
        "Facts ONLY from the record below: never invent dates, amounts or scope. If something essential is "
        "missing (no brief, no contact), make saying so the first next step.\n")
    if d.get("note"):
        brief += f"\nTEAM NOTES ON THIS PROJECT: {d['note']}\n"
    brief += f"\nALREADY SCHEDULED on this deal (do not duplicate these):\n{open_steps}\n"
    brief += "\nDEAL TIMELINE:\n" + deal_context(deal_id, limit=20)
    return {"brief": brief, "deal_id": int(deal_id), "title": f"Project plan - {title}"}


def replan(deal_id: int, why: str = "the plan was updated") -> int | None:
    """Re-issue the plan for a project: a note added, a WhatsApp/phone update, a stage move, or Talk asking
    for it. ONE open plan card per deal - an existing open card is refreshed, never stacked."""
    d = db.one("select id, title, stage, company from crm_projects where id=%s", (int(deal_id),))
    if not d:
        return None
    co = db.one("select id, slug from companies where lower(name)=lower(%s) or lower(slug)=lower(%s)",
                (d.get("company") or "", d.get("company") or ""))
    sk = store.get_skill_by_key(co["id"], "email-handling") if co else None
    if not (co and sk):
        return None
    req = plan_request(d["id"], d["title"], d["stage"], why)
    ex = db.one("select id from tasks where kind='project_plan' and status in "
                "('new','drafting','awaiting_approval','awaiting_correction') and "
                "(deal_id=%s or request->>'deal_id'=%s) order by id desc limit 1",
                (int(deal_id), str(int(deal_id))))
    if ex:      # refresh the open plan in place: never two plans for one project
        db.execute("update tasks set request=%s, status='new', draft=null, manager=null, updated_at=now() "
                   "where id=%s", (Json(req), ex["id"]))
        return ex["id"]
    t = store.create_card(co["id"], sk["id"], "project_plan", req, deal_id=int(deal_id))
    return (t or {}).get("id")


def on_stage_change(deal: dict, old: str, new: str, actor: str = "system") -> None:
    """Called by crm.set_project_stage AFTER a stage moves. Won = the deal becomes a live project:
    kickoff lands as a reminder-spawned Inbox card so delivery starts tracked, not ad hoc.
    Close & review = the wrap-up (final assets, testimonial ask, portfolio entry) is surfaced.
    actor='owner' means Rashad moved the stage himself: the WORK (kickoff card, clocks) still runs,
    but the narration notification is suppressed - never echo his own click back at him (owner rule
    30 Aug). Notifications fire only when the SYSTEM moved the stage."""
    try:
        did = int(deal.get("id"))
        co = db.one("select id, slug, name from companies where lower(name)=lower(%s) or lower(slug)=lower(%s)",
                    (deal.get("company") or "", deal.get("company") or ""))
        won = set(crm.WON_STAGES)
        title = deal.get("title") or f"deal {did}"
        if new in won and old not in won:
            log_deal(did, "project_start", f"WON at stage {new} - deal is now a live project")
            due = datetime.now(timezone.utc) + timedelta(hours=2)
            reminders.create(
                f"Project plan: {title} (deal {did})", due,
                company_id=(co or {}).get("id"), target_type="deal", target_id=did, priority="high",
                created_by="cortex-pipeline",
                action={"company": (co or {}).get("slug"), "skill": "email-handling",
                        "kind": "project_plan",
                        "request": plan_request(did, title, new, "the deal was just WON")})
            if actor != "owner":
                notifications.notify("Deal won - project kickoff queued",
                                     f"{title} moved to {new}. A kickoff card will land in the Inbox; "
                                     "delivery correspondence now routes on the project lane.",
                                     category="crm", company_id=(co or {}).get("id"),
                                     target_type="deal", target_id=did)
        if new in PLAN_STAGES and old in PLAN_STAGES and new != old:
            replan(did, f"the project moved from {old} to {new}")
        if new == "Close & review" and old != "Close & review":
            log_deal(did, "project_close", "moved to Close & review - wrap-up owed")
            if actor != "owner":
                notifications.notify("Project closing - wrap-up",
                                     f"{title} is in Close & review: confirm final files delivered + paid, "
                                     "ask for the testimonial/review, and add the film to the media library.",
                                     category="crm", company_id=(co or {}).get("id"),
                                     target_type="deal", target_id=did)
    except Exception:  # noqa: BLE001 — stage bookkeeping must never break the stage move itself
        pass


# ---------- commitment fulfilment (a send can settle what an earlier send promised) ----------

# settle_commitments was replaced by obligations.on_sent (audit step 2d, 13 Oct 2026): one place settles what
# an email delivers, for every kind of thing Cortex owes, not only 'Commitment owed' / 'Meeting commitment'.


# ---------- next-step engine (the inbound decides what we should PREPARE, not just what to reply) ----------

def suggest_next_step(e: dict, deal: dict, company: dict) -> None:
    """An inbound on a deal often needs a deliverable prepared (a revised quotation, a proposal, a
    document), not only a reply. Detect that and spawn the PREP work as its own Inbox card, so the
    reply and the thing it promises both exist. Conservative: most mail needs nothing."""
    gid = (gmail.mail_ref(e) or e.get("gmail_id") or "").strip()   # the Message-Id: one email, one judgement
    did = int(deal["id"]) if isinstance(deal, dict) else int(deal)
    seen_key = f"nextstep_seen:{did}"
    seen = db.setting_get(seen_key) or []
    if gid and gid in seen:
        return
    try:
        out = provider.think_json(
            "You read one inbound client email on an active deal (timeline below). Decide if it requires an "
            "INTERNAL DELIVERABLE to be prepared beyond a reply - e.g. a revised/new quotation, a proposal, "
            "a document, a booking. Politeness, questions answerable in prose, or FYI mail need nothing. Only "
            "THEIR request counts: something we merely offered earlier is not owed unless their email asks for it. "
            "Return "
            '{"action":"none|prepare_quotation|prepare_proposal|prepare_document|other","what":"<one line>"}. '
            "Be conservative - when in doubt, none.",
            deal_context(did) + "\n\nINBOUND EMAIL from " + (e.get("email") or "") + " (their new words only):\n"
            + (gmail.new_part(e.get("body") or "")[:2500]),
            model=provider.MODEL_ROUTER, purpose="next-step")
    except Exception:  # noqa: BLE001
        return
    act = (out or {}).get("action") or "none"
    what = ((out or {}).get("what") or "").strip()
    if gid:
        db.setting_set(seen_key, (seen + [gid])[-50:])
    if act == "none" or not what:
        return
    log_deal(did, "next_step", f"{act}: {what}")
    sk = store.get_skill_by_key(company["id"], "sales-quotation") \
        or store.get_skill_by_key(company["id"], "email-handling")
    if not sk:
        return
    title = deal.get("title") or f"deal {did}"
    # A CARD THAT CANNOT DO THE WORK IS A REMINDER (owner, 14 Sep 2026: "these cards should be reminders only if
    # they do not do anything; they should not force actions until we build them properly"). Card 649 asked to
    # fix the video links in Honor's PowerPoint, which Cortex has no tool for, and approving it would have built
    # a new quotation because its text mentioned one. Only a quotation next step becomes an approvable card
    # (approving it genuinely builds the quotation); everything else is a reminder on the deal, no approve.
    # AN INVOICE IS NEVER A QUOTATION (21 Oct 2026): "Tax invoice for quotation SEN-2026-0021" built a quotation
    from . import nextsteps as _ns
    is_quote = ((act == "prepare_quotation" or bool(re.search(r"\bquot", what, re.I)))
                and not _ns.INVOICE_STEP.search(what))
    if not is_quote:
        return      # the next-steps list holds it (read from the same email by nextsteps.observe)
    brief = (f"NEXT STEP for deal {did} ({title}) - the client latest email requires: {what} ({act}). "
             "Prepare it as a clear internal work-up the owner can approve and act on: exactly what "
             "changes/content is needed, based ONLY on the timeline below and the client's words. Any price "
             "or date the owner has not stated is marked as OWNER TO CONFIRM - never invented.\n\n"
             + deal_context(did) + "\n\nTHEIR EMAIL:\n" + ((e.get("body") or "")[:2000]))
    t = store.create_card(company["id"], sk["id"], "content",
                          {"brief": brief, "deal_id": did, "title": f"Next step: {what[:70]}",
                           "prep_action": "quotation"},
                          deal_id=did)
    if t:
        db.execute("update tasks set deal_id=%s where id=%s", (did, t["id"]))
        pass        # the prep card IS the notification (a "Next step queued" notice pointed at it)



# ---------- conversations that happen OFF-CHANNEL (WhatsApp, phone, in person) ----------

def log_conversation(text: str, company_slug: str = "sensa", contact_hint: str = "",
                    deal_id: int | None = None, confirm: bool = False) -> dict:
    """Rashad pastes a WhatsApp/phone conversation; Cortex reads it, files it, and MOVES THE CLOCKS.

    Off-channel talk is where the real commitments get made - a coffee promised on WhatsApp, a client
    saying 'after the summit', a week of travel - and none of it reaches the mailbox, so automated
    follow-ups carry on as if nothing was said (owner, 31 Aug 2026). The model only READS: it extracts
    who, what was agreed, and any timing IN THEIR OWN WORDS. Code resolves the dates, shifts the deal
    cadence and writes the reminders, so no date is ever invented."""
    from . import reminders
    co = db.one("select id, slug, name from companies where slug=%s", (company_slug,))
    if not co or not (text or "").strip():
        return {"ok": False, "error": "need a company and the conversation text"}
    out = provider.think_json(
        "You are reading a REAL conversation (WhatsApp/phone/in person) that Rashad had with someone "
        "outside email. Extract ONLY what is actually stated. Return JSON: "
        '{"counterpart_name": "<the other person>", '
        '"counterpart_hint": "<any company/email/phone mentioned, else empty>", '
        '"summary": "<2-3 sentences: what was discussed and where it leaves things>", '
        '"our_commitments": ["<what WE said we would do>"], '
        '"their_commitments": ["<what THEY said they would do>"], '
        '"when_phrases": ["<any timing stated, VERBATIM and in their own words, e.g. travelling '
        'Wednesday for a week / when I return / after the summit>"], '
        '"away_start_phrase": "<if Rashad says he is away/travelling, WHEN it starts, his words; else empty>", '
        '"away_days": <how many days he says he is away, integer, else null>, '
        '"pause_followups": true|false, '
        '"resume_after_phrase": "<when automated chasing should resume, in their words, else empty>", '
        '"warmth": "warm|neutral|cool"}. Never invent a date, a name or a promise.',
        (text or "")[:6000], model=provider.MODEL_FAST, max_tokens=900,
        purpose="log-conversation", company=company_slug)
    if not isinstance(out, dict):
        return {"ok": False, "error": "could not read that conversation"}

    # CONFIRM BEFORE ACTIONING (owner, 31 Aug 2026): a pasted chat can only be matched by the names in
    # it, and WhatsApp exports rarely carry an email. Guessing the person - or picking between two live
    # deals - and then moving clocks is exactly the kind of silent wrong action he does not want. The
    # first call always PROPOSES; nothing is written until he confirms.
    hint = (contact_hint or out.get("counterpart_hint") or out.get("counterpart_name") or "").strip()
    person = None
    for q in [h for h in (contact_hint, out.get("counterpart_hint"), out.get("counterpart_name")) if h]:
        person = db.one(
            "select id, email, first_name, last_name from crm_master where coalesce(email,'')<>'' and "
            "(email ilike %s or (coalesce(first_name,'')||' '||coalesce(last_name,'')) ilike %s) "
            "order by updated_at desc nulls last limit 1", (f"%{q}%", f"%{q}%"))
        if person:
            break
    deal, candidates = None, []
    if deal_id:
        deal = db.one("select id, title, stage, automation, next_followup from crm_projects where id=%s",
                      (int(deal_id),))
    elif person:
        candidates = db.query(
            "select id, title, stage, automation, next_followup from crm_projects where "
            "lower(contact_email)=lower(%s) and stage not in "
            "('Lost','Rejected','Completed','Nurture','Close & review') order by id desc limit 5",
            (person["email"],))
        if len(candidates) == 1:
            deal = candidates[0]

    if not confirm:      # PROPOSE ONLY - no writes
        return {"ok": True, "needs_confirmation": True,
                "counterpart": out.get("counterpart_name"),
                "matched_contact": (f"{(person or {}).get('first_name') or ''} "
                                    f"{(person or {}).get('last_name') or ''}".strip()
                                    + f" <{(person or {}).get('email')}>") if person else None,
                "deal": (deal or {}).get("id"),
                "deal_title": (deal or {}).get("title"),
                "deal_options": [{"id": c["id"], "title": c["title"], "stage": c["stage"]}
                                 for c in candidates] if len(candidates) > 1 else [],
                "summary": out.get("summary"),
                "would_do": ([f"log it on deal {deal['id']} ({deal['title']})"] if deal else
                             ["log it on the contact"] if person else
                             ["NOTHING - I could not match this person in the CRM"])
                            + ([f"shift that deal's follow-ups to when you are back"]
                               if deal and (out.get("away_days") or out.get("resume_after_phrase")) else [])
                            + [f"remind you: {c}" for c in (out.get("our_commitments") or [])[:3]],
                "ask": ("Which deal is this about?" if len(candidates) > 1 else
                        "Who is this with? I could not find them in the CRM." if not person else
                        "Confirm and I will apply it.")}

    note = ("OFF-CHANNEL CONVERSATION (" + datetime.now(timezone.utc).strftime("%d %b %Y") + ", pasted by "
            "Rashad): " + (out.get("summary") or "").strip())
    for label, key in (("WE committed to", "our_commitments"), ("THEY committed to", "their_commitments")):
        vals = [v for v in (out.get(key) or []) if str(v).strip()]
        if vals:
            note += " " + label + ": " + "; ".join(str(v) for v in vals) + "."
    if out.get("when_phrases"):
        note += " Timing stated: " + "; ".join(str(w) for w in out["when_phrases"]) + "."

    applied = []
    if deal:
        log_deal(deal["id"], "note", note)
        applied.append(f"logged on deal {deal['id']} ({deal['title']})")
    elif person:
        try:
            crm.log_event_id(person["id"], "note", note)
            applied.append("logged on the contact")
        except Exception:  # noqa: BLE001
            pass

    # SHIFT THE CLOCK: code resolves the phrase, never the model
    # ABSENCE ARITHMETIC: 'travelling Wednesday for a week' means he is BACK a week on Wednesday, not
    # busy on Wednesday. The model reports the start phrase and the number of days; CODE adds them up,
    # so 'when I return' resolves to a real date instead of the departure day (31 Aug 2026).
    back_on = None
    try:
        if out.get("away_start_phrase") and out.get("away_days"):
            _start = reminders.parse_when(str(out["away_start_phrase"]))
            if _start:
                back_on = _start + timedelta(days=int(out["away_days"]) + 1)
    except Exception:  # noqa: BLE001
        back_on = None

    resumed = None
    if deal and (back_on or out.get("resume_after_phrase")):
        when = back_on or reminders.parse_when(str(out["resume_after_phrase"]))
        if when and when > datetime.now(timezone.utc):
            crm.pause_followups(deal["id"])
            crm.resume_followups(deal["id"], when)
            resumed = when
            applied.append(f"follow-ups on deal {deal['id']} moved to {when.strftime('%a %-d %b')}")
    for c in [str(v) for v in (out.get("our_commitments") or []) if str(v).strip()][:3]:
        when = back_on          # anything we promised "when I return" lands after he is actually back
        if not when:
            for phrase in (out.get("resume_after_phrase"), *(out.get("when_phrases") or [])):
                if phrase:
                    when = reminders.parse_when(str(phrase))
                    if when and when > datetime.now(timezone.utc):
                        break
        if not when or when <= datetime.now(timezone.utc):
            when = datetime.now(timezone.utc) + timedelta(days=7)
        r = reminders.create(f"{c} ({out.get('counterpart_name') or 'contact'})", when,
                             company_id=co["id"], priority="normal",
                             target_type="deal" if deal else None,
                             target_id=deal["id"] if deal else None, created_by="cortex-commitment")
        applied.append(f"reminder {r['id']}: {c} on {when.strftime('%a %-d %b')}")
    return {"ok": True, "counterpart": out.get("counterpart_name"), "deal": (deal or {}).get("id"),
            "summary": out.get("summary"), "applied": applied,
            "resumed": resumed.isoformat() if resumed else None}


# ---------- meetings feed the same loop ----------

def _meeting_touches_clock(deal_id) -> None:
    """A meeting is contact: the deal's chase clock restarts from it, like our own email (audit 13 Oct)."""
    try:
        crm.touch_followups(int(deal_id))
    except Exception:  # noqa: BLE001
        pass


def record_meeting(deal_id: int, company_id: int | None, title: str, summary: str,
                   commitments: bool = True) -> None:
    """A meeting on a deal lands on its timeline, and the things OUR side committed to in it become
    tracked commitments - the same loop as email, so meetings stop leaking promises.

    commitments=False for a BACKFILL of old meetings: the timeline entry is still true history, but a
    commitment made in May must not become a live reminder dated from today."""
    if not deal_id:
        return
    log_deal(deal_id, "meeting", f"{title}: {(summary or '')[:900]}")
    if not commitments:
        return          # a backfilled old meeting is history only: it never moves today's clock
    try:   # WHO'S WHO, READ FROM THE WHOLE MEETING (cast.py, 17 Oct 2026): the full notes and transcript, never the brief
        from . import cast
        _mn = db.one("select full_text, summary, attendees from meeting_notes where deal_id=%s order by created_at desc "
                     "limit 1", (int(deal_id),)) or {}
        _att = _mn.get("attendees") or []
        cast.read_async(int(deal_id), _mn.get("full_text") or _mn.get("summary") or summary, kind="meeting",
                        source=f"meeting: {title[:60]}",
                        people={a.lower(): "" for a in (_att if isinstance(_att, list) else []) if "@" in str(a)})
    except Exception as _ce:  # noqa: BLE001
        print(f"[cast] meeting {deal_id}: {type(_ce).__name__}: {_ce}", flush=True)
    _meeting_touches_clock(deal_id)
    try:   # THE NEXT-STEPS LIST READS THE MEETING (nextsteps.py, 18 Oct 2026): Gemini's own summary and next steps
        from . import meetnotes, nextsteps
        _mn2 = db.one("select full_text, summary from meeting_notes where deal_id=%s order by created_at desc limit 1",
                      (int(deal_id),)) or {}
        _qs = "\n".join(meetnotes.summary_lines(_mn2.get("full_text") or "", title))
        nextsteps.observe_async(int(deal_id), "meeting", f"Meeting: {title}\n\n{_qs or summary or ''}",
                                company_id=company_id)
    except Exception as _ne:  # noqa: BLE001
        print(f"[nextsteps] meeting {deal_id}: {type(_ne).__name__}: {_ne}", flush=True)
    return      # the per-action-item reminders below are retired (Shama: a brainstorm and post-signing work as owed)
    try:
        out = provider.think_json(
            "From this meeting summary, extract only the action items OUR side (the production company) "
            "committed to - things we now owe the client. Return "
            '{"commitments":[{"text":"<short>","due_hint":"<ISO date ONLY if stated; else one of: today | '
            'tomorrow | week | days:N | none>"}]}. Client-side actions and vague intentions are excluded. '
            "Never invent dates.",
            (summary or "")[:3000], model=provider.MODEL_ROUTER, purpose="meeting-commitments")
        cs = [c for c in (out or {}).get("commitments", []) if (c.get("text") or "").strip()][:5]
    except Exception:  # noqa: BLE001
        cs = []
    for c in cs:
        due = _commitment_due(c.get("due_hint"))
        log_deal(deal_id, "commitment",
                 f"OWED (from meeting {title}): {c['text']} (check-in {due.date().isoformat()})")
        try:
            reminders.create(f"Meeting commitment: {c['text']} (deal {deal_id})", due,
                             company_id=company_id, target_type="deal", target_id=deal_id,
                             created_by="cortex-pipeline")
        except Exception:  # noqa: BLE001
            pass


# ---------- opportunity research (the consultant's first look, owner-approved Fable 5) ----------

def research_opportunity(deal_id: int, company: dict, inquiry: dict) -> str:
    """ONE research pass when an opportunity is born: who the sender is, what their project actually
    touches (locations, logistics, market reality), and 2-3 TRUE insights we can naturally contribute
    in replies - the consultant posture, grounded. Runs Fable 5 with live web search (owner-approved
    exception to the Haiku default, 2026-08-30; fires once per deal, guarded). The brief lands on the
    deal timeline, so every subsequent draft reads it. Returns the brief ('' on any failure)."""
    try:
        did = int(deal_id)
        hist = db.one("select history from crm_projects where id=%s", (did,))
        if any(h.get("event") == "research" for h in (hist or {}).get("history") or []):
            return ""
        out = provider.think_research(
            "You are the research arm of a Dubai production company's sales desk. Given a new enquiry, "
            "produce a compact INSIGHT BRIEF (under 170 words, plain text) for the person drafting our "
            "replies:\n"
            "1. SENDER: who they are / their company, verified via search (one line; say UNVERIFIED if "
            "search finds nothing solid).\n"
            "2. MODE: 'direct' (founder/creator, personal enthusiasm) or 'procurement' (RFP/SOW language, "
            "numbered asks, deadlines).\n"
            "3. INSIGHTS: 2-3 concrete, TRUE, useful facts about what their project touches - locations "
            "and travel realities, permits/permissions, market or industry context, timing realities. "
            "Things a knowledgeable consultant would mention that the sender did not ask about.\n"
            "Facts only - verified or common professional knowledge; mark anything uncertain as UNCERTAIN; "
            "NEVER invent names, numbers or claims. No advice on pricing.",
            f"Company receiving the enquiry: {company.get('name')}\n"
            f"Sender: {inquiry.get('name') or ''} <{inquiry.get('email') or ''}>\n"
            f"Subject: {inquiry.get('subject') or ''}\n\nTheir message:\n{(inquiry.get('message') or '')[:2500]}",
            purpose="lead-research", company=company.get("slug"))
        if out:
            log_deal(did, "research", out[:1200])
        return out
    except Exception:  # noqa: BLE001 — research is a bonus, never a blocker
        return ""


def research_client(company: dict, subject: str, context: str = "", deal_id: int | None = None) -> str:
    """On-demand research on a client, prospect or opportunity: Fable 5 with live web search, the same
    contract as the automatic opportunity pass — verified facts only, UNVERIFIED said plainly, nothing
    invented. Logs to the deal timeline when one is given, so every later draft can read it."""
    out = provider.think_research(
        "You are the research arm of a production company's sales desk. Produce a compact INSIGHT BRIEF "
        "(under 250 words, plain text) for the person handling this relationship:\n"
        "1. WHO: the company or person, verified via search - what they do, standing, sector, notable "
        "work or leadership. Say UNVERIFIED plainly for anything search cannot confirm, and flag it when "
        "the name is ambiguous or collides with other companies.\n"
        "2. CONTEXT: what is genuinely happening in their market or around this project.\n"
        "3. INSIGHTS: 2-3 concrete, TRUE things we could usefully contribute or should know.\n"
        "Facts only; mark anything uncertain as UNCERTAIN; never invent names, numbers, clients or "
        "claims. If the subject cannot be verified at all, say so clearly - that is a finding, not a "
        "failure.",
        f"Subject: {subject}\n\n{context}", purpose="research-on-demand", company=company.get("slug"))
    if deal_id and out:
        log_deal(int(deal_id), "research", out[:1200])
    return out or ""
