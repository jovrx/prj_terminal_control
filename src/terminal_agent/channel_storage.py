"""Additive channel tables sharing the task store's transactions and lock."""

import json
import time


class ChannelStore:
    def __init__(self, store):
        self.store = store
        with store.lock:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS channel_settings (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), encrypted BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS channel_bindings (
                    channel TEXT, generation TEXT, user_id TEXT, chat_id TEXT,
                    PRIMARY KEY(channel,generation,user_id,chat_id)
                );
                CREATE TABLE IF NOT EXISTS channel_sessions (
                    channel TEXT, generation TEXT, user_id TEXT, chat_id TEXT, payload TEXT,
                    PRIMARY KEY(channel,generation,user_id,chat_id)
                );
                CREATE TABLE IF NOT EXISTS channel_events (
                    channel TEXT, generation TEXT, event_id TEXT, result TEXT, created REAL,
                    PRIMARY KEY(channel,generation,event_id)
                );
                CREATE TABLE IF NOT EXISTS channel_task_routes (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
                    channel TEXT, generation TEXT, route TEXT, last_snapshot TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS channel_outbox (
                    id INTEGER PRIMARY KEY, channel TEXT, generation TEXT, route TEXT,
                    text TEXT, image BLOB, kind TEXT, dedupe TEXT UNIQUE,
                    attempts INTEGER DEFAULT 0, next_attempt REAL DEFAULT 0,
                    created REAL, delivered REAL
                );
                CREATE INDEX IF NOT EXISTS channel_outbox_pending
                    ON channel_outbox(delivered,next_attempt);
            """)

    def bound(self, channel, generation, user, chat):
        return bool(
            self.store._rows(
                "SELECT 1 FROM channel_bindings WHERE channel=? AND generation=? "
                "AND user_id=? AND chat_id=?",
                (channel, generation, user, chat),
            )
        )

    def bind(self, channel, generation, message):
        self.store.db.execute(
            "INSERT OR IGNORE INTO channel_bindings VALUES(?,?,?,?)",
            (channel, generation, message.user_id, message.chat_id),
        )

    def revoke(self, channel):
        for table in (
            "channel_bindings",
            "channel_sessions",
            "channel_task_routes",
            "channel_outbox",
        ):
            self.store.db.execute(f"DELETE FROM {table} WHERE channel=?", (channel,))

    def session(self, channel, generation, message):
        rows = self.store._rows(
            "SELECT payload FROM channel_sessions WHERE channel=? AND generation=? "
            "AND user_id=? AND chat_id=?",
            (channel, generation, message.user_id, message.chat_id),
        )
        return json.loads(rows[0]["payload"]) if rows else {}

    def save_session(self, channel, generation, message, session):
        self.store.db.execute(
            "INSERT INTO channel_sessions VALUES(?,?,?,?,?) "
            "ON CONFLICT(channel,generation,user_id,chat_id) "
            "DO UPDATE SET payload=excluded.payload",
            (channel, generation, message.user_id, message.chat_id, json.dumps(session)),
        )

    def enqueue(self, channel, generation, route, text, *, image=None, kind="reply", dedupe=None):
        # WeCom limits text by UTF-8 bytes. Apply the same safe bound to every platform.
        chunks, current, size = [], "", 0
        for char in text:
            width = len(char.encode("utf-8"))
            if size + width > 1800:
                chunks.append(current)
                current, size = "", 0
            current += char
            size += width
        chunks.append(current)
        for index, chunk in enumerate(chunks):
            self.store.db.execute(
                "INSERT OR IGNORE INTO channel_outbox "
                "(channel,generation,route,text,image,kind,dedupe,created) VALUES(?,?,?,?,?,?,?,?)",
                (
                    channel,
                    generation,
                    json.dumps(route),
                    chunk,
                    image if index == len(chunks) - 1 else None,
                    kind,
                    f"{dedupe}:{index}" if dedupe else None,
                    time.time(),
                ),
            )
