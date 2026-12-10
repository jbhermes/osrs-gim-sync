package com.gimsync;

import java.util.EnumMap;
import java.util.EnumSet;
import java.util.Map;
import java.util.Set;
import java.util.function.LongSupplier;
import javax.inject.Inject;
import javax.inject.Singleton;
import net.runelite.api.Actor;
import net.runelite.api.Client;
import net.runelite.api.GameState;
import net.runelite.api.NPC;
import net.runelite.api.Player;
import net.runelite.api.Skill;
import net.runelite.api.events.GameStateChanged;
import net.runelite.api.events.InteractingChanged;
import net.runelite.api.events.StatChanged;
import net.runelite.api.events.WidgetLoaded;
import net.runelite.api.gameval.InterfaceID;
// RuneLite's own Subscribe: Guava's compiles too, and then never fires.
import net.runelite.client.eventbus.Subscribe;
import net.runelite.client.util.Text;

/**
 * Works out what the player is doing right now, in a few words, for the group
 * overview ("Woodcutting", "Fighting Vorkath", "Banking", "Idle").
 *
 * <p>Read from events RuneLite already reports rather than from animations,
 * which are many and change with every update:
 * <ul>
 *   <li>xp gained in a skill names the skill; combat xp while attacking an NPC
 *       names the fight instead (the style's skill is not the point);</li>
 *   <li>attacking an NPC with a combat level is a fight even before the first hit;</li>
 *   <li>opening the bank is banking;</li>
 *   <li>standing on a boat with nothing else going on is sailing;</li>
 *   <li>nothing new for {@link #IDLE_AFTER_MS} is idle.</li>
 * </ul>
 * The location upload carries the result (see {@link LocationMonitor}).
 */
@Singleton
public class ActivityTracker
{
	/** With no new action for this long, the player reads as idle. */
	static final long IDLE_AFTER_MS = 120_000L;

	static final String IDLE = "Idle";

	private static final Set<Skill> COMBAT_SKILLS = EnumSet.of(
		Skill.ATTACK, Skill.STRENGTH, Skill.DEFENCE, Skill.RANGED, Skill.MAGIC, Skill.HITPOINTS);

	private final Client client;
	private final LongSupplier clockMs;
	private final Map<Skill, Integer> lastXp = new EnumMap<>(Skill.class);

	private String activity;
	private long activityAt;

	@Inject
	ActivityTracker(Client client)
	{
		this(client, System::currentTimeMillis);
	}

	ActivityTracker(Client client, LongSupplier clockMs)
	{
		this.client = client;
		this.clockMs = clockMs;
	}

	/**
	 * The current activity, or "Idle". {@code onBoat}: the player is standing on
	 * a ship, which reads as sailing when nothing more specific is going on.
	 */
	public synchronized String current(boolean onBoat)
	{
		boolean fresh = activity != null && clockMs.getAsLong() - activityAt < IDLE_AFTER_MS;
		if (fresh)
		{
			return activity;
		}
		return onBoat ? "Sailing" : IDLE;
	}

	@Subscribe
	public void onStatChanged(StatChanged event)
	{
		Skill skill = event.getSkill();
		Integer previous;
		synchronized (this)
		{
			previous = lastXp.put(skill, event.getXp());
		}
		// The first value per skill arrives at login: a reading, not an action.
		if (previous == null || event.getXp() <= previous)
		{
			return;
		}
		if (COMBAT_SKILLS.contains(skill))
		{
			String target = combatTarget();
			if (target != null)
			{
				set("Fighting " + target);
				return;
			}
			if (skill == Skill.HITPOINTS)
			{
				set("Fighting");
				return;
			}
		}
		set(skill.getName());
	}

	@Subscribe
	public void onInteractingChanged(InteractingChanged event)
	{
		Player local = client.getLocalPlayer();
		if (local == null || event.getSource() != local)
		{
			return;
		}
		String target = npcFightName(event.getTarget());
		if (target != null)
		{
			set("Fighting " + target);
		}
	}

	@Subscribe
	public void onWidgetLoaded(WidgetLoaded event)
	{
		if (event.getGroupId() == InterfaceID.BANKMAIN)
		{
			set("Banking");
		}
	}

	@Subscribe
	public void onGameStateChanged(GameStateChanged event)
	{
		if (event.getGameState() == GameState.LOGIN_SCREEN)
		{
			reset();
		}
	}

	public synchronized void reset()
	{
		activity = null;
		activityAt = 0L;
		lastXp.clear();
	}

	synchronized void set(String what)
	{
		activity = what;
		activityAt = clockMs.getAsLong();
	}

	/** The NPC the player is attacking, if it is something you fight. */
	private String combatTarget()
	{
		Player local = client.getLocalPlayer();
		return local == null ? null : npcFightName(local.getInteracting());
	}

	static String npcFightName(Actor target)
	{
		if (!(target instanceof NPC) || ((NPC) target).getCombatLevel() <= 0)
		{
			return null;   // a shopkeeper or banker is talked to, not fought
		}
		String name = target.getName();
		return name == null || name.isBlank() ? null : Text.removeTags(name);
	}
}
