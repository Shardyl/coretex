"""Data access for Cortex entities (companies, skills, tasks, decisions)."""
from __future__ import annotations

from psycopg.types.json import Json

from . import db


# ---- companies ----
def get_company(cid: int) -> dict | None:
    return db.one("select * from companies where id=%s", (cid,))


def get_company_by_slug(slug: str) -> dict | None:
    return db.one("select * from companies where slug=%s", (slug,))


def upsert_company(slug, name, kind="owned", context=None, north_star=None) -> dict:
    return db.execute(
        "insert into companies (slug,name,kind,context,north_star) values (%s,%s,%s,%s,%s) "
        "on conflict (slug) do update set name=excluded.name, kind=excluded.kind, "
        "context=excluded.context, north_star=excluded.north_star returning *",
        (slug, name, kind, Json(context or {}), north_star),
    )


# ---- skills ----
def get_skill(sid: int) -> dict | None:
    return db.one("select * from skills where id=%s", (sid,))


def get_skill_by_key(company_id, key) -> dict | None:
    return db.one("select * from skills where company_id=%s and skill_key=%s", (company_id, key))


def upsert_skill(company_id, key, name, craft, authority="ask", stakes="low", auto_threshold=10,
                 category=None, department=None, manager=None, model=None) -> dict:
    return db.execute(
        "insert into skills (company_id,skill_key,name,craft,authority,stakes,auto_threshold,"
        "category,department,manager,model) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "on conflict (company_id,skill_key) do update set name=excluded.name, craft=excluded.craft, "
        "stakes=excluded.stakes, category=excluded.category, department=excluded.department, "
        "manager=excluded.manager, model=excluded.model returning *",
        (company_id, key, name, craft, authority, stakes, auto_threshold, category, department, manager, model),
    )


def add_rule(skill_id, rule: str) -> dict:
    r = db.execute(
        "update skills set rules = rules || %s::jsonb, updated_at=now() where id=%s returning *",
        (Json([rule]), skill_id),
    )
    _recompile_envelope(skill_id=skill_id)
    return r


def _recompile_envelope(skill_id=None, skill_key=None) -> None:
    """Rules changed -> the compiled envelope config must follow (dumb-waiter doctrine: rules are the
    only source of envelope behaviour). Fail-soft: a compile hiccup never blocks the rule change."""
    try:
        from . import envelope, policy
        if skill_id is not None:
            envelope.compile_skill(skill_id)
            policy.compile_skill(skill_id)     # rules that say "never draft a reply to X"
        if skill_key:
            envelope.compile_key(skill_key)
            for _s in db.query("select id from skills where skill_key=%s", (skill_key,)):
                policy.compile_skill(_s["id"])
    except Exception:  # noqa: BLE001
        pass


def examples_block(company_id: int, content_type: str, limit: int = 2, cap: int = 3500) -> str:
    """Reference exemplars for the drafter: a few APPROVED past pieces, distilled to their editorial skeleton
    (headings + prose + answer block + CTAs, no markup/CSS/images), so the model can see 'what good looks like'
    cheaply. Source = `content_examples:{cid}:{type}` (full HTML lives on R2; this is the compact digest). Kept
    small + stable so it prompt-caches across drafts. Returns "" when none. content_type = 'blog'|'newsletters'."""
    ex = db.setting_get(f"content_examples:{company_id}:{content_type}") or []
    parts = []
    for e in ex[:limit]:
        d = (e.get("digest") or "").strip()[:cap]
        if d:
            parts.append(f"--- EXAMPLE: {e.get('name')} ---\n{d}")
    if not parts:
        return ""
    return ("REFERENCE EXAMPLES — approved past pieces showing the target calibre, structure and voice. Match "
            "this quality and shape; do NOT reuse their topic, headline or wording:\n\n" + "\n\n".join(parts))


