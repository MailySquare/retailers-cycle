-- Сравнение плана обхода от корней до/после индекса в тестовой БД.
-- Индекс временно удаляется/создаётся, исходное состояние восстановит ROLLBACK.
BEGIN;
SET LOCAL search_path = retailer_project, pg_temp;
ANALYZE retailers;
DROP INDEX IF EXISTS retailer_project.idx_retailers_parent_id;
EXPLAIN (ANALYZE, BUFFERS)
WITH RECURSIVE tree AS (
    SELECT id FROM retailers WHERE parent_id IS NULL
    UNION ALL
    SELECT c.id FROM retailers c JOIN tree t ON c.parent_id = t.id
) SELECT count(*) FROM tree;

CREATE INDEX idx_retailers_parent_id ON retailers (parent_id);
EXPLAIN (ANALYZE, BUFFERS)
WITH RECURSIVE tree AS (
    SELECT id FROM retailers WHERE parent_id IS NULL
    UNION ALL
    SELECT c.id FROM retailers c JOIN tree t ON c.parent_id = t.id
) SELECT count(*) FROM tree;
ROLLBACK;
