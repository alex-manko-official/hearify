from app.services.formatting import bold, code, escape, fit_escaped, plain


def test_escape_html_only() -> None:
    assert escape("<b>a&b</b>") == "&lt;b&gt;a&amp;b&lt;/b&gt;"


def test_escape_keeps_quotes() -> None:
    # quote=False: кавычки не трогаем, в тексте сообщения они безопасны
    assert escape('"x"') == '"x"'


def test_plain_keeps_asterisks_literal() -> None:
    assert plain("a * b _ c ` d") == "a * b _ c ` d"


def test_plain_strips() -> None:
    assert plain("  text  ") == "text"


def test_bold_wraps_and_escapes() -> None:
    assert bold("<x>") == "<b>&lt;x&gt;</b>"


def test_code_wraps_and_escapes() -> None:
    assert code("a<b") == "<code>a&lt;b</code>"


def test_fit_escaped_short_passthrough() -> None:
    assert fit_escaped("short", 100) == "short"


def test_fit_escaped_hard_cut() -> None:
    out = fit_escaped("x" * 500, 100)
    assert len(out) <= 100
    assert out.endswith("…")


def test_fit_escaped_does_not_split_entity() -> None:
    # &amp; целиком должен уложиться либо быть отброшен, но не разрезан
    text = "a" * 96 + "&amp;" + "tail"
    out = fit_escaped(text, 100)
    assert "&am" not in out or out.endswith("…")
    assert out.count("&") == out.count(";")


def test_fit_escaped_does_not_split_tag() -> None:
    # обрезка попадает внутрь тега "<b" -> тег должен быть отброшен целиком
    text = "a" * 95 + "<b>rest"
    out = fit_escaped(text, 98)
    assert out == "a" * 95 + "…"


def test_fit_escaped_keeps_complete_tag() -> None:
    # тег закрылся до границы обрезки -> оставить его можно
    text = "a" * 95 + "<b>rest"
    out = fit_escaped(text, 100)
    assert out == "a" * 95 + "<b>r…"
