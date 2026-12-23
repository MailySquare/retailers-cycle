-- ВНИМАНИЕ: скрипт заменяет данные в retailer_project.retailers. Только для демо.
BEGIN;
SET LOCAL search_path = retailer_project, pg_temp;
TRUNCATE retailers;
-- Группа 1. Дерево без цикла: 1 -> 2 -> 3, 2 -> 4
INSERT INTO retailers (id, name, parent_id) VALUES
    (1, 'Корень (сеть А)', NULL),
    (2, 'Филиал А-1',      1),
    (3, 'Магазин А-1-1',   2),
    (4, 'Магазин А-1-2',   2);

-- Группа 2. Цикл из 2 узлов: 10 <-> 11
INSERT INTO retailers (id, name, parent_id) VALUES
    (10, 'Ретейлер Б-1', NULL),
    (11, 'Ретейлер Б-2', 10);
UPDATE retailers SET parent_id = 11 WHERE id = 10;

-- Группа 3. Цикл из 3 узлов: 20 -> 21 -> 22 -> 20
INSERT INTO retailers (id, name, parent_id) VALUES
    (20, 'Ретейлер В-1', NULL),
    (21, 'Ретейлер В-2', 20),
    (22, 'Ретейлер В-3', 21);
UPDATE retailers SET parent_id = 22 WHERE id = 20;

-- Группа 4. Хвост из 2 узлов на цикле 20/21/22
INSERT INTO retailers (id, name, parent_id) VALUES
    (40, 'Хвост В-1', 20),
    (41, 'Хвост В-2', 40);

-- Группа 5. Самоссылка: 50 -> 50
INSERT INTO retailers (id, name, parent_id) VALUES (50, 'Ретейлер Г (сам себе родитель)', NULL);
UPDATE retailers SET parent_id = 50 WHERE id = 50;

-- Группа 6. Цикл из 4 узлов
INSERT INTO retailers (id, name, parent_id) VALUES
    (60, 'Ретейлер Д-1', NULL),
    (61, 'Ретейлер Д-2', 60),
    (62, 'Ретейлер Д-3', 61),
    (63, 'Ретейлер Д-4', 62);
UPDATE retailers SET parent_id = 63 WHERE id = 60;

-- Группа 7. Хвост из 2 узлов на цикле из 4 узлов
INSERT INTO retailers (id, name, parent_id) VALUES
    (64, 'Хвост Д-1', 61),
    (65, 'Хвост Д-2', 64);

-- Группа 8. Длинная цепочка без цикла (глубина 5)
INSERT INTO retailers (id, name, parent_id) VALUES
    (70, 'Корень Е',    NULL),
    (71, 'Е уровень 1', 70),
    (72, 'Е уровень 2', 71),
    (73, 'Е уровень 3', 72),
    (74, 'Е уровень 4', 73),
    (75, 'Е уровень 5', 74);
COMMIT;
