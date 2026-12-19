"""Read only candidate history, with a bounded number of SQLite parameters."""

from contextlib import nullcontext


def sent_times(chat_id, ids, cutoff=None):
    from .database import SentIllust

    db = SentIllust._meta.database
    ids = tuple(dict.fromkeys(ids))
    records = {}
    with db.connection_context() if db.is_closed() else nullcontext():
        for start in range(0, len(ids), 400):
            query = SentIllust.select(SentIllust.illust_id, SentIllust.sent_at).where(
                (SentIllust.chat_id == str(chat_id))
                & SentIllust.illust_id.in_(ids[start:start + 400])
            )
            if cutoff is not None:
                query = query.where(SentIllust.sent_at >= cutoff)
            records.update(query.tuples().iterator())
    return records
