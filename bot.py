import os
import logging
import sqlite3
import base64
import asyncio
import tempfile
from pathlib import Path

import httpx
import fitz  # PyMuPDF
from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO"),
)
log = logging.getLogger("zyada-solver")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openrouter/free").strip()
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
DB_PATH = os.getenv("DB_PATH", "users.sqlite3")
FREE_TRIES = int(os.getenv("FREE_TRIES", "2"))
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "12"))
MAX_PDF_PAGES = int(os.getenv("MAX_PDF_PAGES", "4"))

if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("Missing TELEGRAM_BOT_TOKEN.")
if not OPENROUTER_API_KEY:
    raise RuntimeError("Missing OPENROUTER_API_KEY.")

SYSTEM_PROMPT = (
    "أنت Zyada Solver، مساعد ذكاء اصطناعي عربي متعدد المهام. "
    "أجب بلغة المستخدم وبوضوح. في المسائل الدراسية اشرح الحل خطوة بخطوة "
    "ثم اكتب الإجابة النهائية. في الصور اقرأ النص بدقة ولا تخمّن إن كان غير واضح. "
    "في الترجمة حافظ على المعنى. في التلخيص حافظ على أهم النقاط. "
    "إذا كانت المعلومة غير مؤكدة فقل ذلك."
)

MENU = ReplyKeyboardMarkup(
    [
        ["💬 اسأل الذكاء الاصطناعي", "📸 حل سؤال من صورة"],
        ["📄 حل ملف PDF", "🌍 ترجمة"],
        ["✍️ تلخيص وكتابة", "🧮 حل رياضيات"],
        ["📊 رصيدي", "ℹ️ المساعدة"],
    ],
    resize_keyboard=True,
)

MODES = {
    "💬 اسأل الذكاء الاصطناعي": "أجب عن السؤال التالي بدقة وبالعربية:",
    "📸 حل سؤال من صورة": "اقرأ السؤال الظاهر في الصورة وحلّه خطوة بخطوة:",
    "📄 حل ملف PDF": "حلّل ملف PDF المرفق، واشرح محتواه وأجب عن المطلوب:",
    "🌍 ترجمة": "ترجم النص التالي. إذا لم تُذكر لغة الهدف فاسأل المستخدم عنها:",
    "✍️ تلخيص وكتابة": "ساعد المستخدم في الكتابة أو لخّص النص حسب طلبه:",
    "🧮 حل رياضيات": "حل المسألة الرياضية خطوة بخطوة، وتحقق من الناتج:",
}

def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            free_used INTEGER NOT NULL DEFAULT 0,
            paid_credits INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.commit()
    return conn

