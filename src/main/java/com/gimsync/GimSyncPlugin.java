package com.gimsync;

import com.gimsync.api.GimSyncApiClient;
import com.gimsync.runelite.farming.CompostTracker;
import com.gimsync.runelite.farming.FarmingTracker;
import com.gimsync.runelite.farming.FarmingWorld;
import com.gimsync.runelite.farming.PaymentTracker;
import com.google.inject.Provides;
import javax.inject.Inject;
import lombok.extern.slf4j.Slf4j;
import net.runelite.api.Client;
import net.runelite.api.GameState;
import net.runelite.api.events.GameStateChanged;
import net.runelite.api.events.GameTick;
import net.runelite.client.config.ConfigManager;
import net.runelite.client.events.ConfigChanged;
import net.runelite.client.eventbus.Subscribe;
import net.runelite.client.game.ItemManager;
import net.runelite.client.plugins.Plugin;
import net.runelite.client.plugins.PluginDescriptor;
import net.runelite.client.plugins.timetracking.TimeTrackingConfig;
import net.runelite.client.Notifier;

/**
 * GIM Sync — shares your Group Ironman group's bank, storage, farming timers,
 * Slayer task and Miscellania kingdom state to a self-hosted GIM Sync server
 * (one live record per source).
 *
 * <p>Forked from the Mystix plugin (BSD-2-Clause). See LICENSE.
 */
@Slf4j
@PluginDescriptor(
	name = "GIM Sync",
	description = "Shares your GIM bank, gear, location, skills, quests, loot and more with your group's own server",
	tags = {"group ironman", "gim", "bank", "slayer", "farming", "self-hosted", "timers"},
	enabledByDefault = false
)
public class GimSyncPlugin extends Plugin
{
	@Inject
	private Client client;

	@Inject
	private GimSyncConfig config;

	@Inject
	private ConfigManager configManager;

	@Inject
	private ItemManager itemManager;

	@Inject
	private Notifier notifier;

	@Inject
	private net.runelite.client.eventbus.EventBus eventBus;

	@Inject
	private java.util.concurrent.ScheduledExecutorService executorService;

	@Inject
	private GimSyncApiClient apiClient;

	@Inject
	private BankMemoryMonitor bankMemoryMonitor;

	@Inject
	private VaultMonitor vaultMonitor;

	@Inject
	private PotionStorageMonitor potionStorageMonitor;

	@Inject
	private RunePouchMonitor runePouchMonitor;

	@Inject
	private PlankSackMonitor plankSackMonitor;

	@Inject
	private StorageItemMonitor storageItemMonitor;

	@Inject
	private SlayerMonitor slayerMonitor;

	@Inject
	private KingdomMonitor kingdomMonitor;

	@Inject
	private LocationMonitor locationMonitor;

	@Inject
	private GroupMapMonitor groupMapMonitor;

	@Inject
	private ActivityTracker activityTracker;

	@Inject
	private PlayerSkillsMonitor playerSkillsMonitor;

	@Inject
	private CollectionLogMonitor collectionLogMonitor;

	@Inject
	private CombatAchievementMonitor combatAchievementMonitor;

	@Inject
	private QuestMonitor questMonitor;

	@Inject
	private KillCountMonitor killCountMonitor;

	@Inject
	private LootMonitor lootMonitor;

	private TimerMonitor timerMonitor;

	/** Guards against re-sending everything on every region change. */
	private boolean syncedThisLogin;

	/** Ticks accumulated since the last forced re-send. */
	private int ticksSinceResync;

	@Override
	protected void startUp() throws Exception
	{
		log.debug("GIM Sync starting");

		TimeTrackingConfig timeTrackingConfig = configManager.getConfig(TimeTrackingConfig.class);
		FarmingWorld farmingWorld = new FarmingWorld();
		CompostTracker compostTracker = new CompostTracker(client, farmingWorld, configManager);
		PaymentTracker paymentTracker = new PaymentTracker(client, configManager, farmingWorld);
		FarmingTracker farmingTracker = new FarmingTracker(
			client,
			itemManager,
			configManager,
			timeTrackingConfig,
			farmingWorld,
			notifier,
			compostTracker,
			paymentTracker);

		timerMonitor = new TimerMonitor(
			client, config, apiClient, configManager, executorService,
			farmingTracker, farmingWorld);

		// Storage monitors feed the bank monitor so a deposit into a storage
		// that we never see the bank for still counts as "banked, unseen".
		vaultMonitor.setCargoBankedListener(bankMemoryMonitor::onItemsBankedUnseen);
		storageItemMonitor.setEmptiedToDepositBoxListener(bankMemoryMonitor::onItemsBankedUnseen);

		// Not eventBus.register(this): RuneLite's PluginManager registers the plugin itself
		// right after startUp (and unregisters it before shutDown). Doing it here as well
		// subscribed the plugin twice, so onGameTick counted every tick double and
		// onConfigChanged re-sent everything twice.
		eventBus.register(timerMonitor);
		eventBus.register(bankMemoryMonitor);
		eventBus.register(vaultMonitor);
		eventBus.register(potionStorageMonitor);
		eventBus.register(runePouchMonitor);
		eventBus.register(plankSackMonitor);
		eventBus.register(storageItemMonitor);
		eventBus.register(slayerMonitor);
		eventBus.register(kingdomMonitor);
		eventBus.register(locationMonitor);
		eventBus.register(groupMapMonitor);
		eventBus.register(activityTracker);
		eventBus.register(playerSkillsMonitor);
		eventBus.register(collectionLogMonitor);
		eventBus.register(combatAchievementMonitor);
		eventBus.register(questMonitor);
		eventBus.register(killCountMonitor);
		eventBus.register(lootMonitor);

		lootMonitor.start();
		groupMapMonitor.start();
		// The skills monitor's "while training" re-upload runs on this timer; without
		// start() skills only ever went up at login and logout.
		playerSkillsMonitor.start();

		timerMonitor.start();

		syncedThisLogin = false;
		if (client.getGameState() == GameState.LOGGED_IN)
		{
			forceSyncAll();
		}
	}

