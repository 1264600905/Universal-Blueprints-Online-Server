"""Read-only inventory. No deletes, archival moves, or index regeneration."""
import argparse
import datetime
import json
import os
from pathlib import Path
from uuid import UUID
import requests


def get_valid_blueprint_ids(url, key):
    headers = {"apikey": key, "Authorization": f"Bearer {key}", "Prefer": "count=exact"}
    records = {}
    total = None
    while total is None or len(records) < total:
        start = len(records)
        response = requests.get(url.rstrip("/") + "/rest/v1/blueprints", headers=headers,
                                params={"select": "id,github_path,is_active", "order": "id.asc",
                                        "offset": start, "limit": 1000}, timeout=30)
        response.raise_for_status()
        rows = response.json()
        bounds, size = response.headers["Content-Range"].split("/")
        if total is None:
            total = int(size)
        if (int(size) != total or not rows or start + len(rows) > total
                or bounds != f"{start}-{start + len(rows) - 1}"):
            raise ValueError("Missing page or inconsistent count, abort audit")
        for row in rows:
            key_id = str(UUID(row["id"]))
            if key_id in records or not isinstance(row["is_active"], bool):
                raise ValueError("Duplicate or invalid row, abort audit")
            records[key_id] = row
    return records


def audit(records, root=Path(".")):
    files = set()
    for folder in ("blueprints", "images"):
        base = root / folder
        if not base.is_dir():
            raise ValueError("Missing checkout directory")
        for path in base.rglob("*"):
            if path.is_file() and path.suffix.lower() in (".xml", ".jpg", ".png"):
                files.add(path.relative_to(root).as_posix())

    matched, review, owners = set(), [], {}
    for key, row in records.items():
        xml = row.get("github_path") or ""
        if (not xml.startswith("blueprints/") or not xml.endswith(".xml")
                or xml not in files or xml in owners):
            review.append([key, "missing, invalid or shared XML path", xml])
            continue
        owners[xml] = key
        stem = "images/" + xml[len("blueprints/"):-4]
        main = stem + ".png"
        thumbs = {stem + "_minimap.png", stem + "_minimap.jpg"} & files
        group = {xml, main} | thumbs
        if not row["is_active"]:
            review.append([key, "inactive", xml])
        if main not in files or len(thumbs) != 1 or group & matched:
            review.append([key, "check associated images", xml])
        matched.update(group & files)
    return {"dry_run": True, "cleanup_timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "statistics": {"records": len(records), "matched_files": len(matched),
                           "review": len(review), "unmatched": len(files - matched)},
            "review": review, "unmatched": sorted(files - matched)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.parse_args()
    report = audit(get_valid_blueprint_ids(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"]))
    print(report["statistics"])
    Path("cleanup_report_preview.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
