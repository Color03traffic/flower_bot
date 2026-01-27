import asyncio
import os
import logging
from datetime import datetime
from typing import Optional, Dict, Any, List, Tuple

from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.utils.markdown import hbold, hcode

import gspread
from google.oauth2.service_account import Credentials

# ================== НАСТРОЙКА ЛОГГИНГА ==================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# ================== КОНФИГУРАЦИЯ ==================
class BotConfig:
    """Конфигурация бота"""
    
    @staticmethod
    def load():
        """Загружает конфигурацию из .env"""
        load_dotenv()
        
        token = os.getenv("BOT_TOKEN")
        if not token:
            raise ValueError("BOT_TOKEN не задан в .env")
        
        spreadsheet_id = os.getenv("SPREADSHEET_ID", "").strip()
        if not spreadsheet_id:
            raise ValueError("SPREADSHEET_ID не задан в .env")
        
        # Загружаем ID админа
        admin_chat_id = os.getenv("ADMIN_CHAT_ID")
        admin_id = int(admin_chat_id) if admin_chat_id and admin_chat_id.isdigit() else 0
        
        # Загружаем allowed users
        allowed_ids = set()
        allowed_str = os.getenv("ALLOWED_IDS", "")
        if allowed_str:
            for x in allowed_str.split(","):
                if x.strip().isdigit():
                    allowed_ids.add(int(x.strip()))
        
        return {
            "token": token,
            "admin_id": admin_id,
            "admin_ids": allowed_ids | {admin_id} if admin_id else allowed_ids,
            "spreadsheet_id": spreadsheet_id,
            "worksheet_name": os.getenv("WORKSHEET_NAME", "Заказы").strip(),
            "creds_path": os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "credentials.json"),
        }


