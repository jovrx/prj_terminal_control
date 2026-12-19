from terminal_agent.text_normalizer import clean_result_text, decode_bytes, normalize_terminal_text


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
