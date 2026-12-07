"""Copy a stopped workbench's SQLite/Chroma data into empty PostgreSQL research tables."""
import argparse
import json
import sqlite3
from pathlib import Path

from psycopg.types.json import Jsonb

from corecoder.papers.postgres_storage import _vector
from corecoder.papers.retrieval import passage_text, tokenize
from corecoder.papers.storage import _client, _collection_name, _vector_id
from corecoder.postgres import connect, initialize


def migrate(source, dsn, owners, rebuild_vectors=False, vector_paths=None):
    vector_paths = vector_paths or {}
    # mode=ro prevents creating or changing the source database.
    uri = Path(source).absolute().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as old:
        old.row_factory = sqlite3.Row
        old.execute("BEGIN")
        tables = {row[0] for row in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "paper_corpus" in tables:
            if "legacy_paper_migration" not in tables:
                raise RuntimeError("Legacy paper_corpus requires upgrade with the old application before migration")
            pending = old.execute("""SELECT count(*) FROM paper_corpus c
                WHERE NOT EXISTS (SELECT 1 FROM legacy_paper_migration m WHERE m.owner=c.owner AND m.id=c.id)""").fetchone()[0]
            if pending:
                raise RuntimeError("Legacy paper_corpus contains unmigrated records; upgrade with the old application first")
        initialize(dsn)
        with connect(dsn) as db:
            db.execute("SELECT pg_advisory_xact_lock(hashtext('paperagent-offline-migration'))")
            for table in ("research_papers", "research_chunks", "research_summaries",
                          "research_workflows", "research_shared_vectors"):
                if db.execute(f"SELECT EXISTS(SELECT 1 FROM {table})").fetchone()[0]:
                    raise RuntimeError(f"{table} is not empty; use an empty destination database")
            counts = {"papers": 0, "chunks": 0, "vectors": 0, "summaries": 0, "workflows": 0}
            for paper in old.execute("SELECT * FROM papers") if "papers" in tables else []:
                record = dict(paper)
                old_owner, ident = record["owner"], record["id"]
                owner = owners.get(old_owner, old_owner)
                chunks = old.execute("SELECT * FROM paper_chunks WHERE owner=? AND paper_id=? ORDER BY ordinal",
                                     (old_owner, ident)).fetchall()
                metadata = {key: record.get(key) for key in ("id", "title", "source", "doi", "ccf_rank", "page_count",
                            "chunk_size", "chunk_overlap", "index_version", "venue", "year", "ccf_source",
                            "ccf_version", "ccf_verified", "month", "date_source", "content_scope", "provider", "external_id")}
                metadata["authors"] = json.loads(record["authors"])
                metadata["ccf_verified"] = bool(metadata["ccf_verified"])
                metadata["content_scope"] = metadata["content_scope"] or "full_text"
                vectors = {}
                status = record["status"]
                if status == "ready" and not rebuild_vectors:
                    path, model = record.get("vector_path"), record.get("model")
                    path = vector_paths.get(path, path)
                    if not path or not model or not Path(path).exists():
                        raise RuntimeError(f"Vector source unavailable for paper {ident}; restore it or use --rebuild-vectors")
                    collection = _client(path).get_collection(_collection_name(model), embedding_function=None)
                    ids = [_vector_id(old_owner, ident, chunk["chunk_id"]) for chunk in chunks]
                    result = collection.get(ids=ids, include=["embeddings"])
                    vectors = dict(zip(result["ids"], result["embeddings"]))
                    if len(vectors) != len(ids):
                        raise RuntimeError(f"Missing Chroma vectors for paper {ident}; use --rebuild-vectors")
                if status == "ready" and rebuild_vectors:
                    status = "indexing"
                db.execute("""INSERT INTO research_papers(owner,id,metadata,status,model,generation,error,created_at,updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (owner, ident, Jsonb(metadata), status, record.get("model"), record["generation"], record.get("error"),
                     record["created_at"], record["updated_at"]))
                counts["papers"] += 1
                for chunk in chunks:
                    payload = json.loads(chunk["payload"])
                    embedding = vectors.get(_vector_id(old_owner, ident, chunk["chunk_id"]))
                    db.execute("""INSERT INTO research_chunks(owner,paper_id,chunk_id,ordinal,payload,tokens,embedding)
                        VALUES (%s,%s,%s,%s,%s,to_tsvector('simple',%s),%s::vector)""",
                        (owner, ident, chunk["chunk_id"], chunk["ordinal"], Jsonb(payload),
                         " ".join(tokenize(passage_text(payload))), _vector(embedding) if embedding is not None else None))
                    counts["chunks"] += 1
                    counts["vectors"] += int(embedding is not None)
            if "summaries" in tables:
                for row in old.execute("SELECT * FROM summaries"):
                    db.execute("INSERT INTO research_summaries VALUES (%s,%s,%s,%s,%s)",
                               (row["id"], owners.get(row["owner"], row["owner"]), row["session"], row["summary"], row["created"]))
                    counts["summaries"] += 1
            if "completed_workflows" in tables:
                for row in old.execute("SELECT * FROM completed_workflows ORDER BY rowid"):
                    db.execute("""INSERT INTO research_workflows(owner,session,workflow_id,revision,workflow)
                        VALUES (%s,%s,%s,%s,%s)""", (owners.get(row["owner"], row["owner"]), row["session"],
                        row["workflow_id"], row["revision"], Jsonb(json.loads(row["workflow"]))))
                    counts["workflows"] += 1
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite", required=True, help="read-only path to the stopped SQLite database")
    parser.add_argument("--dsn", required=True, help="PostgreSQL connection string; use PGPASSWORD for password")
    parser.add_argument("--owner-map", help="JSON file mapping existing owner IDs to new IDs")
    parser.add_argument("--vector-path-map", help="JSON mapping old Chroma absolute paths to their backup locations")
    parser.add_argument("--rebuild-vectors", action="store_true", help="mark ready papers for later re-embedding")
    args = parser.parse_args()
    owners = json.loads(Path(args.owner_map).read_text(encoding="utf-8")) if args.owner_map else {}
    if not isinstance(owners, dict) or any(not isinstance(k, str) or not isinstance(v, str) or not v for k, v in owners.items()):
        parser.error("owner map must be a JSON object of nonempty string IDs")
    vector_paths = json.loads(Path(args.vector_path_map).read_text(encoding="utf-8")) if args.vector_path_map else {}
    if not isinstance(vector_paths, dict) or any(not isinstance(k, str) or not isinstance(v, str) or not v
                                                for k, v in vector_paths.items()):
        parser.error("vector path map must be a JSON object of nonempty string paths")
    print(json.dumps(migrate(args.sqlite, args.dsn, owners, args.rebuild_vectors, vector_paths), ensure_ascii=False))


if __name__ == "__main__":
    main()
