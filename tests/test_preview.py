"""Preview must stay cheap and consistent.

* Only the selected takes, the segments they touch and each reached take's own
  bleeding rows are read — adding unrelated episodes must not grow the read set.
* A long / converging / cyclic bleed chain expands each take once.
* A preview keeps one committed snapshot: a delivery may commit while it reads,
  and the result still reflects the pre-delivery state.  The next preview sees
  the updated recordings.
"""
import threading

import pytest

from app import db, service
from app.schemas import DeliveryIn, DeliveryItemIn


class QuerySpy:
    """Count/record every db.one / db.rows call made through the service layer."""

    def __init__(self, monkeypatch):
        self.one_calls = 0
        self.rows_calls = 0
        self.statements = []
        self.segments = set()
        self.takes = set()
        self.bleed_rows = 0
        real_one, real_rows = db.one, db.rows
        self._real_one, self._real_rows = real_one, real_rows

        def one(sql, params=(), conn=None):
            self.one_calls += 1
            self.statements.append(sql)
            self._note(sql, params)
            return real_one(sql, params, conn)

        def rows(sql, params=(), conn=None):
            self.rows_calls += 1
            self.statements.append(sql)
            self._note(sql, params)
            result = real_rows(sql, params, conn)
            if "FROM bleeding" in sql:
                self.bleed_rows += len(result)
            return result

        monkeypatch.setattr(db, "one", one)
        monkeypatch.setattr(db, "rows", rows)

    def _note(self, sql, params):
        if sql.startswith("SELECT * FROM takes WHERE id=?"):
            self.takes.add(params[0])
        elif sql.startswith("SELECT * FROM segments WHERE id=?"):
            self.segments.add(params[0])

    @property
    def total(self):
        return self.one_calls + self.rows_calls


def _add_chain(prefix: str, length: int) -> None:
    """One recording whose segments bleed into the next segment's current take."""
    with db.tx() as conn:
        conn.execute("INSERT INTO recordings(id,title,characters) VALUES (?,?,?)",
                     (prefix, prefix, "甲"))
        take_ids = []
        for i in range(1, length + 1):
            seg_id = f"{prefix}-S{i:03d}"
            tid = f"{prefix}-{i:03d}"
            take_ids.append(tid)
            conn.execute(
                "INSERT INTO segments(id,recording_id,seq,character,line,current_take_id)"
                " VALUES (?,?,?,?,?,?)",
                (seg_id, prefix, i, "甲", f"台词{i}", tid),
            )
            conn.execute(
                "INSERT INTO takes(id,recording_id,segment_id,label,is_clean,origin,is_replaced)"
                " VALUES (?,?,?,?,0,'original',0)", (tid, prefix, seg_id, ""),
            )
            if i > 1:
                conn.execute("INSERT INTO bleeding(segment_id,source_take_id) VALUES (?,?)",
                             (seg_id, take_ids[i - 2]))


def _add_unrelated_episodes(count: int, segments_each: int = 20) -> None:
    """Bulk-load noise: many recordings, takes and bleed relations nothing selects."""
    with db.tx() as conn:
        for e in range(count):
            rec = f"NOISE-{e:04d}"
            conn.execute("INSERT INTO recordings(id,title,characters) VALUES (?,?,?)",
                         (rec, rec, "乙"))
            tids = []
            for i in range(1, segments_each + 1):
                seg = f"{rec}-S{i:03d}"
                tid = f"{rec}-T{i:03d}"
                tids.append(tid)
                conn.execute(
                    "INSERT INTO segments(id,recording_id,seq,character,line,current_take_id)"
                    " VALUES (?,?,?,?,?,?)", (seg, rec, i, "乙", "无关台词", tid),
                )
                conn.execute(
                    "INSERT INTO takes(id,recording_id,segment_id,label,is_clean,origin,is_replaced)"
                    " VALUES (?,?,?,?,0,'original',0)", (tid, rec, seg, ""),
                )
                if i > 1:
                    conn.execute("INSERT INTO bleeding(segment_id,source_take_id) VALUES (?,?)",
                                 (seg, tids[i - 2]))


def test_long_bleed_chain_expands_each_take_once(fresh_db, monkeypatch):
    dbm, svc = fresh_db
    _add_chain("CHAIN", 60)
    spy = QuerySpy(monkeypatch)
    out = svc.preview_order(["CHAIN-001"])
    plan = svc.plan_replacements(["CHAIN-001"])

    # every segment in the chain, no duplicates, stable recording/seq order
    assert set(plan) == {f"CHAIN-S{i:03d}" for i in range(1, 61)}
    assert [i["segment_id"] for i in out["items"]] == [
        f"CHAIN-S{i:03d}" for i in range(1, 61)]
    # 60 takes expanded once each; segments/takes read are each within the chain
    assert spy.takes == {f"CHAIN-{i:03d}" for i in range(1, 61)}
    assert spy.segments <= {f"CHAIN-S{i:03d}" for i in range(1, 61)}
    # no full-table scans and reads stay linear in the chain length (~7/segment)
    assert all("WHERE" in s for s in spy.statements if " FROM takes" in s)
    assert spy.total <= 8 * 60