	@Override
	protected void shutDown() throws Exception
	{
		log.debug("GIM Sync stopping");

		if (timerMonitor != null)
		{
			timerMonitor.stop();
			eventBus.unregister(timerMonitor);
			timerMonitor = null;
		}

		bankMemoryMonitor.stop();
		vaultMonitor.stop();
		potionStorageMonitor.stop();
		runePouchMonitor.stop();
		plankSackMonitor.stop();
		storageItemMonitor.stop();
		slayerMonitor.stop();
		kingdomMonitor.stop();

		eventBus.unregister(bankMemoryMonitor);
		eventBus.unregister(vaultMonitor);
		eventBus.unregister(potionStorageMonitor);
		eventBus.unregister(runePouchMonitor);
		eventBus.unregister(plankSackMonitor);
		eventBus.unregister(storageItemMonitor);
		eventBus.unregister(slayerMonitor);
		eventBus.unregister(kingdomMonitor);
		eventBus.unregister(locationMonitor);
		eventBus.unregister(groupMapMonitor);
		groupMapMonitor.stop();
		eventBus.unregister(activityTracker);
		activityTracker.reset();
		playerSkillsMonitor.stop();
		eventBus.unregister(playerSkillsMonitor);
		collectionLogMonitor.stop();
		combatAchievementMonitor.stop();
		questMonitor.stop();
		killCountMonitor.stop();
		lootMonitor.stop();
		eventBus.unregister(collectionLogMonitor);
		eventBus.unregister(combatAchievementMonitor);
		eventBus.unregister(questMonitor);
		eventBus.unregister(killCountMonitor);
		eventBus.unregister(lootMonitor);
		// Forget the last position too, so a plugin toggle does not suppress the
		// first update of the next session by matching the previous one.
		locationMonitor.reset();

		syncedThisLogin = false;
	}

	@Subscribe
	public void onGameStateChanged(GameStateChanged event)
	{
		if (event.getGameState() == GameState.LOGGED_IN && !syncedThisLogin)
		{
			syncedThisLogin = true;
			// A login is a full re-send. The upload dedupe otherwise remembers this
			// RuneLite session's last payloads, so a server that lost its data (a
			// wiped demo, a restored backup) never got unchanged sources back until
			// the client was restarted.
			apiClient.clearDedupeCache();
			forceSyncAll();
		}
		else if (event.getGameState() == GameState.LOGIN_SCREEN)
		{
			syncedThisLogin = false;
		}
	}

	/**
	 * A new server URL or key means a server that has none of this player's data
	 * yet (or refused all of it so far): forget what was sent and send it all again.
	 */
	@Subscribe
	public void onConfigChanged(ConfigChanged event)
	{
		if (!GimSyncConfig.CONFIG_GROUP.equals(event.getGroup()))
		{
			return;
		}
		boolean newServer = SyncGuard.isCompleteServerEntry(
			event.getGroup(), event.getKey(), event.getNewValue());
		boolean newKey = GimSyncConfig.API_KEY.equals(event.getKey());
		boolean syncTurnedOn = "syncEnabled".equals(event.getKey()) && "true".equals(event.getNewValue());
		if (!newServer && !newKey && !syncTurnedOn)
		{
			return;
		}
		apiClient.clearDedupeCache();
		if (client.getGameState() == GameState.LOGGED_IN && config.syncEnabled())
		{
			forceSyncAll();
			// Mid-session everything is loaded, so the sources that normally sync on
			// their own login schedule can go too. Each forceSync also clears that
			// monitor's own "unchanged since last time" memory.
			questMonitor.forceSync();
			collectionLogMonitor.forceSync();
			combatAchievementMonitor.forceSync();
			killCountMonitor.forceSync();
			lootMonitor.forceSync();
		}
	}

	/** Push every source once. Used on login and when the server URL or key changes. */
	public void forceSyncAll()
	{
		if (!config.syncEnabled())
		{
			return;
		}

		playerSkillsMonitor.forceSync();
		locationMonitor.reset();

		bankMemoryMonitor.forceSync();
		timerMonitor.forceSync();
		slayerMonitor.forceSync();
		kingdomMonitor.forceSync();
		runePouchMonitor.syncNow();
		plankSackMonitor.syncNow();
		storageItemMonitor.syncNow();
	}

	@Provides
	GimSyncConfig provideConfig(ConfigManager configManager)
	{
		return configManager.getConfig(GimSyncConfig.class);
	}

	/**
	 * Refresh timer. Uploads normally happen the moment something changes; this is the
	 * safety net behind the "Full re-send interval" setting (game ticks, 25 to 1000).
	 */
	@Subscribe
	public void onGameTick(GameTick event)
	{
		GimSyncConfig.ResyncInterval interval = config.resyncInterval();
		int ticks = interval == null ? 0 : interval.getTicks();
		if (ticks <= 0)
		{
			ticksSinceResync = 0;
			return;
		}
		if (++ticksSinceResync < ticks)
		{
			return;
		}
		ticksSinceResync = 0;

		if (!config.syncEnabled() || client.getGameState() != GameState.LOGGED_IN)
		{
			return;
		}
		playerSkillsMonitor.resync();
		questMonitor.resync();
		combatAchievementMonitor.resync();
		collectionLogMonitor.resync();
		killCountMonitor.resync();
		kingdomMonitor.resync();
		log.debug("periodic re-send of 6 sources ({} ticks)", ticks);
	}
}
