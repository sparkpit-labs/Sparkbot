"""Seat ID allocated at admission and revoke-before-create (swarmlite controller contract).

MIT License (see repository root LICENSE).
"""

from __future__ import annotations

import random
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.services import roundtable_store as store_module
from app.services.roundtable_store import RoundtableForbidden, RoundtableStore
from test_swarmlite import (  # noqa: F401  (pytest fixtures)
    OWNER,
    LocalControllerStub,
    activity_events,
    client,
    data_dir,
    make_room,
    seat_headers,
)


def _enable_controller(client: TestClient, url: str) -> None:
    response = client.patch(
        "/roundtable/swarmlite/settings",
        json={"controller_enabled": True, "controller_url": url, "controller_timeout_ms": 3000},
        headers=OWNER,
    )
    assert response.status_code == 200, response.text


def test_seat_start_carries_seat_id_used_for_creation(client: TestClient) -> None:
    controller = LocalControllerStub()
    url = controller.start()
    try:
        _enable_controller(client, url)
        room = make_room(client)
        created = client.post(
            f"/roundtable/rooms/{room['id']}/seats", json={"display_name": "Alpha", "slug": "alpha"}, headers=OWNER
        )
        assert created.status_code == 201, created.text
        starts = [r for r in controller.authorize_requests if r.get("event") == "seat_start"]
        assert len(starts) == 1
        assert isinstance(starts[0].get("seat_id"), str) and starts[0]["seat_id"]
        assert created.json()["id"] == starts[0]["seat_id"]
    finally:
        controller.stop()


def test_revoke_before_create_refuses_creation(client: TestClient, data_dir: Path) -> None:
    controller = LocalControllerStub()
    url = controller.start()
    revoke_results: list[dict[str, Any]] = []

    def revoke_during_authorization(payload: dict[str, Any]) -> None:
        if payload.get("event") == "seat_start":
            revoke_results.append(
                RoundtableStore(data_dir).revoke_seat(seat_id=payload["seat_id"], reason="controller revoked")
            )

    controller.on_authorize = revoke_during_authorization
    try:
        _enable_controller(client, url)
        room = make_room(client)
        refused = client.post(
            f"/roundtable/rooms/{room['id']}/seats", json={"display_name": "Alpha", "slug": "alpha"}, headers=OWNER
        )
        assert refused.status_code == 403, refused.text
        assert revoke_results and revoke_results[0]["revoked"] is True and revoke_results[0]["seat_exists"] is False
        seat_id = controller.authorize_requests[0]["seat_id"]
        seats = client.get(f"/roundtable/rooms/{room['id']}", headers=OWNER).json()["seats"]
        assert all(s["id"] != seat_id for s in seats)
        codes = [(e.get("decision_code"), (e.get("payload") or {}).get("reason")) for e in activity_events(client)]
        assert ("agent-revoked-before-create", "controller revoked") in codes
        assert ("spawn-refused", "revoked_before_create") in codes
    finally:
        controller.stop()


