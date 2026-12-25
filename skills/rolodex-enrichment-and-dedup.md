# Rolodex skill: persistent multi-wave enrichment and deduplication

Use this skill whenever the user asks to enrich contacts, find missing emails, find out where contacts currently work, clean up duplicates, or "keep going" on contact data. It applies to Rolodex contacts stored in **Postgres** (`app.contacts`, `app.organizations`) or in **Notion** (Contacts and Organizations databases).

## Principles

- **Keep going while verifiable clues remain.** Do not stop after one shallow pass. Work in bounded waves, and start another wave when the previous one produced new verified facts, new identifiers (a profile URL, a company domain, a phone), or new duplicate candidates worth checking.
- **Never fabricate.** Only record a value that a source supports. Record where each value came from and when.
- **Verified only for primary fields.** Never write a guessed or pattern-inferred email into the email field. Never replace an existing non-empty value with a weaker or conflicting one; flag the conflict for the user instead.
- **Never auto-merge or delete.** Duplicate detection produces candidates for review. Merging, archiving, or deleting needs the user's decision.
- **Respect access.** Use only accounts, sessions, and API keys the user has provided. Do not bypass logins, paywalls, or rate limits.

## Bounded waves

Run the waves in order. Suggested bounds: at most 3 full cycles over the waves, at most a fixed batch size per wave (for example 50 contacts), and stop early when a full cycle adds no new verified facts and no new duplicate candidates. Report progress after each cycle.

### Wave 1: first-party communications

Check sources the user already has and has allowed the bot to read, such as email signatures, calendar invites, message threads, and meeting notes. These are the most reliable way to identify name-only contacts.

- Match on phone number, email address, and full name together. A name alone is not enough when several people share it.
- Capture current company, title, email, and profile URLs only when the source clearly ties them to that contact.

### Wave 2: signed-in LinkedIn (only if the user has a signed-in session and allows it)

- Look up contacts that are still missing a current company, title, or profile URL.
- Confirm identity with at least two matching signals (name plus company, location, school, mutual connections, or a known profile URL).
- Record the profile URL, current company, and current title as shown, with the date checked.

### Wave 3: public web and registries

- Company websites and team pages, professional association directories, licensing or business registries, press releases, and conference speaker pages.
- Prefer sources that show the person currently in the role. Note older sources as possibly outdated.

### Wave 4: email pattern/MX and optional B2B waterfall

Postgres:

```bash
python3 rolodex-tools/enrich_waterfall.py --mx-patterns-only --dry-run
python3 rolodex-tools/enrich_waterfall.py --mx-patterns-only
# only when provider keys are configured:
python3 rolodex-tools/enrich_waterfall.py --waterfall --dry-run
```

Notion (or any other store): export to JSON or CSV, run file mode, then apply results back:

```bash
python3 rolodex-tools/enrich_waterfall.py --mx-patterns-only --input-json contacts.json --output-json results.json
python3 rolodex-tools/enrich_waterfall.py --waterfall --input-csv contacts.csv --output-csv results.csv
```

- Pattern candidates (`unverified_pattern`) and unconfirmed API results (`unverified_api`) go into `enrichment_data -> 'email_candidates'` (Postgres) or a notes/candidates property (Notion). Never into the email field.
- Only a `verified_email_suggestion`, or an email the script itself promoted after verification, counts as verified. Fill only an empty email field.
- Optional keys: `APOLLO_API_KEY`, `HUNTER_API_KEY`, `PROSPEO_API_KEY`, `PDL_API_KEY`, `ZEROBOUNCE_API_KEY`, `MILLIONVERIFIER_API_KEY`.

### Next cycle

After wave 4, check whether new identifiers were found (for example a company domain or profile URL for a contact that had none). If so, and the cycle limit is not reached, run the waves again for the contacts that still have gaps. Otherwise stop and report what remains unknown.

## Deduplication

Run duplicate detection at the start and after each cycle, because enrichment adds identifiers that reveal duplicates.

Postgres:

```sql
SELECT * FROM app.v_potential_duplicate_contacts
 WHERE NOT weak_shared_line_only
 ORDER BY name_similarity DESC;
```

Notion, or any store without the view, apply the same rules:

1. **Phone**: compare the last 10 digits of every phone on the contact. If the same number appears on 4 or more contacts, treat it as a shared office line (weak signal).
2. **Email**: compare lowercase email addresses.
3. **LinkedIn**: compare the profile slug from `linkedin.com/in/<slug>`, lowercased.
4. **Name**: compare names case-insensitively, expanding nickname variants (see the list in `sql/001_search.sql`, table `app.name_nicknames`). Treat high name similarity as a candidate, and treat moderate similarity as a candidate only when company, organization, or city also match.

Classify:

- **Strong**: same email, same LinkedIn slug, same personal phone, or very similar name plus matching company.
- **Weak**: shared office line only, or similar name with no other matching signal.

Present strong candidates to the user with the matching reasons. List weak candidates separately. Do not merge without approval. When the user approves a merge, keep the most complete verified values, preserve source notes, and keep a record of what was merged.

## Search

Postgres users can search with nickname and typo tolerance:

```sql
SELECT * FROM app.search_contacts('<query>', 25);
```

Notion users can search by filtering on name variants from the nickname list and on company, then checking close spellings manually.

## Reporting

After finishing, report:

- contacts processed, and how many were missing email, current company, or current title before and after;
- verified emails added, and unverified candidates stored separately;
- current companies and titles added, with source types;
- duplicate candidates: strong and weak, and any merges the user approved;
- how many cycles ran and why the process stopped;
- remaining gaps and what would be needed to fill them (for example a provider API key or access to a source).