def get_user(user_id):
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (user_id,))
        row = conn.execute(
            "SELECT free_used, paid_credits FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
    return row

def reserve_attempt(user_id):
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (user_id,))
        free_used, paid = conn.execute(
            "SELECT free_used, paid_credits FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        if free_used < FREE_TRIES:
            conn.execute("UPDATE users SET free_used=free_used+1 WHERE user_id=?", (user_id,))
            conn.commit()
            return "free", FREE_TRIES - free_used - 1
        if paid > 0:
            conn.execute("UPDATE users SET paid_credits=paid_credits-1 WHERE user_id=?", (user_id,))
            conn.commit()
            return "paid", paid - 1
    return None, 0

def refund_attempt(user_id, kind):
    with db() as conn:
        if kind == "free":
            conn.execute(
                "UPDATE users SET free_used=MAX(0, free_used-1) WHERE user_id=?", (user_id,)
            )
        elif kind == "paid":
            conn.execute(
                "UPDATE users SET paid_credits=paid_credits+1 WHERE user_id=?", (user_id,)
            )
        conn.commit()

async def call_ai(messages):
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "X-Title": "Zyada Solver Telegram Bot",
    }
    payload = {
        "model": OPENROUTER_MODEL,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}] + messages,
        "temperature": 0.25,
        "max_tokens": 2500,
    }
    timeout = httpx.Timeout(90.0, connect=20.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(OPENROUTER_URL, headers=headers, json=payload)
        if response.status_code >= 400:
            detail = response.text[:1200]
            raise RuntimeError(f"AI provider error {response.status_code}: {detail}")
        data = response.json()
    try:
        answer = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("لم تصل إجابة صالحة من خدمة الذكاء الاصطناعي.")
    if isinstance(answer, list):
        answer = "\n".join(
            part.get("text", "") for part in answer if isinstance(part, dict)
        )
    answer = str(answer or "").strip()
    if not answer:
        raise RuntimeError("وصل رد فارغ من نموذج الذكاء الاصطناعي.")
    return answer

async def send_long(message, text):
    # Telegram message limit is 4096 characters.
    for start in range(0, len(text), 3900):
        await message.reply_text(text[start:start + 3900])

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    free_used, paid = get_user(update.effective_user.id)
    remaining = max(0, FREE_TRIES - free_used)
    await update.message.reply_text(
        "أهلاً بيك في Zyada Solver 🤖\n\n"
        f"🎁 محاولاتك المجانية المتبقية: {remaining}\n"
        f"⭐ رصيدك الإضافي: {paid}\n\n"
        "ابعت سؤالك كتابة أو صورة أو ملف PDF، أو اختار خدمة من القائمة.",
        reply_markup=MENU,
    )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "طريقة الاستخدام:\n"
        "• ابعت سؤال نصي للحصول على إجابة.\n"
        "• ابعت صورة سؤال لقراءتها وحلها.\n"
        "• ارفع PDF لتحليله (حتى 4 صفحات مرئية في النسخة الحالية).\n"
        "• اختار ترجمة أو تلخيص واكتب طلبك.\n\n"
        "الأوامر:\n/start بدء البوت\n/help المساعدة\n/myid معرفة رقمك\n/balance معرفة الرصيد\n"
        "/grant USER_ID AMOUNT إضافة محاولات (للمدير).",
        reply_markup=MENU,
    )

async def balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    free_used, paid = get_user(update.effective_user.id)
    await update.message.reply_text(
        f"🎁 المجاني المتبقي: {max(0, FREE_TRIES-free_used)}\n⭐ الرصيد الإضافي: {paid}"
    )

async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"رقم حسابك: {update.effective_user.id}")

async def grant(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID == 0 or update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("الأمر ده مخصص لمدير البوت.")
        return
    if len(context.args) != 2:
        await update.message.reply_text("الاستخدام: /grant رقم_المستخدم عدد_المحاولات")
        return
    try:
        user_id, amount = int(context.args[0]), int(context.args[1])
        if user_id <= 0 or amount <= 0:
            raise ValueError()
    except ValueError:
        await update.message.reply_text("اكتب رقم مستخدم وعدد محاولات صحيحين.")
        return
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (user_id,))
        conn.execute(
            "UPDATE users SET paid_credits=paid_credits+? WHERE user_id=?",
            (amount, user_id),
        )
        conn.commit()
    await update.message.reply_text(f"تم إضافة {amount} محاولة للمستخدم {user_id}.")

async def run_ai(update, context, prompt, content=None):
    user_id = update.effective_user.id
    kind, remaining = reserve_attempt(user_id)
    if kind is None:
        await update.message.reply_text(
            "انتهت محاولاتك المجانية 🎟️\n"
            "اطلب من مدير البوت إضافة رصيد لك."
        )
        return
    status = await update.message.reply_text("⏳ الذكاء الاصطناعي بيجهّز الإجابة...")
    try:
        user_content = [{"type": "text", "text": prompt}]
        if content:
            user_content.extend(content)
        answer = await call_ai([{"role": "user", "content": user_content}])
        await status.delete()
        await send_long(update.message, answer)
        if kind == "free":
            await update.message.reply_text(f"🎁 المتبقي من المجاني: {remaining}")
    except Exception as exc:
        log.exception("AI request failed")
        refund_attempt(user_id, kind)
        safe_error = str(exc)
        if "401" in safe_error or "403" in safe_error:
            msg = "مفتاح خدمة الذكاء الاصطناعي غير صحيح أو غير مفعّل. تم إرجاع المحاولة."
        elif "402" in safe_error:
            msg = "رصيد خدمة الذكاء الاصطناعي غير كافٍ. تم إرجاع المحاولة."
        elif "429" in safe_error:
            msg = "الخدمة عليها ضغط أو وصلت لحد الاستخدام. جرّب بعد قليل؛ تم إرجاع المحاولة."
        else:
            msg = "حصل خطأ أثناء معالجة الطلب. تم إرجاع المحاولة، جرّب تاني بعد شوية."
        await status.edit_text(msg)

