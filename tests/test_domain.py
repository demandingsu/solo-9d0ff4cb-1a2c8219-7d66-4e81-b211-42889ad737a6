import pytest
from fastapi import HTTPException

from app import service
from app.schemas import DeliveryIn, DeliveryItemIn


def _D(*pairs):
    return DeliveryIn(items=[DeliveryItemIn(item_id=i, delivered_take_id=t) for i, t in pairs])


def test_bleed_chain_crosses_recording_boundary(fresh_db):
    db, svc = fresh_db
    svc.seed_demo()
    # A-01 -> A-S002 (A-02) -> A-S003 (A-03) -> B-S003 (B-03)
    plan = svc.plan_replacements(["A-01"])
    assert set(plan) == {"REC-A-S001", "REC-A-S002", "REC-A-S003", "REC-B-S003"}
    assert plan["REC-A-S001"] == {"A-01"}
    assert plan["REC-A-S002"] == {"A-02"}
    assert plan["REC-A-S003"] == {"A-03"}
    assert plan["REC-B-S003"] == {"B-03"}


def test_bleed_cycle_terminates(fresh_db):
    db, svc = fresh_db
    svc.seed_demo()
    # 人为制造环：A-01 串进 S002，A-02 又串回 S001
    with db.tx() as conn:
        conn.execute("DELETE FROM bleeding WHERE segment_id=? AND source_take_id=?",
                     ("REC-A-S001", "A-01"))   # 去掉自环，换成 A-01<->A-02 的环
        conn.execute("INSERT INTO bleeding(segment_id, source_take_id) VALUES (?,?)",
                     ("REC-A-S001", "A-02"))
    plan = svc.plan_replacements(["A-01"])
    assert "REC-A-S001" in plan and "REC-A-S002" in plan
    assert plan["REC-A-S001"] == {"A-01"}
    assert plan["REC-A-S002"] == {"A-02"}


def test_order_lists_character_and_line_in_both_orders(fresh_db):
    db, svc = fresh_db
    seed = svc.seed_demo()
    assert seed["overlap_segments"] == ["REC-A-S002", "REC-A-S003", "REC-B-S003"]
    o1 = svc.order_detail("ADUB-1")
    o2 = svc.order_detail("ADUB-2")
    assert [i["character"] for i in o1["items"]] == ["旁白", "阿澈", "沈姐", "沈姐"]
    assert o1["items"][0]["line"] == "雨落了一整夜。"
    assert {i["segment_id"] for i in o1["items"]} == {
        "REC-A-S001", "REC-A-S002", "REC-A-S003", "REC-B-S003"}
    assert "REC-B-S001" in {i["segment_id"] for i in o2["items"]}


def test_incomplete_delivery_keeps_list_and_reports_missing(fresh_db):
    db, svc = fresh_db
    svc.seed_demo()
    before = svc.order_detail("ADUB-1")
    with pytest.raises(HTTPException) as ei:
        svc.deliver("ADUB-1", _D(("ADUB-1-REC-A-S001", "D-A01")))
    assert ei.value.status_code == 409
    detail = ei.value.detail
    assert detail["committed"] is False
    assert detail["delivery_list_unchanged"] is True
    assert set(detail["missing"]) == {
        "ADUB-1-REC-A-S002", "ADUB-1-REC-A-S003", "ADUB-1-REC-B-S003"}
    after = svc.order_detail("ADUB-1")
    assert after["status"] == "recording"
    assert after["missing"] == before["missing"]
    # 录音档案没有被改动
    rec = svc.recording_detail("REC-A")
    assert rec["segments"][0]["current_take_id"] == "A-01"


def test_complete_delivery_updates_all_segments_at_once(fresh_db):
    db, svc = fresh_db
    svc.seed_demo()
    out = svc.deliver("ADUB-1", _D(
        ("ADUB-1-REC-A-S001", "D-A01"), ("ADUB-1-REC-A-S002", "D-A02"),
        ("ADUB-1-REC-A-S003", "D-A03"), ("ADUB-1-REC-B-S003", "D-B03")))
    assert out["status"] == "delivered" and out["missing"] == []
    segs = {s["id"]: s for s in svc.recording_detail("REC-A")["segments"]}
    assert segs["REC-A-S001"]["current_take_id"] == "D-A01"
    assert segs["REC-A-S002"]["current_take_id"] == "D-A02"
    assert segs["REC-A-S003"]["current_take_id"] == "D-A03"
    b3 = {s["id"]: s for s in svc.recording_detail("REC-B")["segments"]}["REC-B-S003"]
    assert b3["current_take_id"] == "D-B03"


