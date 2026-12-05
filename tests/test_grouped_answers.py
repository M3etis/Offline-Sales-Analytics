"""Ответы по SQL модели на составные вопросы: «сравни … в Алматы и Астане … лидер в каждой категории».

Рецензия ответа (декабрь 2026) нашла три общие причины ошибок:
1. Рассказчик не знал, какие условия SQL уже применил, и, увидев «данные охватывают год», писал
   «за первое полугодие данных нет».
2. Строки с двумя подписями («категория × менеджер») оставались без рейтинга, а колонка сортировки
   бралась из последнего пункта ORDER BY: лидера в группе модель выбирала сама — по марже вместо прибыли.
3. SQL фильтровал два города, но сливал их в одну сумму: сравнения в данных не было.
"""
import asyncio
import logging
import unittest
import warnings
from datetime import date

import duckdb

from app.domain.ai import sql_shape
from app.services import insights, pipeline

logging.disable(logging.CRITICAL)
warnings.simplefilter("ignore")

QUESTION = ("Сравни маржинальность по категориям в Алматы и Астане за первое полугодие 2026 года, только завершённые "
            "заказы, без учёта возвратов, и покажи, какой менеджер дал наибольшую прибыль в каждой категории.")

#: SQL, который модель написала на QUESTION: города отфильтрованы, но не разделены
MERGED_SQL = """WITH filtered_data AS (
    SELECT *
    FROM {t}
    WHERE "date" >= TIMESTAMP '2026-01-01' AND "date" < TIMESTAMP '2026-07-01'
      AND region IN ('Алматы', 'Астана')
      AND status = 'completed'
      AND returns = 0
)
SELECT category, manager,
    ROUND(SUM(profit) * 100.0 / NULLIF(SUM(revenue), 0), 1) AS margin_pct,
    ROUND(SUM(profit), 2) AS profit
FROM filtered_data
GROUP BY category, manager
ORDER BY category, profit DESC
LIMIT 500"""

#: Второй живой вариант на тот же вопрос: город в разрезе, но строки «категория × менеджер × город»
#: отсортированы по городу и марже — лидер по прибыли в категории из них не читается
WIDE_SQL = """WITH filtered_data AS (
    SELECT * FROM {t}
    WHERE status = 'completed' AND date >= TIMESTAMP '2026-01-01' AND date < TIMESTAMP '2026-07-01'
      AND region IN ('Алматы', 'Астана') AND returns = 0
)
SELECT category, manager, region,
    ROUND(SUM(profit) * 100.0 / NULLIF(SUM(revenue), 0), 1) AS margin_pct,
    ROUND(SUM(profit), 2) AS profit, ROUND(SUM(revenue), 2) AS revenue
FROM filtered_data
GROUP BY category, manager, region
ORDER BY region, margin_pct DESC, profit DESC
LIMIT 500"""

#: Третий живой вариант: период через EXTRACT, а города модель потеряла совсем
NO_CITY_SQL = """WITH filtered_data AS (
    SELECT * FROM {t}
    WHERE EXTRACT(YEAR FROM "date") = 2026 AND EXTRACT(MONTH FROM "date") < 7
      AND status = 'completed' AND returns = 0
)
SELECT category, manager, ROUND(SUM(profit) * 100.0 / NULLIF(SUM(revenue), 0), 1) AS margin_pct, SUM(profit) AS profit
FROM filtered_data GROUP BY category, manager ORDER BY category, profit DESC LIMIT 500"""

SPLIT_SQL = MERGED_SQL.replace("SELECT category, manager,", "SELECT category, region, manager,") \
    .replace("GROUP BY category, manager", "GROUP BY category, region, manager") \
    .replace("ORDER BY category, profit DESC", "ORDER BY category, region, profit DESC")


