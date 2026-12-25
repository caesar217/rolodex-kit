-- rolodex-kit 003_duplicates.sql
-- Idempotent. Creates or replaces app.v_potential_duplicate_contacts, a read-only view of
-- candidate duplicate pairs matched on normalized phone, email, LinkedIn slug, or similar name.
-- Pairs that only share a phone used by 4 or more contacts are flagged weak_shared_line_only.
-- The view never merges or deletes contacts. Safe to re-run.
BEGIN;
CREATE OR REPLACE VIEW app.v_potential_duplicate_contacts AS
WITH active AS (
  SELECT c.id, c.name, c.company, c.city, c.email, c.phone, c.profile_url, c.organization_id, c.enrichment_data
  FROM app.contacts c
  WHERE c.archived_at IS NULL
),
phones AS (
  SELECT a.id, right(regexp_replace(p, '\D', '', 'g'), 10) AS phone10
  FROM active a,
       LATERAL unnest(ARRAY[a.phone, a.enrichment_data->>'contact_business_phone', a.enrichment_data->>'alternate_phone']) p
  WHERE length(regexp_replace(coalesce(p, ''), '\D', '', 'g')) >= 10
  GROUP BY 1, 2
),
phone_freq AS (
  SELECT phone10, count(DISTINCT id) AS n FROM phones GROUP BY phone10
),
emails AS (
  SELECT DISTINCT a.id, lower(m[1]) AS email_norm
  FROM active a,
       LATERAL regexp_matches(concat_ws(',', a.email, a.enrichment_data->>'contact_business_email'), '([A-Za-z0-9._%+''-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})', 'g') m
),
linkedins AS (
  SELECT DISTINCT a.id, lower(m[1]) AS slug
  FROM active a,
       LATERAL unnest(ARRAY[a.profile_url, a.enrichment_data->>'linkedin_url']) u,
       LATERAL regexp_match(u, 'linkedin\.com/in/([^/?#]+)', 'i') m
  WHERE length(m[1]) >= 3
),
pairs AS (
  SELECT p1.id AS a_id, p2.id AS b_id, 'phone'::text AS reason,
         CASE WHEN pf.n >= 4 THEN 'shared_line_phone:' || p1.phone10 ELSE 'phone:' || p1.phone10 END AS detail,
         pf.n >= 4 AS weak
  FROM phones p1 JOIN phones p2 ON p1.phone10 = p2.phone10 AND p1.id < p2.id
  JOIN phone_freq pf ON pf.phone10 = p1.phone10
  UNION ALL
  SELECT e1.id, e2.id, 'email', 'email:' || e1.email_norm, false
  FROM emails e1 JOIN emails e2 ON e1.email_norm = e2.email_norm AND e1.id < e2.id
  UNION ALL
  SELECT l1.id, l2.id, 'linkedin', 'linkedin:' || l1.slug, false
  FROM linkedins l1 JOIN linkedins l2 ON l1.slug = l2.slug AND l1.id < l2.id
  UNION ALL
  SELECT a.id, b.id, 'name_similarity',
         'name_similarity:' || round(similarity(lower(a.name), lower(b.name))::numeric, 3),
         false
  FROM active a JOIN active b ON a.id < b.id
  WHERE a.name IS NOT NULL AND b.name IS NOT NULL
    AND (
      similarity(lower(a.name), lower(b.name)) > 0.82
      OR (
        similarity(lower(a.name), lower(b.name)) > 0.72
        AND (
          (coalesce(a.company, '') <> '' AND lower(trim(a.company)) = lower(trim(b.company)))
          OR (a.organization_id IS NOT NULL AND a.organization_id = b.organization_id)
          OR (coalesce(a.city, '') <> '' AND lower(trim(a.city)) = lower(trim(b.city)))
        )
      )
    )
)
SELECT pr.a_id, pr.b_id,
       ca.name AS a_name, cb.name AS b_name,
       ca.company AS a_company, cb.company AS b_company,
       ca.city AS a_city, cb.city AS b_city,
       ca.email AS a_email, cb.email AS b_email,
       ca.phone AS a_phone, cb.phone AS b_phone,
       array_agg(DISTINCT pr.reason ORDER BY pr.reason) AS match_reasons,
       array_agg(DISTINCT pr.detail ORDER BY pr.detail) AS match_details,
       round(similarity(lower(ca.name), lower(cb.name))::numeric, 3) AS name_similarity,
       bool_and(pr.weak) AS weak_shared_line_only
FROM pairs pr
JOIN app.contacts ca ON ca.id = pr.a_id
JOIN app.contacts cb ON cb.id = pr.b_id
GROUP BY pr.a_id, pr.b_id, ca.name, cb.name, ca.company, cb.company, ca.city, cb.city, ca.email, cb.email, ca.phone, cb.phone;
COMMIT;
