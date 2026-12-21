import os, asyncio, logging
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field
import uvicorn
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes
import database
from ai import generate

logging.basicConfig(level=logging.INFO)
log=logging.getLogger("leadbot")
TOKEN=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
ADMINS={int(v) for v in os.getenv("TELEGRAM_ADMIN_IDS","").split(",") if v.strip().isdigit()}
SECRET=os.getenv("INGEST_SECRET","").strip()
PORT=int(os.getenv("PORT","8080"))
tg=None

class Lead(BaseModel):
    name:str="Без названия"; phone:str
    address:str=""; rating:str=""; reviews:str=""; website:str=""
    card_url:str=""; city:str=""; niche:str=""; description:str=""
class Batch(BaseModel):
    leads:list[Lead]=Field(default_factory=list)

def admin(uid): return uid in ADMINS
def keyboard(i):
    return InlineKeyboardMarkup([
      [InlineKeyboardButton("🤖 Сгенерировать сообщение",callback_data=f"gen:{i}")],
      [InlineKeyboardButton("✉️ Связался",callback_data=f"st:contacted:{i}"),
       InlineKeyboardButton("💬 Ответил",callback_data=f"st:replied:{i}")],
      [InlineKeyboardButton("Закрыть",callback_data=f"st:closed:{i}")]])
def card(x):
    return (f"#{x['id']} · {x['name']}\nТелефон: {x['phone']}\nАдрес: {x.get('address') or '—'}"
      f"\nРейтинг: {x.get('rating') or '—'} · Отзывы: {x.get('reviews') or '—'}"
      f"\nСайт: {x.get('website') or 'не указан'}\nНиша: {x.get('niche') or '—'}"
      f"\nСтатус: {x.get('status') or 'new'}"
      +(f"\nКарточка: {x['card_url']}" if x.get("card_url") else ""))

async def start(u:Update,c:ContextTypes.DEFAULT_TYPE):
    if not admin(u.effective_user.id): return await u.message.reply_text("Нет доступа.")
    await u.message.reply_text("Бот запущен.\n/leads — последние лиды\n/stats — статистика")
async def leads(u,c):
    if not admin(u.effective_user.id): return
    items=database.recent()
    if not items: return await u.message.reply_text("Лидов пока нет.")
    for x in items: await u.message.reply_text(card(x),reply_markup=keyboard(x["id"]))
async def stats(u,c):
    if not admin(u.effective_user.id): return
    s=database.stats()
    await u.message.reply_text("\n".join([f"Всего: {s['total']}",f"Новые: {s.get('new',0)}",
      f"Связался: {s.get('contacted',0)}",f"Ответили: {s.get('replied',0)}",f"Закрытые: {s.get('closed',0)}"]))
async def buttons(u,c):
    q=u.callback_query
    if not admin(q.from_user.id): return await q.answer("Нет доступа",show_alert=True)
    await q.answer()
    try:
        if q.data.startswith("gen:"):
            i=int(q.data.split(":")[1]); x=database.get(i)
            if not x: return await q.message.reply_text("Лид не найден.")
            await q.message.reply_text("Генерирую черновик…")
            await c.bot.send_chat_action(q.message.chat_id,ChatAction.TYPING)
            msg=await asyncio.to_thread(generate,x); database.save_message(i,msg)
            await q.message.reply_text(f"Черновик для {x['name']}:\n\n{msg}\n\nПроверь факты перед отправкой.")
        elif q.data.startswith("st:"):
            _,s,i=q.data.split(":"); database.status(int(i),s)
            await q.message.reply_text(f"Статус лида #{i}: {s}")
    except Exception as e:
        log.exception("callback failed"); await q.message.reply_text(f"Ошибка: {str(e)[:800]}")

api=FastAPI()
@api.get("/health")
async def health(): return {"status":"ok"}
@api.post("/ingest")
async def ingest(batch:Batch,x_ingest_secret:str=Header(default="")):
    if not SECRET or x_ingest_secret!=SECRET: raise HTTPException(401,"Unauthorized")
    added=updated=0; errors=[]
    for lead in batch.leads:
        try:
            x=lead.model_dump()
            if not x["phone"]: continue
            i,new=database.upsert(x)
            if new:
                added+=1
                if tg and ADMINS:
                    await tg.bot.send_message(next(iter(ADMINS)),card(database.get(i)),reply_markup=keyboard(i))
            else: updated+=1
        except Exception as e: errors.append(str(e))
    return {"inserted":added,"updated":updated,"errors":errors[:10]}

async def main():
    global tg
    if not TOKEN or not ADMINS or not SECRET: raise RuntimeError("Задай TELEGRAM_BOT_TOKEN, TELEGRAM_ADMIN_IDS и INGEST_SECRET")
    database.init_db()
    tg=Application.builder().token(TOKEN).build()
    tg.add_handler(CommandHandler("start",start)); tg.add_handler(CommandHandler("leads",leads))
    tg.add_handler(CommandHandler("stats",stats)); tg.add_handler(CallbackQueryHandler(buttons))
    await tg.initialize(); await tg.start(); await tg.updater.start_polling(drop_pending_updates=True)
    try: await uvicorn.Server(uvicorn.Config(api,host="0.0.0.0",port=PORT,log_level="info")).serve()
    finally:
        await tg.updater.stop(); await tg.stop(); await tg.shutdown()
if __name__=="__main__": asyncio.run(main())
