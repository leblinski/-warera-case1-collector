import gzip
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import store

T0 = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)


def write(root, rel, data):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data if isinstance(data, bytes) else data.encode())


def tree(root):
    return {k: v.read_bytes() for k, v in store.local_files(root).items()}


class ArchiveStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "a"
        self.b = store.MemBucket()
        write(self.root, "data/books/2026-12-10.jsonl", '{"t":1}\n' * 20000)
        write(self.root, "data/archive/cases/2026-12-10.json.gz", gzip.compress(b'{"x":1}' * 30000))
        write(self.root, "data/archive/cases/state.json", '{"streams":{}}')
        write(self.root, "data/gear/2026-11-01.json", "{}")
        write(self.root, "data/supply.json", "{}")
        write(self.root, "data/warera_case1_market.json", "rolling cache: not the store's")
        write(self.root, "data/archive/x.json.tmp", "half written")
        self.log = []
        store.seed(self.b, self.root, T0, log=self.log.append)

    def tearDown(self):
        self.tmp.cleanup()

    def other(self):
        o = Path(self.tmp.name) / "b"
        store.pull(self.b, o, log=self.log.append)
        return o

    def test_seed_keeps_exactly_the_stored_paths_and_compresses_plain_files(self):
        m = store.read_manifest(self.b)
        self.assertEqual(sorted(m["files"]), ["data/archive/cases/2026-12-10.json.gz", "data/archive/cases/state.json",
                                              "data/books/2026-12-10.jsonl", "data/gear/2026-11-01.json", "data/supply.json"])
        body, meta = self.b.get("data/books/2026-12-10.jsonl")
        self.assertEqual(meta, {"z": "1"})
        self.assertLess(len(body), 2000)
        self.assertEqual(self.b.get("data/archive/cases/2026-12-10.json.gz")[1], {})   # already gzip: as is
        with self.assertRaises(store.StoreError):
            store.seed(self.b, self.root, T0)                                          # never over an archive

    def test_pull_into_an_empty_checkout_gives_the_same_bytes(self):
        o = self.other()
        self.assertEqual(tree(o), tree(self.root))
        r = store.pull(self.b, o, log=self.log.append)
        self.assertEqual((r["same"], r["fetched"]), (5, 0))

    def test_push_sends_changes_and_keeps_the_before_copy(self):
        write(self.root, "data/books/2026-12-10.jsonl", '{"t":1}\n' * 20000 + '{"t":2}\n')
        write(self.root, "data/books/2026-12-11.jsonl", '{"t":3}\n')
        r = store.push(self.b, self.root, T0 + timedelta(minutes=15), "42", log=self.log.append)
        self.assertEqual((r["added"], r["changed"], r["blocked"]),
                         (["data/books/2026-12-11.jsonl"], ["data/books/2026-12-10.jsonl"], []))
        before = self.b.get("v/20261210T121500Z-42/data/books/2026-12-10.jsonl")
        self.assertEqual(store.unpack(*before), b'{"t":1}\n' * 20000)
        self.assertEqual(tree(self.other()), tree(self.root))
        r = store.push(self.b, self.root, T0 + timedelta(minutes=30), "43", log=self.log.append)
        self.assertEqual(r["added"] + r["changed"] + r["removed"], [])               # nothing new: nothing sent

    def test_a_shrinking_day_file_and_a_vanished_file_are_refused(self):
        write(self.root, "data/books/2026-12-10.jsonl", '{"t":1}\n' * 100)
        (self.root / "data/archive/cases/state.json").unlink()
        (self.root / "data/gear/2026-11-01.json").unlink()                           # pruned on purpose: fine
        r = store.push(self.b, self.root, T0 + timedelta(minutes=15), "7", log=self.log.append)
        self.assertEqual(len(r["blocked"]), 2)
        self.assertEqual(r["removed"], ["data/gear/2026-11-01.json"])
        self.assertEqual(len(store.unpack(*self.b.get("data/books/2026-12-10.jsonl"))), 8 * 20000)
        self.assertIsNotNone(self.b.get("data/archive/cases/state.json"))
        self.assertIsNone(self.b.get("data/gear/2026-11-01.json"))
        self.assertIsNotNone(self.b.get("v/20261210T121500Z-7/data/gear/2026-11-01.json"))

    def test_restore_rebuilds_any_moment_and_old_copies_go_after_30_days(self):
        first = tree(self.root)
        write(self.root, "data/supply.json", '{"v":2}')
        store.push(self.b, self.root, T0 + timedelta(hours=1), "1", log=self.log.append)
        mid = tree(self.root)
        write(self.root, "data/supply.json", '{"v":3}')
        write(self.root, "data/archive/new.json", "[]")
        (self.root / "data/gear/2026-11-01.json").unlink()
        store.push(self.b, self.root, T0 + timedelta(hours=2), "2", log=self.log.append)
        for at, want in ((T0 + timedelta(minutes=30), first), (T0 + timedelta(minutes=90), mid),
                         (T0 + timedelta(hours=3), tree(self.root))):
            out = Path(self.tmp.name) / ("r" + at.strftime("%H%M"))
            store.restore(self.b, at, out, log=self.log.append)
            self.assertEqual(tree(out), want, at)
        store.push(self.b, self.root, T0 + timedelta(days=30, hours=1, minutes=30), "3", log=self.log.append)
        self.assertEqual(self.b.dirs("v/"), ["v/20261210T140000Z-2/"])

    def test_report_names_refused_files_for_the_notice(self):
        write(self.root, "data/books/2026-12-10.jsonl", "")
        r = store.push(self.b, self.root, T0, "9", log=self.log.append)
        self.assertIn("would shrink", r["blocked"][0])


if __name__ == "__main__":
    unittest.main()
