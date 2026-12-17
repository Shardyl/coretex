"""Instantly cold email, run through Cortex (owner, 1 Dec 2026: "let's build all of this").

Instantly is the SEND + FIND tool; Cortex is the system of record and the brain. Three flows:

1. CAMPAIGNS. `plan_campaign` carves a company's audience out of `crm_master` with every suppression applied in
   code (bounced, clients, live opportunities, do-not-market, Not interested, opted out, left-company, our own
   domains, anyone already active in another campaign), and raises ONE `instantly_campaign` card. The worker
   writes the email sequence from the skill's own rules (outreach-cold-email-campaigns: sender, cadence, goal,
   samples, never free, no prices). Approving the card (biometric, outward) creates the campaign in Instantly on
   the company's own sending mailboxes and schedule, uploads the leads it re-carves AT APPROVAL, and activates
   it. Nothing reaches a prospect without that approval.

2. REPLIES. `poll_replies` (engine tick, every 5 min; the webhook only rings the doorbell) reads new received
   emails in the company's Instantly mailboxes. Haiku sorts each one: an auto-reply is logged, a "no" becomes
   stage Not interested (permanent suppression, the contact is never deleted) and is listed on one notice a day,
   anything else captures the contact as Engaged and raises an `instantly_reply` card drafted on the same skill.
   Approving it replies IN THE SAME THREAD from the same Instantly mailbox (`POST /emails/reply`), copied as the
   skill's compiled envelope says (Sensa: gino@).

3. SUPER SEARCH. A monthly `supersearch_plan` card (recurring template on the unified clock) puts the live credit
   balance, the searches already run and the CRM pools in front of the worker, which proposes this month's
   searches from the skill's SOURCING rule. `credit_watch` raises a notice when the month's credits are still
   untouched on the 20th. The Super Search CREATE call is not wired: its request body has an undocumented
   required field (memory project_cortex_instantly_plan D2); until it is, the searches are run in the Instantly
   app and the daily `instantly_sync.py` brings the leads into the CRM.

Behaviour lives in skill rules and the company profile (`company_profiles.data.instantly`). Code here is plumbing:
the API, the audience SQL, the suppression list, the output contract of the sequence and the send.
"""
from __future__ import annotations

import html as _html
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from . import config, db, profile, store

API = "https://api.instantly.ai/api/v2"
SKILL_KEY = "outreach-cold-email-campaigns"
_GST = timezone(timedelta(hours=4))
# Never in a cold carve. Classifications: the people we never market to, and anyone with a relationship on record.
NOT_COLD_CLASSES = ("not_qualified", "freelancer", "vendor", "recruitment", "past_client", "past_opportunity",
                    "lead", "partner", "support", "client", "press")
# History events that prove we have corresponded with the person (crm_master.history)
TALKED_EVENTS = ("inbound_email", "email_sent", "reply_sent", "inbound_whatsapp", "enquiry", "meeting_notes",
                 "registration", "scrape_merge", "deal_linked", "deal_created", "deal_stage", "qualified",
                 "auto_qualified", "instantly_reply", "instantly_not_interested")


# ---------------------------------------------------------------- the API

def _key() -> str:
    k = config.get("INSTANTLY_API_KEY", "") or ""
    if not k:
        raise RuntimeError("INSTANTLY_API_KEY is not set in /etc/cortex/cortex.env")
    return k


def api(method: str, path: str, body=None, retries: int = 3):
    """One Instantly v2 call. Retries 429 and 5xx with backoff; any other error raises with Instantly's text."""
    data = json.dumps(body).encode() if body is not None else None
    hdr = {"Authorization": "Bearer " + _key(), "User-Agent": "curl/8"}
    if body is not None:
        hdr["Content-Type"] = "application/json"
    last = None
    for i in range(retries):
        req = urllib.request.Request(API + path, data=data, method=method, headers=hdr)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read().decode() or "{}"
                return json.loads(raw)
        except urllib.error.HTTPError as e:
            txt = e.read().decode()[:500]
            last = RuntimeError(f"Instantly {method} {path} -> {e.code}: {txt}")
            if e.code in (429, 500, 502, 503, 504) and i < retries - 1:
                time.sleep(2 * (i + 1))
                continue
            raise last
        except urllib.error.URLError as e:
            last = RuntimeError(f"Instantly {method} {path} unreachable: {e}")
            time.sleep(2 * (i + 1))
    raise last or RuntimeError("Instantly call failed")


def plan_details() -> dict:
    """Credits + lead cap, read cleanly (the endpoint is flaky under rapid repeats: retry until non-empty)."""
    for _ in range(3):
        out = parse_plan(api("GET", "/workspace-billing/plan-details"))
        if out:
            return out
        time.sleep(2)
    return {}


def parse_plan(d: dict) -> dict:
    """Both meters live under `subscriptions` (credits = the Super Search plan, outreach = the lead cap)."""
    sub = (d or {}).get("subscriptions") or {}
    cr = sub.get("credits") or (d or {}).get("credits") or {}
    out = sub.get("outreach") or {}
    if cr.get("available_credits") is None:
        return {}
    return {"credits_available": cr.get("available_credits"), "credits_monthly": cr.get("total_credits"),
            "credits_renew": _ts(cr.get("current_period_end")),
            "lead_count": out.get("current_lead_count"), "lead_limit": out.get("total_lead_limit")}


def _ts(epoch) -> str:
    try:
        return datetime.fromtimestamp(int(epoch), _GST).strftime("%-d %b %Y")
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- company config (data, not code)

def cfg(company_id: int) -> dict:
    """`company_profiles.data.instantly`: sender_match (tokens a sending domain contains), crm_label (the
    company label in crm_master.organisation), schedule {days, from, to, timezone}, replies (bool),
    supersearch (bool). Empty = Instantly is not run through Cortex for this company."""
    try:
        return (profile.get(company_id) or {}).get("instantly") or {}
    except Exception:  # noqa: BLE001
        return {}


def _owns(c: dict, address: str) -> bool:
    dom = (address or "").split("@")[-1].lower()
    return bool(dom) and any(str(t).lower() in dom for t in (c.get("sender_match") or []))


def senders(company_id: int) -> list[dict]:
    """The company's own active, warmed Instantly mailboxes (matched by sending domain)."""
    c = cfg(company_id)
    out, after = [], None
    while True:
        d = api("GET", "/accounts?limit=100" + (f"&starting_after={after}" if after else ""))
        out += d.get("items") or []
        after = d.get("next_starting_after")
        if not after:
            break
    return [a for a in out if _owns(c, a.get("email")) and a.get("status") == 1]


def company_for_account(address: str) -> dict | None:
    for co in db.query("select c.id, c.slug, c.name from companies c join company_profiles p on p.company_id=c.id "
                       "where p.data ? 'instantly'"):
        if _owns(cfg(co["id"]), address):
            return co
    return None


# ---------------------------------------------------------------- audience (suppression is code, always on)

AUDIENCE_FILTERS = {
    "titles": "job title contains any of these words",
    "titles_exclude": "job title contains none of these",
    "industries": "industry contains any",
    "countries": "country, city or location contains any",
    "companies": "company name contains any",
    "classifications": "classification is one of (lead, partner, past_client, past_opportunity...)",
    "lead_sources": "lead_source is one of",
    "tags": "carries any of these tags",
    "campaign_name": "filed under this Instantly list/campaign name (exact), or a list of names",
    "never_campaigned": "never put into any Instantly campaign",
}


def _own_domains(company_id: int) -> list[str]:
    doms = set()
    for d in (db.setting_get("own_sending_domains") or []):
        doms.add(str(d).lower())
    for r in db.query("select data from company_profiles"):
        for k in ("domains", "domain", "live_site"):
            v = (r.get("data") or {}).get(k)
            for x in (v if isinstance(v, list) else [v]):
                if isinstance(x, str) and "." in x:
                    doms.add(re.sub(r"^https?://(www\.)?", "", x.lower()).strip("/"))
    return sorted(doms)


def _spec_lists(spec: dict) -> list[str]:
    v = (spec or {}).get("campaign_name")
    vals = v if isinstance(v, (list, tuple)) else [v]
    return [str(x).strip() for x in vals if x and str(x).strip()]


def stale_lists(names) -> list[str]:
    """The named lists whose Instantly campaign is RUNNING (active or paused) right now, so its people are mid-
    sequence and may not be pulled into another campaign. A list whose campaign is completed, a draft or deleted
    is free. Read live: the CRM's 'Active' status outlives a deleted campaign (Sensa Agencies Decision Makers)."""
    names = [n for n in (names or []) if n]
    if not names:
        return []
    items, after = [], None
    while True:
        d = api("GET", "/campaigns?limit=100" + (f"&starting_after={after}" if after else "")) or {}
        items += d.get("items") or []
        after = d.get("next_starting_after")
        if not after or not d.get("items"):
            break
    running = {str(c.get("name") or "").strip() for c in items if c.get("status") in (1, 2)}
    return [n for n in names if n in running]


_SCHEMA_OK = False


def _where(company: dict, spec: dict, target_campaign: str | None = None) -> tuple[str, list]:
    global _SCHEMA_OK
    if not _SCHEMA_OK:   # the carve reads crm_master.email_check (3 Dec 2026)
        ensure_schema()
        _SCHEMA_OK = True
    c = cfg(company["id"])
    label = c.get("crm_label") or company["name"].split()[0]
    w = ["m.organisation ilike %s", "m.email like '%%@%%'",
         "not coalesce(m.newsletter_bounced, false)", "not coalesce(m.is_client, false)",
         "not coalesce(m.newsletter_opt_out, false)",
         "not (coalesce(m.do_not_market, '[]'::jsonb) @> %s::jsonb)",
         "coalesce(m.stage, '') not in ('Not interested', 'Dormant/dead')",
         "coalesce(m.lead_status, '') <> 'left-company'",
         # anyone we have had dealings with is never cold-emailed (owner, 1 Dec 2026): a past client or opportunity
         # from the email history, anyone quoted, anyone who wrote to us, plus the people we never market to
         "coalesce(m.classification, '') <> all(%s)",
         "not coalesce(m.quote_sent, false)",
         "coalesce(m.freelancer, '') not ilike 'yes'",
         "coalesce(m.instantly_lead_status, '') not ilike 'bounced%%'",
         # an address the checker found dead, or held (catch-all), is never in a carve (owner, 3 Dec 2026)
         "coalesce(m.email_check, '') <> all(%s)",
         "coalesce(m.instantly_interest_status, '') not in ('Reply received', 'Not interested', 'Interested')",
         # ANYONE WHO EVER REPLIED to an Instantly campaign (owner, 1 Dec 2026). The 04:00 sync files the reply in the
         # LEAD status ("Completed | Reply received"), not the interest status, so 135 Sensa people who had replied,
         # 30 of them "out", still counted as cold. A reply is a conversation: never a cold carve again.
         "coalesce(m.instantly_lead_status, '') not ilike '%%reply%%'",
         "split_part(lower(m.email), '@', 2) <> all(%s)",
         # ANY deal, open or closed (Lost/Rejected too), by person or by their organisation
         "not exists (select 1 from crm_projects p where "
         "(lower(p.contact_email) = lower(m.email) or (m.account_id is not null and p.account_id = m.account_id)))",
         # a record of real correspondence: their email, ours, a WhatsApp, a meeting, the email-history scrape
         "not exists (select 1 from jsonb_array_elements(case when jsonb_typeof(m.history) = 'array' then m.history "
         "else '[]'::jsonb end) e where e->>'event' = any(%s))"]
    params: list = [f"%{label}%", json.dumps([company["slug"]]), list(NOT_COLD_CLASSES), held_checks(c),
                    _own_domains(company["id"]), list(TALKED_EVENTS)]
    # already active in ANOTHER campaign: never double-sequenced. The lists this campaign is built FROM are not
    # "another campaign" (the draft being rebuilt, and old lists whose campaign has ended or been deleted in
    # Instantly: `stale_lists` proves that before a card is raised or launched, since the CRM status goes stale)
    own = ([target_campaign] if target_campaign else []) + _spec_lists(spec)
    if own:
        w.append("(coalesce(m.instantly_lead_status, '') not ilike 'active%%' or m.campaign_name = any(%s))")
        params.append(own)
    else:
        w.append("coalesce(m.instantly_lead_status, '') not ilike 'active%%'")

    def _any(col_sql, vals):
        vals = [str(v).strip() for v in (vals or []) if str(v).strip()]
        if vals:
            w.append("(" + " or ".join([f"{col_sql} ilike %s"] * len(vals)) + ")")
            params.extend(f"%{v}%" for v in vals)

    _any("coalesce(m.job_title,'')", spec.get("titles"))
    for v in [str(x).strip() for x in (spec.get("titles_exclude") or []) if str(x).strip()]:
        w.append("coalesce(m.job_title,'') not ilike %s")
        params.append(f"%{v}%")
    _any("coalesce(m.industry,'')", spec.get("industries"))
    _any("concat_ws(' ', m.country, m.city, m.location)", spec.get("countries"))
    _any("coalesce(m.company_name,'')", spec.get("companies"))
    if spec.get("classifications"):
        w.append("m.classification = any(%s)")
        params.append([str(x) for x in spec["classifications"]])
    if spec.get("lead_sources"):
        w.append("m.lead_source = any(%s)")
        params.append([str(x) for x in spec["lead_sources"]])
    if spec.get("tags"):
        w.append("coalesce(m.tags, '[]'::jsonb) ?| %s")
        params.append([str(x) for x in spec["tags"]])
    if _spec_lists(spec):   # one list name, or several (owner, 1 Dec 2026: marketing managers + agency heads)
        w.append("m.campaign_name = any(%s)")
        params.append(_spec_lists(spec))
    if spec.get("never_campaigned"):
        w.append("coalesce(m.campaign_name, '') = ''")
    return " and ".join(w), params


