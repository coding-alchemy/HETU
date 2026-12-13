"""Derived, hash-bound directories for range reads from large immutable libraries."""

import json
from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile
from zlib import error as CompressionError

from hetu_data.store import SnapshotTamperedError, _file_identity

_QUOTE_TABLES = {"daily_bars", "security_status", "adjustment_factors"}
_CACHE_ERRORS = (OSError, ValueError, KeyError, BadZipFile, CompressionError, EOFError)


def _bucket(code):
    return sha256(code.encode()).hexdigest()[:2]


def _pack(key, value):
    payload = json.dumps(value, separators=(",", ":")).encode()
    return sha256(key + payload).digest() + payload


def _unpack(key, data):
    if sha256(key + data[32:]).digest() != data[:32]:
        raise ValueError("invalid partition directory")
    return json.loads(data[32:])


def read_directory(path, key):
    """Like the range directory, secondary indexes are optional and hash-bound."""
    try:
        return _unpack(key, path.read_bytes())
    except _CACHE_ERRORS:
        return None


def write_directory(path, key, value):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=path.parent) as tmp:
            pending = Path(tmp) / path.name
            pending.write_bytes(_pack(key, value))
            pending.replace(path)
    except OSError:
        pass  # Read-only workbenches can still use the original files.


def _project(member, number, buckets):
    # Keep only inputs to the existing range and permission readers. Never save
    # the current grant, a permission decision, quote data or original contents.
    items = [{key: item[key] for key in ("product_id", "table", "source") if key in item}
             for item in member.get("items", ())]
    menu, common, shards = {}, [], set()
    for pos, row in enumerate(member.get("table_files", ())):
        menu[row["table"], row["product_id"]] = None
        parts = dict(s.split("=", 1) for s in row.get("partition", "").split("|") if "=" in s)
        if not parts.get("code"):
            common.append((pos, row))
            continue
        # Name searches and evidence reads span whole tables. Keep them
        # separate so a name lookup cannot pull in every quote shard.
        name = (_bucket(parts["code"]) if row["table"] in _QUOTE_TABLES
                else f"member-{number}")
        shards.add(name)
        buckets[name][str(number)].append((pos, row))
    return dict(mode=member.get("mode", "free"), items=items, common=common, shards=sorted(shards),
                table_files=[dict(table=t, product_id=p) for t, p in menu])


@lru_cache(maxsize=1)
def _directory(path, key, file_id):
    # Only immutable registration metadata is shared across renders and workers.
    # Source and derived-file identities both participate in the key.
    with ZipFile(path) as archive:
        return _unpack(key + b"directory", archive.read("directory"))


class RangeIndex:
    """One verified library header and an ordered directory of its locked members."""

    def __init__(self, path, folder, resources):
        self.path = path
        self.identity = _file_identity(path)
        self.key = sha256(repr(("range-v2", str(path), self.identity)).encode()).digest()
        self.target = folder / (sha256(str(path).encode()).hexdigest() + ".ranges")
        self.buckets = {}
        self.resources = resources
        self.archive = None
        self.verified = None
        self.additions = set()

    def check_partition(self, path, identity, expected, digest):
        """Extend the process-local digest cache to the same locked library on disk."""
        if self.verified is None:
            saved = read_directory(self.target.with_suffix(".verified"), self.key)
            self.verified = set(saved or ())
            self.resources.callback(self._save_verified)
        # Bind the proof to the actual file and the hash from this member, not
        # just a path or a previous permission decision.
        token = sha256(repr((str(path), identity, expected)).encode()).hexdigest()
        if token in self.verified or token in self.additions:
            return True
        if digest(path, identity) != expected:
            return False
        self.additions.add(token)
        return True

    def _save_verified(self):
        if self.additions:
            path = self.target.with_suffix(".verified")
            current = read_directory(path, self.key)
            write_directory(path, self.key, sorted(self.additions.union(current or ())))

    def _read(self, name):
        if self.archive is None:
            self.archive = self.resources.enter_context(ZipFile(self.target))
        return _unpack(self.key + name.encode(), self.archive.read(name))

    def open(self, metadata, read_member):
        try:
            document, members = _directory(self.target, self.key, _file_identity(self.target))
        except _CACHE_ERRORS:
            document = metadata()
            if "table_files" in document:
                return document, {}
            members, buckets = [], defaultdict(lambda: defaultdict(list))
            for number, asset in enumerate(document["asset_snapshots"]):
                try:
                    identity, raw = read_member(asset)
                except (OSError, ValueError, SnapshotTamperedError):
                    # Do not publish a partial directory. Only the original flat
                    # registration can tell if the unavailable member is needed.
                    return None, {}
                members.append((identity, _project(raw, number, buckets)))
            if _file_identity(self.path) != self.identity:
                raise SnapshotTamperedError(f"manifest changed during indexing: {self.path}") from None
            try:
                self.target.parent.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=self.target.parent) as tmp:
                    pending = Path(tmp) / self.target.name
                    with ZipFile(pending, "w", ZIP_DEFLATED, compresslevel=1) as archive:
                        archive.writestr("directory", _pack(self.key + b"directory", [document, members]))
                        for name, bucket in buckets.items():
                            archive.writestr(name, _pack(self.key + name.encode(), bucket))
                    pending.replace(self.target)
            except OSError:
                self.buckets = buckets
        entries = {}
        for number, (asset, member) in enumerate(zip(document["asset_snapshots"], members, strict=True)):
            identity, projected = member
            key = asset["root"], asset["snapshot_id"], asset["manifest_sha256"]
            entries[key] = (tuple(identity), projected, self, str(number))
        return document, entries

    def partitions(self, number, member, codes, tables, original):
        if not member["shards"]:
            return (entry for _, entry in member["common"])
        names = set()
        if _QUOTE_TABLES.intersection(tables):
            if codes:
                names.update(_bucket(c) for c in codes)
            else:
                names.update(name for name in member["shards"] if not name.startswith("member-"))
        if not _QUOTE_TABLES.issuperset(tables):
            names.add(f"member-{number}")
        entries = list(member["common"])
        for name in names.intersection(member["shards"]):
            if name not in self.buckets:
                try:
                    self.buckets[name] = self._read(name)
                except _CACHE_ERRORS:
                    return original()["table_files"]
            entries.extend(self.buckets[name].get(number, ()))
        return [entry for _, entry in sorted(entries, key=lambda pair: pair[0])]
