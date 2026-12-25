-- rolodex-kit 002_search_tune.sql
-- Idempotent tuning pass. Apply after 001_search.sql.
-- Limits nickname expansion to one hop and re-ranks app.search_contacts so multi-term
-- queries favor contacts that match every term. Safe to re-run. Does not modify contact data.
BEGIN;
DELETE FROM app.name_nicknames WHERE variant = 'velvel' AND canonical IN ('william','victor');
DELETE FROM app.name_nicknames WHERE canonical = 'velvel' AND variant = 'victor';

CREATE OR REPLACE FUNCTION app.expand_nicknames(q text)
RETURNS text[]
LANGUAGE sql STABLE
SET search_path TO 'app', 'public'
AS $$
  -- one hop only: query tokens plus their direct nickname variants
  WITH toks AS (
    SELECT DISTINCT t AS tok
    FROM regexp_split_to_table(lower(coalesce(q, '')), '[^[:alnum:]]+') t
    WHERE t <> ''
  )
  SELECT coalesce(array_agg(DISTINCT x), ARRAY[]::text[])
  FROM (
    SELECT tok AS x FROM toks
    UNION
    SELECT n.canonical FROM toks JOIN app.name_nicknames n ON n.variant = toks.tok
  ) s;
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
           app.expand_nicknames(q) AS variants,
           ARRAY(SELECT DISTINCT t FROM regexp_split_to_table(lower(coalesce(q, '')), '[^[:alnum:]]+') t WHERE length(t) >= 2) AS terms
  ),
  tq AS (
    SELECT p.*,
      CASE WHEN cardinality(p.terms) = 0 THEN NULL
           ELSE to_tsquery('english'::regconfig, (SELECT string_agg(t || ':*', ' | ') FROM unnest(p.terms) t)) END AS any_tq,
      CASE WHEN cardinality(p.variants) = 0 THEN NULL
           ELSE to_tsquery('english'::regconfig, (SELECT string_agg(v || ':*', ' | ') FROM unnest(p.variants) v WHERE position(v IN p.ql) = 0)) END AS nick_tq
    FROM p
  ),
  scored AS (
    SELECT c.*,
      tq.ql, tq.terms,
      cardinality(tq.terms) AS term_count,
      (c.search_tsv @@ tq.tsq) AS fts_all,
      (tq.any_tq IS NOT NULL AND c.search_tsv @@ tq.any_tq) AS fts_any,
      (tq.nick_tq IS NOT NULL AND c.search_tsv @@ tq.nick_tq) AS nick_hit,
      ts_rank_cd(c.search_tsv, tq.tsq) AS fts_rank,
      coalesce(ts_rank_cd(c.search_tsv, tq.any_tq), 0) AS any_rank,
      coalesce(ts_rank_cd(c.search_tsv, tq.nick_tq), 0) AS nick_rank,
      similarity(lower(coalesce(c.name, '')), tq.ql) AS name_sim,
      word_similarity(tq.ql, lower(coalesce(c.name, ''))) AS name_wsim,
      coalesce((SELECT max(word_similarity(v, lower(coalesce(c.name, '')))) FROM unnest(tq.variants) v), 0) AS nick_wsim,
      word_similarity(tq.ql, lower(concat_ws(' ', c.company, c.title, c.city, c.industry))) AS other_wsim,
      (SELECT count(*) FROM unnest(tq.terms) t
         WHERE c.search_tsv @@ to_tsquery('english'::regconfig, t || ':*')
            OR position(t IN lower(concat_ws(' ', c.name, c.company, c.title, c.city, c.industry, c.email))) > 0) AS term_hits
    FROM app.contacts c, tq
    WHERE c.archived_at IS NULL AND tq.ql <> ''
  ),
  final AS (
    SELECT s.*,
      CASE WHEN s.term_count > 0 THEN s.term_hits::real / s.term_count ELSE 0 END AS coverage
    FROM scored s
  )
  SELECT f.id, f.name, f.company, f.title, f.city, f.email, f.phone, f.profile_url,
    ( 4.0 * f.fts_rank
    + CASE WHEN f.fts_all THEN 1.0 ELSE 0 END
    + 2.0 * f.coverage
    + 0.8 * f.any_rank
    + 1.5 * f.nick_rank
    + 1.0 * f.name_sim
    + 0.8 * f.name_wsim
    + 0.6 * f.nick_wsim
    + 0.4 * f.other_wsim
    )::real AS score,
    concat_ws(', ',
      CASE WHEN f.fts_all THEN 'full_text_all_terms' WHEN f.fts_any THEN 'full_text_some_terms' END,
      CASE WHEN f.nick_hit THEN 'nickname' END,
      CASE WHEN f.name_sim > 0.3 OR f.name_wsim > 0.6 THEN 'fuzzy_name' END,
      CASE WHEN f.other_wsim > 0.6 THEN 'fuzzy_company_title_city' END
    ) AS match_reason
  FROM final f
  WHERE f.fts_any
     OR f.nick_hit
     OR f.name_sim > 0.3
     OR f.name_wsim > 0.6
     OR f.nick_wsim > 0.75
     OR f.other_wsim > 0.7
     OR (f.term_count > 1 AND f.term_hits = f.term_count)
  ORDER BY score DESC, f.name
  LIMIT greatest(coalesce(lim, 25), 1);
$$;
COMMIT;
