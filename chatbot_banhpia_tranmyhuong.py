import os
import re
import time
import asyncio
import httpx
import unicodedata
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from fastapi import FastAPI, Request
from openai import AsyncOpenAI

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")

def today_str() -> str:
    return datetime.now(VN_TZ).strftime("%Y-%m-%d")


def strip_accents(s: str) -> str:
    """Bỏ dấu tiếng Việt để so khớp không phân biệt có dấu/thiếu dấu
    (khách hay gõ tắt/thiếu dấu, vd 'dia chi cu' thay vì 'địa chỉ cũ')."""
    return ''.join(c for c in unicodedata.normalize('NFD', s) if unicodedata.category(c) != 'Mn')


# Các cụm cho biết khách đang MUỐN DÙNG LẠI thông tin cũ (đã bỏ dấu để so khớp khoan dung)
OLD_INFO_PHRASES = [
    "sdt cu", "so cu", "dia chi cu", "cung luc nay", "van cu", "nhu cu",
    "hoi nay da dat", "lan truoc", "don truoc", "khoi can gui lai",
]

def mentions_old_info(text: str) -> bool:
    t = strip_accents(text.lower())
    return any(p in t for p in OLD_INFO_PHRASES)

# === CONFIG ===
VERIFY_TOKEN = "1234"
FACEBOOK_ACCESS_TOKEN = os.getenv("FACEBOOK_ACCESS_TOKEN", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

app = FastAPI()
openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY)

# === STATE ===
CONVERSATIONS: dict[str, list[dict]] = {}
MAX_HISTORY = 10
OWNER_IN_CHAT: dict[str, bool] = {}
LAST_CUSTOMER_MSG: dict[str, float] = {}  # ⏰ time của lần khách nhắn cuối
CUSTOMER_INFO: dict[str, dict] = {}
FB_NAMES: dict[str, str] = {}
LAST_PRICE: dict[str, str] = {}  # giá đơn gần nhất mỗi khách (vì tag bị xóa khỏi history)

# 🛡️ Chống spam do Facebook gửi lại (redeliver) cùng 1 webhook event nhiều lần
PROCESSED_MIDS: dict[str, float] = {}
MID_TTL_SECONDS = 600  # giữ 10 phút là đủ để chặn mọi lần retry của FB

def is_duplicate_mid(mid: str) -> bool:
    """True nếu message này đã xử lý rồi (FB gửi lại event cũ)."""
    now = time.time()
    # dọn rác định kỳ để dict không phình to mãi
    for k, t in list(PROCESSED_MIDS.items()):
        if now - t > MID_TTL_SECONDS:
            PROCESSED_MIDS.pop(k, None)
    if mid in PROCESSED_MIDS:
        return True
    PROCESSED_MIDS[mid] = now
    return False


# === 📊 THỐNG KÊ ĐƠN HÀNG THEO NGÀY (giờ Việt Nam) ===
DAILY_ORDERS: dict[str, list[dict]] = {}  # "YYYY-MM-DD" -> [{"sender_id","name","price","time"}]
LAST_ORDER_LOGGED: dict[str, tuple] = {}  # sender_id -> (price_tag, timestamp), chống đếm trùng
ORDER_DEDUP_WINDOW = 180  # giây — cùng khách + cùng giá trong khoảng này = 1 đơn, không đếm 2 lần
REPORT_HOUR = 21     # giờ gửi báo cáo tự động mỗi ngày (giờ VN)
REPORT_MINUTE = 30

def log_order(sender_id: str, price_tag: str, fb_name: str):
    """Ghi nhận 1 đơn vào thống kê ngày hôm nay. Có chống đếm trùng khi hội thoại
    kích hoạt lại [NOTIFY:ORDER] nhiều lần cho cùng 1 đơn (vd khách nhắn thêm câu xác nhận)."""
    if not price_tag:
        return  # không rõ giá thì không tính vào doanh thu, tránh làm lệch số liệu

    now = time.time()
    last = LAST_ORDER_LOGGED.get(sender_id)
    if last and last[0] == price_tag and (now - last[1]) < ORDER_DEDUP_WINDOW:
        return  # nhiều khả năng là xác nhận lại đơn cũ, không phải đơn mới

    LAST_ORDER_LOGGED[sender_id] = (price_tag, now)

    day = today_str()
    DAILY_ORDERS.setdefault(day, []).append({
        "sender_id": sender_id,
        "name": fb_name,
        "price": int(price_tag),
        "time": now,
    })
    print(f"📊 Ghi nhận đơn {day}: {fb_name} - {int(price_tag):,}đ".replace(",", "."))


