"""What a committed forget does to the memory files' generation, without the forget."""

from evowiki.memory.files_store import bump_forget_generation_in


def bump_forget_generation(files, user_id, *, now=None) -> int:
    with files._pool.connection() as conn, conn.transaction():
        return bump_forget_generation_in(conn, user_id, now=now)
