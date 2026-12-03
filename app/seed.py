"""演示数据：仅在空库且 CLEARANCE_SEED_DEMO=1 时创建一套馆内拓扑。"""

from __future__ import annotations

from .service import DutyService, DoorRef


def seed_if_empty(service: DutyService) -> bool:
    if service.list_rooms():
        return False
    rooms = ["101", "102", "103", "201", "202", "203", "301"]
    doors = [
        DoorRef("101", "102", True),
        DoorRef("102", "103", False),
        DoorRef("101", "201", True),
        DoorRef("201", "202", False),
        DoorRef("202", "203", False),
        DoorRef("201", "301", False),
    ]
    service.setup(rooms, doors)
    return True