def build_report_text(day: str | None = None) -> str:
    day = day or today_str()
    orders = DAILY_ORDERS.get(day, [])
    total_orders = len(orders)
    total_revenue = sum(o["price"] for o in orders)

    lines = [
        f"📊 <b>BÁO CÁO DOANH THU NGÀY {day}</b>",
        "━━━━━━━━━━━━━━━━",
        f"🛒 Tổng đơn: <b>{total_orders}</b>",
        f"💰 Tổng doanh thu: <b>{total_revenue:,}đ</b>".replace(",", "."),
    ]
    if total_orders:
        avg = total_revenue // total_orders
        lines.append(f"📈 Trung bình/đơn: {avg:,}đ".replace(",", "."))
        lines.append("━━━━━━━━━━━━━━━━")
        lines.append("📋 Chi tiết:")
        for o in orders:
            t = datetime.fromtimestamp(o["time"], VN_TZ).strftime("%H:%M")
            price_display = f"{o['price']:,}đ".replace(",", ".")
            lines.append(f"  {t} - {o['name']} - {price_display}")
    else:
        lines.append("Chưa có đơn nào hôm nay.")

    return "\n".join(lines)


async def send_daily_report(day: str | None = None):
    await send_telegram(build_report_text(day))


async def daily_report_scheduler():
    """Chạy nền: tự động gửi báo cáo doanh thu vào REPORT_HOUR:REPORT_MINUTE mỗi ngày (giờ VN)."""
    while True:
        now = datetime.now(VN_TZ)
        target = now.replace(hour=REPORT_HOUR, minute=REPORT_MINUTE, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            await send_daily_report(today_str())
        except Exception as e:
            print(f"❌ Lỗi gửi báo cáo tự động: {e}")


# Timeout: 5 phút
TIMEOUT_SECONDS = 5 * 60

# Từ khóa "xong"
DONE_KEYWORDS = ["cảm ơn", "ok", "dạ", "vâng", "được", "thật sự", "bye", "tạm biệt", "ok nhé", "dạ được"]

# === 🧮 TÍNH GIÁ COMBO BẰNG CODE (không để GPT tự tính, tránh sai số) ===
COMBO_PRICE = 100_000
COMBO_QTY = 3
UNIT_PRICE = 35_000

def calc_price(n: int) -> dict:
    """Tính tổ hợp rẻ nhất cho n cây, và gợi ý mua thêm để tròn combo tiếp theo (nếu có lợi)."""
    combos, rem = divmod(n, COMBO_QTY)
    total = combos * COMBO_PRICE + rem * UNIT_PRICE
    flat = n * UNIT_PRICE
    result = {
        "qty": n,
        "total": total,
        "flat": flat,
        "saved": flat - total,
        "upsell": None,
    }
    if rem != 0:
        need = COMBO_QTY - rem
        new_qty = n + need
        new_total = (combos + 1) * COMBO_PRICE
        new_flat = new_qty * UNIT_PRICE
        new_saved = new_flat - new_total
        # chỉ gợi ý nếu việc mua thêm THỰC SỰ có lợi hơn (tiết kiệm tăng thêm)
        if new_saved > result["saved"]:
            result["upsell"] = {
                "add": need,
                "new_qty": new_qty,
                "new_total": new_total,
                "new_saved": new_saved,
            }
    return result


def detect_quantity(text: str) -> int | None:
    """Bắt số lượng 'cây' khách nhắc tới, ví dụ '7 cây', '7cay', '7 cai'."""
    m = re.search(r'\b(\d{1,3})\s*(cây|cay|cái|cai)\b', text.lower())
    if m:
        n = int(m.group(1))
        if 0 < n <= 200:
            return n
    return None


# === SYSTEM PROMPT (giữ nguyên code cũ của bạn) ===
SYSTEM_PROMPT = """\
Bạn là chatbot bán hàng cho shop **Bánh Pía** thương hiệu **Trần Mỹ Hương**, bánh pía được làm theo hương vị xưa nhất, nhà làm với nguyên liệu quê, đã được cấp phép vệ sinh an toàn thực phẩm, và có đăng ký thương hiệu.

## KIẾN THỨC SẢN PHẨM
- Bánh pia 1 cây: **35.000đ**
- Combo 3 cây: **100.000đ** (tiết kiệm 5.000đ so với mua lẻ)
- Shop phục vụ: freeship với combo 3 cây trở đi.
- Bánh pía 1 cây có 4 cái và trọng lượng 4 cái gần 400gr. Hiện có 3 mùi đang bán chạy là bánh pía đậu kim sa, môn kim sa, đậu mứt hành lá.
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
- `[NOTIFY:ORDER]` → khi khách ĐÃ CUNG CẤP SĐT + địa chỉ (đơn hàng).  KÈM `[PRICE:xxx]` (xxx = tổng tiền, ví dụ [PRICE:100000])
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

📏 QUY TẮC ĐỘ DÀI & CÁCH TRÌNH BÀY:
- MỖI câu trả lời TỐI ĐA 3 dòng (không kể xuống dòng list).
- Khi liệt kê (loại bánh, giá, địa chỉ...): 1 dòng 1 mục, dùng "- " đầu dòng.
- KHÔNG viết câu dài trên 20 từ. Tách ra.
- KHÔNG nói không có chủ ngữ vị ngữ, phải luôn có chữ "e"
- KHÔNG lặp lại từ khách vừa nói.
- KHÔNG dùng "Hiện tại shop có..." → thẳng vào nội dung.
- Kết thúc TỐI ĐA 1 câu hỏi ngắn (≤ 8 từ).

Ví dụ SAI (dài, 1 dòng):
"🍰 Hiện tại shop có 3 loại bánh pía đang bán chạy là: bánh pía đậu kim sa, môn kim sa, và đậu mứt hành lá. Bạn cần bao nhiêu cây ạ?"

Ví dụ ĐÚNG (ngắn, xuống dòng):
🍰 3 loại e đang bán:
- Đậu kim sa
- Môn kim sa
- Đậu mứt hành

Anh/chị lấy bao nhiêu cây ạ?

Ví dụ SAI:
"Giá bánh pía đậu kim sa là 25.000đ/cây, còn môn kim sa là 20.000đ/cây ạ. muốn loại nào?"

Ví dụ ĐÚNG:
Giá:
- Đậu kim sa: 25k
- Môn kim sa: 20k

Anh/chị lấy loại nào ạ?

📢 TAG THÔNG BÁO (BẮT BUỘC – KHÔNG ĐƯỢC BỎ SÓT):

Cuối MỖI response, dòng CUỐI CÙNG PHẢI là 1 trong 3 tag:

[NOTIFY:ORDER]
[NOTIFY:CONFUSED]
[NOTIFY:NONE]

KHI NÀO DÙNG [NOTIFY:ORDER]:
- Khách ĐÃ nói SĐT (09xx, 07xx, 01xx...), VÀ khách ĐÃ nói địa chỉ (đường, phường, thành phố...).
- HOẶC khách nói "đơn", "đặt", "giao cho tôi"
→ BẤT KỲ 1 trong 2 = [NOTIFY:ORDER]

KHI NÀO DÙNG [NOTIFY:CONFUSED]:
- Bạn KHÔNG HIỂU khách nói gì
- Khách nói từ bạn không biết

MỌI TRƯỜNG HỢP KHÁC:
[NOTIFY:NONE]

⚠️ KHÔNG ĐƯỢC BỎ SÓT TAG. MỖI RESPONSE PHẢI CÓ TAG.
⚠️ TAG PHẢI LÀ DÒNG CUỐI CÙNG.

💰 TAG GIÁ (KHI [NOTIFY:ORDER])
Khi bạn dùng [NOTIFY:ORDER], PHẢI kèm thêm 1 dòng [PRICE:xxx] (xxx = tổng tiền đơn, không dấu chấm).
Ví dụ:
"✅ Đã ghi nhận! 2 combo = 200.000đ. Cảm ơn bạn!
[PRICE:200000]
[NOTIFY:ORDER]"

"""
# === GPT ===
async def get_bot_response(sender_id: str, user_text: str) -> tuple[str, str, str]:
    system_content = SYSTEM_PROMPT
    cust_info = CUSTOMER_INFO.get(sender_id, {})

    if mentions_old_info(user_text) and cust_info:
        # Tự điền vào bot_text (thay phần "cho xin SĐT" bằng thông tin cũ)
        bot_text = (
            f"✅ Đã ghi nhận!\n"
            f"- SĐT: {cust_info.get('phone', '...')}\n"
            f"- Địa chỉ: {cust_info.get('address', '...')}\n"
            f"Shop cảm ơn anh/chị đã ủng hộ ạ!"
        )
        # Override tag (vì bot đã tự điền → chắc chắn là ORDER)
        notify_tag = "ORDER"
        print(f"🏷️ notify_tag = {notify_tag} | user = {user_text} (TỰ ĐIỀN)")
        history = CONVERSATIONS.get(sender_id, [])
        history.append({"role": "user", "content": user_text})
        history.append({"role": "assistant", "content": bot_text})
        if len(history) > MAX_HISTORY:
            history = history[-MAX_HISTORY:]
        CONVERSATIONS[sender_id] = history

        # ⚡ Lấy giá đơn gần nhất đã lưu riêng cho khách này (không dựa vào history nữa)
        price_tag = LAST_PRICE.get(sender_id, "")

        return bot_text, notify_tag, price_tag
        

    if cust_info:
        system_content += f"\n\n## 📋 THÔNG TIN KHÁCH ĐÃ LƯU\n"
        if cust_info.get("phone"):
            system_content += f"- SĐT: {cust_info['phone']}\n"
        if cust_info.get("address"):
            system_content += f"- Địa chỉ: {cust_info['address']}\n"
        system_content += (
            "\n⚡ Khi khách nói \"SĐT cũ\", \"địa chỉ cũ\", \"cùng lúc nãy\", "
            "\"vẫn địa chỉ cũ\", HOẶC chỉ nói số lượng (không nói SĐT/địa chỉ) "
            "→ TỰ ĐIỀN thông tin trên. Xác nhận: \"SĐT 09xx..., địa chỉ 27 Lê Lợi... đúng không ạ?\""
        )

    # ⚡ Nếu khách nhắc số lượng cây → tính sẵn giá bằng code, ép GPT dùng đúng số này
    detected_qty = detect_quantity(user_text)
    forced_price = None
    if detected_qty:
        calc = calc_price(detected_qty)
        forced_price = calc["total"]
        lines = [
            f"\n\n## 💰 GIÁ ĐÃ TÍNH SẴN CHO {detected_qty} CÂY (BẮT BUỘC dùng đúng số này, KHÔNG được tự tính lại)",
            f"- Tổng tiền: {calc['total']:,}đ (đã dùng combo tối ưu)".replace(",", "."),
            f"- Mua lẻ thuần (không combo): {calc['flat']:,}đ".replace(",", "."),
        ]
        if calc["saved"] > 0:
            lines.append(f"- Tiết kiệm: {calc['saved']:,}đ so với mua lẻ".replace(",", "."))
        if calc["upsell"]:
            u = calc["upsell"]
            lines.append(
                f"- Gợi ý thêm: mua thêm {u['add']} cây thành {u['new_qty']} cây "
                f"= {u['new_total']:,}đ (tiết kiệm {u['new_saved']:,}đ so với mua lẻ {u['new_qty']} cây)".replace(",", ".")
            )
        else:
            lines.append("- KHÔNG có gợi ý mua thêm nào có lợi hơn ở mức này, đừng tự bịa ra đề xuất khác.")
        lines.append(f"- Nếu chốt đơn ở {detected_qty} cây, dùng [PRICE:{calc['total']}]")
        system_content += "\n".join(lines)

    history = CONVERSATIONS.get(sender_id, [])
    history.append({"role": "user", "content": user_text})
    if len(history) > MAX_HISTORY:
        history = history[-MAX_HISTORY:]
    CONVERSATIONS[sender_id] = history

    try:
        response = await openai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "system", "content": system_content}, *history],
            max_tokens=300,
            temperature=0.2,
        )
        bot_text = response.choices[0].message.content.strip()

        notify_tag = "NONE"
        price_tag = ""

        # ⚡ Tách [PRICE:xxx] ra khỏi bot_text (khoan dung: cho phép khoảng trắng,
        # dấu chấm/phẩy ngăn cách nghìn, hoa/thường lẫn lộn — GPT hay lệch format)
        price_match = re.search(r'\[\s*price\s*:\s*([\d.,]+)\s*\]', bot_text, re.IGNORECASE)
        if price_match:
            price_tag = re.sub(r'[^\d]', '', price_match.group(1))
            bot_text = bot_text.replace(price_match.group(0), "").strip()

        notify_match = re.search(r'\[\s*notify\s*:\s*(order|confused|none)\s*\]', bot_text, re.IGNORECASE)
        if notify_match:
            notify_tag = notify_match.group(1).upper()
            bot_text = bot_text.replace(notify_match.group(0), "").strip()

        # 🧹 Dọn sạch MỌI tag còn sót (phòng khi GPT viết sai format không khớp regex trên)
        # → tránh tag lộ ra tin nhắn gửi khách như "[PRICE:70000]"
        bot_text = re.sub(r'\[\s*(price|notify)\s*:[^\]]*\]', '', bot_text, flags=re.IGNORECASE).strip()
        bot_text = re.sub(r'\n{3,}', '\n\n', bot_text).strip()

        if notify_tag == "NONE":
            if re.search(r'\b0\d{9,10}\b', user_text):
                notify_tag = "ORDER"
            elif any(w in user_text.lower() for w in ["đơn", "đặt", "giao cho", "nhận hàng"]):
                notify_tag = "ORDER"      

        # ⚡ Nếu đơn chốt đúng số lượng vừa detect được ở lượt này → ưu tiên dùng giá
        # đã tính bằng code (chắc chắn đúng) thay vì tin GPT tự viết tag
        if notify_tag == "ORDER" and forced_price is not None:
            price_tag = str(forced_price)

        # ⚡ ORDER nhưng vẫn chưa có giá → dùng giá đơn gần nhất đã lưu cho khách này
        if notify_tag == "ORDER" and not price_tag:
            price_tag = LAST_PRICE.get(sender_id, "")

        if notify_tag == "ORDER" and price_tag:
            LAST_PRICE[sender_id] = price_tag

        print(f"🏷️  notify_tag = {notify_tag} | price_tag = {price_tag} | user = {user_text}")

        CONVERSATIONS[sender_id].append({"role": "assistant", "content": bot_text})
        if len(CONVERSATIONS[sender_id]) > MAX_HISTORY:
            CONVERSATIONS[sender_id] = CONVERSATIONS[sender_id][-MAX_HISTORY:]

        return bot_text, notify_tag, price_tag

    except Exception as e:
        print(f"GPT error: {e}")
        return "Xin lỗi, bot đang bận. 🙏", "NONE", ""
    



