"""Вопросы, на которых локальная модель ошибалась в SQL (отчёт local-vs-cloud от 05.12.2026): их считает код."""
import unittest
from datetime import date

import duckdb

from app.domain.ai import router
from app.domain.ai.data_format import kind_of
from app.services import insights, pipeline
from tests.test_insights import plan


class HardQuestionRoutingTest(unittest.TestCase):
    def test_bought_is_not_a_drop(self):
        # «покупали» содержит «упал»: вопрос уходил в расчёт просадок клиентов
        p = plan("Сколько клиентов покупали в Алматы?")
        self.assertEqual((p.kind, p.kwargs.get("count_dims")), ("totals", ["customer"]))
        self.assertEqual(p.kwargs["filters"], {"region": ["Алматы"]})

    def test_customers_in_both_cities_go_to_sql(self):
        # «и в Алматы, и в Астане» — пересечение покупателей; готовых расчётов для него нет
        self.assertIsNone(plan("Сколько клиентов покупали и в Алматы, и в Астане?"))

    def test_returned_revenue_share(self):
        p = plan("Какая доля выручки приходится на возвращённые заказы по категориям?")
        self.assertEqual((p.kind, p.kwargs["dim"], p.kwargs["by_revenue"]), ("returns_overview", "category", True))
        self.assertEqual(p.value_key, "returned_revenue_pct")
        self.assertFalse(plan("Какой процент возвратов?").kwargs.get("by_revenue"))

    def test_pareto_without_the_word(self):
        p = plan("Какие товары дают 80% выручки?")
        self.assertEqual((p.kind, p.kwargs["dim"]), ("abc", "product"))
        self.assertEqual(plan("Какие категории приносят 80 процентов продаж?").kwargs["dim"], "category")

    def test_top_n_in_each_group(self):
        p = plan("Покажи топ-3 товара по выручке в каждом регионе")
        self.assertEqual(p.kind, "group_top")
        self.assertEqual((p.kwargs["group"], p.kwargs["item"], p.kwargs["limit"], p.kwargs["metric"]),
                         ("region", "product", 3, "revenue"))
        p = plan("Какой менеджер дал наибольшую прибыль в каждой категории?")
        self.assertEqual((p.kind, p.kwargs["group"], p.kwargs["item"], p.kwargs["limit"], p.kwargs["metric"]),
                         ("group_top", "category", "manager", 1, "profit"))

    def test_quarterly_dynamics_of_any_metric(self):
        p = plan("Как менялась средняя скидка по кварталам?")
        self.assertEqual((p.kind, p.kwargs["granularity"], p.kwargs["metric"]), ("timeline", "quarter", "avg_discount"))
        p = plan("Динамика выручки по кварталам")
        self.assertEqual((p.kind, p.kwargs["granularity"], p.value_key), ("timeline", "quarter", "revenue"))
        # Ряд любой метрики: раньше считался только ряд выручки, и вопрос уходил в SQL
        for q, metric in [("Динамика среднего чека по месяцам", "avg_check"), ("Маржинальность по месяцам", "margin_pct")]:
            with self.subTest(q=q):
                p = plan(q)
                self.assertEqual((p.kind, p.kwargs["granularity"], p.kwargs["metric"]), ("timeline", "month", metric))
        # Рост прибыли месяц к месяцу считает только выручку — такой вопрос остаётся SQL
        self.assertIsNone(plan("Рост прибыли месяц к месяцу"))

    def test_undefined_order_size_goes_to_sql(self):
        # Порог «крупного заказа» не задан: готовый расчёт молча считал по всем заказам
        for q in ["Какой менеджер дал наибольшую прибыль в каждой категории по крупным заказам?",
                  "Выручка по товарам по крупным заказам", "Топ-5 клиентов по мелким заказам",
                  # Непонятое слово в вопросе «в каждой» тоже отдаёт его SQL, а не теряется
                  "Какой менеджер дал наибольшую прибыль в каждой категории по завершённым заказам?"]:
            with self.subTest(q=q):
                self.assertIsNone(plan(q))
        self.assertEqual(plan("Средний чек по регионам").kind, "breakdown")

    def test_growth_over_last_months_by_dimension(self):
        p = plan("Какой бренд вырос сильнее всего за последние 3 месяца по сравнению с предыдущими тремя?")
        self.assertEqual((p.kind, p.kwargs["dim"], p.kwargs["months"], p.kwargs["ascending"]),
                         ("change_by_dimension", "brand", 3, False))

    def test_least_quantity_in_each_group_is_quantity(self):
        # «с наименьшим количеством» не узнавалось как штуки: топ в каждом регионе молча считался по выручке
        p = plan("Топ-2 товара с наименьшим количеством в каждом регионе")
        self.assertEqual((p.kind, p.kwargs["metric"], p.kwargs["ascending"]), ("group_top", "quantity", True))
        self.assertEqual(plan("Товар с наибольшим количеством в каждом регионе").kwargs["metric"], "quantity")
        # Количество заказов — по-прежнему заказы
        self.assertEqual(plan("Топ-3 товара с наибольшим количеством заказов в каждом регионе").kwargs["metric"],
                         "orders")



