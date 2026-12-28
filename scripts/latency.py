"""Read-only report: how long each internal signal took, from candle close to signal, entry and exit.

Usage on the server:  sudo python3 scripts/latency.py [YYYY-MM-DD]   (default: today, IST)
"""

import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
DB = os.environ.get("DATABASE_PATH") or "/opt/nifty-algo/data/nifty.db"
day = sys.argv[1] if len(sys.argv) > 1 else datetime.now(IST).date().isoformat()


def t(s):
    return datetime.fromisoformat(s).astimezone(IST) if s else None


con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
con.row_factory = sqlite3.Row
rows = con.execute(
    """SELECT p.id, p.indicator, p.tradingsymbol, p.entry_price, p.entry_time, p.exit_price, p.exit_time,
              p.exit_reason, p.realized_pnl, p.created_at, e.received_at, e.raw_payload
       FROM positions p JOIN events e ON e.id = p.event_id
       WHERE e.source = 'internal' ORDER BY p.id""").fetchall()
print(f"{'strategy':16} {'candle close':>12} {'signal +s':>9} {'entry +s':>8} {'entry':>8} "
      f"{'exit':>8} {'exit at':>8} {'reason':16} {'pnl':>8}")
n, sig_d, ent_d = 0, [], []
for r in rows:
    close = t(json.loads(r["raw_payload"])["candle_start"]) + timedelta(minutes=5)
    if close.date().isoformat() != day:
        continue
    rec, ent, ex = t(r["received_at"]), t(r["entry_time"]), t(r["exit_time"])
    a = (rec - close).total_seconds()
    b = (ent - rec).total_seconds() if ent else None
    sig_d.append(a)
    if b is not None:
        ent_d.append(b)
    n += 1
    print(f"{r['indicator']:16} {close:%H:%M:%S} {a:9.0f} {b if b is None else round(b):>8} "
          f"{r['entry_price'] or '-':>8} {r['exit_price'] or '-':>8} {ex.strftime('%H:%M:%S') if ex else '-':>8} "
          f"{r['exit_reason'] or '-':16} {r['realized_pnl'] or '-':>8}")
if n:
    print(f"\n{n} trades on {day}: signal came {min(sig_d):.0f}-{max(sig_d):.0f} s after the candle closed; "
          + (f"entry filled {min(ent_d):.0f}-{max(ent_d):.0f} s after the signal" if ent_d else "no entries filled"))
else:
    print(f"no internal-strategy trades on {day}")
