package com.gimsync;

import com.google.gson.Gson;
import com.google.gson.JsonArray;
import com.google.gson.JsonObject;
import com.gimsync.api.GimSyncApiClient;
import com.gimsync.model.LootDropPayload;
import com.gimsync.model.LootSyncPayload;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.time.Instant;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.TimeUnit;
import java.util.function.IntUnaryOperator;
import javax.inject.Inject;
import javax.inject.Singleton;
import lombok.extern.slf4j.Slf4j;
import net.runelite.api.Client;
import net.runelite.api.GameState;
import net.runelite.api.Hitsplat;
import net.runelite.api.HitsplatID;
import net.runelite.api.ItemComposition;
import net.runelite.api.NPC;
import net.runelite.api.WorldView;
import net.runelite.api.events.GameStateChanged;
import net.runelite.api.events.HitsplatApplied;
import net.runelite.api.events.NpcSpawned;
import net.runelite.api.events.VarbitChanged;
import net.runelite.client.callback.ClientThread;
import net.runelite.client.config.ConfigManager;
import net.runelite.client.eventbus.Subscribe;
import net.runelite.client.game.ItemManager;
import net.runelite.client.game.ItemStack;
import net.runelite.client.events.NpcLootReceived;
import net.runelite.client.plugins.loottracker.LootReceived;
import net.runelite.http.api.loottracker.LootRecordType;

@Slf4j
@Singleton
public class LootMonitor
{
	private static final int PROFILE_SYNC_DELAY_SECONDS = 5;
	private static final int FLUSH_INTERVAL_SECONDS = 180;
	private static final String LOOT_TRACKER_CONFIG_GROUP = "loottracker";
	private static final String LOOT_TRACKER_DROPS_PREFIX = "drops_";
	private static final String LAST_SYNC_HASH_KEY = "lootSyncHash";
	/**
	 * Moons defeated since the Lunar Chest was last opened, whose reward grows with each; whether the
	 * purple sarcophagus is lit in the Tombs of Amascut vault; and the Chambers of Xeric team's points,
	 * party size and Challenge Mode flag.
	 */
	private static final Map<String, int[]> CONTEXT_VARBITS = Map.of(
		"Lunar Chest", new int[]{9858, 9859, 9860},
		"Tombs of Amascut", new int[]{14373},
		"Chambers of Xeric", new int[]{5431, 5424, 6385});
	/** Personal raid points at the end of a Tombs of Amascut or Chambers of Xeric raid, which the game later resets to 0. */
	private static final Map<String, int[]> CONTEXT_VARPS = Map.of(
		"Tombs of Amascut", new int[]{3606},
		"Chambers of Xeric", new int[]{4609});
	/** A reward can reset these on the same tick it loads (the Lunar Chest's moons do), so a value cleared this recently still counts. */
	private static final int CONTEXT_VARBIT_GRACE_TICKS = 5;

	private final Client client;
	private final GimSyncConfig config;
	private final GimSyncApiClient apiClient;
	private final ScheduledExecutorService executorService;
	private final ClientThread clientThread;
	private final ConfigManager configManager;
	private final ItemManager itemManager;
	private final Gson gson;

	private GameState previousGameState = GameState.UNKNOWN;
	/** Persistent client identifier unique to this RuneLite installation. */
	private String clientId;
	/** Tracks cumulative kill counts per NPC name for the current session. */
	private final Map<String, Integer> sessionKillCounts = new LinkedHashMap<>();
	/** Queued loot drops waiting to be flushed to the API. */
	private final List<LootDropPayload> pendingDrops = new ArrayList<>();
	/** Caches NPC name -> NPC ID from NpcLootReceived events (fires before LootReceived). */
	private final Map<String, Integer> recentNpcIds = new LinkedHashMap<>();
	/** Current value of each context varbit and varp, and its last non-zero value with the tick it was cleared. */
	private final Map<Integer, Integer> contextVarbitValues = new HashMap<>();
	private final Map<Integer, int[]> clearedContextVarbits = new HashMap<>();
	private final Map<Integer, Integer> contextVarpValues = new HashMap<>();
	private final Map<Integer, int[]> clearedContextVarps = new HashMap<>();
	private final YamaDamageTracker yamaDamage = new YamaDamageTracker();
	private ScheduledFuture<?> flushTask;
	/** Uploads a notable drop right away instead of waiting for the next timed flush. */
	private final NotableLootFlusher notableFlusher;
	/** MD5 hash of the last successfully synced loot data, used to skip redundant syncs. */
	private String lastSyncHash;

