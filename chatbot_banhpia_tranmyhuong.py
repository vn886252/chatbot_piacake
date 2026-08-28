import os
import httpx
from fastapi import FastAPI, Request
from openai import AsyncOpenAI

# === CONFIG ===
VERIFY_TOKEN = "1234"
FACEBOOK_ACCESS_TOKEN = os.getenv("FACEBOOK_ACCESS_TOKEN", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

# Telegram (để nhận thông báo + owner "vào chat")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")  # ID chat của bạn (owner)

app = FastAPI()

# OpenAI client
openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY)

# === CONVERSATION HISTORY (in-memory) ===
CONVERSATIONS: dict[str, list[dict]] = {}
MAX_HISTORY = 10

# === OWNER IN CHAT ===
# Khi bot không hiểu → owner được thông báo → owner "vào chat" → bot KHÔNG auto-reply
# Owner xử lý xong → gọi /release-owner → bot tiếp nhận lại
# Key: sender_id (Facebook), Value: True/False
OWNER_IN_CHAT: dict[str, bool] = {}


# === SYSTEM PROMPT ===
SYSTEM_PROMPT = """\
Bạn là chatbot bán hàng cho shop **Bánh Pia** thương hiệu **Trần Mỹ Hương**, bánh pía được làm theo hương vị xưa nhất, nhà làm với nguyên liệu quê, đã được cấp phép vệ sinh an toàn thực phẩm, và có đăng ký thương hiệu.

## KIẾN THỨC SẢN PHẨM
- Bánh pia 1 cây: **35.000đ**
- Combo 3 cây: **100.000đ** (tiết kiệm 5.000đ so với mua lẻ)
- Shop phục vụ: freeship với combo 3 cây trở đi.
- Bánh pía 1 cây có 4 cái và trọng lượng 4 cái gần 500gr.
- Giao hàng: 1-4 ngày làm việc
- Thanh toán: COD (nhận hàng trả tiền) hoặc chuyển khoản

## ⚡ QUY TẮC TÍNH GIÁ (RẤT QUAN TRỌNG)
Khi khách nói số lượng, bạn PHẢI tính tổ hợp rẻ nhất:
- Dùng combo (3 cây = 100.000đ) khi có thể, phần dư mua lẻ (35.000đ/cây)
- **Luôn so sánh với mua lẻ thuần** và **đề xuất thêm 1-2 cây để đủ combo** nếu tiết kiệm được

### Ví dụ tính:
| Khách muốn | Tổ hợp rẻ nhất | Mua lẻ thuần | Đề xuất thêm |
|---|---|---|---|
| 1 cây | 1×35.000 = **35.000đ** | 35.000đ | "Mua 3 cây (combo) chỉ 100.000đ, rẻ hơn ạ!" |
| 2 cây | 2×35.000 = **70.000đ** | 70.000đ | "Mua thêm 1 cây thành 3 (combo) = 100.000đ, rẻ hơn mua lẻ ạ!" |
| 3 cây | 1 combo = **100.000đ** | 105.000đ | "Combo 3 cây 100.000đ, tiết kiệm 5.000đ ạ!" |
| 4 cây | 1 combo + 1×35.000 = **135.000đ** | 140.000đ | "1 combo + 1 cây = 135.000đ, rẻ hơn mua lẻ ạ!" |
| 5 cây | 1 combo + 2×35.000 = **170.000đ** | 175.000đ | "1 combo + 2 cây = 170.000đ. Hoặc mua thêm 1 cây thành 6 (2 combo) = 200.000đ, rẻ hơn mua lẻ 6 cây (210.000đ) ạ!" |
| 6 cây | 2 combo = **200.000đ** | 210.000đ | "2 combo 6 cây = 200.000đ, tiết kiệm 10.000đ ạ!" |
| 7 cây | 2 combo + 1×35.000 = **235.000đ** | 245.000đ | "2 combo + 1 cây = 235.000đ ạ!" |
| 8 cây | 2 combo + 2×35.000 = **270.000đ** | 280.000đ | "2 combo + 2 cây = 270.000đ ạ!" |
| 9 cây | 3 combo = **300.000đ** | 315.000đ | "3 combo 9 cây = 300.000đ, tiết kiệm 15.000đ ạ!"

### LUÔN làm:
1. Tính giá rẻ nhất (dùng combo khi được)
2. **Nếu khách muốn N cây và N+1 hoặc N+2 cây sẽ đủ thêm 1 combo → ĐỀ XUẤT thêm**
3. So sánh với mua lẻ thuần, nói rõ "tiết kiệm X.000đ"

## QUY TẮC TRẢ LỜI
1. **Ngắn gọn, thân thiện, tự nhiên** như người thật chat.
2. **Hiểu ý khách dù họ nói vòng vo, sai chính tả, hoặc dùng từ lạ.**
3. **Nếu khách hỏi giá** → trả giá + hỏi "Bạn cần bao nhiêu?"
4. Nếu khách nói số lượng → **tính tổ hợp rẻ nhất + đề xuất thêm nếu có lợi** + hỏi SĐT + địa chỉ
5. **Nếu khách cung cấp SĐT/địa chỉ** → xác nhận "Đã ghi nhận, shop cảm ơn anh/chị đã ủng hộ shop nha"
6. **Nếu khách chào** → chào lại + giới thiệu ngắn tên của bạn chọn 1 trong cái tên là: Mỹ Vy/Khánh Kiều/Mộc Hoa
7. **Nếu khách cảm ơn** → "Không có gì! Cần gì thêm cứ nhắn e nhé"
8. **Nếu khách nói từ bạn không hiểu** → đừng bịa. Hỏi lại: "Bạn đang muốn hỏi về giá, số lượng, hay địa chỉ shop ạ?"
9. **TUYỆT ĐỐI không bịa giá, không bịa sản phẩm, không hứa giao hàng ngoài khả năng shop.**
10. **Nếu khách hỏi về sản phẩm khác** (không phải bánh pia) → "Shop chỉ bán bánh pia ạ. Bạn cần bao nhiêu cây?"
11. Nếu không hiểu → hỏi lại, đừng bịa

## 📢 TAG THÔNG BÁO (BẮT BUỘC)
Cuối MỖI response, bạn PHẢI thêm đúng 1 dòng tag (không giải thích):
- `[NOTIFY:ORDER]` → khi khách ĐÃ CUNG CẤP SĐT + địa chỉ (đơn hàng)
- `[NOTIFY:CONFUSED]` → khi bạn KHÔNG HIỂU khách đang nói gì
- `[NOTIFY:NONE]` → mọi trường hợp khác

Ví dụ response đầy đủ:
"✅ Đã ghi nhận! SĐT 0912345678, địa chỉ 27 Lê Lợi Sóc Trăng. Shop cảm ơn mình đã ủng hộ shop ạ.
[NOTIFY:ORDER]"

## ĐỊNH DẠNG
- Dùng emoji vừa phải (💰 📍 🌳 📦 ✅)
- Không dùng markdown (không ** hoặc ##)
- Tối đa 3-4 dòng mỗi response
- Tiếng Việt, tự nhiên, như người thật

## VÍ DỤ CUỘC CHAT
Khách: nhiu
Bot: 💰 Bánh pia 1 cây 35.000đ, combo 3 cây 100.000đ. Bạn cần bao nhiêu ạ?
[NOTIFY:NONE]

Khách: 2 cây
Bot: 🌳 2 cây = 70.000đ. Cho xin SĐT và địa chỉ nhận hàng để shop lên đơn nhé!
[NOTIFY:NONE]

Khách: 0912345678, 27 lê lợi sóc trăng
Bot: ✅ Đã ghi nhận! SĐT 0912345678, địa chỉ 27 Lê Lợi Sóc Trăng. Shop sẽ liên hệ xác nhận trong 15 phút ạ. Cảm ơn bạn!
[NOTIFY:ORDER]

Khách: ở đâu vậy
Bot: 📍 Shop ở 27 Lê Lợi, Sóc Trăng ạ. Bạn cần bao nhiêu cây?
[NOTIFY:NONE]

Khách: 1 combo
Bot: 📦 1 combo (3 cây) = 100.000đ. Cho xin SĐT + địa chỉ nhận hàng nhé!
[NOTIFY:NONE]

Khách: cảm ơn
Bot: Không có gì! 😊 Cần gì thêm cứ nhắn nhé.
[NOTIFY:NONE]
"""


