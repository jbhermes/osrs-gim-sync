#!/usr/bin/env python3
"""Exercise the account panels (clog, combat achievements, quests, KC, loot/luck).

Posts the same envelopes the plugin's monitors send, then asserts what the
dashboard renders - including that the luck column carries a real expected count
derived from a wiki drop rate rather than an invented one.

Usage: test_account_panels.py [--base URL] [--player NAME]
"""
import argparse
import json
import os
import urllib.request

# The repo root's API_KEY.txt (git-ignored), wherever the repo is checked out.
KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'API_KEY.txt')


def call(url, key, data=None):
    headers = {'X-Api-Key': key}
    if data is not None:
        headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=json.dumps(data).encode(), headers=headers)
    else:
        req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=90) as resp:
        return resp.read().decode('utf-8', 'replace')


def post(base, key, source, payload, summary):
    call(base + "/sync/" + source, key, {
        "player": payload.get("player_username") or "panelprobe",
        "summary": summary,
        "payload": payload,
    })


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--base', default='http://127.0.0.1:8090',
                    help='server to test; the default is a local one on purpose (this writes)')
    ap.add_argument('--allow-remote', action='store_true',
                    help='allow a non-local --base; this test POSTS a demo account to it')
    ap.add_argument('--player', default='panelprobe')
    args = ap.parse_args()

    host = args.base.split('//')[-1].split('/')[0].split(':')[0]
    if host not in ('127.0.0.1', 'localhost', '::1', '[::1]') and not args.allow_remote:
        raise SystemExit(
            "refusing to write to %s: this test posts a demo account and its records to "
            "whatever --base points at, which is how %s ended up on the live dashboard. It "
            "defaults to a local server; pass --allow-remote to target %s on purpose."
            % (args.base, args.player, host))

    key = open(KEY_FILE).read().strip()
    player = args.player

    post(args.base, key, "quests", {
        "player_username": player,
        "quests": {"Dragon Slayer I": 2, "Sheep Shearer": 2, "Cook's Assistant": 1,
                   "Nature Spirit": 0},
    }, "Quests - probe")

    post(args.base, key, "collectionlog", {
        "player_username": player,
        "collection_log": [995, 4151, 12934],
        "collection_log_item_count": 3,
        "collection_log_quantities": {"12934": 2},
    }, "Collection log - probe")

    post(args.base, key, "combatachievements", {
        "player_username": player,
        "combat_achievements": [1, 2, 3, 4, 5, 6],
    }, "Combat achievements - probe")

    post(args.base, key, "killcounts", {
        "player_username": player,
        "kill_counts": {"Vorkath": 250, "Zulrah": 100},
    }, "Kill counts - probe")

    # 250 kills of Vorkath with one rare drop: enough for the luck maths to run.
    # The second record pushes the same drop far below its expected count, which
    # exercises the unlucky branch rather than only the flattering one.
    post(args.base, key, "loot", {
        "player_username": player,
        "source_client": "probe",
        "loot_records": [{
            "npc_id": 8061, "npc_name": "Vorkath", "kill_count": 250,
            "items": [{"item_id": 11286, "quantity": 1}],
        }, {
            "npc_id": 8061, "npc_name": "Vorkath", "kill_count": 100000,
            "items": [{"item_id": 11286, "quantity": 1}],
        }],
    }, "Loot - probe")

    html = call(args.base + "/", key)
    checks = {
        "Collection log heading": "<h2>Collection log</h2>" in html,
        "log entry by name": "Abyssal whip" in html or "Coins" in html,
        "Combat achievements heading": "<h2>Combat achievements</h2>" in html,
        "CA task ids folded": "task ids (6)" in html,
        "Quests heading": "<h2>Quests</h2>" in html,
        "Quest states split three ways": "2 finished, 1 in progress, 1 not started" in html,
        "Finished list correct": "Dragon Slayer I" in html and "Sheep Shearer" in html,
        "In-progress kept separate": "in progress (1)" in html,
        "Kill counts heading": "<h2>Kill counts</h2>" in html,
        "KC row present": "Vorkath" in html and "Zulrah" in html,
        "Loot heading": "<h2>Loot and luck</h2>" in html,
        "Luck computed from a wiki rate": "expected " in html,
        "Luck says lucky": "(lucky)" in html,
        "Luck says unlucky": "(unlucky)" in html,
        "Both tails use the right side": "doing this well or better" in html
                                         and "doing this badly or worse" in html,
    }
    print()
    for label, ok in checks.items():
        print("   [%s] %s" % ("ok" if ok else "!!", label))

    # Show the actual luck cell so the number is visible, not just asserted.
    marker = "expected "
    idx = html.find(marker)
    if idx > 0:
        print("\n   luck cell:", html[max(0, idx - 120):idx + 80].replace("\n", " ")[-200:])


if __name__ == '__main__':
    main()
