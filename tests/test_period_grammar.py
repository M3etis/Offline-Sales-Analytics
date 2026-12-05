"""Грамматика периодов: формы, которые раньше молча подменялись другим периодом.

Кейсы — из раздела 5.1 и 5.3 разбора конвейера от 05.12.2026. Данные — 15.11.2025–15.11.2026.
«Сейчас» в данных — последняя дата (data_end): «вчера» = data_end − 1 день, «сегодня» = data_end.
"""
import asyncio
import logging
import unittest
from datetime import date

from app.domain.ai.question_parser import (
    parse_periods,
    unparsed_period_words,
    unresolved_words,
)
from app.services import pipeline
from tests.test_review_fixes import FakeLLM, _base_conn
from tests.test_router_coverage import C1_END, C1_START, END, START, plan, plan_1c

logging.disable(logging.CRITICAL)


def spans(q, s=START, e=END):
    return [(p.start, p.end_inclusive) for p in parse_periods(q, s, e)]


class NewPeriodFormsTest(unittest.TestCase):
    def test_half_year_and_months_of_year(self):
        h1 = [(date(2026, 1, 1), date(2026, 6, 30))]
        self.assertEqual(spans("Выручка за 1 полугодие 2026"), h1)                       # 6
        self.assertEqual(spans("Выручка за H1 2026"), h1)                                # 7
        self.assertEqual(spans("выручка за первое полугодие"), h1)
        self.assertEqual(spans("выручка за второе полугодие 2025"), [(date(2025, 7, 1), date(2025, 12, 31))])
        self.assertEqual(spans("Продажи за 9 месяцев 2026"), [(date(2026, 1, 1), date(2026, 9, 30))])  # 8

    def test_to_date(self):
        self.assertEqual(spans("Выручка с начала года"), [(date(2026, 1, 1), END)])      # 9
        self.assertEqual(spans("Выручка с начала месяца"), [(date(2026, 11, 1), END)])

    def test_days_relative_to_data_end(self):
        self.assertEqual(spans("Выручка за вчера"), [(date(2026, 11, 14), date(2026, 11, 14))])  # 10
        self.assertEqual(spans("Выручка за сегодня"), [(END, END)])
        self.assertEqual(spans("Выручка за позавчера"), [(date(2026, 11, 13), date(2026, 11, 13))])

    def test_before_last(self):
        self.assertEqual(spans("Выручка за позапрошлый месяц"), [(date(2026, 9, 1), date(2026, 9, 30))])  # 11
        self.assertEqual(spans("Выручка за позапрошлый год"), [(date(2024, 1, 1), date(2024, 12, 31))])
        self.assertEqual(spans("Выручка за прошлый месяц"), [(date(2026, 10, 1), date(2026, 10, 31))])

    def test_month_of_relative_year(self):
        self.assertEqual(spans("Выручка в декабре прошлого года"), [(date(2025, 12, 1), date(2025, 12, 31))])  # 12
        self.assertEqual(spans("Выручка в марте этого года"), [(date(2026, 3, 1), date(2026, 3, 31))])

    def test_day_ranges(self):
        self.assertEqual(spans("Выручка за 1–10 октября"), [(date(2026, 10, 1), date(2026, 10, 10))])   # 13
        self.assertEqual(spans("Выручка с 1 по 15 октября"), [(date(2026, 10, 1), date(2026, 10, 15))])  # 14
        self.assertEqual(spans("Выручка за 5 октября"), [(date(2026, 10, 5), date(2026, 10, 5))])
        self.assertEqual(spans("продажи с 1 по 10 июля", C1_START, C1_END), [(date(2026, 7, 1), date(2026, 7, 10))])

    def test_last_n_in_words(self):
        self.assertEqual(spans("Выручка за последние два месяца"), [(date(2026, 9, 17), END)])           # 16

    def test_current_and_short_quarter(self):
        self.assertEqual(spans("Выручка за этот квартал"), [(date(2026, 10, 1), date(2026, 12, 31))])    # 17
        self.assertEqual(spans("Выручка за текущий квартал"), [(date(2026, 10, 1), date(2026, 12, 31))])
        self.assertIn("неполный", parse_periods("Выручка за этот квартал", START, END)[0].label)
        self.assertEqual(spans("Выручка за 2 кв"), [(date(2026, 4, 1), date(2026, 6, 30))])              # 18
        self.assertEqual(spans("Выручка за позапрошлый квартал"), [(date(2026, 4, 1), date(2026, 6, 30))])

    def test_numeric_month(self):
        oct26 = [(date(2026, 10, 1), date(2026, 10, 31))]
        self.assertEqual(spans("Выручка за 10.2026"), oct26)                                             # 19
        self.assertEqual(spans("Выручка за 2026-10"), oct26)
        self.assertEqual(spans("Выручка за 15.10.2026"), [(date(2026, 10, 15), date(2026, 10, 15))])

    def test_month_halves(self):
        p = spans("Сравни первую и вторую половину июля", C1_START, C1_END)                             # 79
        self.assertEqual(p, [(date(2026, 7, 1), date(2026, 7, 15)), (date(2026, 7, 16), date(2026, 7, 31))])