def test_validation_rejects_wrong_segment_unclean_and_duplicate(fresh_db):
    db, svc = fresh_db
    svc.seed_demo()
    # 文件属于别的段
    with pytest.raises(HTTPException) as ei:
        svc.deliver("ADUB-1", _D(("ADUB-1-REC-A-S001", "D-A02")))
    assert ei.value.status_code == 422
    # 未标记干净：登记一条普通原录音当作交付
    svc.add_take(type("T", (), {"id": "X-01", "segment_id": "REC-A-S001", "label": "", "is_clean": False})())
    with pytest.raises(HTTPException) as ei2:
        svc.deliver("ADUB-1", _D(("ADUB-1-REC-A-S001", "X-01"),
                                 ("ADUB-1-REC-A-S002", "D-A02"),
                                 ("ADUB-1-REC-A-S003", "D-A03"),
                                 ("ADUB-1-REC-B-S003", "D-B03")))
    assert ei2.value.status_code == 422
    # 同一文件交两份
    with pytest.raises(HTTPException) as ei3:
        svc.deliver("ADUB-1", _D(("ADUB-1-REC-A-S001", "D-A01"),
                                 ("ADUB-1-REC-A-S002", "D-A01"),
                                 ("ADUB-1-REC-A-S003", "D-A03"),
                                 ("ADUB-1-REC-B-S003", "D-B03")))
    assert ei3.value.status_code == 422


def test_two_orders_interleave_and_second_only_needs_rest(fresh_db):
    db, svc = fresh_db
    svc.seed_demo()
    # 先交单 1
    svc.deliver("ADUB-1", _D(("ADUB-1-REC-A-S001", "D-A01"),
                             ("ADUB-1-REC-A-S002", "D-A02"),
                             ("ADUB-1-REC-A-S003", "D-A03"),
                             ("ADUB-1-REC-B-S003", "D-B03")))
    # 单 2 按当前清单重核：3 段已被单 1 换掉，只剩 B-S001 / B-S002
    rc = svc.recheck_order("ADUB-2")
    assert [i["segment_id"] for i in rc["required"]] == ["REC-B-S001", "REC-B-S002"]
    assert set(rc["skipped_already_replaced"]) == {
        "ADUB-2-REC-A-S002", "ADUB-2-REC-A-S003", "ADUB-2-REC-B-S003"}
    # 即使交付里仍带着旧条目，也能在齐项后成功，且旧条目被忽略
    out = svc.deliver("ADUB-2", _D(("ADUB-2-REC-A-S002", "D-A02"),
                                   ("ADUB-2-REC-A-S003", "D-A03"),
                                   ("ADUB-2-REC-B-S003", "D-B03"),
                                   ("ADUB-2-REC-B-S001", "D-B01"),
                                    ("ADUB-2-REC-B-S002", "D-B02")))
    assert out["status"] == "delivered"
    assert out["ignored_already_replaced"] == [
        "ADUB-2-REC-A-S002", "ADUB-2-REC-A-S003", "ADUB-2-REC-B-S003"]
    # 单 2 的最终清单标出真正交付 / 已无须重录的段
    o2 = svc.order_detail("ADUB-2")
    states = {i["segment_id"]: i["state"] for i in o2["items"]}
    assert states["REC-B-S001"] == "delivered"
    assert states["REC-B-S002"] == "delivered"
    assert states["REC-A-S002"] == "superseded"
    assert states["REC-A-S003"] == "superseded"
    assert states["REC-B-S003"] == "superseded"
    assert o2["missing"] == []


