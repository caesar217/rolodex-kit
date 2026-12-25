#!/usr/bin/env python3
"""
Rolodex enrichment waterfall.

Safe by design:
  * Pattern-inferred emails are UNVERIFIED and are written ONLY to
    app.contacts.enrichment_data -> 'email_candidates'.
  * app.contacts.email is written ONLY when a verification API
    (ZeroBounce / MillionVerifier) or an enrichment API that returns its own
    "verified"/"valid" deliverability status confirms the address, and only
    when the contact's email is currently empty.
  * --mx-patterns-only never calls any external API and never writes email.

Usage:
  python3 enrich_waterfall.py --mx-patterns-only [--dry-run] [--limit N]
  python3 enrich_waterfall.py --waterfall [--dry-run] [--limit N]   # uses API keys from env

Connection (optional): --container NAME --user NAME --db NAME --psql-url URL
  or env ROLODEX_PG_CONTAINER, ROLODEX_PG_USER, ROLODEX_PG_DB, ROLODEX_PSQL_URL.
  Defaults: container rolodex-postgres, user rolodex, database rolodex.

File mode (for Notion or any non-Postgres backend): export contacts to JSON or CSV and run
  python3 enrich_waterfall.py --mx-patterns-only --input-json contacts.json [--output-json results.json]
  python3 enrich_waterfall.py --waterfall --input-csv contacts.csv [--output-csv results.csv]
File mode never connects to a database and never modifies the input file. It writes a results
file with candidate emails and any verified email suggestions; the bot applies verified
results to Notion (or another store) itself, and only into an empty email field.
"""
import argparse
import csv
import hashlib
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.parse
import urllib.request

DOCKER = shutil.which("docker") or "/opt/homebrew/bin/docker"

# Postgres connection. Override with environment variables or CLI flags:
#   ROLODEX_PG_CONTAINER (default: rolodex-postgres)  -- docker container running Postgres
#   ROLODEX_PG_USER      (default: rolodex)
#   ROLODEX_PG_DB        (default: rolodex)
#   ROLODEX_PSQL_URL     (optional libpq URL/conninfo; when set, a local psql connects directly
#                         instead of using docker exec)
PSQL = []


def configure_psql(container=None, user=None, db=None, url=None):
    global PSQL
    url = url or os.environ.get("ROLODEX_PSQL_URL")
    base = ["-X", "-q", "-t", "-A", "-v", "ON_ERROR_STOP=1"]
    if url:
        PSQL = [shutil.which("psql") or "psql", url] + base
        return
    container = container or os.environ.get("ROLODEX_PG_CONTAINER") or "rolodex-postgres"
    user = user or os.environ.get("ROLODEX_PG_USER") or "rolodex"
    db = db or os.environ.get("ROLODEX_PG_DB") or "rolodex"
    PSQL = [DOCKER, "exec", "-i", container, "psql"] + base + ["-U", user, "-d", db]

FREE_MAIL = {
    "gmail.com", "googlemail.com", "yahoo.com", "aol.com", "hotmail.com", "outlook.com",
    "icloud.com", "me.com", "mac.com", "live.com", "msn.com", "protonmail.com", "proton.me",
    "comcast.net", "verizon.net", "att.net", "optonline.net", "ymail.com",
}
ROLE_LOCALS = {
    "info", "office", "admin", "contact", "sales", "hello", "support", "billing",
    "accounts", "reception", "frontdesk", "help", "team", "mail", "service", "hr",
}
PREFIXES = {"dr", "rabbi", "judge", "mr", "mrs", "ms", "miss", "prof", "rebbetzin", "rebbatzin", "aepi"}
SUFFIXES = {"esq", "cpa", "md", "do", "lnha", "rn", "bsn", "phd", "jd", "jr", "sr", "ii", "iii", "dds", "dpm"}
ORG_WORDS = {
    "center", "centre", "hospital", "homecare", "care", "hatzalah", "hatzoloh", "inc", "llc",
    "office", "director", "department", "group", "company", "corp", "clinic", "rehab",
    "rehabilitation", "nursing", "school", "yeshiva", "shul", "foundation", "services",
}

