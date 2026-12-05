"""Книги Excel из учётных систем: несколько листов, служебные строки, «Итого», числа текстом."""
import os
import tempfile
import unittest

import duckdb
import pandas as pd

from app.services.ingest import clean_table, detect_shared_key_relationships, find_header_row, read_excel_tables


def _write_book(path):
    title = [["ТОО «Ромашка»", None, None, None], ["Отчёт: Продажи", None, None, None],
             ["Период: 01.07.2026 - 31.07.2026", None, None, None], [None, None, None, None]]
    sales = title + [["Дата", "Артикул", "Количество", "Сумма, KZT"],
                     ["01.07.2026", "A-1", 1, "1 000,00"], ["02.07.2026", "A-2", 2, "2 500,50"],
                     ["03.07.2026", "A-1", 1, "—"], ["Итого", None, 4, "3 500,50"]]
    goods = title + [["Артикул", "Наименование", "Категория", "БИН"],
                     ["A-1", "Куртка", "Одежда", "090340098765"], ["A-2", "Туфли", "Обувь", "180440012345"]]
    info = [["ВЫГРУЗКА ИЗ 1С", None], [None, None], ["Организация", "ТОО «Ромашка»"], ["Период", "июль 2026"]]
    with pd.ExcelWriter(path) as w:
        pd.DataFrame(info).to_excel(w, sheet_name="Справка", header=False, index=False)
        pd.DataFrame(sales).to_excel(w, sheet_name="Продажи", header=False, index=False)
        pd.DataFrame(goods).to_excel(w, sheet_name="Номенклатура", header=False, index=False)


class WorkbookReadTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".xlsx")
        os.close(fd)
        _write_book(self.path)

    def tearDown(self):
        os.remove(self.path)

    def test_all_table_sheets_with_detected_header(self):
        tables = read_excel_tables(self.path)
        self.assertEqual(sorted(tables), ["Номенклатура", "Продажи"])  # «Справка» — не таблица
        self.assertEqual(list(tables["Продажи"].columns), ["Дата", "Артикул", "Количество", "Сумма, KZT"])

    def test_totals_dropped_and_text_numbers_parsed(self):
        sales = read_excel_tables(self.path)["Продажи"]
        self.assertEqual(len(sales), 3)  # строка «Итого» удвоила бы суммы
        self.assertAlmostEqual(sales["Сумма, KZT"].sum(), 3500.5)
        self.assertTrue(pd.isna(sales["Сумма, KZT"].iloc[2]))  # «—» — пусто

    def test_identifiers_keep_leading_zeros(self):
        goods = read_excel_tables(self.path)["Номенклатура"]
        self.assertEqual(goods["БИН"].iloc[0], "090340098765")

    def test_relationship_by_shared_key(self):
        rels = detect_shared_key_relationships(read_excel_tables(self.path))
        self.assertEqual(rels, [{"from_table": "Продажи", "from_col": "артикул", "to_table": "Номенклатура", "to_col": "артикул"}])

    def test_ingest_as_group(self):
        from app.services.ingest import ingest_file
        conn = duckdb.connect()
        conn.execute("CREATE TABLE datasets (id VARCHAR, name VARCHAR, rows INTEGER, columns TEXT, table_name VARCHAR, "
                     "source_group VARCHAR, source_file VARCHAR, relationships TEXT, uploaded_at TIMESTAMP DEFAULT now())")
        res = ingest_file(self.path, conn)
        self.assertEqual(res["warnings"], ["Импортировано таблиц: 2"])
        groups = conn.execute("SELECT COUNT(DISTINCT source_group), COUNT(*) FROM datasets").fetchone()
        self.assertEqual(groups, (1, 2))
        t = conn.execute("SELECT table_name FROM datasets WHERE name = 'Продажи'").fetchone()[0]
        typ = conn.execute(f"SELECT data_type FROM information_schema.columns WHERE table_name = '{t}' AND column_name = 'дата'").fetchone()[0]
        self.assertIn("TIMESTAMP", typ)


