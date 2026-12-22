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
            [KeyboardButton(text=t.BTN_ADD_MED), KeyboardButton(text=t.BTN_EDIT)],
            [KeyboardButton(text=t.BTN_MED_LIST), KeyboardButton(text=t.BTN_DOCTOR_PDF)],
            [KeyboardButton(text=t.BTN_INVITE), KeyboardButton(text=t.BTN_SHARE_PHONE, request_contact=True)],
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


def sos_menu() -> ReplyKeyboardMarkup:
    """Режим «Связь с детьми»: три огромные кнопки."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=t.BTN_SEND_LOCATION, request_location=True)],
            [KeyboardButton(text=t.BTN_CALL_CHILDREN)],
            [KeyboardButton(text=t.BTN_SOS_OK)],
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


def sos_answer_button(sos_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="📞 Я на связи, звоню", callback_data=f"sos:ans:{sos_id}")]]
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


def save_for_parent(parents: list[dict]) -> InlineKeyboardMarkup:
    """Когда в семье несколько родителей — для кого эти лекарства."""
    rows = [[InlineKeyboardButton(text=f"✅ Для: {p['full_name'].split()[0]}", callback_data=f"med:save:{p['id']}")]
            for p in parents]
    rows.append([InlineKeyboardButton(text="✅ Для всех родителей", callback_data="med:save:0")])
    rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="med:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def change_actions(change_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="✅ Применить", callback_data=f"chg:ok:{change_id}"),
            InlineKeyboardButton(text="❌ Отмена", callback_data=f"chg:no:{change_id}"),
        ]]
    )


def doctor_period() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="7 дней", callback_data="doc:7"),
            InlineKeyboardButton(text="14 дней", callback_data="doc:14"),
            InlineKeyboardButton(text="30 дней", callback_data="doc:30"),
        ]]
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
