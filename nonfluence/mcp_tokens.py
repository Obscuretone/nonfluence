"""Issue and revoke hosted MCP credentials from the service host."""

import argparse
import fcntl
import grp
import hashlib
import json
import os
import re
import secrets
import tempfile
from pathlib import Path


TOKEN = re.compile(r"nonfluence_[a-zA-Z0-9_-]{54}")
FINGERPRINT = re.compile(r"[0-9a-f]{64}")


def digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def load_tokens(path):
    records = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(records, dict) or any(
        not isinstance(record, dict)
        or record.get("scope") not in ("read", "write")
        or not isinstance(record.get("digest"), str)
        or not FINGERPRINT.fullmatch(record["digest"])
        for record in records.values()
    ):
        raise ValueError("Invalid MCP credential file")
    return records


def token_scope(path, authorization):
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not TOKEN.fullmatch(token):
        return None
    fingerprint = digest(token)
    for record in load_tokens(path).values():
        if secrets.compare_digest(record["digest"], fingerprint):
            return record["scope"]
    return None


def change_token(path, name, scope, group):
    lock_path = path.with_suffix(path.suffix + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            records = load_tokens(path)
        except FileNotFoundError:
            records = {}
        raw = None
        if scope is None:
            if name not in records:
                raise ValueError("No credential with that name")
            del records[name]
        else:
            if name in records:
                raise ValueError("That credential name is already in use")
            raw = "nonfluence_" + secrets.token_urlsafe(40)
            records[name] = {"digest": digest(raw), "scope": scope}

        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as output:
            temporary = Path(output.name)
            try:
                os.fchown(output.fileno(), -1, group)
                os.fchmod(output.fileno(), 0o640)
                json.dump(records, output)
                output.flush()
                os.fsync(output.fileno())
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        return raw


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--credentials", required=True, type=Path)
    parser.add_argument("--group", default="nonfluence", help="service group allowed to read the digests")
    commands = parser.add_subparsers(dest="action", required=True)
    issue = commands.add_parser("issue")
    issue.add_argument("name")
    issue.add_argument("--scope", choices=("read", "write"), default="read")
    revoke = commands.add_parser("revoke")
    revoke.add_argument("name")
    args = parser.parse_args()
    raw = change_token(args.credentials, args.name, getattr(args, "scope", None), grp.getgrnam(args.group).gr_gid)
    if raw:
        print(raw)


if __name__ == "__main__":
    main()