class CleanTableTest(unittest.TestCase):
    def test_header_detection_skips_title_rows(self):
        raw = pd.DataFrame([["Отчёт", None, None], [None, None, None], ["Дата", "Товар", "Сумма"], ["2026-01-01", "А", 5]])
        self.assertEqual(find_header_row(raw), 2)

    def test_csv_like_table_cleanup(self):
        df = pd.DataFrame({"Товар": ["А", "Б", "Всего"], "Сумма": ["1 200", "300,5", "1 500,5"]})
        out = clean_table(df)
        self.assertEqual(list(out["Товар"]), ["А", "Б"])
        self.assertEqual(list(out["Сумма"]), [1200.0, 300.5])


class DataQualityTest(unittest.TestCase):
    def test_finds_typical_problems(self):
        from app.services import insights
        conn = duckdb.connect()
        conn.execute("""CREATE TABLE t_in AS SELECT * FROM (VALUES
            ('ПТ-1', 'ТОО Альфа', 'A-1', 10, 100), ('ПТ-2', 'ТОО Альфа', 'A-1', 10, 100),
            ('ПТ-3', 'ТОО "Бета"', 'A-2', 5, 50), ('ПТ-4', 'ТОО Бета', 'A-3', -1, 60)) v(номер_документа, контрагент, артикул, количество, сумма)""")
        # Отрицательное значение — редкость: 1 из 25 строк
        conn.execute("INSERT INTO t_in SELECT 'ПТ-' || (i + 10), 'ТОО Гамма', 'A-' || i, i, i * 10 FROM range(1, 22) r(i)")
        rows, _ = insights.data_quality(conn, [{"name": "Поступления", "table_name": "t_in"}])
        checks = {r["check"] for r in rows}
        self.assertIn("одинаковые записи под разными номерами (возможно, документ проведён дважды)", checks)
        self.assertIn("одно значение в разных написаниях в колонке «контрагент»", checks)
        self.assertIn("отрицательные значения в колонке «количество»", checks)


class GrowthAnswerTest(unittest.TestCase):
    def test_all_periods_listed_with_extremes(self):
        from app.services.pipeline import growth_answer
        rows = [{"period": "январь 2026", "revenue": 100.0e6, "revenue_change_pct": None, "compared_to": None},
                {"period": "февраль 2026", "revenue": 80.0e6, "revenue_change_pct": -20.0, "compared_to": "январь 2026"},
                {"period": "март 2026", "revenue": 120.0e6, "revenue_change_pct": 50.0, "compared_to": "февраль 2026"}]
        text = growth_answer(rows)
        self.assertIn("февраль 2026: 80,00 млн (−20,0 %", text)
        self.assertIn("Сильнее всего выручка выросла: март 2026 (+50,0 %)", text)
        self.assertIn("Сильнее всего снизилась: февраль 2026 (−20,0 %)", text)


if __name__ == "__main__":
    unittest.main()


class ColumnRepairTest(unittest.TestCase):
    def test_distorted_column_replaced(self):
        from app.domain.ai.sql_utils import fix_unknown_column
        cols = ["артикул", "бренд", "дата_текст", "сумма_возврата_kzt"]
        self.assertEqual(fix_unknown_column("SELECT brand FROM t GROUP BY brand",
                                            'Referenced column "brand" not found in FROM clause!', cols),
                         "SELECT бренд FROM t GROUP BY бренд")
        self.assertEqual(fix_unknown_column("SELECT r.дата FROM t r", 'Table "r" does not have a column named "дата"', cols),
                         "SELECT r.дата_текст FROM t r")
        self.assertIsNone(fix_unknown_column("SELECT zzz FROM t", 'Referenced column "zzz" not found', cols))

    def test_clean_names_without_extra_underscores(self):
        from app.services.ingest import clean_column_names
        self.assertEqual(clean_column_names(["Наценка, %", "Дата (текст)", "Сумма со скидкой, KZT"]),
                         ["наценка_pct", "дата_текст", "сумма_со_скидкой_kzt"])


