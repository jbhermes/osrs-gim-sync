# GIM Sync — development

GIM Sync is a RuneLite plugin for Group Ironmen that uploads the group's shared state to a
server **you** run. It is a fork of the Mystix plugin (BSD-2-Clause) with the hosted backend
replaced by the self-hosted receiver in the repository's `server/` folder. There is no companion app — the receiver's
dashboard is the companion.

For using the plugin and configuring the server, see the [README](README.md).

## Source layout

```
src/main/java/com/gimsync/
  GimSyncPlugin.java        plugin entry point: wires the monitors, start/stop lifecycle
  GimSyncConfig.java        the whole settings UI (two sections: server, what to sync)
  SourceSyncer.java         shared upload path: guard, retry, one request per source
  SyncGuard.java            suppresses duplicate sends when nothing changed
  GameModeUtil.java         account-type detection (GIM vs iron vs main)
  DiarySyncTrigger.java     triggers a resync on relevant events
  api/GimSyncApiClient.java HTTP client: POST <base>/sync/<source> with X-Api-Key
  model/*.java              the JSON payloads, one class per source

  Monitors — one per source, all event-driven:
    BankMemoryMonitor         bank + inventory + gear snapshots
    VaultMonitor              seed vault / group storage
    PotionStorageMonitor      potion storage
    RunePouchMonitor          rune pouch
    PlankSackMonitor          plank sack
    StorageItemMonitor        generic storage ledger shared by the above
    StorageItemLedger         the ledger implementation
    StorageItemSpec           what a storage's contents look like
    BankDepositLedger         bank deposit tracking
    TimerMonitor              farming + bird house timers
    SlayerMonitor             task, points, streak, task transitions
    KingdomMonitor            Managing Miscellania
    QuestMonitor              quest states
    CollectionLogMonitor      collection log
    CombatAchievementMonitor  combat achievements
    KillCountMonitor          boss kill counts
    LootMonitor               loot tracker + individual drops
    NotableLootFlusher        batches notable drops before sending
    LocationMonitor           tile/world, drives the group map
    PlayerSkillsMonitor       levels + xp
    YamaDamageTracker         damage tracking for the Yama encounter

  runelite/farming/         vendored from RuneLite's time-tracking plugin (CompostTracker,
                            FarmingTracker, FarmingWorld, PatchImplementation)
```

Two notes before moving anything:

- The nine storage classes (BankMemoryMonitor, VaultMonitor, PotionStorageMonitor,
  RunePouchMonitor, PlankSackMonitor, StorageItemMonitor/Ledger/Spec, BankDepositLedger) are
  the obvious `com.gimsync.storage` subpackage. It has not been done because it is a pure move
  that wants a compile to prove — do it in one commit with no other changes.
- `runelite/farming/*` is ~4,300 of the plugin's ~14,100 lines and is upstream's code. Do not
  restyle it.

## Building

Requires JDK 17:

```bash
./gradlew build
```

The plugin jar lands in `build/libs/gim-sync-1.0-SNAPSHOT.jar`; the test suite runs as part of
`build`. The farming classes are already vendored under `runelite/farming/`, so the old
copy-from-upstream step (`scripts/update.js`) is only needed when re-syncing them with a
RuneLite release.

## Distribution (sending the plugin to someone else)

Sideloading is the only way to run this outside a Plugin Hub release:

1. Send them `build/libs/gim-sync-1.0-SNAPSHOT.jar`.
2. They put it in `%USERPROFILE%\.runelite\sideloaded-plugins\` (Windows) or
   `~/.runelite/sideloaded-plugins/` (Linux/macOS), creating the folder if needed.
3. **They must launch RuneLite in developer mode.** A normal Jagex Launcher start can never
   load sideloaded plugins: RuneLite computes
   `developerMode = args contain --developer-mode AND no launcher version is set`, and
   `RuneLite.exe` sets a launcher version itself, so the flag arrives and is ignored. Start the
   client class directly instead (a small launcher script that runs `net.runelite.client.RuneLite`
   with `--developer-mode` does it).
4. GIM Sync then appears in the plugin list; configure it under **Configuration → GIM Sync**.

## Running locally

```bash
./gradlew run
```

### Jagex accounts

If you use a Jagex account and can't log in when running from the IDE, allow credential storage
first. See [Using Jagex Accounts](https://github.com/runelite/runelite/wiki/Using-Jagex-Accounts):

1. Run RuneLite with `--configure` (macOS:
   `/Applications/RuneLite.app/Contents/MacOS/RuneLite --configure`)
2. Add `--insecure-write-credentials` to **Client arguments**
3. Save, then launch RuneLite via the Jagex launcher once so it writes credentials to
   `~/.runelite/credentials.properties`
4. After that, running from the IDE will use the saved credentials

## Releasing to the Plugin Hub

The hub lists the plugin through a marker file, `plugins/gim-sync`, in
[runelite/plugin-hub](https://github.com/runelite/plugin-hub). It names this repository and
one commit of it:

```
repository=https://github.com/<owner>/<repo>.git
commit=<full commit hash>
authors=<GitHub usernames, comma-separated>
warning=<shown before install: what the plugin sends, and to whom>
```

The `warning=` text is the API URL setting's `warning` in `GimSyncConfig`, on one line. Keep
the two saying the same thing.

To release: push the change here, then open a pull request on `runelite/plugin-hub` that changes
only `commit=` to the new commit. The hub builds that commit, so it must be in a public
repository when the pull request is opened.

Unlike Mystix, this fork sends **no version header**: there is no `PLUGIN_VERSION` and no
`X-Mystix-Plugin-Version`, so the server cannot tell releases apart and does not try to.

## Later

- A **status panel** in the client. Today the plugin shows itself only in its config, the
  collection log's GIM Sync button and the world-map overlay; a small sidebar panel (last
  upload per source, configured URL, auth result) is what users will ask for first.
- The storage-class subpackage move described above.
