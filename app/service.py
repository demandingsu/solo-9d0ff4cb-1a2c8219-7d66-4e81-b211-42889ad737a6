"""Domain rules for the ADR (补录) order system.

Concepts
--------
recording   一个录音档案，由有序的 segment 组成。
segment     一段戏：段号 + 角色 + 台词 + 原录音 take 集合；current_take_id 为当前采用的录音。
take        一个录音文件编号。is_replaced=1 表示它已被干净补录替换。
bleeding    串音关系：某 segment 里混进了 source_take_id 这条别的原录音（旧声）。
order       补录单：逐段列出角色、台词、要换掉的原录音；交付时逐段交干净文件编号。
"""
from __future__ import annotations

import csv
import io
from collections import defaultdict, deque
from typing import Dict, Iterable, List, Set

from fastapi import HTTPException

from . import db

CSV_HEADER = ["item_id", "segment_id", "character", "line", "target_take_ids",
              "delivered_take_id", "state"]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def split_ids(text: str) -> List[str]:
    return [p.strip() for p in (text or "").split(",") if p.strip()]


def join_ids(ids: Iterable[str]) -> str:
    return ",".join(sorted({i for i in ids if i}))


def item_id(order_id: str, segment_id: str) -> str:
    return f"{order_id}-{segment_id}"


def recording_detail(rec_id: str) -> dict:
    rec = db.one("SELECT * FROM recordings WHERE id=?", (rec_id,))
    if not rec:
        raise HTTPException(404, f"recording {rec_id} not found")
    segs = []
    for s in db.rows("SELECT * FROM segments WHERE recording_id=? ORDER BY seq", (rec_id,)):
        seg = dict(s)
        seg["takes"] = [dict(t) for t in db.rows("SELECT * FROM takes WHERE segment_id=? ORDER BY id", (s["id"],))]
        seg["bleeding"] = [
            r["source_take_id"]
            for r in db.rows("SELECT source_take_id FROM bleeding WHERE segment_id=?", (s["id"],))
        ]
        # 哪一条当前录音仍被别的段串音“引用”（用于排查）
        seg["bleeds_into"] = [
            r["segment_id"]
            for r in db.rows("SELECT segment_id FROM bleeding WHERE source_take_id=?", (s["current_take_id"],))
        ] if s["current_take_id"] else []
        segs.append(seg)
    return {
        "id": rec["id"],
        "title": rec["title"],
        "characters": split_ids(rec["characters"]),
        "segments": segs,
    }


def _is_replaced(take_id: str, conn=None) -> bool:
    row = db.one("SELECT is_replaced FROM takes WHERE id=?", (take_id,), conn)
    return bool(row and row["is_replaced"])


# --------------------------------------------------------------------------- #
# contamination propagation
# --------------------------------------------------------------------------- #

