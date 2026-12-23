-- Запросы для SQL-редактора. Выполняйте нужный блок отдельно.
SELECT * FROM retailer_project.check_retailer_cycle(41);
SELECT * FROM retailer_project.get_retailer_chain(41);
SELECT * FROM retailer_project.check_retailer_cycle_logged(20);
SELECT * FROM retailer_project.find_all_cycles();
SELECT * FROM retailer_project.find_all_cycles_fast();
SELECT * FROM retailer_project.retailer_check_log ORDER BY log_id DESC LIMIT 30;

SELECT count(*) AS total_rows, count(*) FILTER (WHERE parent_id IS NULL) AS roots,
       max(id) AS max_id, pg_size_pretty(pg_total_relation_size('retailer_project.retailers')) AS size,
       to_regclass('retailer_project.idx_retailers_parent_id') IS NOT NULL AS has_parent_index
FROM retailer_project.retailers;

WITH sample AS (
    SELECT id FROM retailer_project.retailers ORDER BY random() LIMIT 2000
)
SELECT count(*) AS sampled, count(*) FILTER (WHERE c.has_cycle) AS leads_to_cycle,
       percentile_disc(0.50) WITHIN GROUP (ORDER BY c.depth) FILTER (WHERE NOT c.has_cycle) AS median_depth,
       percentile_disc(0.90) WITHIN GROUP (ORDER BY c.depth) FILTER (WHERE NOT c.has_cycle) AS p90_depth,
       max(c.depth) FILTER (WHERE NOT c.has_cycle) AS max_depth
FROM sample s CROSS JOIN LATERAL retailer_project.check_retailer_cycle(s.id) c;

-- Следующие команды меняют данные. Для демонстрации снимите комментарий.
-- SELECT * FROM retailer_project.change_retailer_parent(2, 3); -- RT004
-- SELECT * FROM retailer_project.change_retailer_parent(4, 3); -- допустимо
-- SELECT * FROM retailer_project.generate_retailers(100000, 12, 100, 1);
-- ANALYZE retailer_project.retailers;
