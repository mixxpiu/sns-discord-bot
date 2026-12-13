# sns-discord-bot

Bot Python tự động theo dõi bài đăng mới trên **FANS** (hỗ trợ mở rộng YouTube, X...) và gửi qua **Discord Bot Token** tới nhiều kênh/thread.

## Cài đặt

```bash
uv sync
cp .env.example .env
# Điền DISCORD_BOT_TOKEN và FANS_TARGET_CHANNELS vào .env
```

## Vận hành

1. **Nạp phiên FANS lần đầu (hoặc khi phiên hết hạn `EXPIRED`)**:
   ```bash
   uv run sns-bot bootstrap-fans --file data/fans-bootstrap.json
   ```
   *(Hoặc truyền trực tiếp `--access-token`, `--refresh-token`, `--client-uuid`)*

2. **Kiểm tra trạng thái & kết nối Discord**:
   ```bash
   uv run sns-bot status
   uv run sns-bot test-discord
   ```

3. **Chạy toàn bộ app bằng 1 lệnh**:
   - **Chạy trực tiếp (Windows / Linux / tmux):**
     ```bash
     uv run sns-bot start
     ```
     *(Mặc định lặp lại mỗi 5 phút `POLL_INTERVAL_SECONDS=300`, tự động chống chạy chồng).*

   - **Hoặc cài service chạy ngầm 24/7 trên Linux VPS bằng 1 lệnh:**
     ```bash
     bash deploy/setup.sh
     ```
     Xem hướng dẫn chi tiết (DuckDNS + Caddy HTTPS + `systemd`) tại [docs/vps-deploy.md](docs/vps-deploy.md).

   - *(Tùy chọn chạy thử 1 vòng không gửi thật)*: `uv run sns-bot run --dry-run`

> **Lưu ý:** Chỉ VPS chạy refresh phiên FANS; không mở song song cùng session trình duyệt để refresh tránh rotate race.
