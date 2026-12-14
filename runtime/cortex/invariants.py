"""Things that must never be true. Checked every night against the live database (owner, 13 Oct 2026: "we need a
system that fixes these problems", after a week of the same kinds of fault surfacing one at a time: a chase after a
deal was Lost, a reminder for a proposal already sent, one person chased by two systems).

Each check is a query that should return NO rows. A check with a `fix` repairs itself when the repair is safe and
fully reversible (cancel an automatic card or reminder, stop a clock, dismiss a notice); every repair is logged.
Everything else is REPORTED, never guessed at. One notification per run lists what was found.

Add a check whenever a new kind of fault is found: the query that would have caught it, before the code fix ships.

    python -m cortex.invariants          # report
    python -m cortex.invariants --fix    # report and apply the safe repairs
"""
from __future__ import annotations

import re
import sys
import time
from datetime import datetime, timezone

from . import db

_MIGRATE = """
create table if not exists health_log (
  day date not null,
  key text not null,
  found int not null default 0,
  fixed int not null default 0,
  sample jsonb,
  primary key (day, key)
)"""

OPEN = "('new','drafting','queued','awaiting_approval','awaiting_correction')"
OPEN_OR_SCHEDULED = "('new','drafting','queued','awaiting_approval','awaiting_correction','scheduled')"
NO_CHASE = "('Lost','Rejected','Completed')"          # Dormant deliberately absent: dormant deals get soft revivals
CLOSED = "('Lost','Rejected','Dormant','Completed')"
AUTO_CARD = ("(coalesce(t.request->>'followup','')<>'' or t.request->>'lead_chase'='true' "
             "or t.request->>'system_note' like 'From reminder #%%' "
             "or t.request->>'system_note' like 'From commitment reminder%%')")