def audience(company: dict, spec: dict, limit: int | None = None, target_campaign: str | None = None) -> list[dict]:
    where, params = _where(company, spec or {}, target_campaign)
    sql = ("select m.email, m.first_name, m.last_name, m.company_name, m.job_title, m.website, m.country "
           f"from crm_master m where {where} order by m.id")
    if limit:
        sql += " limit %s"
        params = params + [int(limit)]
    return db.query(sql, tuple(params))


def describe(company: dict, spec: dict, target_campaign: str | None = None) -> dict:
    """Count + what the carve looks like, for Talk and for the card."""
    where, params = _where(company, spec or {}, target_campaign)
    n = (db.one(f"select count(*) n from crm_master m where {where}", tuple(params)) or {}).get("n", 0)
    titles = db.query(f"select m.job_title t, count(*) n from crm_master m where {where} and coalesce(m.job_title,'')<>'' "
                      "group by 1 order by 2 desc limit 8", tuple(params))
    cos = db.query(f"select m.company_name c, count(*) n from crm_master m where {where} and coalesce(m.company_name,'')<>'' "
                   "group by 1 order by 2 desc limit 8", tuple(params))
    age = int(((cfg(company["id"]).get("verify") or {}).get("max_age_days")) or 90)
    unchecked = (db.one(f"select count(*) n from crm_master m where {where} and (m.email_check is null or "
                        "m.email_check = 'unknown' or m.email_checked_at < now() - make_interval(days => %s))",
                        tuple(params) + (age,)) or {}).get("n", 0)
    return {"count": int(n), "to_check": int(unchecked), "check_credits": round(int(unchecked) * 0.25, 2),
            "top_titles": [f"{r['t']} ({r['n']})" for r in titles],
            "top_companies": [f"{r['c']} ({r['n']})" for r in cos]}


# ---------------------------------------------------------------- the campaign card

SEQUENCE_CONTRACT = (
    "OUTPUT FORMAT (the send reads it by code, so keep it exactly): one block per email, in order:\n"
    "EMAIL 1 | DAY 0\nSUBJECT: <subject>\nBODY:\n<plain-text body>\n\n"
    "EMAIL 2 | DAY <n>\nSUBJECT: <its own subject>\nBODY:\n<body>\n"
    "...and so on. DAY = days after email 1.\n"
    "EVERY EMAIL IS A FRESH EMAIL (owner, 1 Dec 2026): each has its OWN subject (never empty, never 'Re:'), so it "
    "arrives as a new email, not a reply under the last one. Each stands entirely on its own: never refer to an "
    "earlier email, note or message ('following up', 'my note last week', 'circling back', 'as I mentioned', "
    "'bumping this', 'in case you missed'), and never assume they read one.\n"
    "PERSONALISATION, filled per person by code; these two are the ONLY merge tags allowed, never in a subject:\n"
    "- {{greeting}} alone on the first line of EVERY body. It becomes 'Hello Sam,' or just 'Hello,' when we do not "
    "have a usable first name. Write no other greeting and never {{firstName}}.\n"
    "- {{companyRef}} for their company, mid-sentence only, where 'your team' would read just as naturally (it "
    "becomes the company name, or 'your team' when we do not have one). Never start a sentence with it, never "
    "write {{companyName}}, never 'at {{companyRef}}' or a possessive of it.\n"
    "OPT-OUT, in EVERY email, as the LAST line of the body, AFTER the sign-off and the name (a blank line above "
    "it), word for word as the skill's OPT-OUT LINE rule gives it (they reply \"out\" and are never messaged "
    "again).\n"
    "Plain text only (no markdown, no HTML): blank lines between paragraphs, links written out in full. Nothing "
    "before EMAIL 1 and nothing after the last body.")

# THE OPT-OUT IS A GUARANTEE, NOT A STYLE (owner, 1 Dec 2026: "we should be ethical ... respond with out, and we won't
# message you anymore"). Every email must offer it, and a reply that says only that is honoured by code, never left to
# a model's reading.
_OPTOUT_LINE = re.compile(r"\b(?:reply|respond|answer)\b[^\n]{0,60}?[\"'“‘]?\bout\b[\"'”’]?", re.I)
_OPTOUT_REPLY = re.compile(r"^\W*(?:out|opt[\s-]?out|stop|unsubscribe|remove(?:\s+me)?|take me off(?:\s+your list)?|"
                           r"no thanks?|not interested)\W*$", re.I)


def is_optout(text: str) -> bool:
    return bool(_OPTOUT_REPLY.match((text or "").strip()[:80]))

# The only merge tags a Cortex sequence may use. Instantly leaves a field EMPTY when a lead has no value
# ("Hello ,", a missing company), so the person's words are computed by code per lead (`lead_vars`) and always
# carry a value: no name means no name in the email, never a blank (owner, 1 Dec 2026).
MERGE_TAGS = ("greeting", "companyRef")
_TAG = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")
_HONORIFIC = re.compile(r"^(?:dr|mr|mrs|ms|miss|eng|engr|prof|sheikh|sh|adv|capt|h\.?e)\.?\s+", re.I)
_ROLE_WORDS = {"sales", "info", "admin", "marketing", "team", "hello", "contact", "office", "hr", "accounts",
               "support", "enquiries", "reception", "manager", "customer", "service", "media", "pr"}
_LEGAL = {"llc", "fz", "fze", "fzco", "fzllc", "llcfz", "llcfze", "llcopc", "opc", "ltd", "limited", "pvt", "plc",
          "inc", "gmbh", "co", "spc", "smc", "est", "wll", "dmcc", "pjsc", "psc", "bv", "sarl", "srl", "ag", "sa"}


def clean_first(v) -> str:
    """A first name we would greet someone by, or '' (an initial, a role mailbox, digits, junk: no name)."""
    s = re.sub(r"\(.*?\)", " ", str(v or "")).strip()
    s = _HONORIFIC.sub("", s).strip()
    s = (s.split() or [""])[0].strip(".,'-_")
    if len(s) < 2 or not re.fullmatch(r"[^\W\d_]+(?:['-][^\W\d_]+)*", s) or s.lower() in _ROLE_WORDS:
        return ""
    return s.capitalize() if (s.isupper() or s.islower()) else s


def clean_company(v) -> str:
    """A company name as a person would say it (legal suffixes and brackets dropped), or '' (a domain, an email,
    a number, nothing)."""
    s = re.sub(r"\(.*?\)?$|\(.*?\)", " ", str(v or "")).strip()
    if not s or "@" in s or re.search(r"https?://|www\.", s, re.I) or re.fullmatch(r"[\w-]+(?:\.[a-z]{2,})+", s, re.I):
        return ""
    toks = s.split()
    while toks and (re.sub(r"[.\-,&]", "", toks[-1]).lower() in _LEGAL or not re.sub(r"[.\-,&]", "", toks[-1])):
        toks.pop()
    s = " ".join(toks).strip(" ,.-&")
    if len(s) < 2 or not re.search(r"[^\W\d_]", s):
        return ""
    return s


def lead_vars(first, company) -> dict:
    f, c = clean_first(first), clean_company(company)
    return {"greeting": f"Hello {f}," if f else "Hello,", "companyRef": c or "your team"}


def _media(ids) -> list[dict]:
    ids = [int(x) for x in (ids or []) if str(x).strip().isdigit()]
    if not ids:
        return []
    rows = db.query("select id, title, watch_url, youtube_video_id, client, ai_production, "
                    "profile->>'summary' summary from media_assets where id = any(%s)", (ids,))
    by = {r["id"]: r for r in rows}
    out = []
    for i in ids:
        r = by.get(i)
        if r:
            url = r.get("watch_url") or (f"https://www.youtube.com/watch?v={r['youtube_video_id']}"
                                          if r.get("youtube_video_id") else "")
            if url:
                out.append({"id": i, "title": r["title"], "url": url, "client": r.get("client") or "",
                            "ai": r.get("ai_production"), "summary": (r.get("summary") or "")[:400]})
    return out


def films_block(films: list[dict]) -> str:
    """The films the writer may use, IN THE ORDER GIVEN, each with what the library says it is, so every email
    can name and describe its own film truthfully (owner, 1 Dec 2026: a different film in every email)."""
    if not films:
        return "No sample links were chosen for this campaign: do not include any film link."
    lines = []
    for n, f in enumerate(films, 1):
        facts = [f"client: {f['client']}" if f.get("client") else "",
                 {True: "AI production: yes", False: "AI production: not marked in the library"}.get(f.get("ai"), "")]
        lines.append(f"{n}. media {f['id']}: {f['title']} ({'; '.join(x for x in facts if x)}): {f['url']}"
                     + (f"\n   What the library says it is: {f['summary']}" if f.get("summary") else ""))
    return ("REAL SAMPLE FILMS, in this order (from the media library; never any other link, never invent one; "
            "describe a film only from what is written here):\n" + "\n".join(lines))


_FILMS_RX = re.compile(r"(?:REAL SAMPLE (?:LINKS|FILMS).*?|No sample links were chosen[^\n]*)(?=\n\n|\Z)", re.S)


def set_films(task_id: int, media_ids) -> dict:
    """Swap the films on an open campaign card (the brief and the stored ids); the redraft is the caller's
    correction. Refuses a launched card."""
    t = store.get_task(task_id)
    if not t or t.get("kind") != "instantly_campaign":
        raise ValueError(f"card #{task_id} is not a cold campaign card")
    if t.get("status") not in ("new", "drafting", "awaiting_approval", "awaiting_correction"):
        raise ValueError(f"card #{task_id} is {t.get('status')}: its films can no longer change")
    films = _media(media_ids)
    rq = dict(t.get("request") or {})
    brief = rq.get("brief") or ""
    blk = films_block(films)
    rq["brief"] = (_FILMS_RX.sub(lambda m: blk, brief, count=1) if _FILMS_RX.search(brief)
                   else brief + "\n\n" + blk)
    rq["instantly"] = {**(rq.get("instantly") or {}), "media_ids": [f["id"] for f in films]}
    store.update_task(task_id, request=rq)
    return {"films": [f"{f['id']} {f['title']}" for f in films]}


