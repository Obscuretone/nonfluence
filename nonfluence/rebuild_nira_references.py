"""Rebuild only the Nira HQ reference rows for one workspace."""

import argparse
import json
from pathlib import Path

from .references import nira_hq_url, references, stable_nira_id
from .storage import open_store
from .store import Invalid


def rebuild(store, *, uuid_only=False):
    if store.classification != "private" or not store.nira_url:
        raise Invalid("Use a private workspace with a configured Nira base URL.")
    indexed = 0
    with store.connect(mutate=True) as db:
        pages = db.execute("SELECT id FROM pages WHERE space = ? ORDER BY id", (store.space,)).fetchall()
        for page in pages:
            target = page["id"]
            markdown = store._get(db, target)["markdown"]
            rows = [
                (target, ref.kind, ref.target_id, ref.label)
                for ref in references(markdown, store.nira_url)
                if ref.kind.startswith("nira_hq_") and (not uuid_only or stable_nira_id(ref.target_id))
            ]
            db.execute(
                "DELETE FROM page_references WHERE source_id = ? AND kind IN ('nira_hq_project', 'nira_hq_issue')",
                (target,),
            )
            db.executemany(
                "INSERT INTO page_references(source_id, kind, target_id, label) VALUES (?, ?, ?, ?)",
                rows,
            )
            indexed += len(rows)
    return {"space": store.space, "pages": len(pages), "nira_references": indexed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--db", type=Path)
    source.add_argument("--mariadb-config", type=Path)
    parser.add_argument("--space", required=True)
    parser.add_argument("--nira-url", required=True)
    parser.add_argument("--uuid-only", action="store_true", help="Exclude readable keys for rollback.")
    args = parser.parse_args()
    if not (args.db or args.mariadb_config).is_file():
        parser.error("The workspace database or configuration file must already exist.")
    store = open_store(
        args.db, args.mariadb_config, args.space, write=True, nira_url=nira_hq_url(args.nira_url),
    )
    print(json.dumps(rebuild(store, uuid_only=args.uuid_only)))


if __name__ == "__main__":
    main()