CHECKS = [
    {
        "key": "auto_card_on_closed_deal",
        "what": "An unsent card Cortex raised by itself (chase, check-in, reminder email) on a closed deal",
        "sql": f"select t.id, t.deal_id, p.stage from tasks t join crm_projects p on p.id=t.deal_id "
               f"where t.status in {OPEN_OR_SCHEDULED} and {AUTO_CARD} and (p.stage in {NO_CHASE} or "
               f"(p.stage='Dormant' and coalesce(t.request->>'followup','')<>'revive'))",
        "fix": f"update tasks t set status='cancelled', updated_at=now(), request = request || "
               f"'{{\"cancelled_reason\": \"invariant: the deal is closed\"}}'::jsonb from crm_projects p "
               f"where p.id=t.deal_id and t.status in {OPEN_OR_SCHEDULED} and {AUTO_CARD} and (p.stage in {NO_CHASE} or "
               f"(p.stage='Dormant' and coalesce(t.request->>'followup','')<>'revive')) returning t.id",
    },
    {
        "key": "cortex_reminder_on_closed_deal",
        "what": "A reminder Cortex set is still pending on a closed deal",
        "sql": f"select r.id, r.title, p.stage from reminders r join crm_projects p on r.target_type='deal' "
               f"and p.id::text=r.target_id where r.status in ('pending','snoozed') and "
               f"coalesce(r.created_by,'') like 'cortex%%' and p.stage in {CLOSED}",
        "fix": f"update reminders r set status='cancelled', closed_evidence=jsonb_build_object('kind','deal_closed','stage',p.stage), "
               f"closed_why='health check: the deal has closed' from crm_projects p where r.target_type='deal' and "
               f"p.id::text=r.target_id and r.status in ('pending','snoozed') and "
               f"coalesce(r.created_by,'') like 'cortex%%' and p.stage in {CLOSED} returning r.id",
    },
    {
        "key": "owed_notice_hidden",
        "what": "Owed work is open but its notice was dismissed BY THE INBOX TIDY (his own dismissals are his call)",
        "sql": "select r.id, r.title from reminders r join notifications n on n.id=r.last_notification_id join crm_projects p "
               "on r.target_type='deal' and p.id::text=r.target_id where r.owed and r.status='fired' and n.state='dismissed' "
               "and exists (select 1 from jsonb_array_elements(p.history) h where h->>'text' like 'Inbox tidy:%%' "
               "and h->>'text' like '%%N' || n.id || ':%%')",
    },
    {
        "key": "private_record_on_card",
        "what": "An unsent email card carries an internal record (the meeting transcript) as an attachment",
        "sql": "select t.id, t.status, d.filename from tasks t cross join lateral jsonb_array_elements("
               "coalesce(t.request->'attach_docs', '[]'::jsonb)) a join company_documents d on d.id = (a->>'id')::bigint "
               "where t.status in ('new','drafting','queued','awaiting_approval','awaiting_correction','scheduled') "
               "and d.kind = 'meeting-notes'",
    },
    {
        "key": "owed_closed_without_proof",
        "what": "Owed work was closed with no proof recorded (the database guard should make this impossible)",
        "sql": "select id, title, status from reminders where owed and status in ('done','cancelled') and "
               "closed_evidence is null and created_at > '2026-10-16'",
    },
    {
        "key": "chase_clock_on_lost_deal",
        "what": "A Lost or Completed deal still has a follow-up date",
        "sql": f"select id, title, stage, next_followup from crm_projects where stage in {NO_CHASE} "
               f"and next_followup is not null",
        "fix": f"update crm_projects set next_followup=null, updated_at=now() where stage in {NO_CHASE} "
               f"and next_followup is not null returning id",
    },
    {
        "key": "proposal_reminder_after_quote",
        "what": "'Prepare and send the proposal' still pending after a quotation or proposal went out",
        "sql": "select r.id, r.title, p.stage from reminders r join crm_projects p on r.target_type='deal' and "
               "p.id::text=r.target_id where r.status in ('pending','snoozed','fired') and r.title like "
               "'Prepare and send the proposal%%' and (p.stage <> 'Opportunity' or exists (select 1 from "
               "jsonb_array_elements(p.history) e where e->>'event' = 'quotation_sent'))",
        "fix": "with d as (update reminders r set status='done', closed_evidence=jsonb_build_object('kind','stage','stage',p.stage), "
               "closed_why='health check: a quotation or proposal went out' from crm_projects p where r.target_type='deal' and "
               "p.id::text=r.target_id and r.status in ('pending','snoozed','fired') and r.title like "
               "'Prepare and send the proposal%%' and (p.stage <> 'Opportunity' or exists (select 1 from "
               "jsonb_array_elements(p.history) e where e->>'event' = 'quotation_sent')) returning r.id, "
               "r.last_notification_id) , n as (update notifications set state='dismissed' where id in (select "
               "last_notification_id from d) and state in ('unread','read','snoozed') returning id) select id from d",
    },
    {
        "key": "notice_on_closed_deal",
        "what": "A notification still showing for a closed deal",
        "sql": f"select n.id, left(n.title,80), p.stage from notifications n join crm_projects p on "
               f"n.target_type='deal' and n.target_id=p.id::text where n.state in ('unread','read','snoozed') "
               f"and p.stage in {NO_CHASE}",
        "fix": f"update notifications n set state='dismissed' from crm_projects p where n.target_type='deal' and "
               f"n.target_id=p.id::text and n.state in ('unread','read','snoozed') and p.stage in {NO_CHASE} "
               f"returning n.id",
    },
    {
        "key": "clock_on_stage_without_rhythm",
        "what": "A deal in a stage with no chase rhythm (Lost, Completed, Close & review, Nurture) still has a clock",
        "sql": "select id, title, stage from crm_projects where stage in ('Lost','Rejected','Completed','Close & review','Nurture') "
               "and (automation='auto' or next_followup is not null)",
        "fix": "update crm_projects set automation=null, next_followup=null, updated_at=now() where stage in "
               "('Lost','Rejected','Completed','Close & review','Nurture') and (automation='auto' or next_followup is not null) "
               "returning id",
    },
    {
        "key": "won_deal_on_closing_rhythm",
        "what": "Won work still carries the quote-chasing rhythm",
        "sql": "select id, title, stage from crm_projects where stage in ('Booked','Production','Delivered',"
               "'Final Payment','Recurring','Close & review','Nurture','Completed') and cadence->>'name'='closing'",
        "fix": "update crm_projects set cadence=null, updated_at=now() where stage in ('Booked','Production',"
               "'Delivered','Final Payment','Recurring','Close & review','Nurture','Completed') and "
               "cadence->>'name'='closing' returning id",
    },
    {
        "key": "dormant_not_on_revivals",
        "what": "A Dormant deal has a clock that is not the revival rhythm",
        "sql": "select id, title, next_followup from crm_projects where stage='Dormant' and next_followup is not null "
               "and coalesce(cadence->>'name','') <> 'revival'",
    },
    {
        "key": "backup_not_reaching_drive",
        "what": "No nightly backup has reached Google Drive in the last 36 hours (backup_drive.py stamps backup_last_ok)",
        "owner": {"title": "Cortex backup has not reached Drive",
                  "body": "The nightly database and knowledge backup has not uploaded to Google Drive for over 36 hours. "
                          "Check /opt/coretex/backup.log on the box."},
        "sql": "select 1 as id where coalesce((select (value#>>'{}')::timestamptz from settings "
               "where key='backup_last_ok'), 'epoch'::timestamptz) < now() - interval '36 hours'",
    },
    {
        # 14 Dec 2026: a table made by hand as postgres (fitness._steam_hidden_2026_11_22) had no grant for the
        # app role; pg_dump failed on it every night for three weeks. backup_drive.py now leaves such a table
        # out of the dump, so this is how it gets noticed and granted.
        "key": "table_unreadable_by_app",
        "what": "A table the Cortex app role cannot read (it is left out of the nightly backup)",
        "owner": {"title": "A database table is missing from the backup",
                  "body": "A table the Cortex app cannot read is being left out of the nightly backup. Grant it: "
                          "sudo -u postgres psql -d cortex -c 'grant select, insert, update, delete on <table> to cortex'."},
        "sql": "select c.oid::bigint as id, n.nspname || '.' || c.relname as name from pg_class c join pg_namespace n "
               "on n.oid = c.relnamespace where c.relkind in ('r','p','m','S') and n.nspname not in "
               "('pg_catalog','information_schema') and n.nspname not like 'pg_toast%%' and n.nspname not like "
               "'pg_temp%%' and not has_table_privilege(c.oid, 'SELECT')",
    },
    {
        "key": "opportunity_without_contact",
        "what": "An open opportunity has no designated contact (no email and no phone)",
        "owner": {"deal": "id",
                  "title": "{title}: no contact",
                  "body": "This opportunity has no email or phone, so Cortex cannot email or chase anyone on it. "
                          "Open it and add the contact, or close it if it is not a live job."},
        "sql": "select id, title, stage from crm_projects where stage in ('Opportunity','Quote') and "
               "coalesce(contact_email,'') = '' and not exists (select 1 from jsonb_array_elements(coalesce(contacts,"
               "'[]'::jsonb)) c where coalesce(c->>'email','') <> '' or coalesce(c->>'phone','') <> '')",
    },
    {
        "key": "stale_inbox_items",
        "what": "Open Cortex items on a deal re-checked against its latest activity (stale ones closed, see flow.py)",
        "sql": "select distinct target_id::bigint deal_id from reminders where status in ('pending','snoozed','fired') "
               "and target_type='deal' and coalesce(created_by,'') like 'cortex%%' and created_by <> 'cortex-touch' "
               "union select distinct target_id::bigint from notifications where state in ('unread','snoozed') and "
               "target_type='deal' and category <> 'digest' and target_id ~ '^[0-9]+$'",
        "fix": "flow.reconcile_rows",
        "judged": True,
        "sweep": True,
    },
    {
        "key": "duplicate_obligations",
        "what": "A deal carries two open reminders for the same thing owed (merged into one, the rest cancelled)",
        "sql": "select target_id deal_id, count(*) n from reminders where status in ('pending','snoozed') and "
               "target_type='deal' and recurrence='none' and coalesce(created_by,'') like 'cortex%%' and "
               "created_by <> 'cortex-touch' group by 1 having count(*) > 1",
        "fix": "obligations.merge_twins",
        "judged": True,
        "sweep": True,
    },
    {
        "key": "owed_waiting_for_owner",
        "what": "Owed work Cortex thinks may be done, waiting for the owner to confirm",
        "sql": "select r.target_id::bigint deal_id, p.title, count(*) n, string_agg(r.title, ' | ' order by r.id) items "
               "from reminders r join crm_projects p on r.target_type='deal' and p.id::text=r.target_id "
               "where r.suspect is not null and r.status not in ('done','cancelled') group by 1, 2",
        "owner": {"deal": "deal_id",
                  "title": "{title}: {n} owed item(s) may already be done",
                  "body": "Cortex thinks these may be done or no longer needed: {items}. Nothing has been closed. "
                          "Open the opportunity and tap Done or Still owed on each."},
    },
    {
        "key": "quote_deal_off_closing_rhythm",
        "what": "A deal at Quote on auto chases on a slower rhythm than the closing one",
        "sql": "select id, title, cadence->>'name' cadence, next_followup from crm_projects where stage='Quote' and "
               "automation='auto' and coalesce(cadence->>'name','') <> 'closing'",
        "fix": "crm.repair_quote_rhythm",
    },
    {
        "key": "meeting_stored_twice",
        "what": "One meeting stored twice: an email-only record beside the full notes document (same title, same day)",
        "sql": "select a.id, b.id, a.title from meeting_notes a join meeting_notes b on a.id < b.id and "
               "lower(a.title) = lower(b.title) and (a.starts_at at time zone 'Asia/Dubai')::date = "
               "(b.starts_at at time zone 'Asia/Dubai')::date where length(a.file_id) < 25 and "
               "a.event_id not like '%%#s%%' and b.event_id not like '%%#s%%' and b.created_at > now() - interval '3 days'",
    },
    {
        "key": "notice_for_closed_card",
        "what": "A notification about a card that is already sent, done or cancelled",
        "sql": "select n.id, left(n.title,80), t.status from notifications n join tasks t on n.target_type='task' and "
               "n.target_id=t.id::text where n.state in ('unread','read','snoozed') and t.status in "
               "('done','sent','cancelled','rejected','failed')",
        "fix": "update notifications n set state='dismissed' from tasks t where n.target_type='task' and "
               "n.target_id=t.id::text and n.state in ('unread','read','snoozed') and t.status in "
               "('done','sent','cancelled','rejected','failed') returning n.id",
    },
    {
        "key": "same_contact_two_sales_deals_sister_brands",
        "what": "One contact has open sales deals under two sister brands (Sensa / Sky Vision / FilmSpoke)",
        "owner": {"title": "{who}: open under two brands",
                  "body": "{who} has open opportunities {deals} under {brands}. If it is one job, close one of them; "
                          "if they are two jobs, nothing to do."},
        "sql": "select lower(contact_email) who, array_agg(id) deals, array_agg(company) brands from crm_projects "
               "where stage in ('Opportunity','Quote') and coalesce(contact_email,'')<>'' and company in "
               "('Sensa','Sky Vision','FilmSpoke') group by 1 having count(distinct company) > 1",
    },
    {
        "key": "unanswered_after_our_reply",
        "what": "An 'Unanswered' notice on a deal whose latest email is ours",
        "sql": "select n.id, left(n.title,80) from notifications n join crm_projects p on n.target_type='deal' and "
               "n.target_id=p.id::text where n.state in ('unread','read','snoozed') and n.title like 'Unanswered%%' and "
               "(select max(e->>'ts') from jsonb_array_elements(p.history) e where e->>'event' like 'email_out%%') > "
               "coalesce((select max(e->>'ts') from jsonb_array_elements(p.history) e where e->>'event'='email_in'),'')",
        "fix": "update notifications n set state='dismissed' from crm_projects p where n.target_type='deal' and "
               "n.target_id=p.id::text and n.state in ('unread','read','snoozed') and n.title like 'Unanswered%%' and "
               "(select max(e->>'ts') from jsonb_array_elements(p.history) e where e->>'event' like 'email_out%%') > "
               "coalesce((select max(e->>'ts') from jsonb_array_elements(p.history) e where e->>'event'='email_in'),'') "
               "returning n.id",
    },
    {
        "key": "double_chase",
        "what": "One person has more than one open automatic chase",
        "sql": f"select lower(request->'inquiry'->>'email') who, count(*), array_agg(id) from tasks "
               f"where status in {OPEN} and (coalesce(request->>'followup','') in ('chase','checkin','followup',"
               f"'revive') or request->>'lead_chase'='true') group by 1 having count(*)>1",
    },
    {
        "key": "retired_silence_chase",
        "what": "Keys of the retired silence-chase list exist again (something is still arming it)",
        "sql": "select key from settings where key like 'lead_fu:%%' and value is not null and value::text <> 'null'",
        "fix": "delete from settings where key like 'lead_fu:%%' returning key",
    },
    {
        "key": "card_deal_company_mismatch",
        "what": "A card filed under one company points at another company's deal",
        "sql": "select t.id, c.name, p.company, p.id from tasks t join crm_projects p on p.id=t.deal_id join "
               "companies c on c.id=t.company_id where t.status in " + OPEN + " and p.company <> c.name and "
               "not (c.name='Sensa Productions' and p.company='Sensa')",
    },
    {
        "key": "email_to_departed_or_unqualified",
        "what": "An open email card is addressed to someone who has left their company or is marked not qualified",
        "sql": f"select t.id, t.request->'inquiry'->>'email', m.lead_status, m.classification from tasks t join "
               f"crm_master m on lower(m.email)=lower(t.request->'inquiry'->>'email') where t.status in {OPEN} "
               f"and t.kind in ('email_reply','email_draft') and (m.lead_status='left-company' or "
               f"m.classification='not_qualified')",
    },
    {
        "key": "stalled_sales_deal",
        "what": "An open sales deal on auto with no follow-up date, no open card, and our last email over 14 days ago",
        "owner": {"deal": "id",
                  "title": "{title}: nothing planned",
                  "body": "No chase is set and our last email was over two weeks ago. Open it and set the next chase, "
                          "or move it to Dormant or Lost."},
        "sql": f"select p.id, p.title from crm_projects p where p.automation='auto' and p.next_followup is null "
               f"and p.stage in ('Opportunity','Quote') and not exists (select 1 from tasks t where t.deal_id=p.id "
               f"and t.status in {OPEN}) and (select max(e->>'ts') from jsonb_array_elements(p.history) e where "
               f"e->>'event' like 'email_out%%') < (now()-interval '14 days')::text and not exists (select 1 from "
               f"jsonb_array_elements(p.history) e where e->>'event'='chase_stopped')",
    },
    {
        "key": "opportunity_from_stale_enquiry",
        "what": "An open opportunity opened in the last 14 days from an enquiry over 30 days old",
        "owner": {"deal": "id",
                  "title": "{title}: opened from an old enquiry",
                  "body": "This opportunity was opened recently, but the person first wrote to us over a month ago. "
                          "If it is a live job, nothing to do (dismiss this). If it was opened by mistake, close it."},
        "sql": "select p.id, p.title from crm_projects p where p.created_at > now()-interval '14 days' and "
               "p.stage not in ('Lost','Rejected','Completed','Dormant') and coalesce(p.contact_email,'')<>'' and (select "
               "min(h->>'ts') from crm_master m, jsonb_array_elements(m.history) h where lower(m.email)="
               "lower(p.contact_email)) < (p.created_at - interval '30 days')::text",
    },
    {
        "key": "email_card_waiting_a_week",
        "what": "An email card has waited for approval for over 7 days",
        "sql": "select id, kind, company_id, created_at::date from tasks where status='awaiting_approval' and "
               "kind in ('email_reply','email_draft') and created_at < now()-interval '7 days'",
    },
    {
        "key": "same_email_two_open_cards",
        "what": "The same inbound email has two open cards",
        "sql": f"select request->>'mail_ref', count(*), array_agg(id) from tasks where "
               f"coalesce(request->>'mail_ref','')<>'' and status in {OPEN} group by 1 having count(*)>1",
    },
    {
        "key": "reminder_fired_after_close",
        "what": "In the last 2 days a Cortex reminder fired on a deal that was already closed",
        "sql": "select r.id, r.title from reminders r join crm_projects p on r.target_type='deal' and "
               "p.id::text=r.target_id where r.status='fired' and coalesce(r.created_by,'') like 'cortex%%' and "
               "r.due_at > now()-interval '2 days' and exists (select 1 from jsonb_array_elements(p.history) e "
               "where e->>'event'='stage_change' and e->>'text' ~ '-> (Lost|Rejected|Completed|Dormant)$' and "
               "(e->>'ts')::timestamptz < r.due_at)",
    },
]


