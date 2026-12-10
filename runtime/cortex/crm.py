"""CRM — ONE source of truth: the `crm_master` table.

Every legitimate inbound inquiry, Cortex-wide and for any company, is upserted here (deduped by email),
tagged to its company via `organisation`, with the inquiry kept as a `note` and a full `history` log of
every interaction (enquiry received, reply sent, correction, etc.). There is no other contacts table.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Json

from . import config, db, stages

# company slug -> the Organisation label used in crm_master (matches the imported master sheet)
ORG = {"tabscanner": "Tabscanner", "sensa": "Sensa", "skyvision": "Sky Vision",
       "filmspoke": "FilmSpoke", "snaprewards": "Snap Rewards", "flixton": "Flixton Manor"}

# ---- Organisation de-dup: a shared CUSTOM email domain implies the same org. Free/shared providers do NOT. ----
FREE_EMAIL = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.co.in", "yahoo.fr", "yahoo.de", "ymail.com",
    "rocketmail.com", "hotmail.com", "hotmail.co.uk", "hotmail.fr", "outlook.com", "live.com", "live.co.uk", "msn.com",
    "icloud.com", "me.com", "mac.com", "aol.com", "protonmail.com", "proton.me", "gmx.com", "gmx.net", "gmx.de",
    "mail.com", "mail.ru", "yandex.com", "yandex.ru", "qq.com", "163.com", "126.com", "sina.com", "foxmail.com",
    "zoho.com", "fastmail.com", "hey.com", "rediffmail.com", "web.de", "t-online.de", "orange.fr", "free.fr",
    "btinternet.com", "comcast.net", "sbcglobal.net", "verizon.net", "att.net", "cox.net", "sky.com",
    "virginmedia.com", "emirates.net.ae", "eim.ae", "etisalat.ae", "du.ae",
}
# your own brands/entities — a group containing one is flagged and never auto-merged.
OWN_BRAND_TOKENS = ("sensa", "sky vision", "skyvision", "filmspoke", "tabscanner", "snap rewards", "snaprewards",
                    "three digital", "3 digital")
_LEGAL = re.compile(r"\b(l\.?l\.?c\.?|ltd|limited|fz-?llc|fzco|fze|fz|llp|inc|corp|co|plc|pjsc|psc|est|gen|general|"
                    r"trading|holdings?|group)\b")


def _basename(s: str) -> str:
    """Normalised name with parentheticals + legal suffixes stripped, so 'Emaar Entertainment' == 'Emaar Entertainment LLC'."""
    s = re.sub(r"\(.*?\)", "", (s or "").lower())
    return re.sub(r"[^a-z0-9]", "", _LEGAL.sub("", s))


def _is_own_brand(name: str) -> bool:
    n = (name or "").lower()
    return any(t in n for t in OWN_BRAND_TOKENS)


def ensure_merge_schema() -> None:
    with db.connect() as c:
        c.execute("create table if not exists account_merges("
                  "id bigserial primary key, winner_id bigint, reason text, "
                  "reversed boolean not null default false, created_at timestamptz not null default now())")
        c.execute("create table if not exists account_merge_log("
                  "id bigserial primary key, merge_id bigint references account_merges(id), "
                  "action text, crm_id bigint, before jsonb)")


def account_dupe_groups() -> list[dict]:
    """Domain-based duplicate-organisation candidates: a non-free email domain shared by 2+ accounts. Each group =
    {domain, accounts[{id,name,contacts,deals,own_brand}], own_brand, auto_safe, size}. auto_safe = exactly 2
    accounts, no own-brand, and identical base names (legal suffix / parenthetical stripped)."""
    from collections import defaultdict
    dmap: dict[str, set] = defaultdict(set)
    for r in db.query("select lower(split_part(email,'@',2)) d, account_id aid from crm_master "
                      "where account_id is not null and position('@' in email) > 0"):
        d = r["d"]
        if d and "." in d and d not in FREE_EMAIL:
            dmap[d].add(r["aid"])
    groups = []
    for d, aids in dmap.items():
        if len(aids) < 2:
            continue
        accts = db.query(
            "select a.id, a.name, (select count(*) from crm_master m where m.account_id=a.id) contacts, "
            "(select count(*) from crm_projects p where p.account_id=a.id) deals "
            "from crm_accounts a where a.id = any(%s) order by 3 desc, id", (list(aids),))
        for a in accts:
            a["own_brand"] = _is_own_brand(a["name"])
        any_own = any(a["own_brand"] for a in accts)
        bases = {_basename(a["name"]) for a in accts}
        auto_safe = len(accts) == 2 and not any_own and len(bases) == 1 and "" not in bases
        groups.append({"domain": d, "accounts": accts, "own_brand": any_own, "auto_safe": auto_safe, "size": len(accts)})
    groups.sort(key=lambda g: (not g["auto_safe"], g["own_brand"], -g["size"], g["domain"]))
    return groups


def merge_accounts(winner_id: int, loser_ids: list[int], reason: str = "") -> dict:
    """Merge loser accounts into the winner: carry over every non-empty field, move all contacts + deals, then
    delete the losers. Reversible via account_merge_log (see reverse_account_merge). Returns a summary."""
    ensure_merge_schema()
    winner_id = int(winner_id)
    loser_ids = [int(x) for x in loser_ids if int(x) != winner_id]
    if not loser_ids:
        return {"merged": 0}
    conn = psycopg.connect(config.require("DATABASE_URL"), row_factory=dict_row, autocommit=False)
    try:
        w = conn.execute("select * from crm_accounts where id=%s", (winner_id,)).fetchone()
        if not w:
            return {"error": "winner not found"}
        mid = conn.execute("insert into account_merges(winner_id, reason) values (%s,%s) returning id",
                           (winner_id, reason)).fetchone()["id"]
        conn.execute("insert into account_merge_log(merge_id,action,crm_id,before) values (%s,'winner_enriched',%s,%s)",
                     (mid, winner_id, Json({k: w.get(k) for k in ("domain", "website", "phone", "note")}
                                           | {"history": w.get("history")})))
        losers = conn.execute("select * from crm_accounts where id = any(%s)", (loser_ids,)).fetchall()
        carry = {}
        for f in ("domain", "website", "phone", "note"):
            if not (w.get(f) or "").strip():
                for l in losers:
                    if (l.get(f) or "").strip():
                        carry[f] = l[f]; break
        hist = list(w.get("history") or [])
        for l in losers:
            hist += list(l.get("history") or [])
        hist.append({"event": "merge", "text": "merged: " + ", ".join(l["name"] for l in losers)})
        conn.execute("update crm_accounts set domain=%s, website=%s, phone=%s, note=%s, history=%s where id=%s",
                     (carry.get("domain", w.get("domain")), carry.get("website", w.get("website")),
                      carry.get("phone", w.get("phone")), carry.get("note", w.get("note")), Json(hist), winner_id))
        cm = dm = 0
        for l in losers:
            for r in conn.execute("select id from crm_master where account_id=%s", (l["id"],)).fetchall():
                conn.execute("insert into account_merge_log(merge_id,action,crm_id,before) values (%s,'contact_moved',%s,%s)",
                             (mid, r["id"], Json({"account_id": l["id"]}))); cm += 1
            conn.execute("update crm_master set account_id=%s, updated_at=now() where account_id=%s", (winner_id, l["id"]))
            for r in conn.execute("select id from crm_projects where account_id=%s", (l["id"],)).fetchall():
                conn.execute("insert into account_merge_log(merge_id,action,crm_id,before) values (%s,'deal_moved',%s,%s)",
                             (mid, r["id"], Json({"account_id": l["id"]}))); dm += 1
            conn.execute("update crm_projects set account_id=%s where account_id=%s", (winner_id, l["id"]))
            row = {"id": l["id"], "name": l["name"], "domain": l.get("domain"), "website": l.get("website"),
                   "phone": l.get("phone"), "note": l.get("note"), "history": l.get("history"),
                   "created_at": l["created_at"].isoformat() if l.get("created_at") else None, "company": l.get("company")}
            conn.execute("insert into account_merge_log(merge_id,action,crm_id,before) values (%s,'acct_deleted',%s,%s)",
                         (mid, l["id"], Json(row)))
            conn.execute("delete from crm_accounts where id=%s", (l["id"],))
        conn.commit()
        return {"merge_id": mid, "winner_id": winner_id, "removed": len(losers), "contacts_moved": cm, "deals_moved": dm}
    finally:
        conn.close()


def reverse_account_merge(merge_id: int) -> dict:
    """Undo a merge_accounts() call exactly: re-create the deleted accounts, move contacts + deals back, restore
    the winner's carried-over fields."""
    conn = psycopg.connect(config.require("DATABASE_URL"), row_factory=dict_row, autocommit=False)
    try:
        log = conn.execute("select * from account_merge_log where merge_id=%s order by id", (merge_id,)).fetchall()
        for r in (x for x in log if x["action"] == "acct_deleted"):
            b = r["before"]
            conn.execute("insert into crm_accounts (id,name,domain,website,phone,note,history,created_at,company) "
                         "values (%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict (id) do nothing",
                         (b["id"], b["name"], b.get("domain"), b.get("website"), b.get("phone"), b.get("note"),
                          Json(b.get("history") or []), b.get("created_at"), b.get("company")))
        for r in (x for x in log if x["action"] == "contact_moved"):
            conn.execute("update crm_master set account_id=%s, updated_at=now() where id=%s", (r["before"]["account_id"], r["crm_id"]))
        for r in (x for x in log if x["action"] == "deal_moved"):
            conn.execute("update crm_projects set account_id=%s where id=%s", (r["before"]["account_id"], r["crm_id"]))
        for r in (x for x in log if x["action"] == "winner_enriched"):
            b = r["before"]
            conn.execute("update crm_accounts set domain=%s, website=%s, phone=%s, note=%s, history=%s where id=%s",
                         (b.get("domain"), b.get("website"), b.get("phone"), b.get("note"), Json(b.get("history") or []), r["crm_id"]))
        conn.execute("update account_merges set reversed=true where id=%s", (merge_id,))
        conn.commit()
        return {"reversed": merge_id}
    finally:
        conn.close()

# inbound-email classifications that become CRM contacts (mirrors engine._INBOX_CRM; duplicated here to
# avoid a circular import). A contact's structured `classification` field is one of these, or null.
# "client" = is_client=true (someone who has been a client at some point — sticky); it wins over any guess.
CLASSIFICATIONS = ["client", "lead", "partner", "support", "freelancer", "vendor", "recruitment", "not_qualified"]
# scrape-derived HISTORICAL labels (Sensa email-history merge). NOT assigned by the inbound classifier,
# but valid to set by hand and to filter on. Kept distinct from the hard is_client flag.
PAST_CLASSIFICATIONS = ["past_client", "past_opportunity"]
ALL_CLASSIFICATIONS = CLASSIFICATIONS + PAST_CLASSIFICATIONS


def set_classification(email: str, classification: str | None) -> dict | None:
    """Set or clear a contact's structured classification. Returns the updated row (None if no such contact
    or an invalid value)."""
    cl = (classification or "").strip().lower() or None
    if cl and cl not in ALL_CLASSIFICATIONS:
        return None
    return db.execute("update crm_master set classification=%s, updated_at=now() "
                      "where lower(email)=lower(%s) returning *", (cl, email))

_MIGRATE = """
alter table crm_master add column if not exists note text;
alter table crm_master add column if not exists history jsonb not null default '[]'::jsonb;
alter table crm_master add column if not exists updated_at timestamptz not null default now();
alter table crm_master add column if not exists newsletter_opt_out boolean not null default false;
alter table crm_master add column if not exists newsletter_bounced boolean not null default false;
alter table crm_master add column if not exists waitlist boolean not null default false;
alter table crm_master add column if not exists classification text;
alter table crm_master add column if not exists market text;
alter table crm_master add column if not exists quote_sent boolean not null default false;
alter table crm_master add column if not exists do_not_market jsonb not null default '[]'::jsonb;
"""


def ensure_schema() -> None:
    with db.connect() as c:
        c.execute(_MIGRATE)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _org(company: str | None) -> str:
    return ORG.get((company or "").lower(), (company or "").title())


# Anyone listed on the deal itself is its contact, not only the primary in contact_email. Before 13 Sep 2026 a
# secondary contact on a deal with no organisation (Muhanad Aouameh, Sheraa deal 118) got a card with no deal.
_ON_DEAL_CONTACTS = ("exists (select 1 from jsonb_array_elements(coalesce(contacts, '[]'::jsonb)) dc "
                     "where lower(dc->>'email') = lower(%s))")


def open_deal_for_email(email: str, company: str | None) -> dict | None:
    """The sender's most recent ACTIVE deal for one of our businesses — via their account, or via the
    deal's own contact_email (a deal created before its client had an account row still resolves), so an
    inbound email can be routed as PROJECT correspondence with the deal on the card. None = no active deal."""
    if not email:
        return None
    email = email.strip()
    c = db.one("select account_id from crm_master where lower(email)=lower(%s)", (email,))
    acc = (c or {}).get("account_id")
    return db.one("select id, title, stage, company, value from crm_projects "
                  f"where (lower(contact_email)=lower(%s) or {_ON_DEAL_CONTACTS} "
                  "or (%s::int is not null and account_id=%s)) "
                  "and company=%s and stage not in " + stages.sql_list(stages.NO_CORRESPONDENCE) + " order by id desc limit 1",
                  (email, email, acc, acc, _org(company)))


def active_deals_for_email(email: str, company: str | None) -> list[dict]:
    """ALL of the sender's active deals for one of our businesses (newest first), matched via their
    account or the deal's own contact_email. More than one means the thread's project is ambiguous —
    the caller should present all of them rather than guess."""
    if not email:
        return []
    email = email.strip()
    c = db.one("select account_id from crm_master where lower(email)=lower(%s)", (email,))
    acc = (c or {}).get("account_id")
    return db.query("select id, title, stage, company, automation, followup_step, next_followup, note "
                    "from crm_projects "
                    f"where (lower(contact_email)=lower(%s) or {_ON_DEAL_CONTACTS} "
                    "or (%s::int is not null and account_id=%s)) "
                    "and company=%s and stage not in " + stages.sql_list(stages.NO_CORRESPONDENCE) + " order by id desc",
                    (email, email, acc, acc, _org(company)))


def open_deal_for_domain(email: str, company: str | None) -> dict | None:
    """Fallback when the exact sender isn't in the CRM: an ACTIVE deal whose account has ANY contact on the
    sender's corporate domain — a colleague mailing from the same client company is still project mail.
    Free/personal domains never match (a gmail.com sender proves nothing)."""
    domain = (email or "").strip().lower().split("@")[-1]
    if not domain or "." not in domain or domain in FREE_EMAIL:
        return None
    c = db.one("select account_id from crm_master where account_id is not null and "
               "lower(email) like %s limit 1", ("%@" + domain,))
    if not (c and c.get("account_id")):
        return None
    return db.one("select id, title, stage, company, value from crm_projects where account_id=%s and company=%s "
                  "and stage not in " + stages.sql_list(stages.NO_CORRESPONDENCE) + " order by id desc limit 1",
                  (c["account_id"], _org(company)))


class DealNeedsCompany(ValueError):
    """Raised when a deal/opportunity is created without one of YOUR businesses set."""


class DealNeedsContact(ValueError):
    """NO OPPORTUNITY WITHOUT A CONTACT (owner, 14 Oct 2026: "without a contact on an opportunity, it's pointless ...
    you shouldn't be able to save an opportunity without a contact"). Merck's Future Health Summit deal (161) was
    opened through Talk with no one on it, so approving its quotation could email nobody and nothing could chase it."""


def valid_contact(contact: dict | None) -> bool:
    """A designated contact: an email address, or a phone number (WhatsApp-only leads have no email)."""
    c = contact or {}
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", (c.get("email") or "").strip())) or \
        len(re.sub(r"\D", "", c.get("phone") or "")) >= 8


def _require_business(company: str | None) -> str:
    """A deal/opportunity MUST belong to one of YOUR businesses. Returns the canonical org name, else raises.
    Accepts a slug (sensa) or display name (Sensa); rejects empty, 'all', or any non-business (e.g. a client name)."""
    key = (company or "").strip().lower()
    valid = set(ORG) | {v.lower() for v in ORG.values()}
    if key not in valid:
        raise DealNeedsCompany(
            "An opportunity must be set to one of your businesses (Tabscanner, Sensa, Sky Vision, FilmSpoke "
            "or Snap Rewards). Pick a specific company, not 'All companies'.")
    return _org(company)


def _split_name(name: str) -> tuple[str, str]:
    parts = (name or "").strip().split()
    if not parts:
        return ("", "")
    return (parts[0], " ".join(parts[1:]))


def log_event(email: str, event: str, text: str = "", company: str | None = None) -> None:
    """Append one interaction to a contact's history in crm_master (matched by email)."""
    if not email:
        return
    ensure_schema()
    ev = {"ts": _now(), "event": event, "text": (text or "")[:1200]}
    db.execute("update crm_master set history = history || %s::jsonb, updated_at=now() "
               "where lower(email)=lower(%s)", (Json([ev]), email))


# ---------- per-company membership (the `organisation` tag) ----------

