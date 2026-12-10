#!/usr/bin/env python3
"""The bank grid: real slots, placeholders, tabs — and no double counting.

The plugin now sends `layout` and `tabs` alongside `items`. Everything that walks the payload
generically must ignore those two keys, or every item is counted twice (the layout entry
carries item_id and quantity too) and the value table inflates.

Run: python3 test_bank_grid.py
"""
import importlib.util
import os
import sys

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py")
spec = importlib.util.spec_from_file_location("gimapp", APP)
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)

# No network, no live data: pin the lookups the renderer uses.
app._item_names = lambda: {995: "Coins", 561: "Nature rune", 4151: "Abyssal whip", 11832: "Bandos chestplate"}
app._ge_prices = lambda: {"995": "1", "561": "200", "4151": "1500000", "11832": "18000000"}
app._alch_values = lambda: {"995": "1", "561": "120", "4151": "72000", "11832": "720000"}
# Pretend the icons are on disk: the grid only references a picture that exists.
app._icon_saved = lambda item_id: True

PAYLOAD = {
    "player_username": "Gamma",
    "items": {
        "bank": [
            {"item_id": 11832, "quantity": 1},
            {"item_id": 561, "quantity": 5000},
            {"item_id": 995, "quantity": 1500000},
        ],
        "rune_pouch": [{"item_id": 561, "quantity": 1000}],
    },
    # The arrangement the plugin now sends: two tabs, one placeholder, real slots.
    "layout": {
        "bank": [
            {"slot": 0, "item_id": 11832, "quantity": 1, "placeholder": False},
            {"slot": 1, "item_id": 4151, "quantity": 0, "placeholder": True},
            {"slot": 2, "item_id": 561, "quantity": 5000, "placeholder": False},
            {"slot": 24, "item_id": 995, "quantity": 1500000, "placeholder": False},
        ]
    },
    "tabs": {"bank": [{"start": 0, "icon": 995}, {"start": 24, "icon": 0}]},
}

failures = []


def check(label, ok, detail=""):
    print("   [%s] %s%s" % ("ok" if ok else "!!", label, "" if ok else "  -- %s" % detail))
    if not ok:
        failures.append(label)


