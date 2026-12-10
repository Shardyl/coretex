"""Fitness report links (owner, 9 Dec 2026): a read-only, mobile-first report of his fitness data for a coach,
reached by a private link. Not public: every link is a long random token he creates, labels and can switch off;
each link carries its OWN list of sections, so a coach can see weight and training without labs or glucose.
Nothing here writes fitness data. The page is web/report/index.html; the token rides in the URL fragment, so it is
never sent to a server log or a Referer, and the page passes it to GET /api/report/{token}.
"""
from __future__ import annotations

import secrets
from datetime import date

from . import db, fitness
from .fitness import _num, lift_kg, volume_load

# key -> (label, on by default). Order is the report's tab order.
SECTIONS = {
    "weight": ("Weight and goal", True),
    "bodycomp": ("Body composition (smart scale)", True),
    "nutrition": ("Nutrition", True),
    "fasting": ("Fasting", True),
    "training": ("Strength training", True),
    "cardio": ("Cardio and VO2 max", True),
    "activity": ("Steps, heart rate and sleep", True),
    "glucose": ("Glucose (CGM)", False),
    "labs": ("Blood tests", False),
}


def _ensure() -> None:
    db.execute("create table if not exists fitness.share_links (token text primary key, label text not null, "
               "sections jsonb not null default '[]'::jsonb, created_at timestamptz default now(), "
               "revoked_at timestamptz, last_used_at timestamptz, uses integer not null default 0)")


def _clean(sections) -> list[str]:
    if sections is None:
        return [k for k, (_, on) in SECTIONS.items() if on]
    return [k for k in SECTIONS if k in set(sections or [])]


def listing() -> dict:
    _ensure()
    rows = db.query("select * from fitness.share_links order by created_at desc")
    return {"sections": [{"key": k, "label": v[0], "default": v[1]} for k, v in SECTIONS.items()],
            "links": [{"token": r["token"], "label": r["label"], "sections": r["sections"] or [],
                       "created": r["created_at"].isoformat() if r["created_at"] else None,
                       "revoked": r["revoked_at"].isoformat() if r["revoked_at"] else None,
                       "lastUsed": r["last_used_at"].isoformat() if r["last_used_at"] else None,
                       "uses": r["uses"] or 0} for r in rows]}


def create(label: str, sections=None) -> dict:
    _ensure()
    token = secrets.token_urlsafe(24)
    db.execute("insert into fitness.share_links (token, label, sections) values (%s,%s,%s::jsonb)",
               (token, (label or "Coach").strip()[:80] or "Coach", _json(_clean(sections))))
    return {"ok": True, "token": token}


def update(token: str, label: str | None = None, sections=None) -> dict:
    _ensure()
    if sections is not None:
        db.execute("update fitness.share_links set sections=%s::jsonb where token=%s", (_json(_clean(sections)), token))
    if label:
        db.execute("update fitness.share_links set label=%s where token=%s", (label.strip()[:80], token))
    return {"ok": True}


def revoke(token: str, on: bool = True) -> dict:
    _ensure()
    db.execute("update fitness.share_links set revoked_at=" + ("now()" if on else "null") + " where token=%s", (token,))
    return {"ok": True}


def _json(v) -> str:
    import json
    return json.dumps(v)


# ---------- the report ----------

def report(token: str) -> dict | None:
    """The data one link may see, or None for an unknown or switched-off link (the API answers 404 either way)."""
    _ensure()
    if not token or len(token) < 20:
        return None
    link = db.one("select * from fitness.share_links where token=%s and revoked_at is null", (token,))
    if not link:
        return None
    db.execute("update fitness.share_links set uses=uses+1, last_used_at=now() where token=%s", (token,))
    secs = [k for k in SECTIONS if k in set(link["sections"] or [])]
    out = {"label": link["label"], "generated": date.today().isoformat(),
           "sections": [{"key": k, "label": SECTIONS[k][0]} for k in secs]}
    for k in secs:
        try:
            out[k] = _BUILD[k]()
        except Exception as e:  # noqa: BLE001  one broken section never blanks the report
            out[k] = {"error": str(e)[:200]}
    return out


def _d(v):
    return v.isoformat() if v else None


def _weight() -> dict:
    t = (db.setting_get("fitness_targets") or {})
    m = t.get("mission") or {}
    return {"log": [[r["day"].isoformat(), float(r["kg"])] for r in
                    db.query("select day, kg from fitness.bodyweight order by day")],
            "goal": {k: m.get(k) for k in ("startDate", "startKg", "goalKg", "goalDate", "milestoneKg",
                                           "milestoneFat", "goalFat", "leanKg")},
            "milestones": [[x["date"], x["kg"], x["label"]] for x in fitness.milestones()]}


def _bodycomp() -> dict:
    # the first reading of each day (Dubai time): a morning reading is the comparable one
    rows = db.query("select distinct on ((at at time zone 'Asia/Dubai')::date) (at at time zone 'Asia/Dubai')::date d, "
                    "kg, body_fat_pct from fitness.health_weights where extract(hour from at at time zone 'Asia/Dubai') < 12 "
                    "order by (at at time zone 'Asia/Dubai')::date, at")
    return {"days": [[r["d"].isoformat(), _num(r["kg"]),
                      round(float(r["body_fat_pct"]), 1) if r["body_fat_pct"] is not None else None] for r in rows]}


