<div align="center">

# Conflict-Roi Agent Harness (`conflict_roi`)

**Hệ thống điều phối AI Agent tự chủ (Autonomous AI Agent Harness)**  
**VNPT AI Hackathon 2026 — Sovereign Intelligence, NOW! · Track 2: The Builder**

[![Version](https://img.shields.io/badge/Release-v3.3.2-0969da?style=for-the-badge)](https://github.com/QCuong-SW/agent-harness-vnpt-hackathon/releases/tag/v3.3.2)
[![Python](https://img.shields.io/badge/Python-3.12-3776ab?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Harbor](https://img.shields.io/badge/Harbor-0.27.0-1f883d?style=for-the-badge)](https://github.com/laude-institute/harbor)
[![Docker](https://img.shields.io/badge/Docker-linux%2Famd64-2496ed?style=for-the-badge&logo=docker&logoColor=white)](https://www.docker.com/)
[![Tests](https://img.shields.io/badge/Tests-96%20Passed-2da44e?style=for-the-badge)](#6-kiểm-định-chất-lượng--bảo-mật)
[![Clean-Room](https://img.shields.io/badge/Clean--Room-100%25%20Zero%20Hardcode-8250df?style=for-the-badge)](#2-cảnh-báo--quy-tắc-tuân-thủ)

*Đội thi: **`conflict rồi`** (Solo) · Tác giả & Chủ sở hữu mã nguồn: **Quang Cường***

</div>

---

## 1. Mô tả dự án

**`conflict_roi`** là một **AI Agent Harness tổng quát (general-purpose, clean-room 100%)** được xây dựng từ đầu trên nền tảng `harbor==0.27.0` (`BaseAgent`) cho **VNPT AI Hackathon 2026 — Track 2: The Builder**.

Thay vì viết kịch bản giải riêng cho từng bài toán, `conflict_roi` đóng vai trò bộ não điều phối 3 mô hình chính thức của VNPT AI (`v-flash`, `v-swift`, `v-pro`) để tự động khảo sát, lập luận, viết mã thực thi và kiểm toán kết quả trong các môi trường container Docker cô lập hoàn toàn, phủ trọn cả 3 chế độ tương tác doanh nghiệp (`d1` – `d6`):

- **CLI / File / Web nội bộ (`cli_web`):** Tự động xử lý chứng từ Excel (`.xlsx`), bảng tính CSV, báo cáo Word (`.docx`), slide (`.pptx`), email (`.eml`), hóa đơn XML, tài liệu PDF văn bản & PDF scan, log nén `.gz`, giải mã bảng mã tiếng Việt cũ (`TCVN3` / `UTF-8 NFC`), truy vấn SQLite và tương tác với các cổng web / hệ thống mail nội bộ.
- **HTTP Virtual Desktop GUI (`http_gui`):** Quan sát và thao tác hoàn toàn qua ảnh chụp màn hình + chuột/bàn phím trên giao diện trình duyệt ảo (`http://gui.local:8000`, `1280×720`) với lưới tọa độ pixel, phóng đại vùng crop và phát hiện đứng hình 0-token.
- **X11 Shared Display GUI (`x11_gui`):** Tương tác phần mềm desktop Linux qua `DISPLAY=:99` (`1280×800`, `xdotool` + `xclip` hỗ trợ gõ tiếng Việt Unicode chuẩn dấu).

---

## 2. Cảnh báo & Quy tắc tuân thủ

> [!WARNING]
> **Phạm vi phiên bản & Cuộc thi:** Kho mã nguồn này được thiết kế **duy nhất cho VNPT AI Hackathon 2026 — Track 2 (The Builder)** sử dụng `harbor==0.27.0` và AI Gateway VNPT AI (`v-flash`, `v-swift`, `v-pro`). **Không** tương thích với đề thi mùa 2025 (RAG trắc nghiệm CSV).

> [!CAUTION]
> **Bảo mật API Key & Không cam kết bí mật:**
> - **Tuyệt đối không** đưa tệp `.env.team`, khóa `VNPTAI_API_KEY`, tệp log chứa header xác thực hoặc gói bài nộp `batch_*.zip` vào Git hay Docker build context.
> - Harness đọc động toàn bộ kết nối từ `self.model_connection` và biến môi trường `VNPTAI_MODELS` — **không hardcode** URL gateway, API key hay tên model.

> [!IMPORTANT]
> **Các ràng buộc sống còn của môi trường Sandbox Vòng 2 (Private Test):**
> 1. **Độc lập thứ tự `VNPTAI_MODELS`:** Ở Vòng 2, BTC đặt `v-flash` đứng đầu (`model_connection.model_id = v-flash`). `conflict_roi/config.py` tự động ánh xạ theo tên định danh model (`v-flash` / `v-swift` / `v-pro`), không bao giờ lệ thuộc vào vị trí phần tử đầu tiên.
> 2. **Hoạt động 100% không cần Internet (`--network none --read-only --user 65534`):** Container task không thể gọi `pip install` hay `apt`. Toàn bộ bộ đọc tài liệu văn phòng (`.xlsx` có ngày serial Excel, `.docx`, `.pptx`, `.eml` có fallback HTML, `SessionHTTP`) được nhúng thuần Python Standard Library tại `conflict_roi/tools/helpers.py` và tải vào `/tmp/_cr_helpers.py` lúc khởi tạo.
> 3. **Thuần thị giác cho bài GUI:** Mọi tác vụ GUI chỉ thao tác qua ảnh chụp màn hình + chuột/bàn phím; `conflict_roi/tools/shell.py` có lớp rào chắn chặn lệnh đi đường tắt.
> 4. **Clean-room & Chống hardcode:** `0` dòng hardcode đáp án, `0` nhánh rẽ theo mã bài thi, `0` mô hình AI/OCR ngoài 3 mô hình chính thức của BTC.
> 5. **Đóng băng bản nộp Vòng 2:** Bản nộp chính thức Vòng 2 được đóng băng tại tag **`v3.3.2`** (commit `c8cc2f8`). Mọi chỉnh sửa tài liệu sau tag này không thay đổi mã nguồn vận hành đã nộp.

---

## 3. Kiến trúc hệ thống

`conflict_roi` vận hành theo mô hình **Single Stateful Orchestrator (`V Pro`) + Specialist Sub-Calls cô lập ngữ cảnh (`V Swift` Vision OCR, `V Flash` 128K Reader/Compactor)** qua **3 Pha tất định** cho mỗi task:

<p align="center">
  <img src="docs/architecture.jpg" alt="Conflict-Roi Agent Harness v3.3.2 Architecture" width="100%" />
</p>

### Chiến lược điều phối 3 mô hình VNPT AI (Tối ưu `70% Accuracy · 20% Pass³ · 10% Token 1:2:4`)

| Mô hình | Trọng số Token | Hạn mức Vòng 2 (`6:5:4`) | Ngữ cảnh | Vai trò chuyên trách trong `conflict_roi` |
|---|---:|---:|---:|---|
| **`v-flash`** | `×1` | `120K TPM/task` | `128K` | Đọc tệp văn bản/log/HTML/XML siêu lớn (`analyze_large_text`) và nén các lượt giữa thành khối `<working_state>` bảo toàn 100% số liệu, quy chế gốc & 4 lượt gần nhất. |
| **`v-swift`** | `×2` | `100K TPM/task` | `64K` | Sub-call thị giác cô lập (`inspect_image` / `inspect_images_batch`) cho tài liệu chữ in rõ nét; dự phòng suy luận có bật `enable_thinking=True` khi `v-pro` quá tải/timeout. |
| **`v-pro`** | `×4` | `80K TPM/task` | `64K` | Bộ não điều phối chính (Code-First Python tất định, lập luận quy chế đa điều khoản, đối chiếu chéo), OCR độ chính xác cao (chữ viết tay, con dấu, vùng crop LANCZOS) và điều khiển tọa độ GUI (`reasoning_effort`: `low` → `medium` → `xhigh` khi kẹt vòng lặp/kiểm định). |

### Cấu trúc thư mục mã nguồn

```text
agent-harness-vnpt-hackathon/
├── conflict_roi/                 # 17 module lõi của Harness (100% clean-room)
│   ├── agent.py                  # Điểm vào ConflictRoiAgent (kế thừa harbor BaseAgent)
│   ├── config.py                 # Đọc động VNPTAI_MODELS & tham số vận hành
│   ├── models.py                 # Kiểu dữ liệu hợp đồng (TaskMode, ModelTier, Reports...)
│   ├── recon.py                  # Pha 0: Khảo sát 0 token & chụp SHA-256 Read-Only Gate
│   ├── prompts.py                # System prompt chuyên biệt theo 3 chế độ + quy tắc chống tiêm prompt
│   ├── loop.py                   # Pha 1: Vòng lặp Observe → Think → Act, chống lặp A→B→A→B & quản trị deadline
│   ├── context.py                # Cửa sổ ảnh trượt (4 ảnh) & nén lịch sử bằng V Flash
│   ├── llm.py                    # VNPTLLMRouter (AsyncOpenAI, 429 refill, hard-quota guard) & TrajectoryRecorder
│   ├── verifier.py               # Pha 2: Kiểm toán 0 token (Read-Only Gate, schema, template XLSX)
│   └── tools/
│       ├── __init__.py           # Đăng ký schema công cụ, kẹp deadline thống nhất & điều phối song song
│       ├── shell.py              # run_python (upload base64 vào /tmp), run_shell & rào chắn GUI
│       ├── helpers.py            # Bộ thư viện thuần stdlib cài vào /tmp/_cr_helpers.py
│       ├── document.py           # read_pdf (hybrid text + Vision từng trang), analyze_large_text
│       ├── vision.py             # inspect_image, inspect_images_batch & cắt phóng đại LANCZOS
│       ├── gui_http.py           # Adapter HTTP Desktop (gui.local:8000, 1280×720, lưới tọa độ & pixel-diff)
│       └── gui_x11.py            # Adapter X11 Desktop (DISPLAY=:99, 1280×800, xdotool + xclip UTF-8)
├── scripts/                      # Công cụ vận hành, phân tích batch, kiểm toán & đóng gói Vòng 2
│   ├── audit_release.py          # Kiểm toán clean-room, bí mật, giấy phép & model swap
│   ├── pack_round2.py            # Đóng gói code.zip & đối chiếu SHA-256 với image.tar.gz
│   ├── analyze_job.py            # Thống kê nhanh độ sạch, EWT, thời gian & phân bổ token
│   ├── inspect_trajectory.py     # Kiểm tra hợp lệ trajectory.json & quét rò rỉ API key
│   └── preflight_check.py        # Kiểm tra môi trường trước khi chạy batch
├── tests/                        # 96 unit & contract tests (pytest + pytest-asyncio)
├── docs/
│   ├── ARCHITECTURE.md           # Đặc tả kiến trúc chi tiết
│   └── architecture.jpg          # Sơ đồ kiến trúc tổng thể v3.3.2
├── submission.json               # Điểm vào Vòng 2: {"agent_import_path": "conflict_roi.agent:ConflictRoiAgent"}
├── Dockerfile                    # Image chuẩn linux/amd64 (Python 3.12 + harbor==0.27.0 + WORKDIR /harness)
├── requirements.txt              # Danh sách 3 thư viện runtime tối giản
├── pyproject.toml                # Cấu hình đóng gói, pytest, ruff, mypy
└── THIRD_PARTY_LICENSES.md       # Khai báo minh bạch giấy phép mã nguồn mở
```

---

## 4. Hướng dẫn cài đặt & sử dụng

### 4.1. Cài đặt và chạy với Starter Kit (Vòng 1 / Kiểm thử cục bộ)

Yêu cầu: **Linux `x86_64`** hoặc **Windows WSL (Ubuntu)**, **Python `>= 3.12`**, **Docker** và thư mục `vnptai-track2-kit-public-100/kit` đã cấu hình `.env.team`.

```bash
# 1. Kích hoạt môi trường ảo của Starter Kit và cài gói conflict_roi ở chế độ editable
source /path/to/kit/.venv/bin/activate
pip install -e /path/to/agent-harness-vnpt-hackathon

# 2. Kiểm tra kết nối máy và AI Gateway BTC
cd /path/to/kit
track2 doctor

# 3. Chạy thử trên bộ Examples (có bộ chấm điểm cục bộ)
track2 run -p tasks/examples --agent-import-path conflict_roi.agent:ConflictRoiAgent -n 2

# 4. Kiểm định độ ổn định Pass^3 (chạy lặp 3 lượt độc lập mỗi bài)
track2 run -p tasks/examples --agent-import-path conflict_roi.agent:ConflictRoiAgent -k 3 -n 1

# 5. Chạy batch Public Test & đóng gói nộp Vòng 1
track2 batch run --batch-id b0001 --agent-import-path conflict_roi.agent:ConflictRoiAgent -n 1
track2 submit pack b0001
```

### 4.2. Dựng Docker Image & tự kiểm Sandbox (Vòng 2 — Private Test)

Chạy toàn bộ các lệnh sau trong **Linux / WSL (Ubuntu)** tại thư mục gốc kho mã nguồn (đảm bảo không có tệp `.env.team` trong thư mục):

```bash
# 1. Dựng Docker image chuẩn linux/amd64
docker build --platform linux/amd64 -t conflict-roi:v3.3.2 .

# 2. Tự kiểm import Agent trong đúng sandbox cô lập của BTC
#    (không mạng, read-only, uid 65534, 2 vCPU, 4 GB RAM)
docker run --rm --network none --read-only --user 65534:65534 \
  --tmpfs /tmp:size=1g --tmpfs /work:size=1g -e HOME=/work \
  --cap-drop ALL --security-opt no-new-privileges --memory 4g --cpus 2 \
  -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python conflict-roi:v3.3.2 -c "
import importlib, importlib.metadata, platform
from harbor.agents.base import BaseAgent
m, c = 'conflict_roi.agent:ConflictRoiAgent'.split(':')
cls = getattr(importlib.import_module(m), c)
assert issubclass(cls, BaseAgent), 'Agent class must subclass BaseAgent'
print('OK', platform.python_version(), 'harbor', importlib.metadata.version('harbor'))
"

# 3. Kiểm tra kiến trúc và WORKDIR (kết quả mong đợi: amd64 /harness)
docker image inspect -f '{{.Architecture}} {{.Config.WorkingDir}}' conflict-roi:v3.3.2

# 4. Xuất file image.tar.gz và tính mã kiểm tra SHA-256
docker save conflict-roi:v3.3.2 | gzip > dist/image.tar.gz
sha256sum dist/image.tar.gz dist/code.zip
```

---

## 5. Công nghệ & Thư viện sử dụng

`conflict_roi` giữ danh sách phụ thuộc cực gọn (**chỉ 3 thư viện runtime**) để tối ưu dung lượng image Docker (`~205 MB`) và giảm thiểu rủi ro tương thích trong sandbox không mạng:

| Thành phần | Phiên bản | Giấy phép | Vai trò |
|---|---|---|---|
| **Python** | `3.12.x` (`slim-bookworm`) | PSF-2.0 | Ngôn ngữ lõi, vận hành 100% bất đồng bộ (`asyncio`) cùng bộ parser thuần stdlib (`zipfile`, `xml.etree`, `email`, `sqlite3`, `csv`, `json`, `urllib`, `hashlib`). |
| **`harbor`** | `==0.27.0` | Apache-2.0 | Framework đánh giá chuẩn của Track 2 (`BaseAgent`, `BaseEnvironment`, `AgentContext`). |
| **`openai`** | `>=1.50.0` | Apache-2.0 | Client `AsyncOpenAI` giao tiếp với endpoint OpenAI-compatible của VNPT AI Gateway. |
| **`pillow`** | `>=10.0.0` | MIT-CMU (HPND) | Xử lý ảnh thuần CPU: vẽ lưới tọa độ GUI, đánh dấu tâm click, cắt phóng đại `LANCZOS` và bộ phát hiện đứng hình `Visual Pixel-Diff`. |
| **Docker (`linux/amd64`)** | OCI Container | Apache-2.0 | Đóng gói triển khai cô lập chuẩn Vòng 2 (`--network none`, `--read-only`, `uid 65534`). |
| **`pytest`, `ruff`, `mypy`** | Dev-only | MIT / Apache-2.0 | Kiểm thử tự động (`96` tests), kiểm tra phong cách mã nguồn và kiểm tra kiểu tĩnh. |

Chi tiết giấy phép đầy đủ xem tại [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).

---

## 6. Kiểm định chất lượng & Bảo mật

```bash
# Cài phụ thuộc phát triển
pip install -e ".[dev]"

# Chạy toàn bộ bộ kiểm thử, lint, type-check và kiểm toán clean-room
pytest -q
ruff check conflict_roi tests scripts
mypy conflict_roi
PYTHONPATH=. python scripts/audit_release.py
```

---

## 7. Lời chốt từ tác giả

> **`conflict_roi`** là sản phẩm của một hành trình solo đầy áp lực nhưng cực kỳ đáng nhớ tại **VNPT AI Hackathon 2026 — Track 2: The Builder**.
>
> Từ những phiên bản đầu tiên còn chật vật với lỗi timeout, đọc sót trang PDF scan, lệch tọa độ GUI hay cạn quota giữa đêm — mỗi lần chạy batch, mỗi lần mổ xẻ từng dòng `trajectory.json` và đối chiếu từng tệp đầu ra đều dạy tôi một nguyên tắc cốt lõi của *Harness Engineering*: **mô hình mạnh chỉ là một nửa cuộc chơi; nửa quyết định còn lại nằm ở kỷ luật kỹ thuật — tính tất định (Code-First), quản trị ngữ cảnh sạch, kiểm toán chặt và không bao giờ thỏa hiệp với sự gian lận hay đường tắt.**
>
> Cảm ơn **VNPT AI** và Ban Tổ chức đã tạo ra một sân chơi Track 2 vô cùng thực chiến, sát bài toán doanh nghiệp và đề cao năng lực kỹ sư hệ thống thực thụ. Dù kết quả cuối cùng ra sao, tôi tự hào rằng toàn bộ **`conflict_roi` (`v3.3.2`)** là một hệ thống sạch 100%, trung thực 100% và được hoàn thiện bằng tất cả tâm huyết.
>
> — **Quang Cường** · Đội **`conflict rồi`** (`QCuong-SW`)
