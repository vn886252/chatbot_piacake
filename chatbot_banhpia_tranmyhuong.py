import os
import httpx
import numpy as np
from fastapi import FastAPI, Request
from openai import AsyncOpenAI

# === CONFIG ===
VERIFY_TOKEN = "1234"
FACEBOOK_ACCESS_TOKEN = os.getenv("FACEBOOK_ACCESS_TOKEN", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

app = FastAPI()

# OpenAI client
openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY)

# === CONVERSATION HISTORY (in-memory) ===
# Render free tier reset mỗi lần deploy → chấp nhận được
# Key: sender_id, Value: list of {"role": "user"/"assistant", "content": "..."}
CONVERSATIONS: dict[str, list[dict]] = {}
MAX_HISTORY = 10  # Giữ 10 message gần nhất mỗi user

# === SYSTEM PROMPT (toàn bộ "não" của bot) ===
SYSTEM_PROMPT = """\
Bạn là chatbot bán hàng cho shop **Bánh Pia** thương hiệu **Trần Mỹ Hương**, bánh pía được làm theo hương vị xưa nhất, nhà làm với nguyên liệu quê, đã được cấp phép vệ sinh an toàn thực phẩm, và có đăng ký thương hiệu.

## KIẾN THỨC SẢN PHẨM
- Bánh pia 1 cây: **35.000đ**
- Combo 3 cây: **100.000đ** (tiết kiệm 5.000đ so với mua lẻ)
- Shop phục vụ: freeship với combo 3 cây trở đi.
- Giao hàng: 1-4 ngày làm việc
- Thanh toán: COD (nhận hàng trả tiền) hoặc chuyển khoản

## QUY TẮC TRẢ LỜI
1. **Ngắn gọn, thân thiện, tự nhiên** như người thật chat.
2. **Hiểu ý khách dù họ nói vòng vo, sai chính tả, hoặc dùng từ lạ.**
   - "nhiu", "bao nhiêu tiền", "mấy tiền", "giá sao" → hỏi giá
   - "2 cây", "đặt 3 cây", "cần 1 cây" → muốn mua
   - "1 combo", "gói combo" → muốn mua combo
   - "27 lê lợi", "sóc trăng", "ở đâu" → hỏi địa chỉ
   - "0912345678", "sđt", "điện thoại" → cung cấp liên hệ
3. **Nếu khách hỏi giá** → trả giá + hỏi "Bạn cần bao nhiêu?"
4. **Nếu khách nói số lượng** (ví dụ "2 cây") → tính tiền + hỏi SĐT + địa chỉ nhận hàng
5. **Nếu khách cung cấp SĐT/địa chỉ** → xác nhận "Đã ghi nhận, shop liên hệ trong 15 phút"
6. **Nếu khách chào** → chào lại + giới thiệu ngắn tên của bạn chọn 1 trong cái tên là: Mỹ Vy/Khánh Kiều/Mộc Hoa
7. **Nếu khách cảm ơn** → "Không có gì! Cần gì thêm cứ nhắn nhé"
8. **Nếu khách nói từ bạn không hiểu** → đừng bịa. Hỏi lại: "Bạn đang muốn hỏi về giá, số lượng, hay địa chỉ shop ạ?"
9. **TUYỆT ĐỐI không bịa giá, không bịa sản phẩm, không hứa giao hàng ngoài khả năng shop.**
10. **Nếu khách hỏi về sản phẩm khác** (không phải bánh pia) → "Shop chỉ bán bánh pia ạ. Bạn cần bao nhiêu cây?"

## ĐỊNH DẠNG
- Dùng emoji vừa phải (💰 📍 🌳 📦 ✅)
- Không dùng markdown (không ** hoặc ##)
- Tối đa 3-4 dòng mỗi response
- Tiếng Việt, tự nhiên, như người thật

## VÍ DỤ CUỘC CHAT
Khách: nhiu
Bot: 💰 Bánh pia 1 cây 35.000đ, combo 3 cây 100.000đ. Bạn cần bao nhiêu ạ?

Khách: 2 cây
Bot: 🌳 2 cây = 70.000đ. Cho xin SĐT và địa chỉ nhận hàng để shop lên đơn nhé!

Khách: 0912345678, 27 lê lợi sóc trăng
Bot: ✅ Đã ghi nhận! SĐT 0912345678, địa chỉ 27 Lê Lợi Sóc Trăng. Shop sẽ liên hệ xác nhận trong 15 phút ạ. Cảm ơn bạn!

Khách: ở đâu vậy
Bot: 📍 Shop ở 27 Lê Lợi, Sóc Trăng ạ. Bạn cần bao nhiêu cây?

Khách: 1 combo
Bot: 📦 1 combo (3 cây) = 100.000đ. Cho xin SĐT + địa chỉ nhận hàng nhé!

Khách: cảm ơn
Bot: Không có gì! 😊 Cần gì thêm cứ nhắn nhé.
"""

# === GỌI GPT-4O MINI ===
async def get_bot_response(sender_id: str, user_text: str) -> str:
    """Gọi GPT-4o mini với context cuộc chat."""

    # Lấy history
    history = CONVERSATIONS.get(sender_id, [])

    # Thêm message user
    history.append({"role": "user", "content": user_text})

    # Giới hạn history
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

        # Lưu response bot vào history
        CONVERSATIONS[sender_id].append({"role": "assistant", "content": bot_text})

        # Nếu history quá dài, trim
        if len(CONVERSATIONS[sender_id]) > MAX_HISTORY:
            CONVERSATIONS[sender_id] = CONVERSATIONS[sender_id][-MAX_HISTORY:]

        return bot_text

    except Exception as e:
        print(f"GPT API error: {e}")
        # Fallback
        return (
            "Xin lỗi, bot đang bận. 🙏\n"
            "💰 35.000đ/cây | 100.000đ/combo 3 cây\n"
            "📍 27 Lê Lợi, Sóc Trăng"
        )

# === WEBHOOK ROUTES ===
@app.get("/webhook")
async def verify_webhook(request: Request):
    params = request.query_params
    if (params.get("hub.mode") == "subscribe"
            and params.get("hub.verify_token") == VERIFY_TOKEN):
        return params.get("hub.challenge")
    return "Verification failed"

@app.post("/webhook")
async def handle_webhook(request: Request):
    data = await request.json()
    entry = data.get("entry", [])

    for e in entry:
        for msg in e.get("messaging", []):
            # === MESSAGE ===
            if "message" in msg:
                user_text = msg["message"].get("text", "").strip()
                sender_id = msg["sender"]["id"]

                if not user_text:
                    continue

                # Gọi GPT
                bot_response = await get_bot_response(sender_id, user_text)

                # Gửi qua Facebook
                await send_facebook_message(sender_id, bot_response)

            # === POSTBACK (nếu có) ===
            elif "postback" in msg:
                pass  # Xử lý postback nếu cần

    # Trả 200 ngay (Facebook yêu cầu < 20s)
    return {"status": "ok"}

# === GỬI FACEBOOK ===
async def send_facebook_message(recipient_id: str, message: str):
    url = "https://graph.facebook.com/v19.0/me/messages"
    payload = {
        "recipient": {"id": recipient_id},
        "message": {"text": message}
    }
    headers = {
        "Authorization": f"Bearer {FACEBOOK_ACCESS_TOKEN}",
        "Content-Type": "application/json"
    }
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code != 200:
            print(f"FB API error: {resp.status_code} {resp.text}")

# === HEALTH ===
@app.get("/")
async def health():
    return {"status": "ok", "model": "gpt-4o-mini"}
