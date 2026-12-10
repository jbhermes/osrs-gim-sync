package com.gimsync;

import com.gimsync.api.GimSyncApiClient;
import com.gimsync.model.GroupMember;
import com.google.gson.Gson;
import com.google.gson.JsonParseException;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.TimeUnit;
import javax.inject.Inject;
import javax.inject.Singleton;
import lombok.extern.slf4j.Slf4j;
import net.runelite.api.Client;
import net.runelite.api.GameState;
import net.runelite.api.Player;
import net.runelite.api.coords.WorldPoint;
import net.runelite.api.events.GameStateChanged;
import net.runelite.api.events.GameTick;
import net.runelite.client.callback.ClientThread;
// RuneLite's own Subscribe: Guava's compiles too and then never fires.
import net.runelite.client.eventbus.Subscribe;
import net.runelite.client.ui.overlay.worldmap.WorldMapPoint;
import net.runelite.client.ui.overlay.worldmap.WorldMapPointManager;

/**
 * Puts the rest of the group on the in-game world map, with the same markers as
 * the server's web map.
 *
 * <p>Every {@link #POLL_SECONDS} while logged in (and while "Show group on world
 * map" is on) it reads the server's {@code GET /api/members}, the list the web map
 * draws from, and keeps one world map point per member in step with it. You are
 * left out (the game already marks you), and so is anyone the server says it
 * cannot place on a map: on a boat or in an instance.
 */
@Slf4j
@Singleton
public class GroupMapMonitor
{
	static final long POLL_SECONDS = 5;

	private final Client client;
	private final ClientThread clientThread;
	private final GimSyncConfig config;
	private final GimSyncApiClient apiClient;
	private final WorldMapPointManager worldMapPointManager;
	private final ScheduledExecutorService executor;
	private final Gson gson;

	/** The logged-in player's name, read on the client thread for the poller. */
	private volatile String localName;
	private ScheduledFuture<?> task;

	/** Client thread only: the points we added, by lower-cased name. */
	private final Map<String, MemberPoint> points = new HashMap<>();

	/** Our own subclass, so removal can never take another plugin's points. */
	static final class MemberPoint extends WorldMapPoint
	{
		/** What the image was drawn from, to skip redrawing an unchanged marker. */
		String look;

		MemberPoint(WorldPoint worldPoint, GroupMapMarker.Rendered marker)
		{
			super(worldPoint, marker.image);
			setImagePoint(marker.anchor);
			setSnapToEdge(true);
			setJumpOnClick(true);
		}
	}

	@Inject
	GroupMapMonitor(Client client, ClientThread clientThread, GimSyncConfig config,
		GimSyncApiClient apiClient, WorldMapPointManager worldMapPointManager,
		ScheduledExecutorService executor, Gson gson)
	{
		this.client = client;
		this.clientThread = clientThread;
		this.config = config;
		this.apiClient = apiClient;
		this.worldMapPointManager = worldMapPointManager;
		this.executor = executor;
		this.gson = gson;
	}

	public void start()
	{
		if (task == null)
		{
			task = executor.scheduleWithFixedDelay(this::poll, 2, POLL_SECONDS, TimeUnit.SECONDS);
		}
	}

	public void stop()
	{
		if (task != null)
		{
			task.cancel(false);
			task = null;
		}
		localName = null;
		clientThread.invokeLater(this::clear);
	}

	@Subscribe
	public void onGameTick(GameTick event)
	{
		Player local = client.getLocalPlayer();
		localName = local == null ? null : local.getName();
	}

	@Subscribe
	public void onGameStateChanged(GameStateChanged event)
	{
		if (event.getGameState() == GameState.LOGIN_SCREEN)
		{
			localName = null;
			clear();
		}
	}

	private void poll()
	{
		try
		{
			final String me = localName;
			if (!config.showGroupOnMap() || me == null)
			{
				clientThread.invokeLater(this::clear);
				return;
			}
			apiClient.fetchGroupMembers(me, body ->
			{
				List<GroupMember> shown = visible(parse(gson, body), me);
				clientThread.invokeLater(() -> apply(shown));
			});
		}
		catch (RuntimeException e)
		{
			// An exception would end a scheduleWithFixedDelay task for good.
			log.warn("GIM Sync: group map refresh failed", e);
		}
	}