	/**
	 * Set by {@link #forceSync()}: the next sync sends even if the records match the hash
	 * saved in the profile config. Clearing {@code lastSyncHash} alone was not enough,
	 * because syncLoot reloads the saved hash whenever the in-memory one is null.
	 */
	private volatile boolean forceNext;

	@Inject
	public LootMonitor(
		Client client,
		GimSyncConfig config,
		GimSyncApiClient apiClient,
		ScheduledExecutorService executorService,
		ClientThread clientThread,
		ConfigManager configManager,
		ItemManager itemManager,
		Gson gson)
	{
		this.client = client;
		this.config = config;
		this.apiClient = apiClient;
		this.executorService = executorService;
		this.clientThread = clientThread;
		this.configManager = configManager;
		this.itemManager = itemManager;
		this.gson = gson;
		this.notableFlusher = new NotableLootFlusher(executorService, this::flushDrops);
	}

	public void start()
	{
		// Read or generate a persistent client ID (per-machine, not per RS profile).
		clientId = configManager.getConfiguration("gimsync", "clientId");
		if (clientId == null || clientId.isEmpty())
		{
			clientId = UUID.randomUUID().toString();
			configManager.setConfiguration("gimsync", "clientId", clientId);
		}

		flushTask = executorService.scheduleAtFixedRate(
			this::flushDrops, FLUSH_INTERVAL_SECONDS, FLUSH_INTERVAL_SECONDS, TimeUnit.SECONDS);
	}

	/** Invoked after each upload so roadmap progress can be re-read; set by the plugin. */
	private volatile Runnable syncedListener;

	public void setSyncedListener(Runnable listener)
	{
		this.syncedListener = listener;
	}

	private void notifySynced()
	{
		Runnable listener = syncedListener;
		if (listener != null)
		{
			listener.run();
		}
	}

	/** Receives every loot drop the monitor queues for upload (set by the plugin). */
	public interface DropListener
	{
		void onDrop(int npcId, String npcName, int kills, List<LootSyncPayload.LootItem> items);
	}

	private volatile DropListener dropListener;

	public void setDropListener(DropListener listener)
	{
		this.dropListener = listener;
	}

	/**
	 * Flushes queued drops on the background executor right away (a roadmap goal
	 * just completed locally and the server should hear about it promptly).
	 */
	public void flushDropsNow()
	{
		executorService.execute(this::flushDrops);
	}

	public void stop()
	{
		if (flushTask != null)
		{
			flushTask.cancel(false);
			flushTask = null;
		}
		notableFlusher.cancel();
		flushDrops();
		previousGameState = GameState.UNKNOWN;
		sessionKillCounts.clear();
		recentNpcIds.clear();
		yamaDamage.reset();
		lastSyncHash = null;
	}

	/**
	 * Re-runs the loot sync immediately on the background executor, forcing a
	 * resend by clearing the change-detection hash. Used by the roadmap panel's
	 * "Sync &amp; refresh" button.
	 */
	public void forceSync()
	{
		executorService.execute(() ->
		{
			lastSyncHash = null;
			forceNext = true;
			syncLoot();
		});
	}

