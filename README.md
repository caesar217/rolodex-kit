# rolodex-kit

Reusable toolkit for Rolodex bots: Postgres fuzzy and full-text contact search, duplicate detection, and a safe email-enrichment waterfall. It works for contacts stored in **Postgres** or in **Notion**.

Repository: https://github.com/caesar217/rolodex-kit

## What's in the kit

| Path | Purpose |
| --- | --- |
| `sql/001_search.sql` | Enables `pg_trgm`, adds trigram indexes, a stored generated `app.contacts.search_tsv` column, the `app.name_nicknames` table, `app.expand_nicknames(text)`, and `app.search_contacts(text, int)`. |
| `sql/002_search_tune.sql` | Tuning pass: one-hop nickname expansion and better ranking for multi-term queries. |
| `sql/003_duplicates.sql` | Read-only view `app.v_potential_duplicate_contacts` that flags candidate duplicates by normalized phone, email, LinkedIn slug, and name similarity. |
| `scripts/enrich_waterfall.py` | Email-pattern inference plus MX checks, and an optional B2B API waterfall. Includes a JSON/CSV file mode for Notion and other backends. |
| `skills/rolodex-enrichment-and-dedup.md` | Bot skill: persistent, bounded multi-wave enrichment and deduplication for Postgres or Notion. |
| `UPGRADE.md` | Step-by-step, bot-friendly instructions for pulling and applying updates in place. |
| `LICENSE` | MIT. |

All SQL files are idempotent and wrapped in transactions. They add search and review objects only. They never delete, merge, or rewrite contacts.

## Requirements

- Postgres backend: PostgreSQL with the `pg_trgm` extension available (included in standard PostgreSQL and in the official Docker images), plus a Rolodex schema with `app.contacts` and `app.organizations`.
  - `app.contacts` columns used: `id`, `name`, `company`, `title`, `industry`, `city`, `email`, `phone`, `profile_url`, `notes`, `sources_text`, `enrichment_data`, `organization_id`, `archived_at`.
  - `app.organizations` columns used: `id`, `name`, `domain`, `website`.
- Notion backend: a Contacts database and an Organizations database. No SQL is needed.
- Python 3.8+ (standard library only) and `dig` (from BIND/dnsutils) for MX lookups.
- For the Postgres path of the script: `docker` (when Postgres runs in a container) or a local `psql` (when using a connection URL).

## Quick start: Postgres

Apply the migrations in order:

```bash
psql "$ROLODEX_PSQL_URL" -v ON_ERROR_STOP=1 -f sql/001_search.sql
psql "$ROLODEX_PSQL_URL" -v ON_ERROR_STOP=1 -f sql/002_search_tune.sql
psql "$ROLODEX_PSQL_URL" -v ON_ERROR_STOP=1 -f sql/003_duplicates.sql
```

If Postgres runs in Docker:

```bash
for f in sql/001_search.sql sql/002_search_tune.sql sql/003_duplicates.sql; do
  docker exec -i "${ROLODEX_PG_CONTAINER:-rolodex-postgres}" psql -X -v ON_ERROR_STOP=1 \
    -U "${ROLODEX_PG_USER:-rolodex}" -d "${ROLODEX_PG_DB:-rolodex}" < "$f"
done
```

Search and review duplicates:

```sql
SELECT * FROM app.search_contacts('Dovid', 10);
SELECT * FROM app.v_potential_duplicate_contacts
 WHERE NOT weak_shared_line_only
 ORDER BY name_similarity DESC;
```

`GRANT` statements only run for roles that exist, so databases without `readonly` or `bot_writer` roles apply cleanly.

## Quick start: enrichment script

Pattern inference plus MX check. Makes no external API calls and never writes `app.contacts.email`:

```bash
python3 scripts/enrich_waterfall.py --mx-patterns-only --dry-run
python3 scripts/enrich_waterfall.py --mx-patterns-only
```

Full waterfall, which also calls whichever provider keys are set:

