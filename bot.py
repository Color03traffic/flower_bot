import asyncio, os
from pathlib import Path
from datetime import datetime
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

from openpyxl import Workbook, load_workbook

# ── конфигурация ──────────────────────────
load_dotenv()
BOT_TOKEN     = os.getenv("BOT_TOKEN")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID"))
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp  = Dispatcher()

# ── Excel-хранилище ───────────────────────
FILE = Path("orders.xlsx")
HEAD = ["Дата/время", "ФИО", "Позиции", "Способ", "Комментарий", "Telegram"]

def append_row(row):
    if FILE.exists():
        wb, ws = load_workbook(FILE), None
        ws = wb.active
    else:
        wb, ws = Workbook(), None
        ws = wb.active
        ws.append(HEAD)
    ws.append(row)
    wb.save(FILE)

# ── FSM ────────────────────────────────────
class Order(StatesGroup):
    fio     = State()
    items   = State()
    method  = State()
    comment = State()

def pretty(d) -> str:
    return (
        "🆕 <b>Оптовый заказ</b>\n"
        f"<b>ФИО:</b> {d['fio']}\n"
        f"<b>Позиции:</b> {d['items']}\n"
        f"<b>Способ получения:</b> {d['method']}\n"
        f"<b>Комментарий:</b> {d['comment'] or '—'}"
    )

# ── клавиатуры ─────────────────────────────
new_order_kb = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="🚀 Сделать заказ", callback_data="new_order")]]
)
method_kb = InlineKeyboardMarkup(
    inline_keyboard=[[
        InlineKeyboardButton(text="🏬 Самовывоз",  callback_data="pick_self"),
        InlineKeyboardButton(text="🚚 На доставку", callback_data="pick_delivery")
    ]]
)

# ── диалог ─────────────────────────────────
@dp.message(Command("start"))
async def ask_fio(msg: Message, state: FSMContext):
    await msg.answer(
        "👋 Привет! Давайте оформим заказ.\n\n"
        "📝 <b>Напишите фамилию и имя</b> для составления заказа."
    )
    await state.set_state(Order.fio)

@dp.callback_query(F.data == "new_order")
async def restart(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await ask_fio(cb.message, state)
    await cb.answer()

@dp.message(Order.fio)
async def ask_items(msg: Message, state: FSMContext):
    await state.update_data(fio=msg.text.strip())
    await msg.answer(
        "🌸 Перечислите <b>ассортимент и количество</b>, которое хотите заказать (в шт.)."
    )
    await state.set_state(Order.items)

@dp.message(Order.items)
async def ask_method(msg: Message, state: FSMContext):
    await state.update_data(items=msg.text.strip())
    await msg.answer("🚚 Выберите <b>способ получения</b> заказа:", reply_markup=method_kb)
    await state.set_state(Order.method)

# — выбор «Самовывоз»
@dp.callback_query(Order.method, F.data == "pick_self")
async def pick_self(cb: CallbackQuery, state: FSMContext):
    await cb.message.edit_reply_markup()
    await cb.answer("Самовывоз выбран ✅")
    await state.update_data(method="Самовывоз")
    await ask_comment(cb.message, state)

# — выбор «На доставку»
@dp.callback_query(Order.method, F.data == "pick_delivery")
async def pick_deliv(cb: CallbackQuery, state: FSMContext):
    await cb.message.edit_reply_markup()
    await cb.answer("Доставка выбрана ✅")
    await state.update_data(method="Доставка")
    await ask_comment(cb.message, state)

async def ask_comment(msg: Message, state: FSMContext):
    await msg.answer("💬 Комментарий к заказу (не обязательно).\nЕсли нет — напишите «–» 🙂")
    await state.set_state(Order.comment)

@dp.message(Order.comment)
async def finish(msg: Message, state: FSMContext):
    await state.update_data(comment=msg.text.strip(), tg=msg.from_user.username or "—")
    d = await state.get_data()

    ts = datetime.now().isoformat(sep=" ", timespec="seconds")
    append_row([ts, d["fio"], d["items"], d["method"], d["comment"], d["tg"]])

    card = pretty(d)
    await bot.send_message(ADMIN_CHAT_ID, card)                     # админу
    await msg.answer(card + "\n\n✅ Спасибо! Заказ принят 🤝", reply_markup=new_order_kb)
    await state.clear()

@dp.message(F.text)
async def fallback(msg: Message):
    await msg.answer("Чтобы оформить заказ, нажмите кнопку ⬆️ или введите /start 🌿")

# ── main ───────────────────────────────────
async def main():
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