def test_second_delivery_missing_items_still_untouched(fresh_db):
    db, svc = fresh_db
    svc.seed_demo()
    svc.deliver("ADUB-1", _D(("ADUB-1-REC-A-S001", "D-A01"),
                             ("ADUB-1-REC-A-S002", "D-A02"),
                             ("ADUB-1-REC-A-S003", "D-A03"),
                             ("ADUB-1-REC-B-S003", "D-B03")))
    with pytest.raises(HTTPException) as ei:
        svc.deliver("ADUB-2", _D(("ADUB-2-REC-B-S001", "D-B01")))
    assert ei.value.status_code == 409
    assert ei.value.detail["missing"] == ["ADUB-2-REC-B-S002"]
    # 已交付的单不受影响
    assert svc.order_detail("ADUB-1")["status"] == "delivered"


def test_delivered_order_cannot_deliver_again(fresh_db):
    db, svc = fresh_db
    svc.seed_demo()
    svc.deliver("ADUB-1", _D(("ADUB-1-REC-A-S001", "D-A01"),
                             ("ADUB-1-REC-A-S002", "D-A02"),
                             ("ADUB-1-REC-A-S003", "D-A03"),
                             ("ADUB-1-REC-B-S003", "D-B03")))
    with pytest.raises(HTTPException) as ei:
        svc.deliver("ADUB-1", _D())
    assert ei.value.status_code == 409


def test_new_redub_can_be_registered_mid_order(fresh_db):
    db, svc = fresh_db
    svc.seed_demo()
    svc.add_take(type("T", (), {"id": "D-A01-v2", "segment_id": "REC-A-S001",
                                "label": "重录 v2", "is_clean": False})())
    svc.patch_take("D-A01-v2", type("P", (), {"label": None, "is_clean": True})())
    out = svc.deliver("ADUB-1", _D(("ADUB-1-REC-A-S001", "D-A01-v2"),
                                   ("ADUB-1-REC-A-S002", "D-A02"),
                                   ("ADUB-1-REC-A-S003", "D-A03"),
                                   ("ADUB-1-REC-B-S003", "D-B03")))
    assert out["status"] == "delivered"
    assert svc.recording_detail("REC-A")["segments"][0]["current_take_id"] == "D-A01-v2"


def test_selecting_already_clean_redub_creates_nothing(fresh_db):
    db, svc = fresh_db
    svc.seed_demo()
    # 先正常交付 A-01 所在段，让 D-A01 成为当前干净录音
    svc.deliver("ADUB-1", _D(("ADUB-1-REC-A-S001", "D-A01"),
                             ("ADUB-1-REC-A-S002", "D-A02"),
                             ("ADUB-1-REC-A-S003", "D-A03"),
                             ("ADUB-1-REC-B-S003", "D-B03")))
    plan = svc.plan_replacements(["D-A01"])
    assert plan == {}
    rc = svc.recheck_order("ADUB-1")
    assert rc["required"] == []
    # 再选原 A-01 也不应产生新条目
    assert svc.plan_replacements(["A-01"]) == {}


def test_cross_recording_bleed_only_propagates_to_imported_target(fresh_db):
    db, svc = fresh_db
    svc.seed_demo()
    # A-03 是 REC-A 的旧声，串进 REC-B-S003；选中 A-03 只应牵连到 B 的这一段
    plan = svc.plan_replacements(["A-03"])
    assert set(plan) == {"REC-A-S003", "REC-B-S003"}


def test_no_partial_commit_when_later_item_is_bad(fresh_db):
    """交齐的请求里只要有一个坏文件，整单都不能提交（不能先写前面的条目）。"""
    db, svc = fresh_db
    svc.seed_demo()
    with pytest.raises(HTTPException) as ei:
        svc.deliver("ADUB-1", _D(("ADUB-1-REC-A-S001", "D-A01"),
                                 ("ADUB-1-REC-A-S002", "D-A02"),
                                 ("ADUB-1-REC-A-S003", "D-A03"),
                                 ("ADUB-1-REC-B-S003", "A-04")))   # A-04 属于别的段
    assert ei.value.status_code == 422
    rec = svc.recording_detail("REC-A")
    assert all(s["current_take_id"] != "D-A01" for s in rec["segments"])
    assert svc.order_detail("ADUB-1")["status"] == "recording"