class RoutedWithNewPeriodsTest(unittest.TestCase):
    def test_totals_get_the_period(self):
        for q, start, end in [
            ("Выручка за 1 полугодие 2026", date(2026, 1, 1), date(2026, 6, 30)),
            ("Выручка за H1 2026", date(2026, 1, 1), date(2026, 6, 30)),
            ("Продажи за 9 месяцев 2026", date(2026, 1, 1), date(2026, 9, 30)),
            ("Выручка с начала года", date(2026, 1, 1), END),
            ("Выручка за вчера", date(2026, 11, 14), date(2026, 11, 14)),
            ("Выручка за позапрошлый месяц", date(2026, 9, 1), date(2026, 9, 30)),
            ("Выручка в декабре прошлого года", date(2025, 12, 1), date(2025, 12, 31)),
            ("Выручка за 1–10 октября", date(2026, 10, 1), date(2026, 10, 10)),
            ("Выручка с 1 по 15 октября", date(2026, 10, 1), date(2026, 10, 15)),
            ("Выручка за последние два месяца", date(2026, 9, 17), END),
            ("Выручка за этот квартал", date(2026, 10, 1), date(2026, 12, 31)),
            ("Выручка за 2 кв", date(2026, 4, 1), date(2026, 6, 30)),
            ("Выручка за 10.2026", date(2026, 10, 1), date(2026, 10, 31)),
        ]:
            with self.subTest(q=q):
                p = plan(q)
                self.assertIsNotNone(p)
                self.assertEqual(p.kind, "totals")
                self.assertEqual((p.kwargs["period"].start, p.kwargs["period"].end_inclusive), (start, end))

    def test_change_of_half_year_compares_previous_half(self):
        p = plan("Как изменилась выручка во втором полугодии 2026?")
        self.assertEqual([x.start for x in p.kwargs["periods"]], [date(2026, 1, 1), date(2026, 7, 1)])

    def test_compare_halves(self):
        p = plan("Сравни первое и второе полугодие")                                                     # 73
        self.assertEqual(p.kind, "compare")
        self.assertEqual([(x.start, x.end_inclusive) for x in p.kwargs["periods"]],
                         [(date(2026, 1, 1), date(2026, 6, 30)), (date(2026, 7, 1), date(2026, 12, 31))])
        p = plan_1c("Сравни первую и вторую половину июля")                                             # 79
        self.assertEqual(p.kind, "compare")
        self.assertEqual([x.end_inclusive for x in p.kwargs["periods"]], [date(2026, 7, 15), date(2026, 7, 31)])


class UnparsedPeriodTest(unittest.TestCase):
    """Слово периода замечено, но период не построен — быстрый путь запрещён."""

    def test_unparsed_words_block_fast_path(self):
        for q in ["Выручка за зиму", "Выручка за осень 2026", "Возвраты за полугодие", "Продажи в выходные",  # 20
                  "Средний чек в конце месяца"]:
            with self.subTest(q=q):
                self.assertTrue(unparsed_period_words(q, START, END))
                self.assertIsNone(plan(q))

    def test_step_words_are_not_periods(self):
        for q in ["Динамика выручки по месяцам", "Рост выручки месяц к месяцу", "В какой день недели больше всего продаж?",
                  "Прогноз выручки на следующий месяц", "Выручка за 2026 год"]:
            with self.subTest(q=q):
                self.assertEqual(unparsed_period_words(q, START, END), [])


class PipelinePeriodsTest(unittest.TestCase):
    """В приложении перед роутером ищутся неузнанные слова: «iii» и «h1» — не названия из данных."""

    def test_roman_quarter_and_half_are_not_entities(self):
        self.assertEqual(unresolved_words("Выручка за III квартал", {}, {}), [])                         # 5
        self.assertEqual(unresolved_words("Выручка за H1 2026", {}, {}), [])

    def test_half_year_through_prepare(self):
        conn = _base_conn()
        conn.execute("CREATE TABLE sales (дата TIMESTAMP, город VARCHAR, выручка DOUBLE)")
        conn.execute("INSERT INTO sales VALUES ('2026-02-05', 'Алматы', 100), ('2026-06-30', 'Астана', 50), "
                     "('2026-07-01', 'Алматы', 1000), ('2026-11-15', 'Астана', 7)")
        llm = FakeLLM()
        for q, total in [("Выручка за 1 полугодие 2026", 150.0), ("Выручка за III квартал", 1000.0)]:
            with self.subTest(q=q):
                prep = asyncio.run(pipeline.prepare(q, q, conn, None, ollama_client=llm))
                self.assertEqual(prep.extra.get("plan"), "totals")
                self.assertEqual(prep.data[0]["revenue"], total)
        self.assertEqual(llm.sql_calls, 0)


if __name__ == "__main__":
    unittest.main()
