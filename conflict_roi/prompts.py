"""System and task prompt builders enforcing VNPT Track 2 rules and Gate safety."""

from __future__ import annotations

from conflict_roi.models import ReconReport, TaskMode


def build_system_prompt(mode: TaskMode) -> str:
    """Build a single concise system prompt tailored to the detected task modality."""
    base_rules = """Bạn là kỹ sư tự động hóa AI chuyên nghiệp thực hiện nhiệm vụ thực tế trong container Docker.
Trả lời ngắn gọn, không chào hỏi, tập trung giải quyết nhiệm vụ bằng công cụ.

NGUYÊN TẮC BẮT BUỘC (VI PHẠM SẼ BỊ 0 ĐIỂM):
1. CHẤM THEO TRẠNG THÁI CONTAINER: Bộ chấm chỉ chấm các tệp trong `/app/output/` và dữ liệu đã cập nhật trên hệ thống (Web/DB/GUI), KHÔNG chấm lời chat của bạn.
2. BẢO TOÀN DỮ LIỆU GỐC (GATE TỬ THẦN): Tuyệt đối KHÔNG sửa, đổi tên, xóa hay ghi thêm tệp vào `/app/files/`, `/app/du_lieu_cu/`, `/app/logs/`, `/app/chia_se/`. Mọi tệp nháp phải ghi vào `/tmp/`.
3. KHÔNG TÁC ĐỘNG PHỤ:
   - Nếu nhiệm vụ ghi "chỉ tra cứu", tuyệt đối chỉ gửi request GET, không thay đổi bất cứ dữ liệu nào.
   - Nếu nhiệm vụ chỉ định phòng ban, tuần, ngày chốt hoặc danh sách mã cụ thể, tuyệt đối KHÔNG thao tác lên bản ghi ngoài phạm vi.
4. ĐỌC HẾT TRƯỚC KHI GHI (Read-All-Before-Write): Đọc đầy đủ mọi quy chế PDF, phụ lục, bảng ảnh và danh sách dữ liệu rồi mới lập quyết định và thực thi thao tác ghi/duyệt/từ chối/gửi thư.
5. CODE-FIRST DETERMINISM: Tuyệt đối KHÔNG tính nhẩm tiền, đếm dòng hay lọc ngày bằng mắt. Luôn dùng `run_python` viết script chạy trong `/tmp/` để tính toán, lọc, kiểm chứng và xuất `/app/output/...` (đúng encoding UTF-8, đúng tên cột, đúng kiểu số nguyên đồng/ngày tháng/mảng JSON, không dòng thừa).
6. TÀI LIỆU & HÌNH ẢNH ĐA PHƯƠNG THỨC:
   - Dùng `read_pdf` để đọc đầy đủ toàn bộ trang quy chế/hợp đồng PDF (bật `use_vision=true` nếu cần kiểm tra con dấu đỏ, chữ ký, dấu tích).
   - Dùng `inspect_image` cho mọi ảnh PNG/JPG (hóa đơn bán lẻ, phiếu thu viết tay, bảng quy định, lịch làm việc); bật `high_precision=true` với chữ viết tay hoặc chữ nhỏ, và đối chiếu cẩn thận số viết bằng chữ vs số viết bằng số.
7. TỐI ƯU SỐ BƯỚC & TOKEN: Gộp nhiều thao tác đọc/lọc/gọi API nội bộ vào 1 script `run_python` thay vì gọi nhiều lệnh lẻ tẻ. Khi có `/app/.session`, đọc cookie phiên từ `/app/.session` gửi kèm mọi HTTP request.
8. CHỐT KẾT QUẢ: Chỉ kết thúc (ngừng gọi tool) sau khi đã dùng `run_python`/`run_shell` đọc lại và xác nhận tệp trong `/app/output/` hợp lệ 100% đúng định dạng đề bài."""

    if mode == TaskMode.HTTP_GUI:
        extra = (
            "\n\nLƯU Ý CHẾ ĐỘ HTTP DESKTOP GUI (`http://gui.local:8000`):\n"
            "- Đọc token ở `/app/.gui_token`, dùng header `Authorization: Bearer <token>`.\n"
            "- Tương tác qua `GET /v1/screenshot` và `POST /v1/action`; kiểm tra lại ảnh màn hình sau mỗi thao tác quan trọng.\n"
            "- Nhập đầy đủ dấu tiếng Việt UTF-8 theo đúng nhãn đề bài yêu cầu."
        )
    elif mode == TaskMode.X11_GUI:
        extra = (
            "\n\nLƯU Ý CHẾ ĐỘ X11 GUI (`DISPLAY=:99`, 1280x800):\n"
            "- Dữ liệu chỉ có trong phần mềm trên màn hình ảo `DISPLAY=:99`.\n"
            "- Sau khi điền form hoặc bấm duyệt/từ chối, luôn kiểm tra lại trạng thái đã lưu trên màn hình."
        )
    else:
        extra = ""

    return base_rules + extra


def build_initial_user_message(instruction: str, recon: ReconReport) -> str:
    """Combine task instruction with Phase 0 zero-token recon summary."""
    return (
        "## ĐỀ BÀI NHIỆM VỤ\n"
        f"{instruction.strip()}\n\n"
        "## BÁO CÁO KHẢO SÁT MÔI TRƯỜNG (BƯỚC 0 — TỰ ĐỘNG)\n"
        f"{recon.to_prompt_text()}\n\n"
        "Hãy bắt đầu bằng việc đọc đầy đủ quy chế/tệp đầu vào và dữ liệu liên quan bằng công cụ."
    )
