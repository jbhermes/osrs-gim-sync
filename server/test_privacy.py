#!/usr/bin/env python3
"""Bank visibility: who may see whose bank.

The rule the user asked for: a player decides whether their bank is shown to the whole group or
kept to themselves. What must not happen is a half-honoured setting — a hidden bank that leaks
its net worth through the value table, or a form that lets someone flip somebody else's switch.

Run:  python3 test_privacy.py     (exit 0 = all checks passed)
"""
import importlib.util
import json
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
PASSES, FAILS = 0, 0


def check(label, ok, detail=""):
    global PASSES, FAILS
    if ok:
        PASSES += 1
        print("      [ok] %s" % label)
    else:
        FAILS += 1
        print("      [!!] %s%s" % (label, ("  -- " + str(detail)) if detail else ""))


def load_app(data_dir):
    os.environ["GIM_DATA_DIR"] = str(data_dir)
    spec = importlib.util.spec_from_file_location("app", HERE / "app.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["app"] = mod
    spec.loader.exec_module(mod)
    return mod


BANK_PAYLOAD = {"player_username": "Gamma",
                "items": {"bank": [{"item_id": 561, "quantity": 1}]},
                "layout": {"bank": [{"slot": 0, "item_id": 561, "quantity": 1,
                                     "placeholder": False}]},
                "tabs": {"bank": []}}


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="gim-privacy-"))
    app = load_app(tmp)
    app.PREFS_FILE = tmp / "prefs.json"
    print("== before anyone touches a switch, nothing changes")
    check("a bank nobody has configured is visible",
          app._bank_visibility("Gamma") == "group")
    check("so no member is hidden",
          app._bank_hidden_from("Gamma", ("member", "someone")) is False)

    print("== the owner can keep it to themselves")
    app._prefs_set("Gamma", app.BANK_VISIBILITY_KEY, "private")
    check("the setting is remembered",
          app._bank_visibility("Gamma") == "private")
    check("another member is refused",
          app._bank_hidden_from("Gamma", ("member", "someone")) is True)
    check("the owner still sees their own",
          app._bank_hidden_from("Gamma", ("member", "Gamma")) is False)
    check("the owner's capitalisation does not matter",
          app._bank_hidden_from("Gamma", ("member", "GAMMA")) is False)
    check("the admin still sees it (they run the box)",
          app._bank_hidden_from("Gamma", ("admin", "admin")) is False)
    check("a signed-out visitor is refused too",
          app._bank_hidden_from("Gamma", (None, None)) is True)

    print("== the grid is hidden, and the value table with it")
    state = {"bank::Gamma": {"payload": BANK_PAYLOAD, "received": "2026-12-05T02:00:00Z"}}
    for view in ("grid", "list"):
        other = app._bank_section(state, view=view, viewer=("member", "someone"))
        check("%s view hides the items" % view,
              "561" not in other and 'class="bcell' not in other, other[:0])
        check("%s view says why" % view,
              "keeps their bank to themselves" in other)
        own = app._bank_section(state, view=view, viewer=("member", "Gamma"))
        check("%s view shows the owner their own bank" % view,
              "keeps their bank" not in own)

    print("== the switch is the viewer's own, and never someone else's")
    check("a member sees their own switch",
          'name="player" value="someone"' in
          app._bank_section(state, viewer=("member", "someone")))
    check("and never another player's",
          'name="player" value="Gamma"' not in
          app._bank_section(state, viewer=("member", "someone")))
    check("the owner sees theirs",
          'name="player" value="Gamma"' in
          app._bank_section(state, viewer=("member", "Gamma")))
    check("the admin gets a switch per panel, since they may fix anyone's",
          'name="player" value="Gamma"' in
          app._bank_section(state, viewer=("admin", "admin")))
    check("even the env admin with no character name of their own",
          'name="player" value="Gamma"' in
          app._bank_section(state, viewer=("admin", None)))
    check("a signed-out visitor is offered nothing",
          'action="/privacy"' not in app._bank_section(state, viewer=(None, None)))
    check("the form marks the current choice",
          '>only me</button>' in app._bank_section(state, viewer=("member", "Gamma")))

    print("== switching back reopens it")
    app._prefs_set("Gamma", app.BANK_VISIBILITY_KEY, "group")
    check("visible again for the group",
          app._bank_hidden_from("Gamma", ("member", "someone")) is False)
    check("and the grid comes back",
          "bcell" in app._bank_section(state, viewer=("member", "someone")))

    print("== the other prefs are untouched")
    app._prefs_set("Gamma", "map_color", "#123456")
    check("map colour survives", app._map_color("Gamma") == "#123456")
    raw = json.loads(app.PREFS_FILE.read_text())
    check("both live under the one player", set(raw["gamma"]) ==
          {"map_color", "bank_visibility"}, str(raw))

    print()
    print("   %d passed, %d failed" % (PASSES, FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