class RankingNegativeTest(unittest.TestCase):
    def test_returns_ranked_by_absolute_value(self):
        from app.services.pipeline import ranking_note
        note = ranking_note([{"канал": "ТП-08", "сумма": -5.8e6}, {"канал": "ОНЛ", "сумма": -35.6e6},
                             {"канал": "ТП-01", "сумма": -9.2e6}], "сумма")
        self.assertIn("1-е место — ОНЛ", note)
        self.assertIn("по модулю", note)


class ShortDataChangeTest(unittest.TestCase):
    def test_one_month_compares_weeks(self):
        from app.services import insights
        conn = duckdb.connect()
        conn.execute("CREATE TABLE datasets (id VARCHAR, name VARCHAR, rows INTEGER, columns TEXT, table_name VARCHAR)")
        conn.execute("INSERT INTO datasets VALUES ('d1', 't', 0, '[]', 'dataset_ab')")
        conn.execute("""CREATE TABLE dataset_ab AS SELECT TIMESTAMP '2026-07-01' + INTERVAL (i) DAY AS дата,
                        CASE WHEN i % 2 = 0 THEN 'Точка А' ELSE 'Точка Б' END AS торговая_точка, 100.0 + i AS сумма
                        FROM range(0, 31) r(i)""")
        ctx = insights.build_ctx(conn, "d1", None)
        rows, note = insights.change_by_dimension(conn, ctx, "warehouse")
        self.assertEqual(len(rows), 2)
        self.assertIn("неделя 20.07–26.07.2026", note)


def _retail_group():
    """Выгрузка 1С из четырёх листов: продажи (город — только в названии точки, менеджера и статуса нет),
    возвраты, номенклатура и остатки. Возвращает (соединение, группа листов)."""
    from app.services import analytics, insights
    from app.services.ingest import ingest_file
    fd, path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    sales = [["Дата", "Торговая точка", "Артикул", "Наименование", "Категория", "Количество", "Сумма со скидкой, KZT",
              "Себестоимость, KZT", "Номер чека"]]
    sales += [[f"{d:02d}.07.2026", p, a, n, k, 1, 1000.0 + d, 600.0 if k == "Обувь" else 400.0, f"Ч-{d}-{i}"]
              for d in range(1, 21) for i, (p, a, n, k) in enumerate([
                  ("Бутик Алматы, ТРЦ Достык", "A-1", "Туфли", "Обувь"), ("Бутик Алматы, ТРЦ Достык", "A-2", "Сумка", "Сумки"),
                  ("Флагман Астана, ТРЦ Есиль", "A-1", "Туфли", "Обувь"), ("Флагман Астана, ТРЦ Есиль", "A-2", "Сумка", "Сумки")])]
    returns = [["Дата (текст)", "Номер документа", "Канал", "Артикул", "Количество", "Сумма возврата, KZT",
                "Причина", "Решение"]]
    returns += [[f"{d:02d}.07.2026", f"В-{d}", "ТП-01", "A-1", 1, -1000.0, "Брак", "Обмен"] for d in range(1, 6)]
    returns += [[f"{d:02d}.07.2026", f"В-{d}", "ТП-01", "A-2", 1, -1000.0, "Передумал", "Возврат денег"] for d in range(6, 9)]
    goods = [["Артикул", "Наименование", "Категория", "Бренд"], ["A-1", "Туфли", "Обувь", "Bally"],
             ["A-2", "Сумка", "Сумки", "Furla"]]
    stock = [["Артикул", "Склад", "Количество", "Себестоимость остатка, KZT", "Розничная стоимость, KZT", "Дней хранения"],
             ["A-1", "Основной", 5, 3000.0, 5000.0, 40], ["A-2", "Основной", 3, 1800.0, 3300.0, 95],
             ["A-1", "Транзитный", 2, 1200.0, 2000.0, 10], ["A-2", "Транзитный", 1, 600.0, 1100.0, 120]]
    with pd.ExcelWriter(path) as w:
        for name, rows in (("Продажи", sales), ("Возвраты", returns), ("Номенклатура", goods), ("Остатки", stock)):
            pd.DataFrame(rows).to_excel(w, sheet_name=name, header=False, index=False)
    conn = duckdb.connect()
    conn.execute("CREATE TABLE datasets (id VARCHAR, name VARCHAR, rows INTEGER, columns TEXT, table_name VARCHAR, "
                 "source_group VARCHAR, source_file VARCHAR, relationships TEXT, uploaded_at TIMESTAMP DEFAULT now())")
    conn.execute("CREATE TABLE assistant_instructions (category VARCHAR, content VARCHAR)")
    conn.execute("CREATE TABLE system_settings (setting_key VARCHAR, setting_value VARCHAR, updated_at TIMESTAMP)")
    insights._VALUES_CACHE.clear()
    ingest_file(path, conn)
    os.remove(path)
    any_id = conn.execute("SELECT id FROM datasets LIMIT 1").fetchone()[0]
    return conn, analytics.get_group_datasets(conn, any_id)