def plan_campaign(company: dict, name: str, spec: dict, media_ids=None, notes: str = "",
                  target_campaign_id: str = "", limit: int | None = None, actor: str = "owner") -> dict:
    """Raise the campaign card. Returns {task_id, count, ...} or {error}."""
    c = cfg(company["id"])
    if not c.get("sender_match"):
        return {"error": f"{company['name']} has no Instantly config on its profile (data.instantly)."}
    skill = store.get_skill_by_key(company["id"], SKILL_KEY)
    if not skill:
        return {"error": f"{company['name']} has no {SKILL_KEY} skill."}
    target_name = None
    if target_campaign_id:
        tc = api("GET", f"/campaigns/{target_campaign_id}")
        target_name = tc.get("name")
        if tc.get("status") not in (0, None):
            return {"error": f"Instantly campaign '{target_name}' is not a draft (status {tc.get('status')}); "
                             "only a draft can be rebuilt by Cortex."}
    busy = stale_lists(_spec_lists(spec))
    if busy:
        return {"error": "These lists belong to a campaign still running in Instantly, so their people are mid-"
                         "sequence: " + ", ".join(busy) + ". End or delete that campaign first."}
    d = describe(company, spec, target_name)
    if not d["count"]:
        return {"error": "Nobody sendable matches that audience after suppression.", **d}
    pl = plan_details()
    room = max(0, int(pl.get("lead_limit") or 0) - int(pl.get("lead_count") or 0)) if pl else None
    n = min(d["count"], int(limit)) if limit else d["count"]
    snd = senders(company["id"])
    if not snd:
        return {"error": "No active Instantly sending mailboxes match this company's sender_match."}
    sender = f"{snd[0].get('first_name') or ''} {snd[0].get('last_name') or ''}".strip()
    films = _media(media_ids)
    lines = [f"Write the email sequence for a NEW cold email campaign: '{name}'.",
             f"AUDIENCE: {n} people from our CRM" + (f" (filters: {json.dumps(spec)})" if spec else "")
             + ". Most common titles: " + "; ".join(d["top_titles"][:6])
             + ". Most common companies: " + "; ".join(d["top_companies"][:6]) + ".",
             f"SENT AS: {sender}, from the company's own outreach mailboxes. Sign off as that person." if sender else "",
             films_block(films),
             # NO BOOKING LINK IN A COLD EMAIL (owner, 17 Dec 2026): they reply; the link comes in our reply
             "NO BOOKING LINK: invite them to reply to the email; never include or mention a booking or calendar link.",
             ("OWNER'S NOTES FOR THIS CAMPAIGN: " + notes) if notes else "",
             "Follow this skill's standing rules for cadence, sender, offer, samples and what we never say.",
             SEQUENCE_CONTRACT]
    req = {"brief": "\n\n".join(x for x in lines if x),
           "instantly": {"name": name, "spec": spec or {}, "limit": limit, "count": n, "media_ids": [f["id"] for f in films],
                         "target_campaign_id": target_campaign_id or None, "target_name": target_name,
                         "senders": len(snd), "planned_by": actor}}
    t = store.create_task(company["id"], skill["id"], "instantly_campaign", req)
    title = f"Cold campaign: {name} ({n:,} people, {len(snd)} mailboxes)"
    store.update_task(t["id"], title=title[:200])
    warn = ""
    if room is not None and n > room:
        warn = f"Instantly has room for only {room:,} more leads (plan cap); approval will upload {room:,}."
    return {"task_id": t["id"], "count": n, "senders": len(snd), "lead_room": room, "warning": warn,
            "films": films, **{k: d[k] for k in ("top_titles", "top_companies")}}


# a cold email that points back at an earlier one ("following up on my note") reads as a chase (owner, 1 Dec 2026)
_CHASE = re.compile(r"\b(?:follow(?:ing)?[- ]up|circling back|circle back|bumping|as (?:I|we) mentioned|"
                    r"(?:my|our) (?:last|previous|earlier|recent) (?:email|note|message|mail)|"
                    r"(?:last|previous|earlier) (?:email|note|message)|in case (?:you|it) missed|"
                    r"did ?n[o']?t hear back|have ?n[o']?t heard back|check(?:ing)? in again|resending|re-sharing|"
                    # card 2069's first fresh redraft still said these (owner, 1 Dec 2026)
                    r"still worth|one (?:more|last|final) (?:reference|example|film|look|note|try)|last note)\b",
                    re.I)
# NO BOOKING LINK IN A COLD EMAIL (owner, 17 Dec 2026: "we don't know who we're communicating with"): a step that
# carries or mentions a booking/calendar link is refused; they reply, and the link is offered in our reply
_BOOKING = re.compile(r"calendar\.app\.google|calendly\.com|cal\.com/|tidycal|hubspot\.com/meetings|"
                      r"\bbook(?:ing)? (?:a |your )?(?:time|call|slot|meeting)\b|\bbooking link\b|"
                      r"\bpick a time\b|\bschedule a (?:short )?call\b", re.I)
_STEP = re.compile(r"^\s*EMAIL\s+(\d+)\s*\|\s*DAY\s+(\d+)\s*$", re.I | re.M)


def parse_sequence(draft: str) -> list[dict]:
    """The card's text -> steps [{day, subject, body}]. Raises ValueError if the contract was not kept."""
    marks = list(_STEP.finditer(draft or ""))
    if not marks:
        raise ValueError("no 'EMAIL n | DAY d' blocks found in the card")
    steps = []
    for i, m in enumerate(marks):
        chunk = draft[m.end(): marks[i + 1].start() if i + 1 < len(marks) else len(draft)]
        sm = re.search(r"^\s*SUBJECT:[ \t]*(.*)$", chunk, re.I | re.M)
        bm = re.search(r"^\s*BODY:[ \t]*\n?", chunk, re.I | re.M)
        if not bm:
            raise ValueError(f"email {m.group(1)} has no BODY:")
        body = chunk[bm.end():].strip()
        if not body:
            raise ValueError(f"email {m.group(1)} has an empty body")
        steps.append({"day": int(m.group(2)), "subject": (sm.group(1).strip() if sm else ""), "body": body})
    for n, s in enumerate(steps, 1):   # a tag Instantly cannot fill for everyone never reaches a prospect
        # fresh emails, never a chase (owner, 1 Dec 2026): an empty subject threads it under the last one
        if not s["subject"] or re.match(r"^\s*(?:re|fw|fwd)\s*:", s["subject"], re.I):
            raise ValueError(f"email {n} has no subject of its own; every email arrives as a fresh email")
        chase = _CHASE.search(s["body"]) or _CHASE.search(s["subject"])
        if chase:
            raise ValueError(f"email {n} refers back to an earlier email ('{chase.group(0)}'); each one stands alone")
        book = _BOOKING.search(s["body"])
        if book:
            raise ValueError(f"email {n} offers a booking link ('{book.group(0)}'); cold emails invite a reply instead")
        if _TAG.search(s["subject"]):
            raise ValueError(f"email {n}'s subject uses a merge tag; subjects carry none")
        bad = sorted({t for t in _TAG.findall(s["body"]) if t not in MERGE_TAGS})
        if bad:
            raise ValueError(f"email {n} uses {', '.join('{{' + b + '}}' for b in bad)}: only {{greeting}} and "
                             "{{companyRef}} are filled for every person")
        if not s["body"].lstrip().startswith("{{greeting}}"):
            raise ValueError(f"email {n} does not open with {{greeting}} on its first line")
        if not _OPTOUT_LINE.search(s["body"]):
            raise ValueError(f"email {n} has no opt-out line (reply \"out\" and we will not message them again)")
        _last = [ln for ln in s["body"].splitlines() if ln.strip()][-1]
        if not _OPTOUT_LINE.search(_last):   # owner, 1 Dec 2026: after the sign-off, at the very bottom
            raise ValueError(f"email {n}'s opt-out line is not the last line, after the sign-off")
    days = [s["day"] for s in steps]
    if days != sorted(days):
        raise ValueError("the DAY numbers are not in order")
    return steps


_URL = re.compile(r"(https?://[^\s<>\"]+)")


def to_html(text: str) -> str:
    """Plain text -> Instantly's div-per-line HTML; URLs become links, merge tags pass through untouched."""
    out = []
    for line in (text or "").strip().split("\n"):
        if not line.strip():
            out.append("<div><br /></div>")
            continue
        esc = _html.escape(line.rstrip(), quote=False)
        esc = _URL.sub(lambda m: f'<a href="{m.group(1)}">{m.group(1)}</a>', esc)
        out.append(f"<div>{esc}</div>")
    return "".join(out)


def build_sequence(steps: list[dict]) -> list[dict]:
    """Instantly's `delay` on a step = days to wait AFTER it before the next one."""
    out = []
    for i, s in enumerate(steps):
        nxt = steps[i + 1]["day"] if i + 1 < len(steps) else s["day"] + 1
        out.append({"type": "email", "delay": max(1, nxt - s["day"]),
                    "variants": [{"subject": s["subject"], "body": to_html(s["body"])}]})
    return [{"steps": out}]


def _schedule(c: dict) -> dict:
    s = c.get("schedule") or {}
    days = s.get("days") or [1, 2, 3, 4]
    return {"schedules": [{"name": s.get("name") or "Business hours",
                           "timing": {"from": s.get("from") or "09:00", "to": s.get("to") or "17:00"},
                           "days": {str(int(d)): True for d in days},
                           "timezone": s.get("timezone") or "Asia/Dubai"}]}


def campaign_leads(cid: str) -> list[dict]:
    items, after = [], None
    while True:
        b = {"campaign": cid, "limit": 100}
        if after:
            b["starting_after"] = after
        d = api("POST", "/leads/list", b)
        items += d.get("items") or []
        after = d.get("next_starting_after")
        if not after or not d.get("items"):
            return items


_NEVER_MOVE = (-1, -2, -3)    # bounced, unsubscribed, skipped: never put back in front of a campaign


def workspace_leads() -> list[dict]:
    """Every lead record in the workspace (campaign leads AND lead-list leads), paged."""
    items, after = [], None
    while True:
        b = {"limit": 100}
        if after:
            b["starting_after"] = after
        d = api("POST", "/leads/list", b)
        items += d.get("items") or []
        after = d.get("next_starting_after")
        if not after or not d.get("items"):
            return items


def _wait_job(job: dict, timeout: int = 900) -> str:
    jid = (job or {}).get("id")
    if not jid:
        return "unknown"
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            st = (api("GET", f"/background-jobs/{jid}") or {}).get("status") or ""
        except RuntimeError:
            st = ""
        if st in ("success", "failed", "completed", "error"):
            return st
        time.sleep(5)
    return "timeout"


# ---------------------------------------------------------------- address checks

# EVERY ADDRESS IS CHECKED BEFORE A CAMPAIGN SENDS TO IT (owner, 3 Dec 2026). Card 2069 went live with 1,101 Dubai
# marketing managers from a June Super Search that nothing had re-checked: 12% of their first sends bounced and
# Instantly paused the campaign. Instantly's checker (0.25 credit an address) said 139 were dead and 496 catch-all
# (the domain accepts any address, so the person cannot be confirmed; 7.7% of those bounced against 2% of the
# confirmed). The verdict is stamped on the contact (`crm_master.email_check` + `email_checked_at`); the verdicts
# in `instantly.verify.hold` (default invalid + catch_all) never enter a carve and are taken out of the campaign.
# A verdict older than `instantly.verify.max_age_days` (default 90), or "unknown", is checked again.
CHECKS = ("valid", "catch_all", "invalid", "unknown")


def held_checks(c: dict) -> list[str]:
    v = (c or {}).get("verify") or {}
    return [str(x) for x in (v.get("hold") or ["invalid", "catch_all"]) if str(x) in CHECKS]


