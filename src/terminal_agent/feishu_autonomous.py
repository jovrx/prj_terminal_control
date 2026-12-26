"""Feishu cards and delivery for sequential autonomous development runs."""

import re
from datetime import datetime, timedelta

from .acceptance import attempt_summary
from .roadmap import (
    MAX_INSTRUCTION_LENGTH,
    MAX_STEPS,
    MAX_TITLE_LENGTH,
    RoadmapError,
    read_roadmap,
)
from .storage import Conflict, NotFound

SUPPORTED_AGENTS = {"codex", "claude", "deepseek"}
SEPARATOR = re.compile(r"^[ \t]*---+[ \t]*\r?$", re.MULTILINE)


def autonomous_menu(token, project, terminal, *, read, plan, manual):
    from .feishu_cards import button, card, row, text_block

    return card("自动开发", [
        text_block(f"项目：{project}"),
        text_block(f"终端：{terminal}"),
        text_block("按版本顺序执行。遇到审批、识别异常或失败时会暂停。", muted=True),
        row(button("读取 ROADMAP 并启动", token, read, type="primary_filled")),
        row(button("让 Agent 规划并启动", token, plan)),
        row(button("手动填写版本", token, manual)),
    ])


def autonomous_form_card(token, mode, operation):
    from .feishu_cards import card, form_button, plain, text_block

    if mode == "plan":
        title, label = "规划并启动自动开发", "开始规划"
        description = "Agent 会先生成项目根目录的 ROADMAP.md，规划任务完成后自动开始执行。"
        field = {
            "tag": "input", "name": "version_count", "required": True,
            "default_value": "5", "label": plain("版本数量"),
            "placeholder": plain(f"1 到 {MAX_STEPS}"),
        }
    else:
        title, label = "手动填写自动开发版本", "启动自动开发"
        description = "每个版本用 --- 分隔。每段第一行是标题，后面填写开发内容、测试和验收标准。"
        field = {
            "tag": "input", "name": "steps", "input_type": "multiline_text",
            "required": True, "max_length": 8000, "rows": 8, "label": plain("版本列表"),
            "placeholder": plain("V1 终端优化\n实现内容和验收标准\n---\nV2 ..."),
        }
    schedule = []
    if operation == "autonomous_manual_submit":
        schedule = [
            {"tag": "input", "name": "scheduled_at", "label": plain("定时启动（可选）"),
             "placeholder": plain("服务端本地时间 YYYY-MM-DD HH:MM，留空立即启动")},
            {"tag": "input", "name": "max_run_minutes", "label": plain("派发时长（可选）"),
             "placeholder": plain("1–10080 分钟，到期暂停后续版本")},
        ]
    return card(title, [
        text_block(description),
        {"tag": "form", "name": f"autonomous_{mode}_form", "elements": [
            field, *schedule, form_button(label, token, operation, type="primary_filled"),
        ]},
    ])


