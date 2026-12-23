#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
retailers_menu.py - проверка иерархии ретейлеров на ацикличность (PostgreSQL).

ОДИН ФАЙЛ: меню + вся SQL/PL/pgSQL-часть + генератор большой БД (до 20 млн) + CSV + автотест.

Запуск:
    pip install psycopg2-binary
    python retailers_menu.py

Параметры подключения спрашиваются при старте (Enter = значение по умолчанию).
Можно задать переменные окружения PGHOST, PGPORT, PGDATABASE, PGUSER, PGPASSWORD.

Формат CSV для загрузки (разделитель ; или ,), первая строка - заголовок:
    id;name;parent_id
    1;Корень (сеть А);
    2;Филиал А-1;1
Пустой parent_id (или NULL) = корневой ретейлер.

Коды ошибок функций проверки (SQLSTATE):
    RT001 - id не задан (NULL)
    RT002 - ретейлер с таким id не найден
    RT003 - в цепочке родителей встретился несуществующий родитель
Коды отклонённых строк при загрузке CSV (пишутся в журнал):
    CSV01 - неверный формат строки / значения
    CSV02 - повтор id в файле
    CSV03 - такой id уже есть в таблице
    CSV04 - родитель не найден (ни в файле, ни в таблице)
Коды при смене родителя (функция change_retailer_parent и триггер):
    RT004 - изменение отклонено: возник бы цикл (выводится путь цикла)
    RT005 - новый родитель уже находится в зацикленной ветке
    RT006 - новый родитель не найден
Журнал (retailer_check_log): OK / CYCLE / ERROR / LOAD_REJECT / CHANGE / REJECT.
Процедура ТОЛЬКО НАХОДИТ ошибки и ничего не исправляет сама (требование заказчика).

Две проверки всей таблицы (результат одинаков, отличается скорость):
    find_all_cycles()       - классическая: от каждого узла вверх по родителям с запоминанием пути;
    find_all_cycles_fast()  - оптимизированная: сначала одним рекурсивным запросом ВНИЗ от корней
                              (по индексу parent_id) отмечаются все «здоровые» узлы, и только
                              оставшиеся (циклы и хвосты, ведущие в циклы) разбираются обходом вверх.
Нумерацию пунктов меню см. в списке MENU внизу файла (сообщения программы берут номера оттуда).
"""

import csv
import getpass
import io
import os
import random
import re
import sys
import time
from contextlib import contextmanager

try:
    import psycopg2
    from psycopg2.extras import execute_values
except ImportError:  # pragma: no cover
    psycopg2 = None
    execute_values = None


# =====================================================================
#                         SQL: ТАБЛИЦЫ
# =====================================================================

SQL_CREATE_TABLES = r"""
DROP TABLE IF EXISTS retailers CASCADE;

CREATE TABLE retailers (
    id         BIGINT        NOT NULL,
    name       VARCHAR(200)  NOT NULL,
    parent_id  BIGINT,
    CONSTRAINT pk_retailers PRIMARY KEY (id),
    CONSTRAINT fk_retailers_parent FOREIGN KEY (parent_id) REFERENCES retailers (id)
);

COMMENT ON TABLE  retailers           IS 'Иерархия ретейлеров платёжной платформы';
COMMENT ON COLUMN retailers.parent_id IS 'id родителя; NULL у корневого ретейлера';

-- Журнал проверок и ошибок (не удаляется при пересоздании retailers)
CREATE TABLE IF NOT EXISTS retailer_check_log (
    log_id       BIGSERIAL    PRIMARY KEY,
    logged_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    retailer_id  BIGINT,
    event_type   VARCHAR(20)  NOT NULL,   -- OK / CYCLE / ERROR / LOAD_REJECT / CHANGE / REJECT
    err_code     VARCHAR(10),
    message      TEXT         NOT NULL
);
"""

# =====================================================================
#                         SQL: ФУНКЦИИ
# =====================================================================

SQL_FUNCTIONS = r"""
DROP TRIGGER IF EXISTS trg_retailers_no_cycle ON retailers;
DROP FUNCTION IF EXISTS trg_retailers_no_cycle_fn();
DROP FUNCTION IF EXISTS change_retailer_parent(BIGINT, BIGINT);
DROP FUNCTION IF EXISTS would_create_cycle(BIGINT, BIGINT);
DROP FUNCTION IF EXISTS check_retailer_cycle_logged(BIGINT);
DROP FUNCTION IF EXISTS find_all_cycles_fast();
DROP FUNCTION IF EXISTS find_all_cycles();
DROP FUNCTION IF EXISTS check_retailer_cycle(BIGINT);
DROP FUNCTION IF EXISTS get_retailer_chain(BIGINT);

-- 1) Проверка одного ретейлера: обход вверх по родителям с запоминанием пройденных узлов
CREATE OR REPLACE FUNCTION check_retailer_cycle(
    p_id            BIGINT,
    OUT has_cycle     BOOLEAN,
    OUT status        TEXT,
    OUT cycle_length  INT,
    OUT depth         INT,
    OUT cycle_path    TEXT,
    OUT cycle_names   TEXT
) LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_order  BIGINT[] := '{}';   -- пройденные узлы по порядку обхода (вверх)
    v_ids    BIGINT[];
    v_cnt    INT := 0;
    v_start  INT;
    v_cur    BIGINT;
    v_next   BIGINT;
    i        INT;
BEGIN
    has_cycle    := FALSE;
    status       := 'Цикла нет';
    cycle_length := 0;
    depth        := 0;
    cycle_path   := NULL;
    cycle_names  := NULL;

    IF p_id IS NULL THEN
        RAISE EXCEPTION 'Не задан id ретейлера (id = NULL)' USING ERRCODE = 'RT001';
    END IF;

    v_cur := p_id;

    WHILE v_cur IS NOT NULL LOOP
        -- Вернулись в уже пройденный узел -> цикл
        v_start := array_position(v_order, v_cur);
        IF v_start IS NOT NULL THEN
            has_cycle    := TRUE;
            status       := 'ЦИКЛ ОБНАРУЖЕН';
            cycle_length := v_cnt - v_start + 1;
            depth        := v_start - 1;

            -- Обход шёл вверх (дочь -> родитель), поэтому выводим в обратном
            -- порядке, чтобы путь читался "родитель -> сын -> внук -> родитель".
            v_ids := ARRAY[v_cur];
            FOR i IN REVERSE v_cnt .. v_start + 1 LOOP
                v_ids := v_ids || v_order[i];
            END LOOP;
            v_ids := v_ids || v_cur;

            cycle_path  := array_to_string(v_ids, ' -> ');
            cycle_names := (
                SELECT string_agg(r.name, ' -> ' ORDER BY u.ord)
                FROM unnest(v_ids) WITH ORDINALITY AS u(node_id, ord)
                JOIN retailers r ON r.id = u.node_id
            );
            RETURN;
        END IF;

        v_cnt   := v_cnt + 1;
        v_order := v_order || v_cur;

        SELECT r.parent_id INTO v_next FROM retailers r WHERE r.id = v_cur;
        IF NOT FOUND THEN
            IF v_cnt = 1 THEN
                RAISE EXCEPTION 'Ретейлер с id = % не найден', p_id USING ERRCODE = 'RT002';
            ELSE
                RAISE EXCEPTION 'Цепочка родителей ретейлера % ведёт к несуществующему id = %', p_id, v_cur
                    USING ERRCODE = 'RT003';
            END IF;
        END IF;
        v_cur := v_next;
    END LOOP;

    -- Дошли до корня (NULL): цикла нет, depth = число уровней над ретейлером
    depth := v_cnt - 1;
END;
$$;


-- 2) Цепочка родителей снизу вверх (по строке на узел): показывает ход обхода
CREATE OR REPLACE FUNCTION get_retailer_chain(p_id BIGINT)
RETURNS TABLE (
    chain_level     INT,
    node_id         BIGINT,
    node_name       VARCHAR,
    node_parent_id  BIGINT
) LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_seen  BIGINT[] := '{}';
    v_cur   BIGINT;
    v_lvl   INT := 0;
    v_name  VARCHAR;
    v_par   BIGINT;
BEGIN
    IF p_id IS NULL THEN
        RAISE EXCEPTION 'Не задан id ретейлера (id = NULL)' USING ERRCODE = 'RT001';
    END IF;

    v_cur := p_id;

    WHILE v_cur IS NOT NULL AND NOT (v_cur = ANY (v_seen)) LOOP
        SELECT r.name, r.parent_id INTO v_name, v_par FROM retailers r WHERE r.id = v_cur;
        IF NOT FOUND THEN
            IF v_lvl = 0 THEN
                RAISE EXCEPTION 'Ретейлер с id = % не найден', p_id USING ERRCODE = 'RT002';
            ELSE
                RAISE EXCEPTION 'Цепочка родителей ретейлера % ведёт к несуществующему id = %', p_id, v_cur
                    USING ERRCODE = 'RT003';
            END IF;
        END IF;

        chain_level    := v_lvl;
        node_id        := v_cur;
        node_name      := v_name;
        node_parent_id := v_par;
        RETURN NEXT;

        v_seen := v_seen || v_cur;
        v_lvl  := v_lvl + 1;
        v_cur  := v_par;
    END LOOP;
END;
$$;


-- 3) Проверка с записью в журнал. Ошибки не пробрасываются, а возвращаются
--    в полях error_code / error_message (и пишутся в retailer_check_log).
CREATE OR REPLACE FUNCTION check_retailer_cycle_logged(p_id BIGINT)
RETURNS TABLE (
    has_cycle     BOOLEAN,
    status        TEXT,
    cycle_length  INT,
    depth         INT,
    cycle_path    TEXT,
    cycle_names   TEXT,
    error_code    TEXT,
    error_message TEXT
) LANGUAGE plpgsql AS $$
DECLARE
    c        RECORD;
    v_state  TEXT;
    v_msg    TEXT;
