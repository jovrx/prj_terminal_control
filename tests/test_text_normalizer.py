from terminal_agent.text_normalizer import (
    clean_result_text,
    decode_bytes,
    normalize_terminal_text,
    present_result_text,
)


def test_normalize_removes_vt_color_and_osc_hyperlink_sequences():
    value = "\x1b[32mOK\x1b[0m \x1b]8;;https://example.test\x07link\x1b]8;;\x07"

    result = normalize_terminal_text(value)

    assert result.text == "OK link"
    assert result.ansi_sequences == 4


def test_normalize_keeps_last_carriage_return_redraw():
    assert normalize_terminal_text("checking 1%\rchecking 100%\r").text == "checking 100%"


def test_clean_result_text_removes_protocol_and_markdown_wrappers():
    value = "<analysis>\ninternal\n</analysis>\n```json\n{\"passed\": 2}\n```\n[report](https://example.test)"

    assert clean_result_text(value) == '{"passed": 2}\nreport (https://example.test)'


def test_decode_bytes_prefers_valid_utf8_and_supports_gb18030():
    decoded_utf8 = decode_bytes(bytes.fromhex("e4b8ade69687"))
    assert decoded_utf8.text == "中文"
    assert decoded_utf8.encoding == "utf-8"
    decoded = decode_bytes(bytes.fromhex("d6d0cec4"))
    assert decoded.text == "中文"
    assert decoded.encoding == "gb18030"
    assert decoded.replacement_chars == 0


def test_complete_json_keeps_literal_markup_numbers_duplicate_keys_and_escapes():
    raw = (
        r'{"value":9007199254740993,"value":1e+400,'
        r'"text":"**[file](path)** <analysis>x</analysis> \u4e2d","items":[[],{}]}'
    )
    assert clean_result_text(f"```json\n{raw}\n```") == raw
    display = present_result_text(raw)
    assert display.language == "json"
    assert display.text == "\n".join([
        "{",
        '  "value": 9007199254740993,',
        '  "value": 1e+400,',
        r'  "text": "**[file](path)** <analysis>x</analysis> \u4e2d",',
        '  "items": [',
        "    [],",
        "    {}",
        "  ]",
        "}",
    ])


def test_result_preview_keeps_logs_literal_and_omits_remaining_lines():
    raw = "开始\n" + "\n".join(f"    步骤 {number}" for number in range(12))
    display = present_result_text(raw)
    assert display.text == raw and display.language == "text"
    assert display.preview == "\n".join(raw.splitlines()[:8])
    assert present_result_text('{"value":NaN}').language == "text"
    assert present_result_text('{"value":1}', truncated=True).language == "text"
