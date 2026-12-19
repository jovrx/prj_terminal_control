"""Read-only terminal text delivery and clickable links."""

from types import SimpleNamespace

import pytest

from terminal_agent.feishu_cards import terminal_links
from terminal_agent.models import Agent, Observation, Screen, ScreenState, Status, TaskRequest
from terminal_agent.storage import Conflict

from .test_feishu_cards import buttons, click
from .test_feishu_cards import cards_context as cards_context


def request_text(fixture):
    store, target, settings, cards, outgoing = fixture
    workspace = cards._workspace(settings, "ou_owner", "oc_private", store.get_terminal(target))
    result = click(cards, settings, workspace, "查看文字", form="")
    assert result["toast"]["type"] == "success"
    return outgoing[-1][2]


def recorder():
    texts, cards = [], []
    return SimpleNamespace(
        send_text=lambda chat, text, **kw: texts.append((chat, text, kw["uuid"])),
        send_card=lambda chat, card, **kw: cards.append((chat, card, kw["uuid"])),
    ), texts, cards


def output_cards(sent):
    return [item for item in sent if item[2].startswith("terminal-text:")]


def card_markdown(content):
    return next(
        element["content"]
        for element in content["body"]["elements"]
        if element.get("tag") == "markdown"
    )


def unbox(markdown):
    lines = markdown.splitlines()
    return "\n".join(lines[1:-1])


def test_text_callback_only_enqueues_without_creating_task(cards_context):
    store, _, _, _, outgoing = cards_context
    payload = request_text(cards_context)
    assert payload["request_id"] == "click-1"
    assert payload["terminal_text"]["user_id"] == "ou_owner"
    assert len(outgoing) == 1
    assert not store.list_tasks()


def test_text_delivery_preserves_long_unicode_output_and_query_links(cards_context):
    store, _, settings, cards, _ = cards_context
    payload = request_text(cards_context)
    url = "https://example.com/path?q=中文&token=a%2Bb#result"
    nested = "http://localhost:3000/a_(b)"
    text = "汉字😀\n" * 2200 + f"链接：<{url}>。\n({nested})\n{url}\njavascript:alert(1)"
    notifier, texts, sent = recorder()
    captures = []

    def capture(window):
        captures.append(window)
        assert window.hwnd == 10
        return Screen(text=text)

    cards.deliver_terminal_text(settings, payload, notifier, SimpleNamespace(capture=capture))
    assert len(captures) == 1
    cards_sent = output_cards(sent)
    assert not texts
    assert "终端文字" in cards_sent[0][1]["header"]["title"]["content"]
    assert "".join(unbox(card_markdown(item[1])) for item in cards_sent) == text
    assert all(card_markdown(item[1]).startswith("```text\n") for item in cards_sent)
    assert len({item[2] for item in cards_sent}) == len(cards_sent)
    link_card = next(item for item in sent if item[2].startswith("terminal-text-links:"))
    links = [b["behaviors"][0] for b in buttons(link_card[1])]
    assert links == [
        {"type": "open_url", "default_url": url},
        {"type": "open_url", "default_url": nested},
    ]
    assert not store.capturing_windows


@pytest.mark.parametrize("screen", [
    Screen(readable=False, capture_error="secret diagnostic"),
    Screen(text=" \n"),
    Screen(text="private", tabs=2),
    Screen(text="private", panes=2),
])
def test_unavailable_text_suggests_screenshot_and_releases_claim(cards_context, screen):
    store, _, settings, cards, _ = cards_context
    payload = request_text(cards_context)
    notifier, texts, sent = recorder()
    with pytest.raises(Conflict):
        cards.deliver_terminal_text(
            settings, payload, notifier, SimpleNamespace(capture=lambda _: screen)
        )
    assert len(texts) == 1
    assert "查看截图" in texts[0][1]
    assert "secret" not in texts[0][1]
    assert "private" not in texts[0][1]
    assert not sent
    assert not store.capturing_windows


@pytest.mark.parametrize("timing", ["before", "during"])
def test_revoked_binding_does_not_leak_text(cards_context, timing):
    store, _, settings, cards, _ = cards_context
    payload = request_text(cards_context)
    notifier, texts, sent = recorder()
    if timing == "before":
        store.revoke_feishu_bindings(settings.app_id)

    def capture(_):
        assert timing == "during"
        store.revoke_feishu_bindings(settings.app_id)
        return Screen(text="secret output")

    cards.deliver_terminal_text(settings, payload, notifier, SimpleNamespace(capture=capture))
    assert not texts and not sent
    assert not store.capturing_windows


def test_text_read_rejects_changed_terminal_without_capture(cards_context):
    store, target, settings, cards, _ = cards_context
    payload = request_text(cards_context)
    store.observation(target, Observation(Agent.CLAUDE, ScreenState.READY, 0.99, "changed"))
    notifier, texts, _ = recorder()
    with pytest.raises(Conflict):
        cards.deliver_terminal_text(settings, payload, notifier, object())
    assert "身份已变化" in texts[0][1]