def plan_replacements(
    selected: Iterable[str],
    conn=None,
    segment_cache: Dict[str, dict] | None = None,
) -> Dict[str, Set[str]]:
    """Return {segment_id: {take ids that must be replaced in that segment}}.

    Rules
    -----
    1. 选中某条原录音 -> 它所在段要重录，换掉该条（段内当前采用的录音也一并换掉）。
    2. 凡段内混入了这条旧声（bleeding.source_take_id）-> 该段也重录，换掉其当前录音。
    3. 换下来的当前录音本身也是旧声，会继续沿串音关系往后传（“串到下一段”）。
    已经重录过（当前采用干净补录）的段不再要求重录，链路到此为止；
    已被替换的 take 不再参与传播。BFS 去重，串音成环也不会死循环。

    Reads are demand-driven: only the selected takes, the segments/current takes
    they touch, and each expanded take's own bleeding rows are fetched (by
    primary/foreign key), never a full-table scan.  A take that is reached
    through several paths or a cycle is expanded exactly once.  ``segment_cache``
    lets the caller reuse the segment rows already read while walking.
    """
    selected = {t for t in selected if t}
    if not selected:
        return {}

    takes: Dict[str, dict] = {}
    segs: Dict[str, dict] = segment_cache if segment_cache is not None else {}
    bleed_targets: Dict[str, List[str]] = {}

    def take_row(tid: str | None) -> dict | None:
        if not tid:
            return None
        if tid not in takes:
            row = db.one("SELECT * FROM takes WHERE id=?", (tid,), conn)
            if row is not None:
                takes[tid] = dict(row)
        return takes.get(tid)

    def seg_row(seg_id: str) -> dict:
        if seg_id not in segs:
            segs[seg_id] = dict(db.one("SELECT * FROM segments WHERE id=?", (seg_id,), conn))
        return segs[seg_id]

    def bleed_segments(tid: str) -> List[str]:
        """Segments that this (still-live) take bleeds into.  Looked up per take."""
        if tid not in bleed_targets:
            bleed_targets[tid] = [
                r["segment_id"]
                for r in db.rows(
                    "SELECT b.segment_id FROM bleeding b"
                    " JOIN takes t ON t.id=b.source_take_id"
                    " WHERE b.source_take_id=? AND t.is_replaced=0 ORDER BY b.id",
                    (tid,), conn,
                )
            ]
        return bleed_targets[tid]

    unknown = sorted(t for t in selected if take_row(t) is None)
    if unknown:
        raise HTTPException(404, f"unknown take id(s): {unknown}")

    def open_current(seg_id: str) -> str | None:
        """Current take that still needs to be replaced (None if already re-recorded)."""
        cur = seg_row(seg_id)["current_take_id"]
        row = take_row(cur)
        if row is None or row["is_replaced"] or row["origin"] == "redub":
            return None
        return cur

    hits: Dict[str, Set[str]] = defaultdict(set)
    queue: deque[str] = deque()

    def add(seg_id: str, tid: str | None) -> None:
        if tid and tid not in hits[seg_id]:
            hits[seg_id].add(tid)
            queue.append(tid)

    seeds = [
        t for t in selected
        if not takes[t]["is_replaced"] and takes[t]["origin"] != "redub"
    ]
    for tid in seeds:
        seg_id = takes[tid]["segment_id"]
        add(seg_id, tid)
        add(seg_id, open_current(seg_id))   # 该段当前采用的录音一并换

    expanded: Set[str] = set()
    while queue:
        tid = queue.popleft()
        if tid in expanded:
            continue
        expanded.add(tid)
        for seg_id in bleed_segments(tid):
            cur = open_current(seg_id)
            if cur is None:
                continue                 # 该段已重录干净，串音链路终止
            add(seg_id, cur)
    return dict(hits)


def build_lines(selected: Iterable[str], order_id: str, conn=None) -> List[dict]:
    segs: Dict[str, dict] = {}
    hits = plan_replacements(selected, conn=conn, segment_cache=segs)
    keyed = []
    for seg_id, target_ids in hits.items():
        seg = segs.get(seg_id) or db.one("SELECT * FROM segments WHERE id=?", (seg_id,), conn)
        key = (seg["recording_id"], seg["seq"]) if seg else (seg_id, 0)
        keyed.append((key, seg_id, target_ids, seg))
    lines = []
    for _key, seg_id, target_ids, seg in sorted(keyed, key=lambda kv: kv[0]):
        lines.append({
            "id": item_id(order_id, seg_id),
            "segment_id": seg_id,
            "character": seg["character"],
            "line": seg["line"],
            "target_take_ids": sorted(target_ids),
        })
    return lines


def preview_order(selected: Iterable[str], order_id: str = "PREVIEW") -> dict:
    # One read transaction = one committed snapshot: the bleed closure, the
    # target takes and the character/line data all come from the same state,
    # even if a delivery commits while this preview is still reading.
    with db.snapshot() as conn:
        lines = build_lines(selected, order_id, conn=conn)
    return {"items": lines, "count": len(lines), "segment_ids": [l["segment_id"] for l in lines]}


# --------------------------------------------------------------------------- #
# recordings
# --------------------------------------------------------------------------- #