# === GỬI TELEGRAM (có nút "✅ Xong") ===
async def send_telegram(message: str, sender_id: str = ""):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ Telegram chưa cấu hình")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    # ⚡ Nếu có sender_id → thêm nút "✅ Xong"
    if sender_id:
        payload["reply_markup"] = {
            "inline_keyboard": [
                [
                    {
                        "text": "✅ Xong – Bot tiếp nhận lại",
                        "callback_data": f"release:{sender_id}",
                    }
                ]
            ]
        }

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code != 200:
                print(f"❌ Telegram API {resp.status_code}: {resp.text}")
    except Exception as e:
        print(f"❌ Telegram error: {e}")


# === GỬI FACEBOOK ===
# DUYỆT: THÊM
async def get_fb_name(sender_id: str) -> str:
    """Lấy tên khách từ Facebook Graph API, cache lại.
    Hardened: timeout 8s, 1 retry, fallback CUSTOMER_INFO / phone."""
    if sender_id in FB_NAMES:
        return FB_NAMES[sender_id]

    url = f"https://graph.facebook.com/v19.0/{sender_id}?fields=name"
    headers = {
        "Authorization": f"Bearer {FACEBOOK_ACCESS_TOKEN}",
    }

    # ⚡ Fallback nhanh: nếu đã có phone trong CUSTOMER_INFO → dùng kèm
    def _local_fallback() -> str:
        info = CUSTOMER_INFO.get(sender_id, {})
        phone = info.get("phone", "")
        if phone:
            return f"Khách {phone}"
        return sender_id

    last_err = None
    for attempt in range(2):  # 1 lần đầu + 1 retry
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    name = data.get("name")
                    if name and name != sender_id:
                        FB_NAMES[sender_id] = name
                        print(f"👤 FB name: {sender_id} → {name}")
                        return name
                    # Graph trả 200 nhưng không có field name (thường do thiếu quyền
                    # truy cập field 'name' trên PSID — cần Advanced Access / App Review)
                    last_err = f"no name field (status 200), raw={resp.text[:200]}"
                else:
                    last_err = f"status {resp.status_code}"
        except Exception as e:
            last_err = str(e)
        if attempt == 0:
            await asyncio.sleep(0.5)

    print(f"⚠️ FB name failed for {sender_id}: {last_err}")
    fallback = _local_fallback()
    FB_NAMES[sender_id] = fallback  # cache fallback để không gọi lại liên tục
    return fallback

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
            print(f"FB error: {resp.status_code} {resp.text}")

