package com.gimsync;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import com.gimsync.ItemCollector.Layout;
import com.gimsync.model.BankSyncPayload.BankTab;
import com.gimsync.model.BankSyncPayload.LayoutItem;
import java.lang.reflect.Proxy;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import net.runelite.api.Item;
import net.runelite.api.ItemContainer;
import net.runelite.api.gameval.ItemID;
import org.junit.Test;

/**
 * The bank's arrangement: real slots, placeholders, and where the tabs begin.
 *
 * The client marks each tab with a bookkeeping item in that tab's first slot
 * ({@code BANK_FILLER}, or {@code BANK_ICON_DUMMY} when the tab carries an icon). Those must
 * become tab starts, not items — and must not reach the ids-and-quantities map either, where
 * the old collector counted them as inventory. A placeholder must come through as the real
 * item at quantity 0 so the dashboard can draw the ghost instead of an empty slot.
 */
public class BankLayoutTest
{
	private static final int EMPTY = -1;
	private static final int NO_PLACEHOLDER = -1;

	/** ItemManager is a concrete class, so the collector takes this seam instead. */
	private static ItemCollector.ItemLookup lookup(Map<Integer, Integer> placeholderFor)
	{
		return new ItemCollector.ItemLookup()
		{
			@Override
			public int canonicalize(int itemId)
			{
				return itemId;
			}

			@Override
			public int placeholderTemplateId(int itemId)
			{
				Integer ghost = placeholderFor.get(itemId);
				return ghost == null ? NO_PLACEHOLDER : ghost;
			}

			@Override
			public String name(int itemId)
			{
				return "item-" + itemId;
			}
		};
	}

	private static ItemContainer container(Item... items)
	{
		return (ItemContainer) Proxy.newProxyInstance(
			ItemContainer.class.getClassLoader(),
			new Class<?>[]{ItemContainer.class},
			(proxy, method, args) -> method.getName().equals("getItems") ? items : null);
	}

	@Test
	public void readsItemsInSlotOrderWithTheirRealSlots()
	{
		ItemContainer c = container(
			new Item(ItemID.BANK_FILLER, 1),
			new Item(995, 100),
			new Item(4151, 1),
			new Item(EMPTY, 0),
			new Item(561, 3000));

		Layout layout = ItemCollector.collectBankLayout(c, lookup(Map.of()));

		assertEquals(List.of(
			new LayoutItem(1, 995, 100, false),
			new LayoutItem(2, 4151, 1, false),
			new LayoutItem(4, 561, 3000, false)), layout.items);
		assertEquals(List.of(new BankTab(0, 0)), layout.tabs);
	}

	@Test
	public void anEmptySlotKeepsItsIndexForTheSlotsAfterIt()
	{
		ItemContainer c = container(
			new Item(ItemID.BANK_FILLER, 1),
			new Item(EMPTY, 0),
			new Item(EMPTY, 0),
			new Item(995, 1));

		Layout layout = ItemCollector.collectBankLayout(c, lookup(Map.of()));

		assertEquals(List.of(new LayoutItem(3, 995, 1, false)), layout.items);
	}

	@Test
	public void theIconDummyStartsATabAndCarriesTheTabsIcon()
	{
		ItemContainer c = container(
			new Item(ItemID.BANK_FILLER, 1),
			new Item(995, 5),
			new Item(ItemID.BANK_ICON_DUMMY, 1),
			new Item(561, 9));

		Layout layout = ItemCollector.collectBankLayout(c, lookup(Map.of()));

		assertEquals(List.of(
			new LayoutItem(1, 995, 5, false),
			new LayoutItem(3, 561, 9, false)), layout.items);
		assertEquals(List.of(new BankTab(0, 0), new BankTab(2, ItemID.BANK_ICON_DUMMY)), layout.tabs);
	}

	@Test
	public void aPlaceholderIsSentAsTheRealItemAtQuantityZero()
	{
		ItemContainer c = container(
			new Item(ItemID.BANK_FILLER, 1),
			new Item(9999, 1),
			new Item(995, 50));

		Layout layout = ItemCollector.collectBankLayout(c, lookup(Map.of(9999, 995)));

		assertEquals(List.of(
			new LayoutItem(1, 995, 0, true),
			new LayoutItem(2, 995, 50, false)), layout.items);
		assertTrue(layout.items.get(0).isPlaceholder());
		assertFalse(layout.items.get(1).isPlaceholder());
	}

	@Test
	public void aBankWithNoMarkersHasNoTabsAndStartsAtSlotZero()
	{
		ItemContainer c = container(new Item(995, 1), new Item(561, 2));

		Layout layout = ItemCollector.collectBankLayout(c, lookup(Map.of()));

		assertTrue(layout.tabs.isEmpty());
		assertEquals(2, layout.items.size());
		assertEquals(0, layout.items.get(0).getSlot());
	}

	@Test
	public void tabMarkersNeverReachTheContentsMap()
	{
		Map<Integer, Integer> quantities = new HashMap<>();
		ItemContainer c = container(
			new Item(ItemID.BANK_FILLER, 1),
			new Item(995, 7));

		Layout layout = ItemCollector.collectBankLayout(c, lookup(Map.of()));
		ItemCollector.collectBankItems(c, lookup(Map.of()), quantities);

		assertFalse(quantities.containsKey(ItemID.BANK_FILLER));
		assertEquals(7, (int) quantities.get(995));
		assertEquals(1, layout.items.size());
	}
}
