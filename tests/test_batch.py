"""批量录入优化测试。

覆盖：
* 连通 / 返巡计算的全馆扫描次数不随批内门数增长；
* 批内多扇开门连成的片区只要有待查房就整片转待查（与逐扇开门等价）；
* 准备段不持写锁：巡查组仍能报门、领单、核销（含本批涉及的已有房间）；
* 入账时按当时门况与房间状态决定返巡 —— 准备段内的核销即使没改范围版本
  也要计入；
* 准备段内拟新增房号 / 门被别人先录入时按原冲突码整批退回，其他已入账
  上报保留；
* 多线程并发下账目 seq 单调连续、无半截状态。
"""

from __future__ import annotations

import threading

import pytest

from app.db import Database
from app.service import (
    CLEARED,
    PENDING,
    DoorRef,
    DutyError,
    DutyService,
)


def _fresh_service() -> tuple[DutyService, Database]:
    db = Database(":memory:")
    return DutyService(db), db


def _status_map(svc: DutyService) -> dict[str, str]:
    return {r["code"]: r["status"] for r in svc.list_rooms()}


def _scan_counts(svc: DutyService) -> dict[str, int]:
    """给全馆扫描方法包一层计数，返回计数器字典。"""
    counts = {"adjacency": 0, "statuses": 0, "component": 0, "merge": 0,
              "room_codes": 0, "door_pairs": 0}
    orig = {
        "adjacency": DutyService._open_adjacency,
        "statuses": DutyService._statuses,
        "component": DutyService._component,
        "merge": DutyService._merge_components,
        "room_codes": DutyService._room_codes,
        "door_pairs": DutyService._door_pairs,
    }

    def wrap(name):
        def wrapped(*args, **kwargs):
            counts[name] += 1
            return orig[name](*args, **kwargs)
        return wrapped

    svc._open_adjacency = wrap("adjacency")
    svc._statuses = wrap("statuses")
    svc._component = wrap("component")
    svc._merge_components = wrap("merge")
    svc._room_codes = wrap("room_codes")
    svc._door_pairs = wrap("door_pairs")
    return counts


def test_full_scan_count_does_not_grow_with_batch_door_count():
    """批内开门从 1 扇增到 20 扇，全馆扫描次数保持不变。"""
    observed: dict[int, dict[str, int]] = {}
    for open_doors in (1, 5, 20):
        svc, db = _fresh_service()
        room_count = open_doors + 1
        rooms = [f"r{i}" for i in range(room_count)]
        doors = [
            DoorRef(f"r{i}", f"r{i + 1}", True) for i in range(open_doors)
        ]
        counts = _scan_counts(svc)
        svc.setup(rooms, doors)
        observed[open_doors] = counts
        db.close()

    baseline = observed[1]
    for open_doors in (5, 20):
        assert observed[open_doors] == baseline, (
            f"开门 {open_doors} 扇时扫描次数 {observed[open_doors]}，"
            f"应与 1 扇时相同 {baseline}"
        )
    # 旧实现每扇开门都会触发一次 _merge_components；现在批录不得再逐扇扫描。
    assert baseline["merge"] == 0
    # 连通与返巡的全馆读取各只有一次，与批内门数无关。
    assert baseline["adjacency"] == 1
    assert baseline["statuses"] == 1


def test_batch_open_chain_turns_whole_mixed_region_pending():
    """多扇新开门把清空区和待查区接成一片：整片一次转待查，版本只 +1。"""
    svc, db = _fresh_service()
    svc.setup(["201", "202", "203", "204"], [])
    ticket = svc.issue_ticket("201")
    svc.complete_ticket(ticket["id"])
    assert _status_map(svc)["201"] == CLEARED
    revision_before = svc.room_status("201")["scope_revision"]

    out = svc.setup(
        [],
        [
            DoorRef("201", "202", True),
            DoorRef("202", "203", True),
            DoorRef("203", "204", True),
        ],
    )
    # 整批只产生一次范围版本变更。
    assert out["scope_revision"] == revision_before + 1
    assert out["doors_created"] == 3
    # 门号按请求顺序自增。
    assert [d["room_b"] for d in out["doors"]] == ["202", "203", "204"]
    assert [d["id"] for d in out["doors"]] == [1, 2, 3]
    # 含待查房（202/203/204）的整片，连同已清空的 201，全部转回待查。
    assert _status_map(svc) == {
        "201": PENDING,
        "202": PENDING,
        "203": PENDING,
        "204": PENDING,
    }
    assert svc.room_status("201")["open_component"] == [
        "201",
        "202",
        "203",
        "204",
    ]
    db.close()


