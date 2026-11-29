"""Append-only on-disk segment index for edge map tile summaries.

Layout under the data directory::

    manifest.json                 # authoritative, atomically replaced (v2)
    overlay-state.json            # persisted temporary-layer on/off switch
    segments/seg-000001.jsonl     # base layer, one file per appended batch
    segments/ovl-000001.jsonl     # temporary overlay layer

Every publish / unpublish / overlay batch appends exactly one new segment file
and then atomically rewrites the manifest (tmp file + os.replace + fsync).
Queries resolve a coordinate by scanning live segments from newest to oldest,
so the last operation wins.

Two independent segment chains are kept:

* ``base`` -- the normal map tiles.  Manifests written by older versions
  (version 1) are loaded entirely into this layer, and their ``seg-*`` files
  keep their names.
* ``overlay`` -- a temporary layer for incident-time replacements.  It can
  hold normal summaries, ``blank`` markers (unpublished in that layer, so the
  tile query returns 404), and ``revoke`` markers (fall through to the base
  layer again).  The overlay is ignored completely while its switch is off.

The overlay switch is persisted to ``overlay-state.json`` before the in-memory
state changes.  If that save fails the previous state stays active, both for
serving and after a restart.  Toggling never rewrites any tile segment.

Merges are two-phase and layer-scoped:

* ``prepare_merge`` compacts a contiguous range of live segments from one layer
  into a new merged file written next to the live ones.  Queries keep using the
  original segments; if the write fails the merge is marked FAILED and nothing
  changes.
* ``commit_merge`` re-validates that the live layout still matches what was
  prepared, atomically swaps the manifest, and reclaims the replaced files.

Segments appended while a merge is paused land behind the merged segment in
the manifest and therefore keep priority after the swap.

Tombstone rules inside a merged range:

* Base layer: if the last record for a coordinate is an unpublish, the
  tombstone is kept only when an earlier (older, unmerged) live base segment
  still contains that coordinate -- otherwise it would shadow nothing and is
  dropped.
* Overlay layer: a blank is always kept, even when the base layer does not have
  the coordinate at all, because dropping it would expose a base tile (or a
  base tile published later).  A revoke is kept only when an earlier overlay
  segment still holds the coordinate; otherwise it is dropped because falling
  through to base is already its meaning.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Iterable

log = logging.getLogger("tile-index")

OP_PUT = "put"
OP_DEL = "del"
OP_REVOKE = "revoke"

KIND_BATCH = "batch"
KIND_MERGED = "merged"

LAYER_BASE = "base"
LAYER_OVERLAY = "overlay"
LAYERS = (LAYER_BASE, LAYER_OVERLAY)
_SEGMENT_PREFIX = {LAYER_BASE: "seg", LAYER_OVERLAY: "ovl"}

MERGE_PREPARED = "PREPARED"
MERGE_COMMITTED = "COMMITTED"
MERGE_FAILED = "FAILED"

MANIFEST_VERSION = 2

Coord = tuple[int, int, int]


class StoreError(Exception):
    """Base class for store errors."""


class NotFoundError(StoreError):
    """Requested segment or merge does not exist."""


class ConflictError(StoreError):
    """Optimistic-concurrency conflict (e.g. segment layout changed)."""


class ValidationError(StoreError):
    """Invalid request parameters."""


class StorageError(StoreError):
    """A durability-critical write failed; the previous state stays active."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass
class Segment:
    id: int
    file: str  # file name relative to the segments directory
    kind: str  # KIND_BATCH | KIND_MERGED
    created_at: str
    records: dict[Coord, dict[str, Any]]
    merged_from: list[int] | None = None
    layer: str = LAYER_BASE

    @property
    def puts(self) -> int:
        return sum(
            1 for r in self.records.values() if r["op"] in (OP_PUT, OP_REVOKE)
        )

    @property
    def dels(self) -> int:
        return sum(1 for r in self.records.values() if r["op"] == OP_DEL)


