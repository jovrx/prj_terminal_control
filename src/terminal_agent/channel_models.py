from dataclasses import dataclass


@dataclass(frozen=True)
class IncomingMessage:
    event_id: str
    user_id: str
    chat_id: str
    text: str
    private: bool = True

    def route(self):
        return {"user_id": self.user_id, "chat_id": self.chat_id, "private": self.private}