def check_verdict(r: dict) -> str:
    """Instantly's answer -> one of CHECKS. Only a plain 'verified' on a domain that does not accept everything
    counts as valid."""
    st = str((r or {}).get("verification_status") or "").lower()
    if st == "invalid":
        return "invalid"
    if st == "verified":
        return "catch_all" if (r or {}).get("catch_all") else "valid"
    return "unknown"


def check_address(email: str, wait: int = 90) -> str:
    try:
        r = api("POST", "/email-verification", {"email": email})
        t0 = time.time()
        while str(r.get("verification_status") or "").lower() == "pending" and time.time() - t0 < wait:
            time.sleep(5)
            r = api("GET", "/email-verification/" + urllib.request.quote(email))
    except RuntimeError as e:
        if "credit" in str(e).lower():
            raise RuntimeError(f"Instantly refused the address check (credits?): {str(e)[:200]}")
        return "unknown"
    return check_verdict(r)


def fresh_checks(emails, max_age_days: int) -> dict:
    """{email: verdict} for addresses whose stamped check is recent enough to trust ('unknown' never is)."""
    em = sorted({e.strip().lower() for e in emails if e})
    if not em:
        return {}
    rows = db.query("select lower(email) e, email_check c from crm_master where lower(email) = any(%s) "
                    "and email_check is not null and email_check <> 'unknown' "
                    "and email_checked_at > now() - make_interval(days => %s)", (em, int(max_age_days)))
    return {r["e"]: r["c"] for r in rows}


def stamp_checks(verdicts: dict) -> None:
    now = datetime.now(timezone.utc).isoformat()
    for v in CHECKS:
        em = [e for e, x in verdicts.items() if x == v]
        if em:
            db.execute("update crm_master set email_check=%s, email_checked_at=now(), "
                       "history = coalesce(history,'[]'::jsonb) || %s::jsonb, updated_at=now() "
                       "where lower(email) = any(%s)",
                       (v, json.dumps([{"ts": now, "event": "email_check", "text": f"Address check: {v}"}]), em))


def verify_emails(company_id: int, emails) -> dict:
    """Check every address without a recent verdict (Instantly, 6 at a time), stamp the CRM, and return
    {verdicts: {email: verdict}, checked: n, held: [emails], credits_used}."""
    from concurrent.futures import ThreadPoolExecutor
    ensure_schema()
    c = cfg(company_id)
    v = c.get("verify") or {}
    em = sorted({e.strip().lower() for e in emails if e})
    have = fresh_checks(em, int(v.get("max_age_days") or 90))
    todo = [e for e in em if e not in have]
    before = (plan_details() or {}).get("credits_available") if todo else None
    got: dict = {}
    # EACH CHECK IS SAVED AS IT LANDS (3 Dec 2026): stamping only at the end lost every paid check when a 4,000-address
    # run was stopped halfway; a stopped run now picks up where it left off
    with ThreadPoolExecutor(int(v.get("parallel") or 6)) as ex:
        for i in range(0, len(todo), 50):
            part = todo[i:i + 50]
            chunk = dict(zip(part, ex.map(check_address, part)))
            stamp_checks(chunk)
            got.update(chunk)
    after = (plan_details() or {}).get("credits_available") if todo else None
    verdicts = {**have, **got}
    hold = set(held_checks(c)) | {"unknown"}
    return {"verdicts": verdicts, "checked": len(todo),
            "held": sorted(e for e, x in verdicts.items() if x in hold),
            "counts": {k: sum(1 for x in verdicts.values() if x == k) for k in CHECKS},
            "credits_used": round(before - after, 2) if before is not None and after is not None else None}


def verify_campaign(cid: str, company: dict) -> dict:
    """Check every lead in a campaign that can still be sent to, and take out the held ones (they stay in the CRM,
    stamped). Bounced, unsubscribed and replied leads are left as they are. For a campaign that is already live or
    paused (card 2069, 3 Dec 2026); `launch` checks the carve before uploading."""
    leads = [ld for ld in campaign_leads(cid)
             if ld.get("status") not in _NEVER_MOVE and not int(ld.get("email_reply_count") or 0)]
    r = verify_emails(company["id"], [ld.get("email") for ld in leads])
    held = set(r["held"])
    removed = 0
    for ld in leads:
        if (ld.get("email") or "").strip().lower() in held:
            api("DELETE", f"/leads/{ld['id']}")
            removed += 1
    return {**{k: v for k, v in r.items() if k != "verdicts"}, "removed": removed, "held": len(held)}


def move_into(cid: str, emails) -> dict:
    """PEOPLE INSTANTLY ALREADY HOLDS ARE MOVED, NOT UPLOADED (2 Dec 2026, card 2069). `/leads/add` skips anyone the
    workspace already has, so ~4,000 agency heads sitting in an old paused campaign were silently left out. This
    moves each one's existing record into `cid` (from its campaign, else its lead list; a moved lead starts the new
    sequence as active), never a bounced, unsubscribed or skipped one. Returns {moved, refused, jobs}."""
    want = {e.strip().lower() for e in emails if e}
    if not want:
        return {"moved": 0, "refused": [], "jobs": []}
    src: dict[tuple, list] = {}
    refused, chosen = [], set()
    for ld in workspace_leads():
        em = (ld.get("email") or "").strip().lower()
        if em not in want or em in chosen or ld.get("campaign") == cid:
            continue
        if ld.get("status") in _NEVER_MOVE:
            refused.append(em)
            continue
        key = ("campaign", ld["campaign"]) if ld.get("campaign") else (("list_id", ld["list_id"]) if ld.get("list_id") else None)
        if key:
            src.setdefault(key, []).append(ld["id"])
            chosen.add(em)
    jobs = []
    for (field, sid), ids in src.items():
        for i in range(0, len(ids), 1000):
            j = api("POST", "/leads/move", {"ids": ids[i:i + 1000], field: sid, "to_campaign_id": cid})
            jobs.append(_wait_job(j))
    return {"moved": len(chosen), "refused": sorted(set(refused) - chosen), "jobs": jobs}


def launch_bg(task: dict, company: dict, actor: str = "owner") -> None:
    """Launch on a thread: re-checking a draft's leads one by one takes minutes. The card shows 'sending' until a
    notice says it is live, or it goes back to the Inbox saying why (nothing is started on a failure)."""
    import threading
    from . import notifications

    def _run():
        try:
            r = launch(task, company, actor)
            notifications.notify(f"Live in Instantly: {r['name']}",
                                 f"{r['carved']:,} people on {r['senders']} mailboxes, {r['steps']} emails. "
                                 f"{r.get('in_campaign', r['carved']):,} in the campaign ({r['uploaded']:,} uploaded, "
                                 f"{r.get('moved', 0):,} moved in from older campaigns or lists), "
                                 f"{r.get('removed', 0):,} suppressed leads taken out of the "
                                 f"draft, {r.get('fixed', 0):,} given their greeting and company fields. "
                                 f"Address check: {r.get('checked', 0):,} checked, {r.get('held_by_check', 0):,} "
                                 f"dead or catch-all left out (marked in the CRM).",
                                 category="approval", company_id=company["id"], target_type="task", target_id=str(task["id"]))
        except Exception as e:  # noqa: BLE001
            store.update_task(task["id"], status="awaiting_approval", last_status=str(e)[:300])
            notifications.notify(f"Instantly launch stopped: {task.get('title') or task['id']}",
                                 f"Nothing was started. {str(e)[:400]}", priority="high", category="approval",
                                 company_id=company["id"], target_type="task", target_id=str(task["id"]))
    threading.Thread(target=_run, name=f"instantly-launch-{task['id']}", daemon=True).start()


def launch(task: dict, company: dict, actor: str = "owner") -> dict:
    """Approved: create (or rebuild a draft) campaign, upload the re-carved audience, activate. Returns a summary."""
    rq = task.get("request") or {}
    ic = rq.get("instantly") or {}
    steps = parse_sequence(task.get("draft") or "")
    c = cfg(company["id"])
    snd = senders(company["id"])
    if not snd:
        raise RuntimeError("no active sending mailboxes for this company")
    body = {"name": ic.get("name") or task.get("title") or "Cortex campaign",
            "campaign_schedule": _schedule(c), "sequences": build_sequence(steps),
            "email_list": [a["email"] for a in snd], "stop_on_reply": True,
            "link_tracking": False, "open_tracking": False,
            "daily_limit": int(c.get("campaign_daily_limit") or 30 * len(snd))}
    target = ic.get("target_campaign_id")
    if target:
        cur = api("GET", f"/campaigns/{target}")
        if cur.get("status") not in (0, None):
            raise RuntimeError(f"Instantly campaign '{cur.get('name')}' is no longer a draft")
        # the card's name wins: it says who the campaign goes to (owner, 1 Dec 2026); the draft's old name is only
        # how its leads were found
        body["name"] = ic.get("name") or cur.get("name") or body["name"]
        camp = api("PATCH", f"/campaigns/{target}", body)
        cid = target
    else:
        camp = api("POST", "/campaigns", body)
        cid = camp.get("id")
        if not cid:
            raise RuntimeError(f"Instantly did not return a campaign id: {str(camp)[:200]}")
    busy = stale_lists(_spec_lists(ic.get("spec") or {}))
    if busy:
        raise RuntimeError("a list on this card belongs to a campaign now running in Instantly: " + ", ".join(busy))
    pl = plan_details()
    room = max(0, int(pl.get("lead_limit") or 0) - int(pl.get("lead_count") or 0)) if pl else None
    lim = ic.get("limit")
    if room is not None and not target:   # leads already in a draft are already counted in the cap
        lim = min(int(lim), room) if lim else room
    people = audience(company, ic.get("spec") or {}, lim, ic.get("target_name"))
    # EVERY ADDRESS IS CHECKED BEFORE IT IS SENT TO (owner, 3 Dec 2026): dead and held (catch-all) addresses are
    # stamped on the contact and left out; the merge-field walk below then takes them out of a draft as well
    chk = verify_emails(company["id"], [p["email"] for p in people])
    held = set(chk["held"])
    people = [p for p in people if p["email"].strip().lower() not in held]
    if not people:
        raise RuntimeError("no address on this card passed the check; the campaign was NOT started")
    want ={p["email"].strip().lower(): lead_vars(p.get("first_name"), p.get("company_name")) for p in people}
    uploaded = skipped = 0
    for i in range(0, len(people), 500):
        batch = [{"email": p["email"].strip(), "first_name": clean_first(p.get("first_name")),
                  "last_name": (p.get("last_name") or "").strip(), "company_name": clean_company(p.get("company_name")),
                  "website": (p.get("website") or "").strip(),
                  "custom_variables": {"jobTitle": (p.get("job_title") or "")[:120],
                                       **want[p["email"].strip().lower()]}} for p in people[i:i + 500]]
        r = api("POST", "/leads/add", {"campaign_id": cid, "skip_if_in_campaign": True, "leads": batch})
        uploaded += int(r.get("leads_uploaded") or 0)
        skipped += int(r.get("skipped_count") or 0) + int(r.get("duplicated_leads") or 0) + int(r.get("in_blocklist") or 0)
    # anyone the upload skipped because Instantly already holds them (an old campaign, a Super Search list) is MOVED in
    have = {(ld.get("email") or "").strip().lower() for ld in campaign_leads(cid)}
    mv = move_into(cid, set(want) - have) if set(want) - have else {"moved": 0, "refused": []}
    # EVERY LEAD IN THE CAMPAIGN IS CHECKED BEFORE IT STARTS: a draft's existing leads were not uploaded by us, so a
    # suppressed person still in it is REMOVED (stays in the CRM), and anyone missing the personal fields gets them.
    removed = fixed = 0
    for ld in campaign_leads(cid):
        em = (ld.get("email") or "").strip().lower()
        if em not in want:
            api("DELETE", f"/leads/{ld['id']}")
            removed += 1
            continue
        pay = ld.get("payload") or {}
        # the CRM is blank but Instantly's own record has it (Super Search data): use theirs, cleaned the same way
        alt = lead_vars(pay.get("firstName"), pay.get("companyName"))
        if want[em]["greeting"] == "Hello," and alt["greeting"] != "Hello,":
            want[em]["greeting"] = alt["greeting"]
        if want[em]["companyRef"] == "your team" and alt["companyRef"] != "your team":
            want[em]["companyRef"] = alt["companyRef"]
        if any(pay.get(k) != v for k, v in want[em].items()):
            api("PATCH", f"/leads/{ld['id']}", {"custom_variables": want[em]})   # merges; other fields kept
            fixed += 1
    final = campaign_leads(cid)
    missing = [ld.get("email") for ld in final
               if any(not str((ld.get("payload") or {}).get(k) or "").strip() for k in MERGE_TAGS)]
    if missing:
        raise RuntimeError(f"{len(missing)} leads still have no greeting/company field (e.g. {missing[0]}); "
                           "the campaign was NOT started")
    # THE CAMPAIGN HOLDS WHO THE CARD SAYS, OR IT DOES NOT START (2 Dec 2026: 2069 went live with 1,099 of 5,098 and
    # reported success). Only bounced/unsubscribed people Instantly refuses to move may be short.
    inside = {(ld.get("email") or "").strip().lower() for ld in final} & set(want)
    allowed = len(set(mv.get("refused") or []))
    if len(inside) < len(want) - allowed:
        raise RuntimeError(f"the campaign holds {len(inside):,} of the {len(want):,} people on the card "
                           f"({len(want) - len(inside):,} could not be added); it was NOT started")
    api("POST", f"/campaigns/{cid}/activate", {})
    emails = sorted(inside)
    if emails:   # the CRM knows who is in which campaign at once; the 04:00 sync then tracks their status
        db.execute("update crm_master set campaign_name=%s, instantly_lead_status='Active | Not yet contacted', "
                   "history = coalesce(history,'[]'::jsonb) || %s::jsonb, updated_at=now() "
                   "where lower(email) = any(%s)",
                   (body["name"], json.dumps([{"ts": datetime.now(timezone.utc).isoformat(), "event": "instantly_campaign",
                                               "text": f"Added to Instantly campaign '{body['name']}' (card #{task['id']})"}]),
                    [e.lower() for e in emails]))
    res = {"campaign_id": cid, "name": body["name"], "uploaded": uploaded, "skipped": skipped,
           "carved": len(people), "senders": len(snd), "steps": len(steps), "activated_by": actor,
           "removed": removed, "fixed": fixed, "moved": mv.get("moved", 0), "in_campaign": len(inside),
           "refused": len(mv.get("refused") or []), "checked": chk["checked"], "held_by_check": len(held),
           "check_credits": chk.get("credits_used")}
    store.update_task(task["id"], status="done", request={**rq, "instantly": {**ic, "launched": res}})
    return res


