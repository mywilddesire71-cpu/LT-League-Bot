"""Administration of local publication banners and schedule signature."""

from html import escape

from aiogram import Bot, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import MenuCB, PublicationEmojiCB
from bot.context import AppContext
from bot.handlers.admin import _answer, _edit_or_send, _require_admin
from services.publication_media import BANNER_TYPES, MAX_BANNER_BYTES, BannerUpload


class PublicationMediaCB(CallbackData, prefix="pubmedia"):
    action: str
    kind: str = ""


class PublicationMediaStates(StatesGroup):
    upload = State()
    signature = State()


def register_publication_media_handlers(router: Router) -> None:
    @router.callback_query(PublicationMediaCB.filter())
    async def on_media(
        callback: CallbackQuery, callback_data: PublicationMediaCB, app: AppContext, state: FSMContext, bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        action, kind = callback_data.action, callback_data.kind
        builder = InlineKeyboardBuilder()
        if action == "signature":
            await state.set_state(PublicationMediaStates.signature)
            text = f"Текущая подпись расписания — {escape(await app.media.signature())}. Отправьте новый @username."
            builder.button(text="⬅️ К оформлению", callback_data=PublicationEmojiCB(action="menu"))
        elif action == "menu":
            text = "<b>🖼 Баннеры публикаций</b>"
            for item in BANNER_TYPES:
                builder.button(text=item, callback_data=PublicationMediaCB(action="view", kind=item))
            builder.button(text="⬅️ К настройкам", callback_data=MenuCB(action="settings"))
        elif kind in BANNER_TYPES and action in {"view", "upload", "preview", "delete"}:
            if action == "delete":
                await app.media.delete(kind)
            current = await app.media.configured(kind)
            if action == "preview" and current:
                try:
                    banner = await app.media.get(kind)
                    if banner is None:
                        await _answer(callback, "Баннер уже удалён.", show_alert=True)
                        return
                    await bot.send_photo(callback.from_user.id, BufferedInputFile(banner.content, banner.name))
                except OSError:
                    await _answer(callback, "Файл баннера недоступен. Замените или удалите баннер.", show_alert=True)
                except TelegramAPIError:
                    await _answer(callback, "Telegram отклонил предпросмотр баннера.", show_alert=True)
                else:
                    await _answer(callback)
                return
            if action == "upload":
                await state.set_data({"kind": kind})
                await state.set_state(PublicationMediaStates.upload)
                text = f"Отправьте фотографию или файл для {kind}. Принимаются PNG и JPEG до 10 МБ."
            else:
                status = "Баннер назначен." if current else "Баннер не назначен."
                text = f"<b>{kind}</b>\n\n{status}"
                builder.button(
                    text="Заменить" if current else "Загрузить",
                    callback_data=PublicationMediaCB(action="upload", kind=kind),
                )
                if current:
                    builder.button(text="Предпросмотр", callback_data=PublicationMediaCB(action="preview", kind=kind))
                    builder.button(text="Удалить", callback_data=PublicationMediaCB(action="delete", kind=kind))
            builder.button(text="⬅️ К баннерам", callback_data=PublicationMediaCB(action="menu"))
        else:
            await _answer(callback, "Настройка недоступна.", show_alert=True)
            return
        await _answer(callback)
        await _edit_or_send(callback, bot, text, builder.adjust(1).as_markup())

    @router.message(PublicationMediaStates.upload)
    async def on_upload(message: Message, state: FSMContext, app: AppContext, bot: Bot) -> None:
        _require_admin(message.from_user.id, app)
        kind = (await state.get_data()).get("kind")
        if kind not in BANNER_TYPES:
            await state.clear()
            await message.answer("Откройте настройки баннеров заново.")
            return
        asset = message.document or (message.photo[-1] if message.photo else None)
        if asset is None or (asset.file_size and asset.file_size > MAX_BANNER_BYTES):
            await message.answer("Отправьте PNG или JPEG размером до 10 МБ.")
            return
        try:
            with BannerUpload() as buffer:
                await bot.download(asset, destination=buffer)
                await app.media.replace(kind, buffer.getvalue())
        except ValueError as exc:
            await message.answer(str(exc), parse_mode=None)
            return
        except (OSError, TelegramAPIError):
            await message.answer("Не удалось загрузить баннер. Повторите отправку.")
            return
        await state.clear()
        builder = InlineKeyboardBuilder()
        builder.button(text="Предпросмотр", callback_data=PublicationMediaCB(action="preview", kind=kind))
        builder.button(text="К настройке", callback_data=PublicationMediaCB(action="view", kind=kind))
        await message.answer(f"Баннер {kind} сохранён.", reply_markup=builder.as_markup())

    @router.message(PublicationMediaStates.signature)
    async def on_signature(message: Message, state: FSMContext, app: AppContext) -> None:
        _require_admin(message.from_user.id, app)
        try:
            await app.media.set_signature((message.text or "").strip())
        except ValueError as exc:
            await message.answer(str(exc), parse_mode=None)
            return
        await state.clear()
        await message.answer("Подпись сохранена.")

