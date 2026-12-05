#!/usr/bin/env python3
"""Measure POST /orders/preview read scope and latency.

Usage:
    python scripts/bench_preview.py [chain_len] [unrelated_takes]

Builds a long bleed chain, then adds many unrelated segments/takes/bleedings,
and reports:
  * number of SELECT statements issued by the service layer,
  * number of take/segment rows actually read,
  * wall-clock latency.
Also runs a deliberately naive full-scan closure for comparison.
"""
from __future__ import annotations

import os
import statistics
import sys
import tempfile
import time
from collections import defaultdict, deque

tmp = tempfile.mkdtemp(prefix="adub-bench-")
os.environ["ADUB_DB"] = os.path.join(tmp, "bench.sqlite3")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, service  # noqa: E402


def build(chain: int, unrelated_takes: int) -> str:
    db.init_db()
    with db.tx() as conn:
        for table in ("order_items", "orders", "bleeding", "takes", "segments", "recordings"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("INSERT INTO recordings(id,title,characters) VALUES ('CHAIN','chain','甲')")
        for i in range(1, chain + 1):
            seg, tid = f"CHAIN-S{i:03d}", f"CHAIN-{i:03d}"
            conn.execute(
                "INSERT INTO segments(id,recording_id,seq,character,line,current_take_id)"
                " VALUES (?,?,?,?,?,?)", (seg, "CHAIN", i, "甲", f"台词{i}", tid))
            conn.execute(
                "INSERT INTO takes(id,recording_id,segment_id,label,is_clean,origin,is_replaced)"
                " VALUES (?,?,?,?,0,'original',0)", (tid, "CHAIN", seg, ""))
            if i > 1:
                conn.execute("INSERT INTO bleeding(segment_id,source_take_id) VALUES (?,?)",
                             (seg, f"CHAIN-{i-1:03d}"))
        # unrelated recordings: lots of takes + bleed edges nothing selects
        if unrelated_takes:
            per = 25
            recs = (unrelated_takes + per - 1) // per
            for r in range(recs):
                rec = f"NOISE-{r:04d}"
                conn.execute("INSERT INTO recordings(id,title,characters) VALUES (?,?,?)",
                             (rec, rec, "乙"))
                prev = None
                for i in range(1, per + 1):
                    if (r * per + i) > unrelated_takes:
                        break
                    seg, tid = f"{rec}-S{i:03d}", f"{rec}-T{i:03d}"
                    conn.execute(
                        "INSERT INTO segments(id,recording_id,seq,character,line,current_take_id)"
                        " VALUES (?,?,?,?,?,?)", (seg, rec, i, "乙", "无关", tid))
                    conn.execute(
                        "INSERT INTO takes(id,recording_id,segment_id,label,is_clean,origin,is_replaced)"
                        " VALUES (?,?,?,?,0,'original',0)", (tid, rec, seg, ""))
                    if prev:
                        conn.execute("INSERT INTO bleeding(segment_id,source_take_id) VALUES (?,?)",
                                     (seg, prev))
                    prev = tid
    return "CHAIN-001"


def instrumented_preview(seed: str):
    stats = {"selects": 0, "take_rows": 0, "segment_rows": 0, "bleed_rows": 0}
    real_one, real_rows = db.one, db.rows

    def one(sql, params=(), conn=None):
        stats["selects"] += 1
        row = real_one(sql, params, conn)
        if sql.startswith("SELECT * FROM takes WHERE id=?"):
            stats["take_rows"] += 1 if row else 0
        elif sql.startswith("SELECT * FROM segments WHERE id=?"):
            stats["segment_rows"] += 1 if row else 0
        return row

    def rows(sql, params=(), conn=None):
        stats["selects"] += 1
        out = real_rows(sql, params, conn)
        if "FROM bleeding" in sql:
            stats["bleed_rows"] += len(out)
        return out

    db.one, db.rows = one, rows
    try:
        t0 = time.perf_counter()
        result = service.preview_order([seed])
        elapsed = time.perf_counter() - t0
    finally:
        db.one, db.rows = real_one, real_rows
    return result, stats, elapsed


def naive_preview(seed: str) -> int:
    """Old shape: load the whole takes/segments/bleeding tables."""
    takes = {r["id"]: dict(r) for r in db.rows("SELECT * FROM takes")}
    segs = {r["id"]: dict(r) for r in db.rows("SELECT * FROM segments")}
    by_src = defaultdict(list)
    for r in db.rows("SELECT segment_id, source_take_id FROM bleeding"):
        src = takes.get(r["source_take_id"])
        if src and not src["is_replaced"]:
            by_src[r["source_take_id"]].append(r["segment_id"])
    return len(takes) + len(segs) + sum(len(v) for v in by_src.values())


def main() -> None:
    chain = int(sys.argv[1]) if len(sys.argv) > 1 else 200
    noise = int(sys.argv[2]) if len(sys.argv) > 2 else 20000
    seed = build(chain, noise)

    result, stats, elapsed = instrumented_preview(seed)
    naive = naive_preview(seed)

    times = []
    for _ in range(5):
        t0 = time.perf_counter()
        service.preview_order([seed])
        times.append(time.perf_counter() - t0)

    print(f"chain segments        : {chain}")
    print(f"unrelated takes       : {noise}")
    print(f"preview items         : {result['count']}")
    print(f"SELECT statements     : {stats['selects']}")
    print(f"rows read (take/seg)  : {stats['take_rows']}/{stats['segment_rows']}")
    print(f"bleed rows read       : {stats['bleed_rows']}")
    print(f"naive full-table rows : {naive}")
    print(f"first preview         : {elapsed * 1000:.2f} ms")
    print(f"steady preview median : {statistics.median(times) * 1000:.2f} ms")


if __name__ == "__main__":
    main()
