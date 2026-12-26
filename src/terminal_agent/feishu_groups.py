"""Project routing and per-group operator permissions for Feishu."""

import json
import uuid
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

ChatId = Annotated[str, Field(pattern=r"^oc_[\w-]{1,197}$")]
OpenId = Annotated[str, Field(pattern=r"^ou_[\w-]{1,197}$")]


class ProjectGroupInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    machine_id: str = Field(min_length=1, max_length=120)
    project_id: str = Field(min_length=1, max_length=120)
    operators: set[OpenId] = Field(min_length=1, max_length=100)


class ProjectGroups:
    def __init__(self, store):
        self.store = store
        with store.lock:
            store.db.execute("""
                CREATE TABLE IF NOT EXISTS feishu_project_groups (
                    app_id TEXT NOT NULL, chat_id TEXT NOT NULL, route_id TEXT NOT NULL,
                    bot_open_id TEXT NOT NULL, machine_id TEXT NOT NULL, project_id TEXT NOT NULL,
                    operators TEXT NOT NULL, PRIMARY KEY(app_id, chat_id)
                )
            """)
            store.db.execute("""
                CREATE TABLE IF NOT EXISTS feishu_group_consoles (
                    app_id TEXT NOT NULL, chat_id TEXT NOT NULL,
                    message_id TEXT NOT NULL, message_app_link TEXT NOT NULL,
                    PRIMARY KEY(app_id, chat_id)
                )
            """)
            store.db.execute("""
                CREATE TABLE IF NOT EXISTS feishu_group_menu_cards (
                    app_id TEXT NOT NULL, chat_id TEXT NOT NULL, entry TEXT NOT NULL,
                    message_id TEXT NOT NULL, message_app_link TEXT NOT NULL,
                    PRIMARY KEY(app_id, chat_id, entry)
                )
            """)
            store.db.execute("""
                INSERT OR IGNORE INTO feishu_group_menu_cards
                SELECT app_id,chat_id,'终端',message_id,message_app_link FROM feishu_group_consoles
            """)
            store.db.execute("""
                CREATE TABLE IF NOT EXISTS feishu_group_menu_setup (
                    app_id TEXT NOT NULL, chat_id TEXT NOT NULL, ready INTEGER NOT NULL,
                    PRIMARY KEY(app_id, chat_id)
                )
            """)

    def menu_setup(self, app_id, chat_id):
        rows = self.store._rows(
            "SELECT ready FROM feishu_group_menu_setup WHERE app_id=? AND chat_id=?",
            (app_id, chat_id),
        )
        return (True, bool(rows[0]["ready"])) if rows else (False, False)

    def record_menu_setup(self, app_id, chat_id, *, ready=False):
        self.store.db.execute(
            "INSERT INTO feishu_group_menu_setup VALUES(?,?,?) "
            "ON CONFLICT(app_id,chat_id) DO UPDATE SET ready=max(ready, excluded.ready)",
            (app_id, chat_id, int(ready)),
        )

    def menu_card(self, app_id, chat_id, entry):
        rows = self.store._rows(
            "SELECT message_id,message_app_link FROM feishu_group_menu_cards "
            "WHERE app_id=? AND chat_id=? AND entry=?", (app_id, chat_id, entry),
        )
        return rows[0] if rows else None

    def ready_menu_cards(self, app_id, entry):
        return self.store._rows(
            "SELECT m.chat_id,m.message_id FROM feishu_group_menu_cards m "
            "JOIN feishu_group_menu_setup s USING(app_id,chat_id) "
            "JOIN feishu_project_groups g USING(app_id,chat_id) "
            "WHERE m.app_id=? AND m.entry=? AND s.ready=1 ORDER BY m.chat_id",
            (app_id, entry),
        )

    def save_menu_card(self, app_id, chat_id, entry, message_id, link=""):
        self.store.db.execute(
            "INSERT INTO feishu_group_menu_cards VALUES(?,?,?,?,?) "
            "ON CONFLICT(app_id,chat_id,entry) DO UPDATE SET "
            "message_id=excluded.message_id,message_app_link=excluded.message_app_link",
            (app_id, chat_id, entry, message_id, link),
        )

    def delete_menu_card(self, app_id, chat_id, entry):
        self.store.db.execute(
            "DELETE FROM feishu_group_menu_cards WHERE app_id=? AND chat_id=? AND entry=?",
            (app_id, chat_id, entry),
        )

    def get(self, app_id, chat_id):
        rows = self.store._rows(
            "SELECT * FROM feishu_project_groups WHERE app_id=? AND chat_id=?", (app_id, chat_id),
        )
        if rows:
            route = rows[0]
            return route | {"operators": json.loads(route["operators"])}
        return None

    def list(self, app_id):
        rows = self.store._rows(
            "SELECT chat_id,machine_id,project_id,operators FROM feishu_project_groups "
            "WHERE app_id=? AND operators!='[]' ORDER BY chat_id", (app_id,),
        )
        return [row | {"operators": json.loads(row["operators"])} for row in rows]

    def set(self, app_id, chat_id, bot_open_id, target):
        machine_id, project_id = target.machine_id, target.project_id
        operators = sorted(target.operators)
        route = self.get(app_id, chat_id)
        if route and (
            route["bot_open_id"], route["machine_id"], route["project_id"], route["operators"]
        ) == (bot_open_id, machine_id, project_id, operators):
            return
        self.store.db.execute(
            "INSERT INTO feishu_project_groups VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(app_id,chat_id) DO UPDATE SET route_id=excluded.route_id,"
            "bot_open_id=excluded.bot_open_id,machine_id=excluded.machine_id,"
            "project_id=excluded.project_id,operators=excluded.operators",
            (app_id, chat_id, uuid.uuid4().hex, bot_open_id, machine_id, project_id,
             json.dumps(operators)),
        )

    def remove(self, app_id, chat_id):
        # Keep an unbound group from falling through to the legacy command permissions.
        self.store.db.execute(
            "UPDATE feishu_project_groups SET operators='[]',route_id=? "
            "WHERE app_id=? AND chat_id=? AND operators!='[]'",
            (uuid.uuid4().hex, app_id, chat_id),
        )

    def remove_app(self, app_id):
        self.store.db.execute(
            "DELETE FROM feishu_project_groups WHERE app_id=?", (app_id,),
        )
        self.store.db.execute(
            "DELETE FROM feishu_group_consoles WHERE app_id=?", (app_id,),
        )
        self.store.db.execute(
            "DELETE FROM feishu_group_menu_cards WHERE app_id=?", (app_id,),
        )
        self.store.db.execute(
            "DELETE FROM feishu_group_menu_setup WHERE app_id=?", (app_id,),
        )


def permits(route, user_id, target=None):
    return user_id in route["operators"] and (
        target is None
        or all(route[field] == target[field] for field in ("machine_id", "project_id"))
    )
