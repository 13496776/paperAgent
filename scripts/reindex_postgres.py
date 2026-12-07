"""Rebuild migrated pending vectors from saved paper chunks."""
import argparse
import json
import os
from pathlib import Path

from corecoder.papers.corpus import load_embedding_model
from corecoder.papers.postgres_storage import PostgresCorpusStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default=os.environ.get("PAPER_DATABASE_URL"), help="PostgreSQL connection string")
    parser.add_argument("--shared-json", help="also build vectors for the shared JSON corpus")
    args = parser.parse_args()
    if not args.dsn:
        parser.error("set PAPER_DATABASE_URL or pass --dsn")
    store = PostgresCorpusStore(args.dsn)
    with store._connect() as db:
        rows = db.execute("SELECT owner,id FROM research_papers WHERE status='indexing' ORDER BY owner,id").fetchall()
    shared = json.loads(Path(args.shared_json).read_text(encoding="utf-8")) if args.shared_json else []
    if not rows and not shared:
        print("No pending papers")
        return
    encoder = load_embedding_model()
    failures = []
    for owner, paper in rows:
        try:
            store.ensure_indexed(owner, encoder, paper_id=paper)
            print(f"indexed owner={owner} paper={paper}")
        except Exception as exc:  # noqa: BLE001 - Continue rebuilding the remaining papers.
            failures.append((owner, paper))
            print(f"failed owner={owner} paper={paper}: {exc}")
    if shared:
        query = encoder.encode(["shared corpus"], normalize_embeddings=True)[0]
        store.shared_vector_search(shared, query, encoder, 1)
        print(f"indexed {len(shared)} shared chunks")
    if failures:
        raise SystemExit(f"{len(failures)} paper(s) failed; rerun after resolving the error")


if __name__ == "__main__":
    main()
