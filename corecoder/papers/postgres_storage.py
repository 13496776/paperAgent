"""PostgreSQL paper storage and exact pgvector search."""
import hashlib
import json
import os
import time
import uuid

from psycopg.types.json import Jsonb

from ..postgres import connect, initialize
from .corpus import DEFAULT_EMBED_MODEL, chunks_for_paper
from .retrieval import passage_text, tokenize


def _vector(values):
    return "[" + ",".join(str(float(value)) for value in values) + "]"


class PostgresCorpusStore:
    def __init__(self, dsn):
        self.dsn = dsn
        self.model = os.environ.get("PAPER_EMBED_MODEL", DEFAULT_EMBED_MODEL)
        initialize(dsn)

    def _connect(self):
        return connect(self.dsn)

    def add(self, owner, paper, encoder):
        rank, year, month = paper.get("ccf_rank"), paper.get("year"), paper.get("month")
        if rank not in (None, "A", "B", "C", "无类别"):
            raise ValueError("CCF rank must be A, B, C, 无类别 or empty")
        if year is not None and (type(year) is not int or not 1000 <= year <= 9999):
            raise ValueError("year must be a four-digit integer")
        if month is not None and (type(month) is not int or not 1 <= month <= 12 or year is None):
            raise ValueError("month must be between 1 and 12 and requires a year")
        if paper.get("ccf_verified") and (not rank or not paper.get("ccf_source") or not paper.get("ccf_version")):
            raise ValueError("verified CCF rank requires rank, source and version")
        paper = dict(paper)
        paper["chunk_size"] = int(os.environ.get("PAPER_CHUNK_SIZE", "1024"))
        paper["chunk_overlap"] = int(os.environ.get("PAPER_CHUNK_OVERLAP", "50"))
        paper["index_version"] = "semantic-v1"
        # Avoid re-splitting an existing complete document, including uploads without text on retry.
        with self._connect() as db:
            existing = db.execute("SELECT status FROM research_papers WHERE owner=%s AND id=%s",
                                  (owner, paper["id"])).fetchone()
        needs_chunks = not existing or (existing[0] == "metadata_only" and paper.get("content_scope") == "abstract")
        chunks = chunks_for_paper(paper, embedding_model=encoder) if needs_chunks else []
        if needs_chunks and not chunks:
            raise ValueError("paper contains no searchable text")
        created = False
        now = time.time()
        metadata = {key: value for key, value in paper.items() if key != "text"}
        with self._connect() as db:
            inserted = db.execute("""INSERT INTO research_papers(owner,id,metadata,status,generation,created_at,updated_at)
                VALUES (%s,%s,%s,'indexing',%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
                                  (owner, paper["id"], Jsonb(metadata), uuid.uuid4().hex, now, now)).fetchone()
            created = bool(inserted)
            row = db.execute("SELECT status FROM research_papers WHERE owner=%s AND id=%s FOR UPDATE",
                             (owner, paper["id"])).fetchone()
            upgrade = not created and row[0] == "metadata_only" and paper.get("content_scope") == "abstract"
            if upgrade:
                db.execute("""UPDATE research_papers SET metadata=%s,status='indexing',generation=%s,updated_at=%s
                    WHERE owner=%s AND id=%s""", (Jsonb(metadata), uuid.uuid4().hex, now, owner, paper["id"]))
            if created or upgrade:
                used = set()
                for ordinal, chunk in enumerate(chunks):
                    chunk = dict(chunk)
                    ident = chunk.get("id") or hashlib.sha256(f"{paper['id']}:{ordinal}".encode()).hexdigest()[:20]
                    if ident in used:
                        ident = hashlib.sha256(f"{ident}:{ordinal}".encode()).hexdigest()[:20]
                    used.add(ident)
                    chunk.update(id=ident, paper_id=paper["id"])
                    if paper.get("content_scope") == "abstract":
                        chunk["content_scope"] = "abstract"
                    db.execute("""INSERT INTO research_chunks(owner,paper_id,chunk_id,ordinal,payload,tokens)
                        VALUES (%s,%s,%s,%s,%s,to_tsvector('simple',%s))""",
                               (owner, paper["id"], ident, ordinal, Jsonb(chunk),
                                " ".join(tokenize(passage_text(chunk)))))
        self.ensure_indexed(owner, encoder, paper_id=paper["id"])
        result = next((item for item in self.papers(owner) if item["id"] == paper["id"]), None)
        if result is None:
            raise ValueError("paper was deleted while indexing")
        return {**result, "chunks": len(self.chunks(owner, paper["id"])), "created": created}

    def add_metadata(self, owner, paper):
        now = time.time()
        metadata = {**paper, "content_scope": "metadata_only"}
        metadata.pop("text", None)
        with self._connect() as db:
            inserted = db.execute("""INSERT INTO research_papers(owner,id,metadata,status,generation,created_at,updated_at)
                VALUES (%s,%s,%s,'metadata_only',%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
                                  (owner, paper["id"], Jsonb(metadata), uuid.uuid4().hex, now, now)).fetchone()
        result = next((item for item in self.papers(owner) if item["id"] == paper["id"]), None)
        if result is None:
            raise ValueError("paper was deleted while saving")
        return {**result, "chunks": len(self.chunks(owner, paper["id"])), "created": bool(inserted)}

    def ensure_indexed(self, owner, encoder, paper_id=None, progress=None, force=False):
        if force and paper_id is None:
            raise ValueError("force is only allowed for a single paper")
        with self._connect() as db:
            rows = db.execute("SELECT id,status,model FROM research_papers WHERE owner=%s "
                              "AND (%s::text IS NULL OR id=%s)", (owner, paper_id, paper_id)).fetchall()
        for ident, status, model in rows:
            if status == "deleting":
                self.delete(owner, ident)
            elif status != "metadata_only" and (force or status != "ready" or model != self.model
                                                 or not self.paper_vectors_complete(owner, ident)):
                if progress:
                    progress("index_build", "正在构建或恢复论文向量索引")
                self._index(owner, ident, encoder)

    def _index(self, owner, ident, encoder):
        with self._connect() as db:
            row = db.execute("SELECT generation,status FROM research_papers WHERE owner=%s AND id=%s FOR UPDATE",
                             (owner, ident)).fetchone()
            if not row or row[1] == "deleting":
                return
            generation = row[0]
            db.execute("UPDATE research_papers SET status='indexing',error=NULL,updated_at=%s WHERE owner=%s AND id=%s",
                       (time.time(), owner, ident))
        chunks = self.chunks(owner, ident, include_pending=True)
        try:
            if not chunks:
                raise ValueError("paper has no chunks to index")
            embeddings = encoder.encode([passage_text(chunk) for chunk in chunks], normalize_embeddings=True)
            if len(embeddings) != len(chunks):
                raise ValueError("embedding count does not match chunks")
            with self._connect() as db:
                row = db.execute("SELECT generation,status FROM research_papers WHERE owner=%s AND id=%s FOR UPDATE",
                                 (owner, ident)).fetchone()
                if not row or row[0] != generation or row[1] == "deleting":
                    return
                for chunk, embedding in zip(chunks, embeddings):
                    db.execute("UPDATE research_chunks SET embedding=%s::vector "
                               "WHERE owner=%s AND paper_id=%s AND chunk_id=%s",
                               (_vector(embedding), owner, ident, chunk["id"]))
                db.execute("UPDATE research_papers SET status='ready',model=%s,error=NULL,updated_at=%s "
                           "WHERE owner=%s AND id=%s", (self.model, time.time(), owner, ident))
        except Exception as exc:
            with self._connect() as db:
                db.execute("UPDATE research_papers SET status='indexing',error=%s,updated_at=%s "
                           "WHERE owner=%s AND id=%s AND status='indexing' AND generation=%s",
                           (str(exc)[:1000], time.time(), owner, ident, generation))
            raise

    def papers(self, owner, year=None):
        if year is not None and (type(year) is not int or not 1000 <= year <= 9999):
            raise ValueError("year must be a four-digit integer")
        with self._connect() as db:
            if year is None:
                db.execute("DELETE FROM research_papers WHERE owner=%s AND status='deleting'", (owner,))
            rows = db.execute("""SELECT id,metadata,status,model,error,created_at,updated_at
                FROM research_papers WHERE owner=%s AND status!='deleting'
                AND (%s::int IS NULL OR (metadata->>'year')::int=%s) ORDER BY created_at DESC""",
                              (owner, year, year)).fetchall()
        defaults = {"authors": "", "source": "", "doi": "", "ccf_rank": None, "page_count": None,
                    "chunk_size": None, "chunk_overlap": None, "index_version": "legacy", "venue": "",
                    "year": None, "month": None, "date_source": "", "ccf_source": "", "ccf_version": "",
                    "ccf_verified": False, "provider": "", "external_id": ""}
        return [{**defaults, **metadata, "id": ident, "status": status, "embedding_model": model, "error": error,
                 "created_at": created, "updated_at": updated, "content_scope": metadata.get("content_scope", "full_text")}
                for ident, metadata, status, model, error, created, updated in rows]

    def paper_ids(self, owner):
        with self._connect() as db:
            return {row[0] for row in db.execute("SELECT id FROM research_papers WHERE owner=%s", (owner,))}

    def unknown_year_count(self, owner):
        with self._connect() as db:
            return db.execute("SELECT COUNT(*) FROM research_papers WHERE owner=%s AND status!='deleting' "
                              "AND metadata->>'year' IS NULL", (owner,)).fetchone()[0]

    def chunks(self, owner, paper_id=None, include_pending=False):
        with self._connect() as db:
            rows = db.execute("""SELECT c.payload FROM research_chunks c JOIN research_papers p
                ON p.owner=c.owner AND p.id=c.paper_id WHERE c.owner=%s AND (%s::text IS NULL OR c.paper_id=%s)
                AND (%s OR p.status='ready') ORDER BY c.paper_id,c.ordinal""",
                              (owner, paper_id, paper_id, include_pending)).fetchall()
        return [row[0] for row in rows]

    def chunks_for_keys(self, owner, keys):
        found = {}
        with self._connect() as db:
            for paper_id, chunk_id in keys:
                row = db.execute("""SELECT c.payload FROM research_chunks c JOIN research_papers p
                    ON p.owner=c.owner AND p.id=c.paper_id WHERE c.owner=%s AND c.paper_id=%s
                    AND c.chunk_id=%s AND p.status='ready'""", (owner, paper_id, chunk_id)).fetchone()
                if row:
                    found[(paper_id, chunk_id)] = row[0]
        return found

    def paper_vectors_complete(self, owner, paper_id):
        with self._connect() as db:
            total, ready = db.execute("SELECT count(*),count(embedding) FROM research_chunks "
                                      "WHERE owner=%s AND paper_id=%s", (owner, paper_id)).fetchone()
        return total > 0 and total == ready

    def index_states(self, owner):
        with self._connect() as db:
            rows = db.execute("""SELECT p.id,p.metadata,p.status,p.model,count(c.chunk_id),count(c.embedding)
                FROM research_papers p LEFT JOIN research_chunks c ON p.owner=c.owner AND p.id=c.paper_id
                WHERE p.owner=%s AND p.status!='deleting' GROUP BY p.owner,p.id""", (owner,)).fetchall()
        return [{"id": ident, "title": meta.get("title", ""), "status": status,
                 "content_scope": meta.get("content_scope", "full_text"),
                 "vector_ready": status == "ready" and model == self.model and total > 0 and total == ready}
                for ident, meta, status, model, total, ready in rows]

    def lexical_search(self, owner, query, limit, paper_id=None):
        terms = list(dict.fromkeys(tokenize(query)))[:64]
        if not terms:
            return []
        expression = " | ".join(terms)
        with self._connect() as db:
            return db.execute("""SELECT c.paper_id,c.chunk_id FROM research_chunks c JOIN research_papers p
                ON p.owner=c.owner AND p.id=c.paper_id WHERE c.owner=%s AND p.status='ready'
                AND (%s::text IS NULL OR c.paper_id=%s) AND c.tokens @@ to_tsquery('simple',%s)
                ORDER BY ts_rank(c.tokens,to_tsquery('simple',%s)) DESC,c.paper_id,c.ordinal LIMIT %s""",
                              (owner, paper_id, paper_id, expression, expression, limit)).fetchall()

    def vector_search(self, owner, query_vector, limit, paper_id=None):
        with self._connect() as db:
            return db.execute("""SELECT c.paper_id,c.chunk_id FROM research_chunks c JOIN research_papers p
                ON p.owner=c.owner AND p.id=c.paper_id WHERE c.owner=%s AND p.status='ready' AND p.model=%s
                AND c.embedding IS NOT NULL AND vector_dims(c.embedding)=%s
                AND (%s::text IS NULL OR c.paper_id=%s)
                ORDER BY c.embedding <=> %s::vector LIMIT %s""",
                              (owner, self.model, len(query_vector), paper_id, paper_id, _vector(query_vector), limit)).fetchall()

    def shared_vector_search(self, chunks, query_vector, encoder, limit, progress=None, build=True):
        fingerprint = hashlib.sha256(json.dumps(chunks, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        with self._connect() as db:
            count = db.execute("SELECT count(*) FROM research_shared_vectors WHERE fingerprint=%s AND model=%s",
                               (fingerprint, self.model)).fetchone()[0]
        if count != len(chunks):
            if not build:
                return None
            if progress:
                progress("index_build", "构建或恢复共享语料向量")
            vectors = encoder.encode([passage_text(chunk) for chunk in chunks], normalize_embeddings=True)
            if len(vectors) != len(chunks):
                raise ValueError("embedding count does not match shared chunks")
            with self._connect() as db:
                for ordinal, vector in enumerate(vectors):
                    db.execute("""INSERT INTO research_shared_vectors VALUES (%s,%s,%s,%s::vector)
                        ON CONFLICT(fingerprint,model,ordinal) DO UPDATE SET embedding=excluded.embedding""",
                               (fingerprint, self.model, ordinal, _vector(vector)))
        with self._connect() as db:
            return [row[0] for row in db.execute("""SELECT ordinal FROM research_shared_vectors
                WHERE fingerprint=%s AND model=%s AND vector_dims(embedding)=%s
                ORDER BY embedding <=> %s::vector LIMIT %s""",
                (fingerprint, self.model, len(query_vector), _vector(query_vector), limit))]

    def delete(self, owner, ident):
        with self._connect() as db:
            result = db.execute("DELETE FROM research_papers WHERE owner=%s AND id=%s RETURNING id",
                                (owner, ident)).fetchone()
        return bool(result)