class AppliedFiltersTest(unittest.TestCase):
    def test_period_and_values_through_cte(self):
        f = sql_shape.applied_filters(MERGED_SQL.format(t="sales"))
        self.assertEqual(f.period, (date(2026, 1, 1), date(2026, 6, 30)))
        conds = {c.column: (c.op, c.values) for c in f.conditions}
        self.assertEqual(conds["region"], ("IN", ["Алматы", "Астана"]))
        self.assertEqual(conds["status"], ("=", ["completed"]))
        self.assertEqual(conds["returns"], ("=", [0]))
        self.assertTrue(f.complete)

    def test_quoted_cyrillic_and_expression_date(self):
        f = sql_shape.applied_filters(
            'SELECT "город", SUM("выручка") FROM "Продажи" WHERE CAST("дата" AS DATE) BETWEEN \'2026-03-01\' AND '
            '\'2026-03-31\' AND "город" = \'Шымкент\' GROUP BY 1')
        self.assertEqual(f.period, (date(2026, 3, 1), date(2026, 3, 31)))
        self.assertEqual([(c.column, c.values) for c in f.conditions], [("город", ["Шымкент"])])

    def test_year_function_is_a_period(self):
        f = sql_shape.applied_filters("SELECT SUM(revenue) FROM t WHERE YEAR(date) = 2026")
        self.assertEqual(f.period, (date(2026, 1, 1), date(2026, 12, 31)))

    def test_month_and_quarter_parts_make_one_period(self):
        cases = {
            'EXTRACT(YEAR FROM "date") = 2026 AND EXTRACT(MONTH FROM "date") < 7': (date(2026, 1, 1), date(2026, 6, 30)),
            "year(date) = 2026 AND month(date) BETWEEN 4 AND 6": (date(2026, 4, 1), date(2026, 6, 30)),
            "date_part('quarter', date) = 1 AND year(date) = 2026": (date(2026, 1, 1), date(2026, 3, 31)),
            "year(date) = 2026 AND month(date) IN (11, 12)": (date(2026, 11, 1), date(2026, 12, 31)),
            "year(date) = 2026 AND month(date) <= 2": (date(2026, 1, 1), date(2026, 2, 28)),
            "year(date) >= 2025": (date(2025, 1, 1), None),
        }
        for where, period in cases.items():
            with self.subTest(where=where):
                f = sql_shape.applied_filters(f"SELECT SUM(revenue) FROM t WHERE {where}")
                self.assertEqual(f.period, period)
                self.assertTrue(f.complete)
        # Месяц без года — несколько периодов; месяцы не подряд — тоже не один период
        for where in ("EXTRACT(MONTH FROM date) < 7", "year(date) = 2026 AND month(date) IN (1, 3)"):
            with self.subTest(where=where):
                self.assertFalse(sql_shape.applied_filters(f"SELECT 1 FROM t WHERE {where}").complete)

    def test_unrecognized_condition_marks_incomplete(self):
        f = sql_shape.applied_filters("SELECT SUM(revenue) FROM t WHERE region = 'Алматы' AND revenue > (SELECT AVG(revenue) FROM t)")
        self.assertEqual([c.column for c in f.conditions], ["region"])
        self.assertFalse(f.complete)

    def test_or_and_join_and_two_periods_say_nothing(self):
        self.assertIsNone(sql_shape.applied_filters("SELECT SUM(revenue) FROM t WHERE region = 'A' OR region = 'B'"))
        self.assertIsNone(sql_shape.applied_filters(
            "SELECT a.x FROM a JOIN b ON a.id = b.id WHERE a.date >= DATE '2026-01-01'"))
        # Год к году: у веток разные периоды — общего периода нет
        f = sql_shape.applied_filters(
            "WITH cur AS (SELECT SUM(revenue) r FROM t WHERE date >= DATE '2026-01-01'), "
            "prev AS (SELECT SUM(revenue) r FROM t WHERE date < DATE '2026-01-01') SELECT * FROM cur, prev")
        self.assertTrue(f is None or f.period is None)

    def test_no_where_and_garbage(self):
        f = sql_shape.applied_filters("SELECT region, SUM(revenue) FROM t GROUP BY 1")
        self.assertEqual((f.period, f.conditions, f.complete), (None, [], True))
        self.assertIsNone(sql_shape.applied_filters("это не SQL"))