def set_membership(email: str, company_slug: str, on: bool) -> str | None:
    """Add or remove ONE company tag on a contact's `organisation` field. Touches only that single label;
    never clobbers the other tags. Returns the new organisation value (or None if the contact is missing)."""
    label = _org(company_slug)
    r = db.one("select id, organisation from crm_master where lower(email)=lower(%s) limit 1", (email,))
    if not r:
        return None
    parts = [p.strip() for p in (r.get("organisation") or "").split(",") if p.strip()]
    has = any(p.lower() == label.lower() for p in parts)
    if on and not has:
        parts.append(label)
    elif not on and has:
        parts = [p for p in parts if p.lower() != label.lower()]
    new = ", ".join(parts)
    db.execute("update crm_master set organisation=%s, updated_at=now() where id=%s", (new, r["id"]))
    return new


def contact_company_state(email: str | None = None, id: int | None = None) -> dict:
    """Per-company membership / subscriber / test-group state for a contact, across the LIVE companies list
    (a newly added company appears automatically). subscriber = member AND not globally opted out.
    Loads by id (emailless harvested contacts) or by email (the legacy book)."""
    if id is not None:
        r = db.one("select organisation, newsletter_opt_out, do_not_market, email from crm_master where id=%s", (id,))
    else:
        r = db.one("select organisation, newsletter_opt_out, do_not_market, email from crm_master "
                   "where lower(email)=lower(%s) limit 1", (email,))
    orgs = {p.strip().lower() for p in ((r.get("organisation") if r else "") or "").split(",") if p.strip()}
    opted_out = bool(r and r.get("newsletter_opt_out"))
    dnm = set((r.get("do_not_market") if r else None) or [])
    em = (r.get("email") if r else None) or email
    tg = {row["company_id"] for row in
          db.query("select company_id from newsletter_test_group where active and lower(email)=lower(%s)", (em,))} if em else set()
    comps = []
    # kind='owned' only: a PERSONAL company is never a marketing audience (standing rule - personal
    # contacts must be suppressed from every campaign).
    for c in db.query("select id, slug, name from companies where kind='owned' order by name"):
        member = _org(c["slug"]).lower() in orgs
        comps.append({"slug": c["slug"], "name": c["name"], "id": c["id"],
                      "member": member, "test_group": c["id"] in tg,
                      "subscriber": member and not opted_out, "do_not_market": c["slug"] in dnm})
    return {"opted_out": opted_out, "companies": comps}


def ensure_contact(email: str, company_slug: str, name: str | None = None, subscriber: bool = True) -> str | None:
    """Ensure a crm_master contact exists and is tagged to the company (subscriber-on by default). Used by
    the setup wizard when capturing a company's test group. Carries over existing fields, never clobbers."""
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        return None
    ensure_schema()
    if db.one("select id from crm_master where lower(email)=lower(%s) limit 1", (email,)):
        set_membership(email, company_slug, True)
        return email
    fn, ln = _split_name(name or "")
    db.execute("insert into crm_master (organisation, first_name, last_name, email, website, lead_source, "
               "newsletter_subscriber, newsletter_opt_out, lead_status, stage) "
               "values (%s,%s,%s,%s,%s,%s,'True',%s,%s,%s) on conflict (lower(email)) do nothing",
               (_org(company_slug), fn or None, ln or None, email, email.split("@")[-1], "test group",
                not subscriber, "New", "Engaged"))
    return email


def add_inquiry(inq: dict, company: str = "tabscanner") -> tuple[str, str | None]:
    """Upsert a legitimate inquiry into crm_master (dedup by email), with a note + history event.
    Returns (status, email). Works for ANY company via the `company` slug."""
    ensure_schema()
    email = (inq.get("email") or "").strip().lower()
    if not email:
        return ("skipped-no-email", None)
    name = (inq.get("name") or "").strip()
    msg = (inq.get("message") or inq.get("snippet") or "").strip()
    org = _org(company)
    ev = {"ts": _now(), "event": "enquiry", "text": msg[:1200]}
    existing = db.one("select id, organisation from crm_master where lower(email)=%s limit 1", (email,))
    if existing:
        # already a contact: record the new enquiry in history; make sure this company is on the tag
        cur = existing.get("organisation") or ""
        if org and org.lower() not in cur.lower():
            new_org = (cur + ", " + org).strip(", ") if cur else org
            db.execute("update crm_master set organisation=%s where id=%s", (new_org, existing["id"]))
        log_event(email, "enquiry", msg, company)
        return ("matched", email)
    fn, ln = _split_name(name)
    dom = email.split("@")[-1] if "@" in email else ""
    note = f"Website enquiry ({datetime.now(timezone.utc):%Y-%m-%d}): {msg}" if msg else "Website enquiry."
    # a genuine inbound enquiry (already past triage) = the contact has Engaged with us
    db.execute(
        "insert into crm_master (organisation, first_name, last_name, email, website, "
        "lead_source, lead_status, stage, note, history) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "on conflict (lower(email)) do nothing",
        (org, fn, ln, email, dom, "Website enquiry", "New", "Engaged", note, Json([ev])))
    return ("added", email)


def add_registration(reg: dict, company: str = "tabscanner",
                     source: str = "Tabscanner registrations", waitlist: bool = False) -> tuple[str, str | None]:
    """Upsert a website registration as an OPTED-IN newsletter subscriber (dedup by email).
    Registering on the site = newsletter opt-in -> newsletter_subscriber='True', newsletter_opt_out=false.
    `waitlist=True` also flags `waitlist` (never unsets it on an existing contact). Carries over (never
    clobbers) existing fields; just tags org/source/subscriber/waitlist and logs the event."""
    ensure_schema()
    email = (reg.get("email") or "").strip().lower()
    if not email:
        return ("skipped-no-email", None)
    first = (reg.get("first_name") or "").strip()
    last = (reg.get("last_name") or "").strip()
    name = (reg.get("name") or reg.get("full_name") or "").strip()
    if not first and not last and name:
        first, last = _split_name(name)
    company_name = (reg.get("company_name") or reg.get("company") or "").strip() or None
    phone = (reg.get("phone") or reg.get("phone_number") or "").strip() or None
    org = _org(company)
    dom = email.split("@")[-1] if "@" in email else None
    ev_text = (f"Joined the {org} waitlist." if waitlist
               else f"Registered on the {org} website (newsletter opt-in).")
    ev = {"ts": _now(), "event": "registration", "text": ev_text}
    existing = db.one("select id, organisation from crm_master where lower(email)=%s limit 1", (email,))
    if existing:
        cur = existing.get("organisation") or ""
        new_org = (cur + ", " + org).strip(", ") if (org and org.lower() not in cur.lower()) else (cur or org)
        db.execute(
            "update crm_master set organisation=%s, newsletter_subscriber='True', newsletter_opt_out=false, "
            "lead_source=coalesce(nullif(btrim(lead_source),''), %s), "
            "company_name=coalesce(company_name, %s), phone=coalesce(phone, %s), "
            "waitlist=(waitlist or %s), updated_at=now() where id=%s",
            (new_org, source, company_name, phone, bool(waitlist), existing["id"]))
        log_event(email, "registration", ev["text"], company)
        status = "matched"
    else:
        db.execute(
            "insert into crm_master (organisation, first_name, last_name, email, company_name, phone, website, "
            "lead_source, newsletter_subscriber, newsletter_opt_out, waitlist, lead_status, stage, history) "
            "values (%s,%s,%s,%s,%s,%s,%s,%s,'True',false,%s,%s,%s,%s) on conflict (lower(email)) do nothing",
            (org, first or None, last or None, email, company_name, phone, dom,
             source, bool(waitlist), "New", "Engaged", Json([ev])))
        status = "added"
    # Notify Rashad of registrations: ONE rolling card PER DAY (resets daily, so he sees exactly who
    # registered today) plus a phone push. Mirrors the inbound-classifier card; priority=normal so it
    # reaches the lock screen. Dedup_key carries the Dubai-local day (UAE = UTC+4, no DST).
    try:
        from . import notifications
        cid_row = db.one("select id from companies where slug=%s", (company,))
        day = (datetime.now(timezone.utc) + timedelta(hours=4)).strftime("%Y-%m-%d")
        who = (f"{first} {last}".strip() or name or email)
        label = "waitlist signup" if waitlist else "registration"
        body = f"{who} ({email})" + (f", {company_name}" if company_name else "") + f" → {org}"
        notifications.notify(
            f"New {org} {label}", body, priority="normal", category="registration",
            dedup_key=f"registration:{company}:{day}",
            company_id=(cid_row["id"] if cid_row else None),
            target_type="contact", target_id=email,
            item={"name": who, "email": email, "company_name": company_name})
    except Exception:  # noqa: BLE001 — notifying must never break the webhook
        pass
    return (status, email)


def add_inbound_contact(reg: dict, company: str, classification: str, stage: str = "Engaged",
                        source: str = "inbound email", newsletter: bool = False,
                        summary: str | None = None, market: str | None = None) -> tuple[str, str | None]:
    """Add/dedup a contact from an INBOUND email (someone emailed a catch-all inbox). Org-tagged, the
    classification logged in history, lead_source set. `newsletter` = is this inbound category eligible
    for the newsletter (leads/customers/partners yes; freelancers/vendors/applicants no). Because the
    audience is OPT-OUT, a NEW non-eligible contact is inserted newsletter_opt_out=true so it stays
    CRM-only. EXISTING contacts are never touched on this flag (preserve their real subscription status).
    `summary` = the email's gist (who/what), saved as the contact's note + logged to history; `market` = a
    sub-classification (industry/market). Both fill-if-blank, never clobber existing context."""
    ensure_schema()
    email = (reg.get("email") or "").strip().lower()
    if not email or "@" not in email:
        return ("skipped-no-email", None)
    name = (reg.get("name") or "").strip()
    first, last = _split_name(name) if name else ("", "")
    org = _org(company)
    note = (summary or "").strip() or None
    mkt = (market or "").strip() or None
    ev_text = f"Inbound email to {org}, classified as: {classification}." + (f" {note}" if note else "")
    ev = {"ts": _now(), "event": "inbound_email", "text": ev_text}
    existing = db.one("select id, organisation from crm_master where lower(email)=%s limit 1", (email,))
    if existing:
        cur = existing.get("organisation") or ""
        new_org = (cur + ", " + org).strip(", ") if (org and org.lower() not in cur.lower()) else (cur or org)
        db.execute("update crm_master set organisation=%s, "
                   "lead_source=coalesce(nullif(btrim(lead_source),''), %s), "
                   "classification=case when %s='client' or classification='client' then 'client' "
                   "                    else coalesce(classification, %s) end, "
                   "market=coalesce(nullif(btrim(market),''), %s), "
                   "note=coalesce(nullif(btrim(note),''), %s), updated_at=now() where id=%s",
                   (new_org, source, classification, classification, mkt, note, existing["id"]))
        log_event(email, "inbound_email", ev_text, company)
        return ("matched", email)
    db.execute(
        "insert into crm_master (organisation, first_name, last_name, email, website, lead_source, "
        "classification, market, note, newsletter_opt_out, lead_status, stage, history) "
        "values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict (lower(email)) do nothing",
        (org, first or None, last or None, email, email.split("@")[-1], source,
         classification, mkt, note, not newsletter, "New", stage, Json([ev])))
    try:    # grouped FYI info-card in the Inbox (one rolling card per company until dismissed)
        from . import notifications
        cid_row = db.one("select id from companies where slug=%s", (company,))
        notifications.notify(f"New {classification} captured", f"{name or email} ({classification}) → {org}",
                             priority="fyi", category="contact", dedup_key=f"inbound:{org}",
                             company_id=(cid_row["id"] if cid_row else None),
                             target_type="contact", target_id=email,
                             item={"name": name or email, "email": email, "cat": classification})
    except Exception:  # noqa: BLE001
        pass
    return ("added", email)


# ---- Phone-keyed capture (WhatsApp) --------------------------------------------------------------------
# crm_master is EMAIL-keyed (unique index on lower(email)) and add_inbound_contact refuses an email-less
# contact. WhatsApp gives a phone number and a push name, never an email — so inbound WhatsApp contacts match
# and insert on PHONE instead. The table already tolerates this: email is nullable and thousands of rows have
# none. We do NOT invent placeholder addresses (see feedback_no_llm_invented_facts); the row simply has no
# email until we learn one.

_PHONE_IDX = r"""
create index if not exists crm_master_phone9 on crm_master
  (right(regexp_replace(coalesce(phone,''), '\D', '', 'g'), 9));
"""
_phone_idx_done = False


def ensure_phone_index() -> None:
    global _phone_idx_done
    if _phone_idx_done:
        return
    try:
        with db.connect() as c:
            c.execute(_PHONE_IDX)
        _phone_idx_done = True
    except Exception:  # noqa: BLE001 — matching still works without the index, just slower
        pass


def phone_key(phone: str | None) -> str:
    """Last 9 digits — the comparable core of a number regardless of how it was written. Handles every format
    in the imported master sheet ('(845) 863-3689', '055 681 9428', '971 56 2570393', '+447911123456')."""
    d = re.sub(r"\D", "", phone or "")
    return d[-9:] if len(d) >= 9 else ""


def who_is(phone: str, display_name: str = "") -> dict:
    """WHO IS MESSAGING, out of what we already hold. Built because WhatsApp gives us a number and a
    display name and nothing else: Meta's Cloud API exposes no profile photo, so "do I know this person"
    has to be answered from our own records rather than from their avatar (owner, 7 Oct 2026).

    Every field is read, never inferred. An unknown number returns known=False and, ONLY when the display
    name is a distinctive full name, up to three EXACT name matches as possibles - never a first-name
    match, which on 33k contacts is noise, and never presented as the same person."""
    out: dict = {"known": False, "contact": None, "deals": [], "emailed": None, "name_matches": [],
                 "first_seen": None}
    c = find_by_phone(phone)
    if c:
        acct = db.one("select name from crm_accounts where id=%s", (c["account_id"],)) if c.get("account_id") else None
        name = " ".join(x for x in [(c.get("first_name") or "").strip(),
                                    (c.get("last_name") or "").strip()] if x).strip()
        out["contact"] = {
            "id": c["id"], "name": name, "email": c.get("email") or "",
            "job_title": c.get("job_title") or "",
            "company": (acct or {}).get("name") or c.get("company_name") or "",
            "organisation": c.get("organisation") or "", "stage": c.get("stage") or "",
            "classification": c.get("classification") or "", "is_client": bool(c.get("is_client")),
            "tier": c.get("tier") or "", "lead_source": c.get("lead_source") or "",
            "linkedin": c.get("linkedin") or "",
            "where": ", ".join(x for x in [c.get("city") or "", c.get("country") or ""] if x),
            "tags": [t for t in (c.get("tags") or []) if isinstance(t, str)][:6],
            "note": (c.get("note") or "")[:240]}
        # AN EMPTY EMAIL MATCHES EVERY DEAL THAT HAS NONE. WhatsApp contacts are deliberately email-less,
        # so `lower(coalesce(contact_email,'')) = lower('')` handed every card the same six deals
        # (caught in testing, 7 Oct 2026). Each clause is only applied when it has something to match.
        email = (c.get("email") or "").strip()
        if email or c.get("account_id"):
            where, args = [], []
            if email:
                where.append("lower(coalesce(contact_email,'')) = lower(%s)")
                args.append(email)
            if c.get("account_id"):
                where.append("account_id = %s")
                args.append(c["account_id"])
            out["deals"] = db.query(
                "select id, title, stage from crm_projects where " + " or ".join(where)
                + " order by id desc limit 6", tuple(args))
        # "YOU KNOW THEM" HAS TO MEAN MORE THAN "WE FILED THEM FROM THIS VERY MESSAGE". Every WhatsApp
        # enquiry creates its own contact, so a bare row proves nothing. It counts as known only when
        # there is substance behind it that this conversation did not put there.
        # The note is NOT evidence: `match_or_add_by_phone` writes the triage summary of this very message
        # into it, so counting it made every WhatsApp stranger read as a known contact.
        out["known"] = bool(email or c.get("account_id") or (c.get("company_name") or "").strip()
                            or out["deals"])
        out["first_seen"] = c["created_at"].isoformat() if c.get("created_at") else None
        if email:
            row = db.one("select max(created_at) as ts from tasks where status='done' "
                         "and kind in ('email_reply','email_draft') "
                         "and lower(coalesce(request->'inquiry'->>'email','')) = lower(%s)",
                         (email,))
            ts = (row or {}).get("ts")
            out["emailed"] = ts.isoformat() if ts else None
        return out
    # Not in the CRM by number. A FULL name we can match exactly is worth showing; anything less is not.
    nm = " ".join((display_name or "").split())
    if len(nm.split()) >= 2 and len(nm) >= 6 and not re.search(r"\d", nm):
        out["name_matches"] = db.query(
            "select id, trim(coalesce(first_name,'') || ' ' || coalesce(last_name,'')) as name, "
            "company_name, organisation, email from crm_master "
            "where lower(trim(coalesce(first_name,'') || ' ' || coalesce(last_name,''))) = lower(%s) "
            "order by id limit 3", (nm,))
    return out


