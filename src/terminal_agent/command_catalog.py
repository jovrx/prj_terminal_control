"""Small agent-specific shortcut lists and native command classification."""

CATEGORIES = {"native": "原生命令", "tasks": "常用任务", "git": "Git"}
DEVELOPMENT_RESET_COMMAND = "/clear"
NATIVE = {
    "codex": [
        ("/compact", "压缩上下文", False),
        ("/diff", "查看改动", False),
        ("/status", "会话状态", False),
        ("/review", "审查代码", False),
        ("/help", "使用帮助", True),
        ("/model", "切换模型", True),
        ("/clear", "清空并新建会话", False),
        ("/exit", "退出会话", False),
    ],
    "claude": [
        ("/compact", "压缩上下文", False),
        ("/diff", "查看改动", False),
        ("/status", "会话状态", False),
        ("/help", "使用帮助", False),
        ("/model", "切换模型", True),
        ("/clear", "清空并新建会话", False),
        ("/exit", "退出会话", False),
    ],
}


def input_kind(agent, instruction):
    words = instruction.split()
    text = words[0] if words else ""
    if agent == "codex" and text == "/resume":
        return "command"
    acknowledged = {item[0] for item in NATIVE.get(agent, []) if item[0] != "/review"}
    return "command" if text in acknowledged | {"/new"} else "task"


def resets_context(instruction):
    words = instruction.split()
    return bool(words) and words[0] in {"/clear", "/new"}


def editable_catalogs(settings):
    configured = settings.shortcut_catalogs
    if configured is not None:
        return configured.model_dump() if hasattr(configured, "model_dump") else configured
    return {
        agent: {
            category: [
                {"label": item["label"], "instruction": item["instruction"]} for item in items
            ]
            for category, items in shortcut_catalog(
                agent, [task.model_dump() for task in settings.quick_tasks]
            ).items()
        }
        for agent in NATIVE
    }


def shortcut_catalog(agent, quick_tasks, configured=None):
    if agent not in NATIVE:
        return {category: [] for category in CATEGORIES}
    if configured is not None:
        configured = configured.model_dump() if hasattr(configured, "model_dump") else configured
        return {
            category: [
                {
                    "label": item["label"],
                    "instruction": item["instruction"],
                    "reset": resets_context(item["instruction"]),
                    "more": index >= 4 and not resets_context(item["instruction"]),
                }
                for index, item in enumerate(items)
            ]
            for category, items in configured[agent].items()
        }
    native = [
        {
            "label": f"{command} {label}",
            "instruction": command,
            "more": more,
            "reset": command == "/clear",
        }
        for command, label, more in NATIVE.get(agent, [])
    ]
    templates = {
        "继续上次任务": "继续上次尚未完成的任务，完成后汇报结果。",
        "审查代码": "请审查当前项目尚未提交的改动，指出具体问题和风险，暂不修改代码。",
        "运行测试": "请运行当前项目相关测试，汇报通过情况和失败原因。",
    }
    # A configured label overrides the matching built-in without adding a duplicate.
    templates.update((t["label"], t["instruction"]) for t in quick_tasks)
    tasks = [
        {"label": label, "instruction": instruction} for label, instruction in templates.items()
    ]
    git = [
        {
            "label": f"{' '.join(command.split()[:2])} {label}",
            "instruction": f"请在当前项目执行 `{command}`，并用中文说明结果。只查看，不修改仓库。",
        }
        for command, label in [
            ("git status", "查看状态"),
            ("git diff", "查看差异"),
            ("git log --oneline -10", "最近提交"),
            ("git branch --show-current", "当前分支"),
        ]
    ]
    for index, item in enumerate(tasks):
        item["more"] = index >= 4
    return {"native": native, "tasks": tasks, "git": git}
