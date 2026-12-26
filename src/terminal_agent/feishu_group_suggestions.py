"""Directory-based assignment in a Feishu project group."""

from .feishu import FeishuBusy
from .feishu_cards import button, card, response, row, text_block
from .feishu_groups import permits
from .fleet_autonomous import OWNER
from .storage import Conflict

RESULT = "fleet_project_suggestions"
SCAN = "fleet_detect_project_assignment"
CONFIRM = "fleet_confirm_project_assignment"
PAGE = "fleet_project_assignment_page"
PAGE_SIZE = 4


class GroupProjectSuggestions:
    def __init__(self, fleet):
        self.fleet, self.gateway, self.cards = fleet, fleet.gateway, fleet.cards
        self.store = fleet.store

    def control(self, token, machine_id):
        if self.gateway.project_assignment_supported(machine_id):
            return row(button("检测项目归属", token, SCAN))
        return text_block("更新目标机器的执行节点后可检测项目归属。", muted=True)

    def auto(self, settings, key, revision):
        with self.store.lock:
            route = self.fleet.group(key)
            if (
                not route or route["route_id"] != revision or not permits(route, key[1])
                or not self.gateway.online(route["machine_id"])
                or not self.gateway.project_assignment_supported(route["machine_id"])
                or not self.gateway.has_ungrouped_terminals(route["machine_id"])
            ):
                return
            claim = f"group-project-suggestion-auto:{':'.join(key)}:{revision}"
            if not self.store.claim_capture_request(claim, self.cards.clock(), ttl_seconds=60):
                return
            token = self.fleet.context(
                settings, key, kind="fleet_project_suggestion_scan",
                machine_id=route["machine_id"], project_id=route["project_id"],
            )
            try:
                self.queue(settings, token, token, automatic=True)
            except FeishuBusy:
                self.store.release_capture_request(claim)

    def queue(self, settings, token, event_id, *, index=None, automatic=False):
        if not isinstance(event_id, str) or not 1 <= len(event_id) <= 200:
            raise ValueError("invalid event id")
        self.cards.send(settings, "", {
            "group_project_suggestions": token, "request_id": event_id,
            "queued_at": self.cards.clock(), "index": index, "automatic": automatic,
        })

    def action(self, settings, context, operation, value, token, event_id):
        kind = context["kind"]
        if operation == SCAN and kind in {"fleet_terminals", "fleet_workspace", RESULT}:
            self.queue(settings, token, event_id)
            return response("正在检测项目归属，完成后将在本群发送结果。")
        if kind == RESULT:
            if operation == PAGE:
                page = value.get("page")
                if type(page) is not int or page < 0:
                    raise ValueError("invalid suggestion page")
                return response("项目建议已翻页", self.render(token, context, page))
            if operation == CONFIRM:
                index = value.get("index")
                if type(index) is not int or not 0 <= index < len(context["candidates"]):
                    raise ValueError("invalid project candidate")
                self.queue(settings, token, event_id, index=index)
                return response("正在核对终端目录，归入后将在本群刷新终端列表。")
        return None

    def render(self, token, context, page=0):
        candidates = context["candidates"]
        shown, page, last = self.fleet.page(candidates, page, size=PAGE_SIZE)
        elements = [text_block(f"绑定项目：{context['project_name']}")]
        if shown:
            elements.append(text_block("检测到以下未分组终端，确认后即可在本群使用。"))
        else:
            elements.append(text_block("未发现可归入绑定项目的终端。"))
        for index, item in enumerate(shown, start=page * PAGE_SIZE):
            elements.extend((
                text_block(item["name"]), row(button("归入此项目", token, CONFIRM, index=index)),
            ))
        elements.extend(self.fleet.navigation(token, PAGE, page, last))
        elements.append(row(
            button("重新检测", token, SCAN), button("返回终端", token, "fleet_terminals", page=0),
        ))
        return card("项目归属建议", elements)

    def deliver(self, settings, payload, notifier):
        token = payload["group_project_suggestions"]
        context = self.store.feishu_card(token, self.cards.clock())
        if not context or context["app_id"] != settings.app_id:
            return
        key = tuple(context[field] for field in OWNER)
        machine_id, project_id = context["machine_id"], context["project_id"]
        automatic, index = payload["automatic"], payload["index"]
        claim = f"group-project-suggestion:{settings.app_id}:{payload['request_id']}"

        def valid():
            route = self.fleet.group(key)
            return bool(
                route and route["route_id"] == context["group_route_id"]
                and permits(route, key[1], context)
                and self.store.feishu_card(token, self.cards.clock())
            )

        def authorized():
            return 0 <= self.cards.clock() - payload["queued_at"] <= 120 and valid()

        if not authorized() or not self.store.claim_capture_request(claim, self.cards.clock()):
            return
        try:
            result = self.gateway.request_project_assignment(
                machine_id, project_id, guard=authorized,
                candidate=context["candidates"][index] if index is not None else None,
            )
            if result.error:
                raise Conflict(result.error)
            if automatic and not result.candidates:
                return
            with self.store.lock:
                if not valid():
                    return
                if index is not None:
                    panel = self.fleet.terminals(settings, key, machine_id, project_id)
                else:
                    _, project, _ = self.gateway.target(machine_id, project_id)
                    details = {
                        "kind": RESULT, "machine_id": machine_id, "project_id": project_id,
                        "project_name": project.name,
                        "candidates": [item.model_dump() for item in result.candidates],
                    }
                    result_token = self.fleet.context(settings, key, **details)
                    panel = self.render(result_token, details)
        except Conflict as exc:
            if automatic or not valid():
                return
            panel = card("项目归属", [text_block(str(exc))])
        notifier.send_card(key[2], panel, uuid=claim, valid=valid)
