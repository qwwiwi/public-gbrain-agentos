"""Ingest worker -- polls embedding_jobs queue and processes documents."""
import asyncio
import hashlib
import logging
import os
import signal
import sys

import asyncpg

# Worker does not use MCP, but Config requires MCP_PORT.
os.environ["MCP_PORT"] = os.environ.get("MCP_PORT") or "0"

from services.shared.config import Config  # noqa: E402
from services.shared.db import close_pool, get_pool  # noqa: E402

from .chunker import chunk_text  # noqa: E402
from .embedder import Embedder  # noqa: E402

logger = logging.getLogger(__name__)

POLL_SLEEP_SEC = 5
RETRY_FAILED_AFTER_SEC = 600

# Only the job row is locked. Embedding takes a while, and an edit that waited
# for it would hold the vault lock and stall every other writer.
SQL_FETCH_JOB = """
    SELECT ej.id, ej.doc_id, d.body, d.path
    FROM embedding_jobs ej
    JOIN documents d ON ej.doc_id = d.id
    WHERE ej.status = 'pending'
    ORDER BY ej.created_at
    LIMIT 1
    FOR UPDATE OF ej SKIP LOCKED
"""

# Locks the document until commit, waiting out an edit that is being saved.
SQL_CURRENT_BODY = """
    SELECT body FROM documents WHERE id = $1 FOR SHARE
"""

SQL_UPDATE_STATUS = """
    UPDATE embedding_jobs
    SET status = $2, updated_at = now()
    WHERE id = $1
"""

# The table allows one row per (doc_id, status).
SQL_DELETE_SUPERSEDED = """
    DELETE FROM embedding_jobs
    WHERE doc_id = $1 AND status = ANY($2::text[]) AND id <> $3
"""

# One statement, so a job queued at the same moment is not a conflict.
SQL_REQUEUE_FAILED = """
    WITH due AS (
        DELETE FROM embedding_jobs
        WHERE status = 'failed'
          AND updated_at < now() - make_interval(secs => $1)
        RETURNING doc_id
    )
    INSERT INTO embedding_jobs (doc_id, status)
    SELECT doc_id, 'pending' FROM due
    ON CONFLICT DO NOTHING
"""

SQL_DELETE_CHUNKS = """
    DELETE FROM chunks WHERE doc_id = $1
"""

SQL_INSERT_CHUNK = """
    INSERT INTO chunks (doc_id, position, content, chunk_hash, embedding, embedded_at)
    VALUES ($1, $2, $3, $4, $5::vector, now())
"""


def _vec_to_str(embedding: list[float]) -> str:
    """Convert embedding list to pgvector string format '[0.1,0.2,...]'."""
    return "[" + ",".join(str(v) for v in embedding) + "]"


class _ShutdownFlag:
    """Simple flag for graceful shutdown."""

    def __init__(self) -> None:
        self.requested: bool = False

    def set(self) -> None:
        self.requested = True


_shutdown = _ShutdownFlag()


def _handle_signal(sig: int, _frame: object) -> None:
    """Signal handler for SIGTERM/SIGINT."""
    logger.info("Received signal %d, requesting shutdown", sig)
    _shutdown.set()


async def _finish_job(
    conn: asyncpg.Connection, job_id: int, doc_id: int, status: str
) -> None:
    """Record the outcome of a job in place of the document's earlier ones.

    Args:
        conn: Active asyncpg connection (within transaction).
        job_id: Embedding job ID.
        doc_id: Document ID.
        status: ``completed`` or ``failed``.
    """
    # A success also settles an earlier failure; a failure says nothing about
    # the chunks an earlier success left behind.
    superseded = ["completed", "failed"] if status == "completed" else ["failed"]
    await conn.execute(SQL_DELETE_SUPERSEDED, doc_id, superseded, job_id)
    await conn.execute(SQL_UPDATE_STATUS, job_id, status)


async def _process_job(
    conn: asyncpg.Connection,
    embedder: Embedder,
    job_id: int,
    doc_id: int,
    body: str,
    path: str,
) -> None:
    """Process a single embedding job inside a transaction.

    Args:
        conn: Active asyncpg connection (within transaction).
        embedder: Embedder instance.
        job_id: Embedding job ID.
        doc_id: Document ID.
        body: Document body text.
        path: Document vault path (for logging).
    """
    logger.info("Processing job %d (doc %d, path=%s)", job_id, doc_id, path)

    chunks = chunk_text(body)
    embeddings = embedder.embed(chunks) if chunks else []

    # An edit saved meanwhile found this job still pending and added none:
    # leave it pending, so the next round indexes the new text.
    if await conn.fetchval(SQL_CURRENT_BODY, doc_id) != body:
        logger.info("Job %d: the note changed meanwhile, indexing it again", job_id)
        return

    await conn.execute(SQL_DELETE_CHUNKS, doc_id)
    if not chunks:
        logger.warning("Job %d: empty body, marking completed", job_id)
        await _finish_job(conn, job_id, doc_id, "completed")
        return

    for position, (chunk_text_str, embedding) in enumerate(
        zip(chunks, embeddings)
    ):
        chunk_hash = hashlib.sha256(chunk_text_str.encode("utf-8")).hexdigest()
        await conn.execute(
            SQL_INSERT_CHUNK,
            doc_id,
            position,
            chunk_text_str,
            chunk_hash,
            _vec_to_str(embedding),
        )

    await _finish_job(conn, job_id, doc_id, "completed")
    logger.info(
        "Job %d completed: %d chunks embedded for doc %d",
        job_id,
        len(chunks),
        doc_id,
    )


async def _process_next_job(
    conn: asyncpg.Connection, embedder: Embedder
) -> bool:
    """Take the oldest pending job and settle it in its own transaction.

    Args:
        conn: Active asyncpg connection.
        embedder: Embedder instance.

    Returns:
        False when there was no job to take.
    """
    async with conn.transaction():
        row = await conn.fetchrow(SQL_FETCH_JOB)
        if row is None:
            return False
        try:
            async with conn.transaction():  # savepoint
                await _process_job(
                    conn,
                    embedder,
                    row["id"],
                    row["doc_id"],
                    row["body"],
                    row["path"],
                )
        except Exception:
            logger.exception("Job %d failed", row["id"])
            await _finish_job(conn, row["id"], row["doc_id"], "failed")
    return True


async def run_worker() -> None:
    """Main worker loop -- poll queue, process jobs, handle shutdown."""
    config = Config()
    pool = await get_pool(config)
    embedder = Embedder(model_name=config.fastembed_model)

    logger.info("Ingest worker started, polling for jobs")

    try:
        while not _shutdown.requested:
            async with pool.acquire() as conn:
                worked = await _process_next_job(conn, embedder)
                if not worked:
                    await conn.execute(SQL_REQUEUE_FAILED, RETRY_FAILED_AFTER_SEC)

            if not worked and not _shutdown.requested:
                await asyncio.sleep(POLL_SLEEP_SEC)

    finally:
        logger.info("Ingest worker shutting down")
        await close_pool()


def main() -> None:
    """Entry point for the ingest worker."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
