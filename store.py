#!/usr/bin/env python3
"""The collector's history files, kept in a Cloudflare R2 bucket instead of in git.

Committing them grew the repository by 130-180 MB a day: today's case file is gzip, so
every 15-minute rewrite was a whole new blob that git could not delta. In the bucket a run
replaces the file and the repository stays the size of the code.

What is kept (the same paths the workflow used to commit):
    data/archive/**, data/books/**, data/gear/**, data/supply.json, data/recipes.json

Layout of the bucket:
    data/<path>               the latest copy of each file, under its own path. Anything not
                              already .gz is stored gzip'd (metadata z=1) and unpacked on the
                              way down, so the collector sees exactly the files it wrote.
    manifest.json             every file's sha256 (of the unpacked bytes), size and the run that
                              last changed it. Written last: a run that dies mid-upload leaves
                              the previous manifest standing.
    v/<stamp>/<path>          what a file held *before* the run <stamp> changed or removed it,
    v/<stamp>/_run.json       and which files that run added, changed and removed. Kept
                              KEEP_DAYS days. With these, `restore --at T` rebuilds every file
                              exactly as it stood at any moment in that window.
    backup/                   one-off copies (the git history before it was trimmed).

Safety rules on the way up (a refused file keeps the bucket's copy and makes the run fail
loudly, so it is looked at rather than lost):
    - a dated file (name starts YYYY-MM-DD) under data/archive or data/books of 64 kB or more
      may not shrink by more than 10%: those files only ever grow;
    - a file may only disappear under data/gear and data/archive/alliances, where the
      collector prunes on purpose.

Commands:
    store.py seed              first copy into an empty bucket, then read every file back
    store.py pull              bring the bucket's files down (only those that differ)
    store.py push              send this run's changes up, keep the before-copies, prune
    store.py verify            read every file back and check it against the manifest
    store.py restore --at T --to DIR    every file as it stood at time T (UTC)
    store.py backup FILE       upload FILE to backup/ (large files go up in parts)

Credentials come from the environment and are never printed: R2_ACCESS_KEY_ID,
R2_SECRET_ACCESS_KEY, CLOUDFLARE_ACCOUNT_ID, R2_BUCKET.
"""
import argparse
import gzip
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PATHS = ("data/archive", "data/books", "data/gear", "data/supply.json", "data/recipes.json")
PRUNED = ("data/gear/", "data/archive/alliances/")     # the collector deletes here on purpose
KEEP_DAYS = 30
MANIFEST = "manifest.json"
VERS = "v/"
SHRINK_MIN, SHRINK_BY = 64 * 1024, 0.9
DATED = re.compile(r"^\d{4}-\d{2}-\d{2}")
REPORT = ROOT / "data" / "store-report.json"           # read by tools/notify.py; never kept


class StoreError(Exception):
    pass


# ---- buckets ---------------------------------------------------------------------------

class R2Bucket:
    """The real bucket, through R2's S3-compatible API."""

    def __init__(self, bucket=None):
        import boto3
        from botocore.config import Config
        need = ("R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "CLOUDFLARE_ACCOUNT_ID")
        missing = [n for n in need if not os.environ.get(n)]
        if missing:
            raise StoreError("missing " + ", ".join(missing))
        self.name = bucket or os.environ.get("R2_BUCKET") or "warera-archive"
        # R2 does not take the checksum headers newer clients add by default.
        cfg = Config(region_name="auto", retries={"max_attempts": 6, "mode": "standard"},
                     request_checksum_calculation="when_required",
                     response_checksum_validation="when_required")
        self.s3 = boto3.client(
            "s3", endpoint_url=os.environ.get("R2_ENDPOINT")       # a local test server; R2 otherwise
            or f"https://{os.environ['CLOUDFLARE_ACCOUNT_ID']}.r2.cloudflarestorage.com",
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"], config=cfg)

    def get(self, key):
        try:
            r = self.s3.get_object(Bucket=self.name, Key=key)
        except self.s3.exceptions.NoSuchKey:
            return None
        return r["Body"].read(), dict(r.get("Metadata") or {})

    def put(self, key, body, meta=None):
        self.s3.put_object(Bucket=self.name, Key=key, Body=body, Metadata=meta or {})

    def copy(self, src, dst):
        self.s3.copy_object(Bucket=self.name, Key=dst, CopySource={"Bucket": self.name, "Key": src},
                            MetadataDirective="COPY")

    def delete(self, keys):
        keys = list(keys)
        for i in range(0, len(keys), 1000):
            self.s3.delete_objects(Bucket=self.name, Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]],
                                                             "Quiet": True})

    def keys(self, prefix):
        out = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.name, Prefix=prefix):
            out += [o["Key"] for o in page.get("Contents", [])]
        return out

    def dirs(self, prefix):
        out = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.name, Prefix=prefix, Delimiter="/"):
            out += [p["Prefix"] for p in page.get("CommonPrefixes", [])]
        return out

    def upload_file(self, path, key):
        self.s3.upload_file(str(path), self.name, key)