def _conn():
    conn = duckdb.connect()
    conn.execute("CREATE TABLE datasets (id VARCHAR, name VARCHAR, rows INTEGER, columns TEXT, table_name VARCHAR)")
    conn.execute("INSERT INTO datasets VALUES ('d1', 't', 0, '[]', 'dataset_cc')")
    # Июнь–ноябрь 2026 полные (данные с 1 июня), 5 декабря — неполный месяц; скидка хранится в процентах
    conn.execute("""
        CREATE TABLE dataset_cc AS SELECT * FROM (VALUES
            (TIMESTAMP '2026-06-01', 'o1', 'Алматы', 'Чай',   'B1', 100.0, 2, 0, 'completed', 5.0),
            (TIMESTAMP '2026-07-10', 'o2', 'Алматы', 'Кофе',  'B1', 100.0, 2, 0, 'completed', 5.0),
            (TIMESTAMP '2026-08-10', 'o3', 'Алматы', 'Сыр',   'B2', 300.0, 1, 1, 'returned',  10.0),
            (TIMESTAMP '2026-09-10', 'o4', 'Астана', 'Чай',   'B1', 200.0, 4, 0, 'completed', 2.0),
            (TIMESTAMP '2026-10-10', 'o5', 'Астана', 'Кофе',  'B2', 150.0, 3, 0, 'completed', 2.0),
            (TIMESTAMP '2026-11-10', 'o6', 'Астана', 'Сыр',   'B1', 150.0, 3, 0, 'completed', 2.0),
            (TIMESTAMP '2026-12-05', 'o7', 'Алматы', 'Чай',   'B2', 50.0,  1, 0, 'completed', 0.0)
        ) t(date, order_id, region, product, brand, revenue, quantity, returns, status, discount)
    """)
    return conn


class HardQuestionCalcTest(unittest.TestCase):
    def setUp(self):
        self.conn = _conn()
        self.ctx = insights.build_ctx(self.conn, "d1", None)

    def test_group_top_ranks_inside_each_group_and_shares_ties(self):
        rows, note = insights.group_top(self.conn, self.ctx, "region", "product", "quantity", limit=1)
        astana = [r for r in rows if r["region"] == "Астана"]
        # Кофе и Сыр продали по 3 шт.: место делят, а не выбирается один из двух
        self.assertEqual(sorted(r["product"] for r in astana if r["place"] == 1), ["Чай"])
        rows, note = insights.group_top(self.conn, self.ctx, "region", "product", "quantity", limit=2)
        self.assertEqual(sorted(r["product"] for r in rows if r["region"] == "Астана" and r["place"] == 2), ["Кофе", "Сыр"])
        self.assertIn("Астана: 2-е место делят Кофе, Сыр", note)
        p = plan("Топ-2 товара по количеству в каждом регионе")
        text = pipeline.plan_answer("Топ-2 товара по количеству в каждом регионе", p, rows, p.value_key, note, "тенге",
                                    (self.ctx.data_start, self.ctx.data_end))
        self.assertIn("- Астана: 1. Чай — 4; 2. Кофе и Сыр — 3 (делят место)", text)

    def test_returned_revenue_share(self):
        rows, note = insights.returns_overview(self.conn, self.ctx, dim="region", by_revenue=True)
        self.assertEqual(rows[0]["region"], "Алматы")
        self.assertAlmostEqual(rows[0]["returned_revenue_pct"], 54.55, places=2)  # 300 из 550
        self.assertIn("Выручка строк с возвратом: 300 из 1 050", note)

    def test_quarterly_discount_dynamics_in_points(self):
        rows, note = insights.timeline(self.conn, self.ctx, "quarter", metric="avg_discount")
        self.assertEqual([r["period"] for r in rows], ["2 квартал 2026 (неполный)", "3 квартал 2026", "4 квартал 2026 (неполный)"])
        self.assertEqual(rows[1]["avg_discount"], 5.67)
        self.assertIn("п.п.", note)

    def test_metric_dynamics_answer_skips_partial_periods(self):
        # Изменение к неполному периоду код не считает, а модель досчитывала его сама: «−0,8 п.п.»
        span = (self.ctx.data_start, self.ctx.data_end)
        q = "Как менялась средняя скидка по кварталам?"
        p = plan(q)
        rows, note = insights.timeline(self.conn, self.ctx, "quarter", metric="avg_discount")
        text = pipeline.plan_answer(q, p, rows, p.value_key, note, "тенге", span)
        self.assertNotIn("п.п.", text)
        self.assertIn("- 3 квартал 2026: 5,7 % — предыдущий период неполный, сравнивать с ним некорректно", text)
        self.assertIn("- 4 квартал 2026 (неполный): 1,3 % — неполный период, изменение не считаем", text)

        q = "Как менялась средняя скидка по месяцам?"
        p = plan(q)
        rows, note = insights.timeline(self.conn, self.ctx, "month", metric="avg_discount")
        text = pipeline.plan_answer(q, p, rows, p.value_key, note, "тенге", span)
        self.assertIn("- август 2026: 10,0 % (+5,0 п.п. к периоду «июль 2026»)", text)
        self.assertIn("Самый сильный рост: август 2026 (+5,0 п.п.).", text)
        self.assertIn("Самое сильное снижение: сентябрь 2026 (−8,0 п.п.).", text)
        self.assertIn("- декабрь 2026 (неполный): 0,0 % — неполный период, изменение не считаем", text)
        # Модели в «подробном» режиме та же подсказка: у неполных периодов изменения нет
        self.assertIn("декабрь 2026 (неполный) — 0,0 % (изменение не считаем)", pipeline.direct_answer(q, p, rows, p.value_key))

    def test_return_words_are_not_unknown_names(self):
        # «у возвратов» считалось неузнанным названием: готовый расчёт отбрасывался, а SQL модели
        # фильтровал status = 'returned' и делил возвраты сами на себя — 100 %
        from app.domain.ai.question_parser import unresolved_words
        self.assertEqual(unresolved_words("Какая доля выручки у возвратов returned?", self.ctx.values, self.ctx.roles), [])
        self.assertEqual(unresolved_words("Сколько выручки у возвращённых заказов?", self.ctx.values, self.ctx.roles), [])

    def test_growth_over_last_three_months(self):
        rows, note = insights.change_by_dimension(self.conn, self.ctx, "brand", months=3, ascending=False)
        # Сен–ноя против июн–авг: B1 200+150 против 100+100 = +75 %, B2 150 против 300 = −50 %
        self.assertEqual([(r["brand"], r["change_pct"]) for r in rows], [("B1", 75.0), ("B2", -50.0)])
        self.assertIn("сентябрь–ноябрь 2026 (current_value) против июнь–август 2026", note)

    def test_window_longer_than_data_goes_to_sql(self):
        # Данные с июня по 5 декабря: 3 месяца к 3 помещаются, 4 к 4 — нет (расчёт был бы пустым)
        roles, values = self.ctx.roles, self.ctx.values
        route = lambda q: router.route(q, roles, values, self.ctx.data_start, self.ctx.data_end)  # noqa: E731
        self.assertEqual(route("Какой бренд вырос сильнее всего за последние 3 месяца?").kwargs["months"], 3)
        self.assertIsNone(route("Какой бренд вырос сильнее всего за последние 4 месяца?"))
        self.assertIsNone(route("Какие бренды упали за последние 4 месяца?"))

    def test_discount_average_is_a_percent(self):
        self.assertEqual(kind_of("avg_discount", [3.58]), "pct")
        self.assertEqual(kind_of("avg_discount", [1500.0]), "money")


