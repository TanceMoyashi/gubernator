"""Scroll collection and persistent baseline handling."""
import fcntl
import json
import os
import random
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

BASELINE_FILE = Path.home() / "local" / "baseline.json"


def numeric_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9]+", value) is not None


def reaches_baseline(item, baseline, require_author):
    item_id = item.get("id")
    return (baseline is not None and numeric_id(item_id) and not item.get("pinned")
            and (not require_author or item.get("author_matches"))
            and int(item_id) <= int(baseline))


def item_key(item):
    if numeric_id(item.get("id")):
        return "id", int(item["id"])
    if item.get("url"):
        return "url", item["url"]
    return "text", item.get("text", ""), item.get("time", ""), item.get("author", "")


def baseline_candidate(items, require_author):
    return max(
        (item["id"] for item in items
         if numeric_id(item.get("id")) and not item.get("pinned")
         and (not require_author or item.get("author_matches"))),
        key=int,
        default=None,
    )


def load_baselines(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or not all(numeric_id(value) for value in data.values()):
        raise ValueError(f"Invalid baseline file: {path}")
    return data


def advance_baseline(path, key, candidate, baseline):
    if key is None or not numeric_id(candidate):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load_baselines(path)
        if int(candidate) <= max(int(baseline or "0"), int(data.get(key, "0"))):
            return False
        data[key] = candidate
        temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                  delete=False)
        temp_path = Path(temp.name)
        try:
            with temp:
                json.dump(data, temp, indent=2, ensure_ascii=False)
                temp.write("\n")
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)
        return True


def collect_scroll(page, extract, max_scrolls, baseline, require_author, *, stop_when=None):
    items, seen = [], set()
    duplicates = 0
    complete = False
    candidate = None
    for scrolls in range(max_scrolls + 1):
        new_items = 0
        batch = extract()
        batch_candidate = baseline_candidate(batch, require_author)
        if batch_candidate is not None and (candidate is None or int(batch_candidate) > int(candidate)):
            candidate = batch_candidate
        for item in batch:
            if reaches_baseline(item, baseline, require_author):
                complete = True

            key = item_key(item)
            if key in seen:
                duplicates += 1
            else:
                seen.add(key)
                items.append({**item, "index": len(items) + 1})
                new_items += 1

        if stop_when is not None:
            complete = stop_when(batch)
        if complete or (stop_when is None and not new_items) or scrolls == max_scrolls:
            break
        width, height = page.evaluate("() => [window.innerWidth, window.innerHeight]")
        page.mouse.move(width / 2, height / 2)
        page.mouse.wheel(0, round(height * 0.8))
        page.wait_for_timeout(random.uniform(1200, 2800))

    return items, duplicates, complete, candidate


def collect_all(driver, *, stall, max_scrolls, max_items, baseline, require_author):
    items, seen = [], set()
    duplicates = stall_batches = bottom_batches = 0
    candidate = previous = None

    for scrolls in range(max_scrolls + 1):
        batch = driver.collect()
        position = driver.position()
        before = len(items)
        processed = []
        for item in batch:
            key = item_key(item)
            if key in seen:
                duplicates += 1
            elif len(items) == max_items:
                break
            else:
                seen.add(key)
                items.append({**item, "index": len(items) + 1})
            processed.append(item)

        batch_candidate = baseline_candidate(processed, require_author)
        if batch_candidate is not None and (candidate is None or int(batch_candidate) > int(candidate)):
            candidate = batch_candidate

        quiet = len(items) == before
        at_bottom = position.top + position.viewport >= position.height - 1
        height_stable = previous is not None and abs(position.height - previous.height) <= 2
        bottom_batches = bottom_batches + 1 if quiet and at_bottom and height_stable else 0
        stall_batches = stall_batches + 1 if quiet and not at_bottom else 0
        previous = position

        if len(processed) < len(batch):
            reason = "max_items"
        elif any(reaches_baseline(item, baseline, require_author) for item in processed):
            reason = "baseline"
        elif driver.has_end_marker() or bottom_batches >= stall:
            reason = "end"
        elif len(items) == max_items:
            reason = "max_items"
        elif stall_batches >= stall:
            reason = "stall"
        elif scrolls == max_scrolls:
            reason = "max_scrolls"
        else:
            driver.scroll_batch(position)
            continue
        return items, duplicates, reason, candidate
