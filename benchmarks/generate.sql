-- Replace the OBIS collection rows with :rows deterministic synthetic points.
-- Usage: psql -v rows=1000000 -f generate.sql
\set ON_ERROR_STOP on
SELECT setseed(0.42);

-- Weighted hotspots: low ids are picked far more often. Hotspot 1 is the dense
-- area the benchmark viewport centres on.
CREATE TEMP TABLE hotspot AS
SELECT i,
       CASE WHEN i = 1 THEN 3.0 ELSE -180 + 360 * random() END AS lon,
       CASE WHEN i = 1 THEN 55.0 ELSE -60 + 130 * random() END AS lat,
       CASE WHEN i = 1 THEN 2.0 ELSE 0.1 + 4 * random() ^ 2 END AS sigma
FROM generate_series(1, 200) i;

-- Building the GiST index after loading is much faster than inserting into it.
SELECT indexname AS gist_name, indexdef AS gist_def FROM pg_indexes
WHERE tablename = 'samplesift_occurrence_collection' AND indexdef LIKE '%USING gist%' \gset
TRUNCATE samplesift_occurrence_collection;
DROP INDEX :"gist_name";

INSERT INTO samplesift_occurrence_collection (source_pk, lon, lat, depth, date, name, geometry)
SELECT 'p' || g, lon, lat, depth, date, name, ST_SetSRID(ST_MakePoint(lon, lat), 4326)
FROM (
    SELECT g,
           -- 90% Gaussian around a hotspot, 10% uniform background. Rounding to
           -- ~100 m repeats coordinates in dense areas, like resampled sites.
           round(CASE WHEN u_bg < 0.1 THEN -180 + 360 * u1
                 ELSE greatest(-180, least(180, h.lon + h.sigma * sqrt(-2 * ln(1 - u1)) * cos(2 * pi() * u2)))
                 END::numeric, 3)::float AS lon,
           round(CASE WHEN u_bg < 0.1 THEN -85 + 170 * u2
                 ELSE greatest(-85, least(85, h.lat + h.sigma * sqrt(-2 * ln(1 - u1)) * sin(2 * pi() * u2)))
                 END::numeric, 3)::float AS lat,
           round((5000 * u3 ^ 3)::numeric, 1)::float AS depth,
           date '2000-01-01' + floor(9500 * u4)::int AS date,
           -- 20 skewed categories: species_00 is the most common.
           'species_' || lpad(floor(20 * u5 ^ 2)::int::text, 2, '0') AS name
    FROM (
        SELECT g, random() AS u_bg, random() AS u1, random() AS u2, random() AS u3,
               random() AS u4, random() AS u5, 1 + floor(200 * random() ^ 3)::int AS hotspot
        FROM generate_series(1, :rows) g
    ) r
    JOIN hotspot h ON h.i = r.hotspot
) p;

:gist_def;
VACUUM ANALYZE samplesift_occurrence_collection;
SELECT count(*) AS rows, count(DISTINCT geometry) AS distinct_locations FROM samplesift_occurrence_collection;