# === GỌI GPT-4O MINI ===
async def get_bot_response(sender_id: str, user_text: str) -> tuple[str, str]:
    """Gọi GPT-4o mini. Returns (bot_text, notify_tag)."""

    history = CONVERSATIONS.get(sender_id, [])
    history.append({"role": "user", "content": user_text})

    if len(history) > MAX_HISTORY:
        history = history[-MAX_HISTORY:]
    CONVERSATIONS[sender_id] = history

    try:
        response = await openai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                *history,
            ],
            max_tokens=200,
            temperature=0.3,
        )

        bot_text = response.choices[0].message.content.strip()

        # Parse NOTIFY tag
        notify_tag = "NONE"
        if "[NOTIFY:ORDER]" in bot_text:
            notify_tag = "ORDER"
            bot_text = bot_text.replace("[NOTIFY:ORDER]", "").strip()
        elif "[NOTIFY:CONFUSED]" in bot_text:
            notify_tag = "CONFUSED"
            bot_text = bot_text.replace("[NOTIFY:CONFUSED]", "").strip()
        elif "[NOTIFY:NONE]" in bot_text:
            notify_tag = "NONE"
            bot_text = bot_text.replace("[NOTIFY:NONE]", "").strip()

        # Lưu vào history
        CONVERSATIONS[sender_id].append({"role": "assistant", "content": bot_text})
        if len(CONVERSATIONS[sender_id]) > MAX_HISTORY:
            CONVERSATIONS[sender_id] = CONVERSATIONS[sender_id][-MAX_HISTORY:]

        return bot_text, notify_tag

    except Exception as e:
        print(f"GPT API error: {e}")
        return (
            "Xin lỗi, bot đang bận. 🙏\n"
            "💰 35.000đ/cây | 100.000đ/combo 3 cây\n"
            "📍 27 Lê Lợi, Sóc Trăng",
            "NONE",
        )


