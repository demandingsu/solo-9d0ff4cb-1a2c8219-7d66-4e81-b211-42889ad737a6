# 广播剧补录单（ADR Re-recording Orders）

FastAPI + SQLite 实现的补录单服务：录入原录音档案（**段号 / 角色 / 台词 / 原录音编号 / 混入本段的其他原录音编号**），
选出要换的旧声后自动沿串音关系牵连后续段，生成补录单；录音师逐段交干净补录文件；
交付时按**当前**清单重核，**齐了才一次性更新**交付清单与录音档案，不齐就沿用原清单并列出缺项。

## 启动

```bash
docker compose up --build
```

- 演示 / OpenAPI 文档：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/healthz>
- 数据卷：`adub-data`（SQLite 文件在 `/data/adub.sqlite3`）；`ADUB_AUTOSEED=1` 首次启动且库为空时自动装入演示数据。

本地不用 Docker 时：

```bash
pip install -r requirements.txt
ADUB_DB=./data/adub.sqlite3 uvicorn app.main:app --reload
```

## 演示流程（单击 /docs 的 Try it out 即可）

1. `POST /demo/seed` — 重置并装入两套录音（REC-A、REC-B，含预置干净补录文件 D-*）和两张补录单。
2. `GET /recordings/REC-A` — 看段、角色、台词、原录音、串音来源。
3. `POST /orders/preview`，body `{"selected_take_ids": ["A-01"]}` — 预览这一步会牵连哪些段。
4. `POST /orders` — 生成补录单；`GET /orders/ADUB-1` 查看角色、台词、待换原录音。
5. `POST /orders/ADUB-1/deliver` — 先只交一段会得到 **409 + missing 列表**，清单/录音不变；
   交齐后返回 200，所有段一次性换成干净补录。
6. `POST /orders/ADUB-2/recheck` — 已被单 1 换掉的段不再要求重录；再交付剩下的段。
7. `GET /orders/{id}/csv` — 导出清单给录音师。

一键脚本（需先启动服务）：`bash scripts/demo.sh http://localhost:8000`。

## 数据模型

| 表 | 含义 |
|---|---|
| `recordings` | 录音档案（集/场），含角色集合 |
| `segments` | 一段戏：`seq` 段号、`character` 角色、`line` 台词、`current_take_id` 当前采用的原录音 |
| `takes` | 录音文件编号；`is_clean` 是否干净补录，`origin` original/redub，`is_replaced` 是否已被替换 |
| `bleeding` | 串音：`segment_id` 的录音里混进了 `source_take_id` 这条别的原录音 |
| `orders` | 补录单：`recording` 进行中 / `delivered` 已交付、`selected_take_ids` |
| `order_items` | 单内逐段条目：角色、台词、`target_take_ids`（本条要换掉的原录音）、`delivered_take_id`、`state`（open/delivered/superseded） |

## 串音牵连规则

`POST /orders` 时以选中原录音为种子做 BFS（`app/service.py:plan_replacements`）：

1. 选中的原录音所在段要重录，换掉该条；该段当前采用的录音一并视作待换旧声。
2. 凡某段的 `bleeding` 里出现这条旧声，该段也要重录，换掉它当前采用的录音（**串到下一段**）。
3. 新换下的当前录音继续作为旧声向后传播，可跨录音档案（REC-A 的旧声串进 REC-B 的段）。
4. 已经重录过（当前采用干净补录）的段不再要求重录，链路在此终止；已替换的 take 不再传播；
   串音成环时靠 `expanded` 去重，不会死循环。

## 交付语义

`POST /orders/{id}/deliver`（body 为 `{"items":[{item_id, delivered_take_id}]}`）：

- 先按**当前**录音状态重算 required：串音闭包重走一遍 + 单内旧条目里仍未换掉的目标；
  目标已全部替换掉的条目标为 `superseded`，**无须重录**。
- 交付文件校验：文件编号必须存在、属于该条目所在段、`is_clean=true`、未被替换、未被其他已交付单使用、且不同条目不能重复提交同一文件。
  失败返回 422 + `problems`。
- 仍缺项：返回 409，`committed=false`、`delivery_list_unchanged=true`、`missing` 列出缺的条目；
  **事务回滚，补录单和录音档案都不改**。
- 全部齐备：单事务内一次性把每个条目的 `delivered_take_id` 写回、各段 `current_take_id` 换成补录文件、
  旧 take 置 `is_replaced=1`、清掉旧声上的串音引用，最后把单标为 `delivered`。
- 已交付单再次交付返回 409。

## 测试

```bash
pip install pytest httpx
python -m pytest -q
```

覆盖：串音跨集牵连、成环终止、部分交付不改清单、交齐原子更新、错误文件/未标记干净/重复文件被拒、
两张单交错（后交付的单只剩未换段）、已替换旧声无须重录、schemas 迁移等。
