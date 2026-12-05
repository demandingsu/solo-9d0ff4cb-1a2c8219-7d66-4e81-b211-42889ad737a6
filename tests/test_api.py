import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client(fresh_db):
    with TestClient(app) as c:
        c.post("/demo/seed")
        yield c


def test_docs_and_openapi(client):
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    assert "/orders/{order_id}/deliver" in spec["paths"]


def test_full_http_demo(client):
    o1 = client.get("/orders/ADUB-1").json()
    assert o1["status"] == "recording"
    assert {i["segment_id"] for i in o1["items"]} == {
        "REC-A-S001", "REC-A-S002", "REC-A-S003", "REC-B-S003"}

    # 交一半：409，清单不动
    r = client.post("/orders/ADUB-1/deliver", json={"items": [
        {"item_id": "ADUB-1-REC-A-S001", "delivered_take_id": "D-A01"}]})
    assert r.status_code == 409
    body = r.json()["detail"]
    assert body["delivery_list_unchanged"] is True
    assert body["missing"] == [
        "ADUB-1-REC-A-S002", "ADUB-1-REC-A-S003", "ADUB-1-REC-B-S003"]
    assert client.get("/orders/ADUB-1").json()["status"] == "recording"

    # 交齐
    r = client.post("/orders/ADUB-1/deliver", json={"items": [
        {"item_id": "ADUB-1-REC-A-S001", "delivered_take_id": "D-A01"},
        {"item_id": "ADUB-1-REC-A-S002", "delivered_take_id": "D-A02"},
        {"item_id": "ADUB-1-REC-A-S003", "delivered_take_id": "D-A03"},
        {"item_id": "ADUB-1-REC-B-S003", "delivered_take_id": "D-B03"}]})
    assert r.status_code == 200
    assert r.json()["status"] == "delivered"

    # 单 2 重核：只剩两段
    rc = client.post("/orders/ADUB-2/recheck").json()
    assert [x["segment_id"] for x in rc["required"]] == ["REC-B-S001", "REC-B-S002"]

    r = client.post("/orders/ADUB-2/deliver", json={"items": [
        {"item_id": "ADUB-2-REC-B-S001", "delivered_take_id": "D-B01"},
        {"item_id": "ADUB-2-REC-B-S002", "delivered_take_id": "D-B02"}]})
    assert r.status_code == 200

    # CSV 可导出
    r = client.get("/orders/ADUB-2/csv")
    assert r.status_code == 200 and "REC-B-S001" in r.text
    assert "superseded" in r.text and "delivered" in r.text


def test_wrong_take_segment_rejected_via_http(client):
    r = client.post("/orders/ADUB-1/deliver", json={"items": [
        {"item_id": "ADUB-1-REC-A-S001", "delivered_take_id": "D-A02"}]})
    assert r.status_code == 422
    assert r.json()["detail"]["problems"]


def test_import_recording_endpoint(client):
    payload = {
        "recording": {"id": "REC-C", "title": "测试", "characters": ["甲"]},
        "segments": [{"seq": 1, "character": "甲", "line": "一", "takes": ["C-01"]},
                     {"seq": 2, "character": "甲", "line": "二", "takes": ["C-02"]}],
        "bleeding": [{"segment_id": "REC-C-S002", "source_take_id": "C-01"}],
    }
    r = client.post("/recordings", json=payload)
    assert r.status_code == 200
    assert r.json()["segments"][1]["bleeding"] == ["C-01"]
