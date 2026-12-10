#!/usr/bin/env python3
"""Exercise the group-map feature end to end against the live receiver.

Posts three fake members' positions the way the plugin does, then asserts what
the API and the rendered dashboard actually say. Run again with --age to make
one member stale and check the greyed-out path.

Usage: test_group_map.py [--base URL] [--age]
"""
import argparse
import json
import os
import urllib.request

# The repo root's API_KEY.txt (git-ignored), wherever the repo is checked out.
KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'API_KEY.txt')

# Spread across three regions so the map's zoom/base-map choice gets exercised.
MEMBERS = [
    ("VarrockVic", 3213, 3424, 0, "banking"),
    ("LumbridgeLarry", 3222, 3219, 0, "killing cows"),
    ("FaladorFay", 2965, 3379, 0, "smithing"),
]


def call(url, key, data=None):
    headers = {'X-Api-Key': key}
    if data is not None:
        headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=json.dumps(data).encode(), headers=headers)
    else:
        req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read().decode('utf-8', 'replace')
    return body


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--base', default='http://127.0.0.1:8090',
                    help='server to test; the default is a local one on purpose (this writes)')
    ap.add_argument('--allow-remote', action='store_true',
                    help='allow a non-local --base; this test POSTS demo members to it')
    ap.add_argument('--age', action='store_true',
                    help='only check rendering (assumes a record was aged out)')
    args = ap.parse_args()

    host = args.base.split('//')[-1].split('/')[0].split(':')[0]
    if host not in ('127.0.0.1', 'localhost', '::1', '[::1]') and not args.allow_remote:
        raise SystemExit(
            "refusing to write to %s: this test posts demo members and writes state to "
            "whatever --base points at. It defaults to a local server. Pass --allow-remote "
            "to target %s on purpose, and clean up afterwards." % (args.base, host))

    key = open(KEY_FILE).read().strip()

    if not args.age:
        for name, x, y, plane, activity in MEMBERS:
            envelope = {
                "player": name,
                "summary": "Location - %d,%d plane %d" % (x, y, plane),
                "payload": {"x": x, "y": y, "plane": plane, "world": 301,
                            "activity": activity, "player_username": name},
            }
            call(args.base + "/sync/location", key, envelope)
            print("posted %-16s -> %d,%d" % (name, x, y))

    members = json.loads(call(args.base + "/api/members", key))
    print("\n/api/members: count=%s live=%s ttl=%ss"
          % (members["count"], members["live"], members["live_ttl_seconds"]))
    for m in members["members"]:
        print("   %-16s %s,%s plane %s  live=%s  age=%.0fs  activity=%s"
              % (m["name"], m["location"]["x"], m["location"]["y"], m["location"]["plane"],
                 m["live"], m["age"] if m["age"] is not None else -1, m["activity"]))

    html = call(args.base + "/", key)
    checks = {
        "Group map heading": "<h2>Group map</h2>" in html,
        "member table row": "LumbridgeLarry" in html,
        "map tiles": "mtile" in html,
        "member dots": "mdot" in html,
        "stale styling": "mdot stale" in html,
        "tile URL served": "maps.runescape.wiki" in html,
    }
    print()
    for label, ok in checks.items():
        print("   [%s] %s" % ("ok" if ok else "--", label))
    print("   dots=%d  stale dots=%d  tiles=%d"
          % (html.count('class="mdot"'), html.count('class="mdot stale"'), html.count('class="mtile"')))


if __name__ == '__main__':
    main()
