package com.gimsync;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import com.gimsync.model.GroupMember;
import com.google.gson.Gson;
import java.awt.Color;
import java.awt.Font;
import java.util.List;
import org.junit.Test;

public class GroupMapTest
{
	/** Trimmed from a real /api/members response. */
	private static final String BODY = "{\"live_ttl_seconds\": 180, \"count\": 4, \"live\": 2, \"members\": ["
		+ "{\"name\": \"Iron Alice\", \"location\": {\"x\": 3222, \"y\": 3218, \"plane\": 0}, \"age\": 3.2,"
		+ " \"live\": true, \"world\": 302, \"activity\": \"Woodcutting\", \"color\": \"#4fc3f7\","
		+ " \"hp\": 40, \"max_hp\": 99, \"prayer\": 10, \"max_prayer\": 70, \"map_id\": 0, \"on_map\": true},"
		+ "{\"name\": \"Bob\", \"location\": {\"x\": 3093, \"y\": 3493, \"plane\": 1}, \"age\": 900,"
		+ " \"live\": false, \"world\": 330, \"activity\": null, \"color\": \"#ff5c5c\", \"on_map\": true},"
		+ "{\"name\": \"Sailor\", \"location\": {\"x\": 16000, \"y\": 9000, \"plane\": 0}, \"age\": 1,"
		+ " \"live\": true, \"world\": 302, \"on_map\": false},"
		+ "{\"name\": \"me too\", \"location\": {\"x\": 1, \"y\": 2, \"plane\": 0}, \"live\": true}"
		+ "]}";

	@Test
	public void parsesTheServersMemberList()
	{
		List<GroupMember> members = GroupMapMonitor.parse(new Gson(), BODY);
		assertEquals(4, members.size());
		GroupMember alice = members.get(0);
		assertEquals(3222, alice.getLocation().getX());
		assertEquals(Integer.valueOf(99), alice.getMaxHp());
		assertEquals(Integer.valueOf(70), alice.getMaxPrayer());
		assertEquals(Boolean.TRUE, alice.getOnMap());
		assertEquals(1, members.get(1).getLocation().getPlane());
		assertNull(members.get(1).getActivity());
	}

	@Test
	public void unreadableBodiesGiveAnEmptyList()
	{
		assertTrue(GroupMapMonitor.parse(new Gson(), "<html>login</html>").isEmpty());
		assertTrue(GroupMapMonitor.parse(new Gson(), "{}").isEmpty());
		assertTrue(GroupMapMonitor.parse(new Gson(), "").isEmpty());
	}

	@Test
	public void leavesOutYourselfAndAnyoneOffTheMap()
	{
		List<GroupMember> all = GroupMapMonitor.parse(new Gson(), BODY);
		// The game reports names with non-breaking spaces and its own capitals.
		List<GroupMember> shown = GroupMapMonitor.visible(all, "Me Too");
		assertEquals(2, shown.size());
		assertEquals("Iron Alice", shown.get(0).getName());
		assertEquals("Bob", shown.get(1).getName());
	}

	@Test
	public void tooltipSaysWhereAndWhatOrWhenLastSeen()
	{
		List<GroupMember> all = GroupMapMonitor.parse(new Gson(), BODY);
		assertEquals("Iron Alice - W302 - Woodcutting", GroupMapMonitor.tooltip(all.get(0)));
		assertEquals("Bob - W330 - last seen 15 min ago", GroupMapMonitor.tooltip(all.get(1)));
	}

	@Test
	public void markerDotIsTheMembersColourOnTheirTile()
	{
		GroupMapMarker.Rendered m = GroupMapMarker.render(new Font(Font.SANS_SERIF, Font.BOLD, 13),
			"Alice", "#4fc3f7", true, 40, 99, 10, 70);
		int centre = m.image.getRGB(m.anchor.getX(), m.anchor.getY());
		assertEquals(Color.decode("#4fc3f7").getRGB(), centre);
		// The black ring just outside the 12px dot.
		Color ring = new Color(m.image.getRGB(m.anchor.getX() + 7, m.anchor.getY()), true);
		assertTrue(ring.getRed() < 40 && ring.getGreen() < 40 && ring.getBlue() < 40);
		assertTrue(ring.getAlpha() > 200);
		// Room for the name to the right of the dot.
		assertTrue(m.image.getWidth() > m.anchor.getX() + 13 + 20);
	}

	@Test
	public void staleMembersAreGreyWithoutBars()
	{
		Font font = new Font(Font.SANS_SERIF, Font.BOLD, 13);
		GroupMapMarker.Rendered live = GroupMapMarker.render(font, "Bob", "#ff5c5c", true, 50, 99, 0, 1);
		GroupMapMarker.Rendered stale = GroupMapMarker.render(font, "Bob", "#ff5c5c", false, 50, 99, 0, 1);
		Color centre = new Color(stale.image.getRGB(stale.anchor.getX(), stale.anchor.getY()), true);
		Color grey = GroupMapMarker.STALE_COLOR;
		// Drawn at 80% over transparent: grey's hue, not the member's red.
		assertEquals(grey.getRed(), centre.getRed(), 2);
		assertEquals(grey.getBlue(), centre.getBlue(), 2);
		assertTrue(stale.image.getHeight() < live.image.getHeight());
	}

	@Test
	public void badColoursFallBackToTheServersDefault()
	{
		assertEquals(GroupMapMarker.DEFAULT_COLOR, GroupMapMarker.parseColor(null));
		assertEquals(GroupMapMarker.DEFAULT_COLOR, GroupMapMarker.parseColor("red"));
		assertEquals(GroupMapMarker.DEFAULT_COLOR, GroupMapMarker.parseColor("#12345"));
		assertFalse(GroupMapMarker.DEFAULT_COLOR.equals(GroupMapMarker.parseColor("#ff5c5c")));
	}
}
