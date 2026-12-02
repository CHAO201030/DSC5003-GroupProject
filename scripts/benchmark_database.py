#!/usr/bin/env python
"""Reproduce the database-query evaluation in the DSC5003 report.

The benchmark seeds a temporary SQLite database with the real CloudDisk
SQLAlchemy schema and exercises the main Gateway/VFS query paths:

* folder listing (owner + parent + status)
* search-result access filtering (100 file IDs)
* index-status aggregation
* file metadata lookup by primary key
* active-name conflict check
* MD5 deduplication lookup

It measures database query latency only; it does not start gRPC services,
read physical files, or measure HTTP overhead.

Run from the project root with DSC5003:

    conda run -n DSC5003 python scripts/benchmark_database.py

Example:

    conda run -n DSC5003 python scripts/benchmark_database.py \
        --sizes 1000,5000,10000,20000 --repetitions 100

Output is a Markdown table by default; ``--format latex`` and
``--format json`` are available for the report.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
from sqlalchemy import insert, select

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from services.gateway.coordinator import IndexCoordinator  # noqa: E402
from services.vfs_storage import VFSStorageService  # noqa: E402
from shared.config.settings import Settings  # noqa: E402
from shared.db.models import (  # noqa: E402
    ACTIVE,
    ACTIVE_DELETE_TOKEN,
    FILE,
    FOLDER,
    READY,
    IndexStatus,
    StorageObject,
    User,
    VFSNode,
    utcnow,
)
from shared.db.session import init_db, make_engine, make_session_factory  # noqa: E402

USER_ID = 1
ROOT_ID = 1
FOLDER_ID = 2
FIRST_FILE_ID = 3


def seed_database(session, size: int, now):
    """Insert one user, a root folder, one large folder and ``size`` files."""
    session.execute(
        insert(User).values(
            user_id=USER_ID,
            username="benchmark",
            password_hash="not-used",
            status=ACTIVE,
            created_at=now,
            updated_at=now,
        )
    )
    session.execute(
        insert(VFSNode).values(
            node_id=ROOT_ID,
            owner_id=USER_ID,
            parent_id=None,
            node_type=FOLDER,
            name="root",
            file_size=0,
            version=1,
            status=ACTIVE,
            delete_token=ACTIVE_DELETE_TOKEN,
            created_at=now,
            updated_at=now,
        )
    )
    session.execute(
        insert(VFSNode).values(
            node_id=FOLDER_ID,
            owner_id=USER_ID,
            parent_id=ROOT_ID,
            node_type=FOLDER,
            name="files",
            file_size=0,
            version=1,
            status=ACTIVE,
            delete_token=ACTIVE_DELETE_TOKEN,
            created_at=now,
            updated_at=now,
        )
    )

    objects = []
    nodes = []
    statuses = []
    for index in range(size):
        object_id = index + 1
        file_id = FIRST_FILE_ID + index
        md5 = hashlib.md5(f"clouddisk-benchmark-{index}".encode("utf-8")).hexdigest()
        objects.append(
            {
                "object_id": object_id,
                "content_md5": md5,
                "file_size": 128,
                "storage_key": f"{md5[:2]}/{md5[2:4]}/{md5}",
                "storage_backend": "local",
                "ref_count": 1,
                "created_at": now,
                "updated_at": now,
            }
        )
        nodes.append(
            {
                "node_id": file_id,
                "owner_id": USER_ID,
                "parent_id": FOLDER_ID,
                "node_type": FILE,
                "name": f"file-{index:06d}.txt",
                "storage_object_id": object_id,
                "file_size": 128,
                "mime_type": "text/plain",
                "content_md5": md5,
                "version": 1,
                "status": ACTIVE,
                "delete_token": ACTIVE_DELETE_TOKEN,
                "created_at": now,
                "updated_at": now,
            }
        )
        statuses.append(
            {
                "file_id": file_id,
                "current_version": 1,
                "keyword_status": READY,
                "semantic_status": READY,
                "keyword_index_version": 1,
                "semantic_model_version": "hash-ngram-v1-d1024",
                "retry_count": 0,
                "updated_at": now,
            }
        )

    session.execute(insert(StorageObject), objects)
    session.execute(insert(VFSNode), nodes)
    session.execute(insert(IndexStatus), statuses)
    session.commit()


def timed(callable_, repetitions: int) -> tuple[float, float]:
    callable_()
    callable_()
    samples: list[float] = []
    for _ in range(repetitions):
        started = time.perf_counter()
        callable_()
        samples.append((time.perf_counter() - started) * 1000.0)
    return statistics.median(samples), float(np.percentile(samples, 95))


def run_size(size: int, repetitions: int) -> dict:
    with tempfile.TemporaryDirectory(prefix=f"clouddisk-db-bench-{size}-") as tmp:
        root = Path(tmp)
        settings = Settings(
            database_url=f"sqlite:///{root / 'benchmark.db'}",
            data_dir=root,
            object_store_dir=root / "objects",
            temp_dir=root / "tmp",
            jwt_secret="benchmark-secret-0123456789",
            auto_create_tables=True,
        )
        engine = make_engine(settings.database_url)
        init_db(engine)
        session_factory = make_session_factory(engine)
        vfs = VFSStorageService(settings)
        coordinator = IndexCoordinator(settings, vfs, None, None)

        with session_factory() as session:
            seed_database(session, size, utcnow())

            chosen_ids = [
                FIRST_FILE_ID + (index * size // 100)
                for index in range(100)
            ]
            sample_file_id = FIRST_FILE_ID + size // 2
            sample_md5 = hashlib.md5(
                f"clouddisk-benchmark-{size // 2}".encode("utf-8")
            ).hexdigest()

            def folder_listing():
                vfs.list_children(
                    session, USER_ID, FOLDER_ID, page=1, page_size=20
                )

            def access_filter():
                vfs.active_files_by_ids(session, USER_ID, chosen_ids)

            def index_summary():
                coordinator.summary(session, USER_ID)

            def metadata_lookup():
                session.execute(
                    select(
                        VFSNode.node_id,
                        VFSNode.name,
                        VFSNode.file_size,
                        VFSNode.mime_type,
                    ).where(VFSNode.node_id == sample_file_id)
                ).one()

            def name_conflict_check():
                vfs._assert_name_free(
                    session, USER_ID, FOLDER_ID, f"missing-{size}"
                )

            def md5_lookup():
                session.execute(
                    select(StorageObject.object_id).where(
                        StorageObject.content_md5 == sample_md5
                    )
                ).one()

            measurements = {
                "folder_listing": timed(folder_listing, repetitions),
                "access_filter_100_ids": timed(access_filter, repetitions),
                "index_summary": timed(index_summary, repetitions),
                "metadata_lookup": timed(metadata_lookup, repetitions),
                "name_conflict_check": timed(name_conflict_check, repetitions),
                "md5_lookup": timed(md5_lookup, repetitions),
            }

        engine.dispose()

    return {
        "documents": size,
        **{
            name: {
                "p50_ms": round(values[0], 3),
                "p95_ms": round(values[1], 3),
            }
            for name, values in measurements.items()
        },
    }


def print_markdown(rows: list[dict]) -> None:
    columns = [
        ("folder_listing", "Folder listing"),
        ("access_filter_100_ids", "100-ID access filter"),
        ("index_summary", "Index summary"),
        ("metadata_lookup", "Metadata lookup"),
        ("name_conflict_check", "Name check"),
        ("md5_lookup", "MD5 lookup"),
    ]
    print("| VFS nodes | " + " | ".join(label for _, label in columns) + " |")
    print("|---:|" + "---:|" * len(columns))
    for row in rows:
        cells = []
        for key, _ in columns:
            cells.append(
                f"{row[key]['p50_ms']:.2f} / {row[key]['p95_ms']:.2f}"
            )
        print(f"| {row['documents']:,} | " + " | ".join(cells) + " |")


def print_latex(rows: list[dict]) -> None:
    columns = [
        ("folder_listing", "Folder listing"),
        ("access_filter_100_ids", "100-ID filter"),
        ("index_summary", "Index summary"),
        ("metadata_lookup", "Metadata"),
    ]
    print(r"\begin{tabular}{rrrrr}")
    print(r"\toprule")
    print(
        "VFS nodes & "
        + " & ".join(label for _, label in columns)
        + r" \\"
    )
    print(r"\midrule")
    for row in rows:
        cells = [
            f"{row[key]['p50_ms']:.2f}/{row[key]['p95_ms']:.2f}"
            for key, _ in columns
        ]
        print(f"{row['documents']:,} & " + " & ".join(cells) + r" \\")
    print(r"\bottomrule")
    print(r"\end{tabular}")


def main() -> int:
    parser = argparse.ArgumentParser(description="CloudDisk database-query benchmark")
    parser.add_argument(
        "--sizes",
        default="1000,5000,10000,20000",
        help="comma-separated VFS node counts (default: 1000,5000,10000,20000)",
    )
    parser.add_argument(
        "--repetitions",
        type=int,
        default=100,
        help="timed repetitions per query (default: 100)",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "latex", "json"),
        default="markdown",
        help="output format",
    )
    args = parser.parse_args()

    sizes = [int(value.strip()) for value in args.sizes.split(",") if value.strip()]
    if not sizes or any(size <= 0 for size in sizes):
        parser.error("--sizes must contain positive integers")
    if args.repetitions <= 0:
        parser.error("--repetitions must be positive")

    print(
        "Benchmark: SQLite primary database, direct VFS/Coordinator query paths. "
        "Each cell is p50 / p95 in milliseconds.",
        file=sys.stderr,
    )
    rows = []
    for size in sizes:
        row = run_size(size, args.repetitions)
        rows.append(row)
        print(f"finished N={size}", file=sys.stderr)

    if args.format == "json":
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    elif args.format == "latex":
        print_latex(rows)
    else:
        print_markdown(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