```bash
python3 scripts/enrich_waterfall.py --waterfall --dry-run
```

### How it stays safe

1. It finds contacts with no email that have a company, organization, or profile URL.
2. It works out the company domain from `enrichment_data.company_domain`, the organization's domain or website, or a non-social profile URL.
3. It infers the company's email pattern (`first.last`, `flast`, `first`, `firstl`, and others) from contacts at the same company who already have an email. If none is observed, it falls back to common patterns.
4. It checks the domain's MX records with `dig`.
5. Pattern guesses are stored **only** as candidates in `app.contacts.enrichment_data -> 'email_candidates'` with status `unverified_pattern`. They are never written to `app.contacts.email`.
6. In `--waterfall` mode, an email found through an API is written to `app.contacts.email` **only** when ZeroBounce returns `valid`, MillionVerifier returns `ok`, or (if no verifier key is set) the provider itself reports `verified`/`valid`. It only fills an empty email and never overwrites an existing one. Unconfirmed API results are stored as candidates with status `unverified_api`.

Every run prints a JSON report with an md5 fingerprint of all stored emails before and after, so you can confirm whether any email changed.

### Postgres connection settings

| Setting | CLI flag | Default |
| --- | --- | --- |
| `ROLODEX_PG_CONTAINER` | `--container` | `rolodex-postgres` |
| `ROLODEX_PG_USER` | `--user` | `rolodex` |
| `ROLODEX_PG_DB` | `--db` | `rolodex` |
| `ROLODEX_PSQL_URL` | `--psql-url` | unset (uses `docker exec`; when set, a local `psql` connects directly) |

### JSON/CSV file mode (Notion and other backends)

File mode never connects to a database and never modifies the input file.

```bash
python3 scripts/enrich_waterfall.py --mx-patterns-only --input-json contacts.json --output-json results.json
python3 scripts/enrich_waterfall.py --waterfall --input-csv contacts.csv --output-csv results.csv
```

- `--input-json` accepts a JSON array of contacts, or `{"contacts": [...], "organizations": [...]}`. `--organizations-json` can supply organizations separately.
- Contact fields read: `id`, `name`, `company`, `email`, `profile_url` (or `linkedin_url`), `organization_id`, `company_domain`, `company_website`, `org_domain`, `org_website`, `verification_status`, `archived`/`archived_at`, and `enrichment_data` (object or JSON string). Export Notion properties under these names.
- The results list, per contact `id`, any `email_candidates` (always unverified) and a `verified_email_suggestion` only when an API result was confirmed deliverable. The bot copies a verified suggestion into the Notion email property only if that property is still empty, and stores candidates in a notes or candidates property, never in the email property.

## Optional API keys

Set any of these as environment variables. Providers without a key are skipped.

| Variable | Provider | Use |
| --- | --- | --- |
| `APOLLO_API_KEY` | Apollo.io | People match / work email |
| `HUNTER_API_KEY` | Hunter.io | Email finder |
| `PROSPEO_API_KEY` | Prospeo | Email finder |
| `PDL_API_KEY` | People Data Labs | Person enrich / work email |
| `ZEROBOUNCE_API_KEY` | ZeroBounce | Email verification |
| `MILLIONVERIFIER_API_KEY` | MillionVerifier | Email verification |

Never commit API keys to a repository.

## Enrichment and deduplication skill

See [`skills/rolodex-enrichment-and-dedup.md`](skills/rolodex-enrichment-and-dedup.md). It tells a Rolodex bot to keep working in bounded multi-wave passes (first-party communications, signed-in LinkedIn, public web and registries, then email pattern/MX and the optional B2B waterfall) until duplicates and missing emails, current companies, and current titles are cleared as far as verifiable evidence allows, without ever inventing data.

## Updating

See [`UPGRADE.md`](UPGRADE.md). To update an existing Rolodex bot, say:

> pull the latest updates from https://github.com/caesar217/rolodex-kit and apply them