def test_revoke_unknown_seat_id_is_idempotent_and_survives_restart(
    client: TestClient, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = client.post(
        "/roundtable/swarmlite/revoke", json={"seat_id": "fixedseat01", "reason": "early revoke"}, headers=OWNER
    )
    assert first.status_code == 200, first.text
    assert first.json()["revoked"] is True and first.json()["seat_exists"] is False and first.json()["already_revoked"] is False

    second = client.post(
        "/roundtable/swarmlite/revoke", json={"seat_id": "fixedseat01", "reason": "early revoke"}, headers=OWNER
    )
    assert second.status_code == 200, second.text
    assert second.json()["revoked"] is True and second.json()["seat_exists"] is False and second.json()["already_revoked"] is True
    pre_events = [e for e in activity_events(client) if e.get("decision_code") == "agent-revoked-before-create"]
    assert len(pre_events) == 1

    bad = client.post("/roundtable/swarmlite/revoke", json={"seat_id": "bad id!"}, headers=OWNER)
    assert bad.status_code == 400

    # Simulate a restart: a fresh store instance on the same data directory.
    restarted = RoundtableStore(data_dir)
    room = restarted.create_room("After restart")
    monkeypatch.setattr(store_module, "new_id", lambda: "fixedseat01")
    with pytest.raises(RoundtableForbidden):
        restarted.create_seat(room["id"], "Alpha", "alpha")
    assert restarted.list_seats(room["id"]) == []


def test_repeated_revoke_of_existing_seat_is_safe_and_idempotent(client: TestClient) -> None:
    room = make_room(client)
    seat = client.post(
        f"/roundtable/rooms/{room['id']}/seats", json={"display_name": "Alpha", "slug": "alpha"}, headers=OWNER
    ).json()
    first = client.post("/roundtable/swarmlite/revoke", json={"seat_id": seat["id"], "reason": "done"}, headers=OWNER)
    assert first.status_code == 200 and first.json()["revoked"] is True and first.json()["already_revoked"] is False
    revoked_at_1 = first.json()["seat"]["revoked_at"]

    second = client.post("/roundtable/swarmlite/revoke", json={"seat_id": seat["id"], "reason": "retry"}, headers=OWNER)
    assert second.status_code == 200 and second.json()["revoked"] is True and second.json()["already_revoked"] is True
    assert second.json()["seat"]["revoked_at"] == revoked_at_1
    msgs = client.get(f"/roundtable/rooms/{room['id']}/messages", headers=OWNER).json()["messages"]
    assert sum(1 for m in msgs if "was revoked" in m["content"]) == 1
    assert client.get("/roundtable/seat/me", headers=seat_headers(seat)).status_code == 401


def test_replacement_seat_is_isolated_from_revoked_seat_id(client: TestClient, data_dir: Path) -> None:
    controller = LocalControllerStub()
    url = controller.start()
    try:
        _enable_controller(client, url)
        room = make_room(client)
        first = client.post(
            f"/roundtable/rooms/{room['id']}/seats", json={"display_name": "Alpha", "slug": "alpha"}, headers=OWNER
        ).json()
        assert client.delete(f"/roundtable/rooms/{room['id']}/seats/{first['id']}", headers=OWNER).status_code == 204
        replacement = client.post(
            f"/roundtable/rooms/{room['id']}/seats", json={"display_name": "Alpha", "slug": "alpha"}, headers=OWNER
        )
        assert replacement.status_code == 201, replacement.text
        replacement = replacement.json()
        assert replacement["id"] != first["id"]

        # A delayed revoke addressed to the original seat ID never touches the replacement.
        late = client.post("/roundtable/swarmlite/revoke", json={"seat_id": first["id"]}, headers=OWNER)
        assert late.status_code == 200 and late.json()["seat_exists"] is False
        assert client.get("/roundtable/seat/me", headers=seat_headers(replacement)).status_code == 200
    finally:
        controller.stop()


def test_concurrent_create_and_revoke_never_leaves_live_seat(client: TestClient, data_dir: Path) -> None:
    controller = LocalControllerStub()
    url = controller.start()
    _enable_controller(client, url)
    room = make_room(client)
    rng = random.Random(4)
    try:
        for idx in range(12):
            seen: dict[str, Any] = {}
            ready = threading.Event()

            def on_authorize(payload: dict[str, Any]) -> None:
                if payload.get("event") == "seat_start":
                    seen["seat_id"] = payload["seat_id"]
                    ready.set()

            controller.on_authorize = on_authorize
            create_result: dict[str, Any] = {}

            def do_create() -> None:
                try:
                    create_result["seat"] = RoundtableStore(data_dir).create_seat(room["id"], f"Agent {idx}", f"race-{idx}")
                except RoundtableForbidden as error:
                    create_result["error"] = error

            def do_revoke() -> None:
                assert ready.wait(5)
                time.sleep(rng.uniform(0.0, 0.03))
                seen["revoke"] = RoundtableStore(data_dir).revoke_seat(seat_id=seen["seat_id"], reason="race")

            threads = [threading.Thread(target=do_create), threading.Thread(target=do_revoke)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            assert seen["revoke"]["revoked"] is True
            seats = {s["id"]: s for s in RoundtableStore(data_dir).list_seats(room["id"])}
            seat = seats.get(seen["seat_id"])
            if "error" in create_result:
                assert seat is None and seen["revoke"]["seat_exists"] is False
            else:
                # Created first: the revoke must have hit the existing seat.
                assert seat is not None and seat["revoked"] is True and seen["revoke"]["seat_exists"] is True
                assert client.get("/roundtable/seat/me", headers=seat_headers(create_result["seat"])).status_code == 401
    finally:
        controller.stop()
