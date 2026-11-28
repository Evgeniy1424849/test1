from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from . import texts as t


def child_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=t.BTN_STATUS), KeyboardButton(text=t.BTN_REPORT)],
            [KeyboardButton(text=t.BTN_ADD_MED), KeyboardButton(text=t.BTN_MED_LIST)],
            [KeyboardButton(text=t.BTN_INVITE)],
        ],
        resize_keyboard=True,
    )


def parent_menu() -> ReplyKeyboardMarkup:
    # По одной-две кнопки в ряд — крупно и просто для пожилого человека.
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=t.BTN_MY_MEDS)],
            [KeyboardButton(text=t.BTN_FEELING), KeyboardButton(text=t.BTN_DOCTOR)],
            [KeyboardButton(text=t.BTN_SOS)],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def role_choice() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="👨‍👩‍👧 Я забочусь о родителях", callback_data="role:child")],
            [InlineKeyboardButton(text="👵 Я родитель — у меня есть код", callback_data="role:parent")],
            [InlineKeyboardButton(text="🤝 Присоединиться к семье как ребёнок", callback_data="role:child_join")],
        ]
    )


def taken_button(log_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="✅ Я выпил(а)", callback_data=f"taken:{log_id}")]]
    )


def preview_actions() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Сохранить", callback_data="med:save")],
            [
                InlineKeyboardButton(text="✏️ Ввести заново", callback_data="med:retry"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="med:cancel"),
            ],
        ]
    )


def med_delete_list(meds: list[dict]) -> InlineKeyboardMarkup | None:
    if not meds:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🗑 Удалить «{m['name']}»", callback_data=f"med:del:{m['id']}")]
            for m in meds
        ]
    )
