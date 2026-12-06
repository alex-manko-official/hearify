"""Инлайн-клавиатуры под расшифровкой.

CallbackData через aiogram.filters.callback_data: даёт типизацию и защиту от
коллизий между разными действиями. Ключ сообщения (inline_message_id или
chat+message) в data НЕ кладём — он приходит в самом CallbackQuery.

Цвет: `style` у InlineKeyboardButton — единственный способ задать цвет, который
Telegram разрешает ботам. Значение проверяется жёстко: неизвестное роняет весь
запрос с "Invalid button style specified", поэтому допустимые значения
закреплены тестом.

Палитра минимальная, цвет несёт ровно два смысла:

  success (зелёный) — главное действие клавиатуры: Summarize.
  primary (синий)   — навигация: More, Back.
  danger  (красный) — необратимо: Delete.

Всё остальное намеренно без цвета. Действия внутри `More` (Timestamps,
Translate, Transcribe as… и выбор языка) — обычные кнопки: их много, они
равнозначны, и три разных цвета в столбце читались как светофор, а не как
подсказка. Цвет остался там, где он что-то различает: главное действие,
навигация и необратимое удаление.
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
ACTION_MORE = "more"

# Действия, которым нужна модель. На CPU они отвечают заглушкой.
GPU_ONLY = {ACTION_TRANSLATE, ACTION_SUMMARIZE}

# Значения, которые принимает Telegram. Пустая строка = цвет по умолчанию.
STYLE_DANGER = "danger"
STYLE_SUCCESS = "success"
STYLE_PRIMARY = "primary"
# Обычная кнопка: Telegram рисует её в дефолтном цвете темы.
STYLE_PLAIN = None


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
    """The keyboard under a finished transcript.

    Two buttons carry the common cases, everything else lives behind `More`.
    Five full-width rows pushed the transcript itself off the screen on a phone.

        [ 📝 Summarize ] [ ⋯ More ]
        [        🗑 Delete        ]   <- full width, red, last

    `More` is always present: it is the only road to Timestamps and Translate.
    `can_rerun` only decides whether the re-run entry appears *inside* it —
    hiding the whole submenu left those actions unreachable.
    """
    if gpu_actions:
        rows: list[list[InlineKeyboardButton]] = [
            [
                _btn("📝 Summarize", ACTION_SUMMARIZE, style=STYLE_SUCCESS),
                _btn("⋯ More", ACTION_MORE, style=STYLE_PRIMARY),
            ]
        ]
    else:
        # No model means no Summarize. Rather than show one lonely button, the
        # first row becomes the view toggle people press most.
        rows = [
            [
                _toggle_btn(timestamps_visible),
                _btn("⋯ More", ACTION_MORE, style=STYLE_PRIMARY),
            ]
        ]

    # Destructive and last: full width, red, separated from everything else.
    rows.append([_btn("🗑 Delete", ACTION_DELETE, style=STYLE_DANGER)])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def _toggle_btn(timestamps_visible: bool) -> InlineKeyboardButton:
    """Переключатель вида. Обычная кнопка: это второстепенное действие."""
    return _btn(
        "📄 Plain text" if timestamps_visible else "⏱ Timestamps",
        ACTION_TIMES,
        "plain" if timestamps_visible else "times",
    )


def more_keyboard(
    *, timestamps_visible: bool, gpu_actions: bool, can_rerun: bool = True
) -> InlineKeyboardMarkup:
    """Everything that does not fit on the main keyboard.

    The transcript stays above; only the buttons change. Back restores the main
    row without toggling the view. The actions here are plain buttons on
    purpose: they are alternatives of equal weight, and colouring all of them
    made the column read as a traffic light. Only Back navigates, so only Back
    is coloured.
    """
    rows: list[list[InlineKeyboardButton]] = [[_toggle_btn(timestamps_visible)]]

    if gpu_actions:
        rows.append([_btn("🌐 Translate", ACTION_TRANSLATE)])

    if can_rerun:
        rows.append([_btn("🔁 Transcribe as…", ACTION_RERUN)])

    rows.append([_btn("← Back", ACTION_BACK, style=STYLE_PRIMARY)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def rerun_keyboard(*, timestamps_visible: bool, gpu_actions: bool) -> InlineKeyboardMarkup:
    """Выбор языка для повторного распознавания."""
    langs = [("🇷🇺 RU", "ru"), ("🇬🇧 EN", "en"), ("🌍 Auto", "auto")]
    rows = [[_btn(label, ACTION_RERUN, lang) for label, lang in langs]]
    rows.append([_btn("← Back", ACTION_BACK, style=STYLE_PRIMARY)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_keyboard(*, timestamps_visible: bool, gpu_actions: bool) -> InlineKeyboardMarkup:
    """Назад к основным действиям."""
    return main_keyboard(timestamps_visible=timestamps_visible, gpu_actions=gpu_actions)


TRANSLATE_LANGS = [("🇬🇧 English", "en"), ("🇷🇺 Russian", "ru")]


def translate_keyboard(*, timestamps_visible: bool) -> InlineKeyboardMarkup:
    """Language choice for translation.

    The language buttons are plain: they are a pick-list, not a call to action.
    """
    rows = [[_btn(label, ACTION_TRANSLATE, code) for label, code in TRANSLATE_LANGS]]
    rows.append([_btn("← Back", ACTION_BACK, style=STYLE_PRIMARY)])
    return InlineKeyboardMarkup(inline_keyboard=rows)