def find_by_phone(phone: str) -> dict | None:
    """Find the ONE contact this number belongs to, or None. Deliberately refuses to guess.

    An exact full-digit match wins. Otherwise we fall back to the last-9 key (the only way to match the wildly
    inconsistent formats in the imported master sheet), but ONLY when it identifies exactly one contact.
    ~1,384 rows share a last-9 key with another row, and sampling shows these are SHARED COMPANY SWITCHBOARDS
    (nine different people behind one UK office line), not duplicate people. Attaching an inbound message to
    whichever of them sorted first would file it against the wrong human and corrupt their history, so an
    ambiguous key returns None and the caller creates a clean contact against the real mobile number."""
    key = phone_key(phone)
    if not key:
        return None
    ensure_phone_index()
    digits = re.sub(r"\D", "", phone or "")
    exact = db.query(
        "select * from crm_master "
        r"where regexp_replace(coalesce(phone,''), '\D', '', 'g') = %s order by id limit 2", (digits,))
    if len(exact) == 1:
        return exact[0]
    rows = db.query(
        "select * from crm_master "
        r"where right(regexp_replace(coalesce(phone,''), '\D', '', 'g'), 9) = %s "
        r"  and length(regexp_replace(coalesce(phone,''), '\D', '', 'g')) >= 9 "
        "order by id limit 2", (key,))
    return rows[0] if len(rows) == 1 else None


def log_event_id(row_id: int, event: str, text: str = "") -> None:
    """Append one interaction to a contact's history BY ID (log_event matches by email, which an email-less
    WhatsApp contact does not have)."""
    db.execute("update crm_master set history = coalesce(history,'[]'::jsonb) || %s::jsonb, updated_at=now() "
               "where id=%s", (Json([{"ts": _now(), "event": event, "text": text}]), row_id))


def match_or_add_by_phone(phone: str, name: str, company: str, source: str = "whatsapp",
                          summary: str | None = None, classification: str | None = None,
                          stage: str = "Engaged") -> tuple[str, dict | None]:
    """Match an inbound WhatsApp contact on phone, else create one. FILL-IF-BLANK ONLY — never overwrites an
    existing name, note, org or classification (see feedback_never_delete_data_without_checking). Returns
    (status, row) where status is matched | added | skipped-no-phone."""
    ensure_schema()
    p = (phone or "").strip()
    if not phone_key(p):
        return ("skipped-no-phone", None)
    org = _org(company)
    # WhatsApp shows an UNSAVED contact's NUMBER where a name would go, so what arrives as `name` is very
    # often the phone number itself. That must never land in first_name/last_name — a nameless contact is
    # far better than one called "+971 58". We learn the real name later, from the conversation.
    clean_name = "" if (not name or phone_key(name)) else name.strip()
    first, last = _split_name(clean_name) if clean_name else ("", "")
    note = (summary or "").strip() or None
    ev_text = f"Inbound WhatsApp to {org}." + (f" {note}" if note else "")
    existing = find_by_phone(p)
    if existing:
        cur = existing.get("organisation") or ""
        new_org = (cur + ", " + org).strip(", ") if (org and org.lower() not in cur.lower()) else (cur or org)
        row = db.execute(
            "update crm_master set organisation=%s, "
            "first_name=coalesce(nullif(btrim(first_name),''), %s), "
            "last_name=coalesce(nullif(btrim(last_name),''), %s), "
            "lead_source=coalesce(nullif(btrim(lead_source),''), %s), "
            "classification=coalesce(classification, %s), "
            "note=coalesce(nullif(btrim(note),''), %s), updated_at=now() where id=%s returning *",
            (new_org, first or None, last or None, source, classification, note, existing["id"]))
        log_event_id(existing["id"], "inbound_whatsapp", ev_text)
        return ("matched", row)
    row = db.execute(
        "insert into crm_master (organisation, first_name, last_name, phone, lead_source, classification, "
        "note, newsletter_opt_out, lead_status, stage, history) "
        "values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning *",
        (org, first or None, last or None, p, source, classification, note, True, "New", stage,
         Json([{"ts": _now(), "event": "inbound_whatsapp", "text": ev_text}])))
    try:    # same rolling FYI card the email path drops, so a new WhatsApp contact is visible in the Inbox
        from . import notifications
        cid_row = db.one("select id from companies where slug=%s", (company,))
        notifications.notify("New WhatsApp contact captured", f"{clean_name or p} -> {org}",
                             priority="fyi", category="contact", dedup_key=f"inbound_wa:{org}",
                             company_id=(cid_row["id"] if cid_row else None),
                             item={"name": clean_name or p, "phone": p, "cat": classification or "enquiry"})
    except Exception:  # noqa: BLE001
        pass
    return ("added", row)


_MIGRATE_DEALS = """
alter table crm_projects add column if not exists contacts jsonb not null default '[]'::jsonb;
alter table crm_projects add column if not exists account_id bigint;
alter table crm_master add column if not exists account_id bigint;
create table if not exists crm_accounts (
  id bigserial primary key, name text not null, domain text, website text, phone text,
  note text, history jsonb not null default '[]'::jsonb, created_at timestamptz default now());
alter table crm_accounts add column if not exists company text;
-- opportunity follow-up automation (Cortex system-wide; cadence is config, never code)
alter table crm_projects add column if not exists automation text;             -- 'auto' | 'manual' | null(off)
alter table crm_projects add column if not exists followup_step int not null default 0;
alter table crm_projects add column if not exists next_followup timestamptz;    -- when the next auto follow-up fires
alter table crm_projects add column if not exists cadence jsonb;               -- per-opportunity override of the company cadence
alter table crm_projects add column if not exists starred boolean not null default false;  -- owner's "about to close" flag
alter table crm_projects add column if not exists starred_at timestamptz;
alter table tasks add column if not exists deal_id bigint;                     -- link a reminder/follow-up card to an opportunity
"""


def ensure_deal_schema() -> None:
    with db.connect() as c:
        c.execute(_MIGRATE_DEALS)


def _name_of(email: str) -> str:
    c = db.one("select first_name, last_name from crm_master where lower(email)=lower(%s)", (email,))
    return " ".join(((c.get("first_name") or "") + " " + (c.get("last_name") or "")).split()) if c else ""


def add_deal_phone_contact(deal_id: int, name: str, phone: str, role: str = "", primary: bool = False) -> dict | None:
    """A person with a number and no email (a WhatsApp contact card) on the deal, by name and number, the same shape a
    WhatsApp-born deal carries. Also matched or added in the CRM by phone. Primary when the deal has nobody else."""
    if not phone_key(phone or ""):
        return None
    d = db.one("select id, company, contact_email, contacts from crm_projects where id=%s", (int(deal_id),))
    if not d:
        return None
    contacts = list(d.get("contacts") or [])
    if any(phone_key(str(c.get("phone") or "")) == phone_key(phone) for c in contacts):
        return d
    first = not (d.get("contact_email") or any(c.get("email") or c.get("phone") for c in contacts))
    contacts.append({"name": (name or phone).strip(), "email": "", "phone": phone.strip(), "role": role or "",
                     "primary": bool(primary or first)})
    db.execute("update crm_projects set contacts=%s, updated_at=now(), history = history || %s::jsonb where id=%s",
               (Json(contacts), Json([{"ts": _now(), "event": "contact_added",
                                       "text": f"{name or phone} ({phone}) added to the deal" + (" as primary" if first else "")}]),
                int(deal_id)))
    try:
        match_or_add_by_phone(phone, name or "", d.get("company") or "", source="owner")
    except Exception:  # noqa: BLE001
        pass
    return db.one("select * from crm_projects where id=%s", (int(deal_id),))


def add_deal_contact(deal_id: int, email: str, role: str = "", primary: bool = False) -> dict | None:
    """Attach a contact to a deal (primary or secondary). One primary is always kept; mirrored to contact_email."""
    ensure_deal_schema()
    p = db.one("select contacts, contact_email from crm_projects where id=%s", (deal_id,))
    if not p:
        return None
    email = (email or "").strip().lower()
    lst = [c for c in (p.get("contacts") or []) if (c.get("email") or "").lower() != email]
    if primary:
        for c in lst:
            c["primary"] = False
    lst.append({"email": email, "name": _name_of(email), "role": role or "", "primary": bool(primary)})
    if not any(c.get("primary") for c in lst):
        lst[0]["primary"] = True
    prim = next((c["email"] for c in lst if c.get("primary")), email)
    db.execute("update crm_projects set contacts=%s::jsonb, contact_email=%s, updated_at=now() where id=%s",
               (Json(lst), prim, deal_id))
    log_event(email, "deal_linked", f"Linked to deal: {db.one('select title from crm_projects where id=%s',(deal_id,))['title']}")
    ensure_deal_account(deal_id, prim)
    try:
        from . import obligations
        obligations.on_contact_added(deal_id)
        obligations.on_deal_for_contact(email)
    except Exception:  # noqa: BLE001
        pass
    return db.one("select * from crm_projects where id=%s", (deal_id,))


def ensure_deal_account(deal_id: int, email: str | None = None) -> int | None:
    """A deal is always filed under its client ORGANISATION (owner, 13 Sep 2026). Only auto_opportunity used to
    set one, so ECBD deal 100 (created by hand) had a contact and no organisation: the deal page showed nobody,
    and a colleague mailing from ecbd.gov.ae would not have matched it. Now whenever a deal has a contact and
    no organisation: the contact's own organisation wins; else one already on that email domain (by domain,
    then by a colleague already filed there); else a new one named from the contact's company, or the domain.
    The contact is filed under it too if they had none. Free-mail and our own domains prove nothing and are
    left alone. Never replaces an organisation already set. Fail-soft: a filing hiccup never blocks the deal."""
    try:
        p = db.one("select account_id, contact_email from crm_projects where id=%s", (deal_id,))
        if not p or p.get("account_id"):
            return (p or {}).get("account_id")
        email = (email or p.get("contact_email") or "").strip().lower()
        if "@" not in email:
            return None
        c = db.one("select account_id, company_name from crm_master where lower(email)=%s", (email,)) or {}
        aid = c.get("account_id")
        if not aid:
            domain = email.split("@")[-1]
            from . import pipeline
            if "." not in domain or domain in FREE_EMAIL or domain in pipeline._own_domains():
                return None
            a = (db.one("select id from crm_accounts where lower(domain)=%s order by id limit 1", (domain,))
                 or db.one("select account_id as id from crm_master where account_id is not null and "
                           "lower(email) like %s group by account_id order by count(*) desc limit 1",
                           ("%@" + domain,)))
            if a:
                aid = a["id"]
            else:
                name = (c.get("company_name") or "").strip() or domain.split(".")[0].title()
                if _is_own_brand(name):
                    return None
                aid = get_or_create_account(name, domain)
            link_account(aid, email=email)
        db.execute("update crm_projects set account_id=%s, updated_at=now(), "
                   "history = coalesce(history, '[]'::jsonb) || %s::jsonb "
                   "where id=%s and account_id is null",
                   (aid, Json([{"ts": _now(), "event": "organisation_linked",
                                "text": f"Filed under {(db.one('select name from crm_accounts where id=%s', (aid,)) or {}).get('name', aid)}"
                                        f" (from {email})"}]), deal_id))
        return aid
    except Exception as ex:  # noqa: BLE001
        print(f"[crm] ensure_deal_account({deal_id}) failed: {ex}")
        return None


class LastContact(ValueError):
    """An opportunity always keeps one contact (owner, 14 Oct 2026)."""


def remove_deal_contact(deal_id: int, email: str, by: str = "owner") -> dict | None:
    """TAKE A PERSON OFF AN OPPORTUNITY (owner, 21 Oct 2026, Sheraa SEF'27: the Gambit agency people were copied on
    every email and there was no way to take them off). Off the deal's contacts AND marked 'left' (pinned) in its
    who's-who list, so neither "everyone on a deal stays copied" nor a later email reading puts them back. The CRM
    record is untouched; only the link to this opportunity goes. The last contact cannot be removed."""
    p = db.one("select contacts from crm_projects where id=%s", (deal_id,))
    if not p:
        return None
    email = (email or "").strip().lower()
    lst = [c for c in (p.get("contacts") or []) if (c.get("email") or "").lower() != email]
    if not lst and (p.get("contacts") or []):
        raise LastContact("An opportunity keeps at least one contact; add the new contact first, then remove this one.")
    try:
        from . import cast as _cast
        c = _cast.get(deal_id)
        for t in c.get("their") or []:
            if t.get("email") == email:
                t.update({"role": "left", "pinned": True, "why": f"removed from the opportunity by {by}", "at": _now()})
        c["log"] = (c.get("log") or []) + [{"at": _now(), "what": f"{email} removed by {by}"}]
        db.execute("update crm_projects set cast_list=%s where id=%s", (Json(c), deal_id))
    except Exception as _ce:  # noqa: BLE001
        print(f"[crm] remove contact cast {deal_id}: {type(_ce).__name__}: {_ce}", flush=True)
    db.execute("update crm_projects set history = history || %s::jsonb where id=%s",
               (Json([{"ts": _now(), "event": "contact_removed", "text": f"{email} taken off this opportunity ({by})."}]),
                deal_id))
    if lst and not any(c.get("primary") for c in lst):
        lst[0]["primary"] = True
    prim = next((c["email"] for c in lst if c.get("primary")), None)
    db.execute("update crm_projects set contacts=%s::jsonb, contact_email=%s, updated_at=now() where id=%s",
               (Json(lst), prim, deal_id))
    return db.one("select * from crm_projects where id=%s", (deal_id,))


def set_deal_primary(deal_id: int, email: str) -> dict | None:
    p = db.one("select contacts from crm_projects where id=%s", (deal_id,))
    if not p:
        return None
    email = (email or "").strip().lower()
    lst = p.get("contacts") or []
    for c in lst:
        c["primary"] = (c.get("email") or "").lower() == email
    db.execute("update crm_projects set contacts=%s::jsonb, contact_email=%s, updated_at=now() where id=%s",
               (Json(lst), email, deal_id))
    return db.one("select * from crm_projects where id=%s", (deal_id,))


# ---- Anchor harvest = read an anchor's engagers (commenters/reactors) into crm_master. Reads + CRM write
#      only; outward actions stay with outreach-linkedin-sequences. Keyed on the LinkedIn profile URL
#      (email is usually empty for harvested leads). Never overwrites existing fields.

def _norm_linkedin(url):
    """Normalise a profile URL: strip query + trailing slash but PRESERVE CASE (member-id '/in/ACoAA…' URLs
    are case-sensitive and break if lowercased; vanity URLs are already lowercase). Dedupe is case-insensitive
    via lower() in the query. Requires /in/."""
    u = (url or "").strip().split("?")[0].rstrip("/")
    return u if "/in/" in u.lower() else ""


def upsert_anchor_lead(lead: dict, persona: str, region: str, anchor: str, company: str = "filmspoke",
                       segment: str | None = None, audience: str | None = None,
                       platform: str | None = None) -> str:
    """Upsert one harvested anchor lead into crm_master, keyed on the LinkedIn URL. On a re-capture it appends
    a provenance object to history + unions tags and NEVER overwrites a field. Returns inserted|updated|skipped.
    The buyer is STAMPED with its source anchor's segment / audience / platform so the CRM can cleanly separate
    targeted-marketer leads from wide business-owner leads, and one platform's leads from another's."""
    ensure_schema()
    url = _norm_linkedin(lead.get("linkedin"))
    if not url:
        return "skipped"
    prov = {"at": _now(), "anchor": anchor, "persona": persona, "post": lead.get("post", ""),
            "platform": (platform or "linkedin"), "segment": segment, "audience": audience,
            "engagement": (lead.get("engagement") or "")[:600]}
    tags = ["anchor-harvest", f"anchor:{anchor}"[:80]]
    if platform:
        tags.append(f"platform:{platform.lower()}"[:40])
    if segment:
        tags.append(f"segment:{segment.lower()}"[:60])
    if audience:
        tags.append(f"audience:{audience.lower()}"[:60])
    if lead.get("type"):
        tags.append(f"type:{lead['type']}")
    if lead.get("classification"):          # classified at ingest -> already scored
        tags.append("scored")
    existing = db.one("select id, tags from crm_master where lower(linkedin)=lower(%s)", (url,))
    if existing:
        merged = sorted(set(existing.get("tags") or []) | set(tags))
        db.execute("update crm_master set history = history || %s::jsonb, tags = %s::jsonb, updated_at=now() "
                   "where id=%s", (Json([prov]), Json(merged), existing["id"]))
        return "updated"
    fn, ln = _split_name(lead.get("name") or "")
    note = (lead.get("engagement") or "").strip()
    if lead.get("post"):
        note = (note + f"  [post: {lead['post']}]").strip()
    cls = lead.get("classification")
    tier = str(lead["score"]) if lead.get("score") is not None else None
    db.execute(
        "insert into crm_master (organisation, first_name, last_name, job_title, linkedin, location, country, "
        "city, lead_status, lead_source, stage, classification, tier, note, tags, history) "
        "values (%s,%s,%s,%s,%s,%s,%s,%s,'new',%s,'Cold',%s,%s,%s,%s::jsonb,%s::jsonb)",
        (_org(company), fn or None, ln or None, lead.get("headline"), url, lead.get("location"),
         lead.get("country"), lead.get("city"),
         f"{_org(company)} LinkedIn Anchor - {persona} ({region})", cls, tier, note or None,
         Json(sorted(set(tags))), Json([prov])))
    return "inserted"


