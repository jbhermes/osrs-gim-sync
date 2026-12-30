package com.gimsync;

import com.google.gson.Gson;
import com.gimsync.api.GimSyncApiClient;
import com.gimsync.model.CollectionLogSyncPayload;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.function.BiConsumer;
import java.util.TreeMap;
import javax.inject.Inject;
import javax.inject.Singleton;
import lombok.extern.slf4j.Slf4j;
import net.runelite.api.ChatMessageType;
import net.runelite.api.Client;
import net.runelite.api.GameState;
import net.runelite.api.MenuAction;
import net.runelite.api.events.GameStateChanged;
import net.runelite.api.events.GameTick;
import net.runelite.api.events.ScriptPreFired;
import net.runelite.api.events.ScriptPostFired;
import net.runelite.api.gameval.InterfaceID;
import net.runelite.client.callback.ClientThread;
import net.runelite.client.eventbus.Subscribe;

/**
 * Monitors the player's Collection Log and syncs obtained items to the sync server.
 *
 * <p>Since the 2023 collection log rework, obtained items are only materialised
 * when the collection log draws them: there is no clean login-time read, and browsing
 * a single page does not fire {@link #DRAW_SCRIPT}. Searching does: the log's search
 * lists every obtained item, firing the draw script once each, with the item id and
 * its obtained quantity on the argument stack (args[1] and args[2]).
 *
 * <p>So, like WikiSync, we put a "GIM Sync" button in the log ({@link CollectionLogSyncButton}).
 * Clicking it opens the in-log search and runs it ({@link #SEARCH_SCRIPT}); nothing
 * does that without the click. RuneLite's maintainers allow this one menuAction.
 * The player clicking the log's own Search button works the same way, since capture
 * listens from login. A final deduped sync runs on logout.
 */
@Slf4j
@Singleton
public class CollectionLogMonitor {
	// Fired once the collection log interface has been built/opened.
	private static final int SETUP_SCRIPT = 7797;
	// Fired once per obtained item as the collection log draws its list.
	private static final int DRAW_SCRIPT = 4100;
	// The in-log "search all" script; forces a full draw of every obtained item.
	private static final int SEARCH_SCRIPT = 2240;
	// Submit two ticks after the last draw script fires (lets the burst settle).
	private static final int SYNC_DELAY_TICKS = 2;

	private final Client client;
	private final ClientThread clientThread;
	private final GimSyncConfig config;
	private final GimSyncApiClient apiClient;
	private final Gson gson;
	private final CollectionLogSyncButton syncButton;

	// Obtained item id -> its in-game obtained quantity, captured from the draw
	// script (args[1] = item id, args[2] = quantity).
	private final Map<Integer, Integer> obtainedQuantityByItemId = new HashMap<>();
	private GameState previousGameState = GameState.UNKNOWN;
	private boolean captureActive;
	private int tickScriptFired = -1;
	private String lastSyncJson;

	@Inject
	public CollectionLogMonitor(
			Client client,
			ClientThread clientThread,
			GimSyncConfig config,
			GimSyncApiClient apiClient,
			Gson gson,
			CollectionLogSyncButton syncButton) {
		this.client = client;
		this.clientThread = clientThread;
		this.config = config;
		this.apiClient = apiClient;
		this.gson = gson;
		this.syncButton = syncButton;
	}

	/** Invoked after each upload so roadmap progress can be re-read; set by the plugin. */
	private volatile Runnable syncedListener;

	public void setSyncedListener(Runnable listener) {
		this.syncedListener = listener;
	}

	private void notifySynced() {
		Runnable listener = syncedListener;
		if (listener != null) {
			listener.run();
		}
	}

	/** Receives (item id, quantity) for newly obtained collection log items; set by the plugin. */
	private volatile BiConsumer<Integer, Integer> obtainedListener;

	public void setObtainedListener(BiConsumer<Integer, Integer> listener) {
		this.obtainedListener = listener;
	}

	public void stop() {
		resetSessionState();
		previousGameState = GameState.UNKNOWN;
		lastSyncJson = null;
		clientThread.invokeLater(syncButton::remove);
	}

	/**
	 * Re-pushes the currently captured collection log on the client thread. Used
	 * by the roadmap panel's "Sync &amp; refresh". A no-op until the log has been
	 * opened at least once this session (nothing is captured before then).
	 */
	public void forceSync() {
		clientThread.invokeLater(() -> {
			lastSyncJson = null;
			syncCollectionLog();
		});
	}