class OrderItemsTest(unittest.TestCase):
    def test_names_and_positions(self):
        self.assertEqual(sql_shape.order_items(MERGED_SQL.format(t="t")), [("category", False), ("profit", True)])
        self.assertEqual(sql_shape.order_items("SELECT region, SUM(revenue) AS revenue FROM t GROUP BY 1 ORDER BY 2 DESC"),
                         [("revenue", True)])
        # Выражение без псевдонима — не угадываем
        self.assertEqual(sql_shape.order_items("SELECT region, SUM(revenue) FROM t GROUP BY 1 ORDER BY SUM(revenue) DESC"),
                         [(None, True)])
        self.assertIsNone(sql_shape.order_items("SELECT region FROM t"))


class MergedValuesTest(unittest.TestCase):
    def test_filtered_values_not_split(self):
        self.assertEqual(sql_shape.merged_values(MERGED_SQL.format(t="t")), [("region", ["Алматы", "Астана"])])

    def test_split_by_group_or_filter_clause(self):
        self.assertEqual(sql_shape.merged_values(SPLIT_SQL.format(t="t")), [])
        self.assertEqual(sql_shape.merged_values(
            "SELECT category, SUM(profit) FILTER (WHERE region = 'Алматы') AS a, SUM(profit) FILTER (WHERE region = 'Астана') AS s "
            "FROM t WHERE region IN ('Алматы', 'Астана') GROUP BY category"), [])
        self.assertEqual(sql_shape.merged_values(
            "WITH x AS (SELECT region, SUM(revenue) AS revenue FROM t WHERE region IN ('A', 'B') GROUP BY region) SELECT * FROM x"), [])

    def test_single_value_is_not_a_comparison(self):
        self.assertEqual(sql_shape.merged_values("SELECT SUM(revenue) FROM t WHERE region IN ('Алматы')"), [])


ROWS = [  # category, manager, margin_pct, profit — как в ответе ассистента: лидер по марже ≠ лидер по прибыли
    {"category": "Мебель", "manager": "Иванов И.", "margin_pct": 37.4, "profit": 363175.43},
    {"category": "Мебель", "manager": "Лебедева Е.", "margin_pct": 50.5, "profit": 357742.66},
    {"category": "Мебель", "manager": "Петров П.", "margin_pct": 44.5, "profit": 273177.11},
    {"category": "Спорттовары", "manager": "Иванов И.", "margin_pct": 45.9, "profit": 125205.23},
    {"category": "Спорттовары", "manager": "Смирнова А.", "margin_pct": 38.0, "profit": 121574.23},
    {"category": "Спорттовары", "manager": "Козлов В.", "margin_pct": 49.2, "profit": 71886.73},
]


class SqlRankingTest(unittest.TestCase):
    def test_several_labels_get_no_ranking_from_sql_order(self):
        # Порядок строк в SQL модели — не вопрос: «ORDER BY category, profit» не значит «лидер по прибыли»
        self.assertEqual(pipeline.sql_ranking_note(ROWS, MERGED_SQL.format(t="t"), QUESTION), "")

    def test_single_label_uses_first_numeric_sort_key(self):
        rows = [{"region": "A", "revenue": 10.0, "orders": 5}, {"region": "B", "revenue": 30.0, "orders": 1}]
        note = pipeline.sql_ranking_note(rows, "SELECT region, SUM(r) AS revenue, COUNT(*) AS orders FROM t GROUP BY 1 "
                                               "ORDER BY region, revenue DESC", "")
        self.assertIn("1-е место — B", note)
        # Позиционный ORDER BY 3 — рейтинг по заказам
        note = pipeline.sql_ranking_note(rows, "SELECT region, SUM(r) AS revenue, COUNT(*) AS orders FROM t GROUP BY 1 ORDER BY 3 DESC", "")
        self.assertIn("1-е место — A", note)

    def test_grain_note_for_two_labels(self):
        self.assertIn("«категория × менеджер»", pipeline.grain_note(ROWS))
        self.assertEqual(pipeline.grain_note([{"region": "A", "revenue": 1.0}]), "")


