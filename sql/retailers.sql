-- PostgreSQL 16+. Установка не очищает таблицы и не включает триггер.
BEGIN;
CREATE SCHEMA IF NOT EXISTS retailer_project;
SET LOCAL search_path = retailer_project, pg_temp;



CREATE TABLE IF NOT EXISTS retailers (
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

-- 1) Проверка одного ретейлера: обход вверх по родителям с запоминанием пройденных узлов
CREATE OR REPLACE FUNCTION check_retailer_cycle(
    p_id            BIGINT,
    OUT has_cycle     BOOLEAN,
    OUT status        TEXT,
    OUT cycle_length  INT,
    OUT depth         INT,
    OUT cycle_path    TEXT,
    OUT cycle_names   TEXT
) LANGUAGE plpgsql STABLE SET search_path = retailer_project, pg_temp AS $$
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
) LANGUAGE plpgsql STABLE SET search_path = retailer_project, pg_temp AS $$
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
) LANGUAGE plpgsql SET search_path = retailer_project, pg_temp AS $$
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
) LANGUAGE plpgsql SET search_path = retailer_project, pg_temp AS $$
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
    CREATE TEMP TABLE IF NOT EXISTS _cyc_done (id BIGINT PRIMARY KEY) ON COMMIT DROP;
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
) LANGUAGE plpgsql SET search_path = retailer_project, pg_temp AS $$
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
    CREATE TEMP TABLE IF NOT EXISTS _fc_ok   (id BIGINT PRIMARY KEY) ON COMMIT DROP;
    CREATE TEMP TABLE IF NOT EXISTS _fc_done (id BIGINT PRIMARY KEY) ON COMMIT DROP;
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
) LANGUAGE plpgsql STABLE SET search_path = retailer_project, pg_temp AS $$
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
) LANGUAGE plpgsql SET search_path = retailer_project, pg_temp AS $$
DECLARE
    c        RECORD;
    v_state  TEXT;
    v_msg    TEXT;
BEGIN
    BEGIN
        LOCK TABLE retailers IN SHARE ROW EXCLUSIVE MODE;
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



-- Демо-генератор: заменяет содержимое только таблицы проекта.
CREATE OR REPLACE FUNCTION generate_retailers(
    p_rows integer DEFAULT 100000, p_cycles integer DEFAULT 12,
    p_chain integer DEFAULT 100, p_chains integer DEFAULT 1
) RETURNS TABLE (total_rows bigint, expected_cycles integer, root_count bigint,
    first_cycle_id bigint, last_cycle_id bigint, chain_end_id bigint, elapsed_ms numeric)
LANGUAGE plpgsql SET search_path = retailer_project, pg_temp AS $$
DECLARE
    roots integer;
    self_count integer;
    started timestamptz := clock_timestamp();