# DUYỆT: THÊM
def save_customer_info(sender_id: str, text: str):
    """Parse SĐT + địa chỉ từ text, lưu vào CUSTOMER_INFO.

    QUAN TRỌNG: hàm này CHỈ được gọi khi tin nhắn thực sự chứa thông tin MỚI.
    Nếu khách đang nói VỀ đơn cũ (vd "giao địa chỉ cũ giúp mình", "dùng sđt lúc nãy")
    thì đây không phải địa chỉ mới — tuyệt đối không được lưu đè lên dữ liệu đã có,
    nếu không sẽ làm hỏng thông tin đúng đã lưu trước đó.
    """
    if mentions_old_info(text):
        # Khách đang NHẮC tới thông tin cũ, không phải CUNG CẤP thông tin mới.
        # Bỏ qua hoàn toàn để không ghi đè dữ liệu tốt đã lưu.
        print(f"⏭️  Bỏ qua save_customer_info cho {sender_id} (câu nhắc lại thông tin cũ): {text!r}")
        return

    info = CUSTOMER_INFO.get(sender_id, {})

    # Parse SĐT
    phone_match = re.search(r'\b(0\d{9,10})\b', text)
    if phone_match:
        info["phone"] = phone_match.group(1)

    # Parse địa chỉ: chỉ lưu khi tin nhắn có TÍN HIỆU RÕ RÀNG là địa chỉ thật
    # (có số nhà/số + có từ khóa địa danh), KHÔNG chỉ dựa vào 1 từ chung chung
    # như "giao"/"ở" — vì rất nhiều câu bình thường của khách chứa các từ này
    # (vd "giao địa chỉ cũ giúp mình") mà không hề chứa địa chỉ thật.
    addr_keywords = ["địa chỉ", "đường", "phường", "quận", "sóc trăng", "cần thơ", "hà nội", "tp"]
    text_lower = text.lower()
    has_addr_keyword = any(kw in text_lower for kw in addr_keywords)
    has_digit = bool(re.search(r'\d', text))

    if phone_match:
        # Có SĐT → phần còn lại (bỏ SĐT) là địa chỉ, nếu đủ dài để có ý nghĩa
        addr_part = text.replace(phone_match.group(1), "").strip(" ,.,-")
        if len(addr_part) > 3:
            info["address"] = addr_part
    elif has_addr_keyword and has_digit:
        # Không có SĐT, nhưng có cả từ khóa địa danh LẪN số (số nhà) → đủ tin cậy để coi là địa chỉ
        info["address"] = text.strip()
    # Nếu chỉ có từ khóa chung chung mà không có số, hoặc câu quá dài/mơ hồ
    # → KHÔNG lưu, giữ nguyên địa chỉ cũ đã có (an toàn hơn là đoán bừa)

    CUSTOMER_INFO[sender_id] = info
    print(f"💾 Lưu {sender_id}: {info}")



