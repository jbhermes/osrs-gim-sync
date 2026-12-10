package com.gimsync.model;

import com.google.gson.Gson;
import java.time.Instant;

/**
 * Where a member currently is, for the group map.
 *
 * <p>{@code sent_at} is deliberate: the upload path skips a payload identical to
 * the last one, and a member standing still would otherwise have every
 * heartbeat swallowed - leaving them greyed out on the map while they are
 * plainly online. The timestamp makes each heartbeat distinct.
 */
public class LocationSyncPayload
{
	private final String player_username;
	private final int x;
	private final int y;
	private final int plane;
	private final int world;
	/** What the player is doing, in a few words (see ActivityTracker); null if unknown. */
	private final String activity;
	/** Current (boosted) and base hitpoints and prayer, and run energy 0-100; null if unknown. */
	private Integer hp;
	private Integer max_hp;
	private Integer prayer;
	private Integer max_prayer;
	private Integer run_energy;
	private final String sent_at;

	public LocationSyncPayload(String playerUsername, int x, int y, int plane, int world)
	{
		this(playerUsername, x, y, plane, world, null);
	}

	public LocationSyncPayload(String playerUsername, int x, int y, int plane, int world, String activity)
	{
		this.player_username = playerUsername;
		this.x = x;
		this.y = y;
		this.plane = plane;
		this.world = world;
		this.activity = activity;
		this.sent_at = Instant.now().toString();
	}

	public String getPlayerUsername()
	{
		return player_username;
	}

	public int getX()
	{
		return x;
	}

	public int getY()
	{
		return y;
	}

	public int getPlane()
	{
		return plane;
	}

	public int getWorld()
	{
		return world;
	}

	public String getActivity()
	{
		return activity;
	}

	/** Attach the player's vitals, for the HP and prayer bars on the map and overview. */
	public LocationSyncPayload withVitals(int hp, int maxHp, int prayer, int maxPrayer, int runEnergy)
	{
		this.hp = hp;
		this.max_hp = maxHp;
		this.prayer = prayer;
		this.max_prayer = maxPrayer;
		this.run_energy = runEnergy;
		return this;
	}

	public Integer getHp()
	{
		return hp;
	}

	public Integer getPrayer()
	{
		return prayer;
	}

	public String toJson(Gson gson)
	{
		return gson.toJson(this);
	}
}