def run(fix: bool = False) -> dict:
    """Run every check. Returns {checked_at, findings: {key: {what, rows, fixed}}}; saves it in setting
    `invariants:last` and raises ONE notification when anything is left for a person to look at."""
    out = {"checked_at": datetime.now(timezone.utc).isoformat(), "findings": {}}
    for c in CHECKS:
        try:
            rows = db.query(c["sql"])
        except Exception as e:  # noqa: BLE001 - one broken check never stops the others
            out["findings"][c["key"]] = {"what": c["what"], "error": f"{type(e).__name__}: {str(e)[:200]}"}
            continue
        if not rows:
            continue
        f = {"what": c["what"], "rows": [{k: (str(v) if v is not None else None) for k, v in r.items()}
                                         for r in rows[:25]], "count": len(rows), "fixed": 0}
        if fix and c.get("fix"):
            try:
                if re.match(r"^[a-z_]+\.[a-z_]+$", str(c["fix"])):   # a repair written in code, given the rows
                    import importlib
                    mod, fn = str(c["fix"]).split(".")
                    f["fixed"] = len(getattr(importlib.import_module(f"cortex.{mod}"), fn)(rows) or [])
                else:
                    f["fixed"] = len(db.query(c["fix"]) or [])
            except Exception as e:  # noqa: BLE001
                f["fix_error"] = f"{type(e).__name__}: {str(e)[:200]}"
        out["findings"][c["key"]] = f
    db.setting_set("invariants:last", out)
    if fix:            # the nightly run: log it, and tell HIM only what he can act on (owner, 18 Oct 2026)
        _log(out)
        try:
            _owner_notices(out)
        except Exception as e:  # noqa: BLE001
            print(f"[invariants] owner notices: {type(e).__name__}: {e}", flush=True)
    return out