def record_anchor_stats(company_id: int, anchor: str, post: str, engagers: int, buyers: int,
                        vendors: int, scores: list, segment: str | None = None, audience: str | None = None,
                        platform: str | None = None, fresh: bool = False) -> None:
    """Record one post's harvest outcome onto the anchor's grade row (the per-anchor HIT-RATE, captured BEFORE
    any vendor drop). fresh=True on the FIRST post of a fresh harvest of this anchor OVERWRITES the row (so a
    re-harvest in rotation REPLACES last time's numbers, never inflates); subsequent posts of the same run
    accumulate. Also stamps the anchor's segment / audience / platform."""
    db.execute("""create table if not exists social_anchors (
        id bigserial primary key, company_id int, name text, posts int default 0, engagers int default 0,
        buyers int default 0, vendors int default 0, sum_score numeric default 0, last_post text,
        last_harvest timestamptz, segment text, audience text, platform text,
        created_at timestamptz default now(), unique(company_id, name))""")
    for col in ("segment", "audience", "platform"):
        db.execute(f"alter table social_anchors add column if not exists {col} text")
    s = float(sum(x for x in scores if isinstance(x, (int, float)))) if scores else 0.0
    if fresh:                       # first post of this run -> REPLACE the anchor's numbers (rotation-safe)
        db.execute("""insert into social_anchors (company_id, name, posts, engagers, buyers, vendors, sum_score,
            last_post, last_harvest, segment, audience, platform)
            values (%s,%s,1,%s,%s,%s,%s,%s,now(),%s,%s,%s)
            on conflict (company_id, name) do update set
              posts=1, engagers=excluded.engagers, buyers=excluded.buyers, vendors=excluded.vendors,
              sum_score=excluded.sum_score, last_post=excluded.last_post, last_harvest=now(),
              segment=excluded.segment, audience=excluded.audience, platform=excluded.platform""",
            (company_id, anchor, engagers, buyers, vendors, s, post, segment, audience, platform))
    else:                           # later posts of the same run -> accumulate onto this run's row
        db.execute("""insert into social_anchors (company_id, name, posts, engagers, buyers, vendors, sum_score,
            last_post, last_harvest, segment, audience, platform)
            values (%s,%s,1,%s,%s,%s,%s,%s,now(),%s,%s,%s)
            on conflict (company_id, name) do update set
              posts=social_anchors.posts+1,
              engagers=social_anchors.engagers+excluded.engagers,
              buyers=social_anchors.buyers+excluded.buyers,
              vendors=social_anchors.vendors+excluded.vendors,
              sum_score=social_anchors.sum_score+excluded.sum_score,
              last_post=excluded.last_post, last_harvest=now(),
              segment=coalesce(excluded.segment, social_anchors.segment),
              audience=coalesce(excluded.audience, social_anchors.audience),
              platform=coalesce(excluded.platform, social_anchors.platform)""",
            (company_id, anchor, engagers, buyers, vendors, s, post, segment, audience, platform))


# ---- Deals = the full lifecycle in crm_projects. Forecast stages show on the Opportunities screen;
#      won/ongoing stages show on the Projects screen. Crossing 'Booked' promotes an opportunity to a project.
FORECAST_STAGES = ["Opportunity", "Quote"]
WON_STAGES = ["Booked", "Production", "Recurring", "Delivered", "Final Payment", "Close & review", "Nurture", "Completed"]
COMPLETED_STAGE = "Completed"   # ended, no relationship loop (owner, 30 Aug): SILENT by design
# money still collectible = these stages only; Close & review onward means payment is in (owner flow)
OUTSTANDING_STAGES = ["Booked", "Production", "Recurring", "Delivered", "Final Payment"]
NURTURE_STAGE = "Nurture"       # project done, paid and reviewed -> quarterly keep-warm forever (owner, 30 Aug)
LOST_STAGE = "Lost"                                    # pitched but didn't win — exits both screens
DORMANT_STAGE = "Dormant"       # sequence exhausted, resting — never dead; revivable any time
REJECTED_STAGE = "Rejected"     # WE turned it down: it did not qualify (owner, 19 Nov 2026). Lost = they said no.
DEAL_STAGES = FORECAST_STAGES + WON_STAGES + [DORMANT_STAGE, LOST_STAGE, REJECTED_STAGE]   # 'Recurring' = ongoing/repeat won work
PROJECT_STAGES = DEAL_STAGES   # back-compat alias (any valid deal stage)

# Contact status = the relationship ladder ONLY (deals carry Opportunity/Quote — kept off contacts to avoid
# the same word meaning two things). is_client is a separate flag set when a linked deal is won.
CONTACT_STAGES = ["Cold", "Contacted", "Engaged", "Qualified", "Not interested", "Dormant/dead"]


def set_contact_stage(email: str, stage: str) -> dict | None:
    """Move a contact along the relationship ladder; logs the change on their history."""
    c = db.one("select id, stage from crm_master where lower(email)=lower(%s)", (email,))
    if not c:
        return None
    db.execute("update crm_master set stage=%s, updated_at=now() where id=%s", (stage, c["id"]))
    log_event(email, "status_change", f"{c.get('stage')} -> {stage}")
    return db.one("select * from crm_master where lower(email)=lower(%s)", (email,))


def set_newsletter_opt_out(email: str, on: bool) -> dict | None:
    """Flag/unflag a contact as newsletter opt-out. Default is opted-IN (everyone is sent the
    newsletter) unless this is true. Single source of truth for newsletter consent."""
    ensure_schema()
    c = db.one("select id from crm_master where lower(email)=lower(%s)", (email,))
    if not c:
        return None
    db.execute("update crm_master set newsletter_opt_out=%s, updated_at=now() where id=%s", (bool(on), c["id"]))
    log_event(email, "newsletter_opt_out", "Opted out of newsletter" if on else "Newsletter opt-out removed (re-subscribed)")
    return db.one("select * from crm_master where lower(email)=lower(%s)", (email,))


ALL_COMPANY_SLUGS = ["tabscanner", "sensa", "skyvision", "filmspoke", "snaprewards"]


def set_do_not_market(email: str, company: str | None, on: bool) -> dict | None:
    """DO NOT MARKET, PER COMPANY. `do_not_market` is a list of company SLUGS the contact is suppressed for
    (off ALL outbound marketing for that company: newsletter + Instantly + automation; a manual 1:1 reply is
    still fine). `company` = one slug (per-company) or ''/None/'all' (across EVERY company). on=add, off=remove."""
    ensure_schema()
    c = db.one("select id, do_not_market from crm_master where lower(email)=lower(%s)", (email,))
    if not c:
        return None
    cur = set(c["do_not_market"] or [])
    targets = set(ALL_COMPANY_SLUGS) if (not company or company in ("all", "")) else {company}
    cur = (cur | targets) if on else (cur - targets)
    db.execute("update crm_master set do_not_market=%s, updated_at=now() where id=%s", (Json(sorted(cur)), c["id"]))
    scope = "ALL companies" if (not company or company == "all") else company
    log_event(email, "do_not_market", f"Do-not-market {'ON' if on else 'removed'} for {scope}")
    return db.one("select * from crm_master where lower(email)=lower(%s)", (email,))


def set_newsletter_bounced(email: str, on: bool) -> dict | None:
    """Flag/unflag a contact's email as a NEWSLETTER hard-bounce (dead address). Distinct from
    newsletter_opt_out (chose to leave) and from Instantly's 'Bounced' status (cold-campaign channel).
    A bounced address is NEVER sent a newsletter again until cleared."""
    ensure_schema()
    c = db.one("select id from crm_master where lower(email)=lower(%s)", (email,))
    if not c:
        return None
    db.execute("update crm_master set newsletter_bounced=%s, updated_at=now() where id=%s", (bool(on), c["id"]))
    log_event(email, "newsletter_bounced", "Newsletter hard-bounced (suppressed)" if on else "Newsletter bounce cleared")
    return db.one("select * from crm_master where lower(email)=lower(%s)", (email,))


def add_contact_note(email: str, note: str) -> dict | None:
    if not db.one("select 1 from crm_master where lower(email)=lower(%s)", (email,)):
        return None
    log_event(email, "note", note)
    return db.one("select * from crm_master where lower(email)=lower(%s)", (email,))


def add_project_note(project_id: int, note: str, by: str = "") -> dict | None:
    """A note a PERSON adds on the deal page. Filed as `context` (owner, 13 Oct 2026: "sometimes the drafts are not
    right because there's been a phone call or a WhatsApp Cortex doesn't have"): every draft on the deal reads every
    context note in full. As a plain `note` it sat among Cortex's own bookkeeping notes and fell out of the last-12
    timeline window on a busy deal."""
    p = db.one("select * from crm_projects where id=%s", (project_id,))
    if not p:
        return None
    ev = {"ts": _now(), "event": "context", "text": (note or "")[:3000], **({"by": by} if by else {})}
    db.execute("update crm_projects set history = history || %s::jsonb, updated_at=now() where id=%s",
               (Json([ev]), project_id))
    if p.get("contact_email"):
        log_event(p["contact_email"], "note", f"[{p['title']}] {note}")
    try:                                   # his word on who's who is PINNED (cast.py): "copy Balazs", "Gino leads this"
        from . import cast
        cast.read_async(int(project_id), note, kind="note", source=f"note by {by or 'owner'}", pin=True)
    except Exception as e:  # noqa: BLE001
        print(f"[cast] note on deal {project_id}: {type(e).__name__}: {e}", flush=True)
    try:                                   # his word changes the NEXT-STEPS LIST (done, dismissed, added, a new date)
        from . import nextsteps
        nextsteps.observe(int(project_id), "note", note, by=by or "owner")
    except Exception as e:  # noqa: BLE001
        print(f"[nextsteps] note on deal {project_id}: {type(e).__name__}: {e}", flush=True)
    try:                                   # a call or WhatsApp he logged moves the next personal touch (touch.py)
        from . import touch
        touch.on_note(project_id, note)
    except Exception as e:  # noqa: BLE001
        print(f"[touch] note on deal {project_id}: {type(e).__name__}: {e}", flush=True)
    try:                                   # and redirects the deal: the waiting email, or the quotation it decides
        from . import engine
        engine.note_redirect(project_id, note)
    except Exception as e:  # noqa: BLE001
        print(f"[note-redirect] deal {project_id}: {type(e).__name__}: {e}", flush=True)
    return db.one("select * from crm_projects where id=%s", (project_id,))


# ---------- payment terms + lifecycle patterns (owner playbook, 2026-08-30) ----------
# Terms are STRUCTURED DATA from the signed approval (e.g. the quotation's 70/30). CODE computes every
# invoice amount from terms x deal value - a model never produces a payable figure.

def ensure_terms_column() -> None:
    with db.connect() as c:
        c.execute("alter table crm_projects add column if not exists payment_terms jsonb")


def set_deal_terms(deal_id: int, splits: list) -> dict | None:
    """splits = [{"pct": 70, "due": "on approval"}, {"pct": 30, "due": "on delivery"}] (pct sums ~100)."""
    ensure_terms_column()
    total = sum(float(x.get("pct") or 0) for x in splits)
    if not 99 <= total <= 101:
        raise ValueError(f"terms must sum to 100% (got {total})")
    db.execute("update crm_projects set payment_terms=%s, updated_at=now() where id=%s",
               (Json({"splits": splits}), deal_id))
    return db.one("select * from crm_projects where id=%s", (deal_id,))


def _invoice_amount(p: dict, pct: float) -> str:
    """Code-stamped amount line for an invoice prep card; empty when the deal has no value set."""
    try:
        v = float(p.get("value") or 0)
        if v > 0:
            return f"{p.get('currency') or 'AED'} {round(v * pct / 100):,} ({pct:g}% of {p.get('currency') or 'AED'} {round(v):,} per the signed terms)"
    except Exception:  # noqa: BLE001
        pass
    return f"{pct:g}% per the signed terms (deal value not set - fill the amount from the signed quotation)"


DECISION_CADENCE = {   # quote/proposal sent -> awaiting their decision (day 3 / 7 / 14, then normal flow)
    "skip_weekends": True,
    "steps": [
        {"after_days": 3, "repeat": 1, "action": "chase"},
        {"after_days": 4, "repeat": 1, "action": "chase"},
        {"after_days": 7, "repeat": 1, "action": "chase"},
        {"after_days": 14, "repeat": 2, "action": "checkin"},
        {"after_days": 90, "repeat": 2, "action": "revive"},
    ],
}

CLOSING_CADENCE = {   # quotation with them AND they have engaged with it: push for the decision (owner, 1 Oct 2026)
    # "once we've got close to closing a deal, the follow-ups seem to slow down". The decision cadence lengthened
    # its gaps (3/4/7/14 days) exactly when the client was weighing the quote. Gaps here are WORKING days and
    # never grow while they are deciding: every 2 for ~2 weeks, then twice a week, then weekly. Any reply from them
    # restarts it at the top. A company tunes it with `closing_cadence` on its profile.
    "name": "closing",
    "skip_weekends": True,
    "working_days": True,
    # OWNER, 13 Oct 2026: "once we've submitted a quote or proposal ... we must find out whether they received it at
    # least, almost the next day or at the very latest the day after ... then five days or something, once a week ...
    # we won't let people go until they respond ... every two weeks." Step 0 is the RECEIPT CHECK and only runs when
    # the deal enters Quote (the submission); a reply from them restarts at step 1 (they have it).
    # OWNER, 19 Oct 2026: "it's too slow ... they need pushing a little bit harder". The first two weeks after a
    # quote are the push: a chase every 2 to 3 working days, then weekly, then every two weeks.
    # OWNER, 5 Nov 2026 (XPLOR #190): "if we've not heard from them within even 1 or 2 days, follow up to check they've
    # received it and that it's being considered, then 2 days later, 2 days later". Receipt check the next working day,
    # then every 2 working days for about three weeks, then weekly, then every two weeks until they answer.
    "steps": [
        {"after_days": 1, "repeat": 1, "action": "chase"},       # did you receive it, is it being considered?
        {"after_days": 2, "repeat": 7, "action": "chase"},       # every 2 working days, about three weeks
        {"after_days": 5, "repeat": 8, "action": "chase"},       # then weekly, about two months
        {"after_days": 10, "repeat": 26, "action": "checkin"},   # then every two weeks until they answer
    ],
}

# A FORMAL TENDER OR RFP UNDER EVALUATION stays weekly (owner, 19 Oct 2026: chasing a procurement panel every two
# days can count against us). Same receipt check, then weekly, then every two weeks.
TENDER_CLOSING_CADENCE = {
    "name": "closing", "tender": True, "skip_weekends": True, "working_days": True,
    "steps": [
        {"after_days": 1, "repeat": 1, "action": "chase"},
        {"after_days": 5, "repeat": 8, "action": "chase"},
        {"after_days": 10, "repeat": 26, "action": "checkin"},
    ],
}
_TENDER_WORDS = re.compile(r"\b(?:RFP|RFQ|tender|request for (?:proposal|quotation))\b", re.I)


def is_formal_tender(p: dict) -> bool:
    """A PORTAL TENDER: a tender circular is on the deal (`_track_tender`). Nothing else (owner, 5 Nov 2026: XPLOR #190
    emailed us a "Request for Proposal" directly and was put on the weekly tender rhythm by its subject line; "it didn't
    come through a tender portal"). An emailed RFP, brief or tender word in a title is an ordinary opportunity."""
    return any(h.get("event") == "tender" for h in (p.get("history") or []))


def closing_cadence_for(p: dict) -> dict:
    """The closing rhythm for THIS deal: weekly for a formal tender, the push otherwise (profile overrides kept)."""
    if is_formal_tender(p):
        try:
            from . import profile, store
            co = store.get_company_by_slug(_slug_for_org(p.get("company")))
            cad = (profile.get(co["id"]) or {}).get("tender_closing_cadence") if co else None
            if cad and cad.get("steps"):
                return {"name": "closing", "tender": True, **cad}
        except Exception:  # noqa: BLE001
            pass
        return TENDER_CLOSING_CADENCE
    return get_closing_cadence(p.get("company"))


def restart_after_quote(deal_id: int) -> bool:
    """A QUOTATION OR PROPOSAL WENT OUT: the closing rhythm starts again from its RECEIPT CHECK (owner, 19 Oct 2026, DSO
    #148: their reply that morning had set the deal to step 1, so the quote's receipt check was cancelled as 'too
    soon' and nothing went for 8 days). The next send-driven clock (touch_followups) then counts from step 0."""
    p = db.one("select * from crm_projects where id=%s", (int(deal_id),))
    if not p or p.get("automation") != "auto" or p.get("stage") not in ("Opportunity", "Quote"):
        return False
    if ((p.get("cadence") or {}).get("name") if isinstance(p.get("cadence"), dict) else None) == "owner":
        return False                      # his own rhythm for this deal stands
    db.execute("update crm_projects set cadence=%s, followup_step=0, updated_at=now() where id=%s",
               (Json(closing_cadence_for(p)), int(deal_id)))
    return True

