"""FastAPI app: 广播剧补录单 (ADR re-recording orders)."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import List

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from . import db, service
from .schemas import (
    DeliveryIn,
    OrderIn,
    RecordingImportIn,
    TakeIn,
    TakePatch,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    if os.environ.get("ADUB_AUTOSEED", "").lower() in {"1", "true", "yes"}:
        try:
            if not db.rows("SELECT 1 FROM orders"):
                service.seed_demo()
        except Exception:      # 种子失败不应阻止服务启动
            pass
    yield


app = FastAPI(
    title="广播剧补录单 ADR Order API",
    version="1.0.0",
    lifespan=lifespan,
    description=(
        "录入原录音段（角色/台词/原录音编号/串音来源），生成补录单，"
        "逐段提交干净补录文件。串音会沿 bleed 关系把待换旧声牵连到后续段。\n\n"
        "**演示顺序**：POST `/demo/seed` → GET `/recordings` → POST `/orders/preview` "
        "→ POST `/orders` → GET `/orders/{id}` → POST `/orders/{id}/recheck` "
        "→ POST `/orders/{id}/deliver`（未齐 409 并列出缺项；齐了才一次性更新）。"
    ),
)


@app.get("/", include_in_schema=False)
def index():
    return {"docs": "/docs", "openapi": "/openapi.json", "seed": "POST /demo/seed"}


@app.get("/healthz", tags=["运维"], summary="健康检查")
def healthz():
    db.rows("SELECT 1")
    return {"ok": True}


# ------------------------------- recordings -------------------------------- #

@app.post("/recordings", tags=["录音档案"], summary="导入一个原录音档案（段、原录音、串音）")
def import_recording(body: RecordingImportIn):
    return service.create_recording(body.recording, body.segments, body.bleeding)


@app.get("/recordings", tags=["录音档案"], summary="档案列表")
def list_recordings():
    return [
        {"id": r["id"], "title": r["title"], "characters": service.split_ids(r["characters"])}
        for r in db.rows("SELECT * FROM recordings ORDER BY id")
    ]


@app.get("/recordings/{rec_id}", tags=["录音档案"], summary="档案详情（段/角色/台词/原录音/串音）")
def get_recording(rec_id: str):
    return service.recording_detail(rec_id)


@app.post("/takes", tags=["录音档案"], summary="登记一条补录文件（标记干净后方可交付）")
def add_take(body: TakeIn):
    return service.add_take(body)


@app.patch("/takes/{take_id}", tags=["录音档案"], summary="设置文件标签/是否干净补录")
def patch_take(take_id: str, body: TakePatch):
    return service.patch_take(take_id, body)


# --------------------------------- orders ---------------------------------- #

class PreviewIn(BaseModel):
    selected_take_ids: List[str]


@app.post("/orders/preview", tags=["补录单"], summary="预览选中原录音会牵连哪些段（按需读取、单一快照）")
def preview_order(body: PreviewIn):
    return service.preview_order(body.selected_take_ids)


@app.post("/orders", tags=["补录单"], summary="生成补录单（列出所需角色与台词）")
def create_order(body: OrderIn):
    return service.create_order(body)


@app.get("/orders", tags=["补录单"], summary="补录单列表")
def list_orders():
    return service.list_orders()


@app.get("/orders/{order_id}", tags=["补录单"], summary="补录单详情")
def get_order(order_id: str):
    return service.order_detail(order_id)


@app.post("/orders/{order_id}/recheck", tags=["交付"],
          summary="按当前录音状态重核清单（已换掉的原录音不再要求重录）")
def recheck_order(order_id: str):
    return service.recheck_order(order_id)


@app.get("/orders/{order_id}/csv", tags=["补录单"], summary="导出补录单 CSV（现场逐段交付）",
            response_class=PlainTextResponse)
def get_order_csv(order_id: str):
    return PlainTextResponse(
        service.order_csv(order_id),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{order_id}.csv"'},
    )


@app.post("/orders/{order_id}/deliver", tags=["交付"],
          summary="交付：齐了才一起更新交付清单；未齐返回 409 并列出缺项")
def deliver(order_id: str, body: DeliveryIn):
    return service.deliver(order_id, body)


# --------------------------------- demo ----------------------------------- #

@app.post("/demo/seed", tags=["演示"], summary="重置并装入两套录音 + 两张交错补录单的演示场景")
def seed():
    return service.seed_demo()
