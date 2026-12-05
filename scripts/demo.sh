#!/usr/bin/env bash
# 现场演示：跑完整套补录流程。用法: ./scripts/demo.sh [BASE_URL]
set -euo pipefail
BASE=${1:-http://localhost:8000}
jq_get() { python3 -c 'import json,sys;d=json.load(sys.stdin);print(json.dumps(d,ensure_ascii=False))'; }

echo "== 1. 重置演示场景 =="
curl -sf -X POST "$BASE/demo/seed" | jq_get
echo
echo "== 2. 选中 A-01，预测牵连段 =="
curl -sf -X POST "$BASE/orders/preview" -H 'content-type: application/json' \
  -d '{"selected_take_ids":["A-01"]}' \
  | python3 -c 'import json,sys;d=json.load(sys.stdin); [print(i["segment_id"],i["character"],i["line"],i["target_take_ids"]) for i in d["items"]]'
echo
echo "== 3. 单 1 只交第一段（未齐）=="
curl -s -o /tmp/adub-partial.json -w 'HTTP %{http_code}\n' -X POST "$BASE/orders/ADUB-1/deliver" \
  -H 'content-type: application/json' \
  -d '{"items":[{"item_id":"ADUB-1-REC-A-S001","delivered_take_id":"D-A01"}]}'
python3 - <<'PY'
import json
d = json.load(open("/tmp/adub-partial.json"))["detail"]
print("committed:", d["committed"], "delivery list unchanged:", d["delivery_list_unchanged"])
print("missing:", d["missing"])
PY
echo
echo "== 4. 单 1 交齐 =="
curl -s -o /tmp/adub-full.json -w 'HTTP %{http_code}\n' -X POST "$BASE/orders/ADUB-1/deliver" \
  -H 'content-type: application/json' \
  -d '{"items":[
    {"item_id":"ADUB-1-REC-A-S001","delivered_take_id":"D-A01"},
    {"item_id":"ADUB-1-REC-A-S002","delivered_take_id":"D-A02"},
    {"item_id":"ADUB-1-REC-A-S003","delivered_take_id":"D-A03"},
    {"item_id":"ADUB-1-REC-B-S003","delivered_take_id":"D-B03"}]}'
python3 -c 'import json;d=json.load(open("/tmp/adub-full.json"));print("status:",d["status"],"items:",[i["segment_id"] for i in d["items"]])'
echo
echo "== 5. 单 2 按当前清单重核（已被单 1 换掉的不再重录）=="
curl -sf -X POST "$BASE/orders/ADUB-2/recheck" \
  | python3 -c 'import json,sys;d=json.load(sys.stdin);print("required:",[i["segment_id"] for i in d["required"]]);print("skipped:",d["skipped_already_replaced"])'
echo
echo "== 6. 单 2 交齐（交付里残留旧条目也会被忽略）=="
curl -s -o /tmp/adub-2.json -w 'HTTP %{http_code}\n' -X POST "$BASE/orders/ADUB-2/deliver" \
  -H 'content-type: application/json' \
  -d '{"items":[
    {"item_id":"ADUB-2-REC-A-S002","delivered_take_id":"D-A02"},
    {"item_id":"ADUB-2-REC-A-S003","delivered_take_id":"D-A03"},
    {"item_id":"ADUB-2-REC-B-S003","delivered_take_id":"D-B03"},
    {"item_id":"ADUB-2-REC-B-S001","delivered_take_id":"D-B01"},
    {"item_id":"ADUB-2-REC-B-S002","delivered_take_id":"D-B02"}]}'
python3 -c 'import json;d=json.load(open("/tmp/adub-2.json"));print("status:",d["status"],"ignored:",d["ignored_already_replaced"])'
echo
echo "== 7. 各段最终采用录音 =="
for r in REC-A REC-B; do
  curl -sf "$BASE/recordings/$r" \
    | python3 -c 'import json,sys;d=json.load(sys.stdin);[print(s["id"],s["character"],s["line"],"->",s["current_take_id"]) for s in d["segments"]]'
done