	@Subscribe
	public void onGameStateChanged(GameStateChanged event)
	{
		GameState newState = event.getGameState();

		if (newState == GameState.LOGGED_IN && previousGameState != GameState.LOGGED_IN)
		{
			log.debug("Player logged in, waiting for RS profile before loot sync");
			// Use clientThread.invokeLater to poll each tick until the RS profile
			// key is available. Returns false to retry, true when done.
			clientThread.invokeLater(() ->
			{
				if (client.getGameState().getState() < GameState.LOGGED_IN.getState())
				{
					// Logged out before profile loaded — abort
					return true;
				}
				String profileKey = configManager.getRSProfileKey();
				if (profileKey == null)
				{
					return false; // not ready yet, retry next tick
				}
				log.debug("RS profile ready ({}), scheduling loot sync in {}s", profileKey, PROFILE_SYNC_DELAY_SECONDS);
				executorService.schedule(this::syncLoot, PROFILE_SYNC_DELAY_SECONDS, TimeUnit.SECONDS);
				return true;
			});
		}
		else if (previousGameState == GameState.LOGGED_IN && newState != GameState.LOGGED_IN)
		{
			log.debug("Player logged out, flushing pending drops and syncing loot");
			yamaDamage.reset();
			flushDrops();
			syncLoot();
		}

		previousGameState = newState;
	}

	/**
	 * Handles loot drops from the RuneLite loot tracker plugin.
	 * LootReceived fires after the loot tracker processes a kill, providing
	 * the NPC name, kill count (amount), items, and NPC metadata with the ID.
	 */
	@Subscribe
	public void onNpcLootReceived(NpcLootReceived event)
	{
		NPC npc = event.getNpc();
		if (npc != null && npc.getName() != null)
		{
			recentNpcIds.put(npc.getName(), npc.getId());
		}
	}

	@Subscribe
	public void onNpcSpawned(NpcSpawned event)
	{
		yamaDamage.onNpcSpawned(event.getNpc().getName(), client.getTickCount());
	}

	@Subscribe
	public void onHitsplatApplied(HitsplatApplied event)
	{
		if (!(event.getActor() instanceof NPC))
		{
			return;
		}
		Hitsplat hitsplat = event.getHitsplat();
		yamaDamage.onHitsplat(event.getActor().getName(), hitsplat.getAmount(),
			hitsplat.getHitsplatType() == HitsplatID.HEAL, hitsplat.isMine(), hitsplat.isOthers(),
			this::playersInScene, client.getTickCount());
	}

	private int playersInScene()
	{
		WorldView view = client.getTopLevelWorldView();
		return view == null ? 0 : (int) view.players().stream().count();
	}

	@Subscribe
	public void onVarbitChanged(VarbitChanged event)
	{
		boolean varp = event.getVarbitId() == -1;
		int id = varp ? event.getVarpId() : event.getVarbitId();
		if (!isContextId(varp ? CONTEXT_VARPS : CONTEXT_VARBITS, id))
		{
			return;
		}
		Integer previous = (varp ? contextVarpValues : contextVarbitValues).put(id, event.getValue());
		if (event.getValue() == 0 && previous != null && previous != 0)
		{
			(varp ? clearedContextVarps : clearedContextVarbits).put(id, new int[]{previous, client.getTickCount()});
		}
	}

	private static boolean isContextId(Map<String, int[]> table, int contextId)
	{
		for (int[] ids : table.values())
		{
			for (int id : ids)
			{
				if (id == contextId)
				{
					return true;
				}
			}
		}
		return false;
	}

	private int contextVarbitValue(int varbit)
	{
		return heldVarbitValue(client.getVarbitValue(varbit), clearedContextVarbits.get(varbit), client.getTickCount());
	}

	private int contextVarpValue(int varp)
	{
		return heldVarbitValue(client.getVarpValue(varp), clearedContextVarps.get(varp), client.getTickCount());
	}

	/** The current value, or the value cleared within the grace ticks ({value, tick}) when it reads 0 now. */
	static int heldVarbitValue(int current, int[] cleared, int tick)
	{
		if (current == 0 && cleared != null && tick - cleared[1] <= CONTEXT_VARBIT_GRACE_TICKS)
		{
			return cleared[0];
		}
		return current;
	}

	/** Adds {"<id>": value} under the key for each id read, when the source has any. */
	static void putContextValues(Map<String, Object> context, String key, int[] ids, IntUnaryOperator read)
	{
		if (ids == null)
		{
			return;
		}
		Map<String, Integer> values = new LinkedHashMap<>();
		for (int id : ids)
		{
			values.put(String.valueOf(id), read.applyAsInt(id));
		}
		context.put(key, values);
	}

