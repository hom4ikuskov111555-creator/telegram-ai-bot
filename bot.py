import os, io, re, asyncio, logging, requests
from telegram import Update, BotCommand
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters
from telegram.constants import ParseMode

TOKEN = os.environ.get("BOT_TOKEN", "")
TEXT_URL = "https://text.pollinations.ai/openai"
IMG_URL = "https://image.pollinations.ai/prompt/"
SYSTEM = ("Ты — дружелюбный и умный ассистент в Telegram. Отвечай по-русски, "
          "кратко и по делу, если пользователь не просит подробнее. "
          "Используй markdown, но без лишних заголовков. "
          "Если вопрос по существу — отвечай по существу.")
HISTORY = {}
logging.basicConfig(level=logging.INFO)


def llm(messages, timeout=120):
    r = requests.post(TEXT_URL, json={"model": "openai-fast", "messages": messages}, timeout=timeout)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def make_image(prompt, ratio="1:1", tries=4):
    sizes = {"1:1": (768, 768), "16:9": (768, 432), "9:16": (432, 768)}
    w, h = sizes.get(ratio, (768, 768))
    url = f"{IMG_URL}{requests.utils.quote(prompt)}?width={w}&height={h}&nologo=true&model=flux"
    last = None
    for i in range(tries):
        try:
            resp = requests.get(url, timeout=180)
            resp.raise_for_status()
            if len(resp.content) > 3000:
                return resp.content
            last = "empty image"
        except Exception as e:
            last = e
        import time
        time.sleep(20 * (i + 1))
    raise RuntimeError(str(last))


async def tts_bytes(text):
    import edge_tts
    buf = io.BytesIO()
    comm = edge_tts.Communicate(text[:1500], "ru-RU-DariyaNeural")
    async for chunk in comm.stream():
        if chunk["type"] == "audio":
            buf.write(chunk["data"])
    buf.seek(0)
    return buf


async def post_init(app):
    await app.bot.set_my_commands([
        BotCommand("start", "Запустить"),
        BotCommand("help", "Помощь"),
        BotCommand("clear", "Очистить историю"),
    ])


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Привет! Я ИИ-бот 🤖\n\n"
        "Просто пиши — отвечу на вопрос.\n"
        "«картинка: <описание>» — нарисую картинку.\n"
        "Пришли фото — опишу его.\n"
        "Добавь 🔊 в начале — отвечу голосом.\n\n/help — подробнее"
    )


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Как меня использовать:\n\n"
        "• Просто текст — задай вопрос, отвечу.\n"
        "• картинка: кот в смокинге в дождливом переулке\n"
        "• картинка: киберпанк-город 16:9\n"
        "• Пришли фото или картинку — опишу, что на ней.\n"
        "• 🔊 в начале сообщения — ответ голосом.\n\n"
        "Команды: /start, /help, /clear\n\n"
        "История диалога сохраняется, /clear стирает её."
    )


async def cmd_clear(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    HISTORY.pop(update.effective_chat.id, None)
    await update.message.reply_text("История очищена.")


async def handle_msg(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    chat_id = msg.chat.id
    text = (msg.text or msg.caption or "").strip()
    if not text:
        return

    voice = False
    if text.startswith("🔊"):
        voice = True
        text = text[1:].strip()

    m = re.match(r"^(картинка|картинку|нарисуй|image|picture)\s*[:\s]\s*(.+)$", text, re.I | re.S)
    if m:
        prompt = m.group(2).strip()
        ratio = "16:9" if "16:9" in prompt else ("9:16" if "9:16" in prompt else "1:1")
        prompt = re.sub(r"\b(16:9|9:16|1:1)\b", "", prompt).strip()
        st = await msg.reply_text("🎨 Рисую, минутку...")
        try:
            data = await asyncio.to_thread(make_image, prompt, ratio)
            await st.edit_text("Готово! ✨")
            await msg.reply_photo(photo=io.BytesIO(data))
        except Exception as e:
            await st.edit_text(f"Не получилось нарисовать: {e}\nПопробуй чуть позже — у сервиса картинок есть лимит.")
        return

    if msg.photo:
        st = await msg.reply_text("👀 Смотрю...")
        try:
            fh = await ctx.bot.get_file(msg.photo[-1].file_id)
            link = fh.file_path
            msgs = [{"role": "system", "content": SYSTEM}]
            msgs += [x for x in HISTORY.get(chat_id, []) if x["role"] != "system"]
            msgs.append({"role": "user", "content": [
                {"type": "text", "text": "Опиши это фото подробно."},
                {"type": "image_url", "image_url": {"url": f"https://api.telegram.org/file/bot{TOKEN}/{link}"}},
            ]})
            ans = await asyncio.to_thread(llm, msgs)
            await st.edit_text(ans[:4000])
        except Exception as e:
            await st.edit_text(f"Не разобрал фото: {e}")
        return

    st = await msg.reply_text("…")
    try:
        h = HISTORY.setdefault(chat_id, [{"role": "system", "content": SYSTEM}])
        h.append({"role": "user", "content": text})
        ans = await asyncio.to_thread(llm, h)
        h.append({"role": "assistant", "content": ans})
        HISTORY[chat_id] = h[-20:]
        if voice:
            try:
                audio = await tts_bytes(ans)
                await st.edit_text("🔊 Голосом:")
                await ctx.bot.send_voice(chat_id, voice=audio, caption=ans[:1000])
            except Exception as e:
                await st.edit_text(f"Голос не сработал ({e}), пишу текстом:\n\n{ans[:3500]}")
        else:
            await st.delete()
            for chunk in re.findall(r"[\s\S]{1,4000}", ans):
                await msg.reply_text(chunk, parse_mode=ParseMode.MARKDOWN)
    except Exception as e:
        await st.edit_text(f"Ошибка: {e}\nПопробуй ещё раз чуть позже.")


def main():
    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(MessageHandler(filters.TEXT | filters.CAPTION | filters.PHOTO, handle_msg))
    app.run_polling()


if __name__ == "__main__":
    main()