# ---- universal rules (apply to every company for a skill_key) ----
def get_universal_rules(skill_key: str) -> list:
    row = db.one("select rules from universal_skill_rules where skill_key=%s", (skill_key,))
    return (row["rules"] if row else []) or []


def add_universal_rule(skill_key: str, rule: str) -> list:
    rules = get_universal_rules(skill_key) + [rule]
    db.execute("insert into universal_skill_rules (skill_key, rules) values (%s, %s) "
               "on conflict (skill_key) do update set rules=%s, updated_at=now()",
               (skill_key, Json(rules), Json(rules)))
    _recompile_envelope(skill_key=skill_key)
    return rules


def remove_universal_rule(skill_key: str, index: int) -> list:
    rules = get_universal_rules(skill_key)
    if 0 <= index < len(rules):
        rules.pop(index)
    db.execute("insert into universal_skill_rules (skill_key, rules) values (%s, %s) "
               "on conflict (skill_key) do update set rules=%s, updated_at=now()",
               (skill_key, Json(rules), Json(rules)))
    _recompile_envelope(skill_key=skill_key)
    return rules


def bump_streak(skill_id, by=1) -> dict:
    return db.execute(
        "update skills set trust_streak=trust_streak+%s, updated_at=now() where id=%s returning *",
        (by, skill_id),
    )


def effective_rules(skill: dict) -> tuple[list, list]:
    """The rules a company actually follows for a skill: (universal minus this company's overrides, local).
    An override = a local rule explicitly supersedes a universal one for this company only."""
    uni = get_universal_rules(skill.get("skill_key", "")) if skill.get("skill_key") else []
    ov = skill.get("overrides") or []
    uni = [r for r in uni if r not in ov]
    return list(uni), list(skill.get("rules") or [])


def add_override(skill_id, universal_rule: str) -> dict:
    """Mark a universal rule as superseded for this company's skill (drops it from that company)."""
    return db.execute(
        "update skills set overrides = overrides || %s::jsonb, updated_at=now() where id=%s returning *",
        (Json([universal_rule]), skill_id),
    )


def reset_streak(skill_id) -> dict:
    """A correction or rejection breaks the clean-approval streak (manager and owner disagreed)."""
    return db.execute("update skills set trust_streak=0, updated_at=now() where id=%s returning *",
                      (skill_id,))


def set_authority(skill_id, authority) -> dict:
    return db.execute("update skills set authority=%s, updated_at=now() where id=%s returning *",
                      (authority, skill_id))


def set_threshold(skill_id, n: int) -> dict:
    """Raise/lower how many clean approvals in a row are needed before auto is offered."""
    return db.execute("update skills set auto_threshold=%s, updated_at=now() where id=%s returning *",
                      (max(1, int(n)), skill_id))


# ---- tasks ----
OPEN_CARD_STATUSES = ("new", "drafting", "awaiting_approval", "awaiting_correction", "sending")