# ---------------------------------------------------------------- replies

def ensure_schema() -> None:
    db.execute("create table if not exists instantly_replies (id text primary key, company_id bigint, "
               "lead text, verdict text, task_id bigint, created_at timestamptz not null default now())")
    # EVERY ADDRESS IS CHECKED BEFORE A CAMPAIGN SENDS TO IT (owner, 3 Dec 2026): the verdict lives on the contact
    db.execute("alter table crm_master add column if not exists email_check text, "
               "add column if not exists email_checked_at timestamptz")


_VERDICT_SYS = ("You sort replies to a cold sales email. Answer with JSON {\"verdict\": one of \"auto_reply\" "
                "(out of office, automatic acknowledgement, bounce notice), \"not_interested\" (a no, unsubscribe, "
                "remove me, wrong person with no referral), \"interested\" (wants to talk, asks for info, prices, "
                "samples, a call), \"referral\" (points us to someone else), \"other\" (anything else a person wrote)}, "
                "\"why\": a few words}. Judge only what the reply itself says.")


def classify(subject: str, text: str) -> dict:
    from . import provider
    out = provider.think_json(_VERDICT_SYS, f"Subject: {subject}\n\n{(text or '')[:3000]}",
                              model=provider.MODEL_ROUTER, max_tokens=120, purpose="instantly:reply_verdict")
    v = str(out.get("verdict") or "other").strip().lower()
    return {"verdict": v if v in ("auto_reply", "not_interested", "interested", "referral", "other") else "other",
            "why": str(out.get("why") or "")[:200]}


def _text(e: dict) -> str:
    b = e.get("body")
    if isinstance(b, str):
        try:
            b = json.loads(b)
        except ValueError:
            try:
                import ast
                b = ast.literal_eval(b)
            except Exception:  # noqa: BLE001
                return b
    if isinstance(b, dict):
        t = b.get("text") or ""
        if not t and b.get("html"):
            t = re.sub(r"<[^>]+>", " ", b["html"])
        return _html.unescape(t).strip()
    return str(b or "").strip()


def strip_quoted(text: str) -> str:
    """Their own words only: cut at the first quoted-history marker. Gmail wraps a long "On <date> <name> <address>
    wrote:" over two lines (the Feb 2026 replies all do), so the marker may span one line break."""
    cut = re.split(r"\n\s*(?:On [^\n]{5,200}(?:\n[^\n]{0,80})?wrote:|From: .+|-{2,}\s*Original Message|>)",
                   text or "", maxsplit=1)
    return cut[0].strip()


def thread(lead: str, limit: int = 10) -> list[dict]:
    try:
        d = api("GET", f"/emails?search={urllib.request.quote(lead)}&limit={limit}")
    except Exception:  # noqa: BLE001
        return []
    return d.get("items") or []


_LAST_POLL = {"at": 0.0}


def poll_replies(min_gap: float = 300, force: bool = False) -> dict:
    """New replies in our companies' Instantly mailboxes -> verdict -> CRM + card. Idempotent (instantly_replies)."""
    if not force and time.time() - _LAST_POLL["at"] < min_gap:
        return {}
    _LAST_POLL["at"] = time.time()
    cos = [r for r in db.query("select c.id, c.slug, c.name from companies c join company_profiles p "
                               "on p.company_id=c.id where (p.data->'instantly'->>'replies')::bool is true")]
    if not cos:
        return {}
    ensure_schema()
    since = db.setting_get("instantly_replies_since")
    if not since:   # never replay history: the first run starts the clock
        since = datetime.now(timezone.utc).isoformat()
        db.setting_set("instantly_replies_since", since)
    items = (api("GET", "/emails?email_type=received&limit=100") or {}).get("items") or []
    seen = {r["id"] for r in db.query("select id from instantly_replies where id = any(%s)",
                                      ([e.get("id") for e in items if e.get("id")],))}
    stats = {"cards": 0, "not_interested": 0, "auto": 0}
    for e in sorted(items, key=lambda x: x.get("timestamp_email") or ""):
        eid = e.get("id")
        if not eid or eid in seen or (e.get("timestamp_email") or "")[:19] < str(since)[:19]:
            continue
        co = next((c for c in cos if _owns(cfg(c["id"]), e.get("eaccount"))), None)
        lead = (e.get("lead") or e.get("from_address_email") or "").strip().lower()
        if not co or not lead or _owns(cfg(co["id"]), lead):
            db.execute("insert into instantly_replies (id, company_id, lead, verdict) values (%s,%s,%s,'ignored') "
                       "on conflict do nothing", (eid, co["id"] if co else None, lead))
            continue
        # CLAIMED BEFORE IT IS HANDLED: the webhook (api process) and the 5-minute poll (engine) can both see a
        # new reply; only the one whose insert lands handles it, so a reply never makes two cards.
        if not db.execute("insert into instantly_replies (id, company_id, lead, verdict) values (%s,%s,%s,'claimed') "
                      "on conflict do nothing returning id", (eid, co["id"], lead)):
            continue
        try:
            stats[_handle(co, e, lead)] += 1
        except Exception as ex:  # noqa: BLE001 - one bad reply never stops the rest; released, retried next poll
            db.execute("delete from instantly_replies where id=%s and verdict='claimed'", (eid,))
            print(f"[instantly] reply {eid}: {type(ex).__name__}: {ex}", flush=True)
    return stats


def _handle(co: dict, e: dict, lead: str) -> str:
    from . import crm, notifications
    text = strip_quoted(_text(e)) or _text(e)
    subj = e.get("subject") or ""
    v = ({"verdict": "not_interested", "why": "replied to opt out"} if is_optout(text) else classify(subj, text))
    name = ""
    try:
        fj = e.get("from_address_json")
        fj = json.loads(fj.replace("'", '"')) if isinstance(fj, str) else fj
        name = (fj or [{}])[0].get("name") or ""
    except Exception:  # noqa: BLE001
        pass
    camp = (db.one("select campaign_name from crm_master where lower(email)=%s", (lead,)) or {}).get("campaign_name") or ""
    if v["verdict"] == "auto_reply":
        crm.log_event(lead, "instantly_auto_reply", (subj + ": " + text)[:300], co["slug"])
        db.execute("update instantly_replies set verdict='auto' where id=%s", (e["id"],))
        return "auto"
    if v["verdict"] == "not_interested":
        # PERMANENT SUPPRESSION, NEVER A DELETE: the contact stays, stage Not interested keeps every cold carve away
        db.execute("update crm_master set stage='Not interested', instantly_interest_status='Not interested', "
                   "updated_at=now() where lower(email)=%s", (lead,))
        crm.log_event(lead, "instantly_not_interested", f"Replied to '{camp}': {text[:400]} ({v['why']})", co["slug"])
        db.execute("update instantly_replies set verdict='not_interested' where id=%s", (e["id"],))
        if is_optout(text):
            # AN "OUT" IS SILENT (owner, 7 Dec 2026: "as long as it's working, I don't need to see notifications for
            # that"): the opt-out word is a fact, not a judgement, so it is logged on the contact and nothing else.
            return "not_interested"
        day = datetime.now(_GST).strftime("%Y-%m-%d")
        notifications.notify(f"{co['name']}: cold replies read as not interested",
                             "Replies to cold campaigns that Cortex read as a no (not an 'out'). They are suppressed "
                             "from cold campaigns; open the contact and change the stage if one was misread.",
                             category="crm", company_id=co["id"], dedup_key=f"instantly_no:{co['id']}:{day}",
                             item={"email": lead, "name": name, "text": text[:160]})
        return "not_interested"
    # A PERSON WHO WANTS SOMETHING (owner, 1 Dec 2026): a contact now, tagged "Instantly engaged", stage Engaged,
    # NO opportunity yet (one is made when there is a real need or a booked call, see `engaged_tick` and
    # crm.auto_opportunity), and the reply is drafted from OUR OWN address so the conversation moves to the real inbox
    exists = db.one("select id, stage from crm_master where lower(email)=%s", (lead,))
    if not exists:
        crm.add_inbound_contact({"email": lead, "name": name}, company=co["slug"], classification="lead",
                                stage="Engaged", source="Instantly campaign reply")
    else:
        db.execute("update crm_master set stage='Engaged', updated_at=now() where id=%s and "
                   "coalesce(stage,'') in ('', 'Cold', 'Contacted')", (exists["id"],))
    db.execute("update crm_master set instantly_interest_status='Reply received', "
               "tags = case when coalesce(tags,'[]'::jsonb) ? %s then tags else coalesce(tags,'[]'::jsonb) || %s::jsonb end, "
               "updated_at=now() where lower(email)=%s", (ENGAGED_TAG, json.dumps([ENGAGED_TAG]), lead))
    # logged as an inbound email: every "who spoke last" check in Cortex (gate.py) reads that event
    crm.log_event(lead, "inbound_email", f"Replied to the cold campaign '{camp}' ({v['verdict']}): {text[:600]}",
                  co["slug"])
    tid = _reply_card(co, e, lead, name, subj, text, camp, v)
    db.execute("update instantly_replies set verdict=%s, task_id=%s where id=%s", (v["verdict"], tid, e["id"]))
    return "cards"


