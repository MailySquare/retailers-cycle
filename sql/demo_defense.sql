-- ДЕМО ДЛЯ ЗАЩИТЫ: два запроса в одном файле.
-- Открой этот файл в pgAdmin → Query Tool в тестовой базе.
-- Сначала выдели первый запрос от WITH до точки с запятой и нажми F5.
-- Затем выдели второй запрос от WITH до точки с запятой и снова нажми F5.
-- Если выполнить весь файл разом, pgAdmin может показать только последний результат.
-- Требуется, чтобы retailers.sql и demo_data.sql уже были выполнены.
-- Данные не меняются.

-- ДЕМО №1. Четыре примера проверки иерархии.

WITH cases (step, scenario, retailer_id) AS (
    VALUES
        (1, 'Дерево без цикла', 3::bigint),
        (2, 'Цикл из трёх узлов', 20),
        (3, 'Цикл с хвостом', 41),
        (4, 'Самоссылка', 50)
)
SELECT
    s.scenario AS "Сценарий",
    s.retailer_id AS "ID",
    c.status AS "Результат",
    coalesce(c.cycle_path, '—') AS "Путь цикла",
    c.cycle_length AS "Узлов в цикле",
    c.depth AS "Переходов до корня или цикла"
FROM cases AS s
CROSS JOIN LATERAL retailer_project.check_retailer_cycle(s.retailer_id) AS c
ORDER BY s.step;

-- Что сказать: у 20 и 41 путь цикла одинаковый, но 41 находится
-- в двух переходах от цикла. Самоссылка 50 — цикл из одного узла.

-- ДЕМО №2. Разбираем цикл с хвостом пошагово.

WITH input (id) AS (VALUES (41::bigint))
SELECT
    ch.chain_level AS "Шаг",
    ch.node_id AS "ID узла",
    ch.node_parent_id AS "ID родителя",
    CASE
        WHEN NOT c.has_cycle AND ch.node_parent_id IS NULL THEN 'Корень'
        WHEN NOT c.has_cycle THEN 'Путь к корню'
        WHEN ch.chain_level < c.depth THEN 'Хвост'
        WHEN ch.chain_level = c.depth THEN 'Вход в цикл'
        ELSE 'Участник цикла'
    END AS "Роль узла",
    CASE WHEN c.has_cycle AND ch.chain_level = c.depth + c.cycle_length - 1
         THEN 'Родитель уже встречался: ' || ch.node_parent_id
    END AS "Где замыкается цикл"
FROM input AS i
CROSS JOIN LATERAL retailer_project.check_retailer_cycle(i.id) AS c
CROSS JOIN LATERAL retailer_project.get_retailer_chain(i.id) AS ch
ORDER BY ch.chain_level;

-- Что сказать: вверх по parent_id идём 41 → 40 → 20 → 22 → 21 → 20.
-- Повтор 20 замыкает цикл. В первом демо путь выводится в обратном
-- направлении: от родителя к ребёнку, 20 → 21 → 22 → 20.
