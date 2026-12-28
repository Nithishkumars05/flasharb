"""Aave on Base, last 12 months: how many liquidations, how big, by month and by size.
Reads gate-base-24h/history_liquidations.csv (already on your laptop). No internet. Runs in about 1 second.

    python3 aave_year_stats.py
"""
import csv
from collections import defaultdict

rows = list(csv.DictReader(open("gate-base-24h/history_liquidations.csv")))
bonus = lambda r: max(float(r["bonus_usd"] or 0), 0)
debt = lambda r: float(r["debt_usd"] or 0)
print(f"AAVE ON BASE: {len(rows):,} liquidations | debt repaid ${sum(map(debt, rows)):,.0f} | bonus ${sum(map(bonus, rows)):,.0f}")
print(f"dates {min(r['date_ist'] for r in rows)} .. {max(r['date_ist'] for r in rows)}")

print(f"\n{'bonus size':<16}{'count':>8}{'bonus $':>14}")
for lo, hi in [(0, 5), (5, 20), (20, 100), (100, 1000), (1000, 1e12)]:
    g = [r for r in rows if lo <= bonus(r) < hi]
    print(f"${lo:,.0f}-{'' if hi > 1e11 else f'${hi:,.0f}'}".ljust(16) + f"{len(g):>8,}{sum(map(bonus, g)):>14,.0f}")

m = defaultdict(lambda: [0, 0.0])
for r in rows:
    x = m[r["date_ist"][:7]]; x[0] += 1; x[1] += bonus(r)
print(f"\n{'month':<9}{'count':>8}{'bonus $':>14}")
for k in sorted(m):
    print(f"{k:<9}{m[k][0]:>8,}{m[k][1]:>14,.0f}")
days = defaultdict(float)
for r in rows:
    days[r["date_ist"]] += bonus(r)
top = sorted(days.items(), key=lambda x: -x[1])[:5]
tot = sum(days.values())
print(f"\nBiggest 5 days carry {100 * sum(v for _, v in top) / max(tot, 1):.0f}% of the year's bonus: " +
      ", ".join(f"{d} ${v:,.0f}" for d, v in top))
