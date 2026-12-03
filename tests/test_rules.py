"""领域规则测试：状态、连通、领单作废、开门合并、入账顺序。"""

from __future__ import annotations

import threading

import pytest

from app.service import CLEARED, PENDING, DoorRef, DutyError, DutyService


def _setup(svc: DutyService, rooms, doors):
    return svc.setup(rooms, doors)


def test_rooms_start_pending(service):
    service.setup(["101", "102"], [])
    assert service.list_rooms() == [
        {"code": "101", "status": PENDING},
        {"code": "102", "status": PENDING},
    ]


def test_ticket_covers_whole_open_component(service):
    service.setup(
        ["101", "102", "103", "104"],
        [
            DoorRef("101", "102", True),
            DoorRef("102", "103", True),
            DoorRef("103", "104", False),
        ],
    )
    ticket = service.issue_ticket("102")
    assert [r["code"] for r in ticket["rooms"]] == ["101", "102", "103"]
    assert 104 not in [r["code"] for r in ticket["rooms"]]


def test_complete_clears_only_ticket_rooms(service):
    service.setup(
        ["101", "102", "103"],
        [DoorRef("101", "102", True), DoorRef("102", "103", False)],
    )
    ticket = service.issue_ticket("101")
    service.complete_ticket(ticket["id"])
    rooms = {r["code"]: r["status"] for r in service.list_rooms()}
    assert rooms == {"101": CLEARED, "102": CLEARED, "103": PENDING}


def test_door_change_invalidates_open_ticket_even_if_reverted(service):
    service.setup(["101", "102"], [DoorRef("101", "102", False)])
    ticket = service.issue_ticket("101")
    assert [r["code"] for r in ticket["rooms"]] == ["101"]

    door_id = service.list_doors()[0]["id"]
    service.set_door_state(door_id, True)
    with pytest.raises(DutyError) as raised:
        service.complete_ticket(ticket["id"])
    assert raised.value.status_code == 409
    assert service.get_ticket(ticket["id"])["status"] == "invalidated"

    # 关回原样，旧单仍然是作废状态，不能核销。
    change = service.set_door_state(door_id, False)
    assert change["changed"] is True
    with pytest.raises(DutyError):
        service.complete_ticket(ticket["id"])

    reissued = service.issue_ticket("101")
    assert [r["code"] for r in reissued["rooms"]] == ["101"]
    service.complete_ticket(reissued["id"])
    rooms = {r["code"]: r["status"] for r in service.list_rooms()}
    assert rooms == {"101": CLEARED, "102": PENDING}


@pytest.mark.parametrize("revert", [True, False])
def test_scope_change_with_same_room_classes_still_requires_reissue(service, revert):
    """门开后又关，哪怕片区房间集合恢复原样，也要重新领单。"""
    service.setup(
        ["101", "102"],
        [DoorRef("101", "102", True)],
    )
    door_id = service.list_doors()[0]["id"]
    ticket = service.issue_ticket("101")
    assert [r["code"] for r in ticket["rooms"]] == ["101", "102"]

    service.set_door_state(door_id, False)
    if revert:
        service.set_door_state(door_id, True)
    with pytest.raises(DutyError) as raised:
        service.complete_ticket(ticket["id"])
    assert raised.value.code == "ticket_invalidated"


def test_opening_door_merges_cleared_into_pending_region(service):
    service.setup(
        ["101", "102", "103"],
        [
            DoorRef("101", "102", True),
            DoorRef("103", "102", False),
        ],
    )
    door_id = [
        d["id"] for d in service.list_doors() if {d["room_a"], d["room_b"]} == {"102", "103"}
    ][0]
    # 先清空 101+102
    ticket = service.issue_ticket("101")
    service.complete_ticket(ticket["id"])
    assert {r["code"]: r["status"] for r in service.list_rooms()} == {
        "101": CLEARED,
        "102": CLEARED,
        "103": PENDING,
    }

    # 开门连通 103（待查）后整片必须回到待查
    service.set_door_state(door_id, True)
    assert {r["code"]: r["status"] for r in service.list_rooms()} == {
        "101": PENDING,
        "102": PENDING,
        "103": PENDING,
    }
    region = service.room_status("101")["open_component"]
    assert region == ["101", "102", "103"]