def create_recording(rec, segments, bleeding) -> dict:
    with db.tx() as conn:
        if db.one("SELECT 1 FROM recordings WHERE id=?", (rec.id,), conn):
            raise HTTPException(409, f"recording {rec.id} exists")
        for spec in segments:
            if any(db.one("SELECT 1 FROM takes WHERE id=?", (t,), conn) for t in spec.takes):
                raise HTTPException(409, f"take id already exists in {rec.id}")
        conn.execute(
            "INSERT INTO recordings(id,title,characters) VALUES (?,?,?)",
            (rec.id, rec.title, join_ids(rec.characters)),
        )
        take_segment: Dict[str, str] = {}
        seen_seq = set()
        for spec in segments:
            if spec.seq in seen_seq:
                raise HTTPException(422, f"segment seq {spec.seq} duplicated")
            seen_seq.add(spec.seq)
            seg_id = f"{rec.id}-S{spec.seq:03d}"
            if not spec.takes:
                raise HTTPException(422, f"segment {seg_id} needs at least one original take")
            conn.execute(
                "INSERT INTO segments(id,recording_id,seq,character,line,current_take_id)"
                " VALUES (?,?,?,?,?,NULL)",
                (seg_id, rec.id, spec.seq, spec.character, spec.line),
            )
            for tid in spec.takes:
                if db.one("SELECT 1 FROM takes WHERE id=?", (tid,), conn):
                    raise HTTPException(409, f"take id {tid} already exists")
                take_segment[tid] = seg_id
                conn.execute(
                    "INSERT INTO takes(id,recording_id,segment_id,label,is_clean,origin,is_replaced)"
                    " VALUES (?,?,?,?,0,'original',0)",
                    (tid, rec.id, seg_id, ""),
                )
            conn.execute("UPDATE segments SET current_take_id=? WHERE id=?", (spec.takes[0], seg_id))
        for b in bleeding:
            src = db.one("SELECT * FROM takes WHERE id=?", (b.source_take_id,), conn)
            if not src:
                raise HTTPException(
                    422,
                    f"bleed source {b.source_take_id} is not a known take "
                    "(import the recording it belongs to first)",
                )
            target = db.one(
                "SELECT 1 FROM segments WHERE id=? AND recording_id=?",
                (b.segment_id, rec.id), conn,
            )
            if not target:
                raise HTTPException(
                    422, f"bleed target segment {b.segment_id} is not in {rec.id}"
                )
            conn.execute(
                "INSERT OR IGNORE INTO bleeding(segment_id, source_take_id) VALUES (?,?)",
                (b.segment_id, b.source_take_id),
            )
    return recording_detail(rec.id)


def add_take(take) -> dict:
    with db.tx() as conn:
        seg = db.one("SELECT * FROM segments WHERE id=?", (take.segment_id,), conn)
        if not seg:
            raise HTTPException(404, f"segment {take.segment_id} not found")
        if db.one("SELECT 1 FROM takes WHERE id=?", (take.id,), conn):
            raise HTTPException(409, f"take {take.id} exists")
        clean = 1 if take.is_clean else 0
        conn.execute(
            "INSERT INTO takes(id,recording_id,segment_id,label,is_clean,origin,is_replaced)"
            " VALUES (?,?,?,?,?,?,0)",
            (take.id, seg["recording_id"], seg["id"], take.label, clean, "redub" if clean else "original"),
        )
        return dict(db.one("SELECT * FROM takes WHERE id=?", (take.id,), conn))


def patch_take(take_id: str, body) -> dict:
    with db.tx() as conn:
        row = db.one("SELECT * FROM takes WHERE id=?", (take_id,), conn)
        if not row:
            raise HTTPException(404, f"take {take_id} not found")
        fields = {}
        if body.label is not None:
            fields["label"] = body.label
        if body.is_clean is not None:
            fields["is_clean"] = 1 if body.is_clean else 0
            fields["origin"] = "redub" if body.is_clean else "original"
        if fields:
            cols = ",".join(f"{k}=?" for k in fields)
            conn.execute(f"UPDATE takes SET {cols} WHERE id=?", (*fields.values(), take_id))
        return dict(db.one("SELECT * FROM takes WHERE id=?", (take_id,), conn))


# --------------------------------------------------------------------------- #
# orders
# --------------------------------------------------------------------------- #

def _items(order_id: str) -> List[dict]:
    return [dict(r) for r in db.rows("SELECT * FROM order_items WHERE order_id=? ORDER BY id", (order_id,))]


def order_detail(order_id: str, conn=None) -> dict:
    o = db.one("SELECT * FROM orders WHERE id=?", (order_id,), conn)
    if not o:
        raise HTTPException(404, f"order {order_id} not found")
    items, missing = [], []
    for it in _items(order_id):
        if it["superseded"]:
            state = "superseded"
        elif it["delivered_take_id"]:
            state = "delivered"
        else:
            state = "open"
        items.append({
            "id": it["id"],
            "segment_id": it["segment_id"],
            "character": it["character"],
            "line": it["line"],
            "target_take_ids": split_ids(it["target_take_ids"]),
            "delivered_take_id": it["delivered_take_id"],
            "state": state,
        })
        if state == "open":
            missing.append(it["id"])
    return {
        "id": o["id"],
        "status": o["status"],
        "note": o["note"],
        "selected_take_ids": split_ids(o["selected_take_ids"]),
        "items": items,
        "missing": missing,
    }