def create_card(company_id, skill_id, kind, request, contact: str | None = None, deal_id=None) -> dict:
    """ONE CONVEYOR PER RELATIONSHIP (owner principle, 2026-08-29): a contact/deal has at most one open
    card. If one is open, this card is created status='queued' and promoted to 'new' only when the current
    step is dealt with (promote_queued in the engine loop). Chronology is preserved: the oldest queued
    step always goes first. Talk-composed owner cards bypass this via plain create_task."""
    kind = _coerce_kind(kind, request)
    if kind in ("email_reply", "email_draft") and isinstance(request, dict):
        # THE CONTACT GATE (gate.py, audit step 2b): every automatic email passes the same checks here.
        from . import gate
        _did = deal_id or request.get("deal_id")
        _why = gate.check(company_id, contact or (request.get("inquiry") or {}).get("email") or "", _did, request)
        if _why:
            gate.note_hold(_did, _why, request)
            print(f"[gate] held {gate.purpose(request)} to {contact}: {_why}", flush=True)
            return None
    _did = deal_id or (request.get("deal_id") if isinstance(request, dict) else None)
    if kind in ("email_reply", "email_draft") and isinstance(request, dict):
        # ONE CONVERSATION, ONE DRAFT (conversation.py, owner 14 Oct 2026): their new message becomes the reply in the
        # draft already waiting for them on the same conversation, never a second card
        from . import conversation
        _abs = conversation.absorb(company_id, request, _did)
        if _abs:
            return _abs
    if isinstance(request, dict) and request.get("prep_action") and str(_did or "").isdigit():
        # ONE OPEN PREP CARD PER DEAL AND PURPOSE (audit step 2e): a quotation prep was raised both by an owner
        # correction and by the next-step reader, and a balance invoice on every move into Delivered, each without
        # looking for the open one. The open card IS the work; a second one is returned as the first.
        _ex = db.one("select * from tasks where deal_id=%s and status in ('queued','new','drafting',"
                     "'awaiting_approval','awaiting_correction') and request->>'prep_action'=%s and "
                     "coalesce(request->>'proforma_stage','')=%s order by id desc limit 1",
                     (int(_did), str(request["prep_action"]), str(request.get("proforma_stage") or "")))
        if _ex:
            print(f"[card] prep '{request['prep_action']}' already open on deal {_did}: card {_ex['id']}", flush=True)
            return _ex
    key = (contact or "").strip().lower() or (f"deal:{deal_id}" if deal_id else None)
    if key and kind in ("email_reply", "email_draft") and isinstance(request, dict):
        from . import conversation
        if conversation.is_inbound(request):      # a separate conversation with the same person is its own queue
            key = conversation.thread_key(request) or key
    if not key:
        return create_task(company_id, skill_id, kind, request)
    request = {**request, "serialize_key": key}
    # the deal and the card's own title belong in their COLUMNS too, not only inside the request: the
    # cockpit, the deal view and one-open-card-per-deal lookups all read the columns.
    row = db.execute(
        "insert into tasks (company_id, skill_id, kind, request, status, deal_id, title) "
        "values (%s,%s,%s,%s,'queued',%s,%s) returning *",
        (company_id, skill_id, kind, Json(request),
         int(deal_id) if deal_id else (int(request["deal_id"]) if str(request.get("deal_id") or "").isdigit() else None),
         (request.get("title") or None)))
    promote_queued(company_id, key)
    return db.one("select * from tasks where id=%s", (row["id"],))


def promote_queued(company_id=None, key: str | None = None) -> int:
    """Promote the OLDEST queued card per relationship whose conveyor is clear — atomic single statement,
    so two processes can never promote two cards for one key. Called on create and from the engine loop."""
    where_key = "and request->>'serialize_key' = %s" if key else ""
    where_co = "and company_id = %s" if company_id is not None else ""
    params: list = []
    if company_id is not None:
        params.append(company_id)
    if key:
        params.append(key)
    sql = f"""
      update tasks t set status='new', updated_at=now() where t.id in (
        select distinct on (q.request->>'serialize_key') q.id
        from tasks q
        where q.status='queued' {where_co.replace('company_id','q.company_id')} {where_key.replace('request','q.request')}
          and coalesce(q.request->>'serialize_key','') <> ''
          and not exists (
            select 1 from tasks o
            where o.company_id = q.company_id and o.id <> q.id
              and o.status in ('new','drafting','awaiting_approval','awaiting_correction','sending')
              and (o.request->>'serialize_key' = q.request->>'serialize_key'
                   or lower(o.request->'inquiry'->>'email') = q.request->>'serialize_key'))
        order by q.request->>'serialize_key', q.id)
      returning t.id"""
    _release_gate(company_id, key)
    rows = db.query(sql, tuple(params)) if params else db.query(sql)
    return len(rows or [])