# ================== GOOGLE SHEETS КЛИЕНТ ==================
class GoogleSheetsClient:
    """Клиент для работы с Google Sheets"""
    
    def __init__(self, config):
        self.config = config
        self._spreadsheet = None
        self._worksheets = {}
        
    @property
    def scopes(self):
        return [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
    
    async def _get_spreadsheet(self):
        """Ленивая загрузка таблица"""
        if self._spreadsheet is None:
            try:
                creds = Credentials.from_service_account_file(
                    self.config["creds_path"], 
                    scopes=self.scopes
                )
                gc = await asyncio.to_thread(gspread.authorize, creds)
                self._spreadsheet = await asyncio.to_thread(
                    gc.open_by_key, 
                    self.config["spreadsheet_id"]
                )
                logger.info("Google Sheets подключена успешно")
            except Exception as e:
                logger.error(f"Ошибка подключения к Google Sheets: {e}")
                raise
        return self._spreadsheet
    
    async def get_worksheet(self, name: str, headers: List[str] = None) -> gspread.Worksheet:
        """Получает или создает лист с указанными заголовками"""
        if name in self._worksheets:
            return self._worksheets[name]
        
        spreadsheet = await self._get_spreadsheet()
        try:
            worksheet = await asyncio.to_thread(spreadsheet.worksheet, name)
        except gspread.exceptions.WorksheetNotFound:
            worksheet = await asyncio.to_thread(
                spreadsheet.add_worksheet,
                title=name,
                rows=1000,
                cols=max(len(headers) if headers else 10, 10)
            )
        
        if headers:
            await self._ensure_headers(worksheet, headers)
        
        self._worksheets[name] = worksheet
        return worksheet
    
    async def _ensure_headers(self, worksheet: gspread.Worksheet, headers: List[str]):
        """Убеждается, что заголовки присутствуют"""
        existing = await asyncio.to_thread(worksheet.row_values, 1)
        
        if not existing:
            await asyncio.to_thread(worksheet.insert_row, headers, 1)
        else:
            # Проверяем отсутствующие колонки
            missing = [h for h in headers if h not in existing]
            if missing:
                new_headers = existing + missing
                await asyncio.to_thread(worksheet.update, "A1", [new_headers])
    
    async def append_row(self, worksheet_name: str, row: List[Any]) -> bool:
        """Добавляет строку в указанный лист"""
        try:
            worksheet = await self.get_worksheet(worksheet_name)
            await asyncio.to_thread(worksheet.append_row, row)
            return True
        except Exception as e:
            logger.error(f"Ошибка добавления строки: {e}")
            return False
    
    async def get_user_orders(self, user_id: int, limit: int = 5) -> List[Dict]:
        """Получает заказы пользователя"""
        worksheet = await self.get_worksheet(self.config["worksheet_name"])
        values = await asyncio.to_thread(worksheet.get_all_values)
        
        if len(values) < 2:
            return []
        
        headers = values[0]
        if "Telegram" not in headers:
            return []
        
        tg_col = headers.index("Telegram")
        user_key = f"id:{user_id}"
        
        orders = []
        for i, row in enumerate(values[1:], start=2):
            tg_val = row[tg_col] if tg_col < len(row) else ""
            if user_key in tg_val:
                order_data = {headers[j]: (row[j] if j < len(row) else "") 
                            for j in range(len(headers))}
                order_data["_row"] = i
                orders.append(order_data)
        
        # Сортируем по дате (последние сначала)
        orders.sort(key=lambda x: x.get("Дата/время", ""), reverse=True)
        return orders[:limit]


# ================== МЕНЕДЖЕР ПРОФИЛЕЙ ==================
class ProfileManager:
    """Управление профилями пользователей"""
    
    def __init__(self, sheets_client: GoogleSheetsClient):
        self.sheets_client = sheets_client
        self._cache: Dict[int, Dict] = {}
    
    async def get_profile(self, user_id: int, username: str = None) -> Optional[Dict]:
        """Получает профиль пользователя из кэша или таблицы"""
        # 1. Проверяем кэш
        if user_id in self._cache:
            return self._cache[user_id]
        
        # 2. Ищем в листе профилей
        profile = await self._load_from_profiles_sheet(user_id)
        if profile and self._is_profile_complete(profile):
            self._cache[user_id] = profile
            return profile
        
        # 3. Ищем в последних заказах
        profile = await self._load_from_last_order(user_id)
        if profile and self._is_profile_complete(profile):
            self._cache[user_id] = profile
            return profile
        
        return None
    
    async def _load_from_profiles_sheet(self, user_id: int) -> Optional[Dict]:
        """Загружает профиль из листа 'Профили'"""
        try:
            worksheet = await self.sheets_client.get_worksheet(
                "Профили",
                ["Telegram", "ФИО", "Телефон", "Город"]
            )
            values = await asyncio.to_thread(worksheet.get_all_values)
            
            if len(values) < 2:
                return None
            
            headers = values[0]
            tg_col = headers.index("Telegram")
            fio_col = headers.index("ФИО")
            phone_col = headers.index("Телефон")
            city_col = headers.index("Город")
            
            user_key = f"id:{user_id}"
            for row in values[1:]:
                tg_val = row[tg_col] if tg_col < len(row) else ""
                if user_key in tg_val:
                    return {
                        "fio": row[fio_col] if fio_col < len(row) else "",
                        "phone": row[phone_col] if phone_col < len(row) else "",
                        "city": row[city_col] if city_col < len(row) else ""
                    }
        except Exception as e:
            logger.error(f"Ошибка загрузки профиля: {e}")
        
        return None
    
    async def _load_from_last_order(self, user_id: int) -> Optional[Dict]:
        """Загружает профиль из последнего заказа"""
        orders = await self.sheets_client.get_user_orders(user_id, limit=1)
        if not orders:
            return None
        
        order = orders[0]
        return {
            "fio": order.get("ФИО", ""),
            "phone": order.get("Телефон", ""),
            "city": order.get("Город", "")
        }
    
    async def save_profile(self, user_id: int, fio: str, phone: str, 
                          city: str, username: str = None) -> bool:
        """Сохраняет профиль пользователя"""
        # Обновляем кэш
        self._cache[user_id] = {"fio": fio, "phone": phone, "city": city}
        
        # Сохраняем в таблицу
        tg_value = f"id:{user_id}"
        if username:
            tg_value += f"|@{username}"
        
        row = [tg_value, fio, phone, city]
        return await self.sheets_client.append_row("Профили", row)
    
    def _is_profile_complete(self, profile: Dict) -> bool:
        """Проверяет, заполнен ли профиль"""
        return (profile.get("fio") and 
                profile.get("phone") and 
                profile.get("city"))


# ================== СЕРВИС ЗАКАЗОВ ==================
class OrderService:
    """Сервис для работы с заказами"""
    
    def __init__(self, sheets_client: GoogleSheetsClient, config: dict):
        self.sheets_client = sheets_client
        self.config = config
    
    async def create_order(self, order_data: Dict, user_id: int, 
                          username: str = None) -> Tuple[bool, str]:
        """Создает новый заказ"""
        # Формируем строку для таблицы
        timestamp = datetime.now().isoformat(sep=" ", timespec="seconds")
        tg_value = f"id:{user_id}"
        if username:
            tg_value += f"|@{username}"
        
        row = [
            timestamp,
            order_data.get("order_type", "Основной заказ"),
            order_data.get("fio", ""),
            order_data.get("phone", ""),
            order_data.get("city", ""),
            order_data.get("items", ""),
            order_data.get("method", ""),
            order_data.get("comment", ""),
            tg_value,
        ]
        
        # Сохраняем в таблицу
        success = await self.sheets_client.append_row(
            self.config["worksheet_name"],
            row
        )
        
        order_id = f"{timestamp}-{user_id}"
        return success, order_id
    
    def format_order_message(self, order_data: Dict, is_admin: bool = False) -> str:
        """Форматирует заказ для отображения"""
        items = order_data.get("items", "").strip()
        
        if is_admin:
            return (
                f"🆕 {hbold('Новый заказ')}\n"
                f"📅 {hbold('Дата/время:')} {datetime.now().strftime('%d.%m.%Y %H:%M')}\n"
                f"👤 {hbold('ФИО:')} {order_data.get('fio', '')}\n"
                f"📞 {hbold('Телефон:')} {order_data.get('phone', '')}\n"
                f"🏙 {hbold('Город:')} {order_data.get('city', '')}\n\n"
                f"{hbold('Позиции:')}\n{items}\n\n"
                f"🚚 {hbold('Способ:')} {order_data.get('method', '')}\n"
                f"💬 {hbold('Комментарий:')} {order_data.get('comment', '–')}"
            )
        else:
            return (
                f"✅ {hbold('Заказ подтверждён')}\n"
                f"📅 {hbold('Дата/время:')} {datetime.now().strftime('%d.%m.%Y %H:%M')}\n"
                f"👤 {hbold('ФИО:')} {order_data.get('fio', '')}\n"
                f"📞 {hbold('Телефон:')} {order_data.get('phone', '')}\n"
                f"🏙 {hbold('Город:')} {order_data.get('city', '')}\n"
                f"{hbold('Позиции:')}\n{items}\n"
                f"🚚 {hbold('Способ получения:')} {order_data.get('method', '')}\n"
                f"💬 {hbold('Комментарий:')} {order_data.get('comment', '–')}\n\n"
                "Ваш заказ принят, благодарим за обращение! 🌸"
            )


# ================== КЛАВИАТУРЫ ==================
class Keyboards:
    """Генератор клавиатур"""
    
    @staticmethod
    def main_menu() -> InlineKeyboardMarkup:
        """Основное меню"""
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🛒 Оформить заказ", callback_data="new_order")],
            [InlineKeyboardButton(text="📦 Мои заказы", callback_data="my_orders")],
            [InlineKeyboardButton(text="✏️ Изменить мои данные", callback_data="edit_profile")]
        ])
    
    @staticmethod
    def method_selection() -> InlineKeyboardMarkup:
        """Выбор способа получения"""
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="🏬 Самовывоз", callback_data="pick_self"),
                InlineKeyboardButton(text="🚚 Доставка", callback_data="pick_delivery"),
            ]
        ])
    
    @staticmethod
    def confirmation() -> InlineKeyboardMarkup:
        """Подтверждение заказа"""
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Подтверждаю", callback_data="confirm_ok"),
                InlineKeyboardButton(text="✏ Изменить позиции", callback_data="confirm_edit"),
            ]
        ])
    
    @staticmethod
    def new_order() -> InlineKeyboardMarkup:
        """Кнопка нового заказа"""
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🛒 Новый заказ", callback_data="new_order")]
        ])
    
    @staticmethod
    def order_history(orders: List[Dict]) -> InlineKeyboardMarkup:
        """Клавиатура истории заказов"""
        buttons = []
        for idx, order in enumerate(orders, 1):
            date_str = order.get("Дата/время", "").split()[0] if order.get("Дата/время") else "???"
            buttons.append([
                InlineKeyboardButton(
                    text=f"🔁 Повторить заказ от {date_str}",
                    callback_data=f"reorder:{order['_row']}"
                )
            ])
        buttons.append([
            InlineKeyboardButton(text="🛒 Новый заказ", callback_data="new_order")
        ])
        return InlineKeyboardMarkup(inline_keyboard=buttons)
    
    @staticmethod
    def edit_profile_options() -> InlineKeyboardMarkup:
        """Выбор что редактировать в профиле"""
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="👤 Изменить ФИО", callback_data="edit_fio")],
            [InlineKeyboardButton(text="📞 Изменить телефон", callback_data="edit_phone")],
            [InlineKeyboardButton(text="🏙 Изменить город", callback_data="edit_city")],
            [InlineKeyboardButton(text="↩️ Назад в меню", callback_data="back_to_menu")]
        ])


