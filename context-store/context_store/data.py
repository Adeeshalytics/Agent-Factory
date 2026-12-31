"""Makes up customers and what they paid. Nobody in here exists."""

import json
import random
from datetime import datetime, timedelta
from typing import Any

SHOPS = (0.4, 0.7, 1.0, 1.2, 1.6)


def history(now: datetime, seed: int = 1) -> list[dict[str, Any]]:
    """Sixty days of payments, which end with the ones that the bank's alerts are about."""
    chance = random.Random(seed)
    made: list[dict[str, Any]] = []

    def pay(customer: int, ago: timedelta, amount: float, country: str, device: str) -> None:
        at = now - ago
        made.append(
            {
                "id": f"h-{at:%Y%m%d%H%M%S}-{customer}-{len(made)}",
                "customer_id": f"customer-{customer}",
                "amount": round(amount, 2),
                "country": country,
                "device_id": f"device-{customer}-{device}",
                "occurred_at": at.isoformat(),
            }
        )

    for customer in range(1, 21):
        usual = chance.choice([15, 30, 45, 80, 200])
        for day in range(60, 0, -1):
            for _ in range(chance.choice([0, 1, 1, 2])):
                ago = timedelta(days=day, minutes=-chance.randrange(600))
                country = "FR" if chance.random() < 0.03 else "GB"
                pay(customer, ago, usual * chance.choice(SHOPS), country, chance.choice("ab"))
    pay(1, timedelta(minutes=50), 40, "GB", "a")
    pay(1, timedelta(minutes=30), 5000, "GB", "a")
    pay(2, timedelta(minutes=25), 9000, "GB", "new")
    pay(3, timedelta(minutes=20), 12.5, "GB", "b")
    pay(4, timedelta(minutes=15), 20, "GB", "a")
    return made


def as_file(payments: list[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(payment) + "\n" for payment in payments).encode()
