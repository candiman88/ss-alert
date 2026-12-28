"""Pārraksta bonds.txt no GitHub issue teksta, ko sagatavo poga "Sync bonds"."""
import os
import re
import sys
from pathlib import Path

LINE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}\d;[A-Z0-9]+;\d+(\.\d+)?;[^;<>`]{2,80}$")
rows = [l.strip() for l in os.environ["BODY"].splitlines()]
rows = list(dict.fromkeys(l for l in rows if LINE.match(l)))
if not rows:
    sys.exit("Issue tekstā nav nevienas derīgas obligācijas, bonds.txt nav mainīts")
f = Path(__file__).with_name("bonds.txt")
head = f.read_text(encoding="utf-8").splitlines()[0]
f.write_text("\n".join([head] + rows) + "\n", encoding="utf-8")
print(f"{len(rows)} obligācijas saglabātas")