# WHO SEES WHAT (owner, 18 Oct 2026: "I can't really understand from the information it's giving me what is going
# on. Is there any real point showing it if I can't do anything based on it?"). The single "Health check: 4 to look
# at" card listed every finding in our own words. Now:
#  - a check with an `owner` block raises ONE plain notice PER ROW (per deal), saying what is wrong and what to do,
#    linked to the opportunity; it clears itself when the row stops appearing;
#  - everything else goes to `health_log` only (no notice): repairs are ours, not his;
#  - REPEATS ARE ROOT CAUSES: `repeats()` lists any fault that showed up on 3+ of the last 7 days. That list is read at
#    the start of every Cortex session and fixed at the source (`python -m cortex.invariants repeats`).

def _fault(c: dict, f: dict) -> int:
    """How much of a finding is a FAULT: a sweep's real changes, else every row found."""
    if f.get("error"):
        return 1
    return int(f.get("fixed") or 0) if c.get("sweep") else int(f.get("count") or 0)


def _log(out: dict) -> None:
    from psycopg.types.json import Json
    with db.connect() as c:
        c.execute(_MIGRATE)
    day = out["checked_at"][:10]
    for c in CHECKS:
        f = out["findings"].get(c["key"])
        if not f:
            continue
        db.execute("insert into health_log (day, key, found, fixed, sample) values (%s,%s,%s,%s,%s) on conflict "
                   "(day, key) do update set found=excluded.found, fixed=excluded.fixed, sample=excluded.sample",
                   (day, c["key"], _fault(c, f), int(f.get("fixed") or 0),
                    Json({"what": c["what"], "rows": (f.get("rows") or [])[:5], "error": f.get("error")})))