def _conn():
    conn = duckdb.connect()
    conn.execute("CREATE TABLE assistant_instructions (category VARCHAR, content VARCHAR)")
    conn.execute("CREATE TABLE system_settings (setting_key VARCHAR, setting_value VARCHAR, updated_at TIMESTAMP)")
    insights._VALUES_CACHE.clear()
    conn.execute("""CREATE TABLE sales AS SELECT * FROM (VALUES
        (TIMESTAMP '2025-12-05', 'o1', 'Алматы', 'Мебель', 'Иванов И.', 1000.0, 400.0, 'completed', 0),
        (TIMESTAMP '2026-02-10', 'o2', 'Алматы', 'Мебель', 'Иванов И.', 1000.0, 300.0, 'completed', 0),
        (TIMESTAMP '2026-03-10', 'o3', 'Астана', 'Мебель', 'Лебедева Е.', 400.0, 200.0, 'completed', 0),
        (TIMESTAMP '2026-04-10', 'o4', 'Астана', 'Одежда', 'Смирнова А.', 500.0, 100.0, 'completed', 0),
        (TIMESTAMP '2026-05-10', 'o5', 'Алматы', 'Одежда', 'Козлов В.', 300.0, 150.0, 'completed', 0),
        (TIMESTAMP '2026-05-11', 'o6', 'Шымкент', 'Одежда', 'Козлов В.', 900.0, 100.0, 'returned', 1),
        (TIMESTAMP '2026-12-05', 'o7', 'Алматы', 'Мебель', 'Петров П.', 700.0, 100.0, 'completed', 0)
    ) v(date, order_id, region, category, manager, revenue, profit, status, returns)""")
    return conn


class ScriptedLLM:
    """Отдаёт заданный SQL и записывает, о чём его просили исправить."""

    def __init__(self, sql: str, fixed: str | None = None):
        self.sql, self.fixed, self.fix_errors = sql, fixed, []

    async def generate_sql(self, question, system_prompt, table_name, *a, **k):
        return self.sql.format(t=table_name)

    async def fix_sql(self, question, failed_sql, error, *a, **k):
        self.fix_errors.append(error)
        return self.fixed.format(t="sales") if self.fixed else None