def _release_gate(company_id=None, key: str | None = None) -> None:
    """A card that waited in line is checked again before it is released: while it queued, our earlier email may
    have gone, the client may have written, or the deal may have closed (audit 13 Oct: promote_queued re-checked
    nothing). An automatic card the gate now holds is cancelled with the reason; a person's card is never touched."""
    from . import gate
    conds, params = ["status='queued'", "kind in ('email_reply','email_draft')"], []
    if company_id is not None:
        conds.append("company_id=%s"); params.append(company_id)
    if key:
        conds.append("request->>'serialize_key'=%s"); params.append(key)
    for q in db.query("select id, company_id, deal_id, request from tasks where " + " and ".join(conds), tuple(params)):
        req = q.get("request") or {}
        if not gate.purpose(req):
            continue
        why = gate.check(q["company_id"], (req.get("inquiry") or {}).get("email") or "", q.get("deal_id") or req.get("deal_id"), req)
        if why:
            db.execute("update tasks set status='cancelled', updated_at=now(), request = request || %s::jsonb "
                       "where id=%s and status='queued'", (Json({"cancelled_reason": f"held before release: {why}"}), q["id"]))
            gate.note_hold(q.get("deal_id") or req.get("deal_id"), why, req)


# ---- the CARD CONTRACT (rebuild Stage 2b) ------------------------------------------------------
# Known request keys per family. Unknown keys are LOGGED, not rejected (log-only phase) — every future
# field drift becomes a visible journal line instead of a silent missing behaviour.
_EMAIL_KEYS = {"brief", "inquiry", "triage", "qual_suggest", "thread", "thread_reply", "meeting",
               "from_email", "mailbox_rt", "gmail_id", "deal_id", "followup", "lead_chase", "outbound",
               "attachments", "attachment_names", "attach_docs", "inbound_attachments",
               "context_files", "context_file_names", "owner_times", "cc_extra",
               "cc_remove", "system_note", "serialize_key", "context_manifest", "title", "owner_links", "owed", "on_sent_stage", "on_sent_note", "proposal_card", "new_thread", "deal_cc", "card_problem", "waiting_email",
               "attach_changes", "correction_actions", "mail_ref", "thread_cc", "cancelled_reason", "waiting_quote",
               "pending_instruction", "updated_for", "new_notes", "card_corrections", "reengage", "engaged_step"}


_NEWSLETTER_KINDS = ("newsletter_idea", "newsletter_review", "newsletter_send")


def _coerce_kind(kind: str, request, skill_key: str | None = None) -> str:
    """A request on the content-newsletter skill IS a newsletter idea, whatever kind the caller passed.
    Talk's create_task defaults to 'content', which made card 590 a generic content card: the worker wrote
    the whole email HTML onto the card text (the cockpit strips tags, so it read as 42 blank lines) and
    approving it would have built nothing, sent no test and dropped no review card. The newsletter flow
    starts at a plain-text idea card, so that is where every newsletter request lands (13 Sep 2026).
    An email card with NO RECIPIENT is not an email - it is internal work that was mislabelled, and
    labelling it email_reply makes it render with a From/Cc/'Re: your enquiry' envelope and be judged as
    client-facing prose. Card 391 was a call-prep brief for Rashad that said 'internal only, not for
    sending' inside an email card. Downgrade it to internal content instead (31 Aug 2026)."""
    if skill_key == "content-newsletter" and kind not in _NEWSLETTER_KINDS:
        print(f"[contract] '{kind}' card on content-newsletter -> created as newsletter_idea", flush=True)
        return "newsletter_idea"
    try:
        if kind in ("email_reply", "email_draft") and isinstance(request, dict):
            if "@" not in ((request.get("inquiry") or {}).get("email") or ""):
                print(f"[contract] {kind} card has no recipient -> created as internal 'content'", flush=True)
                return "content"
    except Exception:  # noqa: BLE001
        pass
    return kind