def create_order(body) -> dict:
    with db.tx() as conn:
        if db.one("SELECT 1 FROM orders WHERE id=?", (body.id,), conn):
            raise HTTPException(409, f"order {body.id} exists")
        lines = build_lines(body.selected_take_ids, body.id, conn=conn)
        if not lines:
            raise HTTPException(400, "选中录音已经全部换掉，没有需要补录的段")
        conn.execute(
            "INSERT INTO orders(id,status,note,selected_take_ids) VALUES (?,?,?,?)",
            (body.id, "recording", body.note, join_ids(body.selected_take_ids)),
        )
        for ln in lines:
            conn.execute(
                "INSERT INTO order_items(id,order_id,segment_id,character,line,target_take_ids)"
                " VALUES (?,?,?,?,?,?)",
                (ln["id"], body.id, ln["segment_id"], ln["character"], ln["line"], join_ids(ln["target_take_ids"])),
            )
    return order_detail(body.id)


def list_orders() -> List[dict]:
    return [order_detail(r["id"]) for r in db.rows("SELECT id FROM orders ORDER BY id")]


def _file_problem(it: dict, take_id: str, conn) -> str | None:
    take = db.one("SELECT * FROM takes WHERE id=?", (take_id,), conn)
    if not take:
        return f"{it['id']}: 文件 {take_id} 不存在"
    if take["segment_id"] != it["segment_id"]:
        return f"{it['id']}: 文件 {take_id} 属于别的段 {take['segment_id']}"
    if not take["is_clean"]:
        return f"{it['id']}: 文件 {take_id} 未标记为干净补录"
    if take["is_replaced"]:
        return f"{it['id']}: 文件 {take_id} 已被替换，不能作为补录"
    used = db.one(
        "SELECT oi.id FROM order_items oi JOIN orders o ON o.id=oi.order_id"
        " WHERE oi.delivered_take_id=? AND o.status='delivered'",
        (take_id,), conn,
    )
    if used:
        return f"{it['id']}: 文件 {take_id} 已用于已交付的 {used['id']}"
    return None


def _required_items(order_id: str, conn) -> tuple[List[dict], List[str]]:
    """Rebuild the required list from *current* recording state.

    交付前用当前录音状态重算：
      * 串音闭包重新走一遍，新牵连到的段若原单没列也要补进（清单随当前状态更新）；
      * 单内目标里已经被替换掉的原录音自动剔除；
      * 整个段的目标都已换掉 -> 该条跳过，无须重录（交付清单保持已交付状态）。

    Returns (required, skipped_item_ids).
    """
    order = db.one("SELECT * FROM orders WHERE id=?", (order_id,), conn)
    segs: Dict[str, dict] = {}
    closure = plan_replacements(
        split_ids(order["selected_take_ids"]), conn=conn, segment_cache=segs
    )
    stored = {
        it["segment_id"]: it for it in _items(order_id) if not it["superseded"]
    }

    required: List[dict] = []
    skipped: List[str] = []

    def seg_row(seg_id: str) -> dict:
        if seg_id not in segs:
            segs[seg_id] = dict(db.one("SELECT * FROM segments WHERE id=?", (seg_id,), conn))
        return segs[seg_id]

    def sort_key(seg_id: str):
        seg = segs.get(seg_id) or seg_row(seg_id)
        return (seg["recording_id"], seg["seq"]) if seg else (seg_id, 0)

    seg_ids = sorted(set(closure) | set(stored), key=sort_key)
    for seg_id in seg_ids:
        seg = seg_row(seg_id)
        it = stored.get(seg_id)
        targets = set(closure.get(seg_id, set()))
        if it:
            targets |= set(split_ids(it["target_take_ids"]))
        open_targets = {t for t in targets if not _is_replaced(t, conn)}
        if not open_targets:
            if it:
                skipped.append(it["id"])
            continue
        required.append({
            "id": it["id"] if it else item_id(order_id, seg_id),
            "segment_id": seg_id,
            "character": seg["character"],
            "line": seg["line"],
            "target_take_ids": sorted(open_targets),
            "persisted": bool(it),
        })
    return required, sorted(skipped)


