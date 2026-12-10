#!/usr/bin/env python3
"""The server must merge a source upload into what it already holds, not replace it.

The plugin sends only the containers that changed. Replacing the record wholesale meant a
pouch-only upload wiped the bank snapshot before it, so the dashboard showed one pouch and
the bank page looked like it did nothing. Reproduced live: a 95 KB bank upload, then a
314-byte pouch upload, left `bank::Gamma` holding the rune pouch alone.

Run: python3 test_bank_merge.py
"""
import copy
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py")
spec = importlib.util.spec_from_file_location("gimapp", APP)
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)

failures = []


def check(label, ok, detail=""):
    print("   [%s] %s%s" % ("ok" if ok else "!!", label, "" if ok else "  -- %s" % detail))
    if not ok:
        failures.append(label)


def record(payload, summary="Bank — from the plugin"):
    # Deep copy: these payloads are mutated in place by the stamping, and a shared literal
    # would leak one check's state into the next (which it did).
    return {"source": "bank", "player": payload.get("player_username"), "summary": summary,
            "timestamp": "2026-12-05T02:00:00Z", "received": "2026-12-05T02:00:00Z",
            "payload": copy.deepcopy(payload)}


FULL = {
    "player_username": "TestHero",
    "items": {
        "bank": [{"item_id": 995, "quantity": 1000}, {"item_id": 561, "quantity": 5}],
        "inventory": [{"item_id": 4151, "quantity": 1}],
    },
    "layout": {"bank": [{"slot": 0, "item_id": 995, "quantity": 1000, "placeholder": False}]},
    "tabs": {"bank": [{"start": 0, "icon": 995}]},
}
POUCH_ONLY = {
    "player_username": "TestHero",
    "items": {"rune_pouch": [{"item_id": 554, "quantity": 8752}]},
}
EMPTY_BANK = {"player_username": "TestHero", "items": {"bank": []}}


def unit_checks():
    print("== a pouch-only upload must not throw the bank away")
    merged = app._merge_source_payload(record(FULL), record(POUCH_ONLY))
    items = merged["payload"]["items"]
    check("the bank container survives", "bank" in items and len(items["bank"]) == 2, str(items))
    check("the other container survives too", "inventory" in items)
    check("the pouch is added", items.get("rune_pouch") and items["rune_pouch"][0]["item_id"] == 554)
    check("the arrangement survives", bool(merged["payload"].get("layout")))
    check("the tab boundaries survive", bool(merged["payload"].get("tabs")))
    check("the summary now describes the whole",
          "4 stack(s)" in merged["summary"] and "3 source(s)" in merged["summary"]
          and "rune_pouch" in merged["summary"], merged["summary"])

    print("== an upload that names a container replaces just that container")
    changed = {"player_username": "TestHero", "items": {"bank": [{"item_id": 995, "quantity": 42}]}}
    merged = app._merge_source_payload(record(FULL), record(changed))
    check("the named container is updated",
          merged["payload"]["items"]["bank"] == [{"item_id": 995, "quantity": 42}])
    check("the unnamed container is left alone", "inventory" in merged["payload"]["items"])

    print("== an emptied bank clears (that is what the client sends)")
    merged = app._merge_source_payload(record(FULL), record(EMPTY_BANK))
    check("the bank container is now empty", merged["payload"]["items"]["bank"] == [])
    check("its items are gone from the grid source", not merged["payload"]["items"]["bank"])

    print("== a first upload has nothing to merge with")
    merged = app._merge_source_payload(None, record(FULL))
    check("kept as-is", merged["payload"]["items"] == FULL["items"])

    print("== each container remembers when it last arrived")
    first = record(FULL)
    first["received"] = "2026-12-05T00:00:00+00:00"
    second = record(POUCH_ONLY)
    second["received"] = "2026-12-05T06:00:00+00:00"
    merged = app._merge_source_payload(first, second)
    times = app._container_times(merged["payload"])
    check("the container this upload carried is re-stamped",
          times.get("rune_pouch") == second["received"], str(times))
    check("a container it did not mention keeps its own older stamp",
          times.get("bank") == first["received"], str(times))
    check("so does the other quiet one", times.get("inventory") == first["received"], str(times))

    print("== a first upload stamps everything it carried")
    fresh = app._merge_source_payload(None, record(FULL))
    times = app._container_times(fresh["payload"])
    check("both containers it carried are stamped", set(times) == {"bank", "inventory"}, str(times))

    print("== a record that is not a bank payload is not mangled")
    other = {"source": "skills", "payload": {"skiller": "x"}}
    merged = app._merge_source_payload({"payload": ["not", "a", "dict"]}, other)
    check("left alone", merged is other)


def live_checks():
    """Post two uploads through the real handler and read the record back."""
    scratch = tempfile.mkdtemp(prefix="bankmerge-")
    os.makedirs(scratch + "/data", exist_ok=True)
    env = dict(os.environ, GIM_DATA_DIR=scratch + "/data", GIM_PORT="8097",
               GIM_PUBLIC_DASHBOARD="1", GIM_API_KEY="k" * 48)
    proc = subprocess.Popen([sys.executable, APP], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        for _ in range(40):
            try:
                urllib.request.urlopen("http://127.0.0.1:8097/healthz", timeout=2).read()
                break
            except Exception:
                time.sleep(0.5)

        def post(source, payload):
            data = json.dumps({"player": "TestHero", "source": source,
                               "summary": "from the plugin", "payload": payload}).encode()
            req = urllib.request.Request("http://127.0.0.1:8097/sync/" + source, data=data,
                                         headers={"X-Api-Key": "k" * 48,
                                                  "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status

        print("== through the real handler")
        check("full upload accepted", post("bank", FULL) == 200)
        check("pouch-only upload accepted", post("bank", POUCH_ONLY) == 200)
        with urllib.request.urlopen("http://127.0.0.1:8097/api/state", timeout=15) as r:
            state = json.load(r)
        rec = state.get("bank::TestHero") or {}
        items = (rec.get("payload") or {}).get("items") or {}
        check("the bank container is still there after the pouch upload",
              "bank" in items and len(items["bank"]) == 2, str(items))
        check("the pouch is there too", "rune_pouch" in items)
        check("the arrangement is still there", bool((rec.get("payload") or {}).get("layout")))
        check("the record's summary covers both",
              "4 stack(s)" in str(rec.get("summary")) and "3 source(s)" in str(rec.get("summary"))
              and "rune_pouch" in str(rec.get("summary")), str(rec.get("summary")))
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    unit_checks()
    live_checks()
    print()
    if failures:
        print("FAILED: %d check(s): %s" % (len(failures), ", ".join(failures)))
        sys.exit(1)
    print("all bank-merge checks passed")