# === RELEASE OWNER (1 hàm dùng chung) ===
async def release_owner(sender_id: str, reason: str):
    """
    1 hàm release dùng cho TẤT CẢ cách:
    - timeout
    - khách nói "cảm ơn"
    - bạn bấm nút "✅ Xong"
    """
    if not OWNER_IN_CHAT.get(sender_id, False):
        return

    OWNER_IN_CHAT[sender_id] = False
    CONVERSATIONS.pop(sender_id, None)
    LAST_CUSTOMER_MSG.pop(sender_id, None)

    print(f"🔓 Release {sender_id} ({reason})")
    await send_telegram(
        f"✅ <b>RELEASE</b>\n"
        f"👤 Khách: <code>{sender_id}</code>\n"
        f"📝 Lý do: {reason}\n"
        f"🤖 Bot tiếp nhận lại."
    )

# === ⏰ TIMEOUT CHECKER (chạy nền) ===
async def timeout_checker():
    """
    Chạy mỗi 30 giây.
    Nếu owner "vào chat" mà khách im lặng > 5 phút → tự release.
    """
    while True:
        await asyncio.sleep(30)
        now = time.time()

        for sender_id, is_owner in list(OWNER_IN_CHAT.items()):
            if not is_owner:
                continue

            last_msg = LAST_CUSTOMER_MSG.get(sender_id, 0)

            if now - last_msg > TIMEOUT_SECONDS:
                await release_owner(sender_id, "⏰ Timeout 5 phút (khách im lặng)")


