package com.gimsync;

import net.runelite.client.config.Config;
import net.runelite.client.config.ConfigGroup;
import net.runelite.client.config.ConfigItem;
import net.runelite.client.config.ConfigSection;

@ConfigGroup(GimSyncConfig.CONFIG_GROUP)
public interface GimSyncConfig extends Config
{
	String CONFIG_GROUP = "gimsync";
	String API_BASE_URL = "apiBaseUrl";
	String API_KEY = "apiKey";

	@ConfigSection(
		name = "Self-hosted server",
		description = "Where GIM Sync posts your group's data",
		position = 0
	)
	String serverSection = "server";

	@ConfigSection(
		name = "What to sync",
		description = "Pick which sources are uploaded to your server",
		position = 1
	)
	String sourcesSection = "sources";

	@ConfigItem(
		keyName = API_BASE_URL,
		name = "API URL",
		description = "Base URL of your GIM Sync server, e.g. http://localhost:8090 or "
			+ "https://gim.example.com. The plugin POSTs to <url>/sync/<source>. "
			+ "Credentials are never sent to a plain http:// address outside your own network, "
			+ "so a server on a public name must be https://. "
			+ "Run the bundled server with docker compose up.",
		warning = "GIM Sync sends data from your client to the server at this URL, which is "
			+ "run by you or your group, not by RuneLite or Jagex. It sends your OSRS name, "
			+ "a random client ID, your bank, inventory and equipment, your location with "
			+ "hitpoints and prayer, skills, quests, combat achievements, collection log, "
			+ "kill counts, loot, Slayer task, farming timers and kingdom. The server also "
			+ "sees your IP address. Only use a server you trust. Continue?",
		section = serverSection,
		position = 0
	)
	default String apiBaseUrl()
	{
		return "";
	}

	@ConfigItem(
		keyName = API_KEY,
		name = "Password",
		description = "The password you chose when you made your account at <server>/join "
			+ "(it asks for the join key your group's admin gives out). The server matches it "
			+ "to your OSRS name, which the plugin sends with every upload, and refuses uploads "
			+ "that name anyone else. Leave blank only if your server runs without passwords on "
			+ "a trusted network.",
		section = serverSection,
		position = 1,
		secret = true
	)
	default String apiKey()
	{
		return "";
	}

	@ConfigItem(
		keyName = "syncEnabled",
		name = "Enable syncing",
		description = "Master switch. Turn off to keep the plugin loaded but stop all uploads.",
		section = serverSection,
		position = 2
	)
	default boolean syncEnabled()
	{
		return true;
	}

	@ConfigItem(
		keyName = "syncStorages",
		name = "Bank & storages",
		description = "Upload your bank, inventory and gear, seed vault, group storage "
			+ "(cargo holds), potion storage, rune pouch and plank sack.",
		section = sourcesSection,
		position = 0
	)
	default boolean syncStorages()
	{
		return true;
	}

	@ConfigItem(
		keyName = "syncTimers",
		name = "Farming timers",
		description = "Upload active farming patch and bird house timers, so your group "
			+ "can see what is ready to harvest.",
		section = sourcesSection,
		position = 1
	)
	default boolean syncTimers()
	{
		return true;
	}

	@ConfigItem(
		keyName = "syncSlayer",
		name = "Slayer",
		description = "Upload your current Slayer task, points and task transition events.",
		section = sourcesSection,
		position = 2
	)
	default boolean syncSlayer()
	{
		return true;
	}

	@ConfigItem(
		keyName = "syncKingdom",
		name = "Kingdom (Miscellania)",
		description = "Upload your Managing Miscellania approval, coffer and worker "
			+ "allocations.",
		section = sourcesSection,
		position = 3
	)
	default boolean syncKingdom()
	{
		return true;
	}