class _Blank(dict):
    def __missing__(self, k):
        return ""


def owner_lines(c: dict, rows: list) -> list:
    """The plain notices a check raises: [(dedup_key, title, body, deal_id)]."""
    o = c.get("owner") or {}
    out = []
    for r in rows or []:
        vals = _Blank({k: ("" if v is None else str(v)) for k, v in r.items()})
        deal = vals.get(o.get("deal") or "") or None
        ident = deal or vals.get("who") or vals.get("id") or ""
        out.append((f"health:{c['key']}:{ident}", o["title"].format_map(vals)[:150],
                    o["body"].format_map(vals)[:600], int(deal) if str(deal or "").isdigit() else None))
    return out


def notice_company(deal) -> int | None:
    """The company a health notice belongs to (owner, 1 Dec 2026: "how did this end up in Tabscanner?"). Every notice
    used to be raised with NO company, and a no-company notice shows under every company filter, so a Sensa deal's
    "nothing planned" sat in the Tabscanner Inbox. A notice about a deal is filed under that deal's company; a
    notice about no deal stays company-wide."""
    if not str(deal or "").isdigit():
        return None
    from . import crm
    p = db.one("select company from crm_projects where id=%s", (int(deal),))
    if not p or not p.get("company"):
        return None
    co = db.one("select id from companies where name=%s or lower(name)=lower(%s) or slug=lower(%s) order by id limit 1",
                (crm._org(p["company"]), p["company"], p["company"]))
    return (co or {}).get("id")