def test_closing_door_does_not_restore_cleared(service):
    service.setup(
        ["101", "102", "103"],
        [
            DoorRef("101", "102", False),
            DoorRef("102", "103", True),
        ],
    )
    t1 = service.issue_ticket("102")
    service.complete_ticket(t1["id"])
    t2 = service.issue_ticket("101")
    service.complete_ticket(t2["id"])
    statuses_before = {r["code"]: r["status"] for r in service.list_rooms()}
    assert set(statuses_before.values()) == {CLEARED}

    door_101_102 = [
        d["id"] for d in service.list_doors() if {d["room_a"], d["room_b"]} == {"101", "102"}
    ][0]
    service.set_door_state(door_101_102, True)
    service.set_door_state(door_101_102, False)
    statuses_after = {r["code"]: r["status"] for r in service.list_rooms()}
    assert set(statuses_after.values()) == {CLEARED}


def test_noop_door_change_keeps_ticket_valid(service):
    service.setup(["101"], [])
    ticket = service.issue_ticket("101")
    with pytest.raises(DutyError):
        service.set_door_state(999, True)
    service.complete_ticket(ticket["id"])
    assert service.get_ticket(ticket["id"])["status"] == "completed"


def test_setting_same_state_is_noop(service):
    service.setup(["101", "102"], [DoorRef("101", "102", False)])
    ticket = service.issue_ticket("101")
    change = service.set_door_state(service.list_doors()[0]["id"], False)
    assert change["changed"] is False
    assert change["invalidated_tickets"] == []
    service.complete_ticket(ticket["id"])
    assert service.get_ticket(ticket["id"])["status"] == "completed"


def test_pending_regions_grouped_by_open_doors(service):
    service.setup(
        ["101", "102", "103", "104", "105"],
        [
            DoorRef("101", "102", True),
            DoorRef("103", "104", True),
            DoorRef("104", "105", False),
        ],
    )
    regions = service.pending_regions()
    assert regions["region_count"] == 3
    assert {tuple(r["pending_rooms"]) for r in regions["regions"]} == {
        ("101", "102"),
        ("103", "104"),
        ("105",),
    }

    t = service.issue_ticket("101")
    service.complete_ticket(t["id"])
    regions = service.pending_regions()
    assert regions["region_count"] == 2
    assert regions["pending_room_count"] == 3
    assert {tuple(r["pending_rooms"]) for r in regions["regions"]} == {
        ("103", "104"),
        ("105",),
    }


def test_complete_unknown_ticket_404(service):
    with pytest.raises(DutyError) as raised:
        service.complete_ticket(12345)
    assert raised.value.status_code == 404


def test_issue_unknown_room_404(service):
    with pytest.raises(DutyError) as raised:
        service.issue_ticket("nope")
    assert raised.value.status_code == 404


def test_duplicate_room_and_door_rejected(service):
    service.setup(["101", "102"], [DoorRef("101", "102", True)])
    with pytest.raises(DutyError) as raised:
        service.setup(["101"], [])
    assert raised.value.code == "room_exists"
    with pytest.raises(DutyError) as raised:
        service.add_door("102", "101", True)
    assert raised.value.code == "door_exists"


def test_double_complete_is_idempotent(service):
    service.setup(["101"], [])
    ticket = service.issue_ticket("101")
    first = service.complete_ticket(ticket["id"])
    second = service.complete_ticket(ticket["id"])
    assert first["status"] == second["status"] == "completed"


def test_concurrent_door_report_and_clear_are_serialised_by_arrival():
    """两组同时上报：门况先入账则巡查单作废；清空先入账则门况随后生效。

    运行多次，观察两种合法结局，且每次账目 seq 单调、不会出现半截状态。
    """
    from app.db import Database

    outcomes = set()
    for _ in range(30):
        db = Database(":memory:")
        svc = DutyService(db)
        svc.setup(["101", "102"], [DoorRef("101", "102", False)])
        # 领一张单，房间 101 单独一片
        ticket = svc.issue_ticket("101")
        door_id = svc.list_doors()[0]["id"]

        barrier = threading.Barrier(2)
        results = {}

        def door_worker():
            barrier.wait()
            results["door"] = svc.set_door_state(door_id, True)

        def clear_worker():
            barrier.wait()
            try:
                results["clear"] = svc.complete_ticket(ticket["id"])
            except DutyError as exc:
                results["clear"] = exc

        threads = [threading.Thread(target=door_worker), threading.Thread(target=clear_worker)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        events = svc.list_events(1000)
        seqs = [e["seq"] for e in events]
        assert seqs == sorted(seqs)
        assert seqs[-1] == len(seqs)

        if isinstance(results["clear"], DutyError):
            assert results["clear"].code == "ticket_invalidated"
            outcomes.add("door_first")
        else:
            assert results["clear"]["status"] == "completed"
            outcomes.add("clear_first")
        db.close()

    assert outcomes, "至少应产生一种结果"