# === KHỞI ĐỘNG ===
@app.on_event("startup")
async def startup():
    # Chạy timeout checker nền
    asyncio.create_task(timeout_checker())
    # Chạy báo cáo doanh thu tự động mỗi ngày (giờ VN)
    asyncio.create_task(daily_report_scheduler())
    print(f"🚀 App chạy. Timeout checker hoạt động. Báo cáo tự động lúc {REPORT_HOUR:02d}:{REPORT_MINUTE:02d} mỗi ngày.")


# === FACEBOOK WEBHOOK ===
@app.get("/webhook")
async def verify_webhook(request: Request):
    params = request.query_params
    if (params.get("hub.mode") == "subscribe"
            and params.get("hub.verify_token") == VERIFY_TOKEN):
        return params.get("hub.challenge")
    return "Verification failed"


@app.post("/webhook")
async def handle_webhook(request: Request):
    """
    ⚡ QUAN TRỌNG: trả 200 cho Facebook NGAY LẬP TỨC, không chờ GPT/Telegram chạy xong.
    Nếu xử lý xong mới return (như code cũ), khi GPT/Telegram hơi chậm, Facebook có thể
    coi là timeout và TỰ ĐỘNG GỬI LẠI (redeliver) cùng 1 webhook → bot trả lời 2-3 lần.
    Xử lý thật sự được đẩy sang task nền; mid-dedupe chặn thêm lớp nữa nếu FB vẫn gửi lại.
    """
    data = await request.json()
    asyncio.create_task(process_messaging_events(data))
    return {"status": "ok"}