def recheck_order(order_id: str) -> dict:
    with db.tx() as conn:
        o = db.one("SELECT * FROM orders WHERE id=?", (order_id,), conn)
        if not o:
            raise HTTPException(404, f"order {order_id} not found")
        required, skipped = _required_items(order_id, conn)
    return {
        "id": order_id,
        "order_id": order_id,
        "status": o["status"],
        "required": required,
        "required_count": len(required),
        "skipped_already_replaced": skipped,
        "persisted_items": [it["id"] for it in _items(order_id)],
    }


def deliver(order_id: str, body) -> dict:
    """Re-check against current recordings, then commit atomically or report missing.

    * 已换掉的原录音不再要求补录（按当前录音状态重算）。
    * 交付文件必须属于该段、标记干净、未被替换、未用于别的已交付单。
    * 只要仍有缺项：返回 409，补录单与录音档案一律不动（沿用原交付清单）。
    * 全部齐备：一次性更新补录单、各段采用录音、旧 take 的替换标记与串音引用。
    """
    supplied = {d.item_id: d.delivered_take_id for d in body.items}
    with db.tx() as conn:
        o = db.one("SELECT * FROM orders WHERE id=?", (order_id,), conn)
        if not o:
            raise HTTPException(404, f"order {order_id} not found")
        if o["status"] == "delivered":
            raise HTTPException(409, "order already delivered")

        required, skipped = _required_items(order_id, conn)
        required_ids = {it["id"] for it in required}
        stray = sorted(set(supplied) - required_ids - {it["id"] for it in _items(order_id)})
        if stray:
            raise HTTPException(422, f"交付里含不属于本单的条目: {stray}")

        # 交付清单里仍带着已被别的单换掉的条目时，直接忽略（无须重录）
        ignored = sorted(i for i in supplied if i not in required_ids)

        files = [supplied[i] for i in supplied if i in required_ids]
        problems: List[str] = []
        for f in sorted(set(files)):
            if files.count(f) > 1:
                ids = sorted(i for i in required_ids if supplied.get(i) == f)
                problems.append(f"文件 {f} 被多个条目重复提交: {ids}")
        for it in required:
            tid = supplied.get(it["id"])
            if tid:
                p = _file_problem(it, tid, conn)
                if p:
                    problems.append(p)
        if problems:
            raise HTTPException(422, {"detail": "交付被拒绝", "problems": problems})

        missing = [it["id"] for it in required if not supplied.get(it["id"])]
        if missing:
            raise HTTPException(409, {
                "detail": "补录未齐，交付清单保持不变",
                "order_id": order_id,
                "committed": False,
                "delivery_list_unchanged": True,
                "missing": missing,
                "skipped_already_replaced": skipped,
                "required": required,
            })

        # ---- every required item covered: commit as one unit --------------
        for it in required:
            tid = supplied[it["id"]]
            if it["persisted"]:
                conn.execute(
                    "UPDATE order_items SET delivered_take_id=?, target_take_ids=? WHERE id=?",
                    (tid, join_ids(it["target_take_ids"]), it["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO order_items(id,order_id,segment_id,character,line,target_take_ids,delivered_take_id)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (it["id"], order_id, it["segment_id"], it["character"], it["line"],
                     join_ids(it["target_take_ids"]), tid),
                )
            conn.execute("UPDATE takes SET is_clean=1, origin='redub', is_replaced=0 WHERE id=?", (tid,))
            conn.execute("UPDATE segments SET current_take_id=? WHERE id=?", (tid, it["segment_id"]))
            # 该段已经拿到干净补录，旧带上的串音记录作废
            conn.execute("DELETE FROM bleeding WHERE segment_id=?", (it["segment_id"],))
            for old in it["target_take_ids"]:
                conn.execute("UPDATE takes SET is_replaced=1 WHERE id=?", (old,))
                conn.execute("DELETE FROM bleeding WHERE source_take_id=?", (old,))
        for sid in skipped:
            conn.execute(
                "UPDATE order_items SET superseded=1 WHERE id=? AND order_id=?",
                (sid, order_id),
            )
        conn.execute("UPDATE orders SET status='delivered' WHERE id=?", (order_id,))

    detail = order_detail(order_id)
    detail["committed"] = True
    detail["skipped_already_replaced"] = skipped
    detail["ignored_already_replaced"] = ignored
    return detail


def order_csv(order_id: str) -> str:
    data = order_detail(order_id)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_HEADER)
    for it in data["items"]:
        w.writerow([it["id"], it["segment_id"], it["character"], it["line"],
                    " ".join(it["target_take_ids"]), it["delivered_take_id"] or "",
                    it["state"]])
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# demo seed
# --------------------------------------------------------------------------- #

