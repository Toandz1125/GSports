#!/usr/bin/env bash
# Gỡ toàn bộ GSports khỏi cluster (namespace gsports). Không đụng tới RDS/Redis/Object Storage.
set -euo pipefail

read -r -p "Xoá namespace gsports và mọi tài nguyên trong đó? Gõ 'gsports' để xác nhận: " answer
[[ "${answer}" == "gsports" ]] || { echo "Huỷ."; exit 1; }

kubectl delete namespace gsports --wait=true
