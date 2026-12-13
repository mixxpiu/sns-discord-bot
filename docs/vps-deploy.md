# Hướng dẫn Deploy lên VPS (Ubuntu/Debian + DuckDNS + Caddy)

Tài liệu này hướng dẫn cấu hình đầy đủ để chạy **FANS (poll 5 phút)** và **YouTube (`ytnoti` WebSub real-time)** trên 1 VPS Linux duy nhất.

---

## 1. Chuẩn bị DuckDNS & Firewall trên VPS

1. Truy cập [duckdns.org](https://www.duckdns.org), tại dòng `vnmixx-discord-bot`:
   - Đổi `current ip` thành **IP công khai (IPv4) của VPS**.
   - Bấm **update ip**.
2. Mở port **80** và **443** trên VPS (và Security Group / Firewall của nhà cung cấp VPS nếu có):
   ```bash
   sudo ufw allow 80/tcp
   sudo ufw allow 443/tcp
   sudo ufw reload
   ```
   > Không cần mở port `8000` ra ngoài Internet vì Caddy sẽ nhận HTTPS ở port `443` và proxy nội bộ về `127.0.0.1:8000`.

---

## 2. Cài đặt Caddy (Reverse Proxy + HTTPS tự động)

1. Cài Caddy trên Ubuntu/Debian:
   ```bash
   sudo apt update
   sudo apt install -y caddy
   ```
2. Copy cấu hình từ repo vào `/etc/caddy/Caddyfile`:
   ```bash
   sudo cp deploy/Caddyfile /etc/caddy/Caddyfile
   sudo systemctl enable --now caddy
   sudo systemctl reload caddy
   ```
3. Kiểm tra Caddy đã lấy chứng chỉ SSL thành công chưa:
   ```bash
   sudo systemctl status caddy
   curl -I https://vnmixx-discord-bot.duckdns.org
   ```
   *(Lúc chưa bật bot, Caddy sẽ trả `502 Bad Gateway` qua HTTPS — vậy là SSL & DNS đã thông).*

---

## 3. Cài đặt môi trường Python (`uv`) & Code

1. Cài `uv` (nếu VPS chưa có):
   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   source ~/.local/bin/env
   ```
2. Clone / copy dự án lên VPS (ví dụ `/opt/sns-discord-bot` hoặc `~/sns-discord-bot`), rồi cài dependencies:
   ```bash
   cd /opt/sns-discord-bot
   uv sync
   ```
3. Kiểm tra `.env`:
   - Đảm bảo có đủ `DISCORD_BOT_TOKEN`, `FANS_TARGET_CHANNELS`, `YOUTUBE_TARGET_CHANNELS`, `YOUTUBE_CHANNEL_IDS`, `YOUTUBE_PING_ROLE_ID`, `GEMINI_API_KEY`.
   - Đặt callback URL trùng với domain DuckDNS:
     ```env
     YOUTUBE_CALLBACK_URL=https://vnmixx-discord-bot.duckdns.org
     YOUTUBE_WEBHOOK_HOST=127.0.0.1
     YOUTUBE_WEBHOOK_PORT=8000
     ```
   - *(Tùy chọn)* Thêm chuỗi bí mật ngẫu nhiên cho HMAC webhook:
     ```env
     YOUTUBE_WEBHOOK_SECRET=chuoi_bi_mat_ngau_nhien
     ```

4. Nạp phiên FANS (nếu chưa copy `data/bot.db` từ máy cá nhân lên):
   ```bash
   uv run sns-bot bootstrap-fans --file data/fans-bootstrap.json
   uv run sns-bot status
   ```

---

## 4. Chạy nền 24/7 với `systemd`

Chạy 1 lệnh duy nhất:
```bash
bash deploy/setup.sh
```

Script sẽ tự động:
- Đặt quyền bảo mật cho `.env` (`600`) và `data/` (`700`).
- Cài `sns-bot.service` chạy liên tục `uv run sns-bot start` (gồm FANS polling + YouTube `ytnoti` WebSub + kiểm tra livestream `upcoming` mỗi 60s) và tự khởi động lại nếu crash hoặc reboot VPS.

---

## 5. Các lệnh kiểm tra & vận hành hàng ngày

- **Xem log realtime:**
  ```bash
  sudo journalctl -u sns-bot -f
  ```
  *(Hoặc đọc file log xoay vòng trong `data/logs/bot.log`).*
- **Khởi động lại bot sau khi sửa `.env` hoặc pull code mới:**
  ```bash
  uv sync
  sudo systemctl restart sns-bot
  ```
- **Kiểm tra trạng thái phiên FANS & retry queue:**
  ```bash
  uv run sns-bot status
  ```
- **Test gửi thử 1 video YouTube (không gửi thật nếu thêm `--dry-run`):**
  ```bash
  uv run sns-bot test-youtube -LSUMfUpgh4 --dry-run
  ```