@pytest.mark.parametrize("image_key", ["", "img_saved"])
def test_completed_result_offers_current_text_without_changing_task(cards_context, image_key):
    store, target, settings, cards, outgoing = cards_context
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="test"),
        feishu_origin={"app_id": settings.app_id, "user_id": "ou_owner", "chat_id": "oc_private"},
    )
    for status in (Status.LOCATING, Status.READY, Status.SENDING, Status.COMPLETED):
        store.transition(task["task_id"], status, "fixture")
    content = cards.result_card(settings, "ou_owner", "oc_private", task["task_id"], image_key)
    click(cards, settings, content, "查看文字")
    notifier, texts, sent = recorder()
    cards.deliver_terminal_text(
        settings, outgoing[-1][2], notifier,
        SimpleNamespace(capture=lambda _: Screen(text="current output")),
    )
    assert not texts
    assert unbox(card_markdown(output_cards(sent)[0][1])) == "current output"
    assert "当前" in output_cards(sent)[0][1]["body"]["elements"][0]["text"]["content"]
    assert store.get_task(task["task_id"])["status"] == "COMPLETED"


def test_text_checks_task_route_before_capture(cards_context):
    _, _, settings, cards, _ = cards_context
    payload = request_text(cards_context)
    payload["terminal_text"]["task_id"] = "not-owned"
    notifier, texts, sent = recorder()
    cards.deliver_terminal_text(settings, payload, notifier, object())
    assert not texts and not sent


def test_text_read_releases_claim_and_hides_backend_exception(cards_context):
    store, _, settings, cards, _ = cards_context
    payload = request_text(cards_context)
    notifier, texts, sent = recorder()

    def capture(_):
        raise RuntimeError("secret backend detail")

    with pytest.raises(RuntimeError, match="secret backend detail"):
        cards.deliver_terminal_text(settings, payload, notifier, SimpleNamespace(capture=capture))
    assert not store.capturing_windows
    assert not sent
    assert "secret" not in texts[0][1]
    assert "查看截图" in texts[0][1]


def test_text_read_does_not_clear_another_capture_claim(cards_context):
    store, target, settings, cards, _ = cards_context
    payload = request_text(cards_context)
    store.capturing_windows.add(target)
    notifier, texts, sent = recorder()
    with pytest.raises(Conflict, match="正在读取或截图"):
        cards.deliver_terminal_text(settings, payload, notifier, object())
    assert store.capturing_windows == {target}
    assert not sent


def test_link_card_limits_buttons_and_keeps_all_urls_in_text(cards_context):
    _, _, settings, cards, _ = cards_context
    payload = request_text(cards_context)
    urls = [f"https://example.com/{index}" for index in range(12)]
    notifier, texts, sent = recorder()
    cards.deliver_terminal_text(
        settings, payload, notifier,
        SimpleNamespace(capture=lambda _: Screen(text="\n".join(urls))),
    )
    assert not texts
    assert unbox(card_markdown(output_cards(sent)[0][1])) == "\n".join(urls)
    link_card = next(item for item in sent if item[2].startswith("terminal-text-links:"))
    assert len(buttons(link_card[1])) == 10


def test_legacy_native_command_can_read_text_after_recognition_reset(cards_context):
    store, target, settings, cards, outgoing = cards_context
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="/clear"),
        feishu_origin={"app_id": settings.app_id, "user_id": "ou_owner", "chat_id": "oc_private"},
    )
    for status in (Status.LOCATING, Status.READY, Status.SENDING, Status.COMMAND_SENT):
        store.transition(task["task_id"], status, "legacy fixture")
    content = cards.result_card(settings, "ou_owner", "oc_private", task["task_id"])
    store.observation(target, Observation(Agent.UNKNOWN, ScreenState.UNKNOWN, 0, "reset"))
    click(cards, settings, content, "查看文字")
    notifier, texts, sent = recorder()
    cards.deliver_terminal_text(
        settings, outgoing[-1][2], notifier,
        SimpleNamespace(capture=lambda _: Screen(text="native command output")),
    )
    assert not texts
    assert unbox(card_markdown(output_cards(sent)[0][1])) == "native command output"
    assert store.get_task(task["task_id"])["status"] == "COMMAND_SENT"


@pytest.mark.parametrize(("text", "expected"), [
    ("HTTPS://example.com/path?", ["HTTPS://example.com/path?"]),
    ("https://[bad-address/", []),
    ("javascript:alert(1) file:///C:/private", []),
    ("地址：https://example.com/a?token=x%2Fy&state=a:b。", [
        "https://example.com/a?token=x%2Fy&state=a:b",
    ]),
])
def test_terminal_links_preserve_url_syntax_and_ignore_non_web_links(text, expected):
    assert terminal_links(text) == expected
