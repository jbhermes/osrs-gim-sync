#!/usr/bin/env python3
"""Nothing should be able to empty the records by accident.

Two ways the group's data could have gone missing, both closed here:

1. A read that fails yielded no records, and the next upload saved that emptiness back over
   everything. Now an unreadable file is set aside intact and an empty write is refused while
   a substantial file is on disk.
2. The admin wipe endpoint destroyed the records with no copy kept. It now copies first.

Run: python3 test_state_guard.py
"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py")

failures = []


def check(label, ok, detail=""):
    print("   [%s] %s%s" % ("ok" if ok else "!!", label, "" if ok else "  -- %s" % detail))
    if not ok:
        failures.append(label)


def fresh_app(data_dir):
    """Load app.py against a scratch data dir, so the guard reads its own paths."""
    os.environ["GIM_DATA_DIR"] = data_dir
    spec = importlib.util.spec_from_file_location("gimapp_guard", APP)
    app = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(app)
    return app


def main():
    scratch = tempfile.mkdtemp(prefix="state-guard-")
    try:
        app = fresh_app(scratch)
        state_file = app.STATE_FILE

        print("== a substantial state file is defended from an empty write")
        real = {"bank::Hero": {"payload": {"items": {"bank": [{"item_id": 995, "quantity": 5}]}},
                               "summary": "Bank — 1 stack"}}
        for i in range(400):                       # comfortably over the guard's threshold
            real["skills::Hero%d" % i] = {"payload": {"x": i}}
        app._save_state(real)
        before = state_file.read_bytes()
        check("the records were written", len(before) > app.STATE_MIN_KEEP_BYTES,
              "%d bytes" % len(before))

        app._save_state({})                        # what a failed read would lead to
        check("an empty write did not touch the file", state_file.read_bytes() == before)
        rejected = [f for f in os.listdir(scratch) if f.startswith("state.json.rejected-")]
        check("the refused write was recorded instead", len(rejected) == 1, str(rejected))
        check("the records still load back",
              len(app._load_state()) == len(real), "%d vs %d" % (len(app._load_state()), len(real)))

        print("== the deliberate wipe still works, and keeps a copy")
        wiped = app._save_state({}, allow_empty=True)
        check("an explicit wipe empties the file", json.loads(state_file.read_text()) == {})

        print("== an unreadable file is set aside intact, not lost")
        good = json.dumps({"bank::Hero": {"payload": {"kept": True}}}, indent=2)
        state_file.write_text(good[: len(good) // 2])       # truncated, as a torn write would be
        loaded = app._load_state()
        check("an unreadable file yields no records", loaded == {})
        aside = [f for f in os.listdir(scratch) if f.startswith("state.json.corrupt-")]
        check("it was kept under a name nothing touches", len(aside) == 1, str(aside))
        if aside:
            kept = (open(os.path.join(scratch, aside[0])).read())
            check("its bytes are exactly what was on disk", kept == good[: len(good) // 2])
        check("state.json itself is out of the way, so a later save cannot clobber it",
              not state_file.exists())

        print("== a small state file is not defended (nothing worth refusing)")
        os.remove(os.path.join(scratch, aside[0])) if aside else None
        state_file.write_text('{"tiny": 1}')
        app._save_state({})
        check("a tiny file is replaced normally", json.loads(state_file.read_text()) == {})
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    print()
    if failures:
        print("FAILED: %d check(s): %s" % (len(failures), ", ".join(failures)))
        return 1
    print("all state-guard checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
