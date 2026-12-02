import math
from random import Random

STATIONS = ("东廊", "北埠", "桥南", "松岭", "西桥", "内湾")


def payout(rng, books, damage, hours):
    expected = math.exp(4.65 + 0.019 * books + 1.15 * damage - 0.047 * hours)
    rate = math.sqrt(expected) / 12
    limit = math.exp(-rate)
    event_count, product = 0, rng.random()
    while product > limit:
        event_count += 1
        product *= rng.random()
    return round(sum(rng.gammavariate(1.0, expected / rate) for _ in range(event_count)), 2)


def expected_fee(books, damage, hours):
    return math.exp(4.65 + 0.019 * books + 1.15 * damage - 0.047 * hours)


def demo_rows():
    rng = Random(251129)
    rows = []
    for split, tag, count in (("参考", "T", 260), ("留出", "H", 80), ("待处理", "P", 8)):
        for idx in range(count):
            if tag == "P":
                books, damage, hours = [(76,.94,16),(55,.84,12),(87,.73,18),(60,.62,11),
                                        (63,.52,14),(28,.42,17),(28,.31,36),(9,.04,55)][idx]
                cost = None
            else:
                books, damage, hours = rng.randint(8, 90), round(rng.random(), 3), rng.randint(9, 54)
                cost = payout(rng, books, damage, hours)
            rows.append({"sample_id": f"PG-{tag}{idx + 1:02d}", "split": split,
                         "station": STATIONS[idx % len(STATIONS)], "books": books,
                         "spine_damage": damage, "volunteer_hours": hours, "cost": cost})
    return rows


def risk_rows():
    """Monthly close tickets for the overspend-risk demo.

    Covers three settled months plus an open December.  A few stations get only
    one batch, so the small-station shrinkage is exercised in the demo too.
    """
    rng = Random(251201)
    rows = []
    small = {"内湾", "松岭"}
    for period in ("2026-10", "2026-11"):
        for batch in range(6):
            name = f"{period}-B{batch}"
            shock = rng.uniform(0.7, 1.35)
            for idx in range(5):
                station = STATIONS[(batch * 5 + idx) % len(STATIONS)]
                if station in small and idx % 2:
                    continue
                books, damage, hours = rng.randint(8, 90), round(rng.random(), 3), rng.randint(9, 54)
                cost = round(payout(rng, books, damage, hours) * shock, 2)
                status = "未结" if rng.random() < 0.15 else "已付"
                rows.append({
                    "ticket_id": f"{name}-T{idx:02d}", "station": station, "batch": name,
                    "period": period, "recorded_at": f"{period}-28", "books": books,
                    "spine_damage": damage, "volunteer_hours": hours, "status": status,
                    "paid_cost": 0.0 if status == "未结" else round(cost * 0.4, 2),
                    "pending_cap": None if status == "已付" else round(cost * 0.6, 2),
                    "amount": None if status == "未结" else cost,
                })
    for idx in range(12):
        station = STATIONS[idx % len(STATIONS)]
        batch = f"2026-12-B{idx // 3}"
        books, damage, hours = rng.randint(8, 90), round(rng.random(), 3), rng.randint(9, 54)
        # Caps come from the expected fee, not a sampled cost that may be zero.
        expected = round(expected_fee(books, damage, hours), 2)
        status = "未结" if idx % 2 == 0 else "已付"
        rows.append({
            "ticket_id": f"2026-12-T{idx:02d}", "station": station, "batch": batch,
            "period": "2026-12", "recorded_at": "2026-12-15", "books": books,
            "spine_damage": damage, "volunteer_hours": hours, "status": status,
            "paid_cost": round(expected * 0.4, 2) if status == "未结" else expected,
            "pending_cap": round(expected * 0.6, 2) if status == "未结" else None,
            "amount": None if status == "未结" else expected,
        })
    return rows
