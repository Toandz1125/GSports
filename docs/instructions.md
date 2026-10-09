# Hướng dẫn Cài đặt & Vận hành (Windows, PowerShell)

Tài liệu này hướng dẫn cách thiết lập và chạy hệ thống **GSports** trên môi trường máy tính nội bộ (Local) sử dụng Windows và PowerShell. Triển khai lên Kubernetes (CMC CKE) xem [`k8s/README.md`](../k8s/README.md).

---

## 1. Yêu cầu Hệ thống (Prerequisites)

- **Python 3.12** (Khuyến nghị: Bản 3.12 hỗ trợ tốt thư viện `Pillow` trên Windows mà không cần biên dịch lại mã nguồn C).
- **Git** (Dùng để tải mã nguồn dự án).
- **PostgreSQL 16** đang chạy trên máy (`localhost:5432`). Chọn một trong hai cách:
  - Bộ cài Windows từ [postgresql.org/download/windows](https://www.postgresql.org/download/windows/) (đi kèm `psql` và pgAdmin).
  - Hoặc Docker: `docker run -d --name gsports-pg -e POSTGRES_PASSWORD=postgres -p 5432:5432 postgres:16`
- **Redis**: không bắt buộc khi chạy local. Để trống `REDIS_URL` thì chat dùng InMemory (đủ cho `runserver` một process).

---

## 2. Các bước Cài đặt (Quick Start)

### Bước 1: Tải mã nguồn và tạo thư mục cấu trúc

Mở PowerShell và chạy:
```powershell
git clone <your-repo-url>
cd GSports

# Tạo các thư mục lưu trữ tài nguyên tĩnh và media (nếu chưa có)
mkdir static 
mkdir static\css
mkdir static\js
mkdir static\img 
mkdir media
```

### Bước 2: Thiết lập Môi trường ảo (Virtual Environment)

Sử dụng môi trường ảo giúp tách biệt các thư viện của dự án với các phần mềm khác trên máy tính.

```powershell
py -3.12 -m venv gsports_env
.\gsports_env\Scripts\Activate
```

> [!NOTE]
> Nếu hệ thống chặn việc kích hoạt môi trường ảo (lỗi Execution Policy), hãy chạy lệnh sau một lần duy nhất rồi thử kích hoạt lại:
> ```powershell
> Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
> ```

### Bước 3: Cài đặt Thư viện phụ thuộc (Dependencies)

Cài đặt các gói phần mềm cần thiết từ tệp `requirements.txt`:

```powershell
python -m pip install --upgrade pip setuptools wheel
pip install -r requirements.txt
```

*(Lưu ý: Các thư viện chính bao gồm `Django`, `psycopg` (driver PostgreSQL), `channels`/`daphne`, `pillow`, `python-decouple` và `whitenoise`).*

### Bước 4: Tạo Database PostgreSQL

Tạo user và database `gsports` (mật khẩu ví dụ `gsports`, đổi tuỳ ý):

```powershell
psql -U postgres -h localhost -c "CREATE USER gsports WITH PASSWORD 'gsports';"
psql -U postgres -h localhost -c "CREATE DATABASE gsports OWNER gsports;"
```

*(Nếu dùng Docker và máy chưa có `psql`: thay `psql` bằng `docker exec -it gsports-pg psql`, bỏ `-h localhost`.)*

### Bước 5: Cấu hình biến môi trường (.env)

Mọi cấu hình (DB, SECRET_KEY, DEBUG...) đọc từ file `.env` ở thư mục gốc. File này đã nằm trong `.gitignore`, **không commit**.

```powershell
Copy-Item .env.example .env
```

Mở `.env` và chỉnh tối thiểu:

```ini
DEBUG=True
DB_NAME=gsports
DB_USER=gsports
DB_PASSWORD=gsports
DB_HOST=localhost
DB_PORT=5432
```

`SECRET_KEY` có thể để trống khi `DEBUG=True` (dùng khoá dev mặc định). Khi `DEBUG=False` bắt buộc phải đặt `SECRET_KEY`.

### Bước 6: Chạy Migrations (Khởi tạo cấu trúc bảng)

```powershell
python manage.py migrate
```

*(Chỉ chạy `makemigrations` khi bạn sửa model. Migration mới phải commit cùng thay đổi model.)*

### Bước 7: Đổ dữ liệu mẫu (Seed Data)

Dự án GSports có tích hợp sẵn lệnh tự động sinh ra dữ liệu mẫu thực tế (Users, Venues, Fields, Bookings, v.v.) để thuận tiện cho việc thiết kế giao diện và kiểm thử logic.

```powershell
# Cấu hình để PowerShell hiển thị đúng ngôn ngữ tiếng Việt (UTF-8) khi in log dữ liệu ra terminal
$env:PYTHONIOENCODING='utf-8'

# Chạy lệnh seed (dùng cờ --flush để xóa sạch dữ liệu cũ nếu muốn làm mới hoàn toàn)
python manage.py seed_data --flush
```

### Bước 8: Khởi chạy Máy chủ Phát triển (Development Server)

```powershell
python manage.py runserver
```

Mở trình duyệt và truy cập [http://127.0.0.1:8000/](http://127.0.0.1:8000/) để trải nghiệm hệ thống. Kiểm tra nhanh kết nối DB: [http://127.0.0.1:8000/readyz](http://127.0.0.1:8000/readyz) phải trả về `"database": "up"`.

---

## 3. Chuyển từ SQL Server (máy đã cài theo hướng dẫn cũ)

Dữ liệu cũ trong `GSportsDB` (SQL Server) **không tự chuyển sang**. Đây là dữ liệu dev nên không cần chuyển: làm Bước 4 → 7 ở trên để tạo DB PostgreSQL mới và seed lại. Sau đó có thể gỡ `mssql-django`/`pyodbc` khỏi môi trường ảo:

```powershell
pip uninstall -y mssql-django pyodbc
pip install -r requirements.txt
```

---

## 4. Các Lệnh Thông dụng Khác

```powershell
# Thoát khỏi môi trường ảo (Virtual Environment)
deactivate

# Tạo tài khoản Admin quản trị thủ công (trong trường hợp bạn không chạy seed_data)
python manage.py createsuperuser

# Chạy các ca kiểm thử tự động (Unit Tests) khi cần (dùng SQLite, không cần PostgreSQL)
python manage.py test

# Huỷ các booking PENDING đã quá hạn giữ chỗ (trên K8s chạy tự động bằng CronJob)
python manage.py cancel_expired_bookings
```