	@Subscribe
	public void onLootReceived(LootReceived event)
	{
		if (event.getType() != LootRecordType.NPC && event.getType() != LootRecordType.EVENT)
		{
			return;
		}
		Map<String, Object> yamaDamageDealt = YamaDamageTracker.YAMA.equals(event.getName()) ? yamaDamage.finish() : null;
		if (!config.syncLoot())
		{
			return;
		}
		if (!SyncGuard.hasServer(config))
		{
			return;
		}
		if (GameModeUtil.isSpecialGameMode(client))
		{
			return;
		}

		String playerUsername = SyncGuard.getPlayerUsername(client);
		if (playerUsername == null)
		{
			return;
		}

		String npcName = event.getName();

		// event.getAmount() is the number of kills in THIS event (always 1),
		// not cumulative KC. We track KC ourselves: seed from the loot tracker
		// config on first kill, then increment locally per kill.
		int killCount = sessionKillCounts.compute(npcName, (name, current) ->
		{
			if (current == null)
			{
				// First kill this session — seed from loot tracker config.
				// Config has the count BEFORE this kill, so add the event amount.
				return readCumulativeKillCount(name) + event.getAmount();
			}
			return current + event.getAmount();
		});

		// The metadata contains an NpcMetadata object with the NPC ID.
		// NpcMetadata is package-private, so we access it via reflection-free approach:
		// resolve from nearby loaded NPCs by name, or from metadata if castable.
		int npcId = resolveNpcIdFromEvent(event);

		List<LootSyncPayload.LootItem> items = new ArrayList<>();
		boolean notable = false;
		for (ItemStack itemStack : event.getItems())
		{
			int itemId = canonicalizeItemId(itemStack.getId());
			items.add(new LootSyncPayload.LootItem(itemId, itemStack.getQuantity()));
			notable = notable || isNotable(itemId, itemStack.getQuantity());
		}

		if (items.isEmpty())
		{
			return;
		}

		Map<String, Object> context = new LinkedHashMap<>();
		Object metadata = event.getMetadata();
		if (metadata instanceof Integer || metadata instanceof int[])
		{
			context.put("metadata", metadata);
		}
		putContextValues(context, "varbits", CONTEXT_VARBITS.get(npcName), this::contextVarbitValue);
		putContextValues(context, "varps", CONTEXT_VARPS.get(npcName), this::contextVarpValue);
		if (yamaDamageDealt != null)
		{
			context.put("yama", yamaDamageDealt);
		}

		String droppedAt = DateTimeFormatter.ISO_INSTANT.format(Instant.now().atOffset(ZoneOffset.UTC));
		LootDropPayload payload = new LootDropPayload(playerUsername, clientId, npcId, npcName, killCount, droppedAt, items,
			context.isEmpty() ? null : context);
		log.debug("Loot drop from {} (id={}, kc={}): {} items, context {} (queued)", npcName, npcId, killCount, items.size(), gson.toJson(context));

		synchronized (pendingDrops)
		{
			pendingDrops.add(payload);
		}
		DropListener listener = dropListener;
		if (listener != null)
		{
			listener.onDrop(npcId, npcName, event.getAmount(), items);
		}
		if (notable)
		{
			notableFlusher.request();
		}
	}

	private boolean isNotable(int itemId, int quantity)
	{
		ItemComposition comp = itemManager.getItemComposition(itemId);
		boolean tradeable = comp == null || comp.isTradeable();
		return NotableLootFlusher.isNotable(itemId, quantity, itemManager.getItemPrice(itemId), tradeable);
	}

	/**
	 * Flushes all queued loot drops to the API in a single batch request.
	 */
	private void flushDrops()
	{
		List<LootDropPayload> dropsToSend;
		synchronized (pendingDrops)
		{
			if (pendingDrops.isEmpty())
			{
				return;
			}
			dropsToSend = new ArrayList<>(pendingDrops);
			pendingDrops.clear();
		}

		log.debug("Flushing {} loot drops to API", dropsToSend.size());
		apiClient.sendLootDrops(dropsToSend);
		notifySynced();
	}