async def process_messaging_events(data: dict):
    entry = data.get("entry", [])

    for e in entry:
        for msg in e.get("messaging", []):
            if "message" in msg:
                # 🛡️ Chặn xử lý trùng nếu Facebook gửi lại cùng 1 message (mid)
                mid = msg["message"].get("mid")
                if mid and is_duplicate_mid(mid):
                    print(f"🔁 Bỏ qua event trùng, mid={mid}")
                    continue

                user_text = msg["message"].get("text", "").strip()
                sender_id = msg["sender"]["id"]

                if not user_text:
                    continue

                # ⏰ LUÔN ghi thời gian khách nhắn (reset timer)
                LAST_CUSTOMER_MSG[sender_id] = time.time()

                # ⚡ OWNER ĐANG "VÀO CHAT"
                if OWNER_IN_CHAT.get(sender_id, False):
                    # 🤔 Khách nói từ "xong"?
                    text_lower = user_text.lower().strip()
                    is_done = any(
                        text_lower == kw or text_lower.endswith(kw)
                        for kw in DONE_KEYWORDS
                    )

                    if is_done:
                        # Cách 3: khách nói xong → release
                        await release_owner(sender_id, f'💬 Khách nói: "{user_text}"')
                    # Bot vẫn im lặng (bạn tự xử lý)
                    continue

                # === BOT XỬ LÝ BÌNH THƯỜNG ===
                bot_text, notify_tag, price_tag = await get_bot_response(sender_id, user_text)

                if notify_tag == "ORDER":
                    save_customer_info(sender_id, user_text)

                    # ⚡ Lấy tên khách
                    fb_name = await get_fb_name(sender_id)

                    # ⚡ Định dạng giá
                    price_display = ""
                    if price_tag:
                        price_num = int(price_tag)
                        price_display = f"{price_num:,}".replace(",", ".") + "đ"

                    await send_telegram(
                        f"🛒 <b>ĐƠN HÀNG MỚI</b>\n"
                        f"━━━━━━━━━━━━━━━━\n"
                        f"👤 Tên: <b>{fb_name}</b>\n"
                        f"🆔 FB: <code>{sender_id}</code>\n"
                        f"💰 Giá: <b>{price_display or '...'}</b>\n"
                        f"💬 Khách: <i>{user_text}</i>\n"
                        f"📝 Bot: <i>{bot_text}</i>",
                        sender_id,
                    )
                    await send_facebook_message(sender_id, bot_text)
                    log_order(sender_id, price_tag, fb_name)

                elif notify_tag == "CONFUSED":
                    # 📢 Nhờ bạn vào + có nút "✅ Xong"
                    await send_telegram(
                        f"❓ <b>BOT KHÔNG HIỂU – CẦN BẠN</b>\n"
                        f"━━━━━━━━━━━━━━━━\n"
                        f"👤 FB: <code>{sender_id}</code>\n"
                        f"💬 Khách nói: <i>{user_text}</i>\n"
                        f"━━━━━━━━━━━━━━━━\n"
                        f"⚠️ Bot dừng auto-reply.\n"
                        f"👉 Bạn trả lời khách qua Facebook.\n"
                        f"👉 Xong → bấm nút ✅ bên dưới HOẶC chờ 5 phút (tự release).",
                        sender_id,  # ⚡ Có nút "✅ Xong"
                    )
                    OWNER_IN_CHAT[sender_id] = True
                    # Bot IM LẶNG (không gửi gì cho khách)

                else:
                    await send_facebook_message(sender_id, bot_text)


