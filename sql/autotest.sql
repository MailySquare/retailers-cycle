-- Автотесты на малом наборе. Данные и записи журнала откатываются.
-- Запускать в тестовой БД: тест берёт исключительную блокировку таблицы.
BEGIN;
SET LOCAL search_path = retailer_project, pg_temp;
DROP TRIGGER IF EXISTS trg_retailers_no_cycle ON retailers;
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
DO $$
DECLARE
    t record; r record; err text; pass integer := 0; total integer := 0;
BEGIN
  FOR t IN SELECT * FROM (VALUES
    (1, '1. Дерево без цикла (лист)', 3, FALSE, 0, 2, NULL, NULL),
    (2, '1. Дерево без цикла (корень)', 1, FALSE, 0, 0, NULL, NULL),
    (3, '2. Цикл из 2 узлов', 10, TRUE, 2, 0, '10 -> 11 -> 10', NULL),
    (4, '2. Цикл из 2 узлов (др. узел)', 11, TRUE, 2, 0, '11 -> 10 -> 11', NULL),
    (5, '3. Цикл из 3 узлов', 20, TRUE, 3, 0, '20 -> 21 -> 22 -> 20', NULL),
    (6, '3. Цикл из 3 узлов (др. узел)', 22, TRUE, 3, 0, '22 -> 20 -> 21 -> 22', NULL),
    (7, '4. Цикл из 4 узлов', 60, TRUE, 4, 0, '60 -> 61 -> 62 -> 63 -> 60', NULL),
    (8, '5. Цикл с хвостом (2 в цикле 3)', 41, TRUE, 3, 2, '20 -> 21 -> 22 -> 20', NULL),
    (9, '6. Цикл с хвостом (2 в цикле 4)', 65, TRUE, 4, 2, '61 -> 62 -> 63 -> 60 -> 61', NULL),
    (10, '7. Самоссылка', 50, TRUE, 1, 0, '50 -> 50', NULL),
    (11, '8. Длинная цепочка без цикла', 75, FALSE, 0, 5, NULL, NULL),
    (12, '9. Несуществующий id', 999, NULL, NULL, NULL, NULL, 'RT002'),
    (13, '10. Пустой вход (NULL)', NULL, NULL, NULL, NULL, NULL, 'RT001')
  ) AS s(no, label, id, has_cycle, len, depth, path, expected_error) ORDER BY no LOOP
    total := total + 1;
    err := NULL;
    BEGIN
      SELECT * INTO STRICT r FROM check_retailer_cycle(t.id);
    EXCEPTION WHEN OTHERS THEN
      err := SQLSTATE;
    END;
    IF err IS NOT DISTINCT FROM t.expected_error AND
       (err IS NOT NULL OR (r.has_cycle, r.cycle_length, r.depth, r.cycle_path)
       IS NOT DISTINCT FROM (t.has_cycle, t.len, t.depth, t.path)) THEN
      pass := pass + 1;
      RAISE NOTICE 'PASS: %', t.label;
    ELSE
      RAISE NOTICE 'FAIL: %, SQLSTATE=%', t.label, err;
    END IF;
  END LOOP;
  RAISE NOTICE 'ИТОГО: пройдено % из %', pass, total;
  IF pass <> total THEN RAISE EXCEPTION 'Проверка одного ретейлера: есть ошибки'; END IF;
END;
$$;

DO $$
DECLARE t record; r record; pass integer := 0; total integer := 0;
BEGIN
  IF (SELECT count(*) FROM find_all_cycles()) <> 4 OR
     EXISTS (SELECT cycle_path FROM find_all_cycles() EXCEPT SELECT cycle_path FROM find_all_cycles_fast()) OR
     (SELECT count(*) FROM find_all_cycles_fast()) <> 4 THEN
    RAISE EXCEPTION 'Результаты двух вариантов проверки всей таблицы не совпадают';
  END IF;
  RAISE NOTICE 'PASS: обе функции нашли одни и те же 4 цикла';
  FOR t IN SELECT * FROM (VALUES
    (1, 'A. Родитель -> свой потомок', 2, 3, FALSE, 'RT004', '2 -> 3 -> 2'),
    (2, 'B. Родитель -> внук (3 узла)', 1, 4, FALSE, 'RT004', '1 -> 2 -> 4 -> 1'),
    (3, 'C. Самоссылка', 4, 4, FALSE, 'RT004', '4 -> 4'),
    (4, 'D. Допустимая смена (брат -> сын)', 4, 3, TRUE, NULL, NULL),
    (5, 'E. Сделать корневым (NULL)', 3, NULL, TRUE, NULL, NULL),
    (6, 'F. Новый родитель не найден', 3, 999, FALSE, 'RT006', NULL),
    (7, 'G. Ретейлер не найден', 999, 1, FALSE, 'RT002', NULL),
    (8, 'H. Пустой id', NULL, 1, FALSE, 'RT001', NULL),
    (9, 'I. Родитель в зацикленной ветке', 75, 41, FALSE, 'RT005', NULL),
    (10, 'J. Разрыв цикла (участник -> 1)', 10, 1, TRUE, NULL, NULL)
  ) AS s(no, label, id, parent_id, changed, code, path) ORDER BY no LOOP
    total := total + 1;
    SELECT * INTO STRICT r FROM change_retailer_parent(t.id, t.parent_id);
    IF (r.changed, r.error_code, r.cycle_path) IS NOT DISTINCT FROM (t.changed, t.code, t.path) THEN
      pass := pass + 1;
      RAISE NOTICE 'PASS: %', t.label;
    ELSE
      RAISE NOTICE 'FAIL: %, результат=%', t.label, r;
    END IF;
  END LOOP;
  RAISE NOTICE 'Смена родителя: пройдено % из %', pass, total;
  IF pass <> total THEN RAISE EXCEPTION 'Смена родителя: есть ошибки'; END IF;
END;
$$;

CREATE TRIGGER trg_retailers_no_cycle
AFTER INSERT OR UPDATE OF id, parent_id ON retailers
FOR EACH ROW EXECUTE FUNCTION trg_retailers_no_cycle_fn();
DO $$
BEGIN
  BEGIN
    INSERT INTO retailers (id, name, parent_id) VALUES (1001, 'X', 1002), (1002, 'Y', 1001);
    RAISE EXCEPTION 'Триггер пропустил цикл в многострочном INSERT';
  EXCEPTION WHEN SQLSTATE 'RT004' THEN
    RAISE NOTICE 'PASS: триггер отклонил цикл в многострочном INSERT';
  END;
  BEGIN
    UPDATE retailers SET parent_id = 2 WHERE id = 1;
    RAISE EXCEPTION 'Триггер пропустил цикл в UPDATE';
  EXCEPTION WHEN SQLSTATE 'RT004' THEN
    RAISE NOTICE 'PASS: триггер отклонил цикл в UPDATE';
  END;
END;
$$;
ROLLBACK;