REC_A = {
    "id": "REC-A", "title": "《长夜》第一集", "characters": ["旁白", "阿澈", "沈姐"],
    "segments": [
        {"seq": 1, "character": "旁白", "line": "雨落了一整夜。", "takes": ["A-01", "A-01b"]},
        {"seq": 2, "character": "阿澈", "line": "你听见了吗？", "takes": ["A-02", "A-02b"]},
        {"seq": 3, "character": "沈姐", "line": "别回头。", "takes": ["A-03", "A-03b"]},
        {"seq": 4, "character": "阿澈", "line": "门后有光。", "takes": ["A-04"]},
        {"seq": 5, "character": "旁白", "line": "光灭了。", "takes": ["A-05"]},
    ],
    "bleeding": [
        {"segment_id": "REC-A-S002", "source_take_id": "A-01"},
        {"segment_id": "REC-A-S003", "source_take_id": "A-02"},
        {"segment_id": "REC-A-S005", "source_take_id": "A-04"},
    ],
}
REC_B = {
    "id": "REC-B", "title": "《长夜》第二集", "characters": ["阿澈", "沈姐"],
    "segments": [
        {"seq": 1, "character": "沈姐", "line": "档案室在楼下。", "takes": ["B-01", "B-01b"]},
        {"seq": 2, "character": "阿澈", "line": "灯还亮着。", "takes": ["B-02", "B-02b"]},
        {"seq": 3, "character": "沈姐", "line": "把它烧了。", "takes": ["B-03"]},
    ],
    "bleeding": [
        {"segment_id": "REC-B-S002", "source_take_id": "B-01"},
        {"segment_id": "REC-B-S003", "source_take_id": "A-03"},
        {"segment_id": "REC-B-S003", "source_take_id": "B-02"},
    ],
}
SEED_REDUBS = [
    # 预置的干净补录文件，供交付时选用
    {"id": "D-A01", "segment_id": "REC-A-S001", "label": "A-01 补录", "is_clean": True},
    {"id": "D-A02", "segment_id": "REC-A-S002", "label": "A-02 补录", "is_clean": True},
    {"id": "D-A03", "segment_id": "REC-A-S003", "label": "A-03 补录", "is_clean": True},
    {"id": "D-B01", "segment_id": "REC-B-S001", "label": "B-01 补录", "is_clean": True},
    {"id": "D-B02", "segment_id": "REC-B-S002", "label": "B-02 补录", "is_clean": True},
    {"id": "D-B03", "segment_id": "REC-B-S003", "label": "B-03 补录", "is_clean": True},
]


def seed_demo() -> dict:
    from types import SimpleNamespace

    from .schemas import BleedIn, RecordingIn, SegmentIn, TakeIn

    with db.tx() as conn:
        for table in ("order_items", "orders", "bleeding", "takes", "segments", "recordings"):
            conn.execute(f"DELETE FROM {table}")

    for spec in (REC_A, REC_B):
        create_recording(
            RecordingIn(id=spec["id"], title=spec["title"], characters=spec["characters"]),
            [SegmentIn(**s) for s in spec["segments"]],
            [BleedIn(**b) for b in spec["bleeding"]],
        )
    for t in SEED_REDUBS:
        add_take(TakeIn(**t))

    # 单 1 选 A-01：A-S001 -> 串进 A-S002 -> A-02 串进 A-S003 -> A-03 串进 B-S003
    o1 = create_order(SimpleNamespace(id="ADUB-1", selected_take_ids=["A-01"], note="A-01 有嘶声"))
    # 单 2 选 A-02 + B-01：A-S002 -> A-S003 -> B-S003，另有 B-S001 -> B-S002 -> B-S003；
    # 与单 1 在 A-S002 / A-S003 / B-S003 三段交错
    o2 = create_order(SimpleNamespace(id="ADUB-2", selected_take_ids=["A-02", "B-01"], note="A-02 底噪；B-01 喷麦"))
    return {
        "orders": [o1, o2],
        "overlap_segments": sorted(
            {i["segment_id"] for i in o1["items"]} & {i["segment_id"] for i in o2["items"]}
        ),
    }