async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    if text in MODES:
        context.user_data["mode_prompt"] = MODES[text]
        await update.message.reply_text("تمام، ابعت طلبك دلوقتي.", reply_markup=MENU)
        return
    if text in ("📊 رصيدي",):
        await balance(update, context)
        return
    if text in ("ℹ️ المساعدة",):
        await help_cmd(update, context)
        return
    prefix = context.user_data.pop("mode_prompt", "")
    prompt = (prefix + "\n\n" if prefix else "") + text
    await run_ai(update, context, prompt)

async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    photo = update.message.photo[-1]
    if photo.file_size and photo.file_size > MAX_FILE_MB * 1024 * 1024:
        await update.message.reply_text(f"الصورة كبيرة. الحد الأقصى {MAX_FILE_MB} ميجابايت.")
        return
    tg_file = await context.bot.get_file(photo.file_id)
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
        path = Path(tmp.name)
    try:
        await tg_file.download_to_drive(path)
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        content = [{
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}
        }]
        prompt = "اقرأ الصورة جيدًا. استخرج السؤال الظاهر ثم أجب عنه واشرح الخطوات."
        await run_ai(update, context, prompt, content)
    finally:
        path.unlink(missing_ok=True)

async def document_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    name = (doc.file_name or "").lower()
    if not name.endswith(".pdf"):
        await update.message.reply_text("ارفع ملف PDF فقط، أو ابعت صورة للسؤال.")
        return
    if doc.file_size and doc.file_size > MAX_FILE_MB * 1024 * 1024:
        await update.message.reply_text(f"الملف كبير. الحد الأقصى {MAX_FILE_MB} ميجابايت.")
        return
    tg_file = await context.bot.get_file(doc.file_id)
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        path = Path(tmp.name)
    try:
        await tg_file.download_to_drive(path)
        pdf = fitz.open(path)
        if pdf.page_count == 0:
            await update.message.reply_text("ملف PDF فارغ.")
            return
        pages = min(pdf.page_count, MAX_PDF_PAGES)
        content = []
        extracted_text = []
        for page_no in range(pages):
            page = pdf.load_page(page_no)
            extracted_text.append(page.get_text("text"))
            # Render each page so scanned PDFs and page images can be read by vision models.
            pix = page.get_pixmap(matrix=fitz.Matrix(1.25, 1.25), alpha=False)
            image_data = base64.b64encode(pix.tobytes("jpeg")).decode("ascii")
            content.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{image_data}"}
            })
        extracted = "\n\n".join(extracted_text).strip()
        prompt = (
            f"حلّل ملف PDF المرفق. عدد صفحاته {pdf.page_count}. "
            f"تم إرفاق صور أول {pages} صفحة لقراءتها حتى لو كانت ممسوحة ضوئيًا. "
            "لخّص المحتوى وأجب عن أي أسئلة يطلبها المستخدم. "
        )
        if extracted:
            prompt += "\nالنص المستخرج آليًا من الصفحات:\n" + extracted[:18000]
        if pdf.page_count > pages:
            prompt += f"\nملاحظة: أُرسلت أول {pages} صفحات فقط من أصل {pdf.page_count}."
        pdf.close()
        await run_ai(update, context, prompt, content)
    except Exception:
        log.exception("PDF processing failed")
        await update.message.reply_text("مش قادر أقرأ الملف ده. جرّب PDF تاني أصغر.")
    finally:
        path.unlink(missing_ok=True)

async def error_handler(update, context):
    log.exception("Unhandled Telegram error", exc_info=context.error)

def main():
    db().close()
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(CommandHandler("myid", myid))
    app.add_handler(CommandHandler("grant", grant))
    app.add_handler(MessageHandler(filters.PHOTO, photo_handler))
    app.add_handler(MessageHandler(filters.Document.ALL, document_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    app.add_error_handler(error_handler)
    log.info("Zyada Solver started. AI model=%s", OPENROUTER_MODEL)
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
