package com.gimsync.model;

import com.google.gson.Gson;
import java.util.List;
import java.util.Map;
import java.util.Objects;

/**
 * Payload for syncing bank/vault items to your GIM Sync server.
 * Matches the format expected by POST /api/runelite/bank/
 *
 * Items is a map keyed by source (e.g. "bank", "seed_vault") to a list of items, canonical
 * and sorted by item id so identical contents always serialize identically and a reorder
 * alone is not a change.
 *
 * Layout and tabs carry the *arrangement* the items map deliberately throws away: the real
 * slot each item sits in, the placeholders holding slots open, and where each bank tab
 * begins. They are sent only for sources where an arrangement exists (the bank); the
 * dashboard falls back to drawing the items map in order when they are absent.
 */
public class BankSyncPayload {
	private final String player_username;
	private final Map<String, List<BankItem>> items;
	private final Map<String, List<LayoutItem>> layout;
	private final Map<String, List<BankTab>> tabs;

	public BankSyncPayload(String playerUsername, Map<String, List<BankItem>> items) {
		this(playerUsername, items, null, null);
	}

	public BankSyncPayload(String playerUsername, Map<String, List<BankItem>> items,
			Map<String, List<LayoutItem>> layout, Map<String, List<BankTab>> tabs) {
		this.player_username = playerUsername;
		this.items = items;
		this.layout = layout;
		this.tabs = tabs;
	}

	public String getPlayerUsername() {
		return player_username;
	}

	public Map<String, List<BankItem>> getItems() {
		return items;
	}

	public Map<String, List<LayoutItem>> getLayout() {
		return layout;
	}

	public Map<String, List<BankTab>> getTabs() {
		return tabs;
	}

	public int getTotalItemCount() {
		return items.values().stream().mapToInt(List::size).sum();
	}

	public String toJson(Gson gson) {
		return gson.toJson(this);
	}

	/**
	 * Represents a single bank item with ID and quantity.
	 */
	public static class BankItem {
		private final int item_id;
		private final int quantity;
		/** The client's own name for the item. The wiki's item list omits some ids entirely,
		 * so a name from here is the only way those render as anything but a letter. */
		private final String name;

		public BankItem(int itemId, int quantity) {
			this(itemId, quantity, null);
		}

		public BankItem(int itemId, int quantity, String name) {
			this.name = name;
			this.item_id = itemId;
			this.quantity = quantity;
		}

		public int getItemId() {
			return item_id;
		}

		public int getQuantity() {
			return quantity;
		}

		@Override
		public boolean equals(Object o) {
			if (!(o instanceof BankItem)) {
				return false;
			}
			BankItem other = (BankItem) o;
			return item_id == other.item_id && quantity == other.quantity;
		}

		@Override
		public int hashCode() {
			return Objects.hash(item_id, quantity);
		}
	}

	/**
	 * One item as the bank actually holds it: the container slot it sits in, its canonical
	 * id, and its quantity. {@code placeholder} marks a ghost slot the bank keeps open for
	 * an item the player owns but has withdrawn — quantity is 0 for those.
	 */
	public static class LayoutItem {
		private final int slot;
		private final int item_id;
		private final int quantity;
		private final boolean placeholder;

		public LayoutItem(int slot, int itemId, int quantity, boolean placeholder) {
			this.slot = slot;
			this.item_id = itemId;
			this.quantity = quantity;
			this.placeholder = placeholder;
		}

		public int getSlot() {
			return slot;
		}

		public int getItemId() {
			return item_id;
		}

		public int getQuantity() {
			return quantity;
		}

		public boolean isPlaceholder() {
			return placeholder;
		}

		@Override
		public boolean equals(Object o) {
			if (!(o instanceof LayoutItem)) {
				return false;
			}
			LayoutItem other = (LayoutItem) o;
			return slot == other.slot && item_id == other.item_id
					&& quantity == other.quantity && placeholder == other.placeholder;
		}

		@Override
		public int hashCode() {
			return Objects.hash(slot, item_id, quantity, placeholder);
		}
	}

	/**
	 * Where a bank tab starts: the container slot its first item sits in, and the tab icon
	 * the client shows for it (an item id, or 0 when the tab has no custom icon).
	 */
	public static class BankTab {
		private final int start;
		private final int icon;

		public BankTab(int start, int icon) {
			this.start = start;
			this.icon = icon;
		}

		public int getStart() {
			return start;
		}

		public int getIcon() {
			return icon;
		}

		@Override
		public boolean equals(Object o) {
			if (!(o instanceof BankTab)) {
				return false;
			}
			BankTab other = (BankTab) o;
			return start == other.start && icon == other.icon;
		}

		@Override
		public int hashCode() {
			return Objects.hash(start, icon);
		}
	}
}