class MemBucket:
    """A bucket in memory, for the tests."""

    def __init__(self):
        self.objs = {}

    def get(self, key):
        o = self.objs.get(key)
        return (o[0], dict(o[1])) if o else None

    def put(self, key, body, meta=None):
        self.objs[key] = (bytes(body), dict(meta or {}))

    def copy(self, src, dst):
        self.objs[dst] = self.objs[src]

    def delete(self, keys):
        for k in list(keys):
            self.objs.pop(k, None)

    def keys(self, prefix):
        return sorted(k for k in self.objs if k.startswith(prefix))

    def dirs(self, prefix):
        return sorted({prefix + k[len(prefix):].split("/", 1)[0] + "/"
                       for k in self.objs if k.startswith(prefix) and "/" in k[len(prefix):]})

    def upload_file(self, path, key):
        self.put(key, Path(path).read_bytes())


# ---- files -----------------------------------------------------------------------------

def sha(data):
    return hashlib.sha256(data).hexdigest()


def pack(rel, raw):
    if rel.endswith(".gz"):
        return raw, {}
    return gzip.compress(raw, compresslevel=6, mtime=0), {"z": "1"}


def unpack(body, meta):
    return gzip.decompress(body) if meta.get("z") == "1" else body


def local_files(root):
    """{relative path: absolute path} for everything the store keeps."""
    root = Path(root)
    out = {}
    for p in PATHS:
        base = root / p
        if base.is_file():
            out[p] = base
        elif base.is_dir():
            for f in base.rglob("*"):
                if f.is_file() and not f.name.endswith(".tmp") and "__pycache__" not in f.parts:
                    out[f.relative_to(root).as_posix()] = f
    return out


def write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".store.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def stamp_of(now, run=None):
    s = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{s}-{run}" if run else s


