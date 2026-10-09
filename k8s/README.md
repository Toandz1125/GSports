# Triển khai GSports lên CMC CKE

Luồng vào: Internet -> EIP -> Check Point -> Private ELB -> ingress-nginx -> `gsports-web` (daphne :8000) -> RDS PostgreSQL / Redis.

## Thành phần

| File | Nội dung |
|---|---|
| `00-namespace.yaml` | Namespace `gsports` |
| `01-configmap.yaml` | Cấu hình không nhạy cảm (domain, DB host...) |
| `02-secret.example.yaml` | Mẫu Secret; bản thật `02-secret.yaml` không commit |
| `10-job-migrate.yaml` | `manage.py migrate`, chạy trước mỗi lần rollout |
| `20-deployment.yaml` | Web: 2 replica, probe `/healthz` + `/readyz`, trải theo AZ |
| `21-service.yaml` | ClusterIP |
| `22-ingress.yaml` | Ingress nginx, TLS, timeout cho WebSocket |
| `30-hpa.yaml` | HPA 2-6 pod, CPU 70% |
| `31-pdb.yaml` | Luôn giữ ≥1 pod |
| `40-networkpolicy.yaml` | Default deny; chỉ mở ingress-nginx -> web, DNS, DB/Redis, HTTPS ra ngoài |
| `50-cronjob-cancel-bookings.yaml` | Huỷ booking quá hạn mỗi 2 phút |

## Health endpoint

- `/healthz`: liveness, chỉ kiểm tra process.
- `/readyz`: readiness, kiểm tra kết nối PostgreSQL. Redis không nằm trong readiness: Redis lỗi chỉ làm hỏng chat, không được rút cả site khỏi ELB.

Hai endpoint xử lý trong `apps/core/health.py` (middleware đầu tiên) nên không bị `ALLOWED_HOSTS` chặn khi kubelet gọi bằng IP pod.

## Chuẩn bị một lần

1. **Build & push image** (máy có Docker):
   ```bash
   docker build -t <registry>/<project>/gsports:<tag> .
   docker push <registry>/<project>/gsports:<tag>
   ```
2. **Secret kéo image** từ CMC Container Registry:
   ```bash
   kubectl create namespace gsports
   kubectl -n gsports create secret docker-registry cmc-registry \
     --docker-server=<registry> --docker-username=<user> --docker-password=<token>
   ```
3. **ingress-nginx**: cài vào namespace `ingress-nginx`, Service type `LoadBalancer` với annotation **private ELB theo tài liệu CMC** (chưa xác nhận), NodePort cố định 30080/30443.
4. **TLS**: secret `gsports-tls` (cert-manager hoặc `kubectl create secret tls`).
5. Sửa các dòng `TODO` trong `01-configmap.yaml`, `22-ingress.yaml`; tạo `02-secret.yaml` từ file mẫu.

## Deploy / rollback

```bash
scripts/deploy.sh <registry>/<project>/gsports:<tag>
kubectl -n gsports rollout undo deployment/gsports-web      # quay về bản trước
```

Lưu ý: migration không tự rollback. Trước khi deploy một migration phá vỡ schema, backup/snapshot RDS.

## Kiểm tra nhanh

```bash
kubectl -n gsports get pods -o wide                 # pod nằm ở các node/AZ khác nhau
kubectl -n gsports exec deploy/gsports-web -- python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/readyz').read())"
kubectl top pods -n gsports                         # metrics-server có dữ liệu thì HPA mới chạy
```

## Điều kiện phải xác nhận trên CKE

- CNI hỗ trợ NetworkPolicy. Nếu không, `40-networkpolicy.yaml` không có tác dụng: phải ghi limitation.
- Node có label `topology.kubernetes.io/zone`. Nếu không, gắn tay theo AZ.
- Namespace của ingress-nginx có label `kubernetes.io/metadata.name: ingress-nginx` (K8s ≥1.21 tự gắn).
- Ảnh upload: khi `USE_S3_MEDIA=False`, ảnh lưu trong container. Ảnh sẽ mất khi pod bị tạo lại và không đồng bộ giữa các pod. Phải bật S3 trước khi demo nhiều replica.
