"""Offline upgrade from direct OpenCode to Agent Adapter. Never touches Kubernetes."""
import argparse
import copy
import json
import sqlite3
from pathlib import Path, PurePosixPath

import yaml

from agent_backend.config import FrontendsConfig
from agent_backend.journal import Journal
from agent_backend.protocol import PROTOCOL_VERSION


def convert_configuration(raw):
    value = copy.deepcopy(raw)
    pool = value.get("control", {}).get("bucket_pool", {})
    if "opencode_host_path" in pool:
        pool["engine_host_path"] = pool.pop("opencode_host_path")
    for frontend in value["frontends"]:
        bucket = frontend["bucket"]
        if "opencode" not in bucket:
            continue
        if "adapter" in bucket:
            raise ValueError("both old and new configuration present")
        native = bucket.pop("opencode")
        port = native.pop("port", 4096)
        context = native.pop("context_root", "/opt/runtime-context")
        if native.get("binary", "/opt/opencode/opencode") == "/opt/opencode/opencode":
            native["binary"] = "/opt/agent/opencode"
        native["port"] = 4097 if port != 4097 else 4098
        bucket["adapter"] = {"backend": "opencode", "port": port,
            "context_root": context, "driver_options": native}
        if "plugin_dir" in native:
            plugin = PurePosixPath(native["plugin_dir"]).relative_to("/mnt/source")
            bucket["adapter"]["source_dirs"] = ["agent_adapter", plugin.as_posix()]
    FrontendsConfig.model_validate(value)
    return value


def migrate_control(path, *, apply=False):
    if not path.is_file():
        raise ValueError("control database does not exist")
    journal = Journal(path)  # Refuse while CU owns the writer lock.
    try:
        requests = journal.records("request")
        if any(not row.get("result") for row in requests) or journal.records("migration"):
            raise ValueError("drain all requests and finish session transfers using the old release first")
        if not apply:
            return
        backup = path.with_suffix(path.suffix + ".before-adapter")
        if backup.exists():
            raise ValueError("upgrade backup already exists; inspect it before repeating --apply")
        with sqlite3.connect(backup) as target:
            journal.db.backup(target)
        with journal.transaction():
            for row in requests:
                row.pop("native", None)
                row["protocol_version"] = PROTOCOL_VERSION
                journal.put("request", row["request_id"], row)
            for row in journal.records("bucket"):
                row.pop("opencode", None)
                row.pop("adapter", None)  # CU discovers the Adapter after Pod replacement.
                journal.put("bucket", row["bucket_id"], row)
    finally:
        journal.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="new configuration file; never overwrites")
    parser.add_argument("--control-db", type=Path)
    parser.add_argument("--apply", action="store_true", help="also upgrade a drained offline control database")
    args = parser.parse_args()
    if args.apply and not args.control_db:
        parser.error("--apply requires --control-db")
    result = convert_configuration(yaml.safe_load(args.config.read_text(encoding="utf-8")))
    if args.output.exists():
        parser.error("output already exists")
    if args.control_db:
        migrate_control(args.control_db, apply=args.apply)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    args.output.chmod(0o600)


if __name__ == "__main__":
    main()