#: Тот самый вопрос: менеджера и статуса заказа в выгрузке нет, возвраты названы как исключение
HARD_Q = ("Сравни маржинальность по категориям в Алматы и Астане за 2026 год, только завершённые заказы, "
          "без учёта возвратов, и покажи, какой менеджер дал наибольшую прибыль в каждой категории.")


class SheetSelectionTest(unittest.TestCase):
    """Какие листы выгрузки 1С уходят в SQL вопроса."""

    @classmethod
    def setUpClass(cls):
        cls.conn, cls.group = _retail_group()

    def pick(self, question):
        from app.services.pipeline import _select_tables
        ctx, _, _, tables = _select_tables(self.conn, self.group, question)
        return "Продажи" if ctx else sorted(t["name"] for t in tables)

    def test_excluded_returns_keep_sales_table(self):
        # «без учёта возвратов» совпадало с названием листа «Возвраты»: продажи выпадали из SQL,
        # модель искала город и менеджера в возвратах и номенклатуре
        self.assertEqual(self.pick(HARD_Q), "Продажи")
        self.assertEqual(self.pick("Выручка по точкам, не учитывая возвраты"), "Продажи")
        self.assertEqual(self.pick("Средний чек по категориям, кроме возвратов"), "Продажи")

    def test_returns_questions_still_use_returns_sheet(self):
        self.assertEqual(self.pick("Сколько возвратов по причинам?"), ["Возвраты", "Номенклатура"])
        self.assertIn("Возвраты", self.pick("Какой процент возвратов от продаж?"))

    def test_sales_metric_keeps_sales_sheet_next_to_other(self):
        # Маржу и прибыль по листу возвратов не посчитать: лист добавляется к продажам, а не вместо них
        for q in ("Маржа по категориям за вычетом возвратов", "Какая прибыль с учётом возвратов по причинам?"):
            picked = self.pick(q)
            self.assertIn("Продажи", picked, q)
            self.assertIn("Возвраты", picked, q)

    def test_other_sheet_with_own_metric_stays_alone(self):
        # У остатков своя себестоимость и розничная стоимость: продажи вопросу про них не нужны
        self.assertNotIn("Продажи", self.pick("Маржинальность остатков по дням хранения"))

    def test_related_tables_do_not_chain_back(self):
        # Продажи → Номенклатура → Остатки: лист остатков попадал в вопрос о марже продаж
        from app.services.pipeline import with_related
        sales = [g for g in self.group if g["name"] == "Продажи"]
        self.assertEqual([t["name"] for t in with_related(self.group, sales)], ["Продажи", "Номенклатура"])
        stock = [g for g in self.group if g["name"] == "Остатки"]
        self.assertEqual([t["name"] for t in with_related(self.group, stock)], ["Остатки", "Номенклатура"])
        # Бренд — в номенклатуре: к паре «продажи + справочник» третий лист не нужен
        self.assertEqual(self.pick("Выручка по брендам"), ["Номенклатура", "Продажи"])

    def test_dictionary_joined_only_when_it_adds_something(self):
        from app.services.pipeline import _select_tables, _useful_related, with_related

        def tables(q):
            ctx, cid, _, _ = _select_tables(self.conn, self.group, q)
            return [t["name"] for t in _useful_related(self.conn, ctx, q, with_related(
                self.group, [g for g in self.group if g["id"] == cid]))]
        # Категория есть в самих продажах — одна таблица: с определениями показателей и проверкой значений
        self.assertEqual(tables("Маржинальность по категориям в Алматы"), ["Продажи"])
        # Производителя в продажах нет, бренд — в номенклатуре
        self.assertEqual(tables("Выручка по производителям"), ["Продажи", "Номенклатура"])
        # Неузнанное название может быть значением справочника
        self.assertEqual(tables("Какая выручка у Zara?"), ["Продажи", "Номенклатура"])

    def test_dictionary_kept_when_sales_have_only_sku(self):
        # В продажах только артикул: «сколько продано курток» без справочника с названиями не посчитать
        from app.services import analytics, insights
        from app.services.ingest import ingest_file
        from app.services.pipeline import _select_tables, _useful_related, with_related
        fd, path = tempfile.mkstemp(suffix=".xlsx")
        os.close(fd)
        _write_book(path)
        conn = duckdb.connect()
        conn.execute("CREATE TABLE datasets (id VARCHAR, name VARCHAR, rows INTEGER, columns TEXT, table_name VARCHAR, "
                     "source_group VARCHAR, source_file VARCHAR, relationships TEXT, uploaded_at TIMESTAMP DEFAULT now())")
        insights._VALUES_CACHE.clear()
        ingest_file(path, conn)
        os.remove(path)
        group = analytics.get_group_datasets(conn, conn.execute("SELECT id FROM datasets LIMIT 1").fetchone()[0])
        ctx, cid, _, _ = _select_tables(conn, group, "Общая выручка")
        related = with_related(group, [g for g in group if g["id"] == cid])
        self.assertEqual([t["name"] for t in _useful_related(conn, ctx, "Сколько продано за июль?", related)],
                         ["Продажи", "Номенклатура"])