RESTART_CADENCE = {   # a PARKED/paused project being restarted: patient, never salesy (owner, 30 Aug -
    # "that's almost like an aggressive sales follow-up, which is wrong"). The client already bought;
    # we are waiting on their readiness, not chasing a decision.
    "skip_weekends": True,
    "steps": [
        {"after_days": 21, "repeat": 1, "action": "checkin"},   # three weeks after the restart touch
        {"after_days": 30, "repeat": 1, "action": "checkin"},   # then monthly
        {"after_days": 60, "repeat": 2, "action": "checkin"},   # then every two months, twice
    ],
}

RECURRING_CADENCE = {  # ongoing/retainer client: quarterly relationship check-in, forever (loops)
    "skip_weekends": True,
    "steps": [{"after_days": 90, "repeat": 1, "action": "checkin"}],
}

# FIRST DELIVERY -> FINAL PAYMENT (owner, 10 Dec 2026): "whenever Cortex sees an email go out, usually with a WeTransfer
# link on first delivery of any project, it needs to draft an email from [Ayresh] ... we require final payment on
# approval before releasing any unwatermarked files ... followed up every 3 or 4 days". Step 0 is the notice, drafted
# as soon as the engine sees it; then a reminder every 3 working days until the deal leaves delivery (Close & review,
# Completed, or the Paid button: engine.final_payment_received). This cadence REPLACES the deal's won-work check-ins
# and the pro forma's 8/15/22-day payment reminders while it runs, so the client is never chased twice.
FINAL_PAYMENT_CADENCE = {
    "name": "final_payment", "skip_weekends": True, "working_days": True,
    "steps": [{"after_days": 0, "repeat": 1, "action": "final_notice"},
              {"after_days": 3, "repeat": 20, "action": "final_payment"}],
}
FIRST_DELIVERY_STAGES = ("Booked", "Production", "Delivered")   # Final Payment already has its own chase
_FIRST_DELIVERY_LINK = re.compile(r"https?://(?:[\w-]+\.)*(?:wetransfer\.com|we\.tl)/\S+", re.I)


def final_payment_active(deal_id) -> bool:
    p = db.one("select automation, cadence from crm_projects where id=%s", (int(deal_id),)) or {}
    return p.get("automation") == "auto" and (p.get("cadence") or {}).get("name") == "final_payment"


def arm_final_payment(deal_id: int, why: str) -> bool:
    """Put a project onto the final-payment clock, once per deal. Moves it to Delivered first (that raises the balance
    pro forma card), then sets the cadence and fires the notice on the next engine cycle. The behaviour is ON for a
    company only while its finance-chasing skill carries the FIRST DELIVERY PAYMENT rule (logic lives in the skill)."""
    p = db.one("select * from crm_projects where id=%s", (int(deal_id),))
    if not p or p.get("stage") not in FIRST_DELIVERY_STAGES or p.get("automation") == "manual":
        return False
    if any(h.get("event") == "final_payment_chase" for h in (p.get("history") or [])):
        return False                                 # first delivery only: a second WeTransfer is a revision
    co = db.one("select id from companies where lower(slug)=lower(%s) or lower(name)=lower(%s)",
                (_slug_for_org(p.get("company")) or "", p.get("company") or ""))
    if not co:
        return False
    sk = db.one("select rules from skills where company_id=%s and skill_key='finance-chasing'", (co["id"],)) or {}
    if not any(str(r).startswith("FIRST DELIVERY PAYMENT") for r in (sk.get("rules") or [])):
        return False
    if p.get("stage") != "Delivered":
        set_project_stage(int(deal_id), "Delivered", actor="cortex", reason=why)
    db.execute("update crm_projects set automation='auto', cadence=%s, followup_step=0, next_followup=now(), "
               "updated_at=now(), history = history || %s::jsonb where id=%s",
               (Json(FINAL_PAYMENT_CADENCE),
                Json([{"ts": _now(), "event": "final_payment_chase",
                       "text": f"First delivery: {why}. Final-payment notice drafted now, then a reminder every 3 "
                               "working days until payment is received (Paid button, or the deal moves on)."}]),
                int(deal_id)))
    db.execute("update reminders set status='cancelled' where target_type='deal' and target_id=%s and "
               "status in ('pending','snoozed') and created_by like 'cortex%%' and "
               "(title ilike 'Payment follow-up%%' or title ilike 'Payment ESCALATION%%')", (str(int(deal_id)),))
    return True


def _stage_patterns(p: dict, old: str, new: str) -> None:
    """The lifecycle playbook, fired on stage changes. Every outward step is still a drafted card the
    owner approves; this only arms the right clocks with code-stamped dates and amounts."""
    from . import reminders, store
    ensure_terms_column()
    did, cid = p["id"], None
    try:
        co = db.one("select id from companies where name=%s", (_org(p.get("company")),))
        cid = (co or {}).get("id")
    except Exception:  # noqa: BLE001
        pass
    terms = ((p.get("payment_terms") or {}).get("splits")) or []
    now = datetime.now(timezone.utc)
    if new == "Booked":
        adv = next((x for x in terms if "approval" in (x.get("due") or "").lower()
                    or "advance" in (x.get("due") or "").lower() or "booking" in (x.get("due") or "").lower()),
                   terms[0] if terms else None)
        try:      # confirming a SIGNED quotation issues the stage-1 pro forma itself: never a twin card
            from . import proforma as _pf
            if any(int(x.get("stage") or 0) == 1 for x in _pf.for_deal(did)):
                adv = None
        except Exception:  # noqa: BLE001
            pass
        if adv:
            try:
                sk = (store.get_skill_by_key(cid, "finance-quote-to-invoice")
                      or store.get_skill_by_key(cid, "sales-quotation")) if cid else None
                if sk:
                    store.create_card(cid, sk["id"], "content", {
                        "brief": (f"ISSUE THE ADVANCE INVOICE for '{p['title']}' (deal {did}): "
                                  + _invoice_amount(p, float(adv.get("pct") or 0)) +
                                  ". Due " + (adv.get("due") or "on approval") + " per the signed terms. "
                                  "Approving this card issues the pro forma invoice for this stage against "
                                  "the signed quotation; the payment follow-up clock starts when its email "
                                  "is sent."),
                        "title": f"Advance invoice: {p['title']}", "deal_id": did, "invoice_pct": adv.get("pct"),
                        "prep_action": "proforma", "proforma_stage": "first"}, deal_id=did)
            except Exception:  # noqa: BLE001
                pass
    if new in ("Delivered", "Final Payment"):
        bal = next((x for x in reversed(terms) if "deliver" in (x.get("due") or "").lower()
                    or "final" in (x.get("due") or "").lower() or "completion" in (x.get("due") or "").lower()),
                   terms[-1] if terms else None)
        try:   # the final-stage pro forma already issued: no card to issue it again (audit step 2e)
            from . import proforma as _pf
            if bal and terms and any(int(x.get("stage") or 0) == len(terms) for x in _pf.for_deal(did)):
                bal = None      # the final stage (the last split of the signed terms) is already invoiced
        except Exception:  # noqa: BLE001
            pass
        if bal and old not in ("Delivered", "Final Payment"):
            try:
                sk = (store.get_skill_by_key(cid, "finance-quote-to-invoice")
                      or store.get_skill_by_key(cid, "sales-quotation")) if cid else None
                if sk:
                    store.create_card(cid, sk["id"], "content", {
                        "brief": (f"ISSUE THE BALANCE INVOICE for '{p['title']}' (deal {did}): "
                                  + _invoice_amount(p, float(bal.get("pct") or 0)) +
                                  ". Due " + (bal.get("due") or "on delivery") + " per the signed terms. "
                                  "Approving this card issues the pro forma invoice for the final stage "
                                  "against the signed quotation; the payment follow-up clock starts when its "
                                  "email is sent."),
                        "title": f"Balance invoice: {p['title']}", "deal_id": did, "invoice_pct": bal.get("pct"),
                        "prep_action": "proforma", "proforma_stage": "last"}, deal_id=did)
            except Exception:  # noqa: BLE001
                pass
        if old not in ("Delivered", "Final Payment"):
            try:   # feedback ask ~4 days after delivery; testimonial/referral is the trained two-step
                email = p.get("contact_email") or next(
                    (c.get("email") for c in (p.get("contacts") or []) if c.get("email")), None)
                if email and cid:
                    reminders.create(f"Feedback ask: how did '{p['title']}' land?",
                                     now + timedelta(days=4), company_id=cid, target_type="deal",
                                     target_id=did, priority="normal", created_by="cortex-feedback", action={
                                         "company": (db.one("select slug from companies where id=%s", (cid,)) or {}).get("slug"),
                                         "skill": "sales-followup", "kind": "email_reply", "request": {
                                             "brief": (f"POST-DELIVERY FEEDBACK ask for '{p['title']}', delivered a few "
                                                       "days ago. The DELIVERED-FEEDBACK standing rules on the "
                                                       "sales-followup skill govern this email."),
                                             "inquiry": {"email": email, "subject": f"How did {p['title']} land?"},
                                             "deal_id": did,
                                             "system_note": "Post-delivery feedback ask, ~4 days after delivery."}})
            except Exception:  # noqa: BLE001
                pass
    if new == COMPLETED_STAGE:
        try:   # SILENT terminal: no loops, no touches, no asks - kill every pending clock on the deal
            from . import obligations as _ob
            _ob.close_where("target_type='deal' and target_id=%s and status in ('pending','snoozed')", (str(did),),
                            "cancelled", _ob.evidence("deal_closed", stage=COMPLETED_STAGE), "the project is completed")
            pass   # the clock is already off: stages.py gives Completed no rhythm (_apply_stage_rhythm)
        except Exception:  # noqa: BLE001
            pass
    if new == NURTURE_STAGE:
        try:   # finished, paid, reviewed -> the ACCOUNT joins the relationship layer (nurture section);
            # the loop is per client organisation, never per deal, so two closed projects = ONE cadence
            db.execute("update reminders set status='cancelled' where target_type='deal' and target_id=%s "
                       "and status in ('pending','snoozed') and title ilike %s", (str(did), "Payment %"))
            email = p.get("contact_email") or next(
                (c.get("email") for c in (p.get("contacts") or []) if c.get("email")), None)
            if p.get("account_id") and cid:
                from . import nurture
                nurture.enrol(p["account_id"], cid, contact_email=email, enrolled_from=f"deal:{did}")
        except Exception:  # noqa: BLE001
            pass
    if new == "Close & review":
        try:   # AR chase clocks die with the deal; the relationship itself is handled by the nurture
            # section when the deal later moves to the Nurture stage (account-level loop, never per-deal)
            db.execute("update reminders set status='cancelled' where target_type='deal' and target_id=%s "
                       "and status in ('pending','snoozed') and title ilike %s", (str(did), "Payment %"))
        except Exception:  # noqa: BLE001
            pass
        try:   # stage-skipping must not skip the playbook (deal 33 went Production -> Close & review and
            # lost its feedback ask): arm it here unless the Delivered/Final Payment step already did
            if not db.one("select id from reminders where target_type='deal' and target_id=%s and "
                          "title ilike 'Feedback ask:%%' limit 1", (str(did),)):
                email = p.get("contact_email") or next(
                    (c.get("email") for c in (p.get("contacts") or []) if c.get("email")), None)
                if email and cid:
                    reminders.create(f"Feedback ask: how did '{p['title']}' land?",
                                     now + timedelta(days=2), company_id=cid, target_type="deal",
                                     target_id=did, priority="normal", created_by="cortex-feedback", action={
                                         "company": (db.one("select slug from companies where id=%s", (cid,)) or {}).get("slug"),
                                         "skill": "sales-followup", "kind": "email_reply", "request": {
                                             "brief": (f"POST-DELIVERY FEEDBACK ask for '{p['title']}', just closed "
                                                       "and fully paid. The DELIVERED-FEEDBACK standing rules on the "
                                                       "sales-followup skill govern this email (feedback first; the "
                                                       "review/testimonial two-step follows per the rules)."),
                                             "inquiry": {"email": email, "subject": f"How did {p['title']} land?"},
                                             "deal_id": did,
                                             "system_note": "Feedback ask armed at Close & review (earlier stage skipped)."}})
        except Exception:  # noqa: BLE001
            pass


# A CLOSED DEAL OWES NOTHING (owner, 12 Sep 2026): Property Finder (deal 104) was marked Lost on 11 Sep and
# the next day a reminder Cortex had set on 7 Sep ("schedule a call to discuss the proposal") still fired.
# Close & review is NOT here: delivery promises can still be owed while a project wraps up.
CLOSED_STAGES = stages.CANCEL_ON_ENTRY        # Lost, Dormant, Completed (stages.py is the definition)
# A deal in these stages is NEVER chased (14 Sep 2026). Dormant is deliberately not here: the owner's rule is
# that nobody who approached us is dumped as dead, so a dormant deal keeps its soft revivals.
NO_CHASE_STAGES = stages.NO_RHYTHM            # no automatic contact from the deal's own clock


def _cancel_cortex_reminders(p: dict, stage: str) -> list:
    """Cancel the reminders CORTEX set on a deal that has just closed, and say so on its timeline. The
    owner's own reminders (created_by a person) are left alone: he set those on purpose."""
    from . import obligations as _ob
    try:                                   # a closed deal owes nothing and expects nothing (nextsteps.py)
        from . import nextsteps
        nextsteps.on_closed(int(p["id"]), stage)
    except Exception:  # noqa: BLE001
        pass
    rows = _ob.close_where("target_type='deal' and target_id=%s and status in ('pending','snoozed') and "
                           "coalesce(created_by,'') like 'cortex%%'", (str(p["id"]),), "cancelled",
                           _ob.evidence("deal_closed", stage=stage), f"the deal moved to {stage}")
    if rows:
        db.execute("update crm_projects set history = history || %s::jsonb where id=%s",
                   (Json([{"ts": _now(), "event": "reminders_cancelled",
                           "text": f"Deal moved to {stage}: cancelled {len(rows)} reminder(s) Cortex had set: "
                                   + "; ".join(f"#{r['id']} {r['title'][:90]}" for r in rows)}]), p["id"]))
    # ...AND THE UNSENT CARDS THOSE REMINDERS AND THE CADENCE ALREADY SPAWNED (1 Oct 2026). UAS (deal 138) went
    # Dormant on 30 Sep; its reminders were cancelled, but cards 1004 and 1005, drafted the day before from two of
    # them ("begin production on receipt of the signed quotation"), stayed in the Inbox ready to send. Only cards
    # Cortex raised by itself are touched: a reply to the client's own email, or an email the owner asked for, stays.
    try:
        cards = db.query(
            "update tasks set status='cancelled', updated_at=now(), request = request || %s::jsonb where deal_id=%s "
            "and kind in ('email_reply','email_draft','followup','project_plan') and status in ('new','drafting','queued',"
            "'awaiting_approval','awaiting_correction','scheduled') and (request->>'system_note' like 'From reminder #%%' or "
            "request->>'system_note' like 'From commitment reminder%%' or coalesce(request->>'followup','') in "
            "('followup','checkin','chase')) returning id",
            (Json({"cancelled_reason": f"the deal moved to {stage}"}), int(p["id"])))
        if cards:
            db.execute("update crm_projects set history = history || %s::jsonb where id=%s",
                       (Json([{"ts": _now(), "event": "note",
                               "text": f"Deal moved to {stage}: cancelled {len(cards)} unsent card(s) Cortex had raised "
                                       "from its reminders or cadence: " + ", ".join(f"#{c['id']}" for c in cards)}]),
                        p["id"]))
    except Exception:  # noqa: BLE001 - the stage change stands
        pass
    try:   # ...AND ITS UNREAD NOTICES (13 Oct 2026): "New opportunity", "Follow-up due" and the like stayed in the
        # Inbox for a deal already Lost (Liebherr, deal 144). They are marked dismissed, never deleted.
        db.execute("update notifications set state='dismissed' where target_type='deal' and target_id=%s "
                   "and state in ('unread','read','snoozed')", (str(p["id"]),))
    except Exception:  # noqa: BLE001
        pass
    return rows


def _apply_stage_rhythm(p: dict, old: str | None, new: str) -> None:
    """THE CHASE CLOCK FOLLOWS THE STAGE (audit 13 Oct 2026, step 2a). One place sets what a deal's own clock does
    when it enters a stage, from `stages.rhythm(new)`:
      None      clock off, automation null (Lost, Completed, Close & review, Nurture). Codexa went Lost with its
                chases on (14 Sep); Nurture deals got check-ins AND nurture touches; Close & review kept chasing.
      closing   the quote-chasing rhythm from step 0 (owner, 6 Oct: every quoted deal, every 2 working days)
      won       entering won work from a sales stage drops the closing rhythm for the company cadence (a booked
                client kept being chased every 2 working days); within won stages the clock is left alone
      recurring the quarterly check-in
      revival   a deal moved to Dormant gets soft revivals only (~90 days, twice): it kept its full chase rhythm
                while its cards were being cancelled. A cadence-exhausted deal is set Dormant by advance_followup,
                which then switches the clock off itself.
    Only a deal on automation (or, for revival, any deal not switched off by hand) is touched."""
    did = int(p["id"])
    r = stages.rhythm(new)
    note = None
    if r is None:
        if p.get("automation") or p.get("next_followup"):
            db.execute("update crm_projects set automation=null, next_followup=null, updated_at=now() where id=%s", (did,))
            note = f"Automatic follow-ups switched off: the deal moved to {new}."
    elif r == "closing" and p.get("automation") == "auto" and stages.rhythm(old) != "closing":
        _cc = closing_cadence_for(p)
        db.execute("update crm_projects set cadence=%s, followup_step=0, next_followup=%s where id=%s",
                   (Json(_cc), _schedule_point(_cc, 0), did))
    elif r == "won" and (old in stages.SALES or old is None or ((p.get("cadence") or {}).get("name") == "closing")):
        if p.get("automation") == "auto":
            _dc = get_cadence(p["company"])
            db.execute("update crm_projects set cadence=null, followup_step=0, next_followup=%s where id=%s",
                       (_schedule_point(_dc, 0), did))
    elif r == "recurring" and p.get("automation") == "auto":
        db.execute("update crm_projects set cadence=%s, followup_step=0, next_followup=%s where id=%s",
                   (Json(RECURRING_CADENCE), _schedule_point(RECURRING_CADENCE, 0), did))
    elif r == "revival" and p.get("automation") != "manual" and stages.rhythm(old) != "revival":
        db.execute("update crm_projects set automation='auto', cadence=%s, followup_step=0, next_followup=%s "
                   "where id=%s", (Json(stages.REVIVAL_CADENCE), _schedule_point(stages.REVIVAL_CADENCE, 0), did))
        note = f"Moved to {new}: a soft check-in every two weeks until they answer."
    if note:
        db.execute("update crm_projects set history = history || %s::jsonb where id=%s",
                   (Json([{"ts": _now(), "event": "note", "text": note}]), did))


