package com.gimsync.model;

import com.google.gson.annotations.SerializedName;
import java.util.List;
import lombok.Data;

/**
 * One member as the server's {@code GET /api/members} reports them: the same
 * list the web world map ({@code /map}) draws its dots from.
 */
@Data
public class GroupMember
{
	private String name;
	private Location location;
	private boolean live;
	private Integer world;
	private String activity;
	/** The member's chosen map dot colour, "#rrggbb" (server Preferences page). */
	private String color;
	/** Seconds since their last position upload. */
	private Double age;
	/** False on a boat or in an instance: coordinates the map cannot place. */
	@SerializedName("on_map")
	private Boolean onMap;
	private Integer hp;
	@SerializedName("max_hp")
	private Integer maxHp;
	private Integer prayer;
	@SerializedName("max_prayer")
	private Integer maxPrayer;

	@Data
	public static class Location
	{
		private int x;
		private int y;
		private int plane;
	}

	/** The envelope {@code /api/members} wraps the list in. */
	@Data
	public static class Response
	{
		private List<GroupMember> members;
	}
}