ENGAGED_TAG = "Instantly engaged"


def _reply_from(co: dict) -> str:
    c, prof = cfg(co["id"]), profile.get(co["id"]) or {}
    return (c.get("reply_from") or prof.get("reply_from") or "").strip()


def _reply_card(co: dict, e: dict, lead: str, name: str, subj: str, text: str, camp: str, v: dict):
    """An ordinary email card FROM OUR OWN ADDRESS, answering their message by its Message-Id (owner, 1 Dec 2026: "a
    card will come on Cortex from myself, my actual email address"). Their mail client threads it under the cold
    email; the outreach mailbox drops out; from here Cortex's normal email handling carries the conversation."""
    skill = store.get_skill_by_key(co["id"], SKILL_KEY)
    acct = e.get("eaccount") or ""
    frm = _reply_from(co)
    if not name:
        r = db.one("select first_name, last_name from crm_master where lower(email)=%s", (lead,)) or {}
        name = " ".join(x for x in (r.get("first_name"), r.get("last_name")) if x).strip()
    hist, ids = [], []
    for m in sorted(thread(lead), key=lambda x: x.get("timestamp_email") or ""):
        if m.get("message_id"):
            ids.append(m["message_id"])
        who = "THEM" if (m.get("from_address_email") or "").lower() == lead else "US"
        hist.append(f"[{(m.get('timestamp_email') or '')[:10]}] {who}: {strip_quoted(_text(m))[:1200]}")
    if e.get("message_id") and e["message_id"] not in ids:
        ids.append(e["message_id"])
    prof = profile.get(co["id"]) or {}
    brief = "\n\n".join(x for x in [
        f"A prospect replied to our cold email campaign '{camp}'. Write our reply to them.",
        f"The campaign went out from our outreach mailbox {acct} under your name; this reply goes from your own "
        "address and continues the same conversation. Write as the same person, naturally; never mention a change "
        "of address or mailbox.",
        "THE CONVERSATION SO FAR (oldest first):\n" + "\n\n".join(hist[-8:]) if hist else "",
        f"Cortex read their reply as: {v['verdict']} ({v['why']}).",
        f"BOOKING LINK (the only one you may use): {prof.get('meeting_link')}" if prof.get("meeting_link") else "",
        # what to say about price lives on the skill (PRICING, TIMELINE AND REVISIONS, owner 7 Dec 2026), never here
        "Follow this skill's standing rules: the goal is a booked call, never anything free."] if x)
    rq = {"brief": brief, "system_note": f"First reply to a cold campaign reply ('{camp}', from {acct}).",
          "inquiry": {"email": lead, "name": name, "subject": subj, "message": text[:6000]},
          "thread": {"id": "", "msg_id": e.get("message_id") or "", "references": " ".join(ids[-10:])},
          "instantly": {"reply_to_uuid": e["id"], "eaccount": acct, "subject": subj, "campaign": camp,
                        "campaign_id": e.get("campaign_id"), "thread_id": e.get("thread_id")}}
    if frm:
        rq["from_email"] = frm
    t = store.create_card(co["id"], skill["id"], "email_reply", rq, contact=lead)
    if t:
        store.update_task(t["id"], title=f"Cold campaign reply: {name or lead} ({camp})"[:200])
    return (t or {}).get("id")


# ---------------------------------------------------------------- the engaged follow-up track

def _real_need_sys() -> str:
    return ("A prospect who answered our cold email wrote the message below. Is there a REAL piece of work on the table "
            "right now: they describe a project or brief, name a budget, a date or deadline, a specific film or job, or "
            "they ask for or agree to a call or meeting? Interest alone ('looks great', 'send more info', 'maybe later') "
            "is NOT. JSON {\"real\": true|false, \"why\": a few words}.")


def real_need(text: str) -> dict:
    from . import provider
    if not (text or "").strip():
        return {"real": False, "why": "no message"}
    out = provider.think_json(_real_need_sys(), (text or "")[:3000], model=provider.MODEL_ROUTER, max_tokens=80,
                              purpose="instantly:real_need")
    return {"real": bool(out.get("real")), "why": str(out.get("why") or "")[:160]}


def is_engaged(email: str) -> bool:
    r = db.one("select 1 from crm_master where lower(email)=lower(%s) and coalesce(tags,'[]'::jsonb) ? %s",
               ((email or "").strip(), ENGAGED_TAG))
    return bool(r)


def make_opportunity(co: dict, email: str, why: str) -> dict | None:
    """The engaged contact becomes an opportunity (a booked call, or a real need in their words)."""
    from . import crm, notifications
    try:
        p = crm.qualify_opportunity(email, co["slug"])
    except Exception as e:  # noqa: BLE001 (a duplicate deal: one exists, nothing to do)
        print(f"[instantly] opportunity for {email}: {type(e).__name__}: {e}", flush=True)
        return None
    if p:
        crm.log_event(email, "deal_created", f"Opportunity from the cold campaign: {why}", co["slug"])
        notifications.notify(f"New opportunity from a cold reply: {email}", why, category="lead", company_id=co["id"],
                             target_type="deal", target_id=str(p.get("id")), dedup_key=f"instantly_opp:{email}")
    return p


_LAST_ENGAGED = {"at": 0.0}

# RE-ENGAGING EARLIER REPLIERS (owner, 2 Dec 2026). People who answered a cold email with interest BEFORE Cortex read
# Instantly replies (Feb-Mar 2026: calls offered, cost asked, "yes") never heard back and sit at Engaged with nothing
# on the clock: engaged_tick only follows up AFTER we have answered them. Enrolling one puts them on this track:
#   1. ONE personal re-engagement email, grounded in what they actually wrote (their `instantly_reply` events),
#      drafted as a card on its scheduled day (staggered, a few a working day, never forty in one morning);
#   2. if they reply, the normal path takes over (a real need or a booked call makes the opportunity);
#   3. if not, a light touch every `reengage_cadence` days (profile `instantly.reengage_cadence`, default 90).
# THESE ARE PERSONAL EMAILS, NOT A CAMPAIGN (owner, 2 Dec 2026): drafted on the profile's `instantly.reengage_skill`
# (default sales-followup), never the cold-campaign skill, so no opt-out line and no cold rules; they share our
# showcase films (`instantly.reengage_films`, media ids). What they say is that skill's RE-ENGAGING AN EARLIER REPLY /
# LIGHT TOUCH rules, never this code. Skipping one of these cards stops
# that person's track. The schedule is setting `instantly_reengage:<slug>` {email: {due, drafted, stopped, why}}.
REENGAGE_KEY = "instantly_reengage:{slug}"
REENGAGE_HOUR_GST = 10