def set_project_stage(project_id: int, stage: str, actor: str = "system", reason: str = "") -> dict | None:
    """Move a deal to a new stage; logs the change, and (un)marks the linked contact a client across the
    Booked boundary. Moving across 'Booked' shifts it between the Opportunities and Projects screens.
    `reason` (why it was Rejected or Lost, in the person's words) is kept on the timeline beside the move."""
    p = db.one("select * from crm_projects where id=%s", (project_id,))
    if not p:
        return None
    old = p.get("stage")
    ev = {"ts": _now(), "event": "stage_change", "text": f"{old} -> {stage}"}
    evs = [ev]
    if (reason or "").strip():
        evs.append({"ts": _now(), "event": "rejected" if stage == REJECTED_STAGE else "stage_reason",
                    "text": f"{'Rejected' if stage == REJECTED_STAGE else stage} ({actor}): {reason.strip()}"})
    db.execute("update crm_projects set stage=%s, history = history || %s::jsonb, updated_at=now() where id=%s",
               (stage, Json(evs), project_id))
    p["stage"] = stage
    if p.get("starred") and stage not in FORECAST_STAGES:     # won, lost or dormant: no longer "about to close"
        set_star(project_id, False, by=f"the stage change to {stage}")
    if stage in CLOSED_STAGES and old not in CLOSED_STAGES:
        _cancel_cortex_reminders(p, stage)
    _apply_stage_rhythm(p, old, stage)
    try:
        from . import obligations
        obligations.on_stage(project_id, old, stage)
    except Exception as _oe:  # noqa: BLE001
        print(f"[obligations] stage: {type(_oe).__name__}: {_oe}", flush=True)
    if stage in WON_STAGES:
        flag_clients_for_deal(p)        # won = the people/company on it become clients (sticky)
    if p.get("contact_email"):
        log_event(p["contact_email"], "deal_stage", f"{p['title']}: {old} -> {stage}")
    try:   # pipeline loop: won -> project kickoff card; Close & review -> wrap-up surfaced
        from . import pipeline
        pipeline.on_stage_change(p, old, stage, actor=actor)
    except Exception:  # noqa: BLE001 — stage bookkeeping must never break the stage move
        pass
    try:   # lifecycle playbook: invoices per signed terms, feedback ask, nurture, cadence variants
        _stage_patterns(p, old, stage)
    except Exception:  # noqa: BLE001
        pass
    return db.one("select * from crm_projects where id=%s", (project_id,))


# ---- Opportunity follow-up automation — SYSTEM-WIDE. The CADENCE is config (a per-company override on the
#      profile, else this default), never code; the engine just runs whatever sequence it is handed. ----------
DEFAULT_CADENCE = {
    "skip_weekends": True,
    "steps": [
        {"after_days": 3, "repeat": 4, "action": "chase"},      # 4 chases, 3 days apart
        # then every two weeks until they answer (owner, 13 Oct 2026: "we won't let people go until they respond ...
        # I would follow up every two weeks"). Nobody who approached us is dumped as dead (25 Aug): after about a
        # year of fortnightly check-ins the opportunity rests as Dormant, never auto-Lost. Lost = an explicit "no".
        {"after_days": 14, "repeat": 26, "action": "checkin"},
    ],
}


def _slug_for_org(label: str | None) -> str:
    for slug, lbl in ORG.items():
        if lbl == label:
            return slug
    return (label or "").lower()


def get_cadence(company_org_label: str | None) -> dict:
    """The follow-up cadence for a company — its own override on the profile (`followup_cadence`), else the
    system default. Behaviour lives in CONFIG so any company can have its own sequence without touching code."""
    try:
        from . import profile, store
        co = store.get_company_by_slug(_slug_for_org(company_org_label))
        cad = (profile.get(co["id"]) or {}).get("followup_cadence") if co else None
        if cad and cad.get("steps"):
            return cad
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_CADENCE


def get_closing_cadence(company_org_label: str | None) -> dict:
    """The closing rhythm for a company: its own `closing_cadence` on the profile, else CLOSING_CADENCE."""
    try:
        from . import profile, store
        co = store.get_company_by_slug(_slug_for_org(company_org_label))
        cad = (profile.get(co["id"]) or {}).get("closing_cadence") if co else None
        if cad and cad.get("steps"):
            return {"name": "closing", **cad}
    except Exception:  # noqa: BLE001
        pass
    return CLOSING_CADENCE


def enter_closing(deal_id: int) -> bool:
    """THE CLIENT ENGAGED WITH A QUOTATION WE SENT: the deal moves onto the closing rhythm, from the top. Called
    on every email they send on a Quote deal that has had a quotation sent, so a reply ('allow us to review',
    a question on the quote) restarts the short gaps instead of buying a long silence. The clock itself is armed
    by our answer (record_send -> touch_followups) or by a date they stated; this sets only the rhythm."""
    p = db.one("select * from crm_projects where id=%s", (int(deal_id),))
    if not p or p.get("automation") != "auto" or p.get("stage") != "Quote":
        return False
    was = (p.get("cadence") or {}).get("name") if isinstance(p.get("cadence"), dict) else None
    if was == "owner":                     # he set this deal's rhythm himself: a reply never overrides it
        return False
    # step 1, not 0: they have written, so they have it; the receipt check is only for the submission itself
    db.execute("update crm_projects set cadence=%s, followup_step=1, updated_at=now() where id=%s",
               (Json(closing_cadence_for(p)), int(deal_id)))
    if was != "closing":
        db.execute("update crm_projects set history = history || %s::jsonb where id=%s",
                   (Json([{"ts": _now(), "event": "note",
                           "text": "Closing rhythm on: a chase every 2 to 3 working days for two weeks while they weigh "
                                   "our quotation (weekly for a formal tender), then weekly, then every two weeks until "
                                   "they answer, restarting whenever they reply."}]),
                    int(deal_id)))
    return True


def set_star(deal_id: int, on: bool, by: str = "owner") -> dict | None:
    """STARRED = ABOUT TO CLOSE (owner, 21 Oct 2026): a starred opportunity sits at the top of the Opportunities
    screen, highest value first, and its value is totalled beside the forecast. One flag on the deal, so the team
    sees the same list. Only an open opportunity can be starred; it drops off when the deal leaves the sales stages."""
    ensure_deal_schema()
    p = db.one("select id, stage, starred from crm_projects where id=%s", (int(deal_id),))
    if not p:
        return None
    on = bool(on) and p.get("stage") in FORECAST_STAGES
    if bool(p.get("starred")) == on:
        return p
    db.execute("update crm_projects set starred=%s, starred_at=%s, history = history || %s::jsonb, updated_at=now() "
               "where id=%s", (on, datetime.now(timezone.utc) if on else None,
                               Json([{"ts": _now(), "event": "starred" if on else "unstarred",
                                      "text": ("Starred" if on else "Unstarred") + f" by {by}."}]), int(deal_id)))
    return db.one("select id, stage, starred from crm_projects where id=%s", (int(deal_id),))


def set_next_chase(deal_id: int, when: datetime | None = None, every_days: int | None = None,
                   by: str = "owner", why: str = "") -> dict | None:
    """THE OWNER SETS THE NEXT CHASE (owner, 13 Oct 2026: "I can't set the frequency of the next reminder or the
    next follow-up manually ... I should be able to do that on Cortex, or a note or a voice note"). `when` = the
    next chase; `every_days` = his own rhythm from then on (a per-deal 'owner' cadence that a client's reply does
    not reset). The deal goes on auto. Used by the deal page, his notes (touch.on_note) and Talk."""
    p = db.one("select * from crm_projects where id=%s", (int(deal_id),))
    if not p or not (when or every_days):
        return None
    if every_days:
        cad = {"name": "owner", "skip_weekends": True,
               "steps": [{"after_days": int(every_days), "repeat": 52, "action": "chase"}]}
        when = when or _schedule_point(cad, 0)
        db.execute("update crm_projects set cadence=%s, followup_step=0 where id=%s", (Json(cad), int(deal_id)))
    db.execute("update crm_projects set automation='auto', next_followup=%s, updated_at=now() where id=%s",
               (when, int(deal_id)))
    txt = (f"Next chase set to {when.astimezone(timezone(timedelta(hours=4))):%a %d %b %H:%M} Dubai"
           + (f", then every {int(every_days)} days" if every_days else "") + f" ({by}" + (f": {why[:160]}" if why else "") + ").")
    # event "chase_set": HIS DATE, which the rhythm floor must not override (gate.owner_set_chase, MBK #141, 21 Oct)
    db.execute("update crm_projects set history = history || %s::jsonb where id=%s",
               (Json([{"ts": _now(), "event": "chase_set", "text": txt}]), int(deal_id)))
    return db.one("select * from crm_projects where id=%s", (int(deal_id),))


def repair_quote_rhythm(rows: list) -> list:
    """HEALTH-CHECK REPAIR (13 Oct 2026): a Quote deal on auto that is not on the closing rhythm (Gulf Cryo 147 and
    Unified Robotics 149 reached Quote before Quote meant closing, so they sat on 10-day gaps). Puts it on the
    closing rhythm and pulls a clock set further out than two days back to two days from now."""
    fixed = []
    for r in rows or []:
        did = int(r.get("id"))
        if enter_closing(did):
            db.execute("update crm_projects set next_followup = least(coalesce(next_followup, now() + interval '2 days'), "
                       "now() + interval '2 days') where id=%s", (did,))
            fixed.append(did)
    return fixed


def cadence_points(cadence: dict) -> list[dict]:
    """Flatten the cadence steps into individual fire-points, each carrying the gap (after_days) before it."""
    pts: list[dict] = []
    for s in (cadence.get("steps") or []):
        for _ in range(int(s.get("repeat", 1))):
            pts.append({"action": s.get("action", "chase"), "after_days": int(s.get("after_days", 3))})
    return pts


def _roll_weekend(dt: datetime, skip: bool) -> datetime:
    while skip and dt.weekday() >= 5:        # 5=Sat, 6=Sun -> roll to Monday
        dt += timedelta(days=1)
    return dt


def _schedule_point(cadence: dict, idx: int, base: datetime | None = None) -> datetime | None:
    pts = cadence_points(cadence)
    if idx >= len(pts):
        return None
    base = base or datetime.now(timezone.utc)
    if cadence.get("working_days"):           # gaps counted in working days (Mon-Fri), not calendar days
        dt, n = base, int(pts[idx]["after_days"])
        while n > 0:
            dt += timedelta(days=1)
            if dt.weekday() < 5:
                n -= 1
        return dt
    return _roll_weekend(base + timedelta(days=pts[idx]["after_days"]), bool(cadence.get("skip_weekends")))


def start_opportunity_followups(deal_id: int) -> dict | None:
    """Put an opportunity into AUTO and arm its first follow-up per the company cadence."""
    p = db.one("select * from crm_projects where id=%s", (deal_id,))
    if not p:
        return None
    when = _schedule_point(get_cadence(p["company"]), 0)
    db.execute("update crm_projects set automation='auto', followup_step=0, next_followup=%s, updated_at=now() where id=%s",
               (when, deal_id))
    return db.one("select * from crm_projects where id=%s", (deal_id,))


def hold_auto(deal_id: int) -> None:
    """EVERY OPEN DEAL IS ON AUTO (owner, 1 Oct 2026: "there should be nothing on manual anymore"). Where a chase
    would be wrong right now (they asked US for a proposal, a portal tender, no contact yet) the deal is still
    'auto' but with no clock: the first email we send arms it (pipeline.record_send -> touch_followups), and the
    stalled-chase net (engine._rearm_stalled_chases) flags an email of theirs left unanswered."""
    db.execute("update crm_projects set automation='auto', next_followup=null, updated_at=now() where id=%s "
               "and stage not in " + stages.sql_list(stages.NO_RHYTHM + ("Dormant",)), (int(deal_id),))


def set_opportunity_automation(deal_id: int, mode: str | None) -> dict | None:
    """'auto' re-arms the cadence; 'manual'/None stop it (manual reminders still work either way)."""
    if mode == "auto":
        return start_opportunity_followups(deal_id)
    db.execute("update crm_projects set automation=%s, next_followup=null, updated_at=now() where id=%s",
               ("manual" if mode == "manual" else None, deal_id))
    return db.one("select * from crm_projects where id=%s", (deal_id,))


def pause_followups(deal_id: int) -> bool:
    """The contact replied — the ball is in OUR court, so the auto chase clock disarms (automation stays
    'auto' as the standing intent). resume_followups re-arms it when we answer or a stated wait passes."""
    r = db.execute("update crm_projects set next_followup=null, updated_at=now() "
                   "where id=%s and automation='auto' and next_followup is not null returning id", (deal_id,))
    return bool(r)


def resume_followups(deal_id: int, when: datetime | None = None) -> dict | None:
    """Re-arm a PAUSED auto cadence: at `when` if given (a stated client timeframe, code-stamped by the
    caller), else at the current step's normal gap from now. No-op unless auto AND currently disarmed."""
    p = db.one("select * from crm_projects where id=%s", (deal_id,))
    if not p or p.get("automation") != "auto" or p.get("next_followup"):
        return None
    cad = (p.get("cadence") if isinstance(p.get("cadence"), dict) and p["cadence"].get("steps")
           else get_cadence(p["company"]))
    when = when or _schedule_point(cad, p.get("followup_step") or 0)
    if when is None:
        return None
    when = _roll_weekend(when, bool(cad.get("skip_weekends")))
    db.execute("update crm_projects set next_followup=%s, updated_at=now() where id=%s", (when, deal_id))
    return db.one("select * from crm_projects where id=%s", (deal_id,))


def touch_followups(deal_id: int, not_before: datetime | None = None) -> dict | None:
    """OUR OWN EMAIL RESTARTS THE CHASE CLOCK (owner, 17 Sep 2026). Gino sent Honor a follow-up at 16:19 and
    the auto-chase fired at 19:11 the same day ("following up on my note from earlier this week"), because a
    send only re-armed a PAUSED clock and never moved a running one. Every outbound to the deal's contact,
    Cortex-sent or written by hand, now sets the next chase to the current step's full gap from NOW, and never
    before `not_before` (the day after the last promise the email itself made: no chase while we owe them a
    call or a document). No-op unless the deal is on auto."""
    p = db.one("select * from crm_projects where id=%s", (deal_id,))
    if not p or p.get("automation") != "auto":
        return None
    cad = (p.get("cadence") if isinstance(p.get("cadence"), dict) and p["cadence"].get("steps")
           else get_cadence(p["company"]))
    when = _schedule_point(cad, p.get("followup_step") or 0)
    if when is None:
        return None
    if not_before is not None and not_before > when:
        when = _roll_weekend(not_before, bool(cad.get("skip_weekends")))
    db.execute("update crm_projects set next_followup=%s, updated_at=now() where id=%s", (when, deal_id))
    return db.one("select * from crm_projects where id=%s", (deal_id,))