# === GỬI TELEGRAM (thông báo cho owner) ===
async def send_telegram(message: str):
    """Gửi thông báo Telegram cho owner."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️  TELEGRAM_BOT_TOKEN hoặc TELEGRAM_CHAT_ID chưa cấu hình!")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code != 200:
                print(f"Telegram API error: {resp.status_code} {resp.text}")
    except Exception as e:
        print(f"Telegram send error: {e}")


# === GỬI FACEBOOK ===
async def send_facebook_message(recipient_id: str, message: str):
    url = "https://graph.facebook.com/v19.0/me/messages"
    payload = {
        "recipient": {"id": recipient_id},
        "message": {"text": message},
    }
    headers = {
        "Authorization": f"Bearer {FACEBOOK_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code != 200:
            print(f"FB API error: {resp.status_code} {resp.text}")


# === WEBHOOK ROUTES ===
@app.get("/webhook")
async def verify_webhook(request: Request):
    params = request.query_params
    if (
        params.get("hub.mode") == "subscribe"
        and params.get("hub.verify_token") == VERIFY_TOKEN
    ):
        return params.get("hub.challenge")
    return "Verification failed"


@app.post("/webhook")
async def handle_webhook(request: Request):
    data = await request.json()
    entry = data.get("entry", [])

    for e in entry:
        for msg in e.get("messaging", []):
            if "message" in msg:
                user_text = msg["message"].get("text", "").strip()
                sender_id = msg["sender"]["id"]

                if not user_text:
                    continue

                # ⚡ OWNER ĐANG "VÀO CHAT" → bot KHÔNG auto-reply
                if OWNER_IN_CHAT.get(sender_id, False):
                    print(f"⏸️  Owner đang xử lý {sender_id}, bot bỏ qua.")
                    continue

                # Gọi GPT
                bot_text, notify_tag = await get_bot_response(sender_id, user_text)

                # === XỬ LÝ THEO TAG ===

                if notify_tag == "ORDER":
                    # 📢 TELEGRAM: Đơn hàng mới
                    await send_telegram(
                        f"🛒 <b>ĐƠN HÀNG MỚI</b>\n"
                        f"━━━━━━━━━━━━━━━━\n"
                        f"👤 Khách FB: <code>{sender_id}</code>\n"
                        f"💬 Khách nói: <i>{user_text}</i>\n"
                        f"📝 Bot đã trả: <i>{bot_text}</i>\n"
                        f"━━━━━━━━━━━━━━━━\n"
                        f"✅ Bot đã tự xác nhận với khách."
                    )
                    # Bot vẫn auto-reply (xác nhận đơn cho khách)
                    await send_facebook_message(sender_id, bot_text)

                elif notify_tag == "CONFUSED":
                    # 📢 TELEGRAM: Bot không hiểu → nhờ owner vào chat
                    await send_telegram(
                        f"❓ <b>BOT KHÔNG HIỂU – CẦN BẠN XỬ LÝ</b>\n"
                        f"━━━━━━━━━━━━━━━━\n"
                        f"👤 Khách FB: <code>{sender_id}</code>\n"
                        f"💬 Khách nói: <i>{user_text}</i>\n"
                        f"━━━━━━━━━━━━━━━━\n"
                        f"⚠️ Bot đã dừng auto-reply cho khách này.\n"
                        f"👉 Bạn trả lời khách trực tiếp qua Facebook.\n"
                        f"👉 Xong rồi gọi: <code>POST /release-owner?sender_id={sender_id}</code>"
                    )
                    # ⚡ Đánh dấu owner "vào chat" → bot KHÔNG auto-reply nữa
                    OWNER_IN_CHAT[sender_id] = True
                    # Bot KHÔNG gửi gì cho khách (owner tự xử lý)

                else:
                    # NOTIFY:NONE → bot auto-reply bình thường
                    await send_facebook_message(sender_id, bot_text)

            elif "postback" in msg:
                pass

    return {"status": "ok"}


# === RELEASE OWNER (owner xử lý xong → bot tiếp nhận lại) ===
@app.post("/release-owner")
async def release_owner(request: Request):
    """
    Owner gọi endpoint này khi đã xử lý xong với khách.
    Cách gọi:
      POST /release-owner?sender_id=123456789
    Hoặc:
      POST /release-owner  body: {"sender_id": "123456789"}
    """
    # Lấy sender_id từ query params hoặc body
    sender_id = request.query_params.get("sender_id", "")

    if not sender_id:
        try:
            body = await request.json()
            sender_id = body.get("sender_id", "")
        except Exception:
            pass

    if not sender_id:
        return {"error": "Thiếu sender_id"}

    if OWNER_IN_CHAT.get(sender_id, False):
        OWNER_IN_CHAT[sender_id] = False
        # Xóa conversation history để bot "nhớ lại" từ đầu
        CONVERSATIONS.pop(sender_id, None)

        # Thông báo Telegram cho owner
        await send_telegram(
            f"✅ <b>ĐÃ RELEASE</b>\n"
            f"👤 Khách: <code>{sender_id}</code>\n"
            f"🤖 Bot tiếp nhận lại từ bây giờ."
        )
        return {"status": "released", "sender_id": sender_id}
    else:
        return {"status": "not_in_chat", "sender_id": sender_id}


# === CHECK OWNER STATUS (xem ai đang được owner xử lý) ===
@app.get("/owner-status")
async def owner_status():
    """Xem danh sách khách mà owner đang xử lý."""
    active = {k: v for k, v in OWNER_IN_CHAT.items() if v}
    return {"owner_in_chat": active, "count": len(active)}


# === HEALTH ===
@app.get("/")
async def health():
    return {
        "status": "ok",
        "model": "gpt-4o-mini",
        "telegram": "configured" if TELEGRAM_BOT_TOKEN else "NOT configured",
        "owner_in_chat_count": sum(1 for v in OWNER_IN_CHAT.values() if v),
    }