def main():
    print("== the layout must not be counted as items")
    with_layout = app._bank_rows(PAYLOAD)
    without = dict(PAYLOAD)
    without.pop("layout")
    without.pop("tabs")
    plain = app._bank_rows(without)
    a = sorted((r["id"], r["qty"]) for r in with_layout)
    b = sorted((r["id"], r["qty"]) for r in plain)
    check("same rows with and without an arrangement", a == b, "%s vs %s" % (a, b))
    check("no phantom stacks", len(with_layout) == len({r["id"] for r in with_layout}))
    check("value unchanged by the arrangement",
          app._bank_value(with_layout, "ge") == app._bank_value(plain, "ge"),
          "%s vs %s" % (app._bank_value(with_layout, "ge"), app._bank_value(plain, "ge")))

    print("== the grid draws the real bank")
    grid = app._bank_grid_html(PAYLOAD, "bank", 0, "Gamma", "3 stacks")
    cells = grid.split('<div class="bankgrid">', 1)[-1]        # cells only: the tab strip
    check("bank chrome", "bankwrap" in grid and "bankgrid" in grid)   # legitimately carries icons
    check("eight columns", "repeat(8, 34px)" in app.BANK_CSS)
    check("player name shown", "Gamma" in grid)
    check("first tab's items only", "/icons/11832.png" in cells and "/icons/561.png" in cells)
    check("the other tab's item is not drawn in this tab", "/icons/995.png" not in cells)
    check("placeholder drawn as an empty ghost, not as the item that used to sit there",
          'class="bcell ghost" title="kept empty"' in grid and "/icons/4151.png" not in cells)
    check("stack count drawn", '<span class="n">5,000</span>' in grid)
    check("count omitted for a single item", grid.count('<span class="n">1</span>') == 0)
    check("tab strip has both tabs", grid.count('class="banktab') >= 2)
    check("first tab is selected", "banktab on" in grid)

    print("== the second tab and out-of-range indices")
    tab2 = app._bank_grid_html(PAYLOAD, "bank", 1, "Gamma", "")
    check("second tab shows its own item", "/icons/995.png" in tab2 and "/icons/561.png" not in tab2)
    far = app._bank_grid_html(PAYLOAD, "bank", 9, "Gamma", "")
    check("a silly tab index does not explode", "bankwrap" in far)

    print("== an item with no picture saved")
    app._icon_saved = lambda item_id: item_id != 11832
    missing = app._bank_grid_html(PAYLOAD, "bank", 0, "Gamma", "")
    check("no <img> for the item with no icon", "/icons/11832.png" not in missing)
    check("an initial stands in for it", 'class="ni"' in missing)
    check("the other items still draw pictures", "/icons/561.png" in missing)
    app._icon_saved = lambda item_id: True

    print("== the wiki file-name variants")
    check("sentence case is tried after the name as given",
          app._icon_name_variants("Abyssal Pearl")[:2] == ["Abyssal_Pearl.png", "Abyssal_pearl.png"],
          str(app._icon_name_variants("Abyssal Pearl")))
    check("lower case is tried too",
          "sunstone_crystal.png" in app._icon_name_variants("Sunstone Crystal"))
    check("an already-correct name is tried first and not repeated",
          app._icon_name_variants("Coins")[0] == "Coins.png"
          and len(app._icon_name_variants("Coins")) == len(set(app._icon_name_variants("Coins"))),
          str(app._icon_name_variants("Coins")))
    check("no name means nothing to try", app._icon_name_variants("") == [])

    print("== each container shows how long ago it arrived")
    fresh_payload = dict(PAYLOAD)
    fresh_payload["updated"] = {"bank": app.datetime.now(app.timezone.utc).isoformat()}
    fresh_grid = app._bank_grid_html(fresh_payload, "bank", 0, "Gamma", "")
    check("a fresh container says so", "updated just now" in fresh_grid, fresh_grid[:0])

    old = (app.datetime.now(app.timezone.utc) - app.timedelta(days=3)).isoformat()
    stale_payload = dict(PAYLOAD)
    stale_payload["updated"] = {"bank": old}
    stale_grid = app._bank_grid_html(stale_payload, "bank", 0, "Gamma", "")
    check("an old container says how old", "updated 3d ago" in stale_grid)
    check("and is flagged, because that may mean a plugin stopped", 'class="warn"' in stale_grid)
    check("with the reason spelled out", "check the plugin is uploading" in stale_grid)
    check("the age labels read sensibly",
          app._age_label(old) == "3d ago" and app._age_label("") == ""
          and app._age_label("not a date") == "")

    print("== a record stored before stamping still shows an age")
    legacy = dict(PAYLOAD)
    legacy.pop("updated", None)
    legacy_grid = app._bank_grid_html(legacy, "bank", 0, "Gamma", "", old)
    check("it borrows the record's own arrival time", "updated 3d ago" in legacy_grid)

    print("== a real 1058-slot layout with no tab boundaries (what the client actually sends)")
    big = {"player_username": "Gamma",
           "items": {"bank": [{"item_id": 561, "quantity": 1}],
                     "inventory": [{"item_id": 995, "quantity": 500}],
                     "rune_pouch": [{"item_id": 563, "quantity": 100}]},
           "layout": {"bank": [{"slot": s, "item_id": 1000 + (s % 7), "quantity": 1,
                                "placeholder": False} for s in range(1058)]},
           "tabs": {"bank": []}}
    page0 = app._bank_grid_html(big, "bank", 0, "Gamma", "", big["items"])
    check("one page is 48 cells, not 1058", page0.count('class="bcell') == 48,
          str(page0.count('class="bcell')))
    check("and it says which slots these are", "slots 1&ndash;48 of 1058" in page0)
    check("with a next link", "bankpage=1" in page0)
    check("but no prev on the first page", "&#8592; prev" not in page0)
    page1 = app._bank_grid_html(big, "bank", 0, "Gamma", "", big["items"], 1)
    check("page 2 covers the next 48", "slots 49&ndash;96 of 1058" in page1)
    check("and offers both ways", "&#8592; prev" in page1 and "bankpage=2" in page1)

    print("== the pouch is not drawn as the bank (this was the 'all the same' bug)")
    labels = app._bank_tab_labels(big, "bank")
    check("the bank is the first tab, not the pouch", labels[0] == "bank", str(labels))
    pouch_tab = labels.index("rune_pouch")
    pouch = app._bank_grid_html(big, "bank", pouch_tab, "Gamma", "", big["items"])
    check("pouch shows its own single stack", pouch.count('class="bcell') == 1,
          str(pouch.count('class="bcell')))
    check("and not the bank arrangement", "slots 1&ndash;48 of 1058" not in pouch)
    inv_tab = labels.index("inventory")
    inv = app._bank_grid_html(big, "bank", inv_tab, "Gamma", "", big["items"])
    check("inventory shows its own single stack", inv.count('class="bcell') == 1)

    print("== the player filter is honoured (it was accepted and ignored)")
    state = {"bank::Alpha": {"payload": big}, "bank::Beta": {"payload": big}}
    only_alpha = app._bank_section(state, only_player="Alpha")
    check("Alpha appears", "Alpha" in only_alpha)
    check("Beta does not", "Beta" not in only_alpha)
    check("and the links keep the player", "player=Alpha" in only_alpha)

    print("== a payload with no arrangement still renders (older data)")
    old = {"player_username": "Delta", "items": {"bank": [{"item_id": 561, "quantity": 9}]}}
    old_grid = app._bank_grid_html(old, "bank", 0, "Delta", "1 stack")
    check("falls back to the item list", "/icons/561.png" in old_grid)
    check("labelled by container", "bank" in old_grid.lower())
    tabs_old = app._bank_tab_strip(old, "bank", 0)
    check("one tab per container when there are no boundaries", "rune" not in tabs_old)

    print("== the strip names the containers when the client sent no tabs")
    strip = app._bank_tab_strip(without, "bank", 0)
    check("bank and rune pouch both appear", "bank" in strip and "rune pouch" in strip)

    print()
    if failures:
        print("FAILED: %d check(s): %s" % (len(failures), ", ".join(failures)))
        return 1
    print("all bank-grid checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