def advance_followup(deal_id: int) -> dict | None:
    """Engine calls this when an auto opportunity's next_followup is due: returns the action to fire
    ('chase'/'checkin') and arms the NEXT step, or marks the opportunity Lost when the sequence ends."""
    p = db.one("select * from crm_projects where id=%s", (deal_id,))
    if not p or p.get("automation") != "auto":
        return None
    if not stages.chases(p.get("stage")):     # no rhythm for this stage (stages.py): never chased, whatever the flag says
        db.execute("update crm_projects set automation=null, next_followup=null, updated_at=now() where id=%s",
                   (deal_id,))
        return None
    cad = (p.get("cadence") if isinstance(p.get("cadence"), dict) and p["cadence"].get("steps")
           else get_cadence(p["company"]))   # a per-deal cadence (decision-chase, recurring) wins
    pts = cadence_points(cad)
    i = p.get("followup_step") or 0
    if i >= len(pts) and p.get("stage") == "Recurring":
        i = 0                                 # recurring clients loop the check-in forever, never Dormant
    action = pts[i]["action"] if i < len(pts) else "dormant"
    if action in ("lost", "dormant"):   # sequence over -> rest as Dormant, never auto-Lost (standing rule)
        if p.get("stage") in WON_STAGES:
            # WON work is not an opportunity: an exhausted cadence just goes quiet. Moving a live/booked
            # project to Dormant would be nonsense (owner, 30 Aug).
            db.execute("update crm_projects set next_followup=null, updated_at=now() where id=%s", (deal_id,))
            return {"action": "quiet", "done": True, "step": i}
        set_project_stage(deal_id, DORMANT_STAGE)
        db.execute("update crm_projects set automation=null, next_followup=null, updated_at=now() where id=%s", (deal_id,))
        return {"action": "dormant", "done": True, "step": i}
    nxt = _schedule_point(cad, i + 1)
    if nxt is None and p.get("stage") == "Recurring":
        nxt = _schedule_point(cad, 0)         # wrap the loop
    db.execute("update crm_projects set followup_step=%s, next_followup=%s, updated_at=now() where id=%s",
               (i + 1, nxt, deal_id))
    return {"action": action, "done": False, "step": i}


def _deal_name_from_inquiry(c: dict) -> str:
    """A short, punchy deal name from the enquiry context — '<Company> - <project/inquiry type>'."""
    name = ((c.get("first_name") or "") + " " + (c.get("last_name") or "")).strip()
    comp = (c.get("company_name") or name or "Lead").strip()
    note = (c.get("note") or "")[:600]
    try:
        from . import provider
        out = provider.think(
            "Generate a SHORT, punchy CRM deal name from a sales enquiry, format '<Company> - <project/inquiry "
            "type>' (e.g. 'Noon - brand launch film', 'RAK Ceramics - product video'). Max ~6 words, no quotes, "
            "no trailing punctuation. Use the company name + the kind of work. If the work is unclear, '<Company> - enquiry'.",
            f"Company: {comp}\nEnquiry: {note}", model="claude-haiku-4-5", max_tokens=24)
        t = (out or "").strip().strip('"').splitlines()[0].strip()[:80]
        if t:
            return t
    except Exception:  # noqa: BLE001
        pass
    return f"{comp} - enquiry"


def qualify_opportunity(email: str, company_slug: str, title: str | None = None) -> dict | None:
    """Qualify a lead: create an Opportunity linked to their organisation, attach the contact as primary, and
    start the Auto follow-up cadence. This is the decision point — an opportunity only exists once qualified."""
    c = db.one("select * from crm_master where lower(email)=lower(%s)", (email,))
    if not c:
        return None
    title = (title or _deal_name_from_inquiry(c)).strip()
    d = create_deal(company_slug, title, stage="Opportunity", account_id=c.get("account_id"),
                    contact={"email": email})
    if (c.get("classification") or "") == "not_qualified":
        set_classification(email, "lead")        # re-qualifying clears a prior not-qualified flag
    db.execute("delete from settings where key like %s", (f"lead_fu:%:{email.lower()}",))  # the lead is now an opportunity
    q = db.setting_get(f"qual:email:{email.lower()}") or {}
    if q.get("ball_in_our_court"):                # they asked US for a proposal/quote -> we owe them: don't auto-chase
        hold_auto(d["id"])
        # NO MECHANICAL "SEND THE PROPOSAL" STEP (18 Oct 2026, Estithmar #172): "they asked for a proposal" was turned
        # into "we owe a proposal, due tomorrow" from an email with no scope at all. The reply card answers them; when
        # it is sent, the next-steps re-plan reads the whole opportunity and sets the real next step.
        pass
    else:                                          # we're waiting on THEM -> start the Auto chase cadence
        start_opportunity_followups(d["id"])
    log_event(email, "qualified", f"Qualified -> opportunity #{d['id']}: {title}")
    return db.one("select * from crm_projects where id=%s", (d["id"],))


