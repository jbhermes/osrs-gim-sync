package com.gimsync;

import com.gimsync.model.BankSyncPayload;
import com.gimsync.model.BankSyncPayload.BankTab;
import com.gimsync.model.BankSyncPayload.LayoutItem;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import net.runelite.api.Item;
import net.runelite.api.ItemComposition;
import net.runelite.api.ItemContainer;
import net.runelite.api.gameval.ItemID;
import net.runelite.client.game.ItemManager;

/**
 * Shared utilities for collecting and canonicalizing items from RuneLite containers.
 */
final class ItemCollector {
	static final int EMPTY_SLOT_ID = -1;
	private static final int NO_PLACEHOLDER = -1;

	private ItemCollector() {
	}

	/**
	 * Collects items from a container, canonicalizing IDs and merging quantities.
	 * Skips empty slots and items with quantity <= 0.
	 */
	static void collectItems(ItemContainer container, ItemManager itemManager,
			Map<Integer, Integer> itemQuantities) {
		for (Item item : container.getItems()) {
			int itemId = item.getId();
			int quantity = item.getQuantity();

			if (itemId == EMPTY_SLOT_ID || quantity <= 0) {
				continue;
			}

			int canonicalId = itemManager.canonicalize(itemId);
			itemQuantities.merge(canonicalId, quantity, Integer::sum);
		}
	}

	/**
	 * The two things this class needs from {@link ItemManager}, as a seam: {@code ItemManager}
	 * is a concrete class with injected dependencies, so the layout logic could not otherwise
	 * be exercised without a live client.
	 */
	interface ItemLookup {
		int canonicalize(int itemId);

		/** The real item a placeholder stands for, or {@link #NO_PLACEHOLDER}. */
		int placeholderTemplateId(int itemId);

		/** The client's name for an item, or null when it cannot be resolved. */
		String name(int itemId);
	}

	static ItemLookup lookup(final ItemManager itemManager) {
		return new ItemLookup() {
			@Override
			public int canonicalize(int itemId) {
				return itemManager.canonicalize(itemId);
			}

			@Override
			public int placeholderTemplateId(int itemId) {
				ItemComposition comp = itemManager.getItemComposition(itemId);
				return comp == null ? NO_PLACEHOLDER : comp.getPlaceholderTemplateId();
			}

			@Override
			public String name(int itemId) {
				ItemComposition comp = itemManager.getItemComposition(itemId);
				return comp == null ? null : comp.getName();
			}
		};
	}

	/**
	 * Collects items from a bank container, additionally skipping placeholder items and the
	 * container's own tab markers ({@code BANK_FILLER}, {@code BANK_ICON_DUMMY}), which are
	 * bookkeeping rather than items the player owns.
	 */
	static void collectBankItems(ItemContainer bankContainer, ItemManager itemManager,
			Map<Integer, Integer> itemQuantities) {
		collectBankItems(bankContainer, lookup(itemManager), itemQuantities);
	}

	static void collectBankItems(ItemContainer bankContainer, ItemLookup lookup,
			Map<Integer, Integer> itemQuantities) {
		for (Item item : bankContainer.getItems()) {
			int itemId = item.getId();
			int quantity = item.getQuantity();

			if (itemId == EMPTY_SLOT_ID || quantity <= 0) {
				continue;
			}

			if (isTabMarker(itemId)) {
				continue;
			}

			if (lookup.placeholderTemplateId(itemId) != NO_PLACEHOLDER) {
				continue;
			}

			int canonicalId = lookup.canonicalize(itemId);
			itemQuantities.merge(canonicalId, quantity, Integer::sum);
		}
	}

	/** The container's tab bookkeeping: a tab boundary, not an item the player owns. */
	static boolean isTabMarker(int itemId) {
		return itemId == ItemID.BANK_FILLER || itemId == ItemID.BANK_ICON_DUMMY;
	}

	/**
	 * Converts an item quantity map into a list of BankItem payload objects, sorted by item ID.
	 * Sorting makes the payload canonical so identical contents always serialize identically,
	 * regardless of container slot order — a reorder alone won't look like a change to dedup.
	 */
	static List<BankSyncPayload.BankItem> toBankItemList(Map<Integer, Integer> itemQuantities) {
		return toBankItemList(itemQuantities, null);
	}

	/**
	 * As above, but naming each item from the client. The wiki's item mapping does not list
	 * every id a bank can contain, so ids it omits have no name server-side and render as a
	 * letter placeholder instead of a picture. The client knows them all.
	 */
	static List<BankSyncPayload.BankItem> toBankItemList(Map<Integer, Integer> itemQuantities,
			ItemLookup lookup) {
		List<BankSyncPayload.BankItem> items = new ArrayList<>();
		itemQuantities.entrySet().stream()
				.sorted(Map.Entry.comparingByKey())
				.forEach(e -> items.add(new BankSyncPayload.BankItem(
						e.getKey(), e.getValue(), lookup == null ? null : lookup.name(e.getKey()))));
		return items;
	}

	/**
	 * The bank's arrangement, as the client holds it: each item's real slot, the placeholders
	 * holding slots open, and where each tab begins.
	 */
	static final class Layout {
		final List<LayoutItem> items;
		final List<BankTab> tabs;

		Layout(List<LayoutItem> items, List<BankTab> tabs) {
			this.items = items;
			this.tabs = tabs;
		}

		boolean isEmpty() {
			return items.isEmpty() && tabs.isEmpty();
		}
	}

	/**
	 * Reads the bank container in slot order, keeping what {@link #collectBankItems} drops.
	 *
	 * <p>The container's own bookkeeping items mark the tabs: a {@code BANK_FILLER} or
	 * {@code BANK_ICON_DUMMY} occupies the first slot of every tab, and the icon dummy's id
	 * is the tab's icon. Both are recorded as a tab start and skipped as items — the old
	 * collector counted them as inventory, which they are not.
	 *
	 * <p>A placeholder (the faded slot the bank keeps for an item the player owns but has
	 * withdrawn) is sent as its real item with quantity 0 and {@code placeholder} set, so the
	 * dashboard can draw the ghost instead of an empty slot.
	 */
	static Layout collectBankLayout(ItemContainer bankContainer, ItemManager itemManager) {
		return collectBankLayout(bankContainer, lookup(itemManager));
	}

	static Layout collectBankLayout(ItemContainer bankContainer, ItemLookup lookup) {
		List<LayoutItem> items = new ArrayList<>();
		List<BankTab> tabs = new ArrayList<>();
		Item[] slots = bankContainer.getItems();
		for (int slot = 0; slot < slots.length; slot++) {
			Item item = slots[slot];
			if (item == null) {
				continue;
			}
			int itemId = item.getId();
			if (itemId == EMPTY_SLOT_ID) {
				continue;
			}
			if (isTabMarker(itemId)) {
				tabs.add(new BankTab(slot, itemId == ItemID.BANK_ICON_DUMMY ? itemId : 0));
				continue;
			}
			int placeholderFor = lookup.placeholderTemplateId(itemId);
			if (placeholderFor != NO_PLACEHOLDER) {
				items.add(new LayoutItem(slot, lookup.canonicalize(placeholderFor), 0, true));
				continue;
			}
			if (item.getQuantity() <= 0) {
				continue;
			}
			items.add(new LayoutItem(slot, lookup.canonicalize(itemId), item.getQuantity(), false));
		}
		return new Layout(items, tabs);
	}
}
