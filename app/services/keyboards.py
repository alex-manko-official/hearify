"""Инлайн-клавиатуры под расшифровкой.

CallbackData через aiogram.filters.callback_data: даёт типизацию и защиту от
коллизий между разными действиями. Ключ сообщения (inline_message_id или
chat+message) в data НЕ кладём — он приходит в самом CallbackQuery.

Цвет: `style` у InlineKeyboardButton — единственный способ задать цвет, который
Telegram разрешает ботам. Значение проверяется жёстко: неизвестное роняет весь
запрос с "Invalid button style specified", поэтому допустимые значения
закреплены тестом.

Палитра, а не украшательство. Цвет несёт ровно три смысла, и кнопки
раскрашены по действию, а не по порядку:

  primary (синий)  — ведёт дальше: открывает подменю или создаёт новый текст.
                     Timestamps, Translate, Summarize, Transcribe as…, Back.
  success (зелёный)— текст готов, действие вернуло полезный результат.
                     Translate во фразе «вот твой перевод», результат в подменю.
  danger  (красный)— необратимо: удаляет или перезаписывает расшифровку.
                     Delete.

Ничего нейтрального здесь не осталось намеренно: серые кнопки вперемешку с
цветными читаются как недоделка, а не как «по умолчанию».
"""

from __future__ import annotations

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


class TranscriptAction(CallbackData, prefix="t"):
    """Действие над расшифровкой.

    action: times | delete | rerun | back | translate | summarize
    arg:    для rerun — язык ('ru', 'en', 'auto'); иначе пусто
    """

    action: str
    arg: str = ""


ACTION_TIMES = "times"
ACTION_DELETE = "delete"
ACTION_RERUN = "rerun"
ACTION_BACK = "back"
ACTION_TRANSLATE = "translate"
ACTION_SUMMARIZE = "summarize"

# Действия, которым нужна модель. На CPU они отвечают заглушкой.
GPU_ONLY = {ACTION_TRANSLATE, ACTION_SUMMARIZE}

# Значения, которые принимает Telegram. Пустая строка = цвет по умолчанию.
STYLE_DANGER = "danger"
STYLE_SUCCESS = "success"
STYLE_PRIMARY = "primary"


def _btn(
    label: str, action: str, arg: str = "", *, style: str | None = None
) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=label,
        callback_data=TranscriptAction(action=action, arg=arg).pack(),
        style=style,
    )


def main_keyboard(
    *, timestamps_visible: bool, gpu_actions: bool, can_rerun: bool = True
) -> InlineKeyboardMarkup:
    """Клавиатура под готовой расшифровкой.

    Порядок: разовые действия сверху, самое частое (переключение вида) первым,
    разрушительное — последним и во всю ширину, чтобы палец не попадал в него,
    целясь в соседнюю кнопку.
    """
    rows: list[list[InlineKeyboardButton]] = [
        [
            _btn(
                "📄 Plain text" if timestamps_visible else "⏱ Timestamps",
                ACTION_TIMES,
                "plain" if timestamps_visible else "times",
                style=STYLE_PRIMARY,
            )
        ]
    ]

    if gpu_actions:
        # One button per row: these are the two actions people actually reach for.
        rows.append([_btn("🌐 Translate", ACTION_TRANSLATE, style=STYLE_PRIMARY)])
        rows.append([_btn("📝 Summarize", ACTION_SUMMARIZE, style=STYLE_PRIMARY)])

    if can_rerun:
        rows.append([_btn("🔁 Transcribe as…", ACTION_RERUN, style=STYLE_PRIMARY)])

    # Destructive and last: full width, red, separated from everything else.
    rows.append([_btn("🗑 Delete", ACTION_DELETE, style=STYLE_DANGER)])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def rerun_keyboard(*, timestamps_visible: bool, gpu_actions: bool) -> InlineKeyboardMarkup:
    """Выбор языка для повторного распознавания."""
    langs = [("🇷🇺 RU", "ru"), ("🇬🇧 EN", "en"), ("🌍 Auto", "auto")]
    rows = [[_btn(label, ACTION_RERUN, lang, style=STYLE_PRIMARY) for label, lang in langs]]
    rows.append([_btn("← Back", ACTION_BACK, style=STYLE_PRIMARY)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_keyboard(*, timestamps_visible: bool, gpu_actions: bool) -> InlineKeyboardMarkup:
    """Назад к основным действиям."""
    return main_keyboard(timestamps_visible=timestamps_visible, gpu_actions=gpu_actions)


TRANSLATE_LANGS = [("🇬🇧 English", "en"), ("🇷🇺 Russian", "ru")]


def translate_keyboard(*, timestamps_visible: bool) -> InlineKeyboardMarkup:
    """Language choice for translation: picking a language is the useful step."""
    rows = [
        [
            _btn(label, ACTION_TRANSLATE, code, style=STYLE_SUCCESS)
            for label, code in TRANSLATE_LANGS
        ]
    ]
    rows.append([_btn("← Back", ACTION_BACK, style=STYLE_PRIMARY)])
    return InlineKeyboardMarkup(inline_keyboard=rows)