def _owner_notices(out: dict) -> None:
    from . import notifications
    live = set()
    for c in CHECKS:
        if not c.get("owner"):
            continue
        f = out["findings"].get(c["key"]) or {}
        rows = f.get("rows") or []
        if c.get("fix") and f.get("fixed"):
            rows = db.query(c["sql"])          # what is LEFT after the repair is what he is told about
        for key, title, body, deal in owner_lines(c, rows):
            live.add(key)
            # DISMISSED STAYS DISMISSED (26 Oct 2026): he dismissed "opened from an old enquiry" on deal 179 four
            # mornings running and it came back each time. The same notice returns only when what it says changed.
            _last = db.one("select state, title, body from notifications where dedup_key=%s order by id desc limit 1",
                           (key,))
            if _last and _last["state"] == "dismissed" and (_last.get("title"), _last.get("body") or "") == (title, body):
                continue
            notifications.notify(title, body, priority="normal", category="approval",
                                 company_id=notice_company(deal),
                                 target_type="deal" if deal else None, target_id=deal, dedup_key=key)
    # a notice whose problem has gone clears itself; the old one-card summaries go too
    for n in db.query("select id, dedup_key from notifications where state in ('unread','read','snoozed') and "
                      "(dedup_key like 'health:%%' or dedup_key like 'invariants:%%')"):
        if n["dedup_key"] not in live:
            db.execute("update notifications set state='dismissed' where id=%s", (n["id"],))