def test_converging_chain_does_not_expand_same_take_twice(fresh_db, monkeypatch):
    dbm, svc = fresh_db
    # 两条串音同时汇入同一段：X-01 -> S100，Y-01 -> S100，再一起往后传
    with db.tx() as conn:
        for rec in ("REC-X", "REC-Y", "REC-Z"):
            conn.execute("INSERT INTO recordings(id,title,characters) VALUES (?,?,?)",
                         (rec, rec, "甲"))
        conn.execute("INSERT INTO segments(id,recording_id,seq,character,line,current_take_id)"
                     " VALUES ('REC-X-S001','REC-X',1,'甲','x','X-01')")
        conn.execute("INSERT INTO segments(id,recording_id,seq,character,line,current_take_id)"
                     " VALUES ('REC-Y-S001','REC-Y',1,'甲','y','Y-01')")
        conn.execute("INSERT INTO segments(id,recording_id,seq,character,line,current_take_id)"
                     " VALUES ('REC-Z-S001','REC-Z',1,'甲','z','Z-01')")
        conn.execute("INSERT INTO segments(id,recording_id,seq,character,line,current_take_id)"
                     " VALUES ('REC-Z-S002','REC-Z',2,'甲','z2','Z-02')")
        for tid, seg in (("X-01", "REC-X-S001"), ("Y-01", "REC-Y-S001"),
                         ("Z-01", "REC-Z-S001"), ("Z-02", "REC-Z-S002")):
            rec = seg.split("-S")[0]
            conn.execute(
                "INSERT INTO takes(id,recording_id,segment_id,label,is_clean,origin,is_replaced)"
                " VALUES (?,?,?,?,0,'original',0)", (tid, rec, seg, ""),
            )
        # 两路都串进 Z-S001；Z-S001 的当前录音 Z-01 再串进 Z-S002
        conn.execute("INSERT INTO bleeding(segment_id,source_take_id) VALUES ('REC-Z-S001','X-01')")
        conn.execute("INSERT INTO bleeding(segment_id,source_take_id) VALUES ('REC-Z-S001','Y-01')")
        conn.execute("INSERT INTO bleeding(segment_id,source_take_id) VALUES ('REC-Z-S002','Z-01')")
    spy = QuerySpy(monkeypatch)
    plan = svc.plan_replacements(["X-01", "Y-01"])
    assert plan["REC-Z-S001"] == {"Z-01"}
    assert plan["REC-Z-S002"] == {"Z-02"}
    # Z-01 only expanded once despite two inbound bleed relations
    assert spy.takes == {"X-01", "Y-01", "Z-01", "Z-02"}
    bleed_lookups = sum(
        1 for s in spy.statements if "FROM bleeding b" in s)
    assert bleed_lookups == 4


def test_unrelated_episodes_do_not_grow_the_read_set(fresh_db, monkeypatch):
    dbm, svc = fresh_db
    _add_chain("CHAIN", 30)

    spy_small = QuerySpy(monkeypatch)
    svc.preview_order(["CHAIN-001"])
    small = (spy_small.total, set(spy_small.takes), set(spy_small.segments), spy_small.bleed_rows)
    monkeypatch.undo()

    _add_unrelated_episodes(120, segments_each=25)
    spy_big = QuerySpy(monkeypatch)
    svc.preview_order(["CHAIN-001"])
    big = (spy_big.total, set(spy_big.takes), set(spy_big.segments), spy_big.bleed_rows)

    assert big == small
    # sanity: the noise really is much larger than what preview touched
    assert db.one("SELECT COUNT(*) AS n FROM takes")["n"] > 3000
    assert len(spy_big.takes) == 30


def test_unknown_take_still_404(fresh_db, monkeypatch):
    dbm, svc = fresh_db
    _add_chain("CHAIN", 5)
    with pytest.raises(service.HTTPException) as ei:
        svc.preview_order(["CHAIN-001", "NOT-A-TAKE"])
    assert ei.value.status_code == 404