def _working_days(start: datetime, n: int) -> list[datetime]:
    """The next n Mon-Fri dates on or after start (UAE working week)."""
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def reengage_enrol(company_id: int, emails: list[str], per_day: int = 4, start: datetime | None = None) -> dict:
    """Puts these Engaged contacts on the re-engagement track, first emails staggered `per_day` a working day from
    `start` (default tomorrow) at 10:00 Dubai. Re-enrolling never moves a date already set. Returns the schedule."""
    co = store.get_company(company_id) or {}
    key = REENGAGE_KEY.format(slug=co.get("slug"))
    sched = dict(db.setting_get(key) or {})
    fresh = [e.strip().lower() for e in emails if e and "@" in e and e.strip().lower() not in sched]
    base = (start or datetime.now(timezone.utc) + timedelta(days=1)).astimezone(timezone(timedelta(hours=4)))
    base = base.replace(hour=REENGAGE_HOUR_GST, minute=0, second=0, microsecond=0)
    days = _working_days(base, max(1, -(-len(fresh) // max(1, per_day))))
    for i, em in enumerate(fresh):
        sched[em] = {"due": (days[i // max(1, per_day)] + timedelta(minutes=20 * (i % per_day))).isoformat(),
                     "enrolled": datetime.now(timezone.utc).isoformat()}
    db.setting_set(key, sched)
    return sched


def reengage_stop(company_id: int, email: str, why: str) -> None:
    co = store.get_company(company_id) or {}
    key = REENGAGE_KEY.format(slug=co.get("slug"))
    sched = dict(db.setting_get(key) or {})
    em = (email or "").strip().lower()
    if em in sched and not sched[em].get("stopped"):
        sched[em] = {**sched[em], "stopped": datetime.now(timezone.utc).isoformat(), "why": why[:200]}
        db.setting_set(key, sched)


def their_replies(hist) -> list[dict]:
    """What they wrote to our cold campaigns, oldest first: [{at, campaign, verdict, text}] from `instantly_reply`
    events. The text is theirs, cut at the quoted email below it."""
    out = []
    for h in hist if isinstance(hist, list) else []:
        if h.get("event") != "instantly_reply":
            continue
        t = str(h.get("text") or "")
        m = re.match(r"Replied to '(.*?)' \((.*?)\):\s*(.*)\Z", t, re.S)
        camp, verdict, body = (m.group(1), m.group(2), m.group(3)) if m else ("", "", t)
        out.append({"at": str(h.get("ts") or "")[:10], "campaign": camp, "verdict": verdict,
                    "text": strip_quoted(body)[:900]})
    return sorted(out, key=lambda x: x["at"])


def _films_block(films: list[dict], films_sent: list[str]) -> str:
    sent = set(films_sent or [])
    fresh = [f for f in films if f["url"] not in sent]
    if not fresh:
        return ""
    return ("\nOUR WORK TO SHARE (real links, the only ones you may use; pick two or three they have not been sent):\n"
            + "\n".join(f"- {f['title']}: {f['url']}" + (f" ({f['summary'][:160]})" if f.get("summary") else "")
                        for f in fresh))


def _reengage_brief(name: str, company: str, replies: list[dict], films_sent: list[str],
                    films: list[dict] | None = None) -> str:
    said = "\n".join(f"- {r['at']} (to our '{r['campaign']}' email; read as: {r['verdict']}):\n{r['text']}"
                     for r in replies) or "- (their words were not kept; we only know they replied with interest)"
    return ("RE-ENGAGEMENT EMAIL to " + (name or "this person") + (f" at {company}" if company else "")
            + ", who answered one of our cold emails with interest earlier this year. Re-engage them confidently, as "
            "the natural next step: never apologise for the gap. Follow this skill's RE-ENGAGING AN EARLIER REPLY rule. WHAT THEY WROTE TO US (their own words, "
            "the only facts about them you have):\n" + said
            + "\nThis is background only. Do NOT quote it back or bring up times, dates or a meeting they offered; we "
            "do not know whether any call took place, so never claim either." + _films_block(films or [], films_sent))


def _light_brief(name: str, n: int, films_sent: list[str], films: list[dict] | None = None) -> str:
    return (f"LIGHT TOUCH {n} to {name or 'this person'}: they answered one of our emails with interest earlier, we "
            "wrote to them again and they have not replied. Follow this skill's LIGHT TOUCH rule."
            + _films_block(films or [], films_sent))


def _reengage_skill(co: dict) -> dict | None:
    c = cfg(co["id"])
    return (store.get_skill_by_key(co["id"], c.get("reengage_skill") or "sales-followup")
            or store.get_skill_by_key(co["id"], SKILL_KEY))


def _films_sent(email: str) -> list[str]:
    rows = db.query("select t.draft from decisions d join tasks t on t.id=d.task_id where d.action='send' and "
                    "lower(t.request->'inquiry'->>'email')=%s", (email,))
    urls = []
    for r in rows:
        urls += re.findall(r"https?://(?:www\.)?(?:youtu\.be|youtube\.com)/\S+", r.get("draft") or "")
    return list(dict.fromkeys(u.rstrip(").,") for u in urls))


def reengage_due(co: dict, row: dict, sched: dict, skill: dict) -> dict | None:
    """The scheduled re-engagement email, when its day has come. Returns the card, or None."""
    em = row["email"].lower()
    ent = sched.get(em) or {}
    if ent.get("stopped") or ent.get("drafted"):
        return None
    due = ent.get("due")
    if not due or datetime.fromisoformat(due) > datetime.now(timezone.utc):
        return None
    name = " ".join(x for x in (row.get("first_name"), row.get("last_name")) if x).strip()
    skill = _reengage_skill(co) or skill
    rq = {"brief": _reengage_brief(name, clean_company(row.get("company_name")), their_replies(row.get("history")),
                                   _films_sent(em), _media(cfg(co["id"]).get("reengage_films"))),
          "inquiry": {"name": name, "email": em, "message": ""}, "followup": "revive", "reengage": "first",
          "system_note": "Re-engagement of an earlier cold-campaign reply (owner, 2 Dec 2026)."}
    frm = _reply_from(co)
    if frm:
        rq["from_email"] = frm
    t = store.create_card(co["id"], skill["id"], "email_reply", rq, contact=em)
    sched[em] = {**ent, "drafted": datetime.now(timezone.utc).isoformat(), "card": (t or {}).get("id")}
    if not t:      # the contact gate held it: say why on the schedule, and do not try again every hour
        from . import gate
        sched[em]["held"] = getattr(gate._LAST, "why", "") or "held by the contact gate"
        return None
    store.update_task(t["id"], title=f"Re-engage: {name or em}"[:200])
    return t


def engaged_tick(min_gap: float = 3600) -> dict:
    """Hourly. For every "Instantly engaged" contact with no opportunity: a booked call makes one; otherwise, once we
    have replied and they have gone quiet, the next follow-up email is drafted as a card from our own address on
    the profile's `instantly.engaged_cadence` (days after our last email; owner, 1 Dec 2026). The contact gate
    (gate.py) still decides: they wrote last, we wrote recently, a meeting is booked -> nothing is drafted."""
    if time.time() - _LAST_ENGAGED["at"] < min_gap:
        return {}
    _LAST_ENGAGED["at"] = time.time()
    out = {"opportunities": 0, "followups": 0}
    for co in db.query("select c.id, c.slug, c.name from companies c join company_profiles p on p.company_id=c.id "
                       "where (p.data->'instantly'->>'replies')::bool is true"):
        c = cfg(co["id"])
        cadence = [int(x) for x in (c.get("engaged_cadence") or [3, 7, 7, 7, 30, 30])]
        light = [int(x) for x in (c.get("reengage_cadence") or [90] * 8)]
        skill = store.get_skill_by_key(co["id"], SKILL_KEY)
        skey = REENGAGE_KEY.format(slug=co["slug"])
        sched = dict(db.setting_get(skey) or {})
        sched_before = json.dumps(sched, sort_keys=True)
        out.setdefault("reengaged", 0)
        rows = db.query("select email, first_name, last_name, company_name, history from crm_master m where "
                        "coalesce(m.tags,'[]'::jsonb) ? %s and m.organisation ilike %s and coalesce(m.stage,'') = 'Engaged' "
                        "and not exists (select 1 from crm_projects p where p.stage <> all(%s) and "
                        "(lower(p.contact_email)=lower(m.email) or p.contacts @> jsonb_build_array(jsonb_build_object('email', m.email))))",
                        (ENGAGED_TAG, f"%{c.get('crm_label') or co['name'].split()[0]}%", ["Lost", "Rejected"]))
        for r in rows:
            em = r["email"].lower()
            try:
                from . import calendar as _cal
                if _cal.next_meeting_with(em):
                    if make_opportunity(co, em, "a call is booked with them"):
                        out["opportunities"] += 1
                    continue
            except Exception:  # noqa: BLE001
                pass
            if db.one("select 1 from tasks where company_id=%s and kind in ('email_reply','email_draft') and status in "
                      "('new','queued','drafting','awaiting_approval','awaiting_correction','sending','scheduled') and "
                      "lower(request->'inquiry'->>'email')=%s limit 1", (co["id"], em)):
                continue
            ent = sched.get(em)
            if ent is not None:
                if ent.get("stopped"):
                    continue
                skipped = db.one("select id from tasks where company_id=%s and request ? 'reengage' and status='rejected' "
                                 "and lower(request->'inquiry'->>'email')=%s order by id desc limit 1", (co["id"], em))
                if skipped:      # the owner skipped one of these emails: their track stops
                    sched[em] = {**ent, "stopped": datetime.now(timezone.utc).isoformat(),
                                 "why": f"card {skipped['id']} was skipped"}
                    continue
                if not ent.get("drafted"):
                    if reengage_due(co, r, sched, skill):
                        out["reengaged"] += 1
                    continue
            hist = r.get("history") if isinstance(r.get("history"), list) else []
            last_in = max((h.get("ts") or "" for h in hist if h.get("event") in ("inbound_email", "enquiry")), default="")
            sends = [str(x["at"].isoformat()) for x in db.query(
                "select d.created_at at from decisions d join tasks t on t.id=d.task_id where d.action='send' and "
                "lower(t.request->'inquiry'->>'email')=%s order by 1", (em,))]
            after = [s for s in sends if s[:19] > last_in[:19]]
            if not after:      # we have not answered their last message yet: that card is the job, not a chase
                continue
            step = len(after) - 1
            # a re-engaged person who has not answered since: the light track, not the chase track. Once they write
            # back and we answer, they are on the ordinary engaged cadence like anyone else.
            on_light = bool(ent and ent.get("drafted") and last_in[:19] < str(ent["drafted"])[:19])
            track = light if on_light else cadence
            if step >= len(track):
                continue       # the track has run its course; they stay Engaged and tagged for the newsletter/nurture
            last_out = datetime.fromisoformat(after[-1])
            if datetime.now(timezone.utc) - last_out < timedelta(days=track[step]):
                continue
            name = " ".join(x for x in (r.get("first_name"), r.get("last_name")) if x).strip()
            if on_light:
                rq = {"brief": _light_brief(name, step + 1, _films_sent(em), _media(c.get("reengage_films"))),
                      "inquiry": {"name": name, "email": em, "message": ""}, "followup": "revive",
                      "reengage": "light", "engaged_step": step + 1,
                      "system_note": "Light touch on the re-engagement track; no reply since our re-engagement email."}
            else:
                rq = {"brief": f"Engaged follow-up {step + 1} of {len(cadence)} to someone who answered our cold email and "
                               "has gone quiet since our last email. Short, warm, one reason to talk, the goal is a "
                               "booked call. Follow this skill's standing rules.",
                      "inquiry": {"name": name, "email": em, "message": ""}, "followup": "chase",
                      "system_note": "Automated follow-up on the Instantly engaged track; they have not replied to our "
                                     "last message.", "engaged_step": step + 1}
            frm = _reply_from(co)
            if frm:
                rq["from_email"] = frm
            t = store.create_card(co["id"], ((_reengage_skill(co) or skill) if on_light else skill)["id"],
                                  "email_reply", rq, contact=em)
            if t:
                store.update_task(t["id"], title=(f"Light touch {step + 1}: " if on_light else
                                                  f"Engaged follow-up {step + 1}: ") + (name or em)[:180])
                out["followups"] += 1
        if json.dumps(sched, sort_keys=True) != sched_before:
            db.setting_set(skey, sched)
    return out


def reply_envelope(task: dict, company: dict) -> dict:
    """Copied as the skill's compiled envelope says; the company's record copies (always_bcc) ride as bcc."""
    from . import envelope
    sk = store.get_skill(task.get("skill_id")) or {}
    env = envelope.get(sk) or {}
    prof = profile.get(company["id"]) or {}
    lead = (((task.get("request") or {}).get("inquiry") or {}).get("email") or "").lower()
    never = {str(x).lower() for x in (env.get("never_cc") or []) + (prof.get("never_cc") or [])}
    cc = [x for x in (env.get("cc_add") or []) if "@" in x and x.lower() not in never and x.lower() != lead]
    bcc = [x for x in (env.get("bcc_add") or []) + list(prof.get("always_bcc") or [])
           + list(db.setting_get("always_bcc") or []) if isinstance(x, str) and "@" in x]
    bcc = [x for x in dict.fromkeys(b.lower() for b in bcc) if x not in {c.lower() for c in cc} and x != lead]
    return {"cc": list(dict.fromkeys(cc)), "bcc": bcc}


def send_reply(task: dict, company: dict, actor: str = "owner") -> dict:
    rq = task.get("request") or {}
    ic = rq.get("instantly") or {}
    body = (task.get("draft") or "").strip()
    if not body:
        raise RuntimeError("the reply is empty")
    if not (ic.get("reply_to_uuid") and ic.get("eaccount")):
        raise RuntimeError("the card does not carry the Instantly thread it answers")
    subj = ic.get("subject") or ""
    if subj and not re.match(r"^\s*re:", subj, re.I):
        subj = "Re: " + subj
    env = reply_envelope(task, company)
    payload = {"eaccount": ic["eaccount"], "reply_to_uuid": ic["reply_to_uuid"], "subject": subj,
               "body": {"text": body, "html": to_html(body)}}
    if env["cc"]:
        payload["cc_address_email_list"] = ",".join(env["cc"])
    if env["bcc"]:
        payload["bcc_address_email_list"] = ",".join(env["bcc"])
    r = api("POST", "/emails/reply", payload)
    from . import crm
    lead = (rq.get("inquiry") or {}).get("email") or ""
    crm.log_event(lead, "reply_sent", f"Instantly reply from {ic['eaccount']} (card #{task['id']}): {body[:400]}",
                  company["slug"])
    store.update_task(task["id"], status="done")
    return {"sent_to": f"{lead} from {ic['eaccount']}" + (f", cc {', '.join(env['cc'])}" if env["cc"] else ""),
            "instantly_id": r.get("id")}


# ---------------------------------------------------------------- Super Search: the monthly card + the credit watch

def supersearch_brief(company: dict) -> str:
    pl = plan_details()
    lists = (api("GET", "/lead-lists?limit=100") or {}).get("items") or []
    past = [f"- {x.get('name')} ({(x.get('timestamp_created') or '')[:10]})" for x in lists][:40]
    where, params = _where(company, {"never_campaigned": True})
    fresh = (db.one(f"select count(*) n from crm_master m where {where}", tuple(params)) or {}).get("n", 0)
    now = datetime.now(_GST)
    db.setting_set(f"supersearch_credits_start:{company['slug']}:{now:%Y-%m}", pl.get("credits_available"))
    return "\n\n".join([
        f"Plan this month's Instantly Super Search for {company['name']} ({now:%B %Y}). "
        "The credits are paid for every month whether we use them or not: plan to use them.",
        f"CREDITS (read live just now): {pl.get('credits_available')} available, {pl.get('credits_monthly')} added "
        f"each month, next renewal {pl.get('credits_renew')}. A revealed, verified work email costs about 1 credit "
        "(2 from a data partner).",
        f"INSTANTLY LEAD CAP: {pl.get('lead_count')} of {pl.get('lead_limit')} held. Everything found is also copied "
        "into the Cortex CRM nightly, so leads can be cleared from Instantly when the cap is near.",
        f"CRM: {fresh} sendable {company['name']} contacts have never been in a campaign.",
        "SEARCHES ALREADY RUN (Instantly names each list after its filters; never repeat one, vary the criteria to "
        "reach new people):\n" + ("\n".join(past) or "- none"),
        "Propose the searches for this month by campaign, following this skill's SOURCING and campaign rules: for "
        "each, the exact Super Search filters (job titles, locations, industries, company size, keywords, "
        "exclusions), how many leads to reveal, and the credits it spends, so the month's total uses the credits "
        "without exceeding what is available. End with the total credits planned. Plain text, numbered.",
        SEARCH_CONTRACT.format(defaults=json.dumps(search_defaults(company)),
                               industries="; ".join(INDUSTRIES), subs="; ".join(SUB_INDUSTRIES))])


# ---------------------------------------------------------------- Super Search: approving the plan RUNS it (2 Dec 2026)
# The create call that was blocked in June is replaced by Instantly's dedicated endpoints (read from their published
# OpenAPI spec, 2 Dec 2026): COUNT (free: 15,000 credits before and after eighteen counts), and ENRICH, which runs a
# search into a new lead list and reveals work emails (paid). Locations MUST be {include:[{place_id, label}]}; a bare
# country is silently ignored (it counted the whole database). The plan card ends with a SEARCHES block the code
# reads; the base filters (where, which titles, what is never searched) are profile data, the worker only chooses the
# industry group, phase and how many to reveal. Approving the card counts each search again and runs it.
INDUSTRIES = ["Agriculture & Mining", "Business Services", "Computers & Electronics", "Consumer Services", "Education",
              "Energy & Utilities", "Financial Services", "Government", "Healthcare, Pharmaceuticals, & Biotech",
              "Manufacturing", "Media & Entertainment", "Non-Profit", "Other", "Real Estate & Construction", "Retail",
              "Software & Internet", "Telecommunications", "Transportation & Storage", "Travel, Recreation, and Leisure",
              "Wholesale & Distribution"]
SUB_INDUSTRIES = ["Hospitality", "Leisure, Travel & Tourism", "Restaurants", "Airlines/Aviation", "Food & Beverages",
                  "Food Production", "Consumer Goods", "Consumer Electronics", "Wine and Spirits", "Retail", "Supermarkets",
                  "Apparel & Fashion", "Cosmetics", "Luxury Goods & Jewelry", "Sporting Goods", "Automotive",
                  "Health, Wellness and Fitness", "Entertainment", "Education Management", "E-Learning",
                  "Higher Education", "Primary/Secondary Education"]
SEARCH_CONTRACT = (
    "OUTPUT CONTRACT (code reads it, approving the card runs it): after the plan, end with a line 'SEARCHES:' and then "
    "ONE JSON object per line, nothing after. Each: {{\"phase\": 1 or 2, \"name\": \"<short name, becomes the list "
    "name>\", \"industry\": [<from INDUSTRIES>] OR \"subIndustry\": [<from SUB-INDUSTRIES>], \"limit\": <leads to "
    "reveal>}}. Do not write locations, titles or exclusions: code adds the base filters {defaults} to every search. "
    "Phase 1 runs first. INDUSTRIES: {industries}. SUB-INDUSTRIES: {subs}.")


def search_defaults(company: dict) -> dict:
    """Profile `instantly.supersearch_defaults`: {locations:[{place_id,label}], titles:[...], exclude_industry:[...]}."""
    return dict(cfg(company["id"]).get("supersearch_defaults") or {})


def parse_searches(draft: str) -> list[dict]:
    """The SEARCHES block, validated. Raises ValueError naming the line that is wrong."""
    m = re.search(r"^\s*SEARCHES:\s*$(.*)\Z", draft or "", re.M | re.S)
    if not m:
        raise ValueError("the plan has no SEARCHES block")
    out = []
    for ln in [x.strip() for x in m.group(1).splitlines() if x.strip()]:
        if not ln.startswith("{"):      # the block ends at the first non-search line (the stamped counts follow it)
            break
        try:
            s = json.loads(ln)
        except ValueError:
            raise ValueError(f"not a search line: {ln[:80]}")
        ind, sub = s.get("industry") or [], s.get("subIndustry") or []
        bad = [x for x in ind if x not in INDUSTRIES] + [x for x in sub if x not in SUB_INDUSTRIES]
        if bad or not (ind or sub) or not str(s.get("name") or "").strip():
            raise ValueError(f"search '{s.get('name')}' has no name, no industry group, or unknown values {bad}")
        lim = int(s.get("limit") or 0)
        if lim < 1:
            raise ValueError(f"search '{s.get('name')}' reveals no leads")
        out.append({"phase": int(s.get("phase") or 1), "name": str(s["name"]).strip()[:80],
                    "industry": ind, "subIndustry": sub, "limit": lim})
    if not out:
        raise ValueError("the SEARCHES block is empty")
    return sorted(out, key=lambda s: s["phase"])


def search_filters(defaults: dict, s: dict) -> dict:
    if not defaults.get("locations"):
        raise ValueError("profile instantly.supersearch_defaults has no locations")
    f = {"locations": {"include": [{"place_id": x["place_id"], "label": x.get("label", "")}
                                   for x in defaults["locations"]]},
         "skip_owned_leads": True}
    if defaults.get("titles"):
        f["title"] = {"include": list(defaults["titles"])}
    if s.get("industry"):
        f["industry"] = {"include": s["industry"]}
    elif defaults.get("exclude_industry"):
        f["industry"] = {"exclude": list(defaults["exclude_industry"])}
    if s.get("subIndustry"):
        f["subIndustry"] = {"include": s["subIndustry"]}
    return f


def count_search(filters: dict) -> int:
    r = api("POST", "/supersearch-enrichment/count-leads-from-supersearch",
            {"search_filters": filters, "skip_owned_leads": True})
    return int(r.get("number_of_leads") or 0)


def stamp_counts(draft: str, company: dict) -> str:
    """Appends what Instantly actually holds for each search (counted, free), so the card never shows a guess."""
    try:
        ss = parse_searches(draft)
    except ValueError as e:
        return re.sub(r"\n*AVAILABLE NOW.*\Z", "", draft or "", flags=re.S) + f"\n\nNOT RUNNABLE YET: {e}"
    d = search_defaults(company)
    lines = []
    for s in ss:
        try:
            n = count_search(search_filters(d, s))
            lines.append(f"- {s['name']} (phase {s['phase']}): {n:,} available, reveals {min(n, s['limit']):,}")
        except Exception as e:  # noqa: BLE001
            lines.append(f"- {s['name']}: count failed ({str(e)[:120]})")
    base = re.sub(r"\n*(AVAILABLE NOW|NOT RUNNABLE YET).*\Z", "", draft or "", flags=re.S)
    return base + "\n\nAVAILABLE NOW (counted by Instantly just now, people we already hold excluded):\n" + "\n".join(lines)


def run_searches(task: dict, company: dict, actor: str = "owner") -> dict:
    """Approved plan: each search, in phase order, is counted again and run into its own lead list with work emails
    revealed. Stops at the first credit or lead-limit refusal and says which searches did not run."""
    ss = parse_searches(task.get("draft") or "")
    d = search_defaults(company)
    done, notrun = [], []
    log_key = f"supersearch_log:{company['slug']}"
    log = list(db.setting_get(log_key) or [])
    for i, s in enumerate(ss):
        f = search_filters(d, s)
        try:
            n = count_search(f)
            take = min(n, s["limit"])
            if take < 1:
                notrun.append({"name": s["name"], "why": "nobody new matches"})
                continue
            r = api("POST", "/supersearch-enrichment/enrich-leads-from-supersearch",
                    {"search_filters": f, "limit": take, "search_name": s["name"], "list_name": s["name"],
                     "work_email_enrichment": True, "skip_rows_without_email": True})
            done.append({"name": s["name"], "requested": take, "available": n, "list_id": r.get("resource_id"),
                         "job": r.get("background_job_id")})
            log.append({"at": datetime.now(timezone.utc).isoformat(), "card": task["id"], "name": s["name"],
                        "filters": f, "limit": take, "list_id": r.get("resource_id")})
        except RuntimeError as e:
            why = str(e)
            notrun += [{"name": s["name"], "why": why[:200]}] + [{"name": x["name"], "why": "not reached"} for x in ss[i + 1:]]
            break
    db.setting_set(log_key, log[-500:])
    return {"ran": done, "not_run": notrun, "actor": actor}


def run_searches_bg(task: dict, company: dict, actor: str = "owner") -> None:
    import threading
    from . import notifications

    def _run():
        try:
            r = run_searches(task, company, actor)
            store.update_task(task["id"], status="done",
                              request={**(task.get("request") or {}), "supersearch_run": r})
            body = "; ".join(f"{x['name']}: {x['requested']:,} requested" for x in r["ran"]) or "nothing ran"
            if r["not_run"]:
                body += ". Not run: " + "; ".join(f"{x['name']} ({x['why'][:80]})" for x in r["not_run"])
            notifications.notify(f"Super Search running: {len(r['ran'])} searches", body + ". The people reach the "
                                 "CRM with the 04:00 sync.", category="approval", company_id=company["id"],
                                 target_type="task", target_id=str(task["id"]))
        except Exception as e:  # noqa: BLE001
            store.update_task(task["id"], status="awaiting_approval", last_status=str(e)[:300])
            notifications.notify("Super Search did not run", str(e)[:400], priority="high", category="approval",
                                 company_id=company["id"], target_type="task", target_id=str(task["id"]))
    threading.Thread(target=_run, name=f"supersearch-{task['id']}", daemon=True).start()


def credit_watch() -> None:
    """On the 20th (GST) or later: a month whose credits are untouched raises one notice."""
    now = datetime.now(_GST)
    if now.day < 20:
        return
    from . import notifications
    for co in db.query("select c.id, c.slug, c.name from companies c join company_profiles p on p.company_id=c.id "
                       "where (p.data->'instantly'->>'supersearch')::bool is true"):
        k = f"supersearch_credits_start:{co['slug']}:{now:%Y-%m}"
        start = db.setting_get(k)
        if start is None or db.setting_get(k + ":warned"):
            continue
        pl = plan_details()
        if pl and pl.get("credits_available") is not None and int(pl["credits_available"]) >= int(start):
            notifications.notify(f"{co['name']}: Super Search credits unused this month",
                                 f"{pl['credits_available']} credits available and none spent since the 1st; they "
                                 f"renew {pl.get('credits_renew')}. Run this month's searches from the plan card.",
                                 priority="high", category="crm", company_id=co["id"],
                                 dedup_key=f"supersearch_unused:{co['id']}:{now:%Y-%m}")
            db.setting_set(k + ":warned", True)


_LAST_WATCH = {"at": 0.0}


def tick() -> None:
    """Engine loop hook: replies every 5 minutes, the engaged track hourly, the credit watch twice a day."""
    poll_replies()
    try:
        engaged_tick()
    except Exception as e:  # noqa: BLE001
        print(f"[instantly] engaged_tick: {type(e).__name__}: {e}", flush=True)
    if time.time() - _LAST_WATCH["at"] > 43200:
        _LAST_WATCH["at"] = time.time()
        credit_watch()


# ---------------------------------------------------------------- Talk: status

def status(company: dict) -> dict:
    pl = plan_details()
    camps = (api("GET", "/campaigns?limit=100") or {}).get("items") or []
    snd = {a["email"] for a in senders(company["id"])}
    mine = []
    names = {0: "draft", 1: "active", 2: "paused", 3: "completed"}
    for c in camps:
        try:
            full = api("GET", f"/campaigns/{c['id']}")
        except Exception:  # noqa: BLE001
            continue
        if snd & set(full.get("email_list") or []) or (not full.get("email_list") and
                                                         _owns(cfg(company["id"]), c.get("name", "").lower())):
            mine.append({"id": c["id"], "name": c["name"], "status": names.get(c.get("status"), c.get("status"))})
    try:
        an = api("GET", "/campaigns/analytics?" + "&".join(f"ids={m['id']}" for m in mine)) if mine else []
        by = {a.get("campaign_id"): a for a in (an if isinstance(an, list) else an.get("items") or [])}
        for m in mine:
            a = by.get(m["id"]) or {}
            m.update({k: a.get(k) for k in ("leads_count", "contacted_count", "emails_sent_count", "reply_count",
                                            "bounced_count", "total_opportunities") if k in a})
    except Exception:  # noqa: BLE001
        pass
    return {"plan": pl, "mailboxes": len(snd), "campaigns": mine}