	@ConfigItem(
		keyName = "syncLocation",
		name = "Share location",
		description = "Upload your position so the group map can show where everyone is. "
			+ "Goes only to your own server, and only when you move or once a minute.",
		section = sourcesSection,
		position = 4
	)
	default boolean syncLocation()
	{
		return true;
	}

	@ConfigItem(
		keyName = "syncSkills",
		name = "Skills and levels",
		description = "Upload every skill's level and XP for the group skill tab.",
		section = sourcesSection,
		position = 5
	)
	default boolean syncSkills()
	{
		return true;
	}

	@ConfigItem(
		keyName = "syncCollectionLog",
		name = "Collection log",
		description = "Upload your collection log so the group can see what you have unlocked. "
			+ "In game, open the collection log and click its GIM Sync button.",
		section = sourcesSection,
		position = 6
	)
	default boolean syncCollectionLog()
	{
		return true;
	}

	@ConfigItem(
		keyName = "syncCombatAchievements",
		name = "Combat achievements",
		description = "Upload completed combat achievement tasks and points.",
		section = sourcesSection,
		position = 7
	)
	default boolean syncCombatAchievements()
	{
		return true;
	}

	@ConfigItem(
		keyName = "syncQuests",
		name = "Quests",
		description = "Upload quest states so the group can see quest progress.",
		section = sourcesSection,
		position = 8
	)
	default boolean syncQuests()
	{
		return true;
	}

	@ConfigItem(
		keyName = "syncKillCounts",
		name = "Kill counts",
		description = "Upload boss kill counts.",
		section = sourcesSection,
		position = 9
	)
	default boolean syncKillCounts()
	{
		return true;
	}

	@ConfigItem(
		keyName = "syncLoot",
		name = "Loot and luck",
		description = "Upload drops and kill counts so the dashboard can show how lucky "
			+ "or unlucky each drop was against the drop rate.",
		section = sourcesSection,
		position = 10
	)
	default boolean syncLoot()
	{
		return true;
	}

	@ConfigSection(
		name = "Refresh",
		description = "Re-send the slow sources on a timer, in game ticks (0.6 s each). "
			+ "Uploads are already event-driven; this is a safety net for anything an event missed.",
		position = 2
	)
	String refreshSection = "refresh";

	/**
	 * A dropdown rather than a slider on purpose: a full re-send is not free, and a
	 * continuous slider invites setting it to a few ticks and drowning the server. The
	 * shortest option is 25 ticks (~15 s) for the same reason.
	 */
	enum ResyncInterval
	{
		OFF(0),
		TICKS_25(25),
		TICKS_50(50),
		TICKS_100(100),
		TICKS_250(250),
		TICKS_500(500),
		TICKS_1000(1000);

		private final int ticks;

		ResyncInterval(int ticks)
		{
			this.ticks = ticks;
		}

		public int getTicks()
		{
			return ticks;
		}
	}

	@ConfigSection(
		name = "Group map",
		description = "Show the rest of your group on the in-game world map",
		position = 3
	)
	String groupMapSection = "groupMap";

	@ConfigItem(
		keyName = "showGroupOnMap",
		name = "Show group on world map",
		description = "Every few seconds, read your group's positions from your server and "
			+ "mark each member on the world map, with the same dot colour, name and "
			+ "hitpoints/prayer bars as the server's web map. Uses your password and name "
			+ "from above; nothing extra is uploaded.",
		section = groupMapSection,
		position = 0
	)
	default boolean showGroupOnMap()
	{
		return false;
	}

	@ConfigItem(
		keyName = "resyncInterval",
		name = "Full re-send interval",
		description = "Re-upload skills, quests, combat achievements, collection log, kill "
			+ "counts and kingdom every N game ticks (25 = ~15 s, 1000 = ~10 min). Off by "
			+ "default: normal uploads already happen the moment something changes.",
		section = refreshSection,
		position = 0
	)
	default ResyncInterval resyncInterval()
	{
		return ResyncInterval.OFF;
	}
}