	@Subscribe
	public void onGameStateChanged(GameStateChanged event) {
		GameState state = event.getGameState();
		switch (state) {
			case LOGGED_IN:
				if (previousGameState != GameState.LOGGED_IN) {
					// Fresh login: capture from now so real-time unlocks are caught
					// even before the player opens their log.
					resetSessionState();
					captureActive = true;
				}
				break;
			case HOPPING:
			case LOGGING_IN:
			case CONNECTION_LOST:
				// Clear per-account state; the next login re-enumerates on log open.
				resetSessionState();
				break;
			default:
				if (previousGameState == GameState.LOGGED_IN) {
					// Logging out: flush whatever we captured, then reset.
					syncCollectionLog();
					resetSessionState();
				}
				break;
		}
		previousGameState = state;
	}

	/**
	 * The collection log interface just finished setup: add the GIM Sync button. Later on
	 * the client thread, so it lands after other plugins' buttons (WikiSync deletes and
	 * re-adds its own here, taking ours with it).
	 */
	@Subscribe
	public void onScriptPostFired(ScriptPostFired event) {
		if (event.getScriptId() != SETUP_SCRIPT) {
			return;
		}
		if (!config.syncCollectionLog() || !SyncGuard.hasServer(config)) {
			return;
		}
		clientThread.invokeLater(() -> syncButton.add(this::onSyncButtonClicked));
	}

	/**
	 * Each obtained item the collection log draws fires this script with the item id
	 * (args[1]) and its obtained quantity (args[2]) on the argument stack. Captures
	 * both the full-read burst and single-item real-time unlocks.
	 */
	@Subscribe
	public void onScriptPreFired(ScriptPreFired event) {
		if (event.getScriptId() != DRAW_SCRIPT || !captureActive) {
			return;
		}
		Object[] args = event.getScriptEvent().getArguments();
		if (args == null || args.length < 2 || !(args[1] instanceof Integer)) {
			return;
		}
		int itemId = (Integer) args[1];
		int quantity = args.length > 2 && args[2] instanceof Integer ? (Integer) args[2] : 0;
		Integer previous = obtainedQuantityByItemId.put(itemId, quantity);
		BiConsumer<Integer, Integer> listener = obtainedListener;
		if (listener != null && quantity > 0 && (previous == null || quantity > previous)) {
			listener.accept(itemId, quantity);
		}
		tickScriptFired = client.getTickCount();
	}

	/**
	 * Submit shortly after the last draw-script fire so the whole burst is captured
	 * in one payload (mirrors WikiSync's two-tick settle).
	 */
	@Subscribe
	public void onGameTick(GameTick event) {
		if (tickScriptFired == -1 || tickScriptFired + SYNC_DELAY_TICKS > client.getTickCount()) {
			return;
		}
		tickScriptFired = -1;
		syncCollectionLog();
	}

	/**
	 * The player clicked the GIM Sync button: open the in-log search and run it, which
	 * draws every obtained item. Runs on the client thread (a widget listener).
	 */
	private void onSyncButtonClicked() {
		captureActive = true;
		lastSyncJson = null;   // send even if nothing changed, so the click visibly syncs
		client.menuAction(-1, InterfaceID.Collection.SEARCH_TOGGLE, MenuAction.CC_OP, 1, -1, "Search", null);
		client.runScript(SEARCH_SCRIPT);
		client.addChatMessage(ChatMessageType.CONSOLE, "GIM Sync",
				"Sending your collection log to your GIM Sync server...", "GIM Sync");
	}

	private void syncCollectionLog() {
		if (!config.syncCollectionLog() || !SyncGuard.hasServer(config)) {
			return;
		}
		if (GameModeUtil.isSpecialGameMode(client)) {
			return;
		}
		String playerUsername = SyncGuard.getPlayerUsername(client);
		if (playerUsername == null || obtainedQuantityByItemId.isEmpty()) {
			return;
		}

		List<Integer> sortedIds = new ArrayList<>(obtainedQuantityByItemId.keySet());
		Collections.sort(sortedIds);
		// TreeMap gives a stable JSON key order so the dedup check is reliable.
		Map<Integer, Integer> quantities = new TreeMap<>(obtainedQuantityByItemId);
		CollectionLogSyncPayload payload =
				new CollectionLogSyncPayload(playerUsername, sortedIds, quantities);
		String json = payload.toJson(gson);

		if (json.equals(lastSyncJson)) {
			log.debug("Collection log unchanged, skipping sync");
			return;
		}
		lastSyncJson = json;
		log.debug("Syncing {} collection log items for player: {}", sortedIds.size(), playerUsername);
		apiClient.sendCollectionLogSync(payload);
		notifySynced();
	}

	private void resetSessionState() {
		obtainedQuantityByItemId.clear();
		captureActive = false;
		tickScriptFired = -1;
	}

	/**
	 * Forced re-send, called by the plugin's refresh timer. The normal path is
	 * event-driven; this exists so a missed event cannot leave the server stale.
	 */
	public void resync()
	{
		syncCollectionLog();
	}
}