	/** The members in a {@code /api/members} body; empty for anything unreadable. */
	static List<GroupMember> parse(Gson gson, String body)
	{
		try
		{
			GroupMember.Response response = gson.fromJson(body, GroupMember.Response.class);
			if (response != null && response.getMembers() != null)
			{
				return response.getMembers();
			}
		}
		catch (JsonParseException e)
		{
			log.debug("GIM Sync: unreadable /api/members response", e);
		}
		return Collections.emptyList();
	}

	/** Everyone worth a marker: placed on a map, and not the local player. */
	static List<GroupMember> visible(List<GroupMember> members, String me)
	{
		final String self = key(me);
		List<GroupMember> out = new ArrayList<>();
		for (GroupMember m : members)
		{
			if (m == null || m.getName() == null || m.getLocation() == null
				|| Boolean.FALSE.equals(m.getOnMap()) || key(m.getName()).equals(self))
			{
				continue;
			}
			out.add(m);
		}
		return out;
	}

	/** Names compare without case, and the game's non-breaking spaces as plain ones. */
	static String key(String name)
	{
		return name == null ? "" : name.replace(' ', ' ').trim().toLowerCase(Locale.ROOT);
	}

	/** Hover text: who, which world, what they are doing (or when they were last seen). */
	static String tooltip(GroupMember m)
	{
		StringBuilder sb = new StringBuilder(m.getName());
		if (m.getWorld() != null && m.getWorld() > 0)
		{
			sb.append(" - W").append(m.getWorld());
		}
		if (m.isLive())
		{
			if (m.getActivity() != null && !m.getActivity().isEmpty())
			{
				sb.append(" - ").append(m.getActivity());
			}
		}
		else if (m.getAge() != null)
		{
			sb.append(" - last seen ").append(ago(m.getAge()));
		}
		return sb.toString();
	}

	private static String ago(double seconds)
	{
		if (seconds < 90)
		{
			return "just now";
		}
		if (seconds < 3600)
		{
			return (int) (seconds / 60) + " min ago";
		}
		return (int) (seconds / 3600) + " h ago";
	}

	private static String look(GroupMember m)
	{
		boolean bars = m.isLive() && m.getHp() != null && m.getMaxHp() != null && m.getMaxHp() > 0;
		return m.getName() + '|' + m.getColor() + '|' + m.isLive()
			+ (bars ? "|" + m.getHp() + '/' + m.getMaxHp() + '|' + m.getPrayer() + '/' + m.getMaxPrayer() : "");
	}

	/** Client thread: bring the world map's points in line with this list. */
	private void apply(List<GroupMember> members)
	{
		if (!config.showGroupOnMap() || localName == null)
		{
			clear();
			return;
		}
		Set<String> seen = new HashSet<>();
		for (GroupMember m : members)
		{
			String k = key(m.getName());
			seen.add(k);
			GroupMember.Location loc = m.getLocation();
			WorldPoint wp = new WorldPoint(loc.getX(), loc.getY(), loc.getPlane());
			String look = look(m);
			MemberPoint point = points.get(k);
			if (point == null)
			{
				point = new MemberPoint(wp, render(m));
				point.look = look;
				points.put(k, point);
				worldMapPointManager.add(point);
			}
			else
			{
				point.setWorldPoint(wp);
				if (!Objects.equals(point.look, look))
				{
					GroupMapMarker.Rendered marker = render(m);
					point.setImage(marker.image);
					point.setImagePoint(marker.anchor);
					point.look = look;
				}
			}
			point.setName(m.getName());
			point.setTooltip(tooltip(m));
		}
		points.entrySet().removeIf(e ->
		{
			if (seen.contains(e.getKey()))
			{
				return false;
			}
			MemberPoint gone = e.getValue();
			// By identity: WorldMapPoint's equals compares fields, not the object.
			worldMapPointManager.removeIf(p -> p == gone);
			return true;
		});
	}

	private static GroupMapMarker.Rendered render(GroupMember m)
	{
		return GroupMapMarker.render(m.getName(), m.getColor(), m.isLive(),
			m.getHp(), m.getMaxHp(), m.getPrayer(), m.getMaxPrayer());
	}

	private void clear()
	{
		if (points.isEmpty())
		{
			return;
		}
		worldMapPointManager.removeIf(p -> p instanceof MemberPoint);
		points.clear();
	}
}
