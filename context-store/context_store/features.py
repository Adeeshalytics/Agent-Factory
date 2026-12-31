"""What each feature means and how it is calculated.

A calculation sees a customer as of one moment, :at. Whatever happened later must not count, or a
decision in the past would seem to have known the future.
"""

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any, Literal

KEY = "customer_id"

# Every feature is calculated for "latest", the last payment of a customer by then.
SEEN = "SELECT * FROM transactions WHERE occurred_at <= %(at)s"
LATEST = "SELECT DISTINCT ON (customer_id) * FROM seen ORDER BY customer_id, occurred_at DESC, id"


@dataclass(frozen=True)
class Feature:
    name: str
    type: Literal["integer", "number", "boolean"]
    description: str
    # After this many seconds, an agent may not use the value any more.
    max_age: int
    # Gives NULL if there is nothing to calculate it from. Never a zero instead.
    sql: str

    @property
    def version(self) -> str:
        """Changes with the meaning of the feature, and with nothing else."""
        whole = {**asdict(self), "seen": SEEN, "latest": LATEST, "by": KEY}
        text = json.dumps(whole, sort_keys=True)
        return "sha256:" + hashlib.sha256(text.encode()).hexdigest()

    def described(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "description": self.description,
            "by": KEY,
            "max_age": self.max_age,
            "version": self.version,
        }


MINUTES, DAY = 60, 24 * 60 * 60

FEATURES = [
    Feature(
        "amount_vs_usual",
        "number",
        "The latest payment, divided by the average of the 30 days before it",
        15 * MINUTES,
        """
        round((latest.amount / nullif((
            SELECT avg(amount) FROM seen
            WHERE customer_id = latest.customer_id AND id <> latest.id
            AND occurred_at <= latest.occurred_at
            AND occurred_at > latest.occurred_at - interval '30 days'
        ), 0))::numeric, 2)::float8
        """,
    ),
    Feature(
        "avg_amount_30d",
        "number",
        "The average payment of the last 30 days",
        DAY,
        """
        (SELECT round(avg(amount)::numeric, 2)::float8 FROM seen
         WHERE customer_id = latest.customer_id AND occurred_at > %(at)s - interval '30 days')
        """,
    ),
    Feature(
        "countries_7d",
        "integer",
        "In how many countries the customer paid in the last 7 days",
        DAY,
        """
        (SELECT count(DISTINCT country) FROM seen
         WHERE customer_id = latest.customer_id AND occurred_at > %(at)s - interval '7 days')
        """,
    ),
    Feature(
        "new_device",
        "boolean",
        "Whether the latest payment came from a device that the customer had not used before",
        15 * MINUTES,
        """
        NOT EXISTS (
            SELECT FROM seen
            WHERE customer_id = latest.customer_id AND id <> latest.id
            AND device_id = latest.device_id AND occurred_at <= latest.occurred_at
        )
        """,
    ),
    Feature(
        "txn_count_24h",
        "integer",
        "How many payments the customer made in the last 24 hours",
        15 * MINUTES,
        """
        (SELECT count(*) FROM seen
         WHERE customer_id = latest.customer_id AND occurred_at > %(at)s - interval '24 hours')
        """,
    ),
]

VERSIONS = {feature.name: feature.version for feature in FEATURES}
