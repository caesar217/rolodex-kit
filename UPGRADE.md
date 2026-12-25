# Upgrading a Rolodex bot from rolodex-kit

These instructions are written for a Rolodex bot. When your user says:

> pull the latest updates from https://github.com/caesar217/rolodex-kit and apply them

follow these steps. The goal is an in-place upgrade that keeps every existing contact, login, and setting.

## 0. Ground rules

- Never delete, merge, archive, or overwrite contacts as part of an upgrade.
- Never write an unverified or pattern-guessed email into a contact's email field.
- Never put API keys, contact exports, or database dumps into the repository or into chat.
- Back up before changing a database schema.
- If a step fails, stop, leave the database as it was (the SQL files run in transactions), and report the error.

## 1. Fetch the latest kit

Download the repository without cloning it into a working project, for example:

```bash
mkdir -p rolodex-kit && cd rolodex-kit
curl -fsSL https://github.com/caesar217/rolodex-kit/archive/refs/heads/main.tar.gz | tar -xz --strip-components=1
```

Or download individual files from `https://raw.githubusercontent.com/caesar217/rolodex-kit/main/<path>`.

Read `README.md`, this file, and `skills/rolodex-enrichment-and-dedup.md`.

## 2. Identify the backend

- **Postgres**: contacts live in a PostgreSQL database with `app.contacts` and `app.organizations`. Continue with step 3.
- **Notion**: contacts live in Notion Contacts and Organizations databases. Skip to step 4.

If both exist, treat the store the user named as the system of record. If none was named, upgrade Postgres and leave Notion unchanged unless the user asks.

## 3. Postgres backend

1. Record a baseline:
   ```sql
   SELECT count(*) AS contacts FROM app.contacts;
   SELECT count(*) FILTER (WHERE coalesce(email, '') <> '') AS with_email FROM app.contacts;
   ```
2. Make a backup, for example:
   ```bash
   docker exec "${ROLODEX_PG_CONTAINER:-rolodex-postgres}" pg_dump -U "${ROLODEX_PG_USER:-rolodex}" -d "${ROLODEX_PG_DB:-rolodex}" -n app > rolodex-app-backup.sql
   ```
   Or, with a connection URL: `pg_dump "$ROLODEX_PSQL_URL" -n app > rolodex-app-backup.sql`.
3. Check that the expected columns exist (`name`, `company`, `title`, `industry`, `city`, `email`, `phone`, `profile_url`, `notes`, `sources_text`, `enrichment_data`, `organization_id`, `archived_at` on `app.contacts`; `name`, `domain`, `website` on `app.organizations`). If a column is missing, report it instead of renaming or dropping anything.
4. Apply the migrations in order, stopping on the first error:
   ```bash
   for f in sql/001_search.sql sql/002_search_tune.sql sql/003_duplicates.sql; do
     docker exec -i "${ROLODEX_PG_CONTAINER:-rolodex-postgres}" psql -X -v ON_ERROR_STOP=1 \
       -U "${ROLODEX_PG_USER:-rolodex}" -d "${ROLODEX_PG_DB:-rolodex}" < "$f" || break
   done
   ```
   They are idempotent, so re-running them is safe. Grants are skipped for roles that do not exist.
5. Install the script:
   ```bash
   mkdir -p rolodex-tools
   cp scripts/enrich_waterfall.py rolodex-tools/enrich_waterfall.py
   python3 -m py_compile rolodex-tools/enrich_waterfall.py
   ```
6. Configure the connection if the defaults do not match: `ROLODEX_PG_CONTAINER`, `ROLODEX_PG_USER`, `ROLODEX_PG_DB`, or `ROLODEX_PSQL_URL` (or `--container`, `--user`, `--db`, `--psql-url`).
7. Smoke test without writing anything:
   ```bash
   python3 rolodex-tools/enrich_waterfall.py --mx-patterns-only --dry-run --limit 5
   ```
   Then verify:
   ```sql
   SELECT * FROM app.search_contacts('Dovid', 5);
   SELECT count(*) FROM app.v_potential_duplicate_contacts;
   ```
8. Confirm the baseline counts from step 1 are unchanged.

## 4. Notion backend

1. Do not run the SQL files. They are for Postgres only.
2. Record a baseline: number of pages in the Contacts database, and how many have an email.
3. Install the script for file mode:
   ```bash
   mkdir -p rolodex-tools
   cp scripts/enrich_waterfall.py rolodex-tools/enrich_waterfall.py
   python3 -m py_compile rolodex-tools/enrich_waterfall.py
   ```
4. Export the Contacts database (and Organizations, if linked) to JSON or CSV, mapping properties to `id`, `name`, `company`, `email`, `profile_url`, `organization_id`, `company_domain`, `company_website`.
5. Run file mode, which never touches Notion or the export:
   ```bash
   python3 rolodex-tools/enrich_waterfall.py --mx-patterns-only --input-json contacts.json --output-json results.json
   ```
6. Apply results carefully: put `email_candidates` in a notes or candidates property, never in the Email property. Write a `verified_email_suggestion` to Email only if Email is still empty.
7. Do duplicate detection directly in Notion using the normalized matching rules in the skill (phone last 10 digits, lowercase email, LinkedIn slug, nickname-aware name similarity). Flag candidates for review; never merge or delete pages automatically.
8. Confirm the baseline counts are unchanged except for fields you intentionally filled with verified data.

## 5. Install the skill

Save `skills/rolodex-enrichment-and-dedup.md` as a Rolodex skill (or merge it into the existing enrichment skill), keeping any user-specific preferences already in place. From then on, enrichment and deduplication follow its bounded multi-wave process.

## 6. Report

Tell the user:

- which backend was upgraded and which kit version/commit was applied;
- which SQL objects now exist (Postgres) or that file mode was installed (Notion);
- baseline vs. after contact counts and email counts;
- duplicate candidates found, split into strong matches and weak shared-line matches;
- anything skipped, and any errors.