# ================== FSM СОСТОЯНИЯ ==================
class OrderState(StatesGroup):
    """Состояния для оформления заказа"""
    fio = State()
    phone = State()
    city = State()
    items = State()
    method = State()
    comment = State()
    confirm = State()
    items_edit = State()


class ProfileState(StatesGroup):
    """Состояния для редактирования профиля"""
    edit_fio = State()
    edit_phone = State()
    edit_city = State()


# ================== HANDLERS ==================
class OrderHandlers:
    """Обработчики заказов"""
    
    def __init__(self, bot: Bot, config: dict, 
                 profile_manager: ProfileManager,
                 order_service: OrderService):
        self.bot = bot
        self.config = config
        self.profile_manager = profile_manager
        self.order_service = order_service
        self.router = Router()
        self._register_handlers()
    
    def _register_handlers(self):
        """Регистрирует все обработчики"""
        self.router.message(Command("start"))(self.start_command)
        self.router.message(Command("adminid"))(self.adminid_command)
        self.router.message(Command("testadmin"))(self.testadmin_command)
        self.router.callback_query(F.data == "new_order")(self.new_order_callback)
        self.router.callback_query(F.data == "my_orders")(self.my_orders_callback)
        self.router.callback_query(F.data.startswith("reorder:"))(self.reorder_callback)
        self.router.callback_query(F.data == "edit_profile")(self.edit_profile_callback)
        self.router.callback_query(F.data == "back_to_menu")(self.back_to_menu_callback)
        
        # Обработчики редактирования профиля
        self.router.callback_query(F.data == "edit_fio")(self.edit_fio_callback)
        self.router.callback_query(F.data == "edit_phone")(self.edit_phone_callback)
        self.router.callback_query(F.data == "edit_city")(self.edit_city_callback)
        
        self.router.message(ProfileState.edit_fio)(self.process_edit_fio)
        self.router.message(ProfileState.edit_phone)(self.process_edit_phone)
        self.router.message(ProfileState.edit_city)(self.process_edit_city)
        
        # Обработчики заказа
        self.router.message(OrderState.fio)(self.process_fio)
        self.router.message(OrderState.phone)(self.process_phone)
        self.router.message(OrderState.city)(self.process_city)
        self.router.message(OrderState.items)(self.process_items)
        self.router.callback_query(OrderState.method)(self.process_method)
        self.router.message(OrderState.comment)(self.process_comment)
        self.router.callback_query(OrderState.confirm)(self.process_confirmation)
        self.router.message(OrderState.items_edit)(self.process_items_edit)
        
        self.router.message()(self.fallback)
    
    async def start_command(self, message: Message, state: FSMContext):
        """Обработчик команды /start"""
        await state.clear()
        await message.answer(
            "👋 Добро пожаловать в бот для оформления заказов!\n\n"
            "Здесь вы можете:\n"
            "• 🛒 Оформить новый заказ\n"
            "• 📦 Посмотреть историю своих заказов\n"
            "• ✏️ Изменить ваши данные (ФИО, телефон, город)\n\n"
            f"{hbold('Выберите действие:')}",
            reply_markup=Keyboards.main_menu(),
        )
    
    async def adminid_command(self, message: Message):
        """Показывает ID чата и пользователя"""
        is_admin = message.from_user.id in self.config["admin_ids"]
        await message.answer(
            f"ID этого чата: {hcode(message.chat.id)}\n"
            f"Ваш user ID: {hcode(message.from_user.id)}\n"
            f"Вы админ: {hbold('да' if is_admin else 'нет')}"
        )
    
    async def testadmin_command(self, message: Message):
        """Тестовая команда для админов"""
        if message.from_user.id not in self.config["admin_ids"]:
            await message.answer("⛔ Эта команда только для админа.")
            return
        
        admin_id = self.config["admin_id"]
        if admin_id:
            try:
                await self.bot.send_message(admin_id, "✅ Тестовое сообщение от бота")
                await message.answer("✅ Тестовое сообщение админу отправлено")
            except Exception as e:
                logger.error(f"Ошибка отправки тестового сообщения: {e}")
                await message.answer("❌ Ошибка отправки — см. логи.")
        else:
            await message.answer("⚠️ ADMIN_CHAT_ID не указан в настройках")
    
    async def new_order_callback(self, callback: CallbackQuery, state: FSMContext):
        """Начать новый заказ"""
        await callback.answer()
        await state.clear()
        
        # Проверяем есть ли профиль
        user_id = callback.from_user.id
        profile = await self.profile_manager.get_profile(user_id, callback.from_user.username)
        
        if profile and self.profile_manager._is_profile_complete(profile):
            # Используем существующий профиль
            await state.update_data(
                fio=profile["fio"],
                phone=profile["phone"],
                city=profile["city"],
                order_type="Основной заказ"
            )
            
            await callback.message.answer(
                "🌸 Используем ваши сохранённые данные:\n"
                f"👤 {hbold('ФИО:')} {profile['fio']}\n"
                f"📞 {hbold('Телефон:')} {profile['phone']}\n"
                f"🏙 {hbold('Город:')} {profile['city']}\n\n"
                f"{hbold('Введите общий список позиций одним сообщением:')}\n\n"
                f"{hbold('Пример:')}\n"
                "Экспловер-25шт\n"
                "Хризантема Алтай-20шт\n"
                "Писташ-10шт\n\n"
                f"{hbold('ВНИМАНИЕ: ПОЗИЦИИ СТРОГО ПИШЕМ В ШТ!')}"
            )
            await state.set_state(OrderState.items)
        else:
            # Запрашиваем ФИО
            await callback.message.answer(
                "✍️ Для оформления заказа введите ваше ФИО:"
            )
            await state.set_state(OrderState.fio)
    
    async def edit_profile_callback(self, callback: CallbackQuery, state: FSMContext):
        """Редактирование профиля"""
        await callback.answer()
        await state.clear()
        
        user_id = callback.from_user.id
        profile = await self.profile_manager.get_profile(user_id, callback.from_user.username)
        
        if profile:
            await callback.message.answer(
                f"📝 {hbold('Ваши текущие данные:')}\n"
                f"👤 ФИО: {profile['fio']}\n"
                f"📞 Телефон: {profile['phone']}\n"
                f"🏙 Город: {profile['city']}\n\n"
                f"{hbold('Что вы хотите изменить?')}",
                reply_markup=Keyboards.edit_profile_options()
            )
        else:
            await callback.message.answer(
                "У вас еще нет сохраненных данных.\n"
                "Сначала оформите заказ, чтобы сохранить профиль.",
                reply_markup=Keyboards.main_menu()
            )
    
    async def back_to_menu_callback(self, callback: CallbackQuery, state: FSMContext):
        """Вернуться в главное меню"""
        await callback.answer()
        await state.clear()
        await callback.message.answer(
            f"{hbold('Главное меню:')}",
            reply_markup=Keyboards.main_menu()
        )
    
    async def edit_fio_callback(self, callback: CallbackQuery, state: FSMContext):
        """Редактирование ФИО"""
        await callback.answer()
        await state.set_state(ProfileState.edit_fio)
        await callback.message.answer(
            "✍️ Введите новое ФИО:"
        )
    
    async def edit_phone_callback(self, callback: CallbackQuery, state: FSMContext):
        """Редактирование телефона"""
        await callback.answer()
        await state.set_state(ProfileState.edit_phone)
        await callback.message.answer(
            "📞 Введите новый номер телефона:"
        )
    
    async def edit_city_callback(self, callback: CallbackQuery, state: FSMContext):
        """Редактирование города"""
        await callback.answer()
        await state.set_state(ProfileState.edit_city)
        await callback.message.answer(
            "🏙 Введите новый город:"
        )
    
    async def process_edit_fio(self, message: Message, state: FSMContext):
        """Обработка нового ФИО"""
        new_fio = message.text.strip()
        user_id = message.from_user.id
        
        # Получаем текущий профиль
        profile = await self.profile_manager.get_profile(user_id, message.from_user.username)
        if not profile:
            profile = {"phone": "", "city": ""}
        
        # Сохраняем обновленный профиль
        await self.profile_manager.save_profile(
            user_id, new_fio, profile.get("phone", ""), 
            profile.get("city", ""), message.from_user.username
        )
        
        await state.clear()
        await message.answer(
            f"✅ ФИО успешно изменено на: {new_fio}",
            reply_markup=Keyboards.main_menu()
        )
    
    async def process_edit_phone(self, message: Message, state: FSMContext):
        """Обработка нового телефона"""
        new_phone = message.text.strip()
        user_id = message.from_user.id
        
        # Получаем текущий профиль
        profile = await self.profile_manager.get_profile(user_id, message.from_user.username)
        if not profile:
            profile = {"fio": "", "city": ""}
        
        # Сохраняем обновленный профиль
        await self.profile_manager.save_profile(
            user_id, profile.get("fio", ""), new_phone,
            profile.get("city", ""), message.from_user.username
        )
        
        await state.clear()
        await message.answer(
            f"✅ Телефон успешно изменен на: {new_phone}",
            reply_markup=Keyboards.main_menu()
        )
    
    async def process_edit_city(self, message: Message, state: FSMContext):
        """Обработка нового города"""
        new_city = message.text.strip()
        user_id = message.from_user.id
        
        # Получаем текущий профиль
        profile = await self.profile_manager.get_profile(user_id, message.from_user.username)
        if not profile:
            profile = {"fio": "", "phone": ""}
        
        # Сохраняем обновленный профиль
        await self.profile_manager.save_profile(
            user_id, profile.get("fio", ""), profile.get("phone", ""),
            new_city, message.from_user.username
        )
        
        await state.clear()
        await message.answer(
            f"✅ Город успешно изменен на: {new_city}",
            reply_markup=Keyboards.main_menu()
        )
    
    async def process_fio(self, message: Message, state: FSMContext):
        """Обрабатывает ввод ФИО"""
        fio = message.text.strip()
        await state.update_data(fio=fio)
        await message.answer("📞 Введите ваш номер телефона для связи:")
        await state.set_state(OrderState.phone)
    
    async def process_phone(self, message: Message, state: FSMContext):
        """Обрабатывает ввод телефона"""
        phone = message.text.strip()
        await state.update_data(phone=phone)
        await message.answer("🏙 Введите ваш город:")
        await state.set_state(OrderState.city)
    
    async def process_city(self, message: Message, state: FSMContext):
        """Обрабатывает ввод города"""
        city = message.text.strip()
        user_id = message.from_user.id
        
        # Получаем данные из состояния
        data = await state.get_data()
        fio = data.get("fio", "")
        phone = data.get("phone", "")
        
        # Сохраняем профиль
        await self.profile_manager.save_profile(
            user_id, fio, phone, city, message.from_user.username
        )
        
        await state.update_data(
            city=city,
            order_type="Основной заказ"
        )
        
        await message.answer(
            "✅ Данные сохранены!\n\n"
            f"{hbold('Введите общий список позиций одним сообщением:')}\n\n"
            f"{hbold('Пример:')}\n"
            "Экспловер-25шт\n"
            "Хризантема Алтай-20шт\n"
            "Писташ-10шт\n\n"
            f"{hbold('ВНИМАНИЕ: ПОЗИЦИИ СТРОГО ПИШЕМ В ШТ!')}"
        )
        await state.set_state(OrderState.items)
    
    async def process_items(self, message: Message, state: FSMContext):
        """Обрабатывает ввод позиций"""
        items = message.text.strip()
        await state.update_data(items=items)
        
        await message.answer(
            "🚚 Выберите способ получения заказа:",
            reply_markup=Keyboards.method_selection()
        )
        await state.set_state(OrderState.method)
    
    async def process_method(self, callback: CallbackQuery, state: FSMContext):
        """Обрабатывает выбор способа получения"""
        await callback.answer()
        
        method = "Самовывоз" if callback.data == "pick_self" else "Доставка"
        await state.update_data(method=method)
        
        await callback.message.edit_reply_markup()
        await callback.message.answer(
            "💬 Добавьте комментарий к заказу "
            "(адрес, желаемая дата/время и другие пожелания).\n"
            "Если комментария нет — напишите «–»."
        )
        await state.set_state(OrderState.comment)
    
    async def process_comment(self, message: Message, state: FSMContext):
        """Обрабатывает комментарий"""
        comment = message.text.strip()
        await state.update_data(comment=comment)
        
        data = await state.get_data()
        formatted_order = self.order_service.format_order_message(data, is_admin=False)
        
        await message.answer(
            f"{formatted_order}\n\n{hbold('Всё верно? Подтвердите заказ:')}",
            reply_markup=Keyboards.confirmation()
        )
        await state.set_state(OrderState.confirm)
    
    async def process_confirmation(self, callback: CallbackQuery, state: FSMContext):
        """Обрабатывает подтверждение заказа"""
        await callback.answer()
        
        if callback.data == "confirm_ok":
            await self._finalize_order(callback, state)
        elif callback.data == "confirm_edit":
            await self._edit_items(callback, state)
    
    async def _finalize_order(self, callback: CallbackQuery, state: FSMContext):
        """Завершает оформление заказа"""
        data = await state.get_data()
        user_id = callback.from_user.id
        
        # Сохраняем заказ
        success, order_id = await self.order_service.create_order(
            data,
            user_id,
            callback.from_user.username
        )
        
        if success:
            # Отправляем подтверждение пользователю
            customer_message = self.order_service.format_order_message(data, is_admin=False)
            await callback.message.answer(
                customer_message,
                reply_markup=Keyboards.new_order()
            )
            
            # Отправляем уведомление админу
            admin_id = self.config["admin_id"]
            if admin_id:
                admin_message = self.order_service.format_order_message(data, is_admin=True)
                try:
                    await self.bot.send_message(admin_id, admin_message)
                except Exception as e:
                    logger.error(f"Ошибка отправки админу: {e}")
            
            logger.info(f"Заказ создан: {order_id}")
        else:
            await callback.message.answer(
                "❌ Произошла ошибка при сохранении заказа. "
                "Пожалуйста, попробуйте позже."
            )
        
        await state.clear()
    
    async def _edit_items(self, callback: CallbackQuery, state: FSMContext):
        """Редактирование позиций"""
        data = await state.get_data()
        current_items = data.get("items", "")
        
        await callback.message.edit_reply_markup()
        await callback.message.answer(
            "📝 Отредактируйте список позиций и отправьте его одним сообщением:\n\n"
            f"{current_items}\n\n"
            f"{hbold('ПРИМЕР ФОРМАТА:')}\n"
            "Экспловер-25шт\n"
            "Хризантема Алтай-20шт\n"
            "Писташ-10шт"
        )
        await state.set_state(OrderState.items_edit)
    
    async def process_items_edit(self, message: Message, state: FSMContext):
        """Обрабатывает отредактированные позиции"""
        updated_items = message.text.strip()
        await state.update_data(items=updated_items)
        
        data = await state.get_data()
        formatted_order = self.order_service.format_order_message(data, is_admin=False)
        
        await message.answer(
            f"{formatted_order}\n\n{hbold('Всё верно? Подтвердите заказ:')}",
            reply_markup=Keyboards.confirmation()
        )
        await state.set_state(OrderState.confirm)
    
    async def my_orders_callback(self, callback: CallbackQuery):
        """Показывает историю заказов"""
        await callback.answer()
        
        orders = await self.order_service.sheets_client.get_user_orders(
            callback.from_user.id,
            limit=5
        )
        
        if not orders:
            await callback.message.answer(
                "📦 У вас пока нет оформленных заказов.",
                reply_markup=Keyboards.new_order()
            )
            return
        
        # Формируем сообщение
        lines = [hbold("📦 Ваши последние заказы:")]
        for idx, order in enumerate(orders, 1):
            date_str = order.get("Дата/время", "").split()[0] if order.get("Дата/время") else "???"
            items_key = next((k for k in order.keys() if "позици" in k.lower()), None)
            items = order.get(items_key, "")[:100] + "..." if items_key else ""
            
            lines.append(
                f"\n{hbold(f'№{idx}')} — {date_str}\n"
                f"{items}"
            )
        
        await callback.message.answer(
            "\n".join(lines),
            reply_markup=Keyboards.order_history(orders)
        )
    
    async def reorder_callback(self, callback: CallbackQuery, state: FSMContext):
        """Повтор заказа"""
        await callback.answer()
        
        try:
            row_index = int(callback.data.split(":", 1)[1])
            
            # Получаем данные заказа
            worksheet = await self.order_service.sheets_client.get_worksheet(
                self.config["worksheet_name"]
            )
            values = await asyncio.to_thread(worksheet.get_all_values)
            
            if row_index <= 1 or row_index > len(values):
                await callback.message.answer("❌ Заказ не найден.")
                return
            
            headers = values[0]
            row = values[row_index - 1]
            order_data = {headers[j]: (row[j] if j < len(row) else "") 
                         for j in range(len(headers))}
            
            # Подготавливаем данные для повторного заказа
            await state.clear()
            items_key = next((k for k in order_data.keys() if "позици" in k.lower()), None)
            
            await state.update_data(
                fio=order_data.get("ФИО", ""),
                phone=order_data.get("Телефон", ""),
                city=order_data.get("Город", ""),
                items=order_data.get(items_key, "") if items_key else "",
                method=order_data.get("Способ", ""),
                comment=order_data.get("Комментарий", ""),
                order_type="Основной заказ"
            )
            
            data = await state.get_data()
            await callback.message.answer(
                "🔁 Вы выбрали повтор заказа.\n"
                f"{hbold('Отредактируйте список позиций и отправьте его одним сообщением:')}\n\n"
                f"{data.get('items', '')}\n\n"
                f"{hbold('ПРИМЕР ФОРМАТА:')}\n"
                "Экспловер-25шт\n"
                "Хризантема Алтай-20шт\n"
                "Писташ-10шт",
                reply_markup=None
            )
            await state.set_state(OrderState.items_edit)
            
        except Exception as e:
            logger.error(f"Ошибка повтора заказа: {e}")
            await callback.message.answer("❌ Произошла ошибка при загрузке заказа.")
    
    async def fallback(self, message: Message):
        """Обработчик любых других сообщений"""
        await message.answer(
            "Чтобы оформить заказ, нажмите /start и следуйте подсказкам бота."
        )


