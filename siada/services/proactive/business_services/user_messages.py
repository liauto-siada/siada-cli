"""Account-scoped, cloud-backed Journal inbox."""

from siada.config import config_loader
from siada.services.proactive.db.journal_db import CloudJournalDBService, JournalDBService
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.storage import ProactiveStorage


class UserMessageService:
    def __init__(self, storage: ProactiveStorage) -> None:
        self.storage = storage

    @staticmethod
    def _cloud(db: JournalDBService) -> CloudJournalDBService:
        if not config_loader.TODO_COLLABORATION_SUPPORTED or not isinstance(db, CloudJournalDBService):
            raise ProactiveError("messages_unavailable", "当前记事本模式不支持消息通知。", 403)
        return db

    def unread_count(self) -> dict:
        with self.storage.transaction(write=False) as db:
            return self._cloud(db).message_unread_count()

    def listing(self, message_filter: str, limit: int, cursor: str | None) -> dict:
        with self.storage.transaction(write=False) as db:
            return self._cloud(db).list_messages(message_filter, limit, cursor)

    def mark_read(self, message_id: int) -> dict:
        with self.storage.transaction() as db:
            return self._cloud(db).mark_message_read(self.storage._id(message_id))