	/**
	 * Reads cumulative loot data from RuneLite's loot tracker config and syncs to the API.
	 */
	private void syncLoot()
	{
		if (!config.syncLoot())
		{
			return;
		}
		if (!SyncGuard.hasServer(config))
		{
			log.debug("Loot sync skipped: no App Key configured");
			return;
		}
		if (GameModeUtil.isSpecialGameMode(client))
		{
			log.debug("Loot sync skipped: special game mode detected");
			return;
		}

		String playerUsername = SyncGuard.getPlayerUsername(client);
		if (playerUsername == null)
		{
			log.warn("Loot sync skipped: could not get player username");
			return;
		}

		List<LootSyncPayload.LootRecord> lootRecords = canonicalized(readLootTrackerData());
		if (lootRecords.isEmpty())
		{
			log.debug("No loot tracker data to sync");
			return;
		}

		// The server is part of the hash: the saved hash lives in the character's profile
		// config, so without it a client pointed at a new (or restored) server would think
		// that server already had these records and never send them.
		String currentHash = computeLootHash(lootRecords) + "@" + config.apiBaseUrl().trim();
		boolean forced = forceNext;
		forceNext = false;

		// Lazily load persisted hash on first sync after start/restart
		if (lastSyncHash == null && !forced)
		{
			lastSyncHash = configManager.getRSProfileConfiguration("gimsync", LAST_SYNC_HASH_KEY);
		}

		if (!forced && currentHash.equals(lastSyncHash))
		{
			log.debug("Loot data unchanged, skipping sync ({} records)", lootRecords.size());
			return;
		}

		LootSyncPayload payload = new LootSyncPayload(playerUsername, clientId, lootRecords);
		log.debug("Syncing {} loot records for player: {}", lootRecords.size(), playerUsername);
		apiClient.sendLootSync(payload);
		notifySynced();

		lastSyncHash = currentHash;
		configManager.setRSProfileConfiguration("gimsync", LAST_SYNC_HASH_KEY, currentHash);
	}

	/**
	 * Computes an MD5 hash of the loot records for change detection.
	 * Records are sorted by NPC name to ensure deterministic ordering.
	 */
	private String computeLootHash(List<LootSyncPayload.LootRecord> records)
	{
		try
		{
			MessageDigest md = MessageDigest.getInstance("MD5");
			List<LootSyncPayload.LootRecord> sorted = new ArrayList<>(records);
			sorted.sort((a, b) -> a.getNpcName().compareTo(b.getNpcName()));
			for (LootSyncPayload.LootRecord record : sorted)
			{
				md.update(record.getNpcName().getBytes(java.nio.charset.StandardCharsets.UTF_8));
				md.update(intToBytes(record.getNpcId()));
				md.update(intToBytes(record.getKillCount()));
				for (LootSyncPayload.LootItem item : record.getItems())
				{
					md.update(intToBytes(item.getItemId()));
					md.update(intToBytes(item.getQuantity()));
				}
			}
			byte[] digest = md.digest();
			StringBuilder sb = new StringBuilder();
			for (byte b : digest)
			{
				sb.append(String.format("%02x", b & 0xff));
			}
			return sb.toString();
		}
		catch (NoSuchAlgorithmException e)
		{
			log.debug("MD5 not available, skipping hash-based dedup", e);
			return UUID.randomUUID().toString();
		}
	}

	private static byte[] intToBytes(int value)
	{
		return new byte[] {
			(byte) (value >> 24), (byte) (value >> 16),
			(byte) (value >> 8), (byte) value
		};
	}

	/**
	 * Reads cumulative loot data from RuneLite's loot tracker ConfigManager storage.
	 *
	 * The loot tracker stores ConfigLoot objects as JSON under RSProfile keys
	 * with the format: drops_{LootRecordType}_{NpcName} (e.g. "drops_NPC_Zulrah").
	 */
	private List<LootSyncPayload.LootRecord> readLootTrackerData()
	{
		List<LootSyncPayload.LootRecord> records = new ArrayList<>();

		try
		{
			String profileKey = configManager.getRSProfileKey();
			if (profileKey == null)
			{
				log.debug("No RS profile key available for loot sync");
				return records;
			}

			List<String> keys = configManager.getRSProfileConfigurationKeys(
				LOOT_TRACKER_CONFIG_GROUP, profileKey, LOOT_TRACKER_DROPS_PREFIX
			);

			for (String key : keys)
			{
				try
				{
					String json = configManager.getConfiguration(LOOT_TRACKER_CONFIG_GROUP, profileKey, key);
					if (json == null || json.isEmpty())
					{
						continue;
					}

					LootSyncPayload.LootRecord record = parseConfigLootJson(json);
					if (record != null)
					{
						records.add(record);
					}
				}
				catch (Exception e)
				{
					log.debug("Failed to parse loot tracker key: {}", key, e);
				}
			}
		}
		catch (Exception e)
		{
			log.warn("Failed to read loot tracker data from config", e);
		}

		return records;
	}

