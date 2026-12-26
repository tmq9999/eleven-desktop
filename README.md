# Eleven Desktop

SRT → MP3 bằng ElevenLabs, đa tài khoản, lưu từng câu (`parts/`) để resume khi lỗi, ghép 1 file MP3 khi cần.

## Chạy

1. Cài Python 3.10+ (tích **tkinter** khi cài).
2. Double-click `download-ffmpeg.bat` để tải FFmpeg (một lần).
3. Double-click `MO-TOOL.bat`.

## Tính năng

- Import `keys.txt` — 1 dòng 1 key (hỗ trợ `key|VoiceID`)
- Lập kế hoạch phân chia theo credit thật còn lại từng tài khoản (ngắt theo từng câu)
- Hết quota tự nhảy tài khoản tiếp theo; mất mạng/đóng tab thì chạy lại chỉ gửi câu chưa xong
- Tự động ghép 1 MP3 hoặc ghép từ `parts/` (không tốn thêm credit)
- Model: Multilingual v2 (1 credit/ký tự) hoặc Turbo v2.5 (0,5 credit/ký tự)
