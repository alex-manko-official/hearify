from app.asr.engine import Segment
from app.services.text import format_reply, segments_to_text


def seg(text: str, start: float, end: float) -> Segment:
    return Segment(start=start, end=end, text=text)


def test_empty() -> None:
    assert segments_to_text([]) == ""


def test_single_segment() -> None:
    assert segments_to_text([seg(" Привет, мир. ", 0, 1)]) == "Привет, мир."


def test_joins_into_paragraph() -> None:
    out = segments_to_text([seg("Первое предложение.", 0, 1), seg("Второе.", 1, 2)])
    assert out == "Первое предложение. Второе."


def test_new_paragraph_on_long_pause() -> None:
    out = segments_to_text([seg("До паузы.", 0, 1), seg("После паузы.", 5, 6)])
    assert out == "До паузы.\n\nПосле паузы."


def test_skips_blank_segments() -> None:
    out = segments_to_text([seg("Текст.", 0, 1), seg("   ", 1, 2), seg("Ещё.", 2, 3)])
    assert out == "Текст. Ещё."


def test_no_duplicate_spaces() -> None:
    out = segments_to_text([seg("слово , другое", 0, 1)])
    assert " ," not in out


def test_truncate_by_sentence() -> None:
    long_text = "Это первое предложение. " * 40
    segs = [seg(long_text, 0, len(long_text))]
    out = segments_to_text(segs, max_chars=200)
    assert len(out) <= 200
    assert out.endswith("…")


def test_truncate_hard_cut() -> None:
    segs = [seg("а" * 500, 0, 1)]
    out = segments_to_text(segs, max_chars=100)
    assert len(out) <= 100


def test_format_empty() -> None:
    assert "No speech" in format_reply("")


def test_format_passthrough() -> None:
    assert format_reply("текст") == "текст"