	/**
	 * Parses a serialized ConfigLoot JSON object into our LootRecord format.
	 * This runs on the executor thread so it avoids client-thread-only APIs
	 * (no NPC lookups, no ItemManager calls). The NPC name is used by the backend
	 * for matching. Item ids are stored as dropped, noted ones included (Wintertodt's
	 * noted logs and herbs, for one): {@link #canonicalized} unnotes them afterwards.
	 */
	private LootSyncPayload.LootRecord parseConfigLootJson(String json)
	{
		JsonObject obj = gson.fromJson(json, JsonObject.class);

		String type = obj.has("type") ? obj.get("type").getAsString() : "";
		if (!"NPC".equals(type) && !"EVENT".equals(type))
		{
			return null;
		}

		String npcName = obj.has("name") ? obj.get("name").getAsString() : null;
		if (npcName == null || npcName.isEmpty())
		{
			return null;
		}

		// Use a deterministic hash for the NPC ID since we can't call client
		// APIs from the executor thread. The backend resolves the real NPC via name.
		int npcId = npcName.hashCode() & 0x7FFFFFFF;
		int killCount = obj.has("kills") ? obj.get("kills").getAsInt() : 0;

		Map<Integer, Integer> aggregatedItems = new LinkedHashMap<>();
		if (obj.has("drops"))
		{
			JsonArray drops = obj.getAsJsonArray("drops");
			for (int i = 0; i + 1 < drops.size(); i += 2)
			{
				int itemId = drops.get(i).getAsInt();
				int quantity = drops.get(i + 1).getAsInt();
				aggregatedItems.merge(itemId, quantity, Integer::sum);
			}
		}

		List<LootSyncPayload.LootItem> items = new ArrayList<>();
		for (Map.Entry<Integer, Integer> entry : aggregatedItems.entrySet())
		{
			items.add(new LootSyncPayload.LootItem(entry.getKey(), entry.getValue()));
		}

		return new LootSyncPayload.LootRecord(npcId, npcName, killCount, items);
	}

	/**
	 * Reads the cumulative kill count for an NPC from the loot tracker's config.
	 * The loot tracker stores config under key "drops_NPC_{name}" with a "kills" field.
	 * This runs on the client thread (called from onLootReceived) so ConfigManager access is safe.
	 */
	private int readCumulativeKillCount(String npcName)
	{
		try
		{
			String profileKey = configManager.getRSProfileKey();
			if (profileKey == null)
			{
				return 0;
			}
			String configKey = LOOT_TRACKER_DROPS_PREFIX + "NPC_" + npcName;
			String json = configManager.getConfiguration(LOOT_TRACKER_CONFIG_GROUP, profileKey, configKey);
			if (json == null || json.isEmpty())
			{
				return 0;
			}
			JsonObject obj = gson.fromJson(json, JsonObject.class);
			return obj.has("kills") ? obj.get("kills").getAsInt() : 0;
		}
		catch (Exception e)
		{
			log.debug("Could not read cumulative kill count for {}", npcName, e);
			return 0;
		}
	}

	/**
	 * Resolves the NPC ID from a LootReceived event.
	 * Checks the cache populated by NpcLootReceived, falls back to nearby NPC lookup.
	 */
	private int resolveNpcIdFromEvent(LootReceived event)
	{
		Integer cachedId = recentNpcIds.get(event.getName());
		if (cachedId != null && cachedId > 0)
		{
			return cachedId;
		}

		return resolveNpcId(event.getName());
	}