def time_of(stamp):
    return datetime.strptime(stamp.split("-")[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def read_manifest(bucket):
    got = bucket.get(MANIFEST)
    if not got:
        return None
    m = json.loads(got[0])
    if m.get("version") != 1 or not isinstance(m.get("files"), dict):
        raise StoreError("manifest.json is not one this code understands")
    return m


def report(**kw):
    try:
        write_atomic(REPORT, json.dumps(kw, indent=1).encode())
    except OSError:
        pass


# ---- commands --------------------------------------------------------------------------

def seed(bucket, root, now, log=print):
    """Copy every local file into an empty bucket, then read each one back."""
    if read_manifest(bucket):
        raise StoreError("the bucket already holds an archive; seed is for an empty one")
    files, stamp = local_files(root), stamp_of(now, "seed")
    entries, sent, raw_total = {}, 0, 0
    for rel in sorted(files):
        raw = files[rel].read_bytes()
        body, meta = pack(rel, raw)
        bucket.put(rel, body, meta)
        entries[rel] = {"sha": sha(raw), "size": len(raw), "at": stamp}
        sent += len(body)
        raw_total += len(raw)
    bad = check(bucket, entries)
    if bad:
        raise StoreError(f"{len(bad)} files did not read back the same, first: {bad[0]}")
    bucket.put(MANIFEST, json.dumps({"version": 1, "run": stamp, "updated": now.isoformat(),
                                     "files": entries}, sort_keys=True).encode())
    log(f"Seeded {len(entries)} files: {raw_total / 1e6:.1f} MB, {sent / 1e6:.1f} MB stored; "
        f"every file read back and matched.")
    return {"files": len(entries), "raw": raw_total, "stored": sent}


def check(bucket, entries):
    """Paths whose stored copy does not unpack to the manifest's bytes."""
    bad = []
    for rel, e in sorted(entries.items()):
        got = bucket.get(rel)
        if not got or sha(unpack(*got)) != e["sha"]:
            bad.append(rel)
    return bad


def verify(bucket, root, log=print):
    m = read_manifest(bucket)
    if not m:
        raise StoreError("the bucket holds no archive yet")
    bad = check(bucket, m["files"])
    local = local_files(root)
    differ = [rel for rel, e in m["files"].items()
              if rel in local and sha(local[rel].read_bytes()) != e["sha"]]
    log(f"{len(m['files'])} files in the bucket, {len(bad)} unreadable or wrong; "
        f"{len(differ)} differ from the local copy.")
    for rel in bad[:20]:
        log("  wrong in bucket: " + rel)
    return {"files": len(m["files"]), "bad": bad, "differ": differ}


def pull(bucket, root, log=print):
    """Make the local files match the bucket. Files the bucket does not know are left alone."""
    m = read_manifest(bucket)
    if not m:
        raise StoreError("the bucket holds no archive yet (run seed first)")
    root, local = Path(root), local_files(root)
    same = fetched = size = 0
    odd = []
    for rel, e in sorted(m["files"].items()):
        if rel in local and local[rel].stat().st_size == e["size"] and sha(local[rel].read_bytes()) == e["sha"]:
            same += 1
            continue
        got = bucket.get(rel)
        if not got:
            raise StoreError(f"{rel} is in the manifest but not in the bucket")
        raw = unpack(*got)
        if sha(raw) != e["sha"]:
            # Newer than the manifest: a run that uploaded and then died before writing it.
            # Its bytes passed validation before they were sent, so they stand.
            odd.append(rel)
        write_atomic(root / rel, raw)
        fetched += 1
        size += len(raw)
    log(f"Archive from R2: {same} files already here, {fetched} brought down ({size / 1e6:.1f} MB)"
        + (f"; {len(odd)} newer than the manifest: {', '.join(odd[:5])}" if odd else "") + ".")
    return {"same": same, "fetched": fetched, "bytes": size, "newer": odd}


def push(bucket, root, now, run=None, log=print):
    """Send what changed, keeping each file's previous copy for KEEP_DAYS days."""
    m = read_manifest(bucket)
    if not m:
        raise StoreError("the bucket holds no archive yet (run seed first)")
    stamp = stamp_of(now, run)
    files, old = local_files(root), m["files"]
    added, changed, removed, blocked = [], [], [], []
    raws = {}
    for rel, path in sorted(files.items()):
        raw = path.read_bytes()
        h = sha(raw)
        e = old.get(rel)
        if e and e["sha"] == h:
            continue
        if e and DATED.match(rel.rsplit("/", 1)[-1]) and rel.startswith(("data/archive/", "data/books/")) \
                and e["size"] >= SHRINK_MIN and len(raw) < SHRINK_BY * e["size"]:
            blocked.append(f"{rel} would shrink {e['size']} -> {len(raw)} bytes")
            continue
        raws[rel] = (raw, h)
        (changed if e else added).append(rel)
    for rel in sorted(set(old) - set(files)):
        if rel.startswith(PRUNED):
            removed.append(rel)
        else:
            blocked.append(f"{rel} is gone here; the bucket's copy is kept")
    new = dict(old)
    # Before-copies first, so a file is never replaced without its previous bytes kept.
    for rel in changed + removed:
        bucket.copy(rel, f"{VERS}{stamp}/{rel}")
    for rel in added + changed:
        raw, h = raws[rel]
        body, meta = pack(rel, raw)
        bucket.put(rel, body, meta)
        new[rel] = {"sha": h, "size": len(raw), "at": stamp}
    if removed:
        bucket.delete(removed)
        for rel in removed:
            new.pop(rel, None)
    if added or changed or removed:
        bucket.put(f"{VERS}{stamp}/_run.json", json.dumps(
            {"at": now.isoformat(), "added": added, "changed": changed, "removed": removed}).encode())
        bucket.put(MANIFEST, json.dumps({"version": 1, "run": stamp, "updated": now.isoformat(),
                                         "files": new}, sort_keys=True).encode())
    pruned = prune(bucket, now)
    sent = sum(len(raws[r][0]) for r in added + changed)
    log(f"Archive to R2: {len(added)} new, {len(changed)} changed, {len(removed)} removed "
        f"({sent / 1e6:.1f} MB); {pruned} old run copies past {KEEP_DAYS} days dropped.")
    for b in blocked:
        log("  REFUSED: " + b)
    return {"added": added, "changed": changed, "removed": removed, "blocked": blocked, "pruned": pruned}


def prune(bucket, now, days=KEEP_DAYS):
    cut, n = now - timedelta(days=days), 0
    for d in bucket.dirs(VERS):
        try:
            when = time_of(d[len(VERS):].rstrip("/"))
        except ValueError:
            continue
        if when < cut:
            bucket.delete(bucket.keys(d))
            n += 1
    return n


def restore(bucket, at, dest, log=print):
    """Every file as it stood at time `at`: the latest copy, unless a later run changed or
    removed it (then that run's before-copy), or added it (then it did not exist yet)."""
    m = read_manifest(bucket)
    if not m:
        raise StoreError("the bucket holds no archive yet")
    runs = []
    for d in bucket.dirs(VERS):
        s = d[len(VERS):].rstrip("/")
        try:
            when = time_of(s)
        except ValueError:
            continue
        if when > at:
            runs.append((when, s))
    runs.sort()
    decided = {}
    for _, s in runs:
        got = bucket.get(f"{VERS}{s}/_run.json")
        if not got:
            continue
        r = json.loads(got[0])
        for rel in r.get("changed", []) + r.get("removed", []):
            decided.setdefault(rel, f"{VERS}{s}/{rel}")
        for rel in r.get("added", []):
            decided.setdefault(rel, None)
    dest = Path(dest)
    n = 0
    for rel in sorted(set(m["files"]) | set(decided)):
        key = decided.get(rel, rel)
        if key is None:
            continue
        got = bucket.get(key)
        if not got:
            raise StoreError(f"{key} is missing; {at.isoformat()} may be older than the {KEEP_DAYS}-day window")
        write_atomic(dest / rel, unpack(*got))
        n += 1
    log(f"Restored {n} files as they stood at {at.isoformat()} into {dest}.")
    return n


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=("seed", "pull", "push", "verify", "restore", "backup"))
    ap.add_argument("file", nargs="?", help="backup: the file to upload")
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--run", default=os.environ.get("GITHUB_RUN_ID"))
    ap.add_argument("--at", help="restore: a UTC time, e.g. 2026-12-20T10:00")
    ap.add_argument("--to", type=Path, help="restore: where to write the files")
    a = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    try:
        bucket = R2Bucket()
        if a.command == "seed":
            seed(bucket, a.root, now)
        elif a.command == "pull":
            r = pull(bucket, a.root)
            report(step="pull", ok=True, **{k: v for k, v in r.items() if k != "newer"}, newer=len(r["newer"]))
        elif a.command == "push":
            r = push(bucket, a.root, now, a.run)
            report(step="push", ok=not r["blocked"], added=len(r["added"]), changed=len(r["changed"]),
                   removed=len(r["removed"]), refused=r["blocked"][:10])
            if r["blocked"]:
                return 2
        elif a.command == "verify":
            r = verify(bucket, a.root)
            if r["bad"]:
                return 2
        elif a.command == "restore":
            if not (a.at and a.to):
                ap.error("restore needs --at and --to")
            at = datetime.fromisoformat(a.at)
            restore(bucket, at if at.tzinfo else at.replace(tzinfo=timezone.utc), a.to)
        elif a.command == "backup":
            if not a.file:
                ap.error("backup needs a file")
            key = "backup/" + Path(a.file).name
            bucket.upload_file(a.file, key)
            print(f"Uploaded {Path(a.file).stat().st_size / 1e6:.0f} MB to {key}.")
    except StoreError as e:
        print(f"Archive store: {e}", file=sys.stderr)
        report(step=a.command, ok=False, error=str(e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
