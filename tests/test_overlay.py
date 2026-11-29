"""Tests for the temporary overlay layer (default off) and layer-scoped merges."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(tmp_path / "data")
    with TestClient(app) as c:
        yield c


def _publish(client, tiles, path="/tiles/publish"):
    r = client.post(path, json={"tiles": tiles})
    assert r.status_code == 201, r.text
    return r.json()


def _blank(client, tiles):
    return _publish(client, tiles, "/overlay/tiles/blank")


def _revoke(client, tiles):
    return _publish(client, tiles, "/overlay/tiles/revoke")


def _overlay_publish(client, tiles):
    return _publish(client, tiles, "/overlay/tiles/publish")


def _get(client, z, x, y):
    return client.get(f"/tiles/{z}/{x}/{y}")


def _set_overlay(client, enabled):
    r = client.put("/overlay", json={"enabled": enabled})
    assert r.status_code == 200, r.text
    return r.json()


def _segment_ids(client, layer="base"):
    r = client.get("/segments", params={"layer": layer})
    assert r.status_code == 200, r.text
    return [s["id"] for s in r.json()]


# ---------------------------------------------------------------- switch


def test_overlay_defaults_disabled_and_is_ignored(client):
    _publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "base"}}])
    _overlay_publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "tmp"}}])
    _blank(client, [{"z": 3, "x": 2, "y": 2}])

    assert client.get("/overlay").json() == {"enabled": False, "has_overrides": True}
    r = _get(client, 3, 1, 1)
    assert r.status_code == 200
    assert r.json()["summary"] == {"v": "base"}
    assert r.json()["layer"] == "base"
    assert _get(client, 3, 2, 2).status_code == 404


def test_enable_overlay_serves_temporary_summary_and_blanks(client):
    _publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "base"}},
                      {"z": 3, "x": 2, "y": 2, "summary": {"v": "base"}},
                      {"z": 3, "x": 3, "y": 3, "summary": {"v": "base"}}])
    _overlay_publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "tmp"}}])
    _blank(client, [{"z": 3, "x": 2, "y": 2}])
    _set_overlay(client, True)

    r = _get(client, 3, 1, 1)
    assert r.json()["summary"] == {"v": "tmp"}
    assert r.json()["layer"] == "overlay"
    r = _get(client, 3, 2, 2)
    assert r.status_code == 404
    assert r.json()["detail"] == "tile is blanked in overlay"
    # Uncovered coordinate still reads base.
    r = _get(client, 3, 3, 3)
    assert r.status_code == 200 and r.json()["layer"] == "base"

    # Disable: everything falls back to the base layer.
    _set_overlay(client, False)
    assert _get(client, 3, 1, 1).json()["summary"] == {"v": "base"}
    assert _get(client, 3, 2, 2).json()["summary"] == {"v": "base"}


def test_revoke_falls_through_to_base(client):
    _publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "base"}},
                      {"z": 3, "x": 2, "y": 2, "summary": {"v": "base"}}])
    _overlay_publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "tmp"}}])
    _blank(client, [{"z": 3, "x": 2, "y": 2}])
    _set_overlay(client, True)
    assert _get(client, 3, 1, 1).json()["summary"] == {"v": "tmp"}

    _revoke(client, [{"z": 3, "x": 1, "y": 1}, {"z": 3, "x": 2, "y": 2}])
    r1 = _get(client, 3, 1, 1)
    assert r1.status_code == 200 and r1.json()["summary"] == {"v": "base"}
    r2 = _get(client, 3, 2, 2)
    assert r2.status_code == 200 and r2.json()["layer"] == "base"


def test_latest_overlay_operation_wins(client):
    _set_overlay(client, True)
    _blank(client, [{"z": 3, "x": 1, "y": 1}])
    assert _get(client, 3, 1, 1).status_code == 404
    _overlay_publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": 1}}])
    assert _get(client, 3, 1, 1).json()["summary"] == {"v": 1}
    _blank(client, [{"z": 3, "x": 1, "y": 1}])
    assert _get(client, 3, 1, 1).status_code == 404


def test_overlay_layers_have_independent_segment_ids(client):
    _publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "b"}}])   # base 1
    _overlay_publish(client, [{"z": 3, "x": 2, "y": 2, "summary": {"v": "o"}}])
    assert _segment_ids(client, "base") == [1]
    assert _segment_ids(client, "overlay") == [1]
    assert client.get("/segments", params={"layer": "nope"}).status_code == 422


# ---------------------------------------------------------------- merges


def test_overlay_merge_keeps_blank_even_without_base_tile(client):
    _set_overlay(client, True)
    # Segment 1 has a put and a blank for a coordinate that does NOT exist in
    # base.  The blank must survive the merge.
    _overlay_publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "tmp"}}])
    _blank(client, [{"z": 3, "x": 1, "y": 1}])
    r = client.post("/merges", json={"first_segment_id": 1, "last_segment_id": 2,
                                     "layer": "overlay"})
    body = r.json()
    assert body["state"] == "COMMITTED", body
    assert body["layer"] == "overlay"
    assert body["tombstones_kept"] == 1
    assert body["records"] == 1
    assert _segment_ids(client, "overlay") == [3]
    assert _get(client, 3, 1, 1).status_code == 404

    # Base publishes the coordinate later: the merged overlay blank still wins.
    _publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "base"}}])
    r = _get(client, 3, 1, 1)
    assert r.status_code == 404
    assert r.json()["detail"] == "tile is blanked in overlay"

    # Disabling the overlay exposes the late base tile.
    _set_overlay(client, False)
    assert _get(client, 3, 1, 1).json()["summary"] == {"v": "base"}


def test_overlay_merge_drops_orphan_revoke(client):
    _set_overlay(client, True)
    _revoke(client, [{"z": 3, "x": 1, "y": 1}])
    _overlay_publish(client, [{"z": 3, "x": 2, "y": 2, "summary": {"v": "tmp"}}])
    r = client.post("/merges", json={"first_segment_id": 1, "last_segment_id": 2,
                                     "layer": "overlay"})
    body = r.json()
    assert body["state"] == "COMMITTED"
    assert body["records"] == 1  # revoke dropped: no earlier overlay record
    assert _segment_ids(client, "overlay") == [3]
    assert _get(client, 3, 1, 1).status_code == 404  # nothing anywhere
    assert _get(client, 3, 2, 2).json()["layer"] == "overlay"


def test_merge_is_layer_scoped(client):
    _publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "b"}}])       # base 1
    _overlay_publish(client, [{"z": 3, "x": 2, "y": 2, "summary": {"v": "o"}}])  # ovl 1
    # Overlay has only one segment: nothing to merge.
    r = client.post("/merges", json={"first_segment_id": 1, "last_segment_id": 1,
                                     "layer": "overlay"})
    assert r.status_code == 422
    # Asking for an overlay segment in the base layer is a 404.
    r = client.post("/merges", json={"first_segment_id": 1, "last_segment_id": 2})
    assert r.status_code == 404
    assert _segment_ids(client, "base") == [1]
    assert _segment_ids(client, "overlay") == [1]


def test_overlay_paused_merge_new_segments_keep_priority(client):
    _set_overlay(client, True)
    _overlay_publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": 1}},
                              {"z": 3, "x": 2, "y": 2, "summary": {"v": 1}}])  # ovl 1
    _overlay_publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": 2}}])  # ovl 2
    merge = client.post("/merges", json={"first_segment_id": 1, "last_segment_id": 2,
                                         "layer": "overlay",
                                         "pause_before_swap": True}).json()
    assert merge["state"] == "PREPARED"
    _overlay_publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": 3}}])  # ovl 4
    assert client.post(f"/merges/{merge['id']}/commit").json()["state"] == "COMMITTED"
    assert _get(client, 3, 1, 1).json()["summary"] == {"v": 3}
    assert _segment_ids(client, "overlay") == [merge["merged_segment_id"], 4]


# ---------------------------------------------------------------- persistence


def test_overlay_switch_persists_across_restart(tmp_path):
    data_dir = tmp_path / "data"
    with TestClient(create_app(data_dir)) as c:
        _publish(c, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "base"}}])
        _overlay_publish(c, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "tmp"}}])
        _set_overlay(c, True)

    with TestClient(create_app(data_dir)) as c:
        assert c.get("/overlay").json()["enabled"] is True
        assert _get(c, 3, 1, 1).json()["summary"] == {"v": "tmp"}
        # Turning it off is also persisted.
        _set_overlay(c, False)

    with TestClient(create_app(data_dir)) as c:
        assert c.get("/overlay").json()["enabled"] is False
        assert _get(c, 3, 1, 1).json()["summary"] == {"v": "base"}


def test_overlay_merge_survives_restart(tmp_path):
    data_dir = tmp_path / "data"
    with TestClient(create_app(data_dir)) as c:
        _set_overlay(c, True)
        _overlay_publish(c, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "tmp"}}])
        _blank(c, [{"z": 3, "x": 1, "y": 1}])
        r = c.post("/merges", json={"first_segment_id": 1, "last_segment_id": 2,
                                    "layer": "overlay"})
        assert r.json()["state"] == "COMMITTED"
    with TestClient(create_app(data_dir)) as c:
        assert _get(c, 3, 1, 1).status_code == 404
        assert _segment_ids(c, "overlay") == [3]


def test_toggle_does_not_rewrite_segments(client, tmp_path):
    _publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "base"}}])
    _overlay_publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "tmp"}}])
    store = client.app.state.store
    before = {p.name: p.read_bytes() for p in store.segments_dir.iterdir()}
    _set_overlay(client, True)
    _set_overlay(client, False)
    _set_overlay(client, True)
    after = {p.name: p.read_bytes() for p in store.segments_dir.iterdir()}
    assert before == after
    # Only the switch state file was written.
    assert (tmp_path / "data" / "overlay-state.json").exists()


def test_toggle_save_failure_keeps_previous_state(client, monkeypatch, tmp_path):
    store = client.app.state.store
    data_dir = tmp_path / "data"
    assert store.overlay_enabled is False

    # First, enable successfully so the persisted state is "on".
    _set_overlay(client, True)
    state_bytes = (data_dir / "overlay-state.json").read_bytes()

    def boom(payload):
        raise OSError("disk full (injected)")

    monkeypatch.setattr(store, "_write_overlay_state", boom)
    r = client.put("/overlay", json={"enabled": False})
    assert r.status_code == 500
    assert "disk full" in r.json()["detail"]
    # Still enabled, both in memory and in the saved state file.
    assert store.overlay_enabled is True
    assert client.get("/overlay").json()["enabled"] is True
    assert (data_dir / "overlay-state.json").read_bytes() == state_bytes

    # Restart: the last successfully saved state (on) is used.
    with TestClient(create_app(data_dir)) as c2:
        assert c2.get("/overlay").json()["enabled"] is True


def test_toggle_save_failure_from_disabled_keeps_serving_base(client, monkeypatch, tmp_path):
    store = client.app.state.store
    _publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "base"}}])
    _overlay_publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "tmp"}}])

    monkeypatch.setattr(
        store, "_write_overlay_state",
        lambda payload: (_ for _ in ()).throw(OSError("read-only fs (injected)")),
    )
    r = client.put("/overlay", json={"enabled": True})
    assert r.status_code == 500
    assert store.overlay_enabled is False
    assert _get(client, 3, 1, 1).json()["summary"] == {"v": "base"}
    with TestClient(create_app(tmp_path / "data")) as c2:
        assert c2.get("/overlay").json()["enabled"] is False


# ---------------------------------------------------------------- legacy


def test_legacy_v1_manifest_segments_become_base(tmp_path):
    data_dir = tmp_path / "data"
    segments_dir = data_dir / "segments"
    segments_dir.mkdir(parents=True)
    (segments_dir / "seg-000001.jsonl").write_text(
        '{"type":"header","segment_id":1,"kind":"batch","created_at":"t0"}\n'
        '{"z":3,"x":1,"y":1,"op":"put","summary":{"v":"legacy"},"ts":"t0"}\n',
        encoding="utf-8",
    )
    (data_dir / "manifest.json").write_text(json.dumps({
        "version": 1,
        "next_segment_id": 2,
        "segments": [{
            "id": 1, "file": "seg-000001.jsonl", "kind": "batch",
            "created_at": "t0", "merged_from": None,
            "records": 1, "puts": 1, "dels": 0,
        }],
    }), encoding="utf-8")

    with TestClient(create_app(data_dir)) as c:
        assert _get(c, 3, 1, 1).json()["summary"] == {"v": "legacy"}
        assert _segment_ids(c, "base") == [1]
        # Base can keep growing normally; the manifest is rewritten as v2.
        _publish(c, [{"z": 3, "x": 2, "y": 2, "summary": {"v": "new"}}])
        assert _segment_ids(c, "base") == [1, 2]
        assert _segment_ids(c, "overlay") == []
        _overlay_publish(c, [{"z": 3, "x": 1, "y": 1, "summary": {"v": "ovl"}}])
        assert _segment_ids(c, "overlay") == [1]

    manifest = json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == 2
    assert [s["id"] for s in manifest["layers"]["base"]["segments"]] == [1, 2]
    assert [s["id"] for s in manifest["layers"]["overlay"]["segments"]] == [1]


def test_bad_overlay_state_file_falls_back_to_disabled(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "overlay-state.json").write_text("not json{", encoding="utf-8")
    with TestClient(create_app(data_dir)) as c:
        assert c.get("/overlay").json()["enabled"] is False
