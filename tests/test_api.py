"""HTTP 接口测试：/docs 可达、状态码、错误契约。"""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_openapi_and_docs_available(client):
    response = client.get("/docs")
    assert response.status_code == 200
    spec = client.get("/openapi.json").json()
    assert spec["info"]["title"] == "闭馆清场接口"
    paths = spec["paths"]
    for expected in [
        "/api/setup",
        "/api/doors",
        "/api/doors/{door_id}",
        "/api/tickets",
        "/api/tickets/{ticket_id}",
        "/api/tickets/{ticket_id}/complete",
        "/api/patrol/pending",
        "/api/rooms/{code}",
    ]:
        assert expected in paths


def test_full_flow_via_http(client):
    r = client.post(
        "/api/setup",
        json={
            "rooms": ["101", "102", "103"],
            "doors": [
                {"room_a": "101", "room_b": "102", "is_open": True},
                {"room_a": "102", "room_b": "103", "is_open": False},
            ],
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["rooms_created"] == 3
    assert body["doors_created"] == 2
    assert body["scope_revision"] == 1

    rooms = client.get("/api/rooms").json()
    assert all(room["status"] == "pending" for room in rooms)

    ticket = client.post("/api/tickets", json={"room": "101"}).json()
    assert [room["code"] for room in ticket["rooms"]] == ["101", "102"]

    done = client.post(f"/api/tickets/{ticket['id']}/complete").json()
    assert done["status"] == "completed"
    assert all(room["status"] == "cleared" for room in done["rooms"])

    pending = client.get("/api/patrol/pending").json()
    assert {tuple(region["pending_rooms"]) for region in pending["regions"]} == {
        ("103",)
    }


def test_room_status_endpoint(client):
    client.post("/api/setup", json={"rooms": ["101", "102"], "doors": []})
    response = client.get("/api/rooms/101")
    assert response.status_code == 200
    assert response.json()["open_component"] == ["101"]
    assert client.get("/api/rooms/999").status_code == 404


def test_ticket_invalidated_after_door_change(client):
    client.post(
        "/api/setup",
        json={
            "rooms": ["101", "102"],
            "doors": [{"room_a": "101", "room_b": "102", "is_open": False}],
        },
    )
    ticket = client.post("/api/tickets", json={"room": "101"}).json()
    door_id = client.get("/api/doors").json()[0]["id"]
    client.patch(f"/api/doors/{door_id}", json={"is_open": True})
    client.patch(f"/api/doors/{door_id}", json={"is_open": False})

    conflict = client.post(f"/api/tickets/{ticket['id']}/complete")
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "ticket_invalidated"
    assert client.get(f"/api/tickets/{ticket['id']}").json()["status"] == "invalidated"

    reissued = client.post("/api/tickets", json={"room": "101"}).json()
    assert reissued["id"] != ticket["id"]
    assert client.post(f"/api/tickets/{reissued['id']}/complete").status_code == 200


def test_complete_by_body_endpoint(client):
    client.post("/api/setup", json={"rooms": ["101"], "doors": []})
    ticket = client.post("/api/tickets", json={"room": "101"}).json()
    response = client.post("/api/tickets/complete", json={"ticket_id": ticket["id"]})
    assert response.status_code == 200
    assert response.json()["status"] == "completed"


def test_single_room_endpoint(client):
    created = client.post("/api/rooms", json={"code": "301"})
    assert created.status_code == 201
    assert created.json()["rooms_created"] == 1
    assert client.get("/api/rooms/301").json()["status"] == "pending"
    assert client.post("/api/rooms", json={"code": "301"}).status_code == 409
    assert client.post("/api/rooms", json={"code": ""}).status_code == 422


def test_errors(client):
    assert client.post("/api/setup", json={"rooms": [], "doors": []}).status_code == 422
    assert client.post("/api/setup", json={"rooms": ["101"], "doors": []}).status_code == 201
    assert client.post("/api/setup", json={"rooms": ["101"], "doors": []}).status_code == 409
    assert client.post("/api/tickets", json={"room": "999"}).status_code == 404
    assert client.post("/api/tickets/999/complete").status_code == 404
    assert client.patch("/api/doors/999", json={"is_open": True}).status_code == 404
    assert client.post(
        "/api/doors",
        json={"room_a": "101", "room_b": "999", "is_open": True},
    ).status_code == 404
    assert client.post(
        "/api/setup",
        json={
            "rooms": ["102"],
            "doors": [{"room_a": "101", "room_b": "101", "is_open": True}],
        },
    ).status_code == 422
    assert client.get("/api/events", params={"limit": 0}).status_code == 422


def test_doc_example_seed_flow(client):
    """按 README 演示步骤跑一遍，确认 /docs 上示例均可用。"""
    setup = client.post(
        "/api/setup",
        json={
            "rooms": ["101", "102", "103", "201"],
            "doors": [
                {"room_a": "101", "room_b": "102", "is_open": True},
                {"room_a": "102", "room_b": "103", "is_open": True},
                {"room_a": "101", "room_b": "201", "is_open": False},
            ],
        },
    )
    assert setup.status_code == 201
    t = client.post("/api/tickets", json={"room": "201"}).json()
    assert [r["code"] for r in t["rooms"]] == ["201"]

    door_101_201 = [
        d["id"]
        for d in client.get("/api/doors").json()
        if {d["room_a"], d["room_b"]} == {"101", "201"}
    ][0]
    client.patch(f"/api/doors/{door_101_201}", json={"is_open": True})
    conflict = client.post(f"/api/tickets/{t['id']}/complete")
    assert conflict.status_code == 409

    fresh = client.post("/api/tickets", json={"room": "201"}).json()
    assert [r["code"] for r in fresh["rooms"]] == ["101", "102", "103", "201"]
    client.post(f"/api/tickets/{fresh['id']}/complete")
    assert client.get("/api/patrol/pending").json()["region_count"] == 0
    events = client.get("/api/events").json()
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