def _nutrition() -> dict:
    t = (db.setting_get("fitness_targets") or {})
    rows = db.query("select day, round(sum(coalesce(kcal,0))) k, round(sum(coalesce(protein,0))) p, "
                    "round(sum(coalesce(carbs,0))) c, round(sum(coalesce(fat,0))) f, count(*) n "
                    "from fitness.food_log where not deleted and day <= current_date group by day order by day")
    return {"days": [[r["day"].isoformat(), _num(r["k"]), _num(r["p"]), _num(r["c"]), _num(r["f"]), r["n"]]
                     for r in rows],
            "targets": {"kcal": t.get("kcal"), "protein": t.get("protein")}}


def _fasting() -> dict:
    rows = db.query("select day, broke_at, closed_at, free_day from fitness.fast_days where day <= current_date "
                    "order by day")
    out, prev_close = [], None
    for r in rows:
        b, c = r["broke_at"], r["closed_at"]
        fast_h = round((b - prev_close).total_seconds() / 3600, 1) if b and prev_close and b > prev_close else None
        win_h = round((c - b).total_seconds() / 3600, 1) if b and c and c > b else None
        out.append([r["day"].isoformat(), _d(b), _d(c), fast_h, win_h, bool(r.get("free_day"))])
        if c:
            prev_close = c
    return {"days": out}


def _training() -> dict:
    bw = [{"day": r["day"], "kg": float(r["kg"])} for r in db.query("select day, kg from fitness.bodyweight order by day")]
    rows = db.query("select day, exercise, weight, sets, total_reps, best_set from fitness.lift_sessions "
                    "where not deleted and sets is not null order by day, exercise")
    best: dict[str, float] = {}
    out = []
    for r in rows:
        kg = lift_kg(r["weight"], r["day"], bw)
        vol = volume_load(kg, r["total_reps"])
        pr = bool(vol and vol > best.get(r["exercise"], 0))
        if vol:
            best[r["exercise"]] = max(best.get(r["exercise"], 0), vol)
        out.append([r["day"].isoformat(), r["exercise"], r["weight"], r["sets"], _num(r["total_reps"]), kg, vol, pr])
    return {"sessions": out}


def _cardio() -> dict:
    rows = db.query("select day, preset_name, duration, avg_hr, max_hr, calories, coalesce(no_pr,false) no_pr "
                    "from fitness.cardio_sessions where not deleted order by day")
    vo2 = db.query("select day, value, method from fitness.vo2 where not deleted order by day")
    return {"sessions": [[r["day"].isoformat(), r["preset_name"], r["duration"], _num(r["avg_hr"]),
                          _num(r["max_hr"]), _num(r["calories"]), r["no_pr"]] for r in rows],
            "vo2": [[r["day"].isoformat(), float(r["value"]), r["method"]] for r in vo2]}


def _activity() -> dict:
    # Sleep follows the app (food.js sleepFor): the Eight Sleep night first, the watch only when there is none, and a
    # sleep under 3 hours is a nap, never an average. The watch's own sleep_min sums several sessions on some days
    # (up to 32 h in Nov 2026), which made the first report read 13.6 h average sleep.
    rows = db.query("select h.day, h.steps, h.resting_hr, h.hrv_ms, h.sleep_min, h.sleep_deep_min, h.sleep_rem_min, "
                    "e.duration_s, e.deep_s, e.rem_s from fitness.health_daily h left join fitness.sleep_8 e "
                    "on e.day = h.day where h.day <= current_date order by h.day")
    out = []
    for r in rows:
        if r["duration_s"]:
            mn, deep, rem = float(r["duration_s"]) / 60, _num(r["deep_s"]), _num(r["rem_s"])
            deep, rem = (deep / 60 if deep else None), (rem / 60 if rem else None)
        else:
            mn, deep, rem = _num(r["sleep_min"]), _num(r["sleep_deep_min"]), _num(r["sleep_rem_min"])
        if mn is not None and (mn < 180 or mn > 16 * 60):
            mn = deep = rem = None
        out.append([r["day"].isoformat(), r["steps"], _num(r["resting_hr"]), _num(r["hrv_ms"]),
                    round(mn) if mn else None, round(deep) if deep else None, round(rem) if rem else None])
    return {"days": out}


def _glucose() -> dict:
    rows = db.query("select (at at time zone 'Asia/Dubai')::date d, round(avg(mmol),1) a, min(mmol) lo, max(mmol) hi, "
                    "count(*) n from fitness.cgm group by 1 order by 1")
    return {"days": [[r["d"].isoformat(), _num(r["a"]), _num(r["lo"]), _num(r["hi"]), r["n"]] for r in rows]}


def _labs() -> dict:
    rows = db.query("select taken, panel, marker, value, value_text, unit, ref_low, ref_high, ref_text, flag "
                    "from fitness.lab_results order by taken desc, panel, sort, marker")
    return {"results": [[_d(r["taken"]), r["panel"], r["marker"], _num(r["value"]), r["value_text"], r["unit"],
                         _num(r["ref_low"]), _num(r["ref_high"]), r["ref_text"], r["flag"]] for r in rows]}


_BUILD = {"weight": _weight, "bodycomp": _bodycomp, "nutrition": _nutrition, "fasting": _fasting,
          "training": _training, "cardio": _cardio, "activity": _activity, "glucose": _glucose, "labs": _labs}
