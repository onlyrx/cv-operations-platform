import argparse
import os
from pathlib import Path

import uvicorn

from .app import create_app
from .db import database_path as production_db_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Run an isolated CVOPS QA API")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--master-key-file", required=True, type=Path)
    parser.add_argument("--port", type=int, default=14180)
    args = parser.parse_args()

    selected_db = args.db.resolve()
    if selected_db == production_db_path().resolve():
        parser.error("QA API refuses to use the production database")
    if not selected_db.is_file():
        parser.error("QA database snapshot does not exist")
    master_key_file = args.master_key_file.resolve()
    if not master_key_file.is_file():
        parser.error("QA master key file does not exist")

    os.environ["CVOPS_SEED_DEMO"] = "0"
    os.environ["CVOPS_MASTER_KEY_FILE"] = str(master_key_file)
    qa_app = create_app(
        db_path=selected_db,
        allow_test_identity=True,
    )
    uvicorn.run(qa_app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
