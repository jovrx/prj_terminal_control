"""Directory suggestions are read and confirmed by the Feishu outbox worker."""

import hashlib
import json
from dataclasses import asdict

from .feishu import FeishuBusy
from .project_suggestions import confirm, detect
from .service import raw_window
from .storage import Conflict, NotFound

PAGE_SIZE = 4


class FeishuProjectSuggestions:
    def __init__(self, cards):
        self.cards, self.store = cards, cards.store

    def _scan(self, settings, user, chat, terminal_id=""):
        targets = [
            t["terminal_id"]
            for t in self.store.list_terminals()
            if not t["project_id"]
            and t["visible"]
            and (not terminal_id or t["terminal_id"] == terminal_id)
        ]
        return self.cards._context(
            settings,
            user,
            chat,
            kind="project_suggestion_scan",
            source_terminal=terminal_id,
            scan_terminal_ids=targets,
        )

    def elements(self, settings, user, chat, terminal_id=""):
        from .feishu_cards import button, row, text_block

        if not self.store.list_projects():
            return []
        token = self._scan(settings, user, chat, terminal_id)
        context = self.store.feishu_card(token, self.cards.clock())
        elements = []
        if context["scan_terminal_ids"]:
            elements.append(
                text_block("自动检测发现匹配项目时会发送建议，也可手动检测项目归属。", muted=True)
            )
        elements.append(
            row(
                button(
                    "检测项目归属",
                    token,
                    "detect_project_assignment",
                    auto_detect=bool(context["scan_terminal_ids"]),
                )
            )
        )
        return elements

    def auto(self, settings, content):
        if not isinstance(content, (dict, list)):
            return
        if isinstance(content, list):
            for item in content:
                self.auto(settings, item)
            return
        if content.get("tag") == "button":
            for behavior in content.get("behaviors", []):
                value = behavior.get("value", {})
                if value.get("action") == "detect_project_assignment" and value.get("auto_detect"):
                    token = value["token"]
                    context = self.store.feishu_card(token, self.cards.clock())
                    if not self._authorized(settings, token, context):
                        continue
                    scope = [
                        settings.app_id,
                        context["user_id"],
                        context["chat_id"],
                        context.get("bound_project"),
                        sorted(context["scan_terminal_ids"]),
                        [(p["project_id"], p["directory"]) for p in self.store.list_projects()],
                    ]
                    digest = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
                    claim = "project-suggestion-auto-scope:" + digest
                    if self.store.claim_capture_request(
                        claim,
                        self.cards.clock(),
                        ttl_seconds=600,
                    ):
                        try:
                            self._queue(settings, token, token, automatic=True)
                        except FeishuBusy:
                            # This optional scan must not reject an accepted user action.
                            self.store.release_capture_request(claim)
            return
        for item in content.values():
            self.auto(settings, item)

    def _queue(self, settings, token, request_id, *, automatic=False):
        self.cards.send(
            settings,
            "",
            {
                "project_suggestions": token,
                "request_id": request_id,
                "queued_at": self.cards.clock(),
                "automatic": automatic,
            },
        )

    def handle(self, settings, header, event, context, token, operation):
        from .feishu_cards import response

        if operation == "detect_project_assignment":
            if context["kind"] not in {"project_suggestion_scan", "project_suggestion_results"}:
                raise ValueError("wrong suggestion scan context")
            request = self._scan(
                settings, context["user_id"], context["chat_id"], context["source_terminal"]
            )
            self._queue(settings, request, header["event_id"])
            return response("正在检测项目归属，完成后发送建议卡片。")
        if operation == "project_assignment_page":
            if context["kind"] != "project_suggestion_results":
                raise ValueError("wrong suggestion page context")
            page = event["action"]["value"].get("page")
            if type(page) is not int or page < 0:
                raise ValueError("invalid suggestion page")
            return response(
                "项目建议已翻页", self._render(settings, context, context["result"], page)
            )
        if operation not in {"confirm_project_assignment", "manual_project_assignment"}:
            return None
        if context["kind"] != "project_assignment_suggestion":
            raise ValueError("wrong project suggestion context")
        if not self._authorized(settings, token, context):
            raise Conflict("卡片已过期或项目绑定已变化，请重新打开。")
        if operation == "manual_project_assignment":
            target = self.store.get_terminal(context["terminal_id"])
            if not target["present"] or target["project_id"]:
                raise Conflict("终端已关闭或已归入项目，请重新检测。")
            return response(
                "请选择所属项目",
                self.cards.terminal_controls.assignment_form(
                    settings, context["user_id"], context["chat_id"], target
                ),
            )
        if not context.get("project_id"):
            raise ValueError("suggestion has no project")
        self._queue(settings, token, header["event_id"])
        return response("已请求归入项目，核对目录后发送最新卡片。")

    def _authorized(self, settings, token, context):
        return (
            context
            and context["app_id"] == settings.app_id
            and self.store.feishu_card(token, self.cards.clock())
            and self.cards._bound(settings, context["user_id"], context["chat_id"])
            and self.store.feishu_project(settings.app_id) == context.get("bound_project")
        )

    def _render(self, settings, source, result, page=0):
        from .feishu_cards import button, card, row, text_block

        bound = source.get("bound_project")
        suggestions = [
            item
            for item in result["suggestions"]
            if not bound or item["project_id"] == bound["project_id"]
        ]
        issues = [] if bound else result["issues"]
        entries = suggestions + issues
        page = min(page, max(0, (len(entries) - 1) // PAGE_SIZE))
        token = self.cards._context(
            settings,
            source["user_id"],
            source["chat_id"],
            kind="project_suggestion_results",
            source_terminal=source["source_terminal"],
            result={**result, "suggestions": suggestions, "issues": issues},
        )
        elements = [text_block("根据终端当前目录给出建议，点击「归入此项目」后保存。")]
        for item in entries[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]:
            try:
                target = self.store.get_terminal(item["terminal_id"])
            except NotFound:
                continue
            candidate = self.cards._context(
                settings,
                source["user_id"],
                source["chat_id"],
                kind="project_assignment_suggestion",
                terminal_id=target["terminal_id"],
                identity=asdict(raw_window(target)),
                directory=item.get("directory"),
                project_id=item.get("project_id"),
                source_terminal=source["source_terminal"],
            )
            text = f"终端：{item['terminal_name']}"
            if item.get("directory"):
                text += f"\n当前目录：{item['directory']}"
            if item.get("project_id"):
                text += f"\n建议项目：{item['project_name']}\n项目目录：{item['project_directory']}"
                text += "\n匹配依据：" + (
                    "当前目录与项目根目录一致"
                    if item["match_kind"] == "exact"
                    else "当前目录位于该项目目录下"
                )
                controls = [button("归入此项目", candidate, "confirm_project_assignment")]
            else:
                text += "\n" + item["reason"]
                controls = []
            if not bound:
                controls.append(button("手动选择", candidate, "manual_project_assignment"))
            elements.extend([text_block(text), row(*controls)])
        if not entries:
            elements.append(
                text_block("未发现可归入绑定项目的终端。" if bound else "当前没有待归类的终端。")
            )
            if bound and result["unreadable"]:
                elements.append(
                    text_block(
                        f"有 {result['unreadable']} 个未分组终端的目录无法读取，可重新检测。"
                    )
                )
        navigation = []
        if page:
            navigation.append(button("上一页", token, "project_assignment_page", page=page - 1))
        if (page + 1) * PAGE_SIZE < len(entries):
            navigation.append(button("下一页", token, "project_assignment_page", page=page + 1))
        if navigation:
            elements.append(row(*navigation))
        elements.append(
            row(
                button("重新检测", token, "detect_project_assignment"),
                button("返回终端", token, "console"),
            )
        )
        return card("项目归属建议", elements)

    def deliver(self, settings, payload, notifier, manager):
        token = payload["project_suggestions"]
        context = self.store.feishu_card(token, self.cards.clock())

        def authorized():
            return self._authorized(settings, token, context) and (
                0 <= self.cards.clock() - payload["queued_at"] <= 120
            )

        if not authorized() or not self.store.claim_capture_request(
            f"project-suggestion:{settings.app_id}:{token}:{payload['request_id']}",
            self.cards.clock(),
        ):
            return
        try:
            if context["kind"] == "project_suggestion_scan":
                result = detect(
                    manager, terminal_ids=context["scan_terminal_ids"], guard=authorized
                )
                if not authorized():
                    return
                bound = context.get("bound_project")
                if payload.get("automatic") and not any(
                    not bound or item["project_id"] == bound["project_id"]
                    for item in result["suggestions"]
                ):
                    return
                content = self._render(settings, context, result)
            elif context["kind"] == "project_assignment_suggestion":
                bound = context.get("bound_project")
                if bound and context["project_id"] != bound["project_id"]:
                    raise Conflict("建议项目与机器人绑定项目不一致，请重新检测。")
                confirm(
                    manager,
                    context["terminal_id"],
                    context["project_id"],
                    guard=authorized,
                    identity=context["identity"],
                    expected_directory=context["directory"],
                )
                with self.store.lock:
                    if not authorized():
                        return
                    self.store.db.execute(
                        "DELETE FROM feishu_card_contexts WHERE token=?", (token,)
                    )
                    if bound:
                        content = self.cards._console(
                            settings, context["user_id"], context["chat_id"]
                        )
                    elif context["source_terminal"]:
                        target = next(
                            t
                            for t in self.store.list_terminals()
                            if t["terminal_id"] == context["terminal_id"]
                        )
                        content = self.cards._workspace(
                            settings, context["user_id"], context["chat_id"], target
                        )
                    else:
                        content = self.cards._listing(
                            settings, context["user_id"], context["chat_id"]
                        )
            else:
                return
            # The consumed confirmation remains valid for this one delivery only.
            if not self.cards._bound(
                settings, context["user_id"], context["chat_id"]
            ) or self.store.feishu_project(settings.app_id) != context.get("bound_project"):
                return
            notifier.send_card(context["chat_id"], content, uuid="project-suggestion:" + token)
            self.auto(settings, content)
        except (Conflict, NotFound, ValueError) as exc:
            if authorized():
                notifier.send_text(
                    context["chat_id"],
                    str(exc) if isinstance(exc, Conflict) else "项目或终端已变化，请重新检测。",
                    uuid="project-suggestion-error:" + token,
                )
