-- rolodex-kit 001_search.sql
-- Idempotent. Adds pg_trgm indexes, a stored generated search_tsv column on app.contacts,
-- the app.name_nicknames table, app.expand_nicknames(text), and app.search_contacts(text, int).
-- Expects the standard Rolodex schema: app.contacts (name, company, title, industry, city,
-- email, notes, sources_text, enrichment_data, phone, profile_url, archived_at) and
-- app.organizations (name, domain, website). Safe to re-run. Does not modify contact data.
BEGIN;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- trigram indexes
CREATE INDEX IF NOT EXISTS contacts_name_trgm ON app.contacts USING gin (name gin_trgm_ops);
CREATE INDEX IF NOT EXISTS contacts_company_trgm ON app.contacts USING gin (company gin_trgm_ops);
CREATE INDEX IF NOT EXISTS contacts_title_trgm ON app.contacts USING gin (title gin_trgm_ops);
CREATE INDEX IF NOT EXISTS contacts_email_trgm ON app.contacts USING gin (email gin_trgm_ops);
CREATE INDEX IF NOT EXISTS contacts_city_trgm ON app.contacts USING gin (city gin_trgm_ops);
CREATE INDEX IF NOT EXISTS organizations_name_trgm ON app.organizations USING gin (name gin_trgm_ops);
CREATE INDEX IF NOT EXISTS organizations_domain_trgm ON app.organizations USING gin (domain gin_trgm_ops);
CREATE INDEX IF NOT EXISTS organizations_website_trgm ON app.organizations USING gin (website gin_trgm_ops);

-- full-text document (generated + stored => auto-maintained and backfilled)
ALTER TABLE app.contacts ADD COLUMN IF NOT EXISTS search_tsv tsvector
GENERATED ALWAYS AS (
  setweight(to_tsvector('english'::regconfig, coalesce(name, '')), 'A') ||
  setweight(to_tsvector('english'::regconfig, coalesce(company, '') || ' ' || coalesce(title, '')), 'B') ||
  setweight(to_tsvector('english'::regconfig, coalesce(industry, '') || ' ' || coalesce(city, '') || ' ' || coalesce(email, '')), 'C') ||
  setweight(to_tsvector('english'::regconfig,
      coalesce(notes, '') || ' ' || coalesce(sources_text, '') || ' ' ||
      coalesce(enrichment_data::text, '')), 'D')
) STORED;
CREATE INDEX IF NOT EXISTS contacts_search_tsv_gin ON app.contacts USING gin (search_tsv);

-- nickname groups (common given-name variants and diminutives)
CREATE TABLE IF NOT EXISTS app.name_nicknames (
  variant text NOT NULL,
  canonical text NOT NULL,
  PRIMARY KEY (variant, canonical)
);
INSERT INTO app.name_nicknames (variant, canonical) VALUES
 ('velvel','wolf'),('velvel','zeev'),('velvel','zev'),('velvel','william'),('velvel','victor'),('velvel','wolfe'),
 ('wolf','velvel'),('zeev','velvel'),('zev','velvel'),('victor','velvel'),
 ('dovid','david'),('dave','david'),('dudi','david'),('david','dovid'),
 ('serg','sergey'),('serg','sergei'),('serg','serge'),('sergey','serg'),('sergei','serg'),
 ('moshe','moses'),('moishy','moshe'),('moishi','moshe'),('moe','moshe'),('morris','moshe'),
 ('yanky','yaakov'),('yankel','yaakov'),('yanki','yaakov'),('jacob','yaakov'),('jack','yaakov'),('yaakov','jacob'),
 ('yossi','yosef'),('yossel','yosef'),('joseph','yosef'),('joe','yosef'),('yosef','joseph'),
 ('avi','avraham'),('avrum','avraham'),('abraham','avraham'),('avraham','abraham'),
 ('shloime','shlomo'),('shloimy','shlomo'),('solomon','shlomo'),('shlomo','solomon'),
 ('itzik','yitzchak'),('isaac','yitzchak'),('yitzchak','isaac'),
 ('mendy','menachem'),('mendel','menachem'),
 ('berel','dov'),('berl','dov'),
 ('shmulik','shmuel'),('shmiel','shmuel'),('samuel','shmuel'),('sam','shmuel'),('shmuel','samuel'),
 ('leibel','aryeh'),('aryeh','leibel'),('hershel','tzvi'),('hershy','tzvi'),('tzvi','hershel'),
 ('pinny','pinchas'),('pinchas','pinny'),('motty','mordechai'),('mordy','mordechai'),('mordechai','mordy'),
 ('sruly','yisrael'),('israel','yisrael'),('yisrael','israel'),('elly','eliyahu'),('eli','eliyahu'),('eliyahu','eli'),
 ('chaim','hyman'),('michael','mike'),('mike','michael'),('robert','rob'),('rob','robert'),('william','bill'),('bill','william'),
 ('alexander','alex'),('alex','alexander'),('benjamin','ben'),('ben','benjamin'),('daniel','dan'),('dan','daniel'),
 ('jonathan','jon'),('jon','jonathan'),('nicholas','nick'),('nick','nicholas'),('anthony','tony'),('tony','anthony'),
 ('elizabeth','liz'),('liz','elizabeth'),('katherine','kate'),('kate','katherine'),('rebecca','becky'),('becky','rebecca')