BEGIN
    BEGIN
        SELECT * INTO c FROM check_retailer_cycle(p_id);

        has_cycle     := c.has_cycle;
        status        := c.status;
        cycle_length  := c.cycle_length;
        depth         := c.depth;
        cycle_path    := c.cycle_path;
        cycle_names   := c.cycle_names;
        error_code    := NULL;
        error_message := NULL;

        IF c.has_cycle THEN
            INSERT INTO retailer_check_log (retailer_id, event_type, message)
            VALUES (p_id, 'CYCLE', 'Цикл из ' || c.cycle_length || ' узл.: ' || c.cycle_path);
        ELSE
            INSERT INTO retailer_check_log (retailer_id, event_type, message)
            VALUES (p_id, 'OK', 'Цикла нет, уровней до корня: ' || c.depth);
        END IF;
        RETURN NEXT;
        RETURN;
    EXCEPTION WHEN OTHERS THEN
        v_state := SQLSTATE;
        v_msg   := SQLERRM;
    END;

    INSERT INTO retailer_check_log (retailer_id, event_type, err_code, message)
    VALUES (p_id, 'ERROR', v_state, v_msg);

    has_cycle     := NULL;
    status        := 'ОШИБКА';
    cycle_length  := NULL;
    depth         := NULL;
    cycle_path    := NULL;
    cycle_names   := NULL;
    error_code    := v_state;
    error_message := v_msg;
    RETURN NEXT;
END;
$$;


-- 4) Проверка всей таблицы: все циклы за один проход (каждый узел посещается один раз)
CREATE OR REPLACE FUNCTION find_all_cycles()
RETURNS TABLE (
    cycle_no      INT,
    cycle_length  INT,
    cycle_path    TEXT,
    cycle_names   TEXT
) LANGUAGE plpgsql AS $$
DECLARE
    r       RECORD;
    v_cur   BIGINT;
    v_next  BIGINT;
    v_path  BIGINT[];
    v_pos   INT;
    v_ids   BIGINT[];
    v_no    INT := 0;
    i       INT;
BEGIN
    -- done = узлы, чьи цепочки уже полностью разобраны
    CREATE TEMP TABLE IF NOT EXISTS _cyc_done (id BIGINT PRIMARY KEY);
    TRUNCATE _cyc_done;

    FOR r IN SELECT x.id AS start_id FROM retailers x ORDER BY x.id LOOP
        IF EXISTS (SELECT 1 FROM _cyc_done d WHERE d.id = r.start_id) THEN
            CONTINUE;
        END IF;

        v_path := '{}';
        v_cur  := r.start_id;

        LOOP
            EXIT WHEN v_cur IS NULL;
            -- упёрлись в уже разобранный узел: нового цикла в этой ветке нет
            IF EXISTS (SELECT 1 FROM _cyc_done d WHERE d.id = v_cur) THEN
                EXIT;
            END IF;

            v_pos := array_position(v_path, v_cur);
            IF v_pos IS NOT NULL THEN
                -- нашли цикл: узлы v_path[v_pos .. конец]
                v_no  := v_no + 1;
                v_ids := ARRAY[v_cur];
                FOR i IN REVERSE array_length(v_path, 1) .. v_pos + 1 LOOP
                    v_ids := v_ids || v_path[i];
                END LOOP;
                v_ids := v_ids || v_cur;

                cycle_no     := v_no;
                cycle_length := array_length(v_path, 1) - v_pos + 1;
                cycle_path   := array_to_string(v_ids, ' -> ');
                cycle_names  := (
                    SELECT string_agg(t.name, ' -> ' ORDER BY u.ord)
                    FROM unnest(v_ids) WITH ORDINALITY AS u(node_id, ord)
                    JOIN retailers t ON t.id = u.node_id
                );
                RETURN NEXT;
                EXIT;
            END IF;

            v_path := v_path || v_cur;
            SELECT t.parent_id INTO v_next FROM retailers t WHERE t.id = v_cur;
            v_cur := v_next;
        END LOOP;

        IF array_length(v_path, 1) IS NOT NULL THEN
            INSERT INTO _cyc_done (id) SELECT unnest(v_path) ON CONFLICT DO NOTHING;
        END IF;
    END LOOP;
END;
$$;

-- 4б) ОПТИМИЗИРОВАННАЯ проверка всей таблицы (тот же результат, что у find_all_cycles()).
--     Идея: у каждого узла один родитель, поэтому всё, что достижимо ВНИЗ от корней
--     (parent_id IS NULL), заведомо не лежит на цикле и не ведёт в цикл. Такой обход - один
--     рекурсивный запрос по индексу parent_id, каждый узел посещается один раз (UNION ALL безопасен:
--     от корней вниз цикл недостижим). Остаются только «подозрительные» узлы: сами циклы и
--     хвосты, ведущие в них. Их (обычно доли процента) разбираем обходом вверх, как в find_all_cycles().
CREATE OR REPLACE FUNCTION find_all_cycles_fast()
RETURNS TABLE (
    cycle_no      INT,
    cycle_length  INT,
    cycle_path    TEXT,
    cycle_names   TEXT
) LANGUAGE plpgsql AS $$
DECLARE
    r       RECORD;
    v_cur   BIGINT;
    v_next  BIGINT;
    v_path  BIGINT[];
    v_pos   INT;
    v_ids   BIGINT[];
    v_no    INT := 0;
    i       INT;
BEGIN
    CREATE TEMP TABLE IF NOT EXISTS _fc_ok   (id BIGINT PRIMARY KEY);
    CREATE TEMP TABLE IF NOT EXISTS _fc_done (id BIGINT PRIMARY KEY);
    TRUNCATE _fc_ok;
    TRUNCATE _fc_done;

    -- шаг 1: все узлы, достижимые от корней вниз
    INSERT INTO _fc_ok (id)
    WITH RECURSIVE tree AS (
        SELECT x.id FROM retailers x WHERE x.parent_id IS NULL
        UNION ALL
        SELECT c.id FROM retailers c JOIN tree t ON c.parent_id = t.id
    )
    SELECT tree.id FROM tree;

    -- шаг 2: оставшиеся узлы (циклы + хвосты) разбираем обходом вверх
    FOR r IN SELECT x.id AS start_id
             FROM retailers x
             WHERE NOT EXISTS (SELECT 1 FROM _fc_ok o WHERE o.id = x.id)
             ORDER BY x.id
    LOOP
        IF EXISTS (SELECT 1 FROM _fc_done d WHERE d.id = r.start_id) THEN
            CONTINUE;
        END IF;

        v_path := '{}';
        v_cur  := r.start_id;

        LOOP
            EXIT WHEN v_cur IS NULL;
            IF EXISTS (SELECT 1 FROM _fc_done d WHERE d.id = v_cur) THEN
                EXIT;
            END IF;

            v_pos := array_position(v_path, v_cur);
            IF v_pos IS NOT NULL THEN
                v_no  := v_no + 1;
                v_ids := ARRAY[v_cur];
                FOR i IN REVERSE array_length(v_path, 1) .. v_pos + 1 LOOP
                    v_ids := v_ids || v_path[i];
                END LOOP;
                v_ids := v_ids || v_cur;

                cycle_no     := v_no;
                cycle_length := array_length(v_path, 1) - v_pos + 1;
                cycle_path   := array_to_string(v_ids, ' -> ');
                cycle_names  := (
                    SELECT string_agg(t.name, ' -> ' ORDER BY u.ord)
                    FROM unnest(v_ids) WITH ORDINALITY AS u(node_id, ord)
                    JOIN retailers t ON t.id = u.node_id
                );
                RETURN NEXT;
                EXIT;
            END IF;

            v_path := v_path || v_cur;
            SELECT t.parent_id INTO v_next FROM retailers t WHERE t.id = v_cur;
            v_cur := v_next;
        END LOOP;

        IF array_length(v_path, 1) IS NOT NULL THEN
            INSERT INTO _fc_done (id) SELECT unnest(v_path) ON CONFLICT DO NOTHING;
        END IF;
    END LOOP;
END;
$$;

-- 5) Проверка ДО сохранения: создаст ли цикл назначение p_id нового родителя p_new_parent.
--    Идём вверх от нового родителя; если дошли до p_id - цикл. Порядок пути:
--    родитель -> сын -> внук -> родитель (как просил заказчик).
CREATE OR REPLACE FUNCTION would_create_cycle(
    p_id BIGINT, p_new_parent BIGINT,
    OUT creates_cycle BOOLEAN, OUT cycle_path TEXT, OUT cycle_names TEXT
) LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_chain BIGINT[] := '{}';
    v_ids   BIGINT[];
    v_cur   BIGINT;
    v_next  BIGINT;
    i       INT;
