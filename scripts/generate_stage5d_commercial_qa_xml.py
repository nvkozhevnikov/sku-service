"""CLI: render a read-only Stage 5D commercial diagnostic XML.

Row projection lives in universal_supplier.commercial_qa_xml.

The database mode reads the current passive-commercial projection only.  It
does not run selection, create a Sterbrust identity, or produce an ESOL
payload.  The old report mode remains for offline regression fixtures.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from universal_supplier.xml_export import supplier_xml_bytes
from universal_supplier.commercial_qa_xml import (
    CURRENT_COMMERCIAL_ROWS_SQL, rows_from_database_records, rows_from_reports,
)


def rows_from_database(*, host: str, port: int, dbname: str, user: str,
                       password: str | None, sslmode: str) -> list[dict]:
    import psycopg

    targets = {
        ("127.0.0.1", 55447, "stage4_commercial_qa", "stage4_runtime"):
            ("stage4_commercial_qa", "stage4_runtime", "17.11", False, 7689025282387590508),
        ("127.0.0.1", 55449, "universal_supplier_server", "rc_readonly"):
            ("universal_supplier_server", "rc_readonly", "17.11", False, 7691270601420084116),
    }
    expected = targets.get((host, port, dbname, user))
    if expected is None:
        raise RuntimeError("diagnostic XML target is not an approved isolated database")

    kwargs = {"host": host, "port": port, "dbname": dbname, "user": user,
              "sslmode": sslmode, "autocommit": True,
              "options": "-c default_transaction_read_only=on"}
    if password:
        kwargs["password"] = password
    with psycopg.connect(**kwargs) as connection:
        with connection.cursor() as cursor:
            cursor.execute("BEGIN READ ONLY")
            cursor.execute("SELECT current_database(),current_user,current_setting('server_version'),"
                           "pg_is_in_recovery(),system_identifier FROM pg_control_system()")
            if tuple(cursor.fetchone()) != expected:
                raise RuntimeError("diagnostic XML target identity changed")
            cursor.execute(CURRENT_COMMERCIAL_ROWS_SQL, ("intervesp", "beka_mak", "beka_mak_tr"))
            columns = [item.name for item in cursor.description]
            records = [dict(zip(columns, values)) for values in cursor.fetchall()]
            cursor.execute("COMMIT")
    return rows_from_database_records(records)


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a read-only Stage 5D commercial QA XML.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--report", type=Path, action="append",
                        help="Offline legacy report input for a regression fixture.")
    source.add_argument("--from-db", action="store_true",
                        help="Read only current passive-commercial rows from an explicit PostgreSQL connection.")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary-out", type=Path,
                        help="Optional JSON summary for the generated diagnostic XML.")
    parser.add_argument("--db-host")
    parser.add_argument("--db-port", type=int)
    parser.add_argument("--db-name")
    parser.add_argument("--db-user")
    parser.add_argument("--db-sslmode", default="disable")
    parser.add_argument("--db-password-env", default="DB_PASSWORD")
    parser.add_argument("--db-use-password-file", action="store_true")
    args = parser.parse_args()
    if args.from_db:
        required = {"--db-host": args.db_host, "--db-port": args.db_port,
                    "--db-name": args.db_name, "--db-user": args.db_user}
        missing = [key for key, value in required.items() if value in (None, "")]
        password = os.environ.get(args.db_password_env)
        if missing or (not password and not args.db_use_password_file):
            parser.error("--from-db requires explicit DB host/port/name/user and a password source")
        rows = rows_from_database(host=args.db_host, port=args.db_port, dbname=args.db_name,
                                  user=args.db_user, password=password, sslmode=args.db_sslmode)
    else:
        rows = rows_from_reports(args.report)
    document = supplier_xml_bytes(rows)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(document)
    summary = {
        "products": len(rows), "by_supplier": {site: sum(1 for row in rows if row["supplier_code"] == site)
                                        for site in sorted({row["supplier_code"] for row in rows})},
        "current_price_states": {state: sum(1 for row in rows if row.get("price_source") == state)
                                 for state in sorted({str(row.get("price_source") or "") for row in rows})},
        "sha256": hashlib.sha256(document).hexdigest(), "output": str(args.output),
        "diagnostic_only": True,
    }
    if args.summary_out:
        args.summary_out.parent.mkdir(parents=True, exist_ok=True)
        args.summary_out.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
