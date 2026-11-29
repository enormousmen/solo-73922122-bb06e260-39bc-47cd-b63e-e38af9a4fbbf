"""FastAPI surface for the edge tile index."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import JSONResponse

from .models import (
    BatchResponse,
    MergeInfo,
    MergeRequest,
    OverlayBlankRequest,
    OverlayPublishRequest,
    OverlayRevokeRequest,
    OverlayStateRequest,
    OverlayStateResponse,
    PublishRequest,
    SegmentInfo,
    TileResponse,
    UnpublishRequest,
)
from .store import (
    LAYER_BASE,
    LAYER_OVERLAY,
    ConflictError,
    Merge,
    NotFoundError,
    Segment,
    StorageError,
    TileStore,
    ValidationError,
)

MAX_ZOOM = 30


def _segment_info(s: Segment) -> SegmentInfo:
    return SegmentInfo(
        id=s.id,
        file=s.file,
        kind=s.kind,
        layer=s.layer,
        records=len(s.records),
        puts=s.puts,
        dels=s.dels,
        merged_from=s.merged_from,
        created_at=s.created_at,
    )


def _merge_info(m: Merge) -> MergeInfo:
    return MergeInfo(
        id=m.id,
        state=m.state,
        layer=m.layer,
        first_segment_id=m.first_segment_id,
        last_segment_id=m.last_segment_id,
        replaced_segment_ids=m.replaced_segment_ids,
        merged_segment_id=m.merged_segment_id,
        merged_file=m.merged_file,
        records=m.records,
        tombstones_kept=m.tombstones_kept,
        tombstones_dropped=m.tombstones_dropped,
        error=m.error,
        created_at=m.created_at,
        committed_at=m.committed_at,
    )


def create_app(data_dir: str | Path) -> FastAPI:
    store = TileStore(data_dir)
    app = FastAPI(
        title="Edge Tile Index",
        version="1.1.0",
        description=(
            "Append-only on-disk index of map tile summaries, keyed by z/x/y, "
            "with a separate temporary overlay layer (default off) for "
            "incident-time summaries, blanks and revokes. Each publish batch "
            "appends a segment; adjacent segments in either layer can be "
            "merged two-phase (prepare, optionally paused, then commit)."
        ),
    )
    app.state.store = store

    @app.exception_handler(NotFoundError)
    async def _not_found(_: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(ConflictError)
    async def _conflict(_: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(ValidationError)
    async def _invalid(_: Request, exc: ValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(StorageError)
    async def _storage_error(_: Request, exc: StorageError) -> JSONResponse:
        # Previous state remains active; nothing was switched.
        return JSONResponse(status_code=500, content={"detail": str(exc)})

    @app.get("/health")
    def health() -> dict:
        return {
            "status": "ok",
            "live_segments": len(store.list_segments(LAYER_BASE)),
            "overlay_enabled": store.overlay_enabled,
        }

    # ------------------------------------------------------------ base layer

    @app.post("/tiles/publish", status_code=201, response_model=BatchResponse)
    def publish(req: PublishRequest) -> BatchResponse:
        seg = store.publish(t.model_dump() for t in req.tiles)
        return _batch_response(seg)

    @app.post("/tiles/unpublish", status_code=201, response_model=BatchResponse)
    def unpublish(req: UnpublishRequest) -> BatchResponse:
        seg = store.unpublish(t.model_dump() for t in req.tiles)
        return _batch_response(seg)

    # --------------------------------------------------------- overlay layer

    @app.get("/overlay", response_model=OverlayStateResponse)
    def get_overlay_state() -> OverlayStateResponse:
        return OverlayStateResponse(
            enabled=store.overlay_enabled,
            has_overrides=bool(store.list_segments(LAYER_OVERLAY)),
        )

    @app.put("/overlay", response_model=OverlayStateResponse)
    def set_overlay_state(req: OverlayStateRequest) -> OverlayStateResponse:
        """Enable/disable the temporary layer.

        The switch is persisted before it takes effect.  If saving fails the
        previous state stays active (HTTP 500).  No tile segment is rewritten.
        """
        enabled = store.set_overlay_enabled(req.enabled)
        return OverlayStateResponse(
            enabled=enabled,
            has_overrides=bool(store.list_segments(LAYER_OVERLAY)),
        )

    @app.post(
        "/overlay/tiles/publish", status_code=201, response_model=BatchResponse
    )
    def overlay_publish(req: OverlayPublishRequest) -> BatchResponse:
        """Publish a temporary summary into the overlay layer."""
        seg = store.publish((t.model_dump() for t in req.tiles), layer=LAYER_OVERLAY)
        return _batch_response(seg)

    @app.post("/overlay/tiles/blank", status_code=201, response_model=BatchResponse)
    def overlay_blank(req: OverlayBlankRequest) -> BatchResponse:
        """Leave coordinates blank (404) while the overlay is enabled."""
        seg = store.blank(
            (t.model_dump() for t in req.tiles), reason=req.reason
        )
        return _batch_response(seg)

    @app.post("/overlay/tiles/revoke", status_code=201, response_model=BatchResponse)
    def overlay_revoke(req: OverlayRevokeRequest) -> BatchResponse:
        """Drop overlay overrides; base answers these coordinates again."""
        seg = store.revoke(
            (t.model_dump() for t in req.tiles), reason=req.reason
        )
        return _batch_response(seg)

    # -------------------------------------------------------------- queries

    @app.get("/tiles/{z}/{x}/{y}", response_model=TileResponse)
    def get_tile(
        z: int = PathParam(ge=0, le=MAX_ZOOM),
        x: int = PathParam(ge=0),
        y: int = PathParam(ge=0),
    ) -> TileResponse:
        if x >= (1 << z) or y >= (1 << z):
            raise HTTPException(
                status_code=422,
                detail=f"coordinate out of range for zoom {z}: x={x}, y={y}",
            )
        hit = store.lookup(z, x, y)
        if hit["state"] == "blanked":
            raise HTTPException(status_code=404, detail="tile is blanked in overlay")
        if hit["state"] == "unpublished":
            raise HTTPException(status_code=404, detail="tile is unpublished")
        if hit["state"] != "found":
            raise HTTPException(status_code=404, detail="tile not found")
        rec = hit["record"]
        return TileResponse(
            z=z,
            x=x,
            y=y,
            summary=rec["summary"],
            segment_id=hit["segment_id"],
            layer=hit["layer"],
            updated_at=rec["ts"],
        )

    @app.get("/segments", response_model=list[SegmentInfo])
    def list_segments(layer: str = LAYER_BASE) -> list[SegmentInfo]:
        """Live segments of one layer in priority order (oldest first)."""
        return [_segment_info(s) for s in store.list_segments(layer)]

    # --------------------------------------------------------------- merges

    @app.post("/merges", response_model=MergeInfo)
    def create_merge(req: MergeRequest) -> MergeInfo:
        """Merge adjacent segments [first..last] of one layer into one.

        With pause_before_swap=true the merge stops after writing the merged
        file (state PREPARED) and must be finished via /merges/{id}/commit.
        """
        merge = store.merge(
            req.first_segment_id,
            req.last_segment_id,
            req.pause_before_swap,
            layer=req.layer,
        )
        return _merge_info(merge)

    @app.get("/merges", response_model=list[MergeInfo])
    def list_merges() -> list[MergeInfo]:
        return [_merge_info(m) for m in store.list_merges()]

    @app.get("/merges/{merge_id}", response_model=MergeInfo)
    def get_merge(merge_id: str) -> MergeInfo:
        return _merge_info(store.get_merge(merge_id))

    @app.post("/merges/{merge_id}/commit", response_model=MergeInfo)
    def commit_merge(merge_id: str) -> MergeInfo:
        return _merge_info(store.commit_merge(merge_id))

    return app


def _batch_response(seg: Segment) -> BatchResponse:
    return BatchResponse(
        segment_id=seg.id,
        segment_file=seg.file,
        layer=seg.layer,
        puts=seg.puts,
        dels=seg.dels,
    )


app = create_app(os.environ.get("TILE_INDEX_DATA_DIR", "./data"))
