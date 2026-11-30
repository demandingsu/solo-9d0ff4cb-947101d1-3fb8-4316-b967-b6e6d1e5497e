#!/usr/bin/env bash
# 陶壶配盖 API 端到端演示：从建批、录入、配盖查询到试合/试不合登记。
# 用法：BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
BATCH="demo-$(date +%H%M%S)"
j() { python3 -m json.tool; }

echo "== 1. 新建批次 $BATCH =="
curl -sS -X POST "$BASE_URL/batches" \
  -H 'Content-Type: application/json' \
  -d "{\"batch_no\":\"$BATCH\",\"note\":\"师傅演示批\"}" | j

echo "== 2. 录入 3 个壶身（可接受盖口径范围） =="
for body in 'B1 8.0 9.0' 'B2 8.0 8.2' 'B3 8.8 9.2'; do
  set -- $body
  curl -sS -X POST "$BASE_URL/batches/$BATCH/bodies" -H 'Content-Type: application/json' \
    -d "{\"piece_no\":\"$1\",\"min_caliber\":$2,\"max_caliber\":$3}" | j
done

echo "== 3. 录入 3 个盖（实测口径） =="
for lid in 'L1 8.1' 'L2 8.9' 'L3 8.15'; do
  set -- $lid
  curl -sS -X POST "$BASE_URL/batches/$BATCH/lids" -H 'Content-Type: application/json' \
    -d "{\"piece_no\":\"$1\",\"caliber\":$2}" | j
done

echo "== 4. 查询余件最多套数与配对（最大二分匹配，期望 3 套） =="
curl -sS "$BASE_URL/batches/$BATCH/matching" | j

echo "== 5. 试不合：B2-L3 排除，两件仍可各自另配 =="
curl -sS -X POST "$BASE_URL/batches/$BATCH/attempts" -H 'Content-Type: application/json' \
  -d '{"body_piece_no":"B2","lid_piece_no":"L3","fit_ok":false}' | j

echo "== 6. 试合但会降低最大套数：B1-L1 应被 409 拒绝（B2 将无盖可配） =="
curl -sS -X POST "$BASE_URL/batches/$BATCH/attempts" -H 'Content-Type: application/json' \
  -d '{"body_piece_no":"B1","lid_piece_no":"L1","fit_ok":true}' | j || true

echo "== 7. 试合合法配对：B2-L1 登记成套 =="
curl -sS -X POST "$BASE_URL/batches/$BATCH/attempts" -H 'Content-Type: application/json' \
  -d '{"body_piece_no":"B2","lid_piece_no":"L1","fit_ok":true}' | j

echo "== 8. 口径不合的回报被拒绝：B3-L1（且 L1 已成套） =="
curl -sS -X POST "$BASE_URL/batches/$BATCH/attempts" -H 'Content-Type: application/json' \
  -d '{"body_piece_no":"B3","lid_piece_no":"L1","fit_ok":true}' | j || true

echo "== 9. 旧单回报（expected_version=1）：按最新状态判定并标记 version_stale =="
curl -sS -X POST "$BASE_URL/batches/$BATCH/attempts" -H 'Content-Type: application/json' \
  -d '{"body_piece_no":"B3","lid_piece_no":"L2","fit_ok":true,"expected_version":1}' | j

echo "== 10. 最终配盖状态与回报流水 =="
curl -sS "$BASE_URL/batches/$BATCH/matching" | j
curl -sS "$BASE_URL/batches/$BATCH/attempts" | j

echo "演示批次号: $BATCH"
