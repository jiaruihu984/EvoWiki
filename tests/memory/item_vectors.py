"""Items written before the memory files carry a vector (nothing writes them now)."""

from evowiki.memory.store import InMemoryMemoryStore, _vec, tag


def set_item_vector(store, item_id, vec, embedder) -> None:
    if isinstance(store, InMemoryMemoryStore):
        store._item_vec[item_id] = (tag(embedder), [float(x) for x in vec])
        return
    with store._pool.connection() as conn:
        conn.execute("update memory_item set embedder_id = %s, model_version = %s, dim = %s, "
                     "embedding = %s where item_id = %s",
                     (embedder.id, embedder.model_version, embedder.dim, _vec(vec), item_id))
