package com.gimsync;

import static org.junit.Assert.assertEquals;

import java.lang.reflect.Proxy;
import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.atomic.AtomicReference;
import net.runelite.api.Actor;
import net.runelite.api.Client;
import net.runelite.api.NPC;
import net.runelite.api.Player;
import net.runelite.api.Skill;
import net.runelite.api.events.InteractingChanged;
import net.runelite.api.events.StatChanged;
import net.runelite.api.events.WidgetLoaded;
import net.runelite.api.gameval.InterfaceID;
import org.junit.Before;
import org.junit.Test;

public class ActivityTrackerTest
{
	private final AtomicLong now = new AtomicLong(1_000_000L);
	private final AtomicReference<Actor> interacting = new AtomicReference<>();
	private Player local;
	private ActivityTracker tracker;

	/** A stand-in for an interface: answers the named methods, defaults for the rest. */
	@SuppressWarnings("unchecked")
	private static <T> T stub(Class<T> type, java.util.function.Function<String, Object> answer)
	{
		return (T) Proxy.newProxyInstance(type.getClassLoader(), new Class<?>[]{type}, (p, m, args) ->
		{
			Object value = answer.apply(m.getName());
			if (value != null)
			{
				return value;
			}
			Class<?> r = m.getReturnType();
			if (r == boolean.class)
			{
				return false;
			}
			return r.isPrimitive() ? 0 : null;
		});
	}

	private static NPC npc(String name, int combatLevel)
	{
		return stub(NPC.class, m -> m.equals("getName") ? name
			: m.equals("getCombatLevel") ? combatLevel : null);
	}

	@Before
	public void setUp()
	{
		local = stub(Player.class, m -> m.equals("getInteracting") ? interacting.get() : null);
		Client client = stub(Client.class, m -> m.equals("getLocalPlayer") ? local : null);
		tracker = new ActivityTracker(client, now::get);
	}

	private void xp(Skill skill, int value)
	{
		tracker.onStatChanged(new StatChanged(skill, value, 1, 1));
	}

	@Test
	public void loginReadingsAreNotActions()
	{
		xp(Skill.WOODCUTTING, 1000);
		xp(Skill.ATTACK, 5000);
		assertEquals("Idle", tracker.current(false));
	}

	@Test
	public void xpGainNamesTheSkill()
	{
		xp(Skill.WOODCUTTING, 1000);
		xp(Skill.WOODCUTTING, 1025);
		assertEquals("Woodcutting", tracker.current(false));
	}

	@Test
	public void combatXpWhileAttackingNamesTheFight()
	{
		interacting.set(npc("<col=ffff00>Vorkath</col>", 732));
		xp(Skill.RANGED, 1000);
		xp(Skill.RANGED, 1400);
		assertEquals("Fighting Vorkath", tracker.current(false));
	}

	@Test
	public void attackingStartsAFightBeforeTheFirstHit()
	{
		tracker.onInteractingChanged(new InteractingChanged(local, npc("Cow", 2)));
		assertEquals("Fighting Cow", tracker.current(false));
	}

	@Test
	public void talkingToABankerIsNotAFight()
	{
		tracker.onInteractingChanged(new InteractingChanged(local, npc("Banker", 0)));
		assertEquals("Idle", tracker.current(false));
	}

	@Test
	public void openingTheBankIsBanking()
	{
		WidgetLoaded loaded = new WidgetLoaded();
		loaded.setGroupId(InterfaceID.BANKMAIN);
		tracker.onWidgetLoaded(loaded);
		assertEquals("Banking", tracker.current(false));
	}

	@Test
	public void goesIdleAfterTwoQuietMinutesAndSailingOnABoat()
	{
		xp(Skill.FISHING, 100);
		xp(Skill.FISHING, 200);
		now.addAndGet(ActivityTracker.IDLE_AFTER_MS - 1);
		assertEquals("Fishing", tracker.current(false));
		now.addAndGet(2);
		assertEquals("Idle", tracker.current(false));
		assertEquals("Sailing", tracker.current(true));
	}
}
