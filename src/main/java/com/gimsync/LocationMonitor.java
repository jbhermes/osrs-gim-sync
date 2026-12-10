package com.gimsync;

import com.gimsync.api.GimSyncApiClient;
import com.gimsync.model.LocationSyncPayload;
// RuneLite's EventBus only picks up methods annotated with ITS OWN Subscribe
// (net.runelite.client.eventbus.Subscribe). Guava's identically-named annotation
// compiles just as happily and then never fires - the monitor registers, the
// handler is never called, and nothing anywhere reports it.
import net.runelite.client.eventbus.Subscribe;
import javax.inject.Inject;
import javax.inject.Singleton;
import lombok.extern.slf4j.Slf4j;
import net.runelite.api.Client;
import net.runelite.api.GameState;
import net.runelite.api.Player;
import net.runelite.api.Skill;
import net.runelite.api.WorldEntity;
import net.runelite.api.WorldView;
import net.runelite.api.coords.LocalPoint;
import net.runelite.api.coords.WorldPoint;
import net.runelite.api.events.GameTick;

/**
 * Uploads the player's position so the group map can show every member.
 *
 * <p>Deliberately throttled: a map does not need the 0.6s tick stream, and
 * flooding the server with position spam is both wasteful and the sort of thing
 * that gets a location feature rejected in review. A send happens when the tile
 * changes (at most once per {@link #MIN_INTERVAL_MS}) or on a slow heartbeat
 * while standing still, so a member skilling on one spot still reads as online
 * rather than as logged out.
 */
@Slf4j
@Singleton
public class LocationMonitor
{
	/** Floor between sends while walking, so a run does not post per tile. */
	private static final long MIN_INTERVAL_MS = 4000L;

	/** Send anyway if nothing has gone out for this long (standing still). */
	private static final long HEARTBEAT_MS = 60000L;

	private final Client client;
	private final GimSyncConfig config;
	private final GimSyncApiClient apiClient;
	private final ActivityTracker activity;

	private String lastActivity;
	/** Hitpoints and prayer as last sent, so a change in a fight goes up promptly. */
	private int lastHp = Integer.MIN_VALUE;
	private int lastPrayer = Integer.MIN_VALUE;
	private int lastX = Integer.MIN_VALUE;
	private int lastY = Integer.MIN_VALUE;
	private int lastPlane = Integer.MIN_VALUE;
	private long lastSentAt;

	@Inject
	LocationMonitor(Client client, GimSyncConfig config, GimSyncApiClient apiClient,
		ActivityTracker activity)
	{
		this.client = client;
		this.config = config;
		this.apiClient = apiClient;
		this.activity = activity;
	}

	@Subscribe
	public void onGameTick(GameTick event)
	{
		if (!config.syncLocation() || client.getGameState() != GameState.LOGGED_IN)
		{
			return;
		}
		if (GameModeUtil.isSpecialGameMode(client))
		{
			return;
		}

		final Player local = client.getLocalPlayer();
		if (local == null)
		{
			return;
		}
		final WorldPoint point = mapPosition(client, local);
		if (point == null)
		{
			return;
		}

		final WorldView view = local.getWorldView();
		final String doing = activity.current(view != null && !view.isTopLevel());

		final long now = System.currentTimeMillis();
		final boolean moved = point.getX() != lastX || point.getY() != lastY
			|| point.getPlane() != lastPlane;
		// A new activity goes up as soon as the floor allows, so starting to chop a
		// tree shows on the overview in seconds, not at the next heartbeat.
		final int hp = client.getBoostedSkillLevel(Skill.HITPOINTS);
		final int prayer = client.getBoostedSkillLevel(Skill.PRAYER);
		// Hitpoints or prayer moving counts as a change too, so the bars track a fight
		// (still capped by the 4s floor), not just the minute heartbeat.
		final boolean changed = moved || !doing.equals(lastActivity)
			|| hp != lastHp || prayer != lastPrayer;
		final boolean heartbeatDue = now - lastSentAt >= HEARTBEAT_MS;
		if (!heartbeatDue && !(changed && now - lastSentAt >= MIN_INTERVAL_MS))
		{
			return;
		}

		final String player = SyncGuard.getPlayerUsername(client);
		if (player == null)
		{
			return;
		}

		lastX = point.getX();
		lastY = point.getY();
		lastPlane = point.getPlane();
		lastActivity = doing;
		lastHp = hp;
		lastPrayer = prayer;
		lastSentAt = now;

		log.debug("GIM Sync: position {} {} plane {}", point.getX(), point.getY(), point.getPlane());
		apiClient.sendLocationSync(new LocationSyncPayload(
			player, point.getX(), point.getY(), point.getPlane(), client.getWorld(), doing)
			.withVitals(hp, client.getRealSkillLevel(Skill.HITPOINTS), prayer,
				client.getRealSkillLevel(Skill.PRAYER), client.getEnergy() / 100));
	}

	/**
	 * Where the player is on the real world map, or null when that cannot be told.
	 *
	 * <p>{@code getWorldLocation()} is wrong in two places the map cares about:
	 * <ul>
	 *   <li>On a boat (Sailing) the player stands in the boat's own small world
	 *       view, whose coordinates are nowhere on the map (x ~16000). The boat
	 *       maps that point onto the sea it is sailing in.</li>
	 *   <li>In an instance (POH, raids, many bosses) the scene is a copy placed
	 *       at made-up coordinates; the instance's template chunks say which real
	 *       area it was copied from.</li>
	 * </ul>
	 * Sending nothing beats sending a point off the map, so an unresolvable boat
	 * position returns null and the tick is skipped.
	 */
	static WorldPoint mapPosition(Client client, Player player)
	{
		final LocalPoint local = player.getLocalLocation();
		if (local == null)
		{
			return null;
		}
		final WorldView own = player.getWorldView();
		final WorldView top = client.getTopLevelWorldView();
		if (own != null && top != null && !own.isTopLevel())
		{
			final WorldEntity boat = top.worldEntities().byIndex(own.getId());
			final LocalPoint onSea = boat == null ? null : boat.transformToMainWorld(local);
			if (onSea == null)
			{
				return null;
			}
			// Re-anchor on the top-level view: the deck's plane belongs to the boat.
			return WorldPoint.fromLocalInstance(client,
				new LocalPoint(onSea.getX(), onSea.getY(), top), top.getPlane());
		}
		return WorldPoint.fromLocalInstance(client, local);
	}

	/** Forgets the last position so the next tick sends even if unmoved. */
	public void reset()
	{
		lastX = Integer.MIN_VALUE;
		lastY = Integer.MIN_VALUE;
		lastPlane = Integer.MIN_VALUE;
		lastActivity = null;
		lastHp = Integer.MIN_VALUE;
		lastPrayer = Integer.MIN_VALUE;
		lastSentAt = 0L;
	}
}