class SqlPathTest(unittest.TestCase):
    def prepare(self, llm, question=QUESTION):
        return asyncio.run(pipeline.prepare(question, question, _conn(), None, ollama_client=llm))

    def test_merged_comparison_asks_model_to_split(self):
        llm = ScriptedLLM(MERGED_SQL, SPLIT_SQL)
        prep = self.prepare(llm)
        self.assertEqual(len(llm.fix_errors), 1)
        self.assertIn("region", llm.fix_errors[0])
        self.assertIn("region", prep.data[0])
        self.assertIn("GROUP BY category, region, manager", prep.sql)

    def test_note_names_applied_conditions_not_bare_table_range(self):
        prep = self.prepare(ScriptedLLM(MERGED_SQL, SPLIT_SQL))
        self.assertIn("01.01.2026–30.06.2026", prep.note)
        self.assertIn("Алматы, Астана", prep.note)
        self.assertIn("completed", prep.note)
        self.assertNotIn("Данные охватывают", prep.note)
        self.assertIn("Вся таблица", prep.note)

    def test_unsplit_comparison_is_named_as_missing(self):
        llm = ScriptedLLM(MERGED_SQL, MERGED_SQL)  # модель не справилась — оставляем строки, но честно
        prep = self.prepare(llm)
        self.assertEqual(len(llm.fix_errors), 1)
        self.assertNotIn("region", prep.data[0])
        self.assertIn("сравнения между ними", prep.note)

    def test_failed_fix_keeps_original_rows(self):
        llm = ScriptedLLM(MERGED_SQL, "SELECT broken FROM nowhere")
        prep = self.prepare(llm)
        self.assertIsNone(prep.error)
        self.assertEqual({"category", "manager", "margin_pct", "profit"}, set(prep.data[0]))

    def assert_views(self, note):
        # Код считает обе части вопроса по условиям SQL модели (период, два города, completed, returns = 0)
        self.assertIn("ОТВЕТ НА ВОПРОС", note)
        self.assertIn("Мебель: Алматы 30,0 %, Астана 50,0 %", note)
        self.assertIn("Одежда: Алматы 50,0 %, Астана 20,0 %", note)
        self.assertIn("в целом: Алматы — 34,6 %, Астана — 33,3 %", note)
        self.assertIn("Мебель: итого 500, лидер Иванов И. — 300", note)  # по прибыли, а не Лебедева по марже
        self.assertIn("Одежда: итого 250, лидер Козлов В. — 150", note)
        self.assertNotIn("не посчитаны", note)

    def test_views_from_question_for_each_sql_shape(self):
        for sql, fixed in ((MERGED_SQL, SPLIT_SQL), (MERGED_SQL, MERGED_SQL), (WIDE_SQL, None)):
            with self.subTest(sql=sql[-60:]):
                self.assert_views(self.prepare(ScriptedLLM(sql, fixed)).note)

    def test_answer_composed_by_code_when_every_part_counted(self):
        # Рассказчик путал лидеров и вывод о городах даже с точными цифрами в пояснении — текст собирает код
        for sql, fixed in ((MERGED_SQL, SPLIT_SQL), (MERGED_SQL, MERGED_SQL), (WIDE_SQL, None)):
            with self.subTest(sql=sql[-60:]):
                prep = self.prepare(ScriptedLLM(sql, fixed))
                answer = pipeline.ready_answer(prep)
                self.assertIsNotNone(answer)
                self.assertIn("Маржинальность по группам «категория»: Алматы и Астана", answer)
                self.assertIn("01.01.2026–30.06.2026", answer)
                self.assertIn("completed", answer)
                self.assertIn("- Мебель: Алматы — 30,0 %, Астана — 50,0 %", answer)
                self.assertIn("- Одежда: Алматы — 50,0 %, Астана — 20,0 %", answer)
                self.assertIn("- В целом: Алматы — 34,6 %, Астана — 33,3 %", answer)
                self.assertIn("В целом выше — Алматы: на 1,3 п.п. По группам", answer)
                self.assertIn("Алматы выше в 1 из 2, Астана выше в 1 из 2", answer)
                self.assertIn("- Мебель: Иванов И. — 300", answer)
                self.assertIn("(всего по группе 500", answer)
                self.assertIn("- Одежда: Козлов В. — 150", answer)
                self.assertNotIn("Лебедева", answer)  # лидер по марже, а не по прибыли
                self.assertNotIn("Найдено", answer)
                # «Подробно» по-прежнему пишет модель — с теми же точными цифрами в пояснении
                self.assertIsNone(pipeline.ready_answer(prep, extended=True))
                self.assert_views(prep.note)

    def test_reworded_questions_answered_the_same(self):
        reworded = (
            "Какая маржа по категориям в Астане против Алматы за январь–июнь 2026 по завершённым заказам без "
            "возвратов? И кто из менеджеров принёс больше всего прибыли в каждой категории?",
            # «Сопоставь» и «лидирует» классификатор и разбор вопроса раньше не узнавали
            "Сопоставь рентабельность категорий между Астаной и Алматы в первом полугодии 2026 года по завершённым "
            "заказам без возвратов. Какой менеджер лидирует по прибыли в каждой категории?",
        )
        for question in reworded:
            with self.subTest(question=question[:40]):
                answer = pipeline.ready_answer(self.prepare(ScriptedLLM(WIDE_SQL), question))
                self.assertIsNotNone(answer)
                self.assertIn("- Мебель: Алматы — 30,0 %, Астана — 50,0 %", answer)
                self.assertIn("- Мебель: Иванов И. — 300", answer)
        # «Кто лидер» не говорит, кто именно (менеджер? клиент?) — лидеров не угадываем, пишет модель
        prep = self.prepare(ScriptedLLM(WIDE_SQL), reworded[1].replace("Какой менеджер лидирует", "Кто лидер"))
        self.assertIsNone(pipeline.ready_answer(prep))
        self.assertIn("не посчитаны", prep.note)
        for q in ("Сопоставь выручку регионов", "Сравните Алматы и Астану", "Чем отличается Алматы от Астаны",
                  "Какая разница в выручке между каналами"):
            self.assertEqual(pipeline.classify_intent(q), "comparison", q)

    def test_cities_missing_from_sql_are_requested(self):
        question = ("Сопоставь рентабельность категорий между Астаной и Алматы в первом полугодии 2026 года по "
                    "завершённым заказам без возвратов. Какой менеджер лидирует по прибыли в каждой категории?")
        llm = ScriptedLLM(NO_CITY_SQL, WIDE_SQL)
        prep = self.prepare(llm, question)
        self.assertEqual(len(llm.fix_errors), 1)
        self.assertIn("region", llm.fix_errors[0])
        self.assertIn("GROUP BY", llm.fix_errors[0])  # сравнение — значит, и разделить
        answer = pipeline.ready_answer(prep)
        self.assertIn("- Мебель: Алматы — 30,0 %, Астана — 50,0 %", answer)
        self.assertIn("- Мебель: Иванов И. — 300", answer)

    def test_cities_still_missing_are_named_and_not_counted(self):
        question = "Сравни маржинальность по категориям в Алматы и Астане за первое полугодие 2026 года"
        prep = self.prepare(ScriptedLLM(NO_CITY_SQL, NO_CITY_SQL), question)
        self.assertIsNone(pipeline.ready_answer(prep))
        self.assertIn("Запрос не учёл значения из вопроса — регион (Алматы, Астана)", prep.note)
        self.assertNotIn("ОТВЕТ НА ВОПРОС", prep.note)  # расчёты по условиям без города были бы не о том
        # Город в запросе есть — пусть хоть строкой: проверка не придирается
        self.assertEqual(sql_shape.ignored_values("SELECT SUM(revenue) FROM t WHERE store LIKE '%Алмат%'",
                                                  {"region": ["Алматы"]}), [])
        self.assertEqual(sql_shape.ignored_values("SELECT region, SUM(revenue) FROM t GROUP BY region",
                                                  {"region": ["Алматы"]}), [])

    def test_open_or_partly_counted_question_left_to_model(self):
        cases = (
            QUESTION.replace(" и покажи", " объясни, почему так, и покажи"),
            # Лидеры посчитаны, а выручку по месяцам код не считал — шаблоном её потерять нельзя
            "Покажи выручку по регионам и какой менеджер дал наибольшую прибыль в каждой категории",
        )
        for question in cases:
            with self.subTest(question=question):
                prep = self.prepare(ScriptedLLM(MERGED_SQL, SPLIT_SQL), question)
                self.assertIsNone(pipeline.ready_answer(prep))
                self.assertIn("ОТВЕТ НА ВОПРОС", prep.note)

    def test_unparsed_tail_is_not_dropped_by_template(self):
        # Шаблон не должен молча терять часть вопроса, которую код не разобрал
        by_region = ("SELECT region, ROUND(SUM(revenue), 2) AS revenue, ROUND(SUM(profit), 2) AS profit FROM {t} "
                     "WHERE region IN ('Алматы', 'Астана') {extra} GROUP BY region")
        cases = (
            ("Сравни маржинальность в Алматы и Астане и назови топ-5 менеджеров по прибыли", ""),
            ("Сравни маржинальность в Алматы и Астане и покажи лучшего менеджера", ""),
            ("Сравни выручку за январь и февраль по Алматы и Астане",
             "AND date >= DATE '2026-01-01' AND date < DATE '2026-03-01'"),
        )
        for question, extra in cases:
            with self.subTest(question=question):
                prep = self.prepare(ScriptedLLM(by_region.replace("{extra}", extra)), question)
                self.assertIsNone(pipeline.ready_answer(prep))

    def test_listed_metrics_each_compared_and_filter_words_ignored(self):
        sql = ("SELECT region, ROUND(SUM(revenue), 2) AS revenue, ROUND(SUM(profit), 2) AS profit FROM {t} "
               "WHERE region IN ('Алматы', 'Астана') AND status = 'completed' GROUP BY region")
        prep = self.prepare(ScriptedLLM(sql), "Сравни выручку и прибыль в Алматы и Астане, только завершённые заказы")
        answer = pipeline.ready_answer(prep)
        self.assertIsNotNone(answer)
        self.assertIn("Выручка: Алматы и Астана (статус: completed)", answer)
        self.assertIn("Прибыль: Алматы и Астана (статус: completed)", answer)
        self.assertNotIn("Число заказов", answer)  # «завершённые заказы» — условие, а не показатель
        self.assertEqual(pipeline.asked_metrics("сравни выручку и число заказов в алматы и астане"),
                         ["revenue", "orders"])
        self.assertEqual(pipeline.asked_metrics("средний чек по каналам продаж по оплаченным заказам"), ["avg_check"])

    def test_group_present_in_one_city_only(self):
        conn = _conn()
        conn.execute("INSERT INTO sales VALUES (TIMESTAMP '2026-03-01', 'o8', 'Алматы', 'Спорт', 'Иванов И.', "
                     "200.0, 100.0, 'completed', 0)")
        prep = asyncio.run(pipeline.prepare(QUESTION, QUESTION, conn, None, ollama_client=ScriptedLLM(WIDE_SQL)))
        answer = pipeline.ready_answer(prep)
        self.assertIn("- Спорт: Алматы — 50,0 %, Астана — нет данных", answer)
        self.assertIn("Алматы выше в 1 из 2, Астана выше в 1 из 2", answer)  # «Спорт» в счёт не идёт
        self.assertIn("Таблица под ответом — строки запроса в разрезе «категория × менеджер × регион»", answer)

    def test_leaders_only_question_answered_by_code(self):
        sql = ("SELECT category, manager, ROUND(SUM(profit), 2) AS profit FROM {t} WHERE status = 'completed' "
               "GROUP BY category, manager ORDER BY category, profit DESC")
        # Без условия вопрос считает готовый расчёт group_top; «по завершённым заказам» отбирает строки SQL
        prep = self.prepare(ScriptedLLM(sql), "Какой менеджер дал наибольшую прибыль в каждой категории по завершённым заказам?")
        answer = pipeline.ready_answer(prep)
        self.assertIsNotNone(answer)
        self.assertIn("Менеджер с наибольшим показателем «прибыль» в каждой группе «категория» (статус: completed)",
                      answer)
        self.assertIn("- Мебель: Иванов И. — 700", answer)  # все завершённые, без периода: 400 + 300

    def test_wide_rows_get_no_city_ranking(self):
        note = self.prepare(ScriptedLLM(WIDE_SQL)).note
        self.assertNotIn("1-е место", note)

    def test_leaders_not_computable_are_named(self):
        sql = ("SELECT category, manager, ROUND(SUM(profit), 2) AS profit FROM {t} WHERE revenue > 350 "
               "GROUP BY category, manager ORDER BY category, profit DESC")
        prep = self.prepare(ScriptedLLM(sql), "Какой менеджер дал наибольшую прибыль в каждой категории по крупным заказам?")
        self.assertNotIn("ОТВЕТ НА ВОПРОС", prep.note)
        self.assertIn("не посчитаны", prep.note)

    def test_sum_of_two_cities_is_not_a_comparison(self):
        sql = "SELECT ROUND(SUM(revenue), 2) AS revenue, COUNT(*) AS orders FROM {t} WHERE region IN ('Алматы', 'Астана')"
        llm = ScriptedLLM(sql)
        self.prepare(llm, "Выручка и число заказов в Алматы и Астане вместе, только завершённые")
        self.assertEqual(llm.fix_errors, [])

    def test_period_partly_outside_data_is_reported(self):
        sql = ("SELECT region, ROUND(SUM(revenue), 2) AS revenue FROM t WHERE date >= DATE '2025-06-01' "
               "AND date < DATE '2026-01-01' GROUP BY region ORDER BY revenue DESC")
        note = pipeline.conditions_note(sql, date(2025, 12, 5), date(2026, 12, 5))
        self.assertIn("01.06.2025–31.12.2025", note)
        self.assertIn("вне данных", note)
        inside = pipeline.conditions_note("SELECT SUM(revenue) FROM t WHERE date >= DATE '2026-01-01' "
                                          "AND date < DATE '2026-02-01'", date(2025, 12, 5), date(2026, 12, 5))
        self.assertIn("01.01.2026–31.01.2026", inside)
        self.assertNotIn("вне данных", inside)

    def test_unknown_shape_keeps_only_table_range(self):
        note = pipeline.conditions_note("SELECT a.x FROM a JOIN b ON a.id = b.id WHERE a.region = 'A'",
                                        date(2025, 12, 5), date(2026, 12, 5))
        self.assertEqual(note, "Вся таблица (без условий запроса) охватывает 05.12.2025–05.12.2026.")


if __name__ == "__main__":
    unittest.main()
