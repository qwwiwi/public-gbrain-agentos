"""Vault names for new notes: readable, and never on top of another note."""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import re
import secrets
import unicodedata
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from itertools import count
from pathlib import Path

import asyncpg
import yaml

from .path_guard import validate_path

# Cyrillic (Russian, Ukrainian, Belarusian) to readable Latin.
_TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "є": "ye", "і": "i", "ї": "yi", "ґ": "g", "ў": "u",
})

# Frontmatter that changes without the note becoming a different note: the
# clock, and what decision supersession writes.
_LIFECYCLE_KEYS = frozenset(
    {"created", "updated", "is_latest", "supersedes", "superseded_by"}
)

# Index pages (today _index.md, earlier index.md) are not names for notes.
_RESERVED_NAMES = frozenset({"index.md", "_index.md"})

_LOCK_FILE = ".gbrain-write.lock"
_LOCK_RETRY_SEC = 0.05

_MAX_NAMESAKES = 1000


def replace_text(path: Path, content: str) -> None:
    """Write a file so that a failure leaves the old content whole.

    A plain write empties the file first: on a full disk, or if the process is
    killed, the note that was there is gone.

    Args:
        path: File to create or replace.
        content: New text.
    """
    target = path.resolve()
    # Short and not ending in .md: a leftover is never taken for a note.
    tmp = target.with_name(f".{secrets.token_hex(8)}.tmp")
    try:
        with tmp.open("x", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if target.exists():
            tmp.chmod(target.stat().st_mode & 0o7777)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


@asynccontextmanager
async def vault_write_lock(vault_root: str) -> AsyncIterator[None]:
    """Let one writer at a time change the vault, across processes.

    Held from choosing a name until the database commit: otherwise a second
    writer can accept a file that the first one removes when its commit fails,
    or two appends to one file can lose an entry.

    Args:
        vault_root: Absolute path of the vault.
    """
    root = Path(vault_root)
    root.mkdir(parents=True, exist_ok=True)
    # Closing the file releases the lock, also when the process dies.
    with (root / _LOCK_FILE).open("a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:  # polled, so that waiting can be cancelled
                await asyncio.sleep(_LOCK_RETRY_SEC)
        yield


def transliterate(text: str) -> str:
    """Lower-case ``text`` and write its Cyrillic letters in Latin."""
    # NFC first: "й" may arrive as "и" plus a combining mark.
    return unicodedata.normalize("NFC", text).lower().translate(_TRANSLIT)


def name_or_hash(name: str, original: str, prefix: str) -> str:
    """Return ``name``, or a stable stand-in when nothing of it is left."""
    if name:
        return name
    return f"{prefix}-{hashlib.sha256(original.encode('utf-8')).hexdigest()[:8]}"


def _split_note(text: str) -> tuple[dict[str, object], str] | None:
    """Split a note into its lasting frontmatter and the rest."""
    if not text.startswith("---\n"):
        return None
    head, separator, rest = text[4:].partition("\n---\n")
    if not separator:
        return None
    try:
        frontmatter = yaml.safe_load(head)
    except yaml.YAMLError:
        return None
    if not isinstance(frontmatter, dict):
        return None
    lasting = {k: v for k, v in frontmatter.items() if k not in _LIFECYCLE_KEYS}
    return lasting, rest


def _same_note(left: str, right: str) -> bool:
    """True when two files differ at most in timestamps and supersession."""
    if left == right:
        return True
    parsed = _split_note(left)
    return parsed is not None and parsed == _split_note(right)


@dataclass(frozen=True)
class NoteClaim:
    """A vault name held for one note.

    Attributes:
        rel_path: Vault-relative path of the note.
        abs_path: The same file on disk.
        doc_id: Database id when this very note is already saved, else None.
        created_file: True when this claim made the file.
    """

    rel_path: str
    abs_path: Path
    doc_id: int | None
    created_file: bool

    def release(self) -> None:
        """Give the name back after a failed write."""
        if self.created_file:
            self.abs_path.unlink(missing_ok=True)


def _create_exclusive(path: Path, content: str) -> bool:
    """Write a new file; False when the name is already taken."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = path.open("x", encoding="utf-8")
    except FileExistsError:
        return False
    try:
        with handle:
            handle.write(content)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return True


async def claim_note(
    pool: asyncpg.Pool, vault_root: str, stem: str, content: str
) -> NoteClaim:
    """Hold the first of ``stem``, ``stem-2``, ... that is free for this note.

    A name already holding the same note is returned as is, which makes a
    repeated call harmless. A free name is taken by creating the file
    exclusively, so two writers can never both get it.

    Args:
        pool: Database pool, to see names that have a row but no file.
        vault_root: Absolute path of the vault.
        stem: Vault-relative path without the ``.md`` ending.
        content: Full text of the new note.

    Returns:
        The claim. ``doc_id`` is set when there is nothing left to write.

    Raises:
        RuntimeError: If every candidate name is taken.
    """
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    for number in count(1):
        if number > _MAX_NAMESAKES:
            break
        rel_path = f"{stem}.md" if number == 1 else f"{stem}-{number}.md"
        if Path(rel_path).name in _RESERVED_NAMES:
            continue
        abs_path = validate_path(rel_path, vault_root)
        row = await pool.fetchrow(
            "SELECT id, sha256 FROM documents WHERE path = $1", rel_path
        )
        if _create_exclusive(abs_path, content):
            if row is None or row["sha256"] == content_hash:
                doc_id = None if row is None else int(row["id"])
                return NoteClaim(rel_path, abs_path, doc_id, True)
            # The row is another note whose file is gone: leave it alone.
            abs_path.unlink()
        # Bytes, not read_text: it would turn the note's own "\r\n" into "\n".
        elif _same_note(abs_path.read_bytes().decode("utf-8", "replace"), content):
            doc_id = None if row is None else int(row["id"])
            return NoteClaim(rel_path, abs_path, doc_id, False)
    raise RuntimeError(f"no free file name for {stem}.md")
