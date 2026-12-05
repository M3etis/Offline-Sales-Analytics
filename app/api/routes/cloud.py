"""Облачные модели: список провайдеров, ключи, проверка и включение с подтверждением.

Смотреть состояние может любой пользователь (ему важно знать, что вопросы уходят в облако),
менять — только администратор. Ключи наружу не отдаются.
"""
from __future__ import annotations

import time

import duckdb
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.dependencies import get_current_admin, get_db
from app.services import cloud_llm
from app.services.cloud_llm import CloudError

router = APIRouter(prefix="/ai/cloud", tags=["cloud"])
_admin = Depends(get_current_admin)

#: Что уходит провайдеру — показываем в предупреждении и отдаём фронтенду одним списком
DATA_SENT = [
    "текст вопросов и история текущего диалога",
    "названия таблиц и колонок, примеры значений из данных",
    "строки результата запроса, по которым модель пишет ответ",
    "правила ассистента и прошлые удачные вопросы с SQL по этим данным (отмеченные 👍)",
]


class ProviderUpdate(BaseModel):
    #: None — не менять, пустая строка — удалить ключ
    api_key: str | None = Field(default=None, max_length=500)
    base_url: str | None = Field(default=None, max_length=300)
    model: str | None = Field(default=None, max_length=200)


class EnableRequest(BaseModel):
    provider: str
    #: Администратор прочитал предупреждение и согласился, что данные уйдут провайдеру
    consent: bool = False


def _provider_or_404(provider_id: str) -> cloud_llm.Provider:
    p = cloud_llm.get_provider(provider_id)
    if not p:
        raise HTTPException(status_code=404, detail="Неизвестный провайдер")
    return p


def _describe(db_conn, p: cloud_llm.Provider, active: str | None, enabled: bool) -> dict:
    cfg = cloud_llm.load_config(db_conn, p.id)
    item = {
        "id": p.id,
        "title": p.title,
        "kind": p.kind,
        "base_url": cfg.base_url,
        "default_base_url": p.base_url,
        "model": cfg.model,
        "default_model": p.default_model,
        "models": list(p.models),
        "has_key": bool(cfg.api_key),
        "key_hint": cloud_llm.key_hint(cfg.api_key),
        "key_url": p.key_url or None,
        "note": p.note or None,
        "problem": cloud_llm.config_problem(cfg),
        "active": enabled and active == p.id,
    }
    if p.kind == "cli":
        item["installed"] = cloud_llm.find_binary(p) is not None
        item["install_hint"] = p.install_hint
    return item


def overview(db_conn) -> dict:
    enabled = cloud_llm.is_enabled(db_conn)
    active = cloud_llm.active_provider_id(db_conn)
    return {
        "enabled": enabled,
        "active_provider": active if enabled else None,
        "data_sent": DATA_SENT,
        "providers": [_describe(db_conn, p, active, enabled) for p in cloud_llm.PROVIDERS],
    }


@router.get("")
def get_cloud(db_conn: duckdb.DuckDBPyConnection = Depends(get_db)):
    return overview(db_conn)


@router.put("/providers/{provider_id}", dependencies=[_admin])
def update_provider(provider_id: str, payload: ProviderUpdate, db_conn: duckdb.DuckDBPyConnection = Depends(get_db)):
    p = _provider_or_404(provider_id)
    if payload.base_url and not payload.base_url.strip().startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Адрес сервера должен начинаться с http:// или https://")
    cloud_llm.save_config(db_conn, p.id, api_key=payload.api_key, base_url=payload.base_url, model=payload.model)
    return overview(db_conn)


@router.post("/enable", dependencies=[_admin])
def enable(payload: EnableRequest, db_conn: duckdb.DuckDBPyConnection = Depends(get_db)):
    p = _provider_or_404(payload.provider)
    if not payload.consent:
        raise HTTPException(status_code=400, detail="Нужно подтвердить, что данные будут отправляться провайдеру")
    problem = cloud_llm.config_problem(cloud_llm.load_config(db_conn, p.id))
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    cloud_llm.set_enabled(db_conn, True, p.id)
    return overview(db_conn)


@router.post("/disable", dependencies=[_admin])
def disable(db_conn: duckdb.DuckDBPyConnection = Depends(get_db)):
    cloud_llm.set_enabled(db_conn, False)
    return overview(db_conn)


def _client_for(db_conn, provider_id: str) -> cloud_llm.CloudClient:
    p = _provider_or_404(provider_id)
    cfg = cloud_llm.load_config(db_conn, p.id)
    problem = cloud_llm.config_problem(cfg)
    # Список моделей нужен как раз для выбора модели: без неё он должен работать
    if problem and problem != "Выберите модель":
        raise HTTPException(status_code=400, detail=problem)
    return cloud_llm.make_client(cfg)


@router.post("/providers/{provider_id}/test", dependencies=[_admin])
async def test_provider(provider_id: str, db_conn: duckdb.DuckDBPyConnection = Depends(get_db)):
    """Короткий запрос к модели: ключ, адрес и модель подходят. Данные пользователя не отправляются."""
    client = _client_for(db_conn, provider_id)
    if cloud_llm.config_problem(client.cfg):
        raise HTTPException(status_code=400, detail=cloud_llm.config_problem(client.cfg))
    started = time.time()
    try:
        answer = await client.generate("Ответь одним словом: «готово».", system="Отвечай кратко.", num_predict=20)
    except (CloudError, TimeoutError) as e:
        return {"ok": False, "error": str(e)}
    finally:
        await client.close()
    return {"ok": True, "latency_s": round(time.time() - started, 2), "reply": answer[:80], "model": client.label}


@router.get("/providers/{provider_id}/models", dependencies=[_admin])
async def provider_models(provider_id: str, db_conn: duckdb.DuckDBPyConnection = Depends(get_db)):
    client = _client_for(db_conn, provider_id)
    try:
        return {"models": await client.list_models()}
    except CloudError as e:
        raise HTTPException(status_code=502, detail=str(e))
    finally:
        await client.close()
