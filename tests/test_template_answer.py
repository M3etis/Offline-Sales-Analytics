"""Ответ шаблоном без модели для однозначных расчётов: итоги, топ-N, разрезы, сравнения, доли, клиенты.

Генерация текста моделью занимала 5–10 секунд на «быстром» пути, хотя числа и порядок уже посчитал код.
Режим «подробно» и вопросы «почему» по-прежнему пишет модель.
"""
import asyncio
import logging
import unittest
import uuid
from unittest import mock

from app.services import pipeline
from tests.test_review_fixes import FakeLLM, _base_conn

logging.disable(logging.CRITICAL)

MANAGERS = ["Омаров Т.", "Ким В.", "Сатпаева А.", "Ахметова Д.", "Нурланов Е.", "Жумабаева С."]


def _conn():
    conn = _base_conn()
    conn.execute("INSERT INTO system_settings VALUES ('local_currency', 'тенге', now())")
    conn.execute("CREATE TABLE sales (дата TIMESTAMP, номер_заказа VARCHAR, город VARCHAR, менеджер VARCHAR, "
                 "сумма DOUBLE, прибыль DOUBLE, клиент VARCHAR)")
    rows = []
    for i, m in enumerate(MANAGERS):
        # Сентябрь: по одному заказу; октябрь — суммы по убыванию от Омарова к Жумабаевой
        rows.append(("2026-09-10", f"s{i}", "Алматы" if i % 2 else "Астана", m, 1_000_000.0, 300_000.0, f"c{i}"))
        rows.append(("2026-10-10", f"o{i}", "Алматы" if i % 2 else "Астана", m, (6 - i) * 2_000_000.0, 500_000.0, f"c{i % 3}"))
    rows.append(("2026-11-15", "n1", "Астана", MANAGERS[0], 500_000.0, 100_000.0, "c0"))
    conn.executemany("INSERT INTO sales VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    return conn


def prep_for(q, conn=None):
    conn = conn or _conn()
    llm = FakeLLM()
    prep = asyncio.run(pipeline.prepare(q, q, conn, None, ollama_client=llm))
    assert llm.sql_calls == 0, q
    return prep


def text(q):
    prep = prep_for(q)
    answer = pipeline.ready_answer(prep, extended=False)
    assert answer, f"нет шаблона для «{q}»: {prep.extra.get('plan')}"
    for phrase in ("ОТВЕТ НА ВОПРОС", "посчитан точно", "это и есть запрошенный период", "перечисли"):
        assert phrase not in answer, (phrase, answer)
    return answer


class TemplateTextTest(unittest.TestCase):
    def test_totals_with_period_and_currency(self):
        t = text("Какая выручка за октябрь?")
        self.assertIn("октябрь 2026", t)
        self.assertIn("42,00 млн тенге", t)  # 12+10+8+6+4+2 млн

    def test_totals_whole_data_says_so(self):
        t = text("Какая общая выручка?")
        self.assertIn("48,50 млн тенге", t)
        self.assertIn("10.09.2026–15.11.2026", t)

    def test_incomplete_period_is_marked(self):
        t = text("Выручка за этот квартал")
        self.assertIn("неполный", t)

    def test_top_n_lists_every_row(self):
        t = text("Топ-5 менеджеров по выручке за октябрь")
        for m in MANAGERS[:5]:
            self.assertIn(m, t)
        self.assertNotIn(MANAGERS[5], t)
        self.assertLess(t.index(MANAGERS[0]), t.index(MANAGERS[4]))
        self.assertIn("12,00 млн тенге", t)

    def test_breakdown_shares(self):
        t = text("Доля выручки по городам")
        self.assertIn("Астана", t)
        self.assertIn("%", t)

    def test_leader(self):
        t = text("Какой менеджер продал больше всего в октябре?")
        self.assertTrue(t.startswith("Больше всего — Омаров Т."), t)

    def test_compare_periods(self):
        t = text("Сравни сентябрь и октябрь")
        self.assertIn("сентябрь 2026", t)
        self.assertIn("октябрь 2026", t)
        self.assertIn("+600,0 %", t)  # выручка 6 млн → 42 млн

    def test_customers(self):
        t = text("Сколько уникальных клиентов?")
        self.assertIn("6", t)
        t = text("Какая доля повторных клиентов?")
        self.assertIn("повторн", t.lower())


class ModelStillWritesTest(unittest.TestCase):
    def test_extended_mode_goes_to_model(self):
        prep = prep_for("Какая выручка за октябрь?")
        self.assertIsNone(pipeline.ready_answer(prep, extended=True))

    def test_open_questions_go_to_model(self):
        for q in ["Сводка для руководства", "Почему упала выручка?"]:
            with self.subTest(q=q):
                prep = prep_for(q)
                self.assertIsNone(pipeline.ready_answer(prep, extended=False))

    def test_fallback_after_cjk_uses_template(self):
        prep = prep_for("Какая выручка за октябрь?")
        self.assertEqual(pipeline.template_answer(prep), prep.extra["template"])


class ProcessQuestionTemplateTest(unittest.TestCase):
    def test_http_path_answers_without_model(self):
        from app.core.dependencies import db_manager
        from app.services import llm

        db_manager.init_db()
        conn = db_manager.get_connection()

        async def no_model(*a, **k):
            raise AssertionError("модель не должна вызываться")

        prep = prep_for("Какая выручка за октябрь?")
        with mock.patch.object(pipeline, "prepare", mock.AsyncMock(return_value=prep)), \
             mock.patch.object(llm.ollama_client, "generate", no_model):
            res = asyncio.run(llm.process_question(f"Какая выручка за октябрь? {uuid.uuid4()}", conn))
        self.assertEqual(res["answer"], prep.extra["template"])
        self.assertFalse(res.get("error"))

    def test_websocket_path_answers_without_model(self):
        # Потоковый путь — тот, где пользователь ждал текст модели ~12 с после готовых чисел
        from app.core.dependencies import db_manager
        from app.services import streaming

        db_manager.init_db()
        conn = db_manager.get_connection()
        sent = []

        async def ws_send(msg):
            sent.append(msg)

        async def no_stream(*a, **k):
            raise AssertionError("модель не должна вызываться")
            yield  # pragma: no cover

        prep = prep_for("Топ-5 менеджеров по выручке за октябрь")

        async def go():
            with mock.patch.object(streaming.pipeline, "prepare", mock.AsyncMock(return_value=prep)), \
                 mock.patch.object(streaming.ollama_client, "generate_stream", no_stream):
                return await streaming.process_question_streaming(
                    ws_send=ws_send, cancel_event=asyncio.Event(), clarification_queue=asyncio.Queue(),
                    question=f"Топ-5 менеджеров по выручке за октябрь {uuid.uuid4()}", db_conn=conn,
                )
        res = asyncio.run(go())
        self.assertEqual(res["answer"], prep.extra["template"])
        self.assertFalse(any(m.get("type") == "token" for m in sent))
        self.assertTrue(any(m.get("type") == "result" for m in sent))


if __name__ == "__main__":
    unittest.main()
