# Neuronix Platform (Tiếng Việt)

Nền tảng tự vận hành (self-hosted) để lưu trữ và phục vụ (serving) các mô hình AI. Nền tảng đăng ký model, lưu artifact trên S3/MinIO, triển khai model bằng vLLM, SGLang hoặc Triton lên các cụm GPU Kubernetes/RKE2, và cung cấp một API thống nhất tương thích OpenAI. Chuyển sang một cụm mới chỉ cần thay đổi cấu hình, không sửa code.

> Phần kiến trúc, ADR và API contract được giữ bằng **tiếng Anh**. Bản này chỉ mô tả dự án và cách chạy. Bản tiếng Anh: [README.md](README.md).

## Trạng thái

**Phase 1 (Foundation) đã triển khai, đang chờ review.** API quản trị và gateway suy luận mới là bộ khung (health, readiness, metrics, xử lý lỗi). Quản lý model bắt đầu ở Phase 2. Xem [lộ trình](docs/roadmap.md).

## Ý tưởng chính

- **Một package, một image, nhiều vai trò:** `api` (quản trị), `gateway` (suy luận, tương thích OpenAI), `worker` (controller triển khai và job nền). Không tách microservice sớm.
- **PostgreSQL là nguồn dữ liệu gốc.** Redis chỉ giữ rate limit và cache. Weights nằm trên S3/MinIO, tải lên trực tiếp qua presigned URL.
- **Triển khai theo kiểu khai báo (declarative):** controller liên tục đưa trạng thái thực tế trên cụm về đúng trạng thái mong muốn.
- **Cấu hình thay cho code:** mọi thông số riêng của một cụm (namespace, loại GPU, storage class, ingress...) nằm trong một file `ClusterProfile`. Secret chỉ lưu dạng tham chiếu (`env://`, `file://`, `k8s-secret://`), không bao giờ commit giá trị thật.
- **Phát triển không cần GPU:** có runtime giả lập (`mock`) và cụm kind với GPU giả.

## Chạy nhanh (Linux, macOS, hoặc Windows với WSL2)

```bash
make setup        # kiểm tra công cụ, cài dependency, tạo .env
make check        # lint + kiểm tra ranh giới kiến trúc + mypy + unit test (không cần Docker/GPU)
make up           # build image và chạy postgres, redis, s3, migrate, api, gateway, worker

curl localhost:8000/health        # API quản trị
curl localhost:8080/health        # gateway suy luận
curl localhost:8000/ready         # các dependency đã sẵn sàng chưa?
make down
```

**Windows:** dùng Docker Desktop với backend WSL2 và clone repo **bên trong WSL** (ví dụ `~/src`) để nhanh hơn nhiều so với `/mnt/c`. Chi tiết: [docs/development/local-environment.md](docs/development/local-environment.md).

Các lệnh khác: `make help`. Integration test (cần Docker): `make test-integration`.

## Cấu trúc thư mục

```text
src/neuronix/   package Python duy nhất (api, gateway, worker, ...)
configs/        cấu hình theo lớp và cluster profile (chỉ placeholder, không có secret)
deploy/         Dockerfile và Docker Compose (Helm chart sẽ có ở Phase 4)
tests/          unit (không cần mạng), integration (testcontainers), contract, e2e (sau này)
docs/           kiến trúc, ADR, API contract, hướng dẫn triển khai và phát triển
```

## Giấy phép

Apache-2.0. Xem [LICENSE](LICENSE).
