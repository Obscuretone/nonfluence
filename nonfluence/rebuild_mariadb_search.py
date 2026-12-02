"""Rebuild and verify a MariaDB workspace's page search index in one transaction."""

import argparse
import json
from pathlib import Path

from .mariadb_store import MariaStore, PREFIX_INDEX_VERSION
from .store import DATABASE_IDS, Invalid


def rebuild(store, *, prefixes=True):
    version = PREFIX_INDEX_VERSION if prefixes else 1
    total = 0
    with store.connect(mutate=True) as db:
        pages = db.execute("SELECT id FROM pages ORDER BY id").fetchall()
        for page in pages:
            target = page["id"]
            content = db.execute("SELECT title, markdown FROM pages WHERE id = ?", (target,)).fetchone()
            expected = store.index_terms(db, target, content["title"], content["markdown"], prefixes=prefixes)
            stored = db.execute(
                "SELECT token, page_id, title_hits, body_hits FROM page_terms WHERE page_id = ?", (target,),
            )
            if set(expected) != {tuple(row.values()) for row in stored}:
                raise Invalid("Search index verification failed. The transaction was rolled back.")
            total += len(expected)
        db.execute("UPDATE workspace_metadata SET schema_version = ? WHERE singleton = 1", (version,))
    return {"schema_version": version, "pages": len(pages), "indexed_terms": total}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mariadb-config", type=Path, required=True)
    parser.add_argument("--classification", choices=DATABASE_IDS, default="private")
    parser.add_argument("--whole-words-only", action="store_true", help="Rebuild the earlier whole-word index for rollback.")
    args = parser.parse_args()
    store = MariaStore(args.mariadb_config, "personal", write=True, classification=args.classification)
    print(json.dumps(rebuild(store, prefixes=not args.whole_words_only)))


if __name__ == "__main__":
    main()