def _delivery(order_id="ADUB-1"):
    return DeliveryIn(items=[
        DeliveryItemIn(item_id="ADUB-1-REC-A-S001", delivered_take_id="D-A01"),
        DeliveryItemIn(item_id="ADUB-1-REC-A-S002", delivered_take_id="D-A02"),
        DeliveryItemIn(item_id="ADUB-1-REC-A-S003", delivered_take_id="D-A03"),
        DeliveryItemIn(item_id="ADUB-1-REC-B-S003", delivered_take_id="D-B03"),
    ])


def test_preview_uses_one_snapshot_while_delivery_commits(fresh_db, monkeypatch):
    """Preview may be paused mid-read; a delivery commits meanwhile and succeeds."""
    dbm, svc = fresh_db
    svc.seed_demo()

    entered = threading.Event()
    release = threading.Event()
    real_plan = service.plan_replacements

    def pausing_plan(*args, **kwargs):
        result = real_plan(*args, **kwargs)
        if threading.current_thread().name == "preview-worker":
            entered.set()
            assert release.wait(10), "preview was never released"
        return result

    monkeypatch.setattr(service, "plan_replacements", pausing_plan)

    outcome = {}

    def run_preview():
        outcome["preview"] = svc.preview_order(["A-01"])

    worker = threading.Thread(target=run_preview, name="preview-worker")
    worker.start()
    assert entered.wait(10), "preview did not start"

    # 预览的读快照还开着，交付仍可提交（WAL 下读不阻塞写）
    delivered = svc.deliver("ADUB-1", _delivery())
    assert delivered["status"] == "delivered"

    release.set()
    worker.join(10)
    assert not worker.is_alive()

    preview = outcome["preview"]
    # 预览仍按交付前的档案计算（同一已提交快照）
    assert [i["segment_id"] for i in preview["items"]] == [
        "REC-A-S001", "REC-A-S002", "REC-A-S003", "REC-B-S003"]
    assert preview["items"][0]["target_take_ids"] == ["A-01"]
    assert preview["items"][3]["target_take_ids"] == ["B-03"]


def test_preview_after_delivery_uses_updated_recordings(fresh_db):
    dbm, svc = fresh_db
    svc.seed_demo()
    svc.deliver("ADUB-1", _delivery())

    # A-01 及其串音链已由干净补录替换，再选它不产生任何段
    assert svc.preview_order(["A-01"]) == {"items": [], "count": 0, "segment_ids": []}
    # 单 2 尚未交付：B-S003 已由单 1 换成干净补录，链路随之终止，
    # 只牵连 B-S001 / B-S002
    out = svc.preview_order(["B-01"])
    assert [i["segment_id"] for i in out["items"]] == ["REC-B-S001", "REC-B-S002"]
    assert out["items"][1]["target_take_ids"] == ["B-02"]


def test_snapshot_sees_only_one_state_across_many_deliveries(fresh_db, monkeypatch):
    """预览读快照期间反复提交交付：预览结果只可能是交付前或交付后两种形态。"""
    dbm, svc = fresh_db
    svc.seed_demo()

    before = {
        "items": [
            {"id": "PREVIEW-REC-A-S001", "segment_id": "REC-A-S001", "character": "旁白",
             "line": "雨落了一整夜。", "target_take_ids": ["A-01"]},
            {"id": "PREVIEW-REC-A-S002", "segment_id": "REC-A-S002", "character": "阿澈",
             "line": "你听见了吗？", "target_take_ids": ["A-02"]},
            {"id": "PREVIEW-REC-A-S003", "segment_id": "REC-A-S003", "character": "沈姐",
             "line": "别回头。", "target_take_ids": ["A-03"]},
            {"id": "PREVIEW-REC-B-S003", "segment_id": "REC-B-S003", "character": "沈姐",
             "line": "把它烧了。", "target_take_ids": ["B-03"]},
        ],
        "count": 4,
        "segment_ids": ["REC-A-S001", "REC-A-S002", "REC-A-S003", "REC-B-S003"],
    }
    after = {"items": [], "count": 0, "segment_ids": []}

    delivered = {"done": False}
    real_build = service.build_lines
    calls = {"n": 0}
    error = []

    def deliver_in_thread():
        try:
            svc.deliver("ADUB-1", _delivery())
            delivered["done"] = True
        except BaseException as exc:   # surfaced below
            error.append(exc)

    def slow_build(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            # 另一条连接/线程在预览快照仍打开时提交交付
            t = threading.Thread(target=deliver_in_thread, name="deliver-worker")
            t.start()
            t.join(10)
            assert not t.is_alive()
        return real_build(*args, **kwargs)

    monkeypatch.setattr(service, "build_lines", slow_build)
    assert svc.preview_order(["A-01"]) == before
    assert svc.preview_order(["A-01"]) == after