def initialize(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS feishu_autonomous_routes (
            route_id TEXT PRIMARY KEY,
            run_id TEXT UNIQUE,
            plan_id TEXT UNIQUE,
            app_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            last_signature TEXT NOT NULL DEFAULT '',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt REAL NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS feishu_autonomous_routes_chat
            ON feishu_autonomous_routes(app_id, user_id, chat_id, updated_at);
    """)
    columns = store.db.execute("PRAGMA table_info(feishu_autonomous_routes)")
    if "digest_date" not in {row[1] for row in columns}:
        store.db.execute("ALTER TABLE feishu_autonomous_routes ADD COLUMN digest_date TEXT")


def digest_summary(run):
    steps = run["steps"]
    passed = [step for step in steps if step["status"] == "COMPLETED"]
    verified = sum(step["check_status"] == "PASS" for step in passed)
    attempts = run["attempts"]
    retries = len(attempts) - len({a["step_no"] for a in attempts})
    return (
        f"已通过 {len(passed)}/{len(steps)} · 独立检查通过 {verified} · "
        f"仅自报 {len(passed) - verified} · 重复验收 {retries} 次"
    )


class FeishuAutonomousControls:
    def __init__(self, cards):
        self.cards = cards
        self.route_cursor = {}
        self.store = cards.store
        with self.store.lock:
            initialize(self.store)

    @property
    def manager(self):
        manager = getattr(self.cards, "manager", None)
        if manager is None:
            raise Conflict("自动开发服务尚未就绪，请稍后重试。")
        return manager

    def _terminal(self, terminal_id):
        terminal = self.store.get_terminal(terminal_id)
        if not terminal.get("project_id"):
            raise Conflict("自动开发需要先把终端分配到项目。")
        if terminal.get("agent") not in SUPPORTED_AGENTS:
            raise Conflict("此终端尚未识别为 Codex、Claude Code 或 DeepSeek。")
        return terminal

    def _project(self, terminal):
        return self.store.get_project(terminal["project_id"])

    def entry(self, target, token):
        if not target.get("project_id") or target.get("agent") not in SUPPORTED_AGENTS:
            return None
        from .feishu_cards import button, row

        return row(button("自动开发", token, "autonomous_open"))

    def _token(self, settings, user_id, chat_id, *, terminal_id, kind="autonomous", **values):
        return self.cards._context(
            settings,
            user_id,
            chat_id,
            kind=kind,
            terminal_id=terminal_id,
            **values,
        )

    def _authorized(self, settings, context):
        if not context or context.get("kind") not in {"workspace", "autonomous", "autonomous_form"}:
            return False
        if not self.cards._bound(settings, context["user_id"], context["chat_id"]):
            return False
        terminal = self._terminal(context["terminal_id"])
        fixed = self.store.feishu_terminal(settings.app_id)
        if fixed and fixed["terminal_id"] != terminal["terminal_id"]:
            return False
        bound_project = self.store.feishu_project(settings.app_id)
        return not bound_project or terminal["project_id"] == bound_project["project_id"]

    def _route(self, route_id):
        rows = self.store._rows(
            "SELECT * FROM feishu_autonomous_routes WHERE route_id=?", (route_id,)
        )
        if not rows:
            raise NotFound("自动开发计划不存在")
        return rows[0]

    def _route_for_run(self, run_id):
        rows = self.store._rows("SELECT * FROM feishu_autonomous_routes WHERE run_id=?", (run_id,))
        return rows[0] if rows else None

    def _route_for_plan(self, plan_id):
        rows = self.store._rows(
            "SELECT * FROM feishu_autonomous_routes WHERE plan_id=?", (plan_id,)
        )
        return rows[0] if rows else None

    def _register(self, settings, user_id, chat_id, *, run_id=None, plan_id=None):
        if not run_id and not plan_id:
            raise ValueError("run_id or plan_id is required")
        route_id = f"autonomous-{run_id or plan_id}"
        timestamp = self.store._rows("SELECT datetime('now') AS value")[0]["value"]
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO feishu_autonomous_routes("
                "route_id,run_id,plan_id,app_id,user_id,chat_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(route_id) DO UPDATE SET "
                "run_id=excluded.run_id,plan_id=excluded.plan_id,app_id=excluded.app_id,"
                "user_id=excluded.user_id,chat_id=excluded.chat_id,updated_at=excluded.updated_at",
                (
                    route_id,
                    run_id,
                    plan_id,
                    settings.app_id,
                    user_id,
                    chat_id,
                    timestamp,
                    timestamp,
                ),
            )
        return route_id

    @staticmethod
    def _step_text(steps):
        return "\n".join(
            f"{step['step_no'] + 1}. {step['title']} · {step['status']}" for step in steps
        )

    def _plan_snapshot(self, route):
        if route["run_id"]:
            run = self.manager.autonomous.detail(route["run_id"])
            return {"kind": "run", "run": run, "plan": None}
        plan = self.manager.roadmap.detail(route["plan_id"])
        run = plan.get("run")
        if run:
            with self.store.transaction():
                self.store.db.execute(
                    "UPDATE feishu_autonomous_routes SET run_id=?,updated_at=datetime('now') "
                    "WHERE route_id=? AND run_id IS NULL",
                    (run["run_id"], route["route_id"]),
                )
        return {"kind": "plan", "run": run, "plan": plan}

    def _signature(self, snapshot):
        plan = snapshot["plan"]
        run = snapshot["run"]
        if run:
            return "run|{}|{}|{}|{}".format(
                run["status"], run["current_step"], run["last_error"], run["updated_at"]
            )
        return "plan|{}|{}|{}".format(plan["status"], plan["last_error"], plan["updated_at"])

    def _status_label(self, status):
        return {
            "PLANNING": "规划中",
            "RUNNING": "执行中",
            "PAUSED": "已暂停",
            "WAITING_MANUAL": "等待人工处理",
            "FAILED": "失败，可恢复",
            "COMPLETED": "已完成",
            "CANCELLED": "已取消",
        }.get(status, status)

    def _status_card(self, settings, route, snapshot):
        from .feishu_cards import button, card, row, text_block

        plan = snapshot["plan"]
        run = snapshot["run"]
        terminal_id = run["terminal_id"] if run else plan["terminal_id"]
        terminal = self.store.get_terminal(terminal_id)
        project = self.store.get_project((run or plan)["project_id"])
        token = self._token(
            settings,
            route["user_id"],
            route["chat_id"],
            terminal_id=terminal_id,
            route_id=route["route_id"],
        )
        status = run["status"] if run else plan["status"]
        elements = [
            text_block(f"项目：{project['name']}"),
            text_block(f"终端：{self.cards._terminal_name(terminal)}"),
            text_block(f"状态：{self._status_label(status)}"),
        ]
        if plan and not run:
            elements.append(text_block(f"规划版本数：{plan['version_count']}"))
        if run:
            if run["scheduled_at"] and run["scheduled_at"] > self.manager.wall_clock():
                start = datetime.fromtimestamp(run["scheduled_at"])
                elements.append(text_block(f"待定时启动：{start:%Y-%m-%d %H:%M}"))
            if run["dispatch_until"]:
                end = datetime.fromtimestamp(run["dispatch_until"])
                elements.append(text_block(f"派发截止：{end:%Y-%m-%d %H:%M}"))
            total = len(run["steps"])
            elements.append(text_block(f"当前版本：{min(run['current_step'] + 1, total)}/{total}"))
            if summary := attempt_summary(run):
                elements.append(text_block(summary))
            if run["last_error"]:
                elements.append(text_block(f"需要处理：{run['last_error']}"))
            elements.append(text_block(self._step_text(run["steps"]), muted=True))
        elif plan["last_error"]:
            elements.append(text_block(f"需要处理：{plan['last_error']}"))
        controls = []
        if status == "RUNNING" or (run and run.get("waiting_task")):
            controls.append(button("暂停后续版本", token, "autonomous_pause"))
        if status in {"PAUSED", "WAITING_MANUAL", "FAILED"}:
            controls.append(button("恢复当前版本", token, "autonomous_resume"))
        if status not in {"COMPLETED", "CANCELLED"}:
            controls.append(button("取消计划", token, "autonomous_cancel"))
        controls.append(button("刷新进度", token, "autonomous_refresh"))
        elements.extend(row(*controls[i : i + 2]) for i in range(0, len(controls), 2))
        return card("自动开发计划", elements, "green" if status == "COMPLETED" else "blue")

    def panel(self, settings, user_id, chat_id, terminal_id, *, route_id=None):
        terminal = self._terminal(terminal_id)
        if route_id:
            route = self._route(route_id)
            snapshot = self._plan_snapshot(route)
            return self._status_card(settings, route, snapshot)
        existing = self.store._rows(
            "SELECT * FROM feishu_autonomous_routes WHERE app_id=? AND user_id=? AND chat_id=? "
            "AND (run_id IN (SELECT run_id FROM autonomous_runs WHERE terminal_id=? "
            "AND status IN ('RUNNING','PAUSED','WAITING_MANUAL')) OR plan_id IN ("
            "SELECT plan_id FROM roadmap_plans "
            "WHERE terminal_id=? AND status IN ('PLANNING','RUNNING','WAITING_MANUAL'))) "
            "ORDER BY updated_at DESC LIMIT 1",
            (settings.app_id, user_id, chat_id, terminal_id, terminal_id),
        )
        if existing:
            return self._status_card(settings, existing[0], self._plan_snapshot(existing[0]))
        token = self._token(settings, user_id, chat_id, terminal_id=terminal_id)
        project = self._project(terminal)
        return autonomous_menu(
            token, project["name"], self.cards._terminal_name(terminal),
            read="autonomous_roadmap", plan="autonomous_plan_open", manual="autonomous_manual_open",
        )

    def plan_form(self, settings, user_id, chat_id, context):
        token = self._token(
            settings,
            user_id,
            chat_id,
            terminal_id=context["terminal_id"],
            kind="autonomous_form",
        )
        return autonomous_form_card(token, "plan", "autonomous_plan_submit")

    def manual_form(self, settings, user_id, chat_id, context):
        token = self._token(
            settings,
            user_id,
            chat_id,
            terminal_id=context["terminal_id"],
            kind="autonomous_form",
        )
        return autonomous_form_card(token, "manual", "autonomous_manual_submit")

    @staticmethod
    def _parse_manual(raw):
        if not isinstance(raw, str) or len(raw) > 8000:
            raise ValueError("请输入最多 8000 字的版本列表")
        sections = [section for section in SEPARATOR.split(raw) if section.strip()]
        if not sections or len(sections) > MAX_STEPS:
            raise ValueError(f"版本数量必须是 1 到 {MAX_STEPS} 个")
        steps = []
        for index, section in enumerate(sections, start=1):
            lines = section.strip().splitlines()
            title = lines[0].strip() if lines else ""
            instruction = "\n".join(lines[1:]).strip()
            if not title or not instruction:
                raise ValueError(f"第 {index} 个版本必须包含标题和开发内容")
            if len(title) > MAX_TITLE_LENGTH:
                raise ValueError(f"第 {index} 个版本标题超过 {MAX_TITLE_LENGTH} 个字符")
            if len(instruction) > MAX_INSTRUCTION_LENGTH:
                raise ValueError(f"版本“{title}”内容超过 {MAX_INSTRUCTION_LENGTH} 个字符")
            steps.append({"title": title, "instruction": instruction})
        return steps

    def _create_run(self, settings, user_id, chat_id, terminal_id, steps, *, form=None):
        terminal = self._terminal(terminal_id)
        project = self._project(terminal)
        fields = form or {}
        start = str(fields.get("scheduled_at") or "").strip()
        minutes = str(fields.get("max_run_minutes") or "").strip()
        try:
            scheduled = datetime.strptime(start, "%Y-%m-%d %H:%M").timestamp() if start else None
            limit = int(minutes) if minutes else None
        except (ValueError, OverflowError, OSError) as exc:
            raise Conflict("启动时间格式为 YYYY-MM-DD HH:MM，派发时长为整数分钟。") from exc
        try:
            with self.manager.lock:
                run = self.manager.autonomous.create(
                    project["project_id"],
                    terminal_id,
                    terminal["agent"],
                    steps,
                    scheduled_at=scheduled,
                    max_run_minutes=limit,
                )
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        route_id = self._register(settings, user_id, chat_id, run_id=run["run_id"])
        snapshot = {"kind": "run", "run": run, "plan": None}
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE feishu_autonomous_routes SET last_signature=? WHERE route_id=?",
                (self._signature(snapshot), route_id),
            )
        return self._status_card(settings, self._route(route_id), snapshot)

    def _create_plan(self, settings, user_id, chat_id, terminal_id, version_count):
        terminal = self._terminal(terminal_id)
        project = self._project(terminal)
        with self.manager.lock:
            plan = self.manager.roadmap.create(
                project["project_id"],
                terminal_id,
                terminal["agent"],
                version_count,
            )
        route_id = self._register(settings, user_id, chat_id, plan_id=plan["plan_id"])
        snapshot = {"kind": "plan", "run": None, "plan": plan}
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE feishu_autonomous_routes SET last_signature=? WHERE route_id=?",
                (self._signature(snapshot), route_id),
            )
        return self._status_card(settings, self._route(route_id), snapshot)

    def handle(self, settings, context, token, operation, value, form_value=None):
        if operation.startswith("autonomous_") and not self._authorized(settings, context):
            raise Conflict("项目或终端已变化，请重新打开自动开发卡片。")
        terminal_id = context["terminal_id"]
        if operation == "autonomous_open":
            return {
                "toast": {"type": "success", "content": "已打开自动开发"},
                "card": {
                    "type": "raw",
                    "data": self.panel(
                        settings, context["user_id"], context["chat_id"], terminal_id
                    ),
                },
            }
        if operation == "autonomous_plan_open":
            return {
                "toast": {"type": "success", "content": "请填写规划版本数量"},
                "card": {
                    "type": "raw",
                    "data": self.plan_form(
                        settings, context["user_id"], context["chat_id"], context
                    ),
                },
            }
        if operation == "autonomous_manual_open":
            return {
                "toast": {"type": "success", "content": "请填写版本列表"},
                "card": {
                    "type": "raw",
                    "data": self.manual_form(
                        settings, context["user_id"], context["chat_id"], context
                    ),
                },
            }
        if operation == "autonomous_roadmap":
            terminal = self._terminal(terminal_id)
            project = self._project(terminal)
            try:
                roadmap = read_roadmap(project["directory"])
            except RoadmapError as exc:
                raise Conflict(str(exc)) from exc
            return {
                "toast": {"type": "success", "content": "自动开发已启动"},
                "card": {
                    "type": "raw",
                    "data": self._create_run(
                        settings,
                        context["user_id"],
                        context["chat_id"],
                        terminal_id,
                        roadmap["steps"],
                    ),
                },
            }
        if operation == "autonomous_plan_submit":
            raw = (form_value or {}).get("version_count", "")
            try:
                version_count = int(raw)
            except (TypeError, ValueError) as exc:
                raise Conflict("版本数量必须是 1 到 100 之间的整数") from exc
            if not 1 <= version_count <= MAX_STEPS:
                raise Conflict(f"版本数量必须是 1 到 {MAX_STEPS} 之间的整数")
            return {
                "toast": {"type": "success", "content": "规划任务已启动"},
                "card": {
                    "type": "raw",
                    "data": self._create_plan(
                        settings, context["user_id"], context["chat_id"], terminal_id, version_count
                    ),
                },
            }
        if operation == "autonomous_manual_submit":
            try:
                steps = self._parse_manual((form_value or {}).get("steps", ""))
            except ValueError as exc:
                raise Conflict(str(exc)) from exc
            return {
                "toast": {"type": "success", "content": "自动开发计划已创建"},
                "card": {
                    "type": "raw",
                    "data": self._create_run(
                        settings, context["user_id"], context["chat_id"], terminal_id, steps,
                        form=form_value,
                    ),
                },
            }
        route = self._route(context.get("route_id", ""))
        if (route["app_id"], route["user_id"], route["chat_id"]) != (
            settings.app_id,
            context["user_id"],
            context["chat_id"],
        ):
            raise Conflict("此计划不属于当前飞书会话。")
        snapshot = self._plan_snapshot(route)
        run = snapshot["run"]
        if operation == "autonomous_refresh":
            return {
                "toast": {"type": "success", "content": "进度已刷新"},
                "card": {"type": "raw", "data": self._status_card(settings, route, snapshot)},
            }
        if not run:
            raise Conflict("路线图规划尚未完成，请稍候刷新。")
        with self.manager.lock:
            if operation == "autonomous_pause":
                run = self.manager.autonomous.pause(run["run_id"])
            elif operation == "autonomous_resume":
                run = self.manager.autonomous.resume(run["run_id"])
            elif operation == "autonomous_cancel":
                run = self.manager.autonomous.cancel(run["run_id"])
            else:
                raise Conflict("自动开发卡片已过期，请重新打开。")
        snapshot = {"kind": "run", "run": run, "plan": None}
        return {
            "toast": {"type": "success", "content": "计划已更新"},
            "card": {"type": "raw", "data": self._status_card(settings, route, snapshot)},
        }

    def _notification_snapshot(self, route):
        return self._plan_snapshot(route)

    def _digest_date(self, now, route, run):
        hour = self.manager.settings.autonomous_digest_hour
        if hour is None or not run:
            return None
        due = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if due > now or route["digest_date"] == due.date().isoformat():
            return None
        if datetime.fromisoformat(run["created_at"]) > due:
            return None
        if run["status"] in {"COMPLETED", "CANCELLED", "FAILED"} and (
            datetime.fromisoformat(run["updated_at"]) < due - timedelta(days=1)
        ):
            return None
        return due.date().isoformat()

    def flush(self, settings, notifier):
        if not getattr(self.cards, "manager", None):
            return None
        now = datetime.fromtimestamp(self.cards.clock()).astimezone()
        quiet = self.manager.settings.autonomous_quiet_hours
        if quiet and (now.hour - quiet[0]) % 24 < (quiet[1] - quiet[0]) % 24:
            return None
        # Rotate through bounded pages, including unchanged and revoked routes.
        app = settings.app_id
        routes = self.store._rows(
            "SELECT rowid AS position,* FROM feishu_autonomous_routes WHERE app_id=? "
            "AND next_attempt<=? AND rowid>? ORDER BY rowid LIMIT 10",
            (app, self.cards.clock(), self.route_cursor.get(app, 0)),
        )
        self.route_cursor[app] = 0
        for index, route in enumerate(routes):
            more = index + 1 < len(routes) or len(routes) == 10
            self.route_cursor[app] = route["position"] if more else 0
            if not self.store.feishu_bound(settings.app_id, route["user_id"], route["chat_id"]):
                continue
            try:
                snapshot = self._notification_snapshot(route)
                signature = self._signature(snapshot)
                date = self._digest_date(now, route, snapshot["run"])
                if not date and signature == route["last_signature"]:
                    continue
                content = self._status_card(settings, route, snapshot)
                if date:
                    from .feishu_cards import plain, text_block

                    content["header"]["title"] = plain(f"自动开发每日简报 · {date}")
                    content["body"]["elements"].insert(
                        0, text_block(digest_summary(snapshot["run"]))
                    )
                delivery = f"digest:{date}" if date else signature
                notifier.send_card(
                    route["chat_id"],
                    content,
                    uuid=f"autonomous:{route['route_id']}:{delivery}",
                )
                with self.store.transaction():
                    self.store.db.execute(
                        "UPDATE feishu_autonomous_routes SET last_signature=?,attempts=0,"
                        "digest_date=COALESCE(?,digest_date),next_attempt=0,"
                        "updated_at=datetime('now') WHERE route_id=?",
                        (signature, date, route["route_id"]),
                    )
                return True
            except Exception:
                with self.store.transaction():
                    self.store.db.execute(
                        "UPDATE feishu_autonomous_routes SET attempts=attempts+1,next_attempt=? "
                        "WHERE route_id=?",
                        (
                            self.cards.clock() + min(300, 2 ** min(route["attempts"] + 1, 8)),
                            route["route_id"],
                        ),
                    )
                return False
        return None