BEGIN
    IF p_rows IS NULL OR p_rows NOT BETWEEN 1 AND 20000000 OR
       p_cycles IS NULL OR p_cycles NOT BETWEEN 0 AND 10000 OR
       p_chain IS NULL OR p_chain < 1 OR p_chains IS NULL OR p_chains < 0 THEN
        RAISE EXCEPTION 'Некорректные параметры генератора' USING ERRCODE = '22023';
    END IF;
    roots := greatest(1, p_rows / 1000);
    IF p_chains::bigint * p_chain > p_rows - roots THEN
        RAISE EXCEPTION 'Цепочки не помещаются: уменьшите длину или количество' USING ERRCODE = '22023';
    END IF;
    self_count := CASE WHEN p_cycles > 0 THEN greatest(1, p_cycles / 4) ELSE 0 END;
    TRUNCATE retailers;
    WITH cycles AS (
        SELECT c, 2 + c % 5 AS len, c % 4 AS tail,
            p_rows::bigint + 1 + coalesce(sum(2 + c % 5 + c % 4) OVER
                (ORDER BY c ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS first_id
        FROM generate_series(0, p_cycles - 1) AS s(c)
    ), cycle_rows AS (
        SELECT first_id + x AS id,
            CASE WHEN x < len THEN format('Цикл %s / узел %s', c + 1, x + 1)
                 ELSE format('Хвост %s.%s', c + 1, x - len + 1) END AS name,
            CASE WHEN x = 0 THEN first_id + len - 1
                 WHEN x = len THEN first_id + c % len
                 ELSE first_id + x - 1 END AS parent_id
        FROM cycles CROSS JOIN LATERAL generate_series(0, len + tail - 1) AS s(x)
    ), self_rows AS (
        SELECT coalesce((SELECT max(id) FROM cycle_rows), p_rows) + g AS id, g
        FROM generate_series(1, self_count) AS s(g)
    ), chain_rows AS (
        SELECT g, (p_rows - g) % p_chain AS offset_from_end
        FROM generate_series(p_rows::bigint - p_chain::bigint * p_chains + 1, p_rows::bigint) AS s(g)
    )
    INSERT INTO retailers(id, name, parent_id)
    SELECT s.g, CASE WHEN s.g <= roots THEN 'Универмаг-сеть ' ELSE 'Магазин ' END || s.g,
           CASE WHEN s.g <= roots THEN NULL
                WHEN ch.offset_from_end = p_chain - 1 THEN 1
                WHEN ch.g IS NOT NULL THEN s.g - 1
                ELSE 1 + floor(random() * (s.g - 1))::bigint END
    FROM generate_series(1::bigint, p_rows::bigint) AS s(g) LEFT JOIN chain_rows ch ON ch.g = s.g
    UNION ALL SELECT id, name, parent_id FROM cycle_rows
    UNION ALL SELECT id, format('Самоссылка %s', g), id FROM self_rows;
    GET DIAGNOSTICS total_rows = ROW_COUNT;
    expected_cycles := p_cycles + self_count;
    root_count := roots;
    first_cycle_id := CASE WHEN expected_cycles > 0 THEN p_rows::bigint + 1 END;
    last_cycle_id := CASE WHEN expected_cycles > 0 THEN total_rows END;
    chain_end_id := CASE WHEN p_chains > 0 THEN p_rows END;
    elapsed_ms := round(extract(epoch FROM clock_timestamp() - started) * 1000, 2);
    RETURN NEXT;
END;
$$;

-- CSV: для текущей транзакции подготовить временную таблицу, заполнить COPY,
-- затем один раз вызвать import_retailers_csv(). Храним поля как текст для CSV01.
CREATE OR REPLACE PROCEDURE prepare_retailers_csv()
LANGUAGE plpgsql SET search_path = retailer_project, pg_temp AS $$
BEGIN
    CREATE TEMP TABLE retailer_csv_input (
        row_no bigint GENERATED ALWAYS AS IDENTITY,
        id_text text, name_text text, parent_text text
    ) ON COMMIT DROP;
END;
$$;

CREATE OR REPLACE FUNCTION import_retailers_csv()
RETURNS TABLE (row_no bigint, retailer_id bigint, code text, message text)
LANGUAGE plpgsql SET search_path = retailer_project, pg_temp AS $$
DECLARE
    inserted bigint;
BEGIN
    LOCK TABLE retailers IN SHARE ROW EXCLUSIVE MODE;
    CREATE TEMP TABLE retailer_csv_parsed ON COMMIT DROP AS
    WITH normalized AS (
        SELECT s.row_no, regexp_replace(s.id_text, '^\s+|\s+$', '', 'g') AS sid,
            regexp_replace(s.name_text, '^\s+|\s+$', '', 'g') AS nm,
            regexp_replace(s.parent_text, '^\s+|\s+$', '', 'g') AS spar
        FROM pg_temp.retailer_csv_input s
        WHERE concat_ws('', s.id_text, s.name_text, s.parent_text) ~ '\S'
    ), parsed AS (
        SELECT n.row_no, nm,
            CASE WHEN sid ~ '^-?[0-9]+$' AND pg_input_is_valid(sid, 'bigint') THEN sid::bigint END AS id,
            CASE WHEN spar ~ '^-?[0-9]+$' AND pg_input_is_valid(spar, 'bigint') THEN spar::bigint END AS parent_id,
            (spar IS NULL OR upper(spar) IN ('', 'NULL')) AS root
        FROM normalized n
    )
    SELECT p.row_no, id, nm, parent_id,
        CASE WHEN id IS NULL THEN 'Некорректный id (ожидается bigint)'
             WHEN coalesce(char_length(nm), 0) NOT BETWEEN 1 AND 200 THEN 'Название должно содержать 1–200 символов'
             WHEN NOT root AND parent_id IS NULL THEN 'Некорректный parent_id (ожидается bigint или NULL)' END AS invalid
    FROM parsed p;

    CREATE TEMP TABLE retailer_csv_ready ON COMMIT DROP AS
    SELECT p.row_no, p.id, p.nm, p.parent_id,
           row_number() OVER (PARTITION BY p.id ORDER BY p.row_no) AS occurrence
    FROM pg_temp.retailer_csv_parsed p WHERE p.invalid IS NULL;
    CREATE INDEX ON retailer_csv_ready(id);
    CREATE INDEX ON retailer_csv_ready(parent_id);
    ANALYZE retailer_csv_ready;

    CREATE TEMP TABLE retailer_csv_rejects (
        row_no bigint, id bigint, code text, message text
    ) ON COMMIT DROP;
    INSERT INTO retailer_csv_rejects
        SELECT p.row_no, p.id, 'CSV01', p.invalid FROM pg_temp.retailer_csv_parsed p WHERE p.invalid IS NOT NULL;
    INSERT INTO retailer_csv_rejects
        SELECT s.row_no, s.id, 'CSV02', 'Повтор id в файле' FROM pg_temp.retailer_csv_ready s WHERE s.occurrence > 1;
    INSERT INTO retailer_csv_rejects
        SELECT s.row_no, s.id, 'CSV03', 'id уже существует в retailers'
        FROM pg_temp.retailer_csv_ready s JOIN retailers r ON r.id = s.id WHERE s.occurrence = 1;
    DELETE FROM pg_temp.retailer_csv_ready s WHERE s.occurrence > 1 OR EXISTS (SELECT 1 FROM retailers r WHERE r.id = s.id);

    -- Отбраковываем не только строки без родителя, но и всех их потомков.
    WITH RECURSIVE bad AS (
        SELECT s.id FROM pg_temp.retailer_csv_ready s WHERE s.parent_id IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM pg_temp.retailer_csv_ready p WHERE p.id = s.parent_id)
            AND NOT EXISTS (SELECT 1 FROM retailers r WHERE r.id = s.parent_id)
        UNION ALL
        SELECT s.id FROM pg_temp.retailer_csv_ready s JOIN bad b ON b.id = s.parent_id
    ), removed AS (
        DELETE FROM pg_temp.retailer_csv_ready s USING bad b WHERE s.id = b.id
        RETURNING s.row_no, s.id, s.parent_id
    )
    INSERT INTO retailer_csv_rejects
        SELECT d.row_no, d.id, 'CSV04', format('Родитель %s не найден или отклонён', d.parent_id) FROM removed d;

    INSERT INTO retailers (id, name, parent_id)
        SELECT s.id, s.nm, s.parent_id FROM pg_temp.retailer_csv_ready s;
    GET DIAGNOSTICS inserted = ROW_COUNT;
    INSERT INTO retailer_check_log(retailer_id, event_type, err_code, message)
        SELECT d.id, 'LOAD_REJECT', d.code, format('Запись %s: %s', d.row_no, d.message)
        FROM pg_temp.retailer_csv_rejects d;
    RAISE NOTICE 'Загружено: %; отклонено: %', inserted, (SELECT count(*) FROM pg_temp.retailer_csv_rejects);
    RETURN QUERY SELECT d.row_no, d.id, d.code, d.message FROM pg_temp.retailer_csv_rejects d ORDER BY d.row_no;
END;
$$;

-- Триггер устанавливается отдельным скриптом. AFTER видит связи всего оператора,
-- в том числе несколько взаимосвязанных строк в одном INSERT.
CREATE OR REPLACE FUNCTION trg_retailers_no_cycle_fn() RETURNS trigger
LANGUAGE plpgsql SET search_path = retailer_project, pg_temp AS $$
DECLARE c record;
BEGIN
    IF NEW.parent_id IS NULL THEN RETURN NEW; END IF;
    SELECT * INTO c FROM check_retailer_cycle(NEW.id);
    IF c.has_cycle THEN
        RAISE EXCEPTION 'Изменение отклонено: %', c.cycle_path USING ERRCODE = 'RT004';
    END IF;
    RETURN NEW;
END;
$$;

COMMIT;