PATTERNS = {
    "first.last": lambda f, l: f + "." + l,
    "flast": lambda f, l: f[0] + l,
    "first": lambda f, l: f,
    "firstl": lambda f, l: f + l[0],
    "firstlast": lambda f, l: f + l,
    "first_last": lambda f, l: f + "_" + l,
    "lastf": lambda f, l: l + f[0],
    "last.first": lambda f, l: l + "." + f,
    "last": lambda f, l: l,
    "f.last": lambda f, l: f[0] + "." + l,
}
DEFAULT_PATTERNS = ["first.last", "flast", "first", "firstl"]


def now_iso():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def psql(sql):
    p = subprocess.run(PSQL, input=sql, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError("psql failed: " + p.stderr.strip())
    return p.stdout


def psql_json(sql):
    out = psql("SELECT coalesce(json_agg(t), '[]'::json) FROM (" + sql + ") t;").strip()
    return json.loads(out or "[]")


def dollar_quote(s):
    tag = "$rw$"
    if tag in s:
        raise ValueError("unexpected tag in payload")
    return tag + s + tag


def ascii_lower(s):
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(ch for ch in s if not unicodedata.combining(ch)).lower()


def name_variants(name):
    """Return list of (first, last) candidate spellings for a contact name."""
    raw = name or ""
    outside = re.sub(r"\([^)]*\)", " ", raw)
    insides = re.findall(r"\(([^)]*)\)", raw)
    cands = [outside]
    for ins in insides:
        if len(ins.split()) >= 2 and not re.search(r"likely|per |unconfirmed", ins, re.I):
            cands.append(ins.split(",")[0])
    m = re.match(r"^\s*(\S+)\s+\(([A-Za-z'-]+)\)\s+(\S+.*)$", raw)
    if m:
        cands.append(m.group(2) + " " + m.group(3))
    out = []
    for c in cands:
        c = c.split(",")[0]
        parts = c.split("/")
        toks = [re.sub(r"[^a-z'-]", "", ascii_lower(t)) for t in parts[0].split()]
        toks = [t.replace("'", "").replace("-", "") for t in toks if t]
        while toks and toks[0] in PREFIXES:
            toks = toks[1:]
        toks = [t for t in toks if t not in SUFFIXES]
        if len(toks) >= 3:
            toks = [toks[0]] + [t for t in toks[1:-1] if len(t) > 1] + [toks[-1]]
        if len(toks) >= 2 and not any(t in ORG_WORDS for t in toks):
            pair = (toks[0], toks[-1])
            if pair not in out and len(pair[1]) >= 2:
                out.append(pair)
            if len(parts) > 1:
                alt_last = re.sub(r"[^a-z]", "", ascii_lower(parts[1].split()[0])) if parts[1].split() else ""
                if alt_last and (toks[0], alt_last) not in out:
                    out.append((toks[0], alt_last))
    return out


def host_of(url):
    if not url:
        return None
    u = url.strip()
    if not re.match(r"^[a-z]+://", u, re.I):
        u = "http://" + u
    try:
        h = urllib.parse.urlparse(u).hostname or ""
    except Exception:
        return None
    h = h.lower()
    if h.startswith("www."):
        h = h[4:]
    return h or None


SOCIAL = ("linkedin.", "facebook.", "x.com", "twitter.", "instagram.", "healthgrades.", "google.", "yelp.")


def norm_domain(d):
    if not d:
        return None
    d = d.strip().lower()
    if "@" in d:
        d = d.split("@", 1)[1]
    if "/" in d or ":" in d:
        d = host_of(d) or d
    if d.startswith("www."):
        d = d[4:]
    d = d.strip(". ")
    if not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", d):
        return None
    return d


def extract_emails(s):
    return [e.lower() for e in re.findall(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", s or "")]


_mx_cache = {}


def mx_valid(domain):
    if domain in _mx_cache:
        return _mx_cache[domain]
    ok = False
    try:
        p = subprocess.run(["dig", "+short", "+time=3", "+tries=2", "MX", domain],
                           capture_output=True, text=True, timeout=15)
        hosts = []
        for line in p.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit():
                hosts.append(parts[1])
        ok = any(h not in (".", "") for h in hosts)
    except Exception:
        ok = False
    _mx_cache[domain] = ok
    return ok


FILE_MODE = False
FILE_CONTACTS = []
FILE_RESULTS = {}


def _as_bool(v):
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "y", "t")


def _as_enrichment(v):
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v.strip():
        try:
            d = json.loads(v)
            return d if isinstance(d, dict) else {}
        except ValueError:
            return {}
    return {}


def load_file_contacts(json_path=None, csv_path=None, orgs_path=None):
    """Load an exported contact list (JSON array, {"contacts": [...], "organizations": [...]}, or CSV)."""
    orgs = []
    if json_path:
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            rows = data.get("contacts") or []
            orgs = data.get("organizations") or []
        else:
            rows = data
    else:
        with open(csv_path, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
    if orgs_path:
        with open(orgs_path, encoding="utf-8") as f:
            od = json.load(f)
        orgs = od.get("organizations", []) if isinstance(od, dict) else od
    org_by_id = {str(o.get("id")): o for o in orgs if isinstance(o, dict) and o.get("id") is not None}
    out = []
    for i, r in enumerate(rows):
        if not isinstance(r, dict):
            continue
        c = dict(r)
        c["id"] = r.get("id") if r.get("id") not in (None, "") else "row-" + str(i + 1)
        ed = _as_enrichment(r.get("enrichment_data"))
        for k in ("company_domain", "company_website", "linkedin_url"):
            if r.get(k) and not ed.get(k):
                ed[k] = r.get(k)
        c["enrichment_data"] = ed
        if not c.get("profile_url") and ed.get("linkedin_url"):
            c["profile_url"] = ed.get("linkedin_url")
        c["archived"] = _as_bool(r.get("archived")) or bool(r.get("archived_at"))
        o = org_by_id.get(str(r.get("organization_id"))) if r.get("organization_id") not in (None, "") else None
        if o:
            c.setdefault("org_domain", o.get("domain"))
            c.setdefault("org_website", o.get("website"))
            c.setdefault("org_name", o.get("name"))
        for k in ("org_domain", "org_website"):
            if r.get(k):
                c[k] = r.get(k)
        out.append(c)
    return out


def file_fingerprint(contacts):
    items = sorted((str(c["id"]), c.get("email") or "<null>") for c in contacts)
    fp = hashlib.md5("|".join(i + ":" + e for i, e in items).encode()).hexdigest()
    return {"fp": fp, "with_email": sum(1 for c in contacts if (c.get("email") or "").strip())}


def email_fingerprint():
    if FILE_MODE:
        return file_fingerprint(FILE_CONTACTS)
    row = psql_json(
        "SELECT md5(string_agg(id::text || ':' || coalesce(email, '<null>'), '|' ORDER BY id)) AS fp, "
        "count(*) FILTER (WHERE coalesce(email, '') <> '') AS with_email FROM app.contacts")
    return row[0]


def load_contacts():
    if FILE_MODE:
        return FILE_CONTACTS
    return psql_json("""
        SELECT c.id, c.name, c.company, c.organization_id, c.profile_url, c.email,
               to_jsonb(c)->>'verification_status' AS verification_status, c.enrichment_data, c.archived_at IS NOT NULL AS archived,
               o.domain AS org_domain, o.website AS org_website, o.name AS org_name
        FROM app.contacts c
        LEFT JOIN app.organizations o ON o.id = c.organization_id
        ORDER BY c.id
    """)


def contact_domains(c):
    ed = c.get("enrichment_data") or {}
    doms = []
    for d in (ed.get("company_domain"), c.get("org_domain"),
              host_of(ed.get("company_website")), host_of(c.get("org_website"))):
        nd = norm_domain(d)
        if nd and nd not in doms and not any(s in nd for s in SOCIAL) and nd not in FREE_MAIL:
            doms.append(nd)
    h = host_of(c.get("profile_url"))
    if h and not any(s in h for s in SOCIAL) and h not in doms and h not in FREE_MAIL:
        doms.append(h)
    return doms


def build_known(contacts):
    known = []
    for c in contacts:
        if c["archived"] or not (c.get("email") or "").strip():
            continue
        for e in extract_emails(c["email"]):
            local, dom = e.rsplit("@", 1)
            if dom in FREE_MAIL or local in ROLE_LOCALS:
                continue
            known.append({"id": c["id"], "name": c["name"], "local": local, "domain": dom,
                          "org": c.get("organization_id"), "company": ascii_lower(c.get("company") or "").strip(),
                          "verified": c.get("verification_status") in ("verified", "partially_verified")})
    return known


def infer_patterns(target, domains, known):
    hits = {}
    tcomp = ascii_lower(target.get("company") or "").strip()
    for k in known:
        if k["id"] == target["id"]:
            continue
        same = (k["domain"] in domains
                or (target.get("organization_id") and k["org"] == target.get("organization_id"))
                or (tcomp and k["company"] == tcomp))
        if not same:
            continue
        for (f, l) in name_variants(k["name"]):
            for pname, fn in PATTERNS.items():
                try:
                    if fn(f, l) == k["local"]:
                        key = (pname, k["domain"])
                        hits.setdefault(key, set()).add(k["id"])
                except Exception:
                    pass
    return hits


def candidates_for(target, domains, known, ts):
    names = name_variants(target["name"])
    if not names:
        return [], "no_person_name"
    if not domains:
        return [], "no_domain"
    hits = infer_patterns(target, domains, known)
    cands = []
    seen = set()
    if hits:
        ranked = sorted(hits.items(), key=lambda kv: (-len(kv[1]), kv[0][0]))
        for (pname, pdom), ids in ranked:
            dom = pdom if pdom not in FREE_MAIL else domains[0]
            for (f, l) in names:
                email = PATTERNS[pname](f, l) + "@" + dom
                if email in seen:
                    continue
                seen.add(email)
                cands.append({"email": email, "pattern": pname, "domain": dom,
                              "status": "unverified_pattern", "pattern_basis": "observed_at_company",
                              "observed_from_contact_ids": sorted(ids),
                              "mx_valid": mx_valid(dom), "inferred_at": ts})
    else:
        dom = domains[0]
        mx = mx_valid(dom)
        for pname in DEFAULT_PATTERNS:
            f, l = names[0]
            email = PATTERNS[pname](f, l) + "@" + dom
            if email in seen:
                continue
            seen.add(email)
            cands.append({"email": email, "pattern": pname, "domain": dom,
                          "status": "unverified_pattern", "pattern_basis": "common_default",
                          "mx_valid": mx, "inferred_at": ts})
    return cands, "observed" if hits else "default"


def write_candidates(cid, cands, dry):
    if FILE_MODE:
        FILE_RESULTS.setdefault(str(cid), {"id": cid})["email_candidates"] = cands
        return
    if dry:
        return
    payload = dollar_quote(json.dumps(cands))
    psql(
        "UPDATE app.contacts SET enrichment_data = jsonb_set(coalesce(enrichment_data, '{}'::jsonb), "
        "'{email_candidates}', " + payload + "::jsonb, true) "
        "WHERE id = " + str(int(cid)) + " AND archived_at IS NULL AND coalesce(email, '') = '';"
    )


def http_json(url, headers=None, body=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data else "GET")
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "{}")


def apollo(c, domain):
    key = os.environ.get("APOLLO_API_KEY")
    if not key:
        return []
    names = name_variants(c["name"])
    if not names:
        return []
    f, l = names[0]
    li = c.get("profile_url") if "linkedin.com/in/" in (c.get("profile_url") or "") else None
    res = http_json("https://api.apollo.io/api/v1/people/match",
                    headers={"X-Api-Key": key, "Cache-Control": "no-cache"},
                    body={"first_name": f, "last_name": l, "domain": domain, "linkedin_url": li})
    p = res.get("person") or {}
    e = p.get("email")
    if e and "email_not_unlocked" not in e:
        return [{"email": e.lower(), "source": "apollo", "provider_status": p.get("email_status")}]
    return []


def hunter(c, domain):
    key = os.environ.get("HUNTER_API_KEY")
    names = name_variants(c["name"])
    if not key or not names or not domain:
        return []
    f, l = names[0]
    q = urllib.parse.urlencode({"domain": domain, "first_name": f, "last_name": l, "api_key": key})
    res = http_json("https://api.hunter.io/v2/email-finder?" + q)
    d = res.get("data") or {}
    if d.get("email"):
        st = ((d.get("verification") or {}).get("status"))
        return [{"email": d["email"].lower(), "source": "hunter", "provider_status": st}]
    return []


def prospeo(c, domain):
    key = os.environ.get("PROSPEO_API_KEY")
    if not key or not domain:
        return []
    res = http_json("https://api.prospeo.io/email-finder", headers={"X-KEY": key},
                    body={"full_name": c["name"], "company": domain})
    r = res.get("response") or {}
    if r.get("email"):
        return [{"email": r["email"].lower(), "source": "prospeo", "provider_status": r.get("email_status")}]
    return []


def pdl(c, domain):
    key = os.environ.get("PDL_API_KEY")
    if not key:
        return []
    params = {"name": c["name"], "api_key": key}
    if domain:
        params["company"] = domain
    if "linkedin.com/in/" in (c.get("profile_url") or ""):
        params["profile"] = c["profile_url"]
    res = http_json("https://api.peopledatalabs.com/v5/person/enrich?" + urllib.parse.urlencode(params))
    d = res.get("data") or {}
    if d.get("work_email"):
        return [{"email": d["work_email"].lower(), "source": "pdl", "provider_status": None}]
    return []


def verify_zerobounce(email):
    key = os.environ.get("ZEROBOUNCE_API_KEY")
    if not key:
        return None
    q = urllib.parse.urlencode({"api_key": key, "email": email})
    res = http_json("https://api.zerobounce.net/v2/validate?" + q)
    return (res.get("status") or "").lower() == "valid"


def verify_millionverifier(email):
    key = os.environ.get("MILLIONVERIFIER_API_KEY")
    if not key:
        return None
    q = urllib.parse.urlencode({"api": key, "email": email})
    res = http_json("https://api.millionverifier.com/api/v3/?" + q)
    return (res.get("result") or "").lower() == "ok"


def is_deliverable(found):
    checks = [verify_zerobounce(found["email"]), verify_millionverifier(found["email"])]
    checks = [c for c in checks if c is not None]
    if checks:
        return any(checks), "verifier"
    ps = (found.get("provider_status") or "").lower()
    if ps in ("verified", "valid"):
        return True, found["source"] + "_status"
    return False, "unconfirmed"


def promote_email(cid, email, source, dry):
    if FILE_MODE:
        # Suggestion only: the caller writes it to its store, and only if the email is still empty.
        FILE_RESULTS.setdefault(str(cid), {"id": cid})["verified_email_suggestion"] = {
            "email": email, "verified_by": source, "verified_at": now_iso()}
        return
    if dry:
        return
    e = dollar_quote(email)
    psql("UPDATE app.contacts SET email = " + e + ", "
         "enrichment_data = jsonb_set(coalesce(enrichment_data, '{}'::jsonb), '{email_verification}', "
         + dollar_quote(json.dumps({"email": email, "verified_by": source, "verified_at": now_iso()})) + "::jsonb, true) "
         "WHERE id = " + str(int(cid)) + " AND archived_at IS NULL AND coalesce(email, '') = '';")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--mx-patterns-only", action="store_true", help="pattern inference + MX check only; no external APIs; never writes email")
    mode.add_argument("--waterfall", action="store_true", help="pattern inference, then configured enrichment/verification APIs")
    ap.add_argument("--dry-run", action="store_true", help="compute and report, write nothing")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--container", help="Postgres docker container (env ROLODEX_PG_CONTAINER, default rolodex-postgres)")
    ap.add_argument("--user", help="Postgres user (env ROLODEX_PG_USER, default rolodex)")
    ap.add_argument("--db", help="Postgres database (env ROLODEX_PG_DB, default rolodex)")
    ap.add_argument("--psql-url", help="libpq connection URL; uses local psql instead of docker (env ROLODEX_PSQL_URL)")
    ap.add_argument("--input-json", help="file mode: exported contacts JSON (array or {contacts, organizations}); no database connection")
    ap.add_argument("--input-csv", help="file mode: exported contacts CSV; no database connection")
    ap.add_argument("--organizations-json", help="file mode: optional organizations JSON with id, name, domain, website")
    ap.add_argument("--output-json", help="file mode: write results JSON here (default: print to stdout)")
    ap.add_argument("--output-csv", help="file mode: also write results as CSV here")
    args = ap.parse_args()
    global FILE_MODE, FILE_CONTACTS
    if args.input_json and args.input_csv:
        ap.error("use only one of --input-json or --input-csv")
    if (args.output_json or args.output_csv or args.organizations_json) and not (args.input_json or args.input_csv):
        ap.error("--output-json/--output-csv/--organizations-json require --input-json or --input-csv")
    if args.input_json or args.input_csv:
        FILE_MODE = True
        FILE_CONTACTS = load_file_contacts(args.input_json, args.input_csv, args.organizations_json)
    else:
        configure_psql(args.container, args.user, args.db, args.psql_url)

    before = email_fingerprint()
    contacts = load_contacts()
    known = build_known(contacts)
    targets = [c for c in contacts if not c["archived"] and not (c.get("email") or "").strip()
               and ((c.get("company") or "").strip() or c.get("organization_id") or (c.get("profile_url") or "").strip())]
    if args.limit:
        targets = targets[:args.limit]

    ts = now_iso()
    stats = {"targets": len(targets), "with_candidates": 0, "with_mx_valid_candidates": 0,
             "observed_pattern": 0, "default_pattern": 0, "skipped_no_person_name": 0,
             "skipped_no_domain": 0, "candidate_emails": 0, "mx_valid_candidate_emails": 0,
             "api_found": 0, "promoted_verified": 0, "errors": 0}
    keys = {k: bool(os.environ.get(k)) for k in ("APOLLO_API_KEY", "HUNTER_API_KEY", "PROSPEO_API_KEY",
                                                  "PDL_API_KEY", "ZEROBOUNCE_API_KEY", "MILLIONVERIFIER_API_KEY")}
    errors = []
    for c in targets:
        try:
            domains = contact_domains(c)
            cands, basis = candidates_for(c, domains, known, ts)
            if basis == "no_person_name":
                stats["skipped_no_person_name"] += 1
            elif basis == "no_domain":
                stats["skipped_no_domain"] += 1
            elif basis == "observed":
                stats["observed_pattern"] += 1
            else:
                stats["default_pattern"] += 1

            if args.waterfall:
                found_all = []
                dom = domains[0] if domains else None
                for adapter in (apollo, hunter, prospeo, pdl):
                    try:
                        found_all.extend(adapter(c, dom))
                    except Exception as ex:
                        errors.append({"id": c["id"], "adapter": adapter.__name__, "error": str(ex)[:200]})
                    if found_all:
                        break
                promoted = False
                for fnd in found_all:
                    stats["api_found"] += 1
                    ok, by = is_deliverable(fnd)
                    if ok and not promoted:
                        promote_email(c["id"], fnd["email"], by, args.dry_run)
                        stats["promoted_verified"] += 1
                        promoted = True
                    elif not ok:
                        cands.append({"email": fnd["email"], "source": fnd["source"],
                                      "status": "unverified_api", "provider_status": fnd.get("provider_status"),
                                      "mx_valid": mx_valid(fnd["email"].rsplit("@", 1)[1]), "inferred_at": ts})
                if promoted:
                    continue

            if cands:
                write_candidates(c["id"], cands, args.dry_run)
                stats["with_candidates"] += 1
                stats["candidate_emails"] += len(cands)
                mxn = sum(1 for x in cands if x.get("mx_valid"))
                stats["mx_valid_candidate_emails"] += mxn
                if mxn:
                    stats["with_mx_valid_candidates"] += 1
        except Exception as ex:
            stats["errors"] += 1
            errors.append({"id": c["id"], "error": str(ex)[:300]})

    after = email_fingerprint()
    report = {
        "mode": "mx-patterns-only" if args.mx_patterns_only else "waterfall",
        "dry_run": args.dry_run,
        "run_at": ts,
        "api_keys_present": keys if args.waterfall else "not used in mx-patterns-only mode",
        "stats": stats,
        "domains_checked_mx": len(_mx_cache),
        "domains_mx_valid": sum(1 for v in _mx_cache.values() if v),
        "email_fingerprint_before": before,
        "email_fingerprint_after": after,
        "contacts_email_unchanged": before == after,
        "errors": errors[:20],
    }
    if FILE_MODE:
        report["backend"] = "file"
        report["dry_run"] = True  # file mode never writes to any store
        report["results"] = list(FILE_RESULTS.values())
        if args.output_json:
            with open(args.output_json, "w", encoding="utf-8") as f:
                json.dump(report, f, indent=2)
        if args.output_csv:
            with open(args.output_csv, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["id", "verified_email_suggestion", "verified_by", "candidate_emails", "candidate_statuses"])
                for r in FILE_RESULTS.values():
                    vs = r.get("verified_email_suggestion") or {}
                    cands = r.get("email_candidates") or []
                    w.writerow([r["id"], vs.get("email", ""), vs.get("verified_by", ""),
                                ";".join(x.get("email", "") for x in cands),
                                ";".join(x.get("status", "") for x in cands)])
        if args.output_json or args.output_csv:
            summary = {k: v for k, v in report.items() if k != "results"}
            summary["results_count"] = len(report["results"])
            print(json.dumps(summary, indent=2))
        else:
            print(json.dumps(report, indent=2))
        return 0 if stats["errors"] == 0 else 1
    print(json.dumps(report, indent=2))
    return 0 if stats["errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