def repeats(days: int = 7, min_days: int = 3) -> list:
    """Faults that keep coming back: the root-cause list (read at the start of every Cortex session)."""
    with db.connect() as c:
        c.execute(_MIGRATE)
    return db.query("select key, count(*) days, sum(found) total, max(day) last, "
                    "(array_agg(sample order by day desc))[1] sample from health_log "
                    "where day > current_date - %s and found > 0 group by key having count(*) >= %s "
                    "order by count(*) desc, sum(found) desc", (int(days), int(min_days)))


_last = 0.0


def maybe_run() -> None:
    """Engine-loop hook: once a day after 01:00 UTC (05:00 Dubai), with the safe repairs on."""
    global _last
    if time.time() - _last < 600:
        return
    _last = time.time()
    now = datetime.now(timezone.utc)
    if now.hour < 1:
        return
    done = (db.setting_get("invariants:last") or {}).get("checked_at") or ""
    if done[:10] == now.date().isoformat():
        return
    print(f"[invariants] {sum(1 for _ in run(fix=True)['findings'])} finding(s)", flush=True)


if __name__ == "__main__":
    if "repeats" in sys.argv:
        rs = repeats()
        for r in rs:
            print(f"- {r['key']}: on {r['days']} of the last 7 days ({r['total']} in all, last {r['last']}): "
                  f"{(r['sample'] or {}).get('what')}")
            for row in ((r["sample"] or {}).get("rows") or [])[:3]:
                print("    ", row)
        print("no repeating faults" if not rs else f"{len(rs)} repeating fault(s): fix each at the source")
        sys.exit(0)
    res = run(fix="--fix" in sys.argv)
    for k, v in res["findings"].items():
        print(f"- {k}: {v.get('count', 0)} found, {v.get('fixed', 0)} fixed {v.get('error') or ''}")
        for r in v.get("rows", [])[:5]:
            print("    ", r)
    if not res["findings"]:
        print("all clear")
