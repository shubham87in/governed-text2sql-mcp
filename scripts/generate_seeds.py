"""Generate deterministic synthetic seeds for the demo dbt project (fictional company Nimbus)."""

import csv
import random
from datetime import date, timedelta
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "dbt_project" / "seeds"
rng = random.Random(7)

REGIONS = ["NA", "EMEA", "APAC", "LATAM"]
SEGMENTS = ["enterprise", "mid_market", "smb"]
PRODUCTS = {"core": 120, "assistant": 60, "analytics": 200}
FIRST = ["Ava", "Liam", "Noah", "Mia", "Zoe", "Ravi", "Aiko", "Lucas", "Sofia", "Omar"]
LAST = ["Patel", "Kim", "Garcia", "Muller", "Rossi", "Chen", "Silva", "Nguyen", "Smith", "Okafor"]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    customers = []
    for i in range(1, 201):
        name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
        customers.append(
            {
                "customer_id": i,
                "customer_name": name,
                "email": f"{name.lower().replace(' ', '.')}{i}@example.com",
                "segment": rng.choices(SEGMENTS, [0.2, 0.3, 0.5])[0],
                "region": rng.choices(REGIONS, [0.4, 0.3, 0.2, 0.1])[0],
                "signup_date": (date(2025, 1, 1) + timedelta(days=rng.randint(0, 540))).isoformat(),
            }
        )
    orders, payments = [], []
    for oid in range(1, 3001):
        c = rng.choice(customers)
        product = rng.choices(list(PRODUCTS), [0.5, 0.3, 0.2])[0]
        qty = rng.randint(1, 5) * (3 if c["segment"] == "enterprise" else 1)
        status = rng.choices(["completed", "refunded", "cancelled"], [0.9, 0.05, 0.05])[0]
        orders.append(
            {
                "order_id": oid,
                "customer_id": c["customer_id"],
                "order_date": (date(2026, 1, 1) + timedelta(days=rng.randint(0, 333))).isoformat(),
                "product": product,
                "quantity": qty,
                "amount_usd": round(qty * PRODUCTS[product] * rng.uniform(0.9, 1.1), 2),
                "status": status,
            }
        )
        payments.append(
            {
                "order_id": oid,
                "card_last4": f"{rng.randint(0, 9999):04d}",
                "payment_method": rng.choice(["card", "invoice", "paypal"]),
            }
        )
    for name, rows in [("raw_customers", customers), ("raw_orders", orders), ("raw_payments", payments)]:
        with open(OUT / f"{name}.csv", "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)


if __name__ == "__main__":
    main()
