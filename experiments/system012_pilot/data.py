"""Build the top-100 browse-node slice from the Amazon ML Challenge 2021 train file."""
import collections
import csv
import json
import random
from pathlib import Path

EXEMPLARS, CALIBRATION, DEV, TEST = 30, 5, 500, 2000


def clean(text, limit):
    return " ".join((text or "").split())[:limit]


def item(row_id, row):
    return {"id": row_id, "title": clean(row["TITLE"], 200), "brand": clean(row["BRAND"], 60),
            "bullets": clean(row["BULLET_POINTS"], 300), "label": "n" + row["BROWSE_NODE_ID"]}


def split(rows, seed=0, top=100, exemplars=EXEMPLARS, calibration=CALIBRATION, dev=DEV, test=TEST):
    """rows: (row_id, csv dict) pairs. Streams keep the natural label frequencies."""
    by_label, seen = collections.defaultdict(list), set()
    for row_id, row in rows:
        title = clean(row["TITLE"], 200)
        if title and title.lower() not in seen:
            seen.add(title.lower())
            by_label[row["BROWSE_NODE_ID"]].append((row_id, row))
    labels = sorted(by_label, key=lambda k: (-len(by_label[k]), k))[:top]
    rng = random.Random(seed)
    out = {"exemplars": [], "calibration": []}
    pool = []
    for label in labels:
        members = by_label[label]
        rng.shuffle(members)
        out["exemplars"] += [item(*m) for m in members[:exemplars]]
        out["calibration"] += [item(*m) for m in members[exemplars:exemplars + calibration]]
        pool += members[exemplars + calibration:]
    picked = rng.sample(pool, dev + test)
    out["dev"] = [item(*m) for m in picked[:dev]]
    out["test"] = [item(*m) for m in picked[dev:]]
    return out


def build(csv_path, out_path):
    csv.field_size_limit(10 ** 9)
    with open(csv_path, newline="", encoding="utf-8", errors="replace") as f:
        rows = []
        for i, row in enumerate(csv.DictReader(f)):
            rows.append((i, {"TITLE": row["TITLE"][:200], "BRAND": row["BRAND"][:60],
                             "BULLET_POINTS": row["BULLET_POINTS"][:300],
                             "BROWSE_NODE_ID": row["BROWSE_NODE_ID"]}))
    data = split(rows)
    Path(out_path).write_text(json.dumps(data))
    return data