class _ScriptedLLM:
    """Модель по сценарию: первый SQL и ответы на просьбы исправить; запоминает, что ей прислали."""

    def __init__(self, sql, fixes=()):
        self.sql, self.fixes = sql, list(fixes)
        self.question, self.system, self.complaints = "", "", []

    async def generate_sql(self, question, system_prompt, *a, **k):
        self.question, self.system = question, system_prompt
        return self.sql

    async def fix_sql(self, question, failed_sql, error, system_prompt, is_multi_table=False):
        self.complaints.append(error)
        return self.fixes.pop(0) if self.fixes else None


class AbsentDataTest(unittest.TestCase):
    """Вопрос просит то, чего в выгрузке нет: ответ по остальной части и прямые слова о том, чего нет."""

    @classmethod
    def setUpClass(cls):
        cls.conn, cls.group = _retail_group()
        cls.sales = next(g["table_name"] for g in cls.group if g["name"] == "Продажи")
        cls.margin_sql = (f"SELECT категория, ROUND(SUM(сумма_со_скидкой_kzt - себестоимость_kzt) * 100.0 / "
                          f"SUM(сумма_со_скидкой_kzt), 2) AS маржа FROM {cls.sales} "
                          f"WHERE торговая_точка LIKE '%Алматы%' OR торговая_точка LIKE '%Астана%' GROUP BY категория")

    def ask(self, question, llm):
        import asyncio
        from app.services import pipeline
        return asyncio.run(pipeline.prepare(question, question, self.conn, self.group[0]["id"], ollama_client=llm))

    def test_absent_concepts_are_named(self):
        from app.domain.ai.router import absent_concepts
        roles = {"date": "дата", "warehouse": "торговая_точка", "category": "категория", "revenue": "сумма"}
        values = {"торговая_точка": ["Бутик Алматы, ТРЦ Достык", "Онлайн-канал (сайт)"]}
        # Возвраты исключены из расчёта — их отсутствие не препятствие; города — значения торговой точки
        self.assertEqual(absent_concepts(HARD_Q, roles, values), ["менеджер", "статус заказа"])
        self.assertEqual(absent_concepts(HARD_Q, {**roles, "manager": "продавец", "status": "статус"}, values), [])
        self.assertEqual(absent_concepts("Выручка онлайн-канала по категориям", roles, values), [])
        self.assertEqual(absent_concepts("Выручка по оплаченным заказам", roles, {"состояние": ["Оплаченный", "Новый"]}), [])
        # Колонка без роли, названная своими словами, не отменяет проверку остальных разрезов
        self.assertEqual(absent_concepts("Прибыль по типу оплаты и менеджерам", roles, {"тип_оплаты": ["Карта", "Наличные"]}),
                         ["менеджер"])

    def test_answerable_part(self):
        from app.services.pipeline import answerable_part
        both = ["менеджер", "статус заказа"]
        self.assertEqual(answerable_part(HARD_Q, both),
                         "Сравни маржинальность по категориям в Алматы и Астане за 2026 год, без учёта возвратов")
        self.assertEqual(answerable_part("Выручка по категориям, брендам и менеджерам", both), "Выручка по категориям и брендам")
        self.assertEqual(answerable_part("Сколько завершённых заказов в Алматы?", both), "Сколько заказов в Алматы")
        # Без менеджера от вопроса ничего не остаётся — делить нечего
        self.assertIsNone(answerable_part("Какой менеджер продал больше всего в Алматы?", both))
        self.assertIsNone(answerable_part("Прибыль по менеджерам", both))
        self.assertIsNone(answerable_part("Выручка по категориям", both))

    def test_answers_available_part_and_says_what_is_absent(self):
        from app.services import pipeline
        llm = _ScriptedLLM(self.margin_sql)
        prep = self.ask(HARD_Q, llm)
        self.assertIsNone(prep.error)
        self.assertEqual(prep.extra["absent"], ["менеджер", "статус заказа"])
        # Модель пишет SQL по той части вопроса, на которую есть данные, и по одной таблице продаж
        self.assertNotIn("менеджер", llm.question)
        self.assertNotIn("заверш", llm.question)
        self.assertIn("маржинальность по категориям", llm.question)
        self.assertNotIn("причина", llm.system)
        self.assertNotIn("бренд", llm.system)
        self.assertEqual({r["категория"] for r in prep.data}, {"Обувь", "Сумки"})
        lead = "В данных нет колонки для: «менеджер», «статус заказа»"
        self.assertTrue(pipeline.finalize_answer("Маржинальность обуви выше.", prep, self.conn).startswith(lead))
        self.assertIn("«менеджер»", prep.note)
        self.assertNotIn("менеджер", prep.summary_question)

    def test_inseparable_question_gets_rule_and_lead(self):
        from app.services import pipeline
        # Без менеджера от вопроса ничего не остаётся: модели — правило, пользователю — прямые слова
        llm = _ScriptedLLM(self.margin_sql)
        prep = self.ask("Какой менеджер дал наибольшую прибыль в каждой категории?", llm)
        self.assertIn("НЕТ колонок для: «менеджер»", llm.system)
        self.assertTrue(pipeline.finalize_answer("Обувь.", prep, self.conn).startswith("В данных нет колонки для: «менеджер»"))

    def test_substituted_column_is_removed(self):
        # «торговая_точка AS менеджер» выполняется без ошибки и выглядит как ответ
        q = "Какой менеджер дал наибольшую прибыль в каждой категории?"
        fake = self.margin_sql.replace("SELECT категория,", "SELECT категория, торговая_точка AS менеджер,") \
            .replace("GROUP BY категория", "GROUP BY категория, торговая_точка")
        llm = _ScriptedLLM(fake, [self.margin_sql])
        prep = self.ask(q, llm)
        self.assertIn("«менеджер»", llm.complaints[0])
        self.assertNotIn("менеджер", prep.data[0])
        # Исправить не вышло — рассказчику сказано, что колонка подменена
        prep = self.ask(q, _ScriptedLLM(fake))
        self.assertIn("подмена", prep.note)

    def test_unknown_column_error_lists_real_columns(self):
        bad = f"SELECT город, SUM(сумма_со_скидкой_kzt) AS выручка FROM {self.sales} GROUP BY город"
        llm = _ScriptedLLM(bad, [bad.replace("город", "менеджер")])
        prep = self.ask("Выручка в Алматы и Астане по месяцам и неделям сразу", llm)
        # Модели — настоящие колонки и запрет подменять; пользователю — какого поля не нашлось
        self.assertIn("Колонки «город» в данных нет", llm.complaints[0])
        self.assertIn("торговая_точка", llm.complaints[0])
        self.assertIsNotNone(prep.error)
        self.assertIn("«менеджер»", prep.answer)
        self.assertIn("торговая_точка", prep.answer)

    def test_clarify_from_repair_is_shown(self):
        bad = f"SELECT город FROM {self.sales}"
        llm = _ScriptedLLM(bad, ["CLARIFY: В данных нет колонки для «город». Есть: торговая_точка."])
        prep = self.ask("Выручка в Алматы и Астане по месяцам и неделям сразу", llm)
        self.assertIsNone(prep.error)
        self.assertEqual(prep.answer, "В данных нет колонки для «город». Есть: торговая_точка.")

    def test_single_number_answer_says_status_is_absent(self):
        from app.services import pipeline
        sql = f"SELECT SUM(сумма_со_скидкой_kzt) AS выручка FROM {self.sales}"
        prep = self.ask("Какая выручка, только завершённые заказы?", _ScriptedLLM(sql))
        self.assertTrue(pipeline.ready_answer(prep).startswith("В данных нет колонки для: «статус заказа»"))
        # Готовый расчёт без пропусков — без приписки
        prep = self.ask("Выручка по категориям", _ScriptedLLM("SELECT 1"))
        self.assertEqual(prep.extra.get("plan"), "breakdown")
        self.assertNotIn("В данных нет", pipeline.ready_answer(prep) or "")

    def test_compared_cities_are_not_pooled(self):
        # Запрос, который написала qwen2.5:7b: города — в LIKE, разрез только по категории. Сравнения в строках нет
        q = "Сравни маржинальность по категориям в Алматы и Астане за 2026 год, без учёта возвратов"
        split = self.margin_sql.replace("SELECT категория,", "SELECT категория, CASE WHEN торговая_точка LIKE '%Алматы%' "
                                        "THEN 'Алматы' ELSE 'Астана' END AS город,") \
            .replace("GROUP BY категория", "GROUP BY 1, 2")
        llm = _ScriptedLLM(self.margin_sql, [split])
        prep = self.ask(q, llm)
        self.assertIn("WHEN торговая_точка IN ('Бутик Алматы, ТРЦ Достык') THEN 'Алматы'", llm.complaints[0])
        self.assertEqual({r["город"] for r in prep.data}, {"Алматы", "Астана"})
        # Разделить не вышло — рассказчику сказано, что сравнения в строках нет
        prep = self.ask(q, _ScriptedLLM(self.margin_sql))
        self.assertIn("не разделил", prep.note)

    def test_city_inside_store_name_checked_across_sheets(self):
        # Два листа: значения из вопроса раньше проверялись только для одной таблицы продаж
        sql = "SELECT (SELECT SUM(t1.сумма_со_скидкой_kzt) FROM Продажи t1) AS выручка, " \
              "(SELECT COUNT(*) FROM Возвраты t2) AS возвратов"
        llm = _ScriptedLLM(sql)
        prep = self.ask("Какая выручка и сколько возвратов в Алматы?", llm)
        self.assertIn("Бутик Алматы, ТРЦ Достык", llm.complaints[0])
        self.assertIn("не учёл значения", prep.note)

    def test_sheet_name_is_not_a_filter_value(self):
        # «возвратов» — название листа, а не значение «Возврат денег» колонки «решение»: проверка значений
        # из вопроса заставляла модель отфильтровать одно решение вместо разбивки по причинам
        ret = next(g["table_name"] for g in self.group if g["name"] == "Возвраты")
        llm = _ScriptedLLM(f"SELECT причина, COUNT(*) AS возвратов FROM {ret} GROUP BY причина")
        prep = self.ask("Сколько возвратов по причинам?", llm)
        self.assertEqual(llm.complaints, [])
        self.assertEqual(len(prep.data), 2)