def test_batch_door_between_two_cleared_regions_keeps_them_cleared():
    """两片都已清空时接开门：没有待查房，不产生返巡。"""
    svc, db = _fresh_service()
    svc.setup(["301", "302"], [])
    svc.complete_ticket(svc.issue_ticket("301")["id"])
    svc.complete_ticket(svc.issue_ticket("302")["id"])
    assert set(_status_map(svc).values()) == {CLEARED}

    svc.setup([], [DoorRef("301", "302", True)])
    assert _status_map(svc) == {"301": CLEARED, "302": CLEARED}
    db.close()


def test_patrol_can_report_issue_and_complete_during_setup_prep():
    """准备段内巡查组对本批涉及的已有房间照常报门、领单、核销。"""
    svc, db = _fresh_service()
    svc.setup(["101", "102"], [DoorRef("101", "102", False)])
    existing_door = svc.list_doors()[0]["id"]
    revisions_seen: list[int] = []

    def during_prep() -> None:
        # 领单并核销本批即将引用的已有房间 101。
        ticket = svc.issue_ticket("101")
        svc.complete_ticket(ticket["id"])
        # 报门：把 101-102 的门打开（范围变动，正常入账）。
        svc.set_door_state(existing_door, True)
        revisions_seen.append(svc.room_status("101")["scope_revision"])

    out = svc.setup(
        ["103"],
        [DoorRef("102", "103", True)],
        prep_hook=during_prep,
    )
    assert out["rooms_created"] == 1
    assert out["doors_created"] == 1
    # 准备段内的上报都已入账：核销事件保留，且本批在其后入账。
    kinds = [e["kind"] for e in svc.list_events(1000)]
    assert "ticket_issued" in kinds
    assert "ticket_completed" in kinds
    assert "door_state_changed" in kinds
    assert kinds[-1] == "setup"
    # 开门 101-102 已让清空的 101 被待查的 102 拉回待查；新门再接 103。
    assert _status_map(svc) == {"101": PENDING, "102": PENDING, "103": PENDING}
    assert svc.room_status("103")["open_component"] == ["101", "102", "103"]
    assert revisions_seen  # 准备段确实发生过写事务
    db.close()


def test_completion_during_prep_counts_even_without_revision_change():
    """准备段内的核销若没改范围版本，入账时仍按当时状态决定返巡。"""
    svc, db = _fresh_service()
    svc.setup(["101", "102", "103"], [DoorRef("101", "102", False)])
    ticket = svc.issue_ticket("101")
    revision_before = svc.room_status("101")["scope_revision"]
    completion_seq: list[int] = []

    def during_prep() -> None:
        result = svc.complete_ticket(ticket["id"])
        assert result["status"] == "completed"
        # 核销本身不动范围版本。
        assert svc.room_status("101")["scope_revision"] == revision_before
        assert _status_map(svc)["101"] == CLEARED
        completion_seq.append(svc.list_events(1000)[-1]["seq"])

    # 新开门把刚在准备段清空的 101 与待查的 103 接起来。
    out = svc.setup([], [DoorRef("101", "103", True)], prep_hook=during_prep)

    assert completion_seq, "准备段内的核销应已入账"
    # 入账时读到 103 仍待查：整片（含 101）转回待查。
    assert _status_map(svc) == {
        "101": PENDING,
        "102": PENDING,
        "103": PENDING,
    }
    # 核销事件保留，且排在本批 setup 事件之前。
    events = svc.list_events(1000)
    assert events[-1]["kind"] == "setup"
    assert events[-1]["seq"] > completion_seq[0]
    # 核销的单仍是 completed，没有被回滚。
    assert svc.get_ticket(ticket["id"])["status"] == "completed"
    assert out["scope_revision"] == revision_before + 1
    db.close()


def test_room_conflict_during_prep_rejects_whole_batch():
    """拟新增房号在准备段被别人先录入：按 room_exists 整批退回。"""
    svc, db = _fresh_service()
    svc.setup(["101"], [])
    revision_before = svc.room_status("101")["scope_revision"]

    def during_prep() -> None:
        svc.create_room("201")  # 别人抢先录入本批房号

    with pytest.raises(DutyError) as raised:
        svc.setup(
            ["201", "202"],
            [DoorRef("201", "202", True)],
            prep_hook=during_prep,
        )
    assert raised.value.status_code == 409
    assert raised.value.code == "room_exists"

    # 整批原子退回：202 没有被半截写入；别人的 201 保留。
    assert set(_status_map(svc)) == {"101", "201"}
    assert svc.list_doors() == []
    # 失败的批次不推进范围版本；别人那笔的版本递增保留。
    assert svc.room_status("101")["scope_revision"] == revision_before + 1
    # 别人的上报事件保留。
    assert any(
        e["kind"] == "setup" and e["payload"].get("rooms") == ["201"]
        for e in svc.list_events(1000)
    )
    db.close()