	/**
	 * Resolves an NPC name to its NPC ID by checking currently loaded NPCs.
	 * Falls back to a deterministic hash if no matching NPC is found nearby.
	 */
	private int resolveNpcId(String npcName)
	{
		for (NPC npc : getWorldNpcs())
		{
			if (npc.getName() != null && npc.getName().equalsIgnoreCase(npcName))
			{
				return npc.getId();
			}
		}
		return npcName.hashCode() & 0x7FFFFFFF;
	}

	private Iterable<? extends NPC> getWorldNpcs()
	{
		WorldView wv = client.getTopLevelWorldView();
		return wv == null ? Collections.emptyList() : wv.npcs();
	}

	/**
	 * The records with noted item ids replaced by the unnoted item. The server's item
	 * names only cover unnoted ids, so a noted drop otherwise renders as "Unknown item"
	 * and can never match a drop rate. ItemManager must be asked on the client thread;
	 * if that does not answer in time the records go up unchanged rather than not at all.
	 */
	private List<LootSyncPayload.LootRecord> canonicalized(List<LootSyncPayload.LootRecord> records)
	{
		if (records.isEmpty())
		{
			return records;
		}
		Set<Integer> ids = new TreeSet<>();
		for (LootSyncPayload.LootRecord record : records)
		{
			for (LootSyncPayload.LootItem item : record.getItems())
			{
				ids.add(item.getItemId());
			}
		}
		Map<Integer, Integer> unnoted;
		if (client.isClientThread())
		{
			unnoted = unnotedIds(ids);
		}
		else
		{
			CompletableFuture<Map<Integer, Integer>> lookup = new CompletableFuture<>();
			clientThread.invoke(() ->
			{
				try
				{
					lookup.complete(unnotedIds(ids));
				}
				catch (RuntimeException e)
				{
					lookup.completeExceptionally(e);
				}
			});
			try
			{
				unnoted = lookup.get(10, TimeUnit.SECONDS);
			}
			catch (Exception e)
			{
				log.debug("Could not unnote loot item ids, sending them as stored", e);
				unnoted = Collections.emptyMap();
			}
		}
		final Map<Integer, Integer> map = unnoted;
		return canonicalizeRecords(records, id -> map.getOrDefault(id, id));
	}

	/** Noted id -> unnoted id, for the ids in the set that are noted. Client thread only. */
	private Map<Integer, Integer> unnotedIds(Set<Integer> ids)
	{
		Map<Integer, Integer> out = new HashMap<>();
		for (int id : ids)
		{
			int base = canonicalizeItemId(id);
			if (base != id)
			{
				out.put(id, base);
			}
		}
		return out;
	}

	/**
	 * Applies an id mapping to every record, adding up quantities where a noted and an
	 * unnoted stack of the same item meet. Order is kept; records themselves are not merged.
	 */
	static List<LootSyncPayload.LootRecord> canonicalizeRecords(
		List<LootSyncPayload.LootRecord> records, IntUnaryOperator canonical)
	{
		List<LootSyncPayload.LootRecord> out = new ArrayList<>(records.size());
		for (LootSyncPayload.LootRecord record : records)
		{
			Map<Integer, Integer> merged = new LinkedHashMap<>();
			for (LootSyncPayload.LootItem item : record.getItems())
			{
				merged.merge(canonical.applyAsInt(item.getItemId()), item.getQuantity(), Integer::sum);
			}
			List<LootSyncPayload.LootItem> items = new ArrayList<>(merged.size());
			for (Map.Entry<Integer, Integer> entry : merged.entrySet())
			{
				items.add(new LootSyncPayload.LootItem(entry.getKey(), entry.getValue()));
			}
			out.add(new LootSyncPayload.LootRecord(
				record.getNpcId(), record.getNpcName(), record.getKillCount(), items));
		}
		return out;
	}

	/**
	 * Converts noted item IDs to their base item ID using the ItemManager.
	 */
	private int canonicalizeItemId(int itemId)
	{
		ItemComposition comp = itemManager.getItemComposition(itemId);
		if (comp != null && comp.getNote() != -1)
		{
			return comp.getLinkedNoteId();
		}
		return itemId;
	}
}