ON CONFLICT DO NOTHING;

CREATE OR REPLACE FUNCTION app.expand_nicknames(q text)
RETURNS text[]
LANGUAGE sql STABLE
SET search_path TO 'app', 'public'
AS $$
  WITH RECURSIVE toks AS (
    SELECT DISTINCT t AS tok
    FROM regexp_split_to_table(lower(coalesce(q, '')), '[^[:alnum:]]+') t
    WHERE t <> ''
  ),
  walk(tok) AS (
    SELECT tok FROM toks
    UNION
    SELECT n.canonical FROM walk w JOIN app.name_nicknames n ON n.variant = w.tok
  )
  SELECT coalesce(array_agg(DISTINCT tok), ARRAY[]::text[]) FROM walk;
$$;

CREATE OR REPLACE FUNCTION app.search_contacts(q text, lim int DEFAULT 25)
RETURNS TABLE (
  id bigint,
  name text,
  company text,
  title text,
  city text,
  email text,
  phone text,
  profile_url text,
  score real,
  match_reason text
)
LANGUAGE sql STABLE
SET search_path TO 'app', 'public'
AS $$
  WITH p AS (
    SELECT lower(trim(coalesce(q, ''))) AS ql,
           websearch_to_tsquery('english'::regconfig, coalesce(q, '')) AS tsq,
           app.expand_nicknames(q) AS variants
  ),
  nick AS (
    -- OR-tsquery over nickname variants not already in the query text
    SELECT CASE WHEN count(*) = 0 THEN NULL
                ELSE to_tsquery('english'::regconfig, string_agg(quote_literal(v) , ' | ')) END AS ntsq
    FROM p, unnest(p.variants) v
    WHERE position(v IN p.ql) = 0
  ),
  scored AS (
    SELECT c.*,
      ts_rank_cd(c.search_tsv, p.tsq) AS fts_rank,
      coalesce(ts_rank_cd(c.search_tsv, nick.ntsq), 0) AS nick_rank,
      similarity(lower(coalesce(c.name, '')), p.ql) AS name_sim,
      word_similarity(p.ql, lower(coalesce(c.name, ''))) AS name_wsim,
      (SELECT max(word_similarity(v, lower(coalesce(c.name, '')))) FROM unnest(p.variants) v) AS nick_wsim,
      word_similarity(p.ql, lower(concat_ws(' ', c.company, c.title, c.city, c.industry))) AS other_wsim,
      (SELECT count(*) FROM regexp_split_to_table(p.ql, '[^[:alnum:]]+') t
         WHERE t <> '' AND position(t IN lower(concat_ws(' ', c.name, c.company, c.title, c.city, c.industry, c.email, c.notes, c.enrichment_data::text))) > 0) AS term_hits,
      (SELECT count(*) FROM regexp_split_to_table(p.ql, '[^[:alnum:]]+') t WHERE t <> '') AS term_count,
      (c.search_tsv @@ p.tsq) AS fts_hit,
      (nick.ntsq IS NOT NULL AND c.search_tsv @@ nick.ntsq) AS nick_hit
    FROM app.contacts c, p, nick
    WHERE c.archived_at IS NULL AND p.ql <> ''
  )
  SELECT s.id, s.name, s.company, s.title, s.city, s.email, s.phone, s.profile_url,
    ( 3.0 * s.fts_rank
    + 1.5 * s.nick_rank
    + 1.0 * s.name_sim
    + 0.8 * s.name_wsim
    + 0.6 * coalesce(s.nick_wsim, 0)
    + 0.5 * s.other_wsim
    + 0.4 * CASE WHEN s.term_count > 0 THEN s.term_hits::real / s.term_count ELSE 0 END
    )::real AS score,
    concat_ws(', ',
      CASE WHEN s.fts_hit THEN 'full_text' END,
      CASE WHEN s.nick_hit THEN 'nickname' END,
      CASE WHEN s.name_sim > 0.3 OR s.name_wsim > 0.5 THEN 'fuzzy_name' END,
      CASE WHEN s.other_wsim > 0.5 THEN 'fuzzy_company_title_city' END
    ) AS match_reason
  FROM scored s, p
  WHERE s.fts_hit
     OR s.nick_hit
     OR s.name_sim > 0.3
     OR s.name_wsim > 0.5
     OR coalesce(s.nick_wsim, 0) > 0.6
     OR s.other_wsim > 0.6
     OR (s.term_count > 1 AND s.term_hits = s.term_count)
  ORDER BY score DESC, s.name
  LIMIT greatest(coalesce(lim, 25), 1);
$$;

-- Grants are optional: skip any role that does not exist in this database.
DO $$
DECLARE
  r text;
BEGIN
  FOREACH r IN ARRAY ARRAY['readonly', 'bot_writer'] LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('GRANT SELECT ON app.name_nicknames TO %I', r);
      EXECUTE format('GRANT EXECUTE ON FUNCTION app.expand_nicknames(text) TO %I', r);
      EXECUTE format('GRANT EXECUTE ON FUNCTION app.search_contacts(text, int) TO %I', r);
    END IF;
  END LOOP;
END $$;
COMMIT;
