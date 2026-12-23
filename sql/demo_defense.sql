-- Демонстрационные запросы для pgAdmin Query Tool (выполняются в тестовой базе).
-- Первый и второй блоки выделяются и запускаются по отдельности (от WITH до точки с запятой).
-- При одновременном выполнении всего файла pgAdmin отображает только последний результат.
-- Предварительно должны быть выполнены retailers.sql и demo_data.sql.
-- Данные в таблице не изменяются.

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

-- Пояснение к результату: у узлов 20 и 41 путь цикла одинаковый, но узел 41 находится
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

-- Пояснение к результату: обход вверх по parent_id идёт по цепочке 41 → 40 → 20 → 22 → 21 → 20.
-- Повтор узла 20 замыкает цикл. В первом запросе путь выводится в обратном
-- направлении: от родителя к дочернему узлу, 20 → 21 → 22 → 20.