BEGIN
    creates_cycle := FALSE;
    cycle_path := NULL;
    cycle_names := NULL;

    IF p_id IS NULL THEN
        RAISE EXCEPTION 'Не задан id ретейлера (id = NULL)' USING ERRCODE = 'RT001';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM retailers WHERE id = p_id) THEN
        RAISE EXCEPTION 'Ретейлер с id = % не найден', p_id USING ERRCODE = 'RT002';
    END IF;
    IF p_new_parent IS NULL THEN
        RETURN;                      -- делаем корневым: цикла быть не может
    END IF;

    v_cur := p_new_parent;
    WHILE v_cur IS NOT NULL LOOP
        IF v_cur = p_id THEN
            v_ids := ARRAY[p_id];
            FOR i IN REVERSE coalesce(array_length(v_chain, 1), 0) .. 1 LOOP
                v_ids := v_ids || v_chain[i];
            END LOOP;
            v_ids := v_ids || p_id;
            creates_cycle := TRUE;
            cycle_path  := array_to_string(v_ids, ' -> ');
            cycle_names := (
                SELECT string_agg(r.name, ' -> ' ORDER BY u.ord)
                FROM unnest(v_ids) WITH ORDINALITY AS u(node_id, ord)
                JOIN retailers r ON r.id = u.node_id
            );
            RETURN;
        END IF;

        IF v_cur = ANY (v_chain) THEN
            RAISE EXCEPTION 'Новый родитель % находится в ветке, где уже есть цикл (повтор id = %)',
                p_new_parent, v_cur USING ERRCODE = 'RT005';
        END IF;

        SELECT r.parent_id INTO v_next FROM retailers r WHERE r.id = v_cur;
        IF NOT FOUND THEN
            IF v_cur = p_new_parent THEN
                RAISE EXCEPTION 'Новый родитель с id = % не найден', p_new_parent USING ERRCODE = 'RT006';
            ELSE
                RAISE EXCEPTION 'Цепочка родителей ведёт к несуществующему id = %', v_cur USING ERRCODE = 'RT003';
            END IF;
        END IF;
        v_chain := v_chain || v_cur;
        v_cur := v_next;
    END LOOP;
END;
$$;


-- 6) Смена родителя с проверкой: цикл -> изменение НЕ сохраняется, запись в журнал;
--    цикла нет -> родитель меняется (сохранение), запись в журнал. Ошибки возвращаются полями.
CREATE OR REPLACE FUNCTION change_retailer_parent(p_id BIGINT, p_new_parent BIGINT)
RETURNS TABLE (
    changed       BOOLEAN,
    status        TEXT,
    cycle_path    TEXT,
    cycle_names   TEXT,
    error_code    TEXT,
    error_message TEXT
) LANGUAGE plpgsql AS $$
DECLARE
    c        RECORD;
    v_state  TEXT;
    v_msg    TEXT;
BEGIN
    BEGIN
        SELECT * INTO c FROM would_create_cycle(p_id, p_new_parent);
        IF c.creates_cycle THEN
            INSERT INTO retailer_check_log (retailer_id, event_type, err_code, message)
            VALUES (p_id, 'REJECT', 'RT004',
                    'Смена родителя на ' || p_new_parent || ' отклонена, возник бы цикл: ' || c.cycle_path);
            changed := FALSE;  status := 'ИЗМЕНЕНИЕ ОТКЛОНЕНО: возник бы цикл';
            cycle_path := c.cycle_path;  cycle_names := c.cycle_names;
            error_code := 'RT004';
            error_message := 'Назначение родителя ' || coalesce(p_new_parent::TEXT, 'NULL') || ' создаёт цикл';
            RETURN NEXT;
            RETURN;
        END IF;

        UPDATE retailers SET parent_id = p_new_parent WHERE id = p_id;
        INSERT INTO retailer_check_log (retailer_id, event_type, message)
        VALUES (p_id, 'CHANGE', 'Родитель изменён на ' || coalesce(p_new_parent::TEXT, 'NULL (корень)'));
        changed := TRUE;  status := 'Цикла нет, изменение сохранено';
        cycle_path := NULL;  cycle_names := NULL;  error_code := NULL;  error_message := NULL;
        RETURN NEXT;
        RETURN;
    EXCEPTION WHEN OTHERS THEN
        v_state := SQLSTATE;
        v_msg   := SQLERRM;
    END;

    INSERT INTO retailer_check_log (retailer_id, event_type, err_code, message)
    VALUES (p_id, 'REJECT', v_state, 'Смена родителя на ' || coalesce(p_new_parent::TEXT, 'NULL') || ' отклонена: ' || v_msg);
    changed := FALSE;  status := 'ОШИБКА';
    cycle_path := NULL;  cycle_names := NULL;
    error_code := v_state;  error_message := v_msg;
    RETURN NEXT;
END;
$$;


-- 7) Триггерная функция (триггер устанавливается отдельно через SQL_TRIGGER_ON).
--    В PostgreSQL чтение той же таблицы в BEFORE-триггере уровня строки разрешено
--    (в Oracle это дало бы ORA-04091 "мутирующая таблица").
--    Для массовых загрузок: SET retailers.skip_cycle_check = 'on' отключает проверку в сеансе.
CREATE OR REPLACE FUNCTION trg_retailers_no_cycle_fn() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    c RECORD;
BEGIN
    IF current_setting('retailers.skip_cycle_check', true) = 'on' THEN
        RETURN NEW;
    END IF;
    IF NEW.parent_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.parent_id = NEW.id THEN       -- у новой строки потомков нет: цикл только самоссылкой
            RAISE EXCEPTION 'Изменение отклонено: цикл %', NEW.id || ' -> ' || NEW.id USING ERRCODE = 'RT004';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.parent_id IS NOT DISTINCT FROM OLD.parent_id THEN
        RETURN NEW;
    END IF;
    SELECT * INTO c FROM would_create_cycle(NEW.id, NEW.parent_id);
    IF c.creates_cycle THEN
        RAISE EXCEPTION 'Изменение отклонено: возник бы цикл %', c.cycle_path USING ERRCODE = 'RT004';
    END IF;
    RETURN NEW;
END;
$$;
"""

SQL_TRIGGER_ON = r"""
DROP TRIGGER IF EXISTS trg_retailers_no_cycle ON retailers;
CREATE TRIGGER trg_retailers_no_cycle
    BEFORE INSERT OR UPDATE OF parent_id ON retailers
    FOR EACH ROW EXECUTE PROCEDURE trg_retailers_no_cycle_fn();