def auto_opportunity(email: str, company_slug: str, sug: dict | None, inq: dict | None = None) -> dict | None:
    """AUTO-qualify a HIGH-confidence qualified intake into the pipeline (all companies): ensure the client
    ACCOUNT (matched by email domain first so an existing account is never duplicated), link the contact to it,
    create the Opportunity via qualify_opportunity (cadence/reminder logic unchanged), and stamp Cortex's
    ESTIMATED value — clearly labelled an estimate, only when the qualification research could ground it
    (amount 0 = not stamped, never invented). Reversible with disqualify(); the owner edits value/stage any
    time. Idempotent: skips when the contact already has an open deal for this organisation."""
    s = sug or {}
    # ANY CONFIDENCE (owner, 13 Oct 2026): a medium-confidence qualified lead (Ekaterina at FLC Group) got no
    # opportunity and was chased instead by a separate silence-chase list with none of the deal checks. A qualified
    # lead is an opportunity, so it is chased through the one deal cadence and shows in the pipeline.
    if s.get("verdict") != "qualified":
        return None
    email = (email or "").strip().lower()
    c = db.one("select * from crm_master where lower(email)=lower(%s)", (email,))
    if not c:
        return None
    # A COLD-CAMPAIGN REPLY IS NOT YET AN OPPORTUNITY (owner, 1 Dec 2026: "usually there wouldn't be an opportunity
    # right then and there"). An "Instantly engaged" contact becomes one only when their words show a real need (a
    # brief, budget, date, a specific job, a call), when a call is booked (instantly.engaged_tick), or by hand.
    try:
        from . import instantly as _inst
        if _inst.ENGAGED_TAG in (c.get("tags") or []):
            _need = _inst.real_need((inq or {}).get("message") or (inq or {}).get("body") or "")
            if not _need["real"]:
                log_event(email, "not_yet_opportunity", f"Engaged, no opportunity yet: {_need['why']}", company_slug)
                return None
    except Exception as _ie:  # noqa: BLE001 - on any doubt, the old behaviour
        print(f"[auto_opportunity] engaged check: {type(_ie).__name__}: {_ie}", flush=True)
    org = _require_business(company_slug)
    open_deal = db.one(
        "select id, value from crm_projects where company=%s and stage not in (%s,%s,'Won') and "
        "(lower(contact_email)=lower(%s) or contacts @> %s::jsonb) limit 1",
        (org, LOST_STAGE, REJECTED_STAGE, email, Json([{"email": email}])))
    est = s.get("est") or {}
    try:
        amount = float(est.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0.0
    if open_deal:      # no duplicate deal — but a newly GROUNDED estimate backfills a value-less open one
        if amount > 0 and not open_deal.get("value"):
            cur = (est.get("currency") or "USD").upper()[:3]
            basis = (est.get("basis") or "").strip()
            db.execute(
                "update crm_projects set value=%s, currency=%s, history = history || %s::jsonb, "
                "updated_at=now() where id=%s",
                (amount, cur, Json([{"ts": _now(), "event": "estimate",
                                     "text": f"Cortex estimated value {cur} {amount:,.0f}"
                                             + (f" — {basis}" if basis else "")
                                             + " (estimate, not a quote; edit any time)"}]), open_deal["id"]))
        return None
    domain = email.split("@")[-1] if "@" in email else ""
    aid = c.get("account_id")
    if not aid:                     # assign the client company: existing account by domain, else create
        a = db.one("select id from crm_accounts where lower(domain)=lower(%s)", (domain,)) if domain else None
        name = (s.get("company_name") or (inq or {}).get("company_name") or "").strip()
        aid = a["id"] if a else get_or_create_account(name or domain.split(".")[0].title(), domain or None)
        link_account(aid, email=email)
    try:
        p = qualify_opportunity(email, company_slug)
    except DuplicateDeal:
        return None
    if not p:
        return None
    if amount > 0:
        cur = (est.get("currency") or "USD").upper()[:3]
        basis = (est.get("basis") or "").strip()
        db.execute(
            "update crm_projects set value=%s, currency=%s, history = history || %s::jsonb, updated_at=now() "
            "where id=%s",
            (amount, cur, Json([{"ts": _now(), "event": "estimate",
                                 "text": f"Cortex estimated value {cur} {amount:,.0f}"
                                         + (f" — {basis}" if basis else "")
                                         + " (estimate, not a quote; edit any time)"}]), p["id"]))
    log_event(email, "auto_qualified", f"Auto-qualified (high confidence) -> opportunity #{p['id']}: {p.get('title')}")
    try:   # consultant's first look: one Fable-5 research pass onto the new deal's timeline (fail-soft)
        from . import pipeline, store as _store
        _co = _store.get_company_by_slug(company_slug)
        if _co and inq:
            pipeline.research_opportunity(p["id"], _co, inq)
    except Exception:  # noqa: BLE001 — research is a bonus, never a blocker
        pass
    arm_new_deal(p["id"])   # auto is the default: an auto-qualified enquiry starts chasing on its own
    return db.one("select * from crm_projects where id=%s", (p["id"],))


def disqualify(email: str) -> dict | None:
    """Mark a lead NOT qualified — no opportunity is created. Reversible (re-qualify any time)."""
    r = set_classification(email, "not_qualified")
    if r:
        log_event(email, "not_qualified", "Marked not qualified")
    db.execute("delete from settings where key like %s", (f"lead_fu:%:{email.lower()}",))  # stop chasing a disqualified lead
    return r


def flag_clients_for_deal(p: dict) -> int:
    """Mark every contact on a (won) deal — and everyone at its client account — as is_client. Sticky:
    we never auto-unmark, since a contact can be a client via another deal."""
    emails = {(c.get("email") or "").lower() for c in (p.get("contacts") or []) if c.get("email")}
    if p.get("contact_email"):
        emails.add(p["contact_email"].lower())
    n = 0
    for e in emails:
        n += 1 if db.execute("update crm_master set is_client=true where lower(email)=lower(%s) returning id", (e,)) else 0
    if p.get("account_id"):
        db.execute("update crm_master set is_client=true where account_id=%s", (p["account_id"],))
    return n

def create_project(company: str, contact_email: str, title: str, value=None,
                   currency: str = "AED", stage: str = "Booked", owner: str | None = None,
                   quote_ref: str | None = None, note: str | None = None) -> int:
    """Create a project (the cash pipeline). Marks the contact an existing client + logs it on their history."""
    org = _require_business(company)
    row = db.execute(
        "insert into crm_projects (company, contact_email, title, value, currency, stage, owner, quote_ref, "
        "note, history) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id",
        (org, (contact_email or "").lower(), title, value, currency, stage, owner, quote_ref, note,
         Json([{"ts": _now(), "event": "project_created", "text": f"{title} ({stage})"}])))
    if contact_email:
        ce = contact_email.strip().lower()
        db.execute("update crm_projects set contacts=%s::jsonb where id=%s",
                   (Json([{"email": ce, "name": _name_of(ce), "role": "", "primary": True}]), row["id"]))
        ensure_deal_account(row["id"], ce)
        if stage in WON_STAGES:
            db.execute("update crm_master set is_client=true where lower(email)=lower(%s)", (contact_email,))
        log_event(contact_email, "deal_created", f"{title} ({stage})"
                  + (f" — {value} {currency}" if value else ""), company)
    arm_new_deal(row["id"])
    return row["id"]


# ---- Accounts = the directory of CLIENT companies (the customers; distinct from your own businesses) ----

def get_or_create_account(name: str, domain: str | None = None) -> int:
    ensure_deal_schema()
    a = db.one("select id, domain from crm_accounts where lower(name)=lower(%s)", (name,))
    if a:
        if domain and not a.get("domain"):
            db.execute("update crm_accounts set domain=%s where id=%s", (domain, a["id"]))
        return a["id"]
    return db.execute("insert into crm_accounts (name, domain) values (%s,%s) returning id", (name, domain))["id"]


DEFAULT_ENTITY_GROUPS = [["sensa", "skyvision", "filmspoke"]]   # Sky Vision Aerial Photography Services: one entity
_TENDER_CODE_RX = re.compile(r"(?:code|rfq|rfp|rfi|tender|ref(?:erence)?)\s*(?:no\.?|number|#|:|-)?\s*"
                             r"([A-Z0-9][A-Z0-9_\-/]{3,})", re.I)


def sister_slugs(slug: str) -> list[str]:
    """This brand and its sister brands: one legal entity, so one buyer may invite any of them (13 Oct 2026: Wasl's RFQ
    came to fly@skyvision.film and was opened as a second deal next to the Sensa one). DATA: setting `entity_groups`."""
    for grp in (db.setting_get("entity_groups") or DEFAULT_ENTITY_GROUPS):
        if slug in grp:
            return list(grp)
    return [slug]


# A PROCUREMENT REFERENCE ON ITS OWN (20 Oct 2026, RAFED: "RAF-REQ-0000127782" with no "RFQ" right before it):
# letters, hyphen, then a long number. Our own quotation numbers (SEN-2026-0024: four digits) never qualify.
_PROC_REF_RX = re.compile(r"\b([A-Z]{2,8}(?:-[A-Z]{2,8})*-\d{5,})\b")


def tender_code(subject: str) -> str:
    """The buyer's reference for a tender/RFQ (e.g. '2026_1170' from 'Request for Quotation Code 2026_1170', or
    'RAF-REQ-0000162089'), or ''."""
    for m in list(_TENDER_CODE_RX.finditer(subject or "")) + list(re.finditer(r"#\s*([A-Z0-9][A-Z0-9_\-/]{3,})", subject or "", re.I)):
        code = m.group(1).strip(" .,:;-")
        if any(ch.isdigit() for ch in code):      # 'INVITATION' is a word, '2026_1170' is a reference
            return code
    m = _PROC_REF_RX.search(subject or "")
    return m.group(1) if m else ""


_JOB_STOP = {"the", "and", "for", "with", "from", "request", "quotation", "rfq", "rfp", "tender", "invitation",
             "code", "video", "production", "services", "service", "agency", "supplier", "suppliers", "corporate"}


def same_job(deal: dict | None, code: str, subject: str) -> bool:
    """Is this tender/RFQ email about THIS deal's job? (19 Oct 2026, Wasl: the Viya Digital Transformation RFQ was filed
    on the festive video RFQ 2026_1170 because the same procurement address sent both; RAFED's three RFQs likewise).
    A different reference is a different job. With no reference on the email, the deal's own reference stands unless
    the subject shares real words with the deal's title."""
    if not deal:
        return False
    title = deal.get("title") or ""
    theirs = tender_code(title)
    if code and theirs:
        return code.lower() == theirs.lower()
    if code and not theirs:
        return True             # a deal opened without a reference (WhatsApp, by hand) takes its first RFQ
    if theirs:                                  # no reference on the email, a referenced deal: need shared words
        w = lambda s: {x for x in re.findall(r"[a-z]{4,}", (s or "").lower()) if x not in _JOB_STOP}   # noqa: E731
        return len(w(subject) & w(title)) >= 2
    return True


def find_tender_deal(slug: str, sender: str, subject: str, body: str = "") -> dict | None:
    """THE open sales deal a tender or RFQ email belongs to, across the sister brands: one carrying the buyer's
    reference code in its title or record, else one whose contacts include the sender."""
    orgs = [_org(s) for s in sister_slugs(slug)]
    open_sales = stages.sql_list(stages.SALES)
    code = tender_code(subject) or tender_code((body or "")[:4000])
    if code:
        # a VOIDED entry (misfiled, moved elsewhere) never claims the reference for this deal
        d = db.one("select * from crm_projects where company = any(%s) and stage in " + open_sales + " and "
                   "(title ilike %s or exists (select 1 from jsonb_array_elements(coalesce(history,'[]'::jsonb)) h "
                   "where not (h ? 'voided') and h->>'text' ilike %s)) order by (title ilike %s) desc, id limit 1",
                   (orgs, f"%{code}%", f"%{code}%", f"%{code}%"))
        if d:
            return d
    if sender:
        d = db.one("select * from crm_projects where company = any(%s) and stage in " + open_sales + " and "
                   "(lower(coalesce(contact_email,''))=lower(%s) or contacts @> %s::jsonb) order by id limit 1",
                   (orgs, sender, Json([{"email": sender.lower()}])))
        return d if same_job(d, code, subject) else None    # the same sender's OTHER RFQ is a different job
    return None


def stamp_estimate(deal_id: int, est: dict) -> None:
    """Cortex's ESTIMATED value on a deal, labelled an estimate (the same wording auto_opportunity writes)."""
    try:
        amount = float((est or {}).get("amount") or 0)
    except (TypeError, ValueError):
        return
    if amount <= 0:
        return
    cur = ((est or {}).get("currency") or "USD").upper()[:3]
    basis = ((est or {}).get("basis") or "").strip()
    db.execute("update crm_projects set value=%s, currency=%s, history = history || %s::jsonb, updated_at=now() "
               "where id=%s and value is null",
               (amount, cur, Json([{"ts": _now(), "event": "estimate", "text": f"Cortex estimated value {cur} {amount:,.0f}"
                                    + (f" — {basis}" if basis else "") + " (estimate, not a quote; edit any time)"}]),
                int(deal_id)))


def link_account(account_id: int, deal_id: int | None = None, email: str | None = None) -> None:
    if deal_id:
        db.execute("update crm_projects set account_id=%s where id=%s", (account_id, deal_id))
    if email:
        db.execute("update crm_master set account_id=%s where lower(email)=lower(%s)", (account_id, email))


def add_account_note(account_id: int, note: str) -> dict | None:
    if not db.one("select 1 from crm_accounts where id=%s", (account_id,)):
        return None
    db.execute("update crm_accounts set history = history || %s::jsonb where id=%s",
               (Json([{"ts": _now(), "event": "note", "text": (note or "")[:1200]}]), account_id))
    return db.one("select * from crm_accounts where id=%s", (account_id,))


def rename_account(account_id: int, name: str) -> dict | None:
    if not db.one("select 1 from crm_accounts where id=%s", (account_id,)):
        return None
    db.execute("update crm_accounts set name=%s where id=%s", (name, account_id))
    return db.one("select * from crm_accounts where id=%s", (account_id,))


# ---- Manual creates (cockpit + Cortex): a company, a contact (under a company), a deal (for a company) ----

def create_account(name: str, domain: str | None = None, website: str | None = None,
                   phone: str | None = None, company: str | None = None) -> dict:
    aid = get_or_create_account(name.strip(), domain)
    label = _org(company) if company else None
    if website or phone or label:
        db.execute("update crm_accounts set website=coalesce(%s,website), phone=coalesce(%s,phone), "
                   "company=coalesce(%s,company) where id=%s", (website, phone, label, aid))
    return db.one("select * from crm_accounts where id=%s", (aid,))


def _account_has_won(account_id) -> bool:
    return bool(account_id and db.one("select 1 from crm_projects where account_id=%s and stage = any(%s) limit 1",
                                      (account_id, WON_STAGES)))


def create_contact(first_name: str, last_name: str, email: str, account_id=None, company: str | None = None,
                   phone: str | None = None, job_title: str | None = None, stage: str = "Cold") -> dict:
    ensure_schema()
    email = (email or "").strip().lower()
    if not email:
        raise ValueError("email required")
    cn = dom = None
    if account_id:
        a = db.one("select name, domain from crm_accounts where id=%s", (account_id,))
        if a:
            cn, dom = a["name"], a.get("domain")
    # atomic upsert (unique index on lower(email)) — concurrent submits can never create duplicates
    db.execute(
        "insert into crm_master (organisation, first_name, last_name, email, account_id, company_name, "
        "website, phone, job_title, stage, lead_source) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "on conflict (lower(email)) do update set first_name=excluded.first_name, last_name=excluded.last_name, "
        "account_id=coalesce(excluded.account_id, crm_master.account_id), "
        "company_name=coalesce(excluded.company_name, crm_master.company_name), "
        "website=coalesce(excluded.website, crm_master.website), "
        "phone=coalesce(excluded.phone, crm_master.phone), "
        "job_title=coalesce(excluded.job_title, crm_master.job_title), updated_at=now()",
        (_org(company) if company else "", first_name, last_name, email, account_id, cn, dom,
         phone, job_title, stage, "Manual"))
    if _account_has_won(account_id):
        db.execute("update crm_master set is_client=true where lower(email)=lower(%s)", (email,))
    sync_contact_everywhere(email)     # the upsert above may have RENAMED an existing person
    _attach_to_contactless_deal(account_id, email)
    return db.one("select * from crm_master where lower(email)=lower(%s)", (email,))


def _attach_to_contactless_deal(account_id, email: str) -> int | None:
    """A NEW PERSON ON AN ACCOUNT JOINS ITS CONTACTLESS OPPORTUNITY (19 Sep 2026). Talk created Yousif Alalawi on
    the Cloudlink account and told the owner he "comes through as the contact" on deal 134; the deal's own contact
    list stayed empty, so the proposal email had nobody to go to and the card stalled silently. When the account
    has exactly ONE open opportunity and that opportunity has no contact at all, the new person becomes its
    primary contact. Two open deals, or a deal that already has a contact, are left for the owner to decide."""
    if not account_id or not email:
        return None
    try:
        rows = db.query("select id, contact_email, contacts from crm_projects where account_id=%s and stage = any(%s)",
                        (account_id, list(OPEN_SALES_STAGES)))
        if len(rows) != 1 or (rows[0].get("contact_email") or "").strip() or (rows[0].get("contacts") or []):
            return None
        add_deal_contact(int(rows[0]["id"]), email, primary=True)
        return int(rows[0]["id"])
    except Exception:  # noqa: BLE001 - creating the contact must never fail on this convenience
        return None


class DuplicateDeal(ValueError):
    pass


OPEN_SALES_STAGES = stages.SALES


def open_opportunity_for_account(account_id, company: str | None) -> dict | None:
    """The client account's open OPPORTUNITY (Opportunity or Quote stage) for one of our businesses, newest
    first. One client rarely has two live pitches at once; a second deal for the same account is usually
    the same job opened twice (Shama 130/131, ADWPJJC 128/129, 17 Sep 2026)."""
    if not account_id:
        return None
    return db.one("select id, title, stage, created_at from crm_projects where account_id=%s and company=%s "
                  "and stage = any(%s) order by id desc limit 1",
                  (account_id, _org(company), list(OPEN_SALES_STAGES)))


def create_deal(company: str, title: str, value=None, currency: str = "AED", stage: str = "Opportunity",
                account_id=None, owner: str | None = None, second_job: bool = False, arm: bool = True,
                contact: dict | None = None) -> dict:
    """A deal belongs to one of YOUR businesses (company) and one CLIENT company (account). Its people are
    that account's contacts (company-mediated — no per-deal contact list). Blocks an active same-name
    duplicate, and (17 Sep 2026) a second open opportunity for the same client account unless the caller
    says it is genuinely a second job (`second_job=True`, after the owner confirms)."""
    org = _require_business(company)
    title = (title or "").strip()
    if not valid_contact(contact):
        raise DealNeedsContact("An opportunity needs a designated contact: a name with an email address, or a "
                               "WhatsApp number. Who is the contact for this one?")
    dup = db.one("select id from crm_projects where company=%s and lower(title)=lower(%s) and stage not in (%s,%s) limit 1",
                 (org, title, LOST_STAGE, REJECTED_STAGE))
    if dup:
        raise DuplicateDeal(f"A deal '{title}' already exists for {org} (deal #{dup['id']}). "
                            "Open that one, or give this a different name.")
    if account_id and stage in OPEN_SALES_STAGES and not second_job:
        ex = open_opportunity_for_account(account_id, company)
        if ex:
            raise DuplicateDeal(f"This client already has an open opportunity: deal #{ex['id']} '{ex['title']}' "
                                f"({ex['stage']}, opened {ex['created_at']:%d %b}). Use that one. Only if the owner "
                                "confirms this is a genuinely SEPARATE job, create it with second_job=true.")
    row = db.execute(
        "insert into crm_projects (company, title, value, currency, stage, owner, account_id, history) "
        "values (%s,%s,%s,%s,%s,%s,%s,%s) returning id",
        (org, title, value, currency, stage, owner, account_id,
         Json([{"ts": _now(), "event": "deal_created", "text": f"{title} ({stage})"}])))
    _em = (contact.get("email") or "").strip().lower()
    if _em:
        add_deal_contact(row["id"], _em, contact.get("role") or "", primary=True)
        if contact.get("name") and not db.one("select 1 from crm_master where lower(email)=%s and "
                                               "coalesce(first_name,'')<>''", (_em,)):
            _nm = str(contact["name"]).split()
            try:
                db.execute("update crm_master set first_name=%s, last_name=%s where lower(email)=%s and "
                           "coalesce(first_name,'')=''", (_nm[0], " ".join(_nm[1:]), _em))
            except Exception:  # noqa: BLE001
                pass
    else:                       # a WhatsApp-only person: on the deal by name and number
        db.execute("update crm_projects set contacts=%s where id=%s",
                   (Json([{"name": contact.get("name") or contact.get("phone"), "email": "",
                           "phone": contact.get("phone"), "primary": True}]), row["id"]))
    if account_id and stage in WON_STAGES:
        flag_clients_for_deal(db.one("select * from crm_projects where id=%s", (row["id"],)))
    if arm:   # a tender deal gets its contact a moment later: no chase, no "no contact" notice
        arm_new_deal(row["id"])
    else:
        hold_auto(row["id"])
    if stage != "Opportunity":   # born in a later stage: that stage's rhythm, as if it had moved there
        _apply_stage_rhythm(db.one("select * from crm_projects where id=%s", (row["id"],)), None, stage)
    return db.one("select * from crm_projects where id=%s", (row["id"],))


def arm_new_deal(deal_id: int) -> None:
    """AUTO IS THE DEFAULT (owner, 31 Aug 2026): a new deal starts chasing on the company cadence
    without anyone remembering to switch it on. That is the whole point of Cortex - before this,
    4 of Tabscanner's 5 open opportunities were sitting silent because nobody flipped the toggle.

    Never armed for a stage where a chase makes no sense (Lost, Dormant, Nurture - which has its own
    account-level loop - and Completed, which is silent by design). A deal with no contact anywhere
    cannot be chased, so it is left off and the owner is told once, rather than nudged every 3 days
    into a void."""
    p = db.one("select * from crm_projects where id=%s", (deal_id,))
    if not p or p.get("automation") or not stages.chases(p.get("stage")) or p.get("stage") == DORMANT_STAGE:
        return
    has_contact = bool((p.get("contact_email") or "").strip()) or bool(p.get("contacts"))
    if not has_contact and p.get("account_id"):
        has_contact = bool(db.one("select 1 from crm_master where account_id=%s and "
                                  "coalesce(email,'')<>'' limit 1", (p["account_id"],)))
    if not has_contact:
        try:
            from . import notifications, store
            co = store.get_company_by_slug(_slug_for_org(p.get("company")))
            notifications.notify(
                f"No contact on '{p.get('title')}' - follow-ups can't start",
                "Add a contact to the deal and it will chase automatically.",
                category="reminder", company_id=(co or {}).get("id"),
                target_type="deal", target_id=str(deal_id), dedup_key=f"nocontact:{deal_id}")
        except Exception:  # noqa: BLE001
            pass
        hold_auto(deal_id)
        return
    start_opportunity_followups(deal_id)


def set_contact_account(email: str, account_id) -> dict | None:
    if not db.one("select 1 from crm_master where lower(email)=lower(%s)", (email,)):
        return None
    a = db.one("select name from crm_accounts where id=%s", (account_id,)) if account_id else None
    db.execute("update crm_master set account_id=%s, company_name=coalesce(%s,company_name), updated_at=now() "
               "where lower(email)=lower(%s)", (account_id, a["name"] if a else None, email))
    if _account_has_won(account_id):
        db.execute("update crm_master set is_client=true where lower(email)=lower(%s)", (email,))
    return db.one("select * from crm_master where lower(email)=lower(%s)", (email,))


def set_deal_account(deal_id: int, account_id) -> dict | None:
    p = db.one("select * from crm_projects where id=%s", (deal_id,))
    if not p:
        return None
    db.execute("update crm_projects set account_id=%s, updated_at=now() where id=%s", (account_id, deal_id))
    p["account_id"] = account_id
    if p["stage"] in WON_STAGES:
        flag_clients_for_deal(p)
    return db.one("select * from crm_projects where id=%s", (deal_id,))


def update_contact(email: str, **fields) -> dict | None:
    allowed = {k: v for k, v in fields.items()
               if k in ("first_name", "last_name", "job_title", "phone", "email") and v is not None}
    if not db.one("select 1 from crm_master where lower(email)=lower(%s)", (email,)):
        return None
    allowed = {k: (v.strip() if isinstance(v, str) else v) for k, v in allowed.items()}
    if allowed:
        sets = ", ".join(f"{k}=%s" for k in allowed)
        db.execute(f"update crm_master set {sets}, updated_at=now() where lower(email)=lower(%s)",
                   tuple(allowed.values()) + (email,))
        sync_contact_everywhere(email, allowed.get("email") or email)
    return db.one("select * from crm_master where lower(email)=lower(%s)", (allowed.get("email", email),))


_CARD_OPEN = ("new", "drafting", "awaiting_approval", "awaiting_correction", "queued")


def sync_contact_everywhere(old_email: str, new_email: str | None = None) -> dict:
    """ONE PERSON, ONE NAME, EVERYWHERE (owner, 21 Sep 2026). He renamed Yousif Alalawi to Farah Ali on the contact
    and deal 134 kept showing "Yousif Alalawi": a deal's `contacts` list stores a COPY of the name (and email)
    taken when the person was attached, and nothing refreshed it. The CRM record is the truth; every copy is
    rewritten from it here: each deal's contact list and primary email, and the recipient name on cards that
    are still OPEN (a sent card is history and keeps what was really sent). Fail-soft per step."""
    old = (old_email or "").strip().lower()
    new = (new_email or old_email or "").strip().lower()
    out = {"deals": 0, "cards": 0}
    if not old or not new:
        return out
    name = _name_of(new)
    try:
        for p in db.query("select id, contacts, contact_email from crm_projects where lower(contact_email)=%s or "
                          "exists (select 1 from jsonb_array_elements(coalesce(contacts,'[]'::jsonb)) x "
                          "where lower(x->>'email')=%s)", (old, old)):
            lst, changed = [], False
            for c in (p.get("contacts") or []):
                if (c.get("email") or "").lower() == old and (c.get("name") != name or old != new):
                    c, changed = {**c, "name": name, "email": new}, True
                lst.append(c)
            ce = p.get("contact_email")
            if (ce or "").lower() == old and old != new:
                ce, changed = new, True
            if changed:
                db.execute("update crm_projects set contacts=%s::jsonb, contact_email=%s, updated_at=now() where id=%s",
                           (Json(lst), ce, p["id"]))
                out["deals"] += 1
    except Exception as e:  # noqa: BLE001
        print(f"[crm] sync_contact_everywhere deals: {type(e).__name__}: {e}", flush=True)
    try:
        r = db.query("update tasks set request = jsonb_set(jsonb_set(request, '{inquiry,name}', to_jsonb(%s::text)), "
                     "'{inquiry,email}', to_jsonb(%s::text)), updated_at=now() where status = any(%s) and "
                     "lower(request->'inquiry'->>'email')=%s and (request->'inquiry'->>'name' is distinct from %s "
                     "or %s <> %s) returning id", (name, new, list(_CARD_OPEN), old, name, old, new))
        out["cards"] = len(r or [])
    except Exception as e:  # noqa: BLE001
        print(f"[crm] sync_contact_everywhere cards: {type(e).__name__}: {e}", flush=True)
    return out


def resync_all_deal_contacts() -> int:
    """Backfill: every deal contact whose stored name differs from the CRM record is refreshed from it."""
    n = 0
    for r in db.query("select distinct lower(x->>'email') e from crm_projects p, "
                      "jsonb_array_elements(coalesce(p.contacts,'[]'::jsonb)) x join crm_master m on "
                      "lower(m.email)=lower(x->>'email') where coalesce(x->>'name','') <> "
                      "trim(coalesce(m.first_name,'')||' '||coalesce(m.last_name,''))"):
        n += sync_contact_everywhere(r["e"])["deals"]
    return n


def update_deal(deal_id: int, **fields) -> dict | None:
    allowed = {k: v for k, v in fields.items()
               if k in ("title", "value", "currency", "owner") and v is not None}
    cur = db.one("select value, currency from crm_projects where id=%s", (deal_id,))
    if not cur:
        return None
    if allowed:
        sets = ", ".join(f"{k}=%s" for k in allowed)
        db.execute(f"update crm_projects set {sets}, updated_at=now() where id=%s",
                   tuple(allowed.values()) + (deal_id,))
        # A VALUE TYPED BY HAND IS HISTORY TOO (owner, 12 Sep 2026): Massar showed 80,000 and Sheraa 42,000
        # with nothing on either timeline to say where the figures came from.
        try:
            nv = allowed.get("value")
            if nv is not None and (cur.get("value") is None or float(nv) != float(cur["value"])):
                c = (allowed.get("currency") or cur.get("currency") or "AED")
                was = f" (was {c} {float(cur['value']):,.0f})" if cur.get("value") is not None else ""
                db.execute("update crm_projects set history = history || %s::jsonb where id=%s",
                           (Json([{"ts": _now(), "event": "value_change",
                                   "text": f"Value set by hand to {c} {float(nv):,.0f}{was}"}]), deal_id))
        except (TypeError, ValueError):
            pass
    return db.one("select * from crm_projects where id=%s", (deal_id,))


def delete_contact(email: str) -> None:
    db.execute("update crm_projects set contact_email=NULL where lower(contact_email)=lower(%s)", (email,))
    db.execute("delete from crm_master where lower(email)=lower(%s)", (email,))


def delete_account(account_id: int) -> None:
    """Delete a client company; its contacts and deals are kept but unlinked from it."""
    db.execute("update crm_master set account_id=NULL where account_id=%s", (account_id,))
    db.execute("update crm_projects set account_id=NULL where account_id=%s", (account_id,))
    db.execute("delete from crm_accounts where id=%s", (account_id,))


def delete_deal(deal_id: int) -> None:
    db.execute("delete from crm_projects where id=%s", (deal_id,))


def ingest(inquiries: list[dict], company: str = "tabscanner") -> dict:
    added, matched = [], []
    for inq in inquiries:
        status, em = add_inquiry(inq, company)
        (added if status == "added" else matched).append({"email": em})
    return {"added": added, "matched": matched}