def _validate_card(kind: str, request) -> None:
    try:
        if not isinstance(request, dict):
            return
        if kind in ("email_reply", "email_draft"):
            unknown = set(request) - _EMAIL_KEYS
            if unknown:
                print(f"[contract] {kind} card carries unknown keys: {sorted(unknown)}", flush=True)
            if not ((request.get("inquiry") or {}).get("email")):
                print(f"[contract] {kind} card missing inquiry.email", flush=True)
        # inbound client files are CONTEXT: their data: URLs must never be persisted as sendable
        # attachments (a careless save would re-send a client their own files)
        if request.get("inbound_attachments") and request.get("attachments"):
            request["attachments"] = [a for a in request["attachments"]
                                      if not (isinstance(a, str) and a.startswith("data:"))]
            if not request["attachments"]:
                request.pop("attachments", None)
            print("[contract] stripped inbound data-URLs from persistable attachments", flush=True)
    except Exception:  # noqa: BLE001 — the validator observes, it never blocks
        pass


def create_task(company_id, skill_id, kind, request) -> dict:
    _sk = get_skill(skill_id) or {}
    kind = _coerce_kind(kind, request, skill_key=_sk.get("skill_key"))
    _validate_card(kind, request)
    return db.execute(
        "insert into tasks (company_id,skill_id,kind,request) values (%s,%s,%s,%s) returning *",
        (company_id, skill_id, kind, Json(request)),
    )


def get_task(tid: int) -> dict | None:
    return db.one("select * from tasks where id=%s", (tid,))


def update_task(tid: int, **fields) -> dict | None:
    if not fields:
        return get_task(tid)
    if isinstance(fields.get("request"), dict):
        t = db.one("select kind from tasks where id=%s", (tid,))
        _validate_card((t or {}).get("kind") or "", fields["request"])
    sets, vals = [], []
    for k, v in fields.items():
        sets.append(f"{k}=%s")
        vals.append(Json(v) if isinstance(v, (dict, list)) else v)
    vals.append(tid)
    row = db.execute(f"update tasks set {', '.join(sets)}, updated_at=now() where id=%s returning *", tuple(vals))
    if fields.get("status") in ("done", "sent", "cancelled", "rejected", "failed"):
        try:   # notices about this card have done their job (obligations.py, audit 2d)
            from . import obligations
            obligations.on_task_closed(tid)
        except Exception:  # noqa: BLE001
            pass
        try:   # ...and the rest of its opportunity is re-checked (flow.py)
            if (row or {}).get("deal_id"):
                from . import flow
                flow.mark(row["deal_id"], f"card {tid} {fields['status']}")
                flow.bump_rev()
        except Exception:  # noqa: BLE001
            pass
    return row


def tasks_by_status(status: str) -> list[dict]:
    return db.query("select * from tasks where status=%s order by id", (status,))


# ---- conversations (Talk history) ----
def conv_list(limit=60) -> list[dict]:
    return db.query("select id, title, company, updated_at from conversations order by updated_at desc limit %s", (limit,))


def conv_get(cid: int) -> dict | None:
    return db.one("select * from conversations where id=%s", (cid,))


def conv_create(title="New chat", company=None) -> dict:
    return db.execute("insert into conversations (title, company) values (%s,%s) returning *", (title, company))


def conv_save(cid: int, messages: list, title: str | None = None) -> dict | None:
    if title:
        return db.execute("update conversations set messages=%s, title=%s, updated_at=now() where id=%s returning *",
                          (Json(messages), title, cid))
    return db.execute("update conversations set messages=%s, updated_at=now() where id=%s returning *",
                      (Json(messages), cid))


def conv_delete(cid: int) -> None:
    db.execute("delete from conversations where id=%s", (cid,))


# ---- decisions ----
def log_decision(task_id, skill_id, actor, action, note=None, snapshot=None) -> dict:
    return db.execute(
        "insert into decisions (task_id,skill_id,actor,action,note,snapshot) "
        "values (%s,%s,%s,%s,%s,%s) returning *",
        (task_id, skill_id, actor, action, note, Json(snapshot) if snapshot is not None else None),
    )
