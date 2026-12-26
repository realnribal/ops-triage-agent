"""Runbook RAG: Markdown runbooks indexed in a persistent ChromaDB collection.

Embeddings use ChromaDB's built-in open-source ONNX all-MiniLM-L6-v2 model
(DefaultEmbeddingFunction), which runs locally on CPU.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import chromadb
from chromadb.utils.embedding_functions import DefaultEmbeddingFunction

from ops_triage.contracts import RunbookExcerpt

COLLECTION_NAME = "ops_runbooks"


def split_markdown(text: str) -> list[tuple[str, str]]:
    """Split a Markdown document into (section_title, section_text) chunks."""
    chunks: list[tuple[str, str]] = []
    title = "intro"
    buf: list[str] = []
    doc_title = ""
    for line in text.splitlines():
        if line.startswith("# ") and not doc_title:
            doc_title = line[2:].strip()
        if line.startswith("## "):
            if buf and "".join(buf).strip():
                chunks.append((title, "\n".join(buf).strip()))
            title = line[3:].strip()
            buf = [line]
        else:
            buf.append(line)
    if buf and "".join(buf).strip():
        chunks.append((title, "\n".join(buf).strip()))
    # Prefix each chunk with the document title so retrieval keeps document context.
    return [(t, f"{doc_title}\n{c}" if doc_title else c) for t, c in chunks]


class RunbookStore:
    def __init__(self, chroma_path: str | Path, runbooks_dir: str | Path) -> None:
        self.chroma_path = Path(chroma_path)
        self.runbooks_dir = Path(runbooks_dir)
        self.chroma_path.mkdir(parents=True, exist_ok=True)
        self._client = chromadb.PersistentClient(path=str(self.chroma_path))
        self._collection = self._client.get_or_create_collection(
            name=COLLECTION_NAME,
            embedding_function=DefaultEmbeddingFunction(),
            metadata={"hnsw:space": "cosine"},
        )

    def index_runbooks(self) -> int:
        """Index (or re-index changed) Markdown runbooks. Returns the number of chunks indexed."""
        files = sorted(self.runbooks_dir.glob("*.md"))
        if not files:
            raise FileNotFoundError(f"no Markdown runbooks found in {self.runbooks_dir}")
        ids: list[str] = []
        docs: list[str] = []
        metas: list[dict[str, Any]] = []
        for f in files:
            text = f.read_text(encoding="utf-8")
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
            for i, (section, chunk) in enumerate(split_markdown(text)):
                ids.append(f"{f.name}::{i}")
                docs.append(chunk)
                metas.append({"runbook": f.name, "section": section, "sha": digest})
        existing = self._collection.get(include=[])
        stale = [i for i in existing["ids"] if i not in set(ids)]
        if stale:
            self._collection.delete(ids=stale)
        self._collection.upsert(ids=ids, documents=docs, metadatas=metas)
        return len(ids)

    def count(self) -> int:
        return int(self._collection.count())

    def search(self, query: str, top_k: int = 2) -> list[RunbookExcerpt]:
        top_k = max(1, min(int(top_k), 10))
        if self._collection.count() == 0:
            self.index_runbooks()
        res = self._collection.query(query_texts=[query], n_results=top_k)
        out: list[RunbookExcerpt] = []
        for doc, meta, dist in zip(res["documents"][0], res["metadatas"][0], res["distances"][0]):
            excerpt = re.sub(r"\n{3,}", "\n\n", doc).strip()
            out.append(
                RunbookExcerpt(
                    runbook=str(meta["runbook"]),
                    section=str(meta["section"]),
                    excerpt=excerpt[:1500],
                    distance=round(float(dist), 4),
                )
            )
        return out

    def close(self) -> None:
        # PersistentClient flushes on write; nothing to close explicitly.
        return None
