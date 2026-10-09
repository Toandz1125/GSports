#!/usr/bin/env bash
# Deploy GSports lên CKE theo thứ tự: namespace/config -> migrate -> web -> phụ trợ.
# Chạy từ Bastion (kubectl đã trỏ vào cluster). Dùng: scripts/deploy.sh <image:tag>
set -euo pipefail

IMAGE="${1:?Dùng: scripts/deploy.sh <registry>/<project>/gsports:<tag>}"
K8S_DIR="$(cd "$(dirname "$0")/../k8s" && pwd)"
NS=gsports

render() {
  sed "s#IMAGE_PLACEHOLDER#${IMAGE}#g" "$1"
}

if [[ ! -f "${K8S_DIR}/02-secret.yaml" ]]; then
  echo "Thiếu k8s/02-secret.yaml (copy từ 02-secret.example.yaml và điền giá trị thật)." >&2
  exit 1
fi

kubectl apply -f "${K8S_DIR}/00-namespace.yaml"
kubectl apply -f "${K8S_DIR}/01-configmap.yaml"
kubectl apply -f "${K8S_DIR}/02-secret.yaml"
kubectl apply -f "${K8S_DIR}/40-networkpolicy.yaml"

echo "==> Migrate"
kubectl -n "${NS}" delete job gsports-migrate --ignore-not-found
render "${K8S_DIR}/10-job-migrate.yaml" | kubectl apply -f -
kubectl -n "${NS}" wait --for=condition=complete job/gsports-migrate --timeout=300s

echo "==> Web"
render "${K8S_DIR}/20-deployment.yaml" | kubectl apply -f -
kubectl apply -f "${K8S_DIR}/21-service.yaml"
kubectl apply -f "${K8S_DIR}/22-ingress.yaml"
kubectl apply -f "${K8S_DIR}/30-hpa.yaml"
kubectl apply -f "${K8S_DIR}/31-pdb.yaml"
render "${K8S_DIR}/50-cronjob-cancel-bookings.yaml" | kubectl apply -f -

kubectl -n "${NS}" rollout status deployment/gsports-web --timeout=300s
kubectl -n "${NS}" get pods -o wide