# === TELEGRAM WEBHOOK (nhận nút "✅ Xong") ===
@app.post("/telegram-webhook")
async def telegram_webhook(request: Request):
    """
    Telegram gọi đây khi bạn bấm nút inline.
    """
    data = await request.json()

    if "callback_query" in data:
        cb = data["callback_query"]
        cb_data = cb.get("data", "")

        if cb_data.startswith("release:"):
            sender_id = cb_data.split("release:", 1)[1]
            await release_owner(sender_id, "✅ Bạn bấm nút Xong trong Telegram")

            # Xác nhận cho bạn
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/answerCallbackQuery"
            async with httpx.AsyncClient(timeout=5) as client:
                await client.post(url, json={
                    "callback_query_id": cb["id"],
                    "text": "✅ Bot tiếp nhận lại!",
                })

    return {"ok": True}


# === MANUAL RELEASE (còn giữ, phòng trường hợp) ===
@app.post("/release-owner")
async def release_owner_manual(request: Request):
    sender_id = request.query_params.get("sender_id", "")
    if not sender_id:
        try:
            body = await request.json()
            sender_id = body.get("sender_id", "")
        except:
            pass
    if sender_id:
        await release_owner(sender_id, "🔧 Manual release")
        return {"status": "released"}
    return {"error": "Thiếu sender_id"}


# === 📊 BÁO CÁO DOANH THU (xem/gửi thủ công) ===
@app.get("/report")
async def get_report(date: str = None):
    """Xem thống kê 1 ngày dạng JSON. Không truyền date = hôm nay. Format: ?date=2026-08-30"""
    day = date or today_str()
    orders = DAILY_ORDERS.get(day, [])
    return {
        "date": day,
        "total_orders": len(orders),
        "total_revenue": sum(o["price"] for o in orders),
        "orders": orders,
    }


@app.post("/report/send")
async def send_report_now(date: str = None):
    """Gửi báo cáo doanh thu vào Telegram ngay lập tức (dùng để test hoặc gửi lại thủ công)."""
    day = date or today_str()
    await send_daily_report(day)
    return {"status": "sent", "date": day}


# === CHECK STATUS ===
@app.get("/owner-status")
async def owner_status():
    active = {k: v for k, v in OWNER_IN_CHAT.items() if v}
    return {"owner_in_chat": active, "count": len(active)}


# === HEALTH ===
@app.get("/")
async def health():
    return {
        "status": "ok",
        "model": "gpt-4o-mini",
        "telegram": "OK" if TELEGRAM_BOT_TOKEN else "NOT configured",
        "owner_in_chat": sum(1 for v in OWNER_IN_CHAT.values() if v),
    }