class RussianHeadersTest(unittest.TestCase):
    """Те же расчёты на выгрузке с русскими заголовками и русскими статусами."""

    def setUp(self):
        self.conn = duckdb.connect()
        self.conn.execute("CREATE TABLE datasets (id VARCHAR, name VARCHAR, rows INTEGER, columns TEXT, table_name VARCHAR)")
        self.conn.execute("INSERT INTO datasets VALUES ('d1', 't', 0, '[]', 'dataset_dd')")
        self.conn.execute('''CREATE TABLE dataset_dd AS SELECT * FROM (VALUES
            (DATE '2026-03-03', 'Алматы', 'Кеды',   'Обувь', 100.0, 'Проведён'),
            (DATE '2026-04-03', 'Алматы', 'Сумка',  'Сумки', 300.0, 'Возврат'),
            (DATE '2026-05-03', 'Астана', 'Кеды',   'Обувь', 200.0, 'Проведён'),
            (DATE '2026-06-03', 'Астана', 'Ремень', 'Сумки', 150.0, 'Проведён')
        ) t("Дата", "Город", "Номенклатура", "Категория", "Сумма со скидкой", "Статус")''')
        self.ctx = insights.build_ctx(self.conn, "d1", None)

    def route(self, q):
        return router.route(q, self.ctx.roles, self.ctx.values, self.ctx.data_start, self.ctx.data_end)

    def test_returned_status_is_not_a_filter(self):
        # «возвращённые» совпадало со статусом «Возврат»: фильтр оставлял одни возвраты, и доля была 100 %
        q = "Какая доля выручки приходится на возвращённые заказы по категориям?"
        p = self.route(q)
        self.assertEqual((p.kind, p.kwargs["filters"], p.kwargs["by_revenue"]), ("returns_overview", None, True))
        rows, _ = insights.returns_overview(self.conn, self.ctx, **p.kwargs)
        self.assertEqual([(r["Категория"], r["returned_revenue_pct"]) for r in rows], [("Сумки", 66.67)])

    def test_top_in_each_group(self):
        q = "Лучший товар по выручке в каждом городе"
        p = self.route(q)
        rows, note = insights.group_top(self.conn, self.ctx, **p.kwargs)
        text = pipeline.plan_answer(q, p, rows, p.value_key, note, "тенге", (self.ctx.data_start, self.ctx.data_end))
        self.assertIn("- Алматы: Сумка — 300 тенге", text)
        self.assertIn("- Астана: Кеды — 200 тенге", text)


if __name__ == "__main__":
    unittest.main()