# ================== ОСНОВНОЙ КЛАСС БОТА ==================
class OrderBot:
    """Главный класс бота"""
    
    def __init__(self):
        self.config = BotConfig.load()
        self.bot = Bot(
            token=self.config["token"],
            default=DefaultBotProperties(parse_mode="HTML")
        )
        self.dp = Dispatcher(storage=MemoryStorage())
        
        # Инициализация компонентов
        self.sheets_client = GoogleSheetsClient(self.config)
        self.profile_manager = ProfileManager(self.sheets_client)
        self.order_service = OrderService(self.sheets_client, self.config)
        
        # Инициализация обработчиков
        self.handlers = OrderHandlers(
            self.bot,
            self.config,
            self.profile_manager,
            self.order_service
        )
        
        # Включаем роутер
        self.dp.include_router(self.handlers.router)
        
        logger.info("Бот инициализирован")
    
    async def run(self):
        """Запуск бота"""
        logger.info("Запуск бота...")
        
        try:
            await self.dp.start_polling(
                self.bot,
                polling_timeout=50,
                allowed_updates=self.dp.resolve_used_update_types()
            )
        except Exception as e:
            logger.error(f"Ошибка при запуске бота: {e}")
            raise
        finally:
            await self.bot.session.close()


# ================== ЗАПУСК ==================
if __name__ == "__main__":
    bot = OrderBot()
    asyncio.run(bot.run())