"""
SQL_TRIGGER_OFF = "DROP TRIGGER IF EXISTS trg_retailers_no_cycle ON retailers;"

# =====================================================================
#            МАЛЫЙ ТЕСТОВЫЙ НАБОР (13 сценариев автотеста)
# =====================================================================

SQL_SMALL_DATA = r"""
SET retailers.skip_cycle_check = 'on';
TRUNCATE retailers CASCADE;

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
RESET retailers.skip_cycle_check;
"""

# Автотест: (метка, id, есть_цикл, длина_цикла, хвост, путь, код_ошибки)
AUTOTEST_CASES = [
    ("1. Дерево без цикла (лист)",      3,    False, 0, 2, None,                          None),
    ("1. Дерево без цикла (корень)",    1,    False, 0, 0, None,                          None),
    ("2. Цикл из 2 узлов",              10,   True,  2, 0, "10 -> 11 -> 10",              None),
    ("2. Цикл из 2 узлов (др. узел)",   11,   True,  2, 0, "11 -> 10 -> 11",              None),
    ("3. Цикл из 3 узлов",              20,   True,  3, 0, "20 -> 21 -> 22 -> 20",        None),
    ("3. Цикл из 3 узлов (др. узел)",   22,   True,  3, 0, "22 -> 20 -> 21 -> 22",        None),
    ("4. Цикл из 4 узлов",              60,   True,  4, 0, "60 -> 61 -> 62 -> 63 -> 60",  None),
    ("5. Цикл с хвостом (2 в цикле 3)", 41,   True,  3, 2, "20 -> 21 -> 22 -> 20",        None),
    ("6. Цикл с хвостом (2 в цикле 4)", 65,   True,  4, 2, "61 -> 62 -> 63 -> 60 -> 61",  None),
    ("7. Самоссылка",                   50,   True,  1, 0, "50 -> 50",                    None),
    ("8. Длинная цепочка без цикла",    75,   False, 0, 5, None,                          None),
    ("9. Несуществующий id",            999,  None,  None, None, None,                    "RT002"),
    ("10. Пустой вход (NULL)",          None, None,  None, None, None,                    "RT001"),
]

# Автотест смены родителя: (метка, id, новый_родитель, изменено, код_ошибки, путь_цикла)
# Выполняется по порядку на малом наборе (успешные смены меняют данные).
CHANGE_CASES = [
    ("A. Родитель -> свой потомок",       2,    3,    False, "RT004", "2 -> 3 -> 2"),
    ("B. Родитель -> внук (3 узла)",      1,    4,    False, "RT004", "1 -> 2 -> 4 -> 1"),
    ("C. Самоссылка",                     4,    4,    False, "RT004", "4 -> 4"),
    ("D. Допустимая смена (брат -> сын)", 4,    3,    True,  None,    None),
    ("E. Сделать корневым (NULL)",        3,    None, True,  None,    None),
    ("F. Новый родитель не найден",       3,    999,  False, "RT006", None),
    ("G. Ретейлер не найден",             999,  1,    False, "RT002", None),
    ("H. Пустой id",                      None, 1,    False, "RT001", None),
    ("I. Родитель в зацикленной ветке",   75,   41,   False, "RT005", None),
    ("J. Разрыв цикла (участник -> 1)",   10,   1,    True,  None,    None),
]

# Пример CSV: малый набор + заведомо плохие строки (для демонстрации проверки файла)
SAMPLE_CSV_ROWS = [
    (1, "Корень (сеть А)", ""), (2, "Филиал А-1", 1), (3, "Магазин А-1-1", 2), (4, "Магазин А-1-2", 2),
    (10, "Ретейлер Б-1", 11), (11, "Ретейлер Б-2", 10),
    (20, "Ретейлер В-1", 22), (21, "Ретейлер В-2", 20), (22, "Ретейлер В-3", 21),
    (40, "Хвост В-1", 20), (41, "Хвост В-2", 40),
    (50, "Ретейлер Г (сам себе родитель)", 50),
    (60, "Ретейлер Д-1", 63), (61, "Ретейлер Д-2", 60), (62, "Ретейлер Д-3", 61), (63, "Ретейлер Д-4", 62),
    (64, "Хвост Д-1", 61), (65, "Хвост Д-2", 64),
    (70, "Корень Е", ""), (71, "Е уровень 1", 70), (72, "Е уровень 2", 71),
    (73, "Е уровень 3", 72), (74, "Е уровень 4", 73), (75, "Е уровень 5", 74),
    # --- заведомо плохие строки ---
    ("abc", "Плохой id", ""),            # CSV01: id не число
    (3, "Дубликат id 3", 1),             # CSV02: повтор id в файле
    (80, "", 1),                         # CSV01: пустое название
    (81, "Сирота", 999999),              # CSV04: родитель не существует
    (82, "Потомок сироты", 81),          # CSV04: цепочка к несуществующему родителю
]


# =====================================================================
#                    ЧИСТАЯ ЛОГИКА (без БД) - тестируется отдельно
# =====================================================================

def read_csv(path):
    """Читает и проверяет CSV. Возвращает (rows, rejects).
    rows:    [(id, name, parent_id|None)]
    rejects: [(номер_строки, id|None, код, причина)]"""
    rows, rejects, seen = [], [], set()
    with open(path, encoding="utf-8-sig", newline="") as f:
        head = f.readline()
        f.seek(0)
        delim = ";" if head.count(";") >= head.count(",") else ","
        for line_no, row in enumerate(csv.reader(f, delimiter=delim), start=1):
            if not row or all(not c.strip() for c in row):
                continue
            if line_no == 1 and not re.fullmatch(r"-?\d+", row[0].strip()):
                continue  # строка заголовка
            if len(row) != 3:
                rejects.append((line_no, None, "CSV01",
                                f"ожидалось 3 поля (id;name;parent_id), найдено {len(row)}"))
                continue
            sid, name, spar = (c.strip() for c in row)
            if not re.fullmatch(r"-?\d+", sid) or abs(int(sid)) >= 2 ** 63:
                rejects.append((line_no, None, "CSV01", f"id не является числом: «{sid}»"))
                continue
            rid = int(sid)
            if rid in seen:
                rejects.append((line_no, rid, "CSV02", f"повтор id = {rid} в файле"))
                continue
            if not name:
                rejects.append((line_no, rid, "CSV01", "пустое название"))
                continue
            if len(name) > 200:
                rejects.append((line_no, rid, "CSV01", "название длиннее 200 символов"))
                continue
            if spar == "" or spar.upper() == "NULL":
                par = None
            elif re.fullmatch(r"-?\d+", spar) and abs(int(spar)) < 2 ** 63:
                par = int(spar)
            else:
                rejects.append((line_no, rid, "CSV01", f"parent_id не является числом: «{spar}»"))
                continue
            seen.add(rid)
            rows.append((rid, name, par))
    return rows, rejects


def build_cycle_rows(n, k, rng=random):
    """Строки для добавления k циклов (длина 2..6, часть с хвостами) и самоссылок.
    id начинаются с n+1. Возвращает (rows, closes, expected_cycles, next_id).
    rows   - (id, name, parent_id) для вставки (замыкающая связь = NULL)
    closes - (id, parent_id) - замыкающие связи, проставляются UPDATE-ом"""
    rows, closes, nid, expected = [], [], n + 1, 0
    for c in range(k):
        ln = 2 + c % 5
        ids = list(range(nid, nid + ln))
        nid += ln
        for i, x in enumerate(ids):
            rows.append((x, f"Цикл {c + 1} / узел {i + 1}", ids[i - 1] if i > 0 else None))
        closes.append((ids[0], ids[-1]))
        prev = rng.choice(ids)
        for t in range(c % 4):                      # хвост из 0..3 узлов
            rows.append((nid, f"Хвост {c + 1}.{t + 1}", prev))
            prev = nid
            nid += 1
        expected += 1
    for s in range(max(1, k // 4) if k > 0 else 0):  # самоссылки
        rows.append((nid, f"Самоссылка {s + 1}", None))
        closes.append((nid, nid))
        nid += 1
        expected += 1
    return rows, closes, expected, nid


# =====================================================================
#                          РАБОТА С БД
# =====================================================================

LAST_EXPECTED_CYCLES = None   # сколько циклов заложил последний генератор


def connect():
    print("=== Подключение к PostgreSQL (Enter = значение по умолчанию) ===")
    host = input(f"Хост [{os.getenv('PGHOST', 'localhost')}]: ").strip() or os.getenv("PGHOST", "localhost")
    port = input(f"Порт [{os.getenv('PGPORT', '5432')}]: ").strip() or os.getenv("PGPORT", "5432")
    db = input(f"База данных [{os.getenv('PGDATABASE', 'postgres')}]: ").strip() or os.getenv("PGDATABASE", "postgres")
    user = input(f"Пользователь [{os.getenv('PGUSER', 'postgres')}]: ").strip() or os.getenv("PGUSER", "postgres")
    pwd = os.getenv("PGPASSWORD") or getpass.getpass("Пароль: ")
    conn = psycopg2.connect(host=host, port=port, dbname=db, user=user, password=pwd)
    conn.autocommit = True
    return conn


@contextmanager
def tx(conn):
    """Транзакция: commit при успехе, rollback при ошибке."""
    conn.autocommit = False
    cur = conn.cursor()
    try:
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.autocommit = True


def query(conn, sql, args=None):
    with conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall() if cur.description else []


def run_script(conn, sql):
    with conn.cursor() as cur:
        cur.execute(sql)       # без параметров: символ % в тексте не интерпретируется


def table_exists(conn):
    return query(conn, "SELECT to_regclass('public.retailers') IS NOT NULL")[0][0]


def functions_exist(conn):
    return query(conn, "SELECT to_regproc('change_retailer_parent') IS NOT NULL")[0][0]


def ensure_ready(conn):
    if not table_exists(conn) or not functions_exist(conn):
        print("  ! Таблица retailers или функции проверки не найдены в этой базе. Сначала выполните пункт 1 (создание таблицы и функций).")
        return False
    return True


# ---------------------------------------------------------------------
#                            ввод/вывод
# ---------------------------------------------------------------------

def ask_int(prompt, default, lo, hi):
    while True:
        s = input(f"{prompt} [{default}]: ").strip()
        if not s:
            return default
        if re.fullmatch(r"\d+", s) and lo <= int(s) <= hi:
            return int(s)
        print(f"  Некорректный ввод: нужно целое число от {lo} до {hi}.")


def confirm(text):
    return input(f"{text} (y/n): ").strip().lower() in ("y", "yes", "д", "да")


def fmt_seconds(t):
    return f"{t:.3f} c" if t < 60 else f"{t / 60:.1f} мин"


def sample_ids(conn, n, total=None):
    """n случайных id для замеров. На больших таблицах - быстрая страничная выборка TABLESAMPLE SYSTEM
    (без сортировки всей таблицы), на малых - ORDER BY random()."""
    if total is None:
        total = query(conn, "SELECT count(*) FROM retailers")[0][0]
    n = min(n, total)
    if total <= 50_000 or n * 1.5 >= total:
        return [r[0] for r in query(conn, "SELECT id FROM retailers ORDER BY random() LIMIT %s", (n,))]
    pct = min(100.0, n * 1.3 * 100.0 / total)
    ids = [r[0] for r in query(conn, "SELECT id FROM retailers TABLESAMPLE SYSTEM (%s)", (pct,))]
    if len(ids) < n:   # выборка вышла меньше нужного - запасной вариант
        return [r[0] for r in query(conn, "SELECT id FROM retailers ORDER BY random() LIMIT %s", (n,))]
    return random.sample(ids, n)   # без смещения к началу таблицы


def print_check(rid, row):
    has_cycle, status, ln, depth, path, names, err_code, err_msg = row
    print(f"\nРетейлер id = {rid if rid is not None else 'NULL'}")
    if err_code:
        print(f"  ОШИБКА [{err_code}]: {err_msg}")
    elif has_cycle:
        print("  ЦИКЛ ОБНАРУЖЕН")
        print(f"  Путь (родитель -> сын -> внук -> родитель): {path}")
        print(f"  Названия: {names}")
        print(f"  Узлов в цикле: {ln}; шагов до входа в цикл (хвост): {depth}")
    else:
        print(f"  Цикла нет (уровней над ретейлером до корня: {depth})")


# ---------------------------------------------------------------------
#                            пункты меню
# ---------------------------------------------------------------------

def m_create_schema(conn, ask=True):
    if ask and table_exists(conn) and not confirm("Таблица retailers будет пересоздана, данные пропадут. Продолжить?"):
        return
    run_script(conn, SQL_CREATE_TABLES)
    run_script(conn, SQL_FUNCTIONS)
    print("  Готово: таблицы retailers и retailer_check_log, функции проверки созданы.")


def m_small_data(conn, ask=True):
    if not ensure_ready(conn):
        return
    if ask and not confirm("Таблица retailers будет очищена и заполнена малым тестовым набором. Продолжить?"):
        return
    run_script(conn, SQL_SMALL_DATA)
    n = query(conn, "SELECT count(*) FROM retailers")[0][0]
    print(f"  Загружено ретейлеров: {n} (id 1..75, 8 групп сценариев).")


SIZE_PRESETS = [
    ("Средняя   -     200 000 строк", 200_000),
    ("Большая   -   1 000 000 строк (по умолчанию)", 1_000_000),
    ("Очень большая - 3 000 000 строк", 3_000_000),
    ("Максимальная  - 10 000 000 строк (нужно несколько ГБ диска и время)", 10_000_000),
    ("Экстремальная - 20 000 000 строк (десятки минут, ~3 ГБ + индексы)", 20_000_000),
]
MAX_ROWS = 20_000_000


def generate_big(conn, n, k, chain, chains=1):
    """Заполняет retailers иерархией из n записей + k циклов (+ самоссылки) + `chains` глубоких цепочек по chain уровней.
    Возвращает словарь с итогами (время, число строк, число заложенных циклов)."""
    global LAST_EXPECTED_CYCLES
    t0 = time.perf_counter()
    roots = max(1, n // 1000)
    cyc_rows, closes, expected, last_id = build_cycle_rows(n, k)
    # глубокие цепочки не перекрываются: между ними оставлен зазор в один узел
    cc = max(1, min(chains, (n // 2) // (chain + 1))) if chain > 1 else 0
    with tx(conn) as cur:
        cur.execute("SET LOCAL retailers.skip_cycle_check = 'on'")   # циклы создаются намеренно
        cur.execute("SET LOCAL synchronous_commit = off")            # быстрее при массовой загрузке
        cur.execute("TRUNCATE retailers CASCADE")
        # основная иерархия: родитель - случайный ретейлер с меньшим id
        cur.execute(
            """INSERT INTO retailers (id, name, parent_id)
               SELECT g, CASE WHEN g <= %s THEN 'Универмаг-сеть ' || g ELSE 'Магазин ' || g END,
                      CASE WHEN g <= %s THEN NULL ELSE 1 + floor(random() * (g - 1))::bigint END
               FROM generate_series(1, %s) AS g""",
            (roots, roots, n))
        for j in range(cc):   # глубокие цепочки в конце диапазона id: id-1 -> id
            hi = n - j * (chain + 1)
            lo = hi - chain + 1
            cur.execute("UPDATE retailers SET parent_id = id - 1 WHERE id > %s AND id <= %s", (lo, hi))
        if cyc_rows:
            execute_values(cur, "INSERT INTO retailers (id, name, parent_id) VALUES %s",
                           cyc_rows, page_size=5000)
        if closes:
            execute_values(cur,
                           "UPDATE retailers r SET parent_id = v.p FROM (VALUES %s) AS v(id, p) WHERE r.id = v.id",
                           closes, page_size=5000)
    run_script(conn, "ANALYZE retailers")
    LAST_EXPECTED_CYCLES = expected
    total = query(conn, "SELECT count(*) FROM retailers")[0][0]
    return {"seconds": time.perf_counter() - t0, "rows": total, "expected": expected,
            "roots": roots, "chain": chain, "chains": cc}


def ask_size():
    """Выбор размера БД: пресет или своё число."""
    print("  Размер базы данных:")
    for i, (title, _) in enumerate(SIZE_PRESETS, start=1):
        print(f"    {i}. {title}")
    custom = len(SIZE_PRESETS) + 1
    print(f"    {custom}. Своё число (до {MAX_ROWS:,})".replace(",", " "))
    while True:
        s = input("  Выберите размер [2]: ").strip() or "2"
        if s.isdigit() and 1 <= int(s) <= len(SIZE_PRESETS):
            return SIZE_PRESETS[int(s) - 1][1]
        if s == str(custom):
            return ask_int("  Сколько ретейлеров в основной иерархии", 1_000_000, 10, MAX_ROWS)
        print(f"  Введите число от 1 до {custom}.")


def m_generate_big(conn):
    if not ensure_ready(conn):
        return
    n = ask_size()
    k = ask_int("Сколько циклов добавить (плюс самоссылки)", max(20, n // 20000), 0, 100000)
    chain = ask_int("Длина глубокой цепочки (уровней)", 500, 0, n // 4)
    chains = ask_int("Сколько глубоких цепочек", max(1, min(20, n // 200_000)), 1, 1000) if chain > 1 else 0
    gb = n * 140 / 1e9
    if not confirm(f"Таблица будет очищена и заполнена (~{n:,} строк, примерно {gb:.1f} ГБ с индексами). Продолжить?"
                   .replace(",", " ")):
        return
    print("  Генерация... (на больших размерах это может занять несколько минут)")
    r = generate_big(conn, n, k, chain, chains)
    print(f"  Готово за {fmt_seconds(r['seconds'])}: строк в таблице = {r['rows']}.")
    print(f"  Заложено циклов (включая самоссылки): {r['expected']}; глубоких цепочек: {r['chains']} по ~{chain} уровней.")


def m_create_sample_csv(conn=None):
    path = input("Имя файла [retailers_sample.csv]: ").strip() or "retailers_sample.csv"
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["id", "name", "parent_id"])
        w.writerows(SAMPLE_CSV_ROWS)
    print(f"  Создан файл {path}: {len(SAMPLE_CSV_ROWS)} строк (в том числе 5 заведомо плохих).")


def m_export_csv(conn):
    if not ensure_ready(conn):
        return
    path = input("Имя файла [retailers_export.csv]: ").strip() or "retailers_export.csv"
    with open(path, "w", encoding="utf-8", newline="") as f, conn.cursor() as cur:
        cur.copy_expert("COPY (SELECT id, name, parent_id FROM retailers ORDER BY id) "
                        "TO STDOUT WITH (FORMAT csv, DELIMITER ';', HEADER true)", f)
    print(f"  Таблица выгружена в {path}.")


def m_load_csv(conn):
    if not ensure_ready(conn):
        return
    path = input("Путь к CSV-файлу [retailers_sample.csv]: ").strip() or "retailers_sample.csv"
    if not os.path.isfile(path):
        print(f"  ! Файл не найден: {path}")
        return
    t0 = time.perf_counter()
    rows, rejects = read_csv(path)
    print(f"  Прочитано корректных строк: {len(rows)}; отклонено при чтении: {len(rejects)}.")

    buf = io.StringIO()
    csv.writer(buf).writerows(rows)          # None -> пусто -> NULL при COPY
    buf.seek(0)

    with tx(conn) as cur:
        cur.execute("CREATE TEMP TABLE _stg (id BIGINT, name VARCHAR(200), parent_id BIGINT) ON COMMIT DROP")
        cur.copy_expert("COPY _stg (id, name, parent_id) FROM STDIN WITH (FORMAT csv)", buf)
        cur.execute("SET LOCAL retailers.skip_cycle_check = 'on'")   # циклы из файла только находим, не блокируем
        cur.execute("CREATE INDEX ON _stg (id)")
        cur.execute("ANALYZE _stg")

        # id уже есть в таблице
        cur.execute("DELETE FROM _stg s USING retailers r WHERE r.id = s.id RETURNING s.id")
        for (rid,) in cur.fetchall():
            rejects.append((0, rid, "CSV03", f"id = {rid} уже есть в таблице retailers"))

        # родитель не найден ни в файле, ни в таблице (повторяем: потомки отклонённых тоже отклоняются)
        while True:
            cur.execute("""DELETE FROM _stg s
                           WHERE s.parent_id IS NOT NULL
                             AND NOT EXISTS (SELECT 1 FROM _stg p WHERE p.id = s.parent_id)
                             AND NOT EXISTS (SELECT 1 FROM retailers r WHERE r.id = s.parent_id)
                           RETURNING s.id, s.parent_id""")
            bad = cur.fetchall()
            if not bad:
                break
            for rid, par in bad:
                rejects.append((0, rid, "CSV04", f"родитель id = {par} не найден (ни в файле, ни в таблице)"))

        # сначала все строки без родителя, затем связи (допускает циклы и любой порядок строк)
        cur.execute("INSERT INTO retailers (id, name) SELECT id, name FROM _stg")
        loaded = cur.rowcount
        cur.execute("""UPDATE retailers r SET parent_id = s.parent_id
                       FROM _stg s WHERE r.id = s.id AND s.parent_id IS NOT NULL""")

        if rejects:
            execute_values(cur,
                           "INSERT INTO retailer_check_log (retailer_id, event_type, err_code, message) VALUES %s",
                           [(rid, "LOAD_REJECT", code, (f"строка {ln}: " if ln else "") + msg)
                            for ln, rid, code, msg in rejects],
                           page_size=5000)
    run_script(conn, "ANALYZE retailers")
    print(f"  Загружено: {loaded}; отклонено всего: {len(rejects)} (подробности - в журнале retailer_check_log); "
          f"время {fmt_seconds(time.perf_counter() - t0)}.")
    for ln, rid, code, msg in rejects[:10]:
        print(f"    [{code}] " + (f"строка {ln}: " if ln else "") + msg)
    if len(rejects) > 10:
        print(f"    ... и ещё {len(rejects) - 10}")
    print("  Загруженные данные могут содержать циклы - проверьте нужного ретейлера пунктом 5.")


def m_check_one(conn):
    if not ensure_ready(conn):
        return
    s = input("id ретейлера (пусто = NULL): ").strip()
    if s and not re.fullmatch(r"-?\d+", s):
        print("  ! Некорректный ввод: id должен быть целым числом.")
        return
    rid = int(s) if s else None
    row = query(conn, "SELECT * FROM check_retailer_cycle_logged(%s)", (rid,))[0]
    print_check(rid, row)


def m_chain(conn):
    if not ensure_ready(conn):
        return
    s = input("id ретейлера: ").strip()
    if not re.fullmatch(r"-?\d+", s):
        print("  ! Некорректный ввод: id должен быть целым числом.")
        return
    try:
        rows = query(conn, "SELECT * FROM get_retailer_chain(%s)", (int(s),))
    except psycopg2.Error as e:
        print(f"  ОШИБКА [{e.pgcode}]: {str(e).splitlines()[0]}")
        return
    print("\n  уровень | id | название | parent_id")
    for lvl, nid, name, par in rows[:50]:
        print(f"  {lvl:>7} | {nid} | {name} | {par if par is not None else 'NULL'}")
    if len(rows) > 50:
        print(f"  ... всего узлов в цепочке: {len(rows)}")
    last_par = rows[-1][3] if rows else None
    print("  Цепочка дошла до корня." if last_par is None else
          f"  Цепочка остановлена: следующий родитель {last_par} уже пройден - это цикл.")


def m_autotest(conn, ask=True):
    if not ensure_ready(conn):
        return
    if ask and not confirm("Автотест очистит retailers и загрузит малый набор. Продолжить?"):
        return
    run_script(conn, SQL_SMALL_DATA)
    ok_count = 0
    print()
    for label, rid, e_cycle, e_len, e_depth, e_path, e_err in AUTOTEST_CASES:
        has, status, ln, depth, path, names, code, msg = \
            query(conn, "SELECT * FROM check_retailer_cycle_logged(%s)", (rid,))[0]
        if e_err:
            ok = (code == e_err)
        else:
            ok = (code is None and has == e_cycle and ln == e_len and depth == e_depth and path == e_path)
        ok_count += ok
        if code:
            res = f"ошибка {code}: {msg}"
        elif has:
            res = f"цикл {path} (узлов: {ln}, хвост: {depth})"
        else:
            res = f"цикла нет (уровней до корня: {depth})"
        print(f"  [{'PASS' if ok else 'FAIL'}] {label:<34} id={rid if rid is not None else 'NULL':<5} {res}")
    total_cases = len(AUTOTEST_CASES)

    print(f"\n  ИТОГО: пройдено {ok_count} из {total_cases}")


def index_exists(conn):
    return query(conn, "SELECT to_regclass('public.idx_retailers_parent_id') IS NOT NULL")[0][0]


def m_check_all(conn, ask=True, fast=False):
    """Проверка всей таблицы. fast=True - оптимизированная функция find_all_cycles_fast()."""
    if not ensure_ready(conn):
        return
    total = query(conn, "SELECT count(*) FROM retailers")[0][0]
    if fast and total > 300_000 and not index_exists(conn):
        print("  ! Быстрая проверка ходит вниз от корней и без индекса по parent_id работает очень медленно.")
        if ask and confirm("Создать индекс idx_retailers_parent_id сейчас?"):
            run_script(conn, "CREATE INDEX idx_retailers_parent_id ON retailers (parent_id)")
            run_script(conn, "ANALYZE retailers")
            print("  Индекс создан.")
        elif ask and not confirm("Продолжить без индекса?"):
            return
    func = "find_all_cycles_fast" if fast else "find_all_cycles"
    t0 = time.perf_counter()
    rows = query(conn, f"SELECT * FROM {func}()")
    dt = time.perf_counter() - t0
    print(f"\n  Метод: {func}() ({'оптимизированный' if fast else 'классический'})")
    print(f"  Проверено ретейлеров: {total}; найдено циклов: {len(rows)}; время {fmt_seconds(dt)}")
    if LAST_EXPECTED_CYCLES is not None:
        mark = "совпадает" if LAST_EXPECTED_CYCLES == len(rows) else "НЕ СОВПАДАЕТ"
        print(f"  Заложено генератором: {LAST_EXPECTED_CYCLES} - {mark}")
    for no, ln, path, names in rows[:15]:
        print(f"   #{no} (узлов: {ln}): {path}")
    if len(rows) > 15:
        print(f"   ... и ещё {len(rows) - 15}")
    if rows:
        run_script(conn, "INSERT INTO retailer_check_log (event_type, message) "
                         f"VALUES ('CYCLE', 'Проверка всей таблицы: найдено циклов {len(rows)}')")
        with conn.cursor() as cur:   # каждый цикл отдельной записью (не более 1000)
            execute_values(cur, "INSERT INTO retailer_check_log (retailer_id, event_type, message) VALUES %s",
                           [(int(path.split(" -> ")[0]), "CYCLE", f"Цикл из {ln} узл.: {path}")
                            for no, ln, path, names in rows[:1000]], page_size=1000)
        if ask and confirm("Сохранить полный отчёт о циклах в файл cycles_report.txt?"):
            with open("cycles_report.txt", "w", encoding="utf-8") as f:
                f.write(f"Найдено циклов: {len(rows)} (порядок: родитель -> сын -> внук -> родитель)\n")
                for no, ln, path, names in rows:
                    f.write(f"#{no} (узлов: {ln}): {path}\n    {names}\n")
            print("  Отчёт сохранён: cycles_report.txt")


def m_check_all_fast(conn, ask=True):
    m_check_all(conn, ask=ask, fast=True)


def compare_all_cycles(conn):
    """Запускает обе проверки всей таблицы, возвращает времена и признак совпадения результатов."""
    t0 = time.perf_counter()
    a = query(conn, "SELECT * FROM find_all_cycles()")
    t_a = time.perf_counter() - t0
    t0 = time.perf_counter()
    b = query(conn, "SELECT * FROM find_all_cycles_fast()")
    t_b = time.perf_counter() - t0
    return {"t_classic": t_a, "t_fast": t_b, "n_classic": len(a), "n_fast": len(b),
            "same": sorted(r[2] for r in a) == sorted(r[2] for r in b)}


def m_compare_all(conn, ask=True):
    """Сравнение двух проверок всей таблицы: время и совпадение найденных циклов."""
    if not ensure_ready(conn):
        return
    total = query(conn, "SELECT count(*) FROM retailers")[0][0]
    if ask and total > 2_000_000 and not confirm(f"В таблице {total} строк, классическая проверка может идти долго. Продолжить?"):
        return
    c = compare_all_cycles(conn)
    print(f"\n  Таблица: {total} строк; индекс по parent_id: {'есть' if index_exists(conn) else 'нет'}")
    print(f"  find_all_cycles()       : {fmt_seconds(c['t_classic'])}, циклов {c['n_classic']}")
    print(f"  find_all_cycles_fast()  : {fmt_seconds(c['t_fast'])}, циклов {c['n_fast']}")
    if c["t_fast"] > 0:
        print(f"  Ускорение: {c['t_classic'] / c['t_fast']:.1f}x; найденные циклы "
              f"{'ПОЛНОСТЬЮ СОВПАДАЮТ' if c['same'] else 'НЕ СОВПАДАЮТ (ошибка!)'}")


def m_perf(conn):
    if not ensure_ready(conn):
        return
    total = query(conn, "SELECT count(*) FROM retailers")[0][0]
    if total == 0:
        print("  Таблица пуста.")
        return
    n = ask_int("Сколько случайных ретейлеров проверить", 1000, 1, total)
    ids = sample_ids(conn, n, total)          # выборка id в замер не входит
    t0 = time.perf_counter()
    cnt, with_cycle, max_depth = query(conn, """
        SELECT count(*), count(*) FILTER (WHERE c.has_cycle), max(c.depth)
        FROM unnest(%s::bigint[]) AS s(id), LATERAL check_retailer_cycle(s.id) c""", (ids,))[0]
    dt = time.perf_counter() - t0
    print(f"\n  Таблица: {total} строк. Проверок: {cnt}; с циклом: {with_cycle}; "
          f"макс. хвост/глубина: {max_depth}")
    print(f"  Время: {fmt_seconds(dt)} (≈ {dt / cnt * 1000:.3f} мс на проверку)")


def m_stats(conn):
    if not ensure_ready(conn):
        return
    total, roots, mx = query(conn, "SELECT count(*), count(*) FILTER (WHERE parent_id IS NULL), max(id) FROM retailers")[0]
    print(f"\n  Ретейлеров: {total}; корневых (parent_id IS NULL): {roots}; максимальный id: {mx}")
    if total == 0:
        return
    size = query(conn, "SELECT pg_size_pretty(pg_total_relation_size('retailers'))")[0][0]
    idx = query(conn, "SELECT to_regclass('public.idx_retailers_parent_id') IS NOT NULL")[0][0]
    print(f"  Размер таблицы с индексами: {size}; индекс по parent_id: {'есть' if idx else 'нет'}")
    # профиль глубины по выборке (не более 2000 случайных ретейлеров)
    rows = query(conn, """
        SELECT c.has_cycle, c.depth
        FROM unnest(%s::bigint[]) AS s(id), LATERAL check_retailer_cycle(s.id) c""", (sample_ids(conn, 2000, total),))
    ok = sorted(d for h, d in rows if not h)
    if ok:
        print(f"  Профиль глубины (выборка {len(rows)}): медиана {ok[len(ok) // 2]}, "
              f"90-й перцентиль {ok[int(len(ok) * 0.9)]}, максимум {ok[-1]} уровней до корня")
    bad = sum(1 for h, _ in rows if h)
    print(f"  В выборке ретейлеров, чья цепочка ведёт в цикл: {bad}")


def m_log(conn):
    if not ensure_ready(conn):
        return
    print("\n  Сводка журнала:")
    for t, c in query(conn, "SELECT event_type, count(*) FROM retailer_check_log GROUP BY 1 ORDER BY 1"):
        print(f"    {t:<12} {c}")
    n = ask_int("Сколько последних записей показать", 20, 1, 1000)
    for ts, rid, t, code, msg in query(conn, """SELECT logged_at, retailer_id, event_type, err_code, message
                                                FROM retailer_check_log ORDER BY log_id DESC LIMIT %s""", (n,)):
        print(f"  {ts:%Y-%m-%d %H:%M:%S} | id={rid if rid is not None else '-':<8} | {t:<11} | "
              f"{code or '':<5} | {msg}")
    if confirm("Очистить журнал?"):
        run_script(conn, "TRUNCATE retailer_check_log")
        print("  Журнал очищен.")


def raw_update_parent(conn, rid, new_par):
    """Прямой UPDATE parent_id (проверка триггера). Возвращает (успех, код, сообщение).
    Отказ триггера в PostgreSQL откатывает и запись в журнал внутри той же транзакции,
    поэтому запись об отклонении делает клиент отдельной командой."""
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE retailers SET parent_id = %s WHERE id = %s", (new_par, rid))
            if cur.rowcount == 0:
                return False, "RT002", f"Ретейлер с id = {rid} не найден"
        return True, None, None
    except psycopg2.Error as e:
        code = e.pgcode
        msg = (e.diag.message_primary or str(e)).strip()
        if code and code.startswith("RT"):
            with conn.cursor() as cur:
                cur.execute("INSERT INTO retailer_check_log (retailer_id, event_type, err_code, message) "
                            "VALUES (%s, 'REJECT', %s, %s)", (rid, code, "Прямой UPDATE отклонён триггером: " + msg))
        return False, code, msg


def trigger_enabled(conn):
    return query(conn, "SELECT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'trg_retailers_no_cycle' "
                       "AND tgrelid = 'retailers'::regclass AND NOT tgisinternal)")[0][0]


def ask_opt_id(prompt):
    """Целое число или пусто (NULL). Возвращает (ok, значение)."""
    s = input(prompt).strip()
    if s == "":
        return True, None
    if re.fullmatch(r"-?\d+", s) and abs(int(s)) < 2 ** 63:
        return True, int(s)
    print("  ! Некорректный ввод: нужно целое число или пустая строка (NULL).")
    return False, None


def m_change_parent(conn):
    if not ensure_ready(conn):
        return
    ok1, rid = ask_opt_id("id ретейлера, которому меняем родителя: ")
    ok2, par = ask_opt_id("id нового родителя (пусто = сделать корневым): ")
    if not (ok1 and ok2):
        return
    changed, status, path, names, code, msg = query(conn, "SELECT * FROM change_retailer_parent(%s, %s)", (rid, par))[0]
    print(f"\n  {status}")
    if code:
        print(f"  [{code}] {msg}")
    if path:
        print(f"  Путь цикла (родитель -> сын -> внук -> родитель): {path}\n  Названия: {names}")
    print("  Изменение СОХРАНЕНО." if changed else "  Изменение НЕ сохранено, запись добавлена в журнал.")


def m_raw_update(conn):
    if not ensure_ready(conn):
        return
    on = trigger_enabled(conn)
    print(f"  Триггер защиты от циклов: {'ВКЛЮЧЁН' if on else 'ВЫКЛЮЧЕН (пункт ' + pn('m_toggle_trigger') + ')'}")
    if not on and not confirm("Без триггера цикл будет записан в таблицу. Продолжить?"):
        return
    ok1, rid = ask_opt_id("id ретейлера: ")
    ok2, par = ask_opt_id("новый parent_id (пусто = NULL): ")
    if not (ok1 and ok2 and rid is not None):
        return
    ok, code, msg = raw_update_parent(conn, rid, par)
    print("  UPDATE выполнен." if ok else f"  UPDATE отклонён [{code}]: {msg}")
    if ok and not on:
        print("  Проверьте результат пунктом 5 или 7.")


def m_toggle_trigger(conn):
    if not ensure_ready(conn):
        return
    if trigger_enabled(conn):
        run_script(conn, SQL_TRIGGER_OFF)
        print("  Триггер ВЫКЛЮЧЕН.")
    else:
        run_script(conn, SQL_TRIGGER_ON)
        print("  Триггер ВКЛЮЧЁН: UPDATE parent_id, создающий цикл, будет отклонён (RT004).")


def explain_compare(conn, sid, report):
    """Рекурсивный запрос потомков: EXPLAIN ANALYZE без индекса и с индексом. Возвращает (t_без, t_с)."""
    q = ("WITH RECURSIVE sub AS (SELECT id FROM retailers WHERE id = %s "
         "UNION SELECT r.id FROM retailers r JOIN sub s ON r.parent_id = s.id) SELECT count(*) FROM sub")

    def run(title):
        t0 = time.perf_counter()
        plan = query(conn, "EXPLAIN (ANALYZE, COSTS OFF) " + q, (sid,))
        dt = time.perf_counter() - t0
        print(f"\n  --- {title}: {fmt_seconds(dt)} ---")
        report.append(f"--- {title}: {fmt_seconds(dt)} ---")
        for (line,) in plan:
            report.append(line)
        report.append("")
        for (line,) in plan[:30]:
            print("   " + line)
        return dt

    run_script(conn, "DROP INDEX IF EXISTS idx_retailers_parent_id")
    run_script(conn, "ANALYZE retailers")
    t1 = run("БЕЗ индекса по parent_id")
    run_script(conn, "CREATE INDEX idx_retailers_parent_id ON retailers (parent_id)")
    run_script(conn, "ANALYZE retailers")
    t2 = run("С индексом idx_retailers_parent_id")
    return t1, t2


def plan_reach(conn, report, title):
    """EXPLAIN ANALYZE первого шага быстрой проверки (обход вниз от корней). Возвращает время."""
    q = ("EXPLAIN (ANALYZE, COSTS OFF) WITH RECURSIVE tree AS (SELECT id FROM retailers WHERE parent_id IS NULL "
         "UNION ALL SELECT c.id FROM retailers c JOIN tree t ON c.parent_id = t.id) SELECT count(*) FROM tree")
    t0 = time.perf_counter()
    plan = query(conn, q)
    dt = time.perf_counter() - t0
    print(f"\n  --- {title}: {fmt_seconds(dt)} ---")
    report.append(f"--- {title}: {fmt_seconds(dt)} ---")
    report.extend(line for (line,) in plan)
    report.append("")
    for (line,) in plan[:30]:
        print("   " + line)
    return dt


def m_explain(conn):
    """Индекс по parent_id и разбор плана (EXPLAIN ANALYZE): до и после."""
    if not ensure_ready(conn):
        return
    total = query(conn, "SELECT count(*) FROM retailers")[0][0]
    if total == 0:
        print("  Таблица пуста.")
        return
    sid = ask_int("id корня поддерева для запроса потомков", 1, 1, 2 ** 62)
    print(f"  Таблица: {total} строк. На больших таблицах без индекса запрос может идти десятки секунд.")
    report = [f"ОТЧЁТ О ПРОИЗВОДИТЕЛЬНОСТИ ({time.strftime('%Y-%m-%d %H:%M:%S')})",
              f"Таблица retailers: {total} строк. Запрос: все потомки ретейлера id = {sid} (рекурсивный CTE).", ""]
    t1, t2 = explain_compare(conn, sid, report)
    if t2 > 0:
        print(f"\n  Ускорение запроса потомков: {t1 / t2:.1f}x")
        report.append(f"Ускорение запроса потомков: {t1 / t2:.1f}x")
    if total > 2_000_000 and not confirm("Сравнение проверок всей таблицы на такой таблице может идти долго. Выполнить?"):
        c = None
    else:
        c = compare_all_cycles(conn)
    if c:
        report += ["", f"Проверка всей таблицы, find_all_cycles (классическая, вверх по PK): {fmt_seconds(c['t_classic'])}, циклов: {c['n_classic']}",
                   f"Проверка всей таблицы, find_all_cycles_fast (вниз от корней по индексу): {fmt_seconds(c['t_fast'])}, циклов: {c['n_fast']}",
                   f"Результаты {'совпадают' if c['same'] else 'НЕ СОВПАДАЮТ'}"]
        if c["t_fast"] > 0:
            report.append(f"Ускорение проверки всей таблицы: {c['t_classic'] / c['t_fast']:.1f}x")
            print(f"\n  Проверка всей таблицы: классическая {fmt_seconds(c['t_classic'])}, быстрая {fmt_seconds(c['t_fast'])}, "
                  f"ускорение {c['t_classic'] / c['t_fast']:.1f}x; результаты {'совпадают' if c['same'] else 'НЕ СОВПАДАЮТ'}")
    report.append("")
    plan_reach(conn, report, "План первого шага быстрой проверки (обход вниз от корней), С индексом")
    with open("perf_report.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(report) + "\n")
    print("  Отчёт сохранён: perf_report.txt (планы запросов и время до/после индекса).")
    print("  Индекс оставлен. Классическая проверка идёт ВВЕРХ по первичному ключу и от индекса по parent_id "
          "не зависит. Индекс ускоряет обход ВНИЗ: выбор потомков, рекурсивные запросы и find_all_cycles_fast().")


def m_benchmark(conn):
    """Полный прогон на большой БД: генерация -> классическая проверка (до оптимизации) ->
    одиночные проверки -> индекс и EXPLAIN -> быстрая проверка (после оптимизации) -> отчёт benchmark_report.txt."""
    if not ensure_ready(conn):
        return
    n = ask_size()
    k = max(20, n // 20000)
    chains = max(1, min(20, n // 200_000))
    chain = min(500, n // 4)
    if not confirm(f"Будет заполнено ~{n:,} строк (таблица очищается), затем пройдут все замеры. Продолжить?".replace(",", " ")):
        return
    rep = [f"ИТОГОВЫЙ ОТЧЁТ О ПРОИЗВОДИТЕЛЬНОСТИ ({time.strftime('%Y-%m-%d %H:%M:%S')})", ""]

    print("\n  [1/6] Генерация данных...")
    g = generate_big(conn, n, k, chain, chains)
    print(f"        {g['rows']} строк за {fmt_seconds(g['seconds'])}; заложено циклов: {g['expected']}; "
          f"глубоких цепочек: {g['chains']} по ~{chain}")

    print("  [2/6] ДО оптимизации: классическая проверка всей таблицы (find_all_cycles), без индекса...")
    run_script(conn, "DROP INDEX IF EXISTS idx_retailers_parent_id")
    t0 = time.perf_counter()
    classic = query(conn, "SELECT * FROM find_all_cycles()")
    t_all = time.perf_counter() - t0
    found = len(classic)
    ok = found == g["expected"]
    print(f"        найдено {found} из {g['expected']} - {'СОВПАДАЕТ' if ok else 'НЕ СОВПАДАЕТ'}; {fmt_seconds(t_all)}")

    t_fast_noidx = None
    if n <= 300_000:
        print("  [3/6] Быстрая проверка БЕЗ индекса (только для небольших таблиц, показывает роль индекса)...")
        t0 = time.perf_counter()
        query(conn, "SELECT cycle_no FROM find_all_cycles_fast()")
        t_fast_noidx = time.perf_counter() - t0
        print(f"        {fmt_seconds(t_fast_noidx)}")
    else:
        print("  [3/6] Быстрая проверка без индекса пропущена (на такой таблице она идёт слишком долго).")

    print("  [4/6] Проверка одного ретейлера (1000 случайных)...")
    ids = sample_ids(conn, 1000, g["rows"])
    t0 = time.perf_counter()
    cnt = query(conn, "SELECT count(*) FROM unnest(%s::bigint[]) AS s(id), LATERAL check_retailer_cycle(s.id) c",
                (ids,))[0][0]
    t_one = (time.perf_counter() - t0) / max(cnt, 1) * 1000
    print(f"        {t_one:.3f} мс на проверку")

    print("  [5/6] Индекс по parent_id и EXPLAIN ANALYZE...")
    plan_rep = []
    t1, t2 = explain_compare(conn, 1, plan_rep)

    print("\n  [6/6] ПОСЛЕ оптимизации: быстрая проверка всей таблицы (find_all_cycles_fast), с индексом...")
    t0 = time.perf_counter()
    fast = query(conn, "SELECT * FROM find_all_cycles_fast()")
    t_fast = time.perf_counter() - t0
    same = sorted(r[2] for r in classic) == sorted(r[2] for r in fast)
    print(f"        найдено {len(fast)}; {fmt_seconds(t_fast)}; результат {'совпадает' if same else 'НЕ СОВПАДАЕТ'} с классической проверкой")
    reach_rep = []
    plan_reach(conn, reach_rep, "План первого шага быстрой проверки (вниз от корней), с индексом")

    size = query(conn, "SELECT pg_size_pretty(pg_total_relation_size('retailers'))")[0][0]
    sp_desc = f"{t1 / t2:.1f}" if t2 > 0 else "-"
    sp_all = f"{t_all / t_fast:.1f}" if t_fast > 0 else "-"
    rep += ["Сравнение ДО и ПОСЛЕ оптимизации:", "",
            "| Показатель | До оптимизации | После оптимизации |", "| --- | --- | --- |",
            f"| Проверка всей таблицы | find_all_cycles (вверх от каждого узла), без индекса: {t_all:.2f} с | "
            f"find_all_cycles_fast (вниз от корней по индексу): {t_fast:.2f} с |",
            f"| Ускорение проверки всей таблицы | 1x | {sp_all}x |",
            f"| Найдено циклов | {found} | {len(fast)} (результаты {'совпадают' if same else 'НЕ СОВПАДАЮТ'}) |",
            f"| Потомки ретейлера id = 1 (рекурсивный CTE) | без индекса: {t1:.3f} с | с индексом: {t2:.3f} с |",
            f"| Ускорение запроса потомков | 1x | {sp_desc}x |", ""]
    if t_fast_noidx is not None:
        rep += [f"Быстрая проверка без индекса по parent_id: {t_fast_noidx:.2f} с, с индексом: {t_fast:.2f} с.", ""]
    rep += ["Общие показатели:", "", "| Показатель | Значение |", "| --- | --- |",
            f"| Размер таблицы, строк | {g['rows']} |",
            f"| Размер таблицы с индексами | {size} |",
            f"| Генерация данных, с | {g['seconds']:.1f} |",
            f"| Заложено циклов генератором | {g['expected']} ({'совпадает' if ok else 'НЕ СОВПАДАЕТ'}) |",
            f"| Глубоких цепочек x уровней | {g['chains']} x ~{chain} |",
            f"| Проверка одного ретейлера, мс | {t_one:.3f} |", "",
            "Примечание: быстрая проверка запускалась позже классической, часть страниц таблицы уже была в кэше.", "",
            "ПЛАНЫ ЗАПРОСА (рекурсивный CTE, потомки ретейлера id = 1):", ""] + plan_rep + \
           ["ПЛАН ПЕРВОГО ШАГА find_all_cycles_fast():", ""] + reach_rep
    with open("benchmark_report.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(rep) + "\n")
    print("\n  Итоговый отчёт сохранён: benchmark_report.txt (таблица до/после + планы запросов).")


def m_demo_all(conn):
    """Комплексная проверка: пересоздать схему, малый набор, автотест, проверка всей таблицы."""
    if not confirm("Будет пересоздана схема и загружен малый набор. Продолжить?"):
        return
    m_create_schema(conn, ask=False)
    m_small_data(conn, ask=False)
    m_autotest(conn, ask=False)
    m_check_all(conn, ask=False)
    m_check_all_fast(conn, ask=False)
    m_compare_all(conn, ask=False)


def m_export_sql(conn=None):
    path = input("Имя файла [retailers_all.sql]: ").strip() or "retailers_all.sql"
    with open(path, "w", encoding="utf-8") as f:
        f.write("-- Весь SQL проекта одним файлом (PostgreSQL). Порядок: таблицы, функции, малый набор, триггер.\n\n")
        for title, text in (("ТАБЛИЦЫ", SQL_CREATE_TABLES), ("ФУНКЦИИ", SQL_FUNCTIONS),
                            ("МАЛЫЙ ТЕСТОВЫЙ НАБОР", SQL_SMALL_DATA),
                            ("ВКЛЮЧЕНИЕ ТРИГГЕРА (по желанию)", SQL_TRIGGER_ON)):
            f.write(f"-- ===== {title} =====\n{text.strip()}\n\n")
    print(f"  SQL выгружен в {path}.")


MENU = [
    ("ПОДГОТОВКА", [
        ("1",  "Создать таблицу и функции (старые данные удаляются)",    m_create_schema),
        ("2",  "Загрузить малый тестовый набор (24 ретейлера)",          m_small_data),
        ("3",  "Сгенерировать большую БД (до 20 млн ретейлеров)",        m_generate_big),
        ("4",  "Загрузить ретейлеров из CSV-файла",                      m_load_csv),
    ]),
    ("ПРОВЕРКА ЦИКЛОВ", [
        ("5",  "Проверить одного ретейлера на цикл (по id)",             m_check_one),
        ("6",  "Показать цепочку родителей ретейлера",                   m_chain),
        ("7",  "Замерить скорость проверки одного ретейлера",            m_perf),
    ]),
    ("АВТОТЕСТ", [
        ("8",  "Запустить автотест (PASS / FAIL)",                       m_autotest),
    ]),
    ("СЕРВИС", [
        ("9",  "Создать пример CSV-файла (с ошибочными строками)",       m_create_sample_csv),
        ("10", "Выгрузить таблицу в CSV-файл",                           m_export_csv),
        ("11", "Показать статистику таблицы",                            m_stats),
        ("12", "Сохранить весь SQL в один файл",                         m_export_sql),
    ]),
]

# номера пунктов по имени функции - чтобы подсказки в сообщениях всегда совпадали с меню
PN = {f.__name__: k for _, items in MENU for k, _, f in items}


def pn(func_name):
    return PN.get(func_name, "?")


PAUSE = os.getenv("RETAILERS_NO_PAUSE") != "1"   # пауза после действия (отключается для автозапуска)


def print_menu():
    print("\n" + "=" * 66)
    print("  ПРОВЕРКА ИЕРАРХИИ РЕТЕЙЛЕРОВ НА АЦИКЛИЧНОСТЬ")
    print("=" * 66)
    for title, items in MENU:
        print(f"  --- {title} ---")
        for k, text, _ in items:
            print(f"   {k:>2}. {text}")
    print("    0. Выход")
    print(f"  (Первый запуск: пункты {pn('m_create_schema')} -> {pn('m_small_data')} -> {pn('m_autotest')}. "
          f"Большая БД: пункт {pn('m_generate_big')}.)")


def main():
    if psycopg2 is None:
        print("Не установлен psycopg2. Выполните: pip install psycopg2-binary")
        sys.exit(1)
    conn = None
    for attempt in range(3):
        try:
            conn = connect()
            break
        except UnicodeDecodeError:
            # На русской Windows сервер присылает текст ошибки в cp1251, а psycopg2 читает его как UTF-8.
            print("\nНе удалось подключиться к PostgreSQL. Сервер вернул сообщение об ошибке в кодировке Windows-1251,")
            print("которое программа не может прочитать. Обычно это значит одно из трёх:")
            print("  - неверный пароль пользователя;")
            print("  - базы данных с таким именем нет (проверьте её имя в pgAdmin);")
            print("  - неверный порт или имя пользователя.")
            print("Проверьте эти данные и попробуйте ещё раз.\n")
        except EOFError:
            sys.exit(1)
        except Exception as e:
            print(f"\nНе удалось подключиться к PostgreSQL (проверьте хост, порт, имя базы, пользователя и пароль): {e}\n")
    if conn is None:
        sys.exit(1)

    actions = {k: f for _, items in MENU for k, _, f in items}
    show = True
    while True:
        if show:
            print_menu()
        try:
            choice = input("Введите номер пункта меню: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if choice == "0":
            break
        fn = actions.get(choice)
        if fn is None:
            print("  Некорректный ввод: пункта с таким номером нет в меню.")
            show = True
            continue
        try:
            fn(conn)
        except psycopg2.Error as e:
            print(f"  ОШИБКА БД [{e.pgcode}]: {str(e).strip().splitlines()[0]}")
        except KeyboardInterrupt:
            print("\n  Прервано.")
        except EOFError:
            break
        except Exception as e:  # noqa
            print(f"  ОШИБКА: {e}")
        if PAUSE:
            try:
                input("\n  [Enter - вернуться в меню] ")
            except (EOFError, KeyboardInterrupt):
                break
        show = True
    conn.close()
    print("До свидания.")


if __name__ == "__main__":
    main()
