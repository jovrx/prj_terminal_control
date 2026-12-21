"""Project and terminal selection for the gateway's paired Feishu conversations."""

import logging
import re

from pydantic import ValidationError

from .feishu_autonomous import FeishuAutonomousControls
from .feishu_cards import TASK_STATES, button, card, form_button, plain, response, row, text_block
from .fleet_autonomous import OWNER, TARGET
from .roadmap import MAX_STEPS
from .storage import Conflict

PAGE_SIZE = 6
TASK = re.compile(r"多机任务\s*[:：]\s*(.*)", re.S)
STOP = re.compile(r"多机停止跟踪(?:\s+(.*))?", re.S)
log = logging.getLogger(__name__)


class FeishuFleetControls:
    def __init__(self, gateway, cards):
        self.gateway, self.cards, self.store = gateway, cards, gateway.store

    def guard(self, key):
        if not self.store.feishu_bound(*key):
            raise Conflict("请先在此私聊绑定飞书机器人。")
        if self.store.feishu_project(key[0]) or self.store.feishu_terminal(key[0]):
            raise Conflict("机器人已固定项目或终端，请解除固定绑定后使用多机项目。")

    def message(self, settings, key, chat_type, message_id, text):
        task = TASK.fullmatch(text)
        stop = STOP.fullmatch(text)
        if text not in {"多机项目", "多机自动开发"} and not task and not stop:
            return None
        if chat_type != "p2p":
            return "请在已绑定的飞书私聊中使用多机项目。"
        try:
            self.guard(key)
            if text == "多机自动开发":
                return {"card": self.autonomous_history(settings, key)}
            if stop:
                task_id = (stop[1] or "").lower().strip()
                if not re.fullmatch(r"[a-f0-9]{8}(?:[a-f0-9]{24})?", task_id):
                    return "发送「多机停止跟踪 任务编号」，任务编号见任务回执。"
                return self.confirm_stop(settings, key, task_id)
            if not task:
                return {"card": self.projects(settings, key)}
            task_id, created = self.gateway.queue(key, message_id, task[1])
            if not created:
                return f"多机任务 {task_id[:8]} 已受理。"
            return (
                f"多机任务 {task_id[:8]} 已排队。\n"
                f"需要停止跟踪时，发送「多机停止跟踪 {task_id[:8]}」。"
            )
        except Conflict as exc:
            return str(exc)
        except ValidationError:
            return "请输入 1 至 1000 字的有效任务正文。"

    @staticmethod
    def page(items, page):
        last = max(0, (len(items) - 1) // PAGE_SIZE)
        page = min(max(page, 0), last)
        start = page * PAGE_SIZE
        return items[start:start + PAGE_SIZE], page, last

    @staticmethod
    def navigation(token, action, page, last):
        buttons = []
        if page:
            buttons.append(button("上一页", token, action, page=page - 1))
        if page < last:
            buttons.append(button("下一页", token, action, page=page + 1))
        return [row(*buttons)] if buttons else []

    def projects(self, settings, key, page=0):
        projects = [
            (machine_id, snapshot.name, project)
            for machine_id, snapshot in self.gateway.inventory().items()
            for project in snapshot.projects
        ]
        projects.sort(key=lambda p: (not self.gateway.online(p[0]), p[1], p[2].name, p[0]))
        shown, page, last = self.page(projects, page)
        token = self.cards._context(
            settings, *key[1:], kind="fleet_projects",
            targets=[[machine_id, project.project_id] for machine_id, _, project in shown],
        )
        elements = []
        for index, (machine_id, name, project) in enumerate(shown):
            label = f"{project.name} · {name}（{machine_id}）"
            if self.gateway.online(machine_id):
                elements.append(row(text_block(label), button(
                    "选择项目", token, "fleet_project", index=index,
                )))
            else:
                elements.append(text_block(f"{label} · 离线"))
        if not elements:
            elements.append(text_block("暂无可见项目。请在执行机器上登记项目并连接网关。"))
        elements.extend(self.navigation(token, "fleet_projects", page, last))
        elements.append(button("刷新项目", token, "fleet_projects", page=page))
        return card("多机项目", elements)

    def terminals(self, settings, key, machine_id, project_id, page=0):
        name, project, terminals = self.gateway.target(machine_id, project_id)
        shown, page, last = self.page(terminals, page)
        token = self.cards._context(
            settings, *key[1:], kind="fleet_terminals", machine_id=machine_id,
            project_id=project_id,
            targets=[[t.terminal_id, t.agent] for t in shown if t.ready],
        )
        elements = []
        index = 0
        for terminal in shown:
            label = f"{terminal.name} · {terminal.agent}"
            if terminal.ready:
                elements.append(row(text_block(label), button(
                    "选择终端", token, "fleet_select", index=index,
                )))
                index += 1
            else:
                elements.append(text_block(f"{label} · 暂不可接收任务"))
        if not elements:
            elements.append(text_block("请在目标机器打开终端，将它分配到此项目并启动 Agent。"))
        elements.extend(self.navigation(token, "fleet_terminals", page, last))
        elements.append(row(
            button("返回项目", token, "fleet_projects", page=0),
            button("刷新终端", token, "fleet_terminals", page=page),
        ))
        return card(f"{project.name} · {name}", elements)

    def action(self, settings, context, operation, value, form_value, token):
        key = (settings.app_id, context["user_id"], context["chat_id"])
        self.guard(key)
        kind = context["kind"]
        if operation.startswith("fleet_autonomous_"):
            return self.autonomous_action(settings, key, context, operation, form_value, token)
        if operation == "fleet_stop" and kind == "fleet_stop_confirmation":
            return response(self.gateway.stop_tracking(key, context["task_id"]))
        if operation == "fleet_projects" and kind in {"fleet_projects", "fleet_terminals"}:
            return response("已刷新", self.projects(settings, key, int(value.get("page", 0))))
        if operation == "fleet_project" and kind == "fleet_projects":
            machine_id, project_id = self.choice(context, value)
            return response("请选择终端", self.terminals(settings, key, machine_id, project_id))
        if kind == "fleet_terminals":
            machine_id, project_id = context["machine_id"], context["project_id"]
            if operation == "fleet_terminals":
                return response("已刷新", self.terminals(
                    settings, key, machine_id, project_id, int(value.get("page", 0)),
                ))
            if operation == "fleet_select":
                terminal_id, agent = self.choice(context, value)
                machine, project, terminal = self.gateway.select(
                    key, machine_id, project_id, terminal_id, agent,
                )
                auto_token = self.cards._context(
                    settings, *key[1:], kind="fleet_autonomous_target", machine_id=machine_id,
                    project_id=project_id, terminal_id=terminal_id, agent=agent,
                )
                return response("已选择终端", card("多机任务", [
                    text_block(f"{project} · {machine} · {terminal}"),
                    text_block("发送「多机任务：你的要求」提交任务。"),
                    button("自动开发", auto_token, "fleet_autonomous_open"),
                    button("切换项目", value["token"], "fleet_projects", page=0),
                ]))
        raise Conflict("请发送「多机项目」重新选择。")

    def autonomous_history(self, settings, key):
        runs = self.store._rows(
            "SELECT run_id,machine_name,project_name,terminal_name FROM fleet_autonomous_runs "
            "WHERE app_id=? AND user_id=? AND chat_id=? "
            "ORDER BY status IN ('COMPLETED','CANCELLED'),updated_at DESC LIMIT 5", key,
        )
        if not runs:
            target = self.gateway.selection(key)
            if target:
                return self.autonomous_panel(settings, key, target)
            return card("多机自动开发", [text_block("发送「多机项目」并选择执行终端。")])
        elements = []
        for run in runs:
            token = self.cards._context(
                settings, *key[1:], kind="fleet_autonomous_status", run_id=run["run_id"],
            )
            label = f"{run['project_name']} · {run['machine_name']} · {run['terminal_name']}"
            elements.append(row(
                text_block(label),
                button("查看进度", token, "fleet_autonomous_refresh"),
            ))
        return card("多机自动开发", elements)

    def autonomous_action(self, settings, key, context, operation, fields, token):
        action = operation.removeprefix("fleet_autonomous_")
        kind = context["kind"]
        service = self.gateway.autonomous
        if kind == "fleet_autonomous_status" and action in {"refresh", "pause", "resume", "cancel"}:
            run = service.control(key, context["run_id"], action)
            return response("计划已更新", self.autonomous_status(settings, key, run))
        if kind not in {"fleet_autonomous_target", "fleet_autonomous_form"}:
            raise Conflict("请重新打开多机自动开发卡片。")
        target = {field: context[field] for field in TARGET}
        if kind == "fleet_autonomous_target":
            if action == "open":
                return response("已打开多机自动开发", self.autonomous_panel(settings, key, target))
            if action in {"plan", "manual"}:
                return response("请填写计划", self.autonomous_form(settings, key, target, action))
            if action == "read":
                run = service.create(key, target, token, roadmap_mode="read")
                return response("正在读取远程路线图", self.autonomous_status(settings, key, run))
        if kind == "fleet_autonomous_form" and action == "submit":
            if context["mode"] == "plan":
                raw = fields.get("version_count")
                if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,3}", raw.strip()):
                    raise Conflict(f"版本数量必须是 1 到 {MAX_STEPS} 之间的整数。")
                count = int(raw)
                if not 1 <= count <= MAX_STEPS:
                    raise Conflict(f"版本数量必须是 1 到 {MAX_STEPS} 之间的整数。")
                run = service.create(key, target, token, roadmap_mode="plan", count=count)
            else:
                steps = FeishuAutonomousControls._parse_manual(fields.get("steps"))
                run = service.create(key, target, token, steps=steps)
            return response("计划已创建", self.autonomous_status(settings, key, run))
        raise Conflict("请重新打开多机自动开发卡片。")

    def autonomous_panel(self, settings, key, target):
        if run := self.gateway.autonomous.active(key, target):
            return self.autonomous_status(settings, key, run)
        name, project, terminal = self.gateway.target(
            target["machine_id"], target["project_id"], target["terminal_id"], require_ready=False,
        )
        token = self.cards._context(
            settings, *key[1:], kind="fleet_autonomous_target", **target,
        )
        return card("多机自动开发", [
            text_block(f"{project.name} · {name} · {terminal.name}"),
            row(button("读取远程 ROADMAP 并启动", token, "fleet_autonomous_read")),
            row(button("让 Agent 规划并启动", token, "fleet_autonomous_plan")),
            row(button("手动填写版本", token, "fleet_autonomous_manual")),
        ])

    def autonomous_form(self, settings, key, target, mode):
        token = self.cards._context(
            settings, *key[1:], kind="fleet_autonomous_form", mode=mode, **target,
        )
        if mode == "plan":
            description = "Agent 会在目标项目写入 ROADMAP.md，规划完成后自动开始执行。"
            field = {
                "tag": "input", "name": "version_count", "label": plain("版本数量"),
                "default_value": "5", "required": True,
            }
        else:
            description = "每个版本用单独一行 --- 分隔。每段第一行填写标题，其余填写开发内容。"
            field = {
                "tag": "input", "name": "steps", "label": plain("版本列表"), "required": True,
                "input_type": "multiline_text", "max_length": 8000, "rows": 8,
            }
        return card("多机自动开发", [
            text_block(description),
            {"tag": "form", "name": "fleet_autonomous_form", "elements": [
                field,
                form_button(
                    "启动自动开发", token, "fleet_autonomous_submit", type="primary_filled",
                ),
            ]},
        ])

    def autonomous_status(self, settings, key, run):
        token = self.cards._context(
            settings, *key[1:], kind="fleet_autonomous_status", run_id=run["run_id"],
        )
        status = run["status"]
        label = {
            "PLANNING": "准备路线图中", "RUNNING": "执行中", "PAUSED": "已暂停",
            "WAITING_MANUAL": "等待人工处理", "FAILED": "失败，可恢复",
            "COMPLETED": "已完成", "CANCELLED": "已取消",
        }[status]
        completed = sum(step["status"] == "COMPLETED" for step in run["steps"])
        elements = [
            text_block(f"{run['project_name']} · {run['machine_name']} · {run['terminal_name']}"),
            text_block(f"{label} · 已完成 {completed}/{len(run['steps'])} 个版本" if run["steps"]
                       else label),
        ]
        if not self.gateway.online(run["machine_id"]):
            elements.append(text_block("执行节点离线。"))
        if run["last_error"]:
            elements.append(text_block(run["last_error"]))
        steps = run["steps"]
        shown = steps[max(0, completed - 1):completed + 5]
        if shown:
            step_labels = {"PENDING": "待执行", "RUNNING": "已派发", "COMPLETED": "已完成"}
            elements.append(text_block("\n".join(
                f"{step['step_no'] + 1}. {step['title']} · "
                + (TASK_STATES.get(step["task_status"], step_labels[step["status"]])
                   if step["status"] == "RUNNING" else step_labels[step["status"]])
                for step in shown
            )))
        controls = [button("刷新进度", token, "fleet_autonomous_refresh")]
        if status in {"PLANNING", "RUNNING"}:
            controls.append(button("暂停后续版本", token, "fleet_autonomous_pause"))
        if status in {"PAUSED", "WAITING_MANUAL", "FAILED"}:
            controls.append(button("恢复计划", token, "fleet_autonomous_resume"))
        if status not in {"COMPLETED", "CANCELLED"}:
            controls.append(button("取消计划", token, "fleet_autonomous_cancel"))
            elements.append(text_block(
                "取消会撤回待派发版本并停止跟踪。已启动的 Agent 会继续运行。"
            ))
        elements.extend(row(*controls[i:i + 2]) for i in range(0, len(controls), 2))
        return card("多机自动开发计划", elements, "green" if status == "COMPLETED" else "blue")

    def confirm_stop(self, settings, key, task_id):
        task = self.gateway.owned_task(key, task_id)
        if task["finished"]:
            return "此任务的跟踪已结束。"
        if task["stopping"]:
            return "已请求停止跟踪，正在等待执行节点确认。"
        token = self.cards._context(
            settings, *key[1:], kind="fleet_stop_confirmation", task_id=task["task_id"],
        )
        return {"card": card("停止跟踪多机任务", [
            text_block(f"{task['task_id'][:8]} · {task['project_name']} · {task['machine_name']}"),
            text_block("仍在排队的任务将撤回。已启动的 Agent 会继续运行。"),
            button("确认停止跟踪", token, "fleet_stop"),
        ])}

    @staticmethod
    def choice(context, value):
        index = value.get("index")
        if type(index) is not int or not 0 <= index < len(context["targets"]):
            raise Conflict("选项已失效，请刷新项目列表。")
        return context["targets"][index]

    def flush(self, settings, notifier):
        self.flush_notice(settings, notifier)
        self.flush_image(settings, notifier)
        self.flush_autonomous_notice(settings, notifier)

    def flush_autonomous_notice(self, settings, notifier):
        service = self.gateway.autonomous
        if not (notice := service.pending_notice(settings.app_id)):
            return
        key = tuple(notice[field] for field in OWNER)
        try:
            if service.authorized(key):
                run = service.detail(notice["run_id"], key)
                notifier.send_card(
                    notice["chat_id"], self.autonomous_status(settings, key, run),
                    uuid=f"fleet-autonomous:{run['run_id']}:{run['revision']}",
                )
        except Exception:
            service.finish_notice(notice, retry=True)
            log.warning("Feishu fleet development card delivery queued for retry")
        else:
            service.finish_notice(notice)

    def flush_notice(self, settings, notifier):
        if not (notice := self.gateway.pending_notice(settings.app_id)):
            return
        if self.store.feishu_bound(settings.app_id, notice["user_id"], notice["chat_id"]):
            task_id, status = notice["task_id"], notice["status"]
            label = "未受理" if status == "REJECTED" else TASK_STATES.get(status, status)
            text = (
                f"多机任务 {task_id[:8]} · {notice['project_name']} · "
                f"{notice['machine_name']} · {label}"
            )
            if notice["result"]:
                text += "\n" + notice["result"]
            notifier.send_text(notice["chat_id"], text, uuid=f"fleet:{task_id}:{status}")
        self.gateway.notice_sent(notice)

    def flush_image(self, settings, notifier):
        image = self.gateway.pending_image(settings.app_id)
        if not image:
            return
        task_id, user_id, chat_id = image["task_id"], image["user_id"], image["chat_id"]
        if not self.store.feishu_bound(settings.app_id, user_id, chat_id):
            self.gateway.finish_image(task_id)
            return
        try:
            image_key = image["image_key"]
            if not image_key:
                image_key = notifier.upload_image(image["png"])
                self.gateway.image_uploaded(task_id, image_key)
            if self.store.feishu_bound(settings.app_id, user_id, chat_id):
                caption = f"{task_id[:8]} · {image['project_name']} · {image['machine_name']}"
                notifier.send_card(chat_id, card("多机任务结果截图", [
                    text_block(caption),
                    {
                        "tag": "img", "img_key": image_key, "alt": plain("任务结果截图"),
                        "preview": True, "scale_type": "fit_horizontal",
                    },
                ]), uuid=f"fleet:{task_id}:screenshot")
        except Exception:
            self.gateway.retry_image(image)
            log.warning("Feishu fleet result image delivery queued for retry")
        else:
            self.gateway.finish_image(task_id)