def test_door_conflict_during_prep_rejects_whole_batch():
    """拟新增门在准备段被别人先录入：按 door_exists 整批退回，房间也不落库。"""
    svc, db = _fresh_service()
    svc.setup(["101", "102"], [])

    def during_prep() -> None:
        svc.add_door("101", "102", True)  # 别人抢先加门

    with pytest.raises(DutyError) as raised:
        svc.setup(
            ["103"],
            [
                DoorRef("101", "102", False),
                DoorRef("102", "103", True),
            ],
            prep_hook=during_prep,
        )
    assert raised.value.status_code == 409
    assert raised.value.code == "door_exists"

    # 新房间 103 随整批一起回滚；别人的门保留。
    assert set(_status_map(svc)) == {"101", "102"}
    doors = svc.list_doors()
    assert len(doors) == 1
    assert {doors[0]["room_a"], doors[0]["room_b"]} == {"101", "102"}
    db.close()


def test_original_request_conflict_rules_unchanged(service):
    """请求自身的重复房号 / 重复门仍按原契约退回（无需进入写事务）。"""
    with pytest.raises(DutyError) as raised:
        service.setup(["101", "101"], [])
    assert raised.value.code == "room_exists"

    service.setup(["101", "102"], [DoorRef("101", "102", True)])
    with pytest.raises(DutyError) as raised:
        service.setup([], [DoorRef("102", "101", False)])
    assert raised.value.code == "door_exists"

    with pytest.raises(DutyError) as raised:
        service.setup([], [DoorRef("101", "101", True)])
    assert raised.value.code == "invalid_door"

    with pytest.raises(DutyError) as raised:
        service.setup([], [DoorRef("101", "999", True)])
    assert raised.value.status_code == 404
    assert raised.value.code == "room_not_found"


def test_concurrent_patrol_writers_during_batch_setups_never_half_commit():
    """多线程压力：批录与巡查上报并发，账目始终连续、状态始终合法。"""
    svc, db = _fresh_service()
    svc.setup(
        ["b1", "b2", "b3", "b4"],
        [DoorRef("b1", "b2", False), DoorRef("b3", "b4", False)],
    )
    door_ids = [d["id"] for d in svc.list_doors()]
    stop = threading.Event()
    errors: list[BaseException] = []

    def patrol_worker() -> None:
        import itertools

        for i in itertools.count():
            if stop.is_set():
                return
            try:
                room = ("b1", "b2", "b3", "b4")[i % 4]
                ticket = svc.issue_ticket(room)
                if i % 2 == 0:
                    svc.complete_ticket(ticket["id"])
                svc.set_door_state(door_ids[i % len(door_ids)], bool(i % 2))
            except DutyError:
                # 批录入账后单作废等 409 属合法结局。
                continue
            except BaseException as exc:  # pragma: no cover - 缺陷信号
                errors.append(exc)
                return

    worker = threading.Thread(target=patrol_worker)
    worker.start()
    try:
        for n in range(15):
            svc.setup(
                [f"x{n}"],
                [DoorRef(f"x{n}", "b1", n % 2 == 0)],
            )
    finally:
        stop.set()
        worker.join()

    assert not errors
    events = svc.list_events(1000)
    seqs = [e["seq"] for e in events]
    assert seqs == list(range(1, len(seqs) + 1))  # 账目连续无空洞
    for room in svc.list_rooms():
        assert room["status"] in (PENDING, CLEARED)
    # 待巡片区聚合仍自洽：每个待查房都出现在某个片区里且片区开门连通。
    pending = svc.pending_regions()
    listed = {
        code
        for region in pending["regions"]
        for code in region["pending_rooms"]
    }
    assert listed == {
        r["code"] for r in svc.list_rooms() if r["status"] == PENDING
    }
    db.close()


def test_rollback_preserves_other_committed_reports_across_many_rounds():
    """重复 20 轮：准备段冲突整批退回，先入账的上报一笔不丢。"""
    for _ in range(20):
        svc, db = _fresh_service()
        svc.setup(["101", "102"], [])
        ticket = svc.issue_ticket("101")

        def during_prep() -> None:
            svc.create_room("201")

        with pytest.raises(DutyError):
            svc.setup(["201"], [], prep_hook=during_prep)

        # 别人的 create_room 已正常入账（按规则作废旧单），本批失败不影响它。
        assert svc.get_ticket(ticket["id"])["status"] == "invalidated"
        assert set(_status_map(svc)) == {"101", "102", "201"}
        seqs = [e["seq"] for e in svc.list_events(1000)]
        assert seqs == list(range(1, len(seqs) + 1))
        db.close()
