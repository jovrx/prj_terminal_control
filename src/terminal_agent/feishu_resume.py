"""Feishu's directory-scoped Codex session picker."""

from .codex_sessions import SESSION_ID, list_sessions
from .projects import normalize_directory
from .service import raw_window
from .storage import Conflict, NotFound
from .windows import InputError


class ResumeControls:
    def __init__(self, cards):
        self.cards, self.store = cards, cards.store

    def handle(self, settings, header, event, context, token, operation):
        from .feishu_cards import response

        if operation not in {"resume_open", "resume_submit"}:
            return None
        submit = operation == "resume_submit"
        kinds = {"resume_form"} if submit else {"workspace", "result"}
        if context["agent"] != "codex" or context["kind"] not in kinds:
            raise ValueError("wrong resume context")
        if not self.cards._matches_fixed(settings, context):
            raise Conflict("机器人的终端或项目绑定已变化，请重新打开控制台。")
        session = None
        if submit:
            session = (event["action"].get("form_value") or {}).get("session_id")
            if not isinstance(session, str) or session not in context["resume_options"]:
                raise Conflict("请从当前卡片选择要恢复的会话。")
        request_id = header["event_id"]
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 200:
            raise ValueError("invalid event id")
        self.cards.send(
            settings, event["context"]["open_message_id"],
            {"resume": token, "session": session, "request_id": request_id,
             "queued_at": self.cards.clock()},
        )
        return response("已请求恢复会话。" if submit else "正在读取当前目录的 Codex 会话。")

    def deliver(self, settings, payload, notifier, manager):
        from .feishu_cards import button, card, form_button, row, select, text_block

        now = self.cards.clock()
        token, event_id = payload["resume"], payload["request_id"]
        context = self.store.feishu_card(token, now)

        def authorized():
            return (
                context
                and context["app_id"] == settings.app_id
                and 0 <= self.cards.clock() - payload["queued_at"] <= 120
                and self.store.feishu_card(token, self.cards.clock())
                and self.cards._bound(settings, context["user_id"], context["chat_id"])
                and self.cards._matches_fixed(settings, context)
            )

        if not authorized():
            return
        user, chat = context["user_id"], context["chat_id"]
        session = payload["session"]
        try:
            target = self.cards._target(context["terminal_id"], "codex")
            directory, directory_key = normalize_directory(
                manager.backend.working_directory(raw_window(target))
            )
            if not authorized():
                return
            if session is not None:
                if (
                    context["kind"] != "resume_form"
                    or session not in context["resume_options"]
                    or not SESSION_ID.fullmatch(session)
                    or directory_key != context["resume_directory"]
                    or target.get("project_id") != context.get("resume_project")
                ):
                    raise Conflict("终端目录或会话选项已变化，请重新打开会话列表。")
                result = self.cards._submit_task(
                    settings, user, chat, context, token, event_id, f"/resume {session}"
                )
                content = result["card"]["data"]
            else:
                options = list_sessions(manager.settings, directory)
                if not authorized():
                    return
                elements = [
                    text_block(self.cards._summary(target)),
                    text_block(f"当前目录 · {directory}"),
                ]
                if options:
                    form_token = self.cards._context(
                        settings, user, chat, kind="resume_form",
                        terminal_id=context["terminal_id"],
                        agent="codex", resume_directory=directory_key,
                        resume_project=target.get("project_id"),
                        resume_options=[session_id for session_id, _ in options],
                    )
                    elements.append({
                        "tag": "form", "name": "resume_form", "elements": [
                            select("session_id", "选择要恢复的会话", options),
                            form_button("恢复所选会话", form_token, "resume_submit"),
                        ],
                    })
                else:
                    elements.append(text_block("当前目录没有可恢复的 Codex 会话。"))
                elements.append(row(button("返回终端操作", token, "new_task")))
                content = card("恢复 Codex 会话", elements)
            if authorized():
                notifier.send_card(chat, content, uuid=f"resume:{event_id}")
        except (Conflict, NotFound, InputError, ValueError) as exc:
            if authorized():
                notifier.send_text(chat, str(exc), uuid=f"resume-error:{event_id}")