@dataclass
class Merge:
    id: str
    first_segment_id: int
    last_segment_id: int
    replaced_segment_ids: list[int]
    state: str
    created_at: str
    merged_segment_id: int | None = None
    merged_file: str | None = None
    records: int = 0
    tombstones_kept: int = 0
    tombstones_dropped: int = 0
    error: str | None = None
    committed_at: str | None = None
    layer: str = LAYER_BASE


class TileStore:
    """Single-writer store.  All public methods are guarded by one lock."""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.segments_dir = self.data_dir / "segments"
        self.manifest_path = self.data_dir / "manifest.json"
        self.overlay_state_path = self.data_dir / "overlay-state.json"
        self._lock = RLock()
        # Per-layer priority order: oldest .. newest.
        self._segments: dict[str, list[Segment]] = {layer: [] for layer in LAYERS}
        self._next_segment_id: dict[str, int] = {layer: 1 for layer in LAYERS}
        self._merges: dict[str, Merge] = {}
        self._overlay_enabled = False
        self.segments_dir.mkdir(parents=True, exist_ok=True)
        self._load()

    # ------------------------------------------------------------------
    # validation helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _check_layer(layer: str) -> str:
        if layer not in LAYERS:
            raise ValidationError(
                f"unknown layer {layer!r}; expected one of {', '.join(LAYERS)}"
            )
        return layer

    # ------------------------------------------------------------------
    # queries
    # ------------------------------------------------------------------

    def lookup(self, z: int, x: int, y: int) -> dict[str, Any]:
        """Resolve one coordinate against the active layer stack."""
        key = (z, x, y)
        with self._lock:
            if self._overlay_enabled:
                hit = self._find_record(LAYER_OVERLAY, key)
                if hit is not None:
                    seg, rec = hit
                    if rec["op"] == OP_PUT:
                        return {
                            "state": "found",
                            "record": rec,
                            "segment_id": seg.id,
                            "layer": LAYER_OVERLAY,
                        }
                    if rec["op"] == OP_DEL:
                        return {
                            "state": "blanked",
                            "record": rec,
                            "segment_id": seg.id,
                            "layer": LAYER_OVERLAY,
                        }
                    # A revoke (or any unknown marker) falls through to base.

            hit = self._find_record(LAYER_BASE, key)
            if hit is not None:
                seg, rec = hit
                state = "unpublished" if rec["op"] == OP_DEL else "found"
                return {
                    "state": state,
                    "record": rec,
                    "segment_id": seg.id,
                    "layer": LAYER_BASE,
                }
        return {
            "state": "missing",
            "record": None,
            "segment_id": None,
            "layer": None,
        }

    def _find_record(
        self, layer: str, key: Coord
    ) -> tuple[Segment, dict[str, Any]] | None:
        for seg in reversed(self._segments[layer]):
            rec = seg.records.get(key)
            if rec is not None:
                return seg, rec
        return None

    def list_segments(self, layer: str = LAYER_BASE) -> list[Segment]:
        layer = self._check_layer(layer)
        with self._lock:
            return list(self._segments[layer])

    def list_merges(self) -> list[Merge]:
        with self._lock:
            return sorted(self._merges.values(), key=lambda m: m.created_at)

    def get_merge(self, merge_id: str) -> Merge:
        with self._lock:
            merge = self._merges.get(merge_id)
            if merge is None:
                raise NotFoundError(f"merge {merge_id!r} not found")
            return merge

    # ------------------------------------------------------------------
    # overlay switch
    # ------------------------------------------------------------------

    @property
    def overlay_enabled(self) -> bool:
        with self._lock:
            return self._overlay_enabled

    def set_overlay_enabled(self, enabled: bool) -> bool:
        """Persist and apply the overlay switch.

        The state file is replaced atomically *before* the in-memory flag is
        changed.  If persistence fails, StorageError is raised and serving
        continues with the previous state.
        """
        enabled = bool(enabled)
        with self._lock:
            if enabled == self._overlay_enabled:
                return self._overlay_enabled
            payload = {"enabled": enabled, "updated_at": _utcnow()}
            try:
                self._write_overlay_state(payload)
            except OSError as exc:
                raise StorageError(
                    f"could not persist overlay switch; keeping "
                    f"{'enabled' if self._overlay_enabled else 'disabled'}: {exc}"
                ) from exc
            self._overlay_enabled = enabled
            log.info("overlay layer %s", "enabled" if enabled else "disabled")
            return self._overlay_enabled

    def _write_overlay_state(self, payload: dict[str, Any]) -> None:
        tmp = self.data_dir / ".overlay-state.json.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.overlay_state_path)
            self._fsync_dir(self.data_dir)
        except BaseException:
            self._unlink_quietly(tmp)
            raise

    # ------------------------------------------------------------------
    # batch appends
    # ------------------------------------------------------------------

    def publish(
        self, tiles: Iterable[dict[str, Any]], layer: str = LAYER_BASE
    ) -> Segment:
        layer = self._check_layer(layer)
        return self._append_records(OP_PUT, tiles, layer, with_summary=True)

    def unpublish(
        self, coords: Iterable[dict[str, Any]], layer: str = LAYER_BASE
    ) -> Segment:
        layer = self._check_layer(layer)
        return self._append_records(OP_DEL, coords, layer)

    def blank(
        self,
        coords: Iterable[dict[str, Any]],
        layer: str = LAYER_OVERLAY,
        reason: str | None = None,
    ) -> Segment:
        """Overlay blank: when enabled, queries for these coords return 404."""
        layer = self._check_layer(layer)
        return self._append_records(OP_DEL, coords, layer, reason=reason)

    def revoke(
        self,
        coords: Iterable[dict[str, Any]],
        layer: str = LAYER_OVERLAY,
        reason: str | None = None,
    ) -> Segment:
        """Overlay revoke: drop the override and fall through to base."""
        layer = self._check_layer(layer)
        return self._append_records(OP_REVOKE, coords, layer, reason=reason)

    def _append_records(
        self,
        op: str,
        items: Iterable[dict[str, Any]],
        layer: str,
        *,
        with_summary: bool = False,
        reason: str | None = None,
    ) -> Segment:
        ts = _utcnow()
        records: dict[Coord, dict[str, Any]] = {}
        for item in items:
            rec: dict[str, Any] = {
                "z": item["z"],
                "x": item["x"],
                "y": item["y"],
                "op": op,
                "ts": ts,
            }
            if with_summary:
                rec["summary"] = item.get("summary", {})
            if reason is not None:
                rec["reason"] = reason
            records[(rec["z"], rec["x"], rec["y"])] = rec
        return self._append_segment(records, KIND_BATCH, None, ts, layer)

    def _append_segment(
        self,
        records: dict[Coord, dict[str, Any]],
        kind: str,
        merged_from: list[int] | None,
        created_at: str,
        layer: str = LAYER_BASE,
    ) -> Segment:
        with self._lock:
            layer = self._check_layer(layer)
            sid = self._next_segment_id[layer]
            fname = self._write_segment_file(
                segment_id=sid,
                kind=kind,
                records=records,
                merged_from=merged_from,
                created_at=created_at,
                layer=layer,
            )
            seg = Segment(
                id=sid,
                file=fname,
                kind=kind,
                created_at=created_at,
                records=records,
                merged_from=merged_from,
                layer=layer,
            )
            self._segments[layer].append(seg)
            self._next_segment_id[layer] = sid + 1
            try:
                self._write_manifest()
            except OSError:
                # Roll back so memory, manifest and disk stay consistent.
                self._segments[layer].pop()
                self._next_segment_id[layer] = sid
                self._unlink_quietly(self.segments_dir / fname)
                raise
            return seg

    # ------------------------------------------------------------------
    # merges
    # ------------------------------------------------------------------

    def prepare_merge(
        self,
        first_segment_id: int,
        last_segment_id: int,
        layer: str = LAYER_BASE,
    ) -> Merge:
        """Write the merged file but do not swap it in yet.

        The merge stays PREPARED (paused) until ``commit_merge``.  If writing
        the merged file fails, the merge is FAILED and queries keep using the
        original segments.
        """
        layer = self._check_layer(layer)
        with self._lock:
            segments = self._segments[layer]
            first_idx, last_idx = self._find_range(
                first_segment_id, last_segment_id, layer
            )
            selected = segments[first_idx : last_idx + 1]
            if len(selected) < 2:
                raise ValidationError("need at least two adjacent segments to merge")

            # Last record per coordinate wins inside the merged range.
            merged: dict[Coord, dict[str, Any]] = {}
            for seg in selected:
                merged.update(seg.records)

            earlier = segments[:first_idx]

            def earlier_has(coord: Coord) -> bool:
                return any(coord in s.records for s in earlier)

            final: dict[Coord, dict[str, Any]] = {}
            kept = dropped = 0
            for coord, rec in merged.items():
                if rec["op"] == OP_DEL:
                    if layer == LAYER_BASE and not earlier_has(coord):
                        dropped += 1
                        continue
                    # Overlay blanks are always kept, even if base has no tile:
                    # otherwise a base tile published later would leak through.
                    kept += 1
                elif rec["op"] == OP_REVOKE:
                    if not earlier_has(coord):
                        continue
                final[coord] = rec

            merge = Merge(
                id=uuid.uuid4().hex[:12],
                first_segment_id=first_segment_id,
                last_segment_id=last_segment_id,
                replaced_segment_ids=[s.id for s in selected],
                state=MERGE_PREPARED,
                created_at=_utcnow(),
                records=len(final),
                tombstones_kept=kept,
                tombstones_dropped=dropped,
                layer=layer,
            )
            self._merges[merge.id] = merge

            sid = self._next_segment_id[layer]
            try:
                fname = self._write_segment_file(
                    segment_id=sid,
                    kind=KIND_MERGED,
                    records=final,
                    merged_from=merge.replaced_segment_ids,
                    created_at=merge.created_at,
                    layer=layer,
                )
            except OSError as exc:
                merge.state = MERGE_FAILED
                merge.error = f"merged file write failed: {exc}"
                log.warning("merge %s: %s", merge.id, merge.error)
                return merge

            merge.merged_segment_id = sid
            merge.merged_file = fname
            self._next_segment_id[layer] = sid + 1
            log.info(
                "merge %s prepared on %s: segments %s -> %s "
                "(%d records, %d tombstones kept, %d dropped)",
                merge.id,
                layer,
                merge.replaced_segment_ids,
                fname,
                len(final),
                kept,
                dropped,
            )
            return merge

    def commit_merge(self, merge_id: str) -> Merge:
        """Swap a PREPARED merge into the live set and reclaim old files."""
        with self._lock:
            merge = self.get_merge(merge_id)
            if merge.state == MERGE_COMMITTED:
                return merge  # idempotent
            if merge.state != MERGE_PREPARED:
                raise ConflictError(
                    f"merge {merge_id} is {merge.state}, cannot commit"
                )

            layer = merge.layer
            segments = self._segments[layer]

            # Re-validate the live layout: batches appended while paused sit
            # after the prepared range, so the range itself must be unchanged.
            pos = {s.id: i for i, s in enumerate(segments)}
            first_idx = pos.get(merge.first_segment_id)
            expected = merge.replaced_segment_ids
            actual = (
                [s.id for s in segments[first_idx : first_idx + len(expected)]]
                if first_idx is not None
                else None
            )
            if actual != expected:
                merge.state = MERGE_FAILED
                merge.error = "segment layout changed since prepare; aborting commit"
                raise ConflictError(merge.error)

            # Read the merged records back from disk so the live set reflects
            # exactly what is persisted.
            header, records = self._read_segment_file(merge.merged_file)
            merged_seg = Segment(
                id=merge.merged_segment_id,
                file=merge.merged_file,
                kind=KIND_MERGED,
                created_at=header.get("created_at", merge.created_at),
                records=records,
                merged_from=list(expected),
                layer=layer,
            )

            replaced = segments[first_idx : first_idx + len(expected)]
            old_segments = segments
            self._segments[layer] = (
                segments[:first_idx]
                + [merged_seg]
                + segments[first_idx + len(expected) :]
            )
            try:
                self._write_manifest()
            except OSError as exc:
                self._segments[layer] = old_segments
                merge.state = MERGE_FAILED
                merge.error = f"manifest swap failed: {exc}"
                log.warning("merge %s: %s", merge.id, merge.error)
                return merge

            # Swap done -> reclaim the replaced segment files (best effort).
            for seg in replaced:
                self._unlink_quietly(self.segments_dir / seg.file)
            merge.state = MERGE_COMMITTED
            merge.committed_at = _utcnow()
            log.info(
                "merge %s committed on %s: reclaimed %d segment file(s)",
                merge.id,
                layer,
                len(replaced),
            )
            return merge

    def merge(
        self,
        first_segment_id: int,
        last_segment_id: int,
        pause_before_swap: bool,
        layer: str = LAYER_BASE,
    ) -> Merge:
        merge = self.prepare_merge(first_segment_id, last_segment_id, layer)
        if not pause_before_swap and merge.state == MERGE_PREPARED:
            merge = self.commit_merge(merge.id)
        return merge

    def _find_range(
        self, first_id: int, last_id: int, layer: str
    ) -> tuple[int, int]:
        pos = {s.id: i for i, s in enumerate(self._segments[layer])}
        if first_id not in pos:
            raise NotFoundError(f"segment {first_id} not found in {layer} layer")
        if last_id not in pos:
            raise NotFoundError(f"segment {last_id} not found in {layer} layer")
        i, j = pos[first_id], pos[last_id]
        if i > j:
            raise ValidationError(
                "first_segment_id must refer to an older segment than last_segment_id"
            )
        return i, j

    # ------------------------------------------------------------------
    # persistence
    # ------------------------------------------------------------------

    def _load(self) -> None:
        with self._lock:
            if self.manifest_path.exists():
                payload = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                version = payload.get("version", 1)
                if version == 1:
                    # Legacy volumes: every existing segment belongs to base.
                    self._load_layer(
                        LAYER_BASE,
                        payload.get("segments", []),
                        payload.get("next_segment_id", 1),
                    )
                elif version == MANIFEST_VERSION:
                    layers = payload.get("layers", {})
                    for layer in LAYERS:
                        meta = layers.get(layer) or {}
                        self._load_layer(
                            layer,
                            meta.get("segments", []),
                            meta.get("next_segment_id", 1),
                        )
                else:
                    raise ValueError(f"unsupported manifest version {version!r}")
            else:
                self._adopt_segment_files()
            self._load_overlay_state()
            self._gc_unreferenced_files()

    def _load_layer(
        self, layer: str, metas: list[dict[str, Any]], next_segment_id: int
    ) -> None:
        for meta in metas:
            _, records = self._read_segment_file(meta["file"])
            self._segments[layer].append(
                Segment(
                    id=meta["id"],
                    file=meta["file"],
                    kind=meta["kind"],
                    created_at=meta["created_at"],
                    records=records,
                    merged_from=meta.get("merged_from"),
                    layer=layer,
                )
            )
        base_next = max([next_segment_id] + [s.id + 1 for s in self._segments[layer]])
        self._next_segment_id[layer] = base_next

    def _load_overlay_state(self) -> None:
        if not self.overlay_state_path.exists():
            self._overlay_enabled = False
            return
        try:
            payload = json.loads(
                self.overlay_state_path.read_text(encoding="utf-8")
            )
            enabled = payload["enabled"]
            if not isinstance(enabled, bool):
                raise ValueError("'enabled' must be a boolean")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # No usable saved state: keep the safe default (disabled) and let
            # the next successful toggle rewrite the file.
            log.warning("could not read overlay state %s: %s", self.overlay_state_path, exc)
            self._overlay_enabled = False
            return
        self._overlay_enabled = enabled

    def _adopt_segment_files(self) -> None:
        """No manifest (fresh dir or lost manifest): rebuild from seg files."""
        found: dict[str, list[Segment]] = {layer: [] for layer in LAYERS}
        for path in sorted(self.segments_dir.glob("*.jsonl")):
            if path.name.startswith("seg-"):
                default_layer = LAYER_BASE
            elif path.name.startswith("ovl-"):
                default_layer = LAYER_OVERLAY
            else:
                continue
            header, records = self._read_segment_file(path.name)
            layer = header.get("layer", default_layer)
            if layer not in LAYERS:
                log.warning("ignoring %s with unknown layer %r", path.name, layer)
                continue
            found[layer].append(
                Segment(
                    id=int(header["segment_id"]),
                    file=path.name,
                    kind=header.get("kind", KIND_BATCH),
                    created_at=header.get("created_at", _utcnow()),
                    records=records,
                    merged_from=header.get("merged_from"),
                    layer=layer,
                )
            )
        adopted = False
        for layer in LAYERS:
            if not found[layer]:
                continue
            found[layer].sort(key=lambda s: s.id)
            self._segments[layer] = found[layer]
            self._next_segment_id[layer] = max(s.id for s in found[layer]) + 1
            adopted = True
        if adopted:
            self._write_manifest()
            log.warning(
                "manifest missing; adopted %d base and %d overlay segment file(s)",
                len(found[LAYER_BASE]),
                len(found[LAYER_OVERLAY]),
            )

    def _gc_unreferenced_files(self) -> None:
        referenced = {s.file for layer in LAYERS for s in self._segments[layer]}
        for path in self.segments_dir.iterdir():
            if path.name not in referenced and (
                path.suffix in {".jsonl", ".tmp"} or path.name.startswith(".")
            ):
                log.info("removing unreferenced file %s", path.name)
                self._unlink_quietly(path)

    def _write_segment_file(
        self,
        *,
        segment_id: int,
        kind: str,
        records: dict[Coord, dict[str, Any]],
        merged_from: list[int] | None,
        created_at: str,
        layer: str = LAYER_BASE,
    ) -> str:
        prefix = _SEGMENT_PREFIX[layer]
        name = f"{prefix}-{segment_id:06d}.jsonl"
        tmp = self.segments_dir / f".{name}.{uuid.uuid4().hex[:8]}.tmp"
        header = {
            "type": "header",
            "segment_id": segment_id,
            "kind": kind,
            "created_at": created_at,
            "merged_from": merged_from,
            "layer": layer,
        }
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(header, separators=(",", ":")) + "\n")
                for coord in sorted(records):
                    fh.write(
                        json.dumps(records[coord], separators=(",", ":")) + "\n"
                    )
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.segments_dir / name)
            self._fsync_dir(self.segments_dir)
        except BaseException:
            self._unlink_quietly(tmp)
            raise
        return name

    def _read_segment_file(
        self, name: str
    ) -> tuple[dict[str, Any], dict[Coord, dict[str, Any]]]:
        header: dict[str, Any] = {}
        records: dict[Coord, dict[str, Any]] = {}
        with open(self.segments_dir / name, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if obj.get("type") == "header":
                    header = obj
                else:
                    records[(obj["z"], obj["x"], obj["y"])] = obj
        return header, records

    def _write_manifest(self) -> None:
        payload = {
            "version": MANIFEST_VERSION,
            "layers": {
                layer: {
                    "next_segment_id": self._next_segment_id[layer],
                    "segments": [
                        {
                            "id": s.id,
                            "file": s.file,
                            "kind": s.kind,
                            "created_at": s.created_at,
                            "merged_from": s.merged_from,
                            "records": len(s.records),
                            "puts": s.puts,
                            "dels": s.dels,
                        }
                        for s in self._segments[layer]
                    ],
                }
                for layer in LAYERS
            },
        }
        tmp = self.data_dir / ".manifest.json.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.manifest_path)
        self._fsync_dir(self.data_dir)

    @staticmethod
    def _fsync_dir(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @staticmethod
    def _unlink_quietly(path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("could not remove %s: %s", path, exc)
