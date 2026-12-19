package com.gimsync;

import static org.junit.Assert.assertEquals;

import com.gimsync.model.LootSyncPayload;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import org.junit.Test;

public class LootCanonicalizeTest
{
	private static LootSyncPayload.LootItem item(int id, int qty)
	{
		return new LootSyncPayload.LootItem(id, qty);
	}

	@Test
	public void notedIdsBecomeUnnotedAndMergeWithTheUnnotedStack()
	{
		// Wintertodt hands out noted maple logs (1518) and the odd unnoted log (1517).
		LootSyncPayload.LootRecord cart = new LootSyncPayload.LootRecord(1, "Reward cart (Wintertodt)", 32,
			Arrays.asList(item(1518, 92), item(20708, 1), item(1517, 3)));

		List<LootSyncPayload.LootRecord> out = LootMonitor.canonicalizeRecords(
			Collections.singletonList(cart), id -> id == 1518 ? 1517 : id);

		assertEquals(1, out.size());
		LootSyncPayload.LootRecord got = out.get(0);
		assertEquals("Reward cart (Wintertodt)", got.getNpcName());
		assertEquals(32, got.getKillCount());
		assertEquals(2, got.getItems().size());
		assertEquals(1517, got.getItems().get(0).getItemId());
		assertEquals(95, got.getItems().get(0).getQuantity());
		assertEquals(20708, got.getItems().get(1).getItemId());
		assertEquals(1, got.getItems().get(1).getQuantity());
	}

	@Test
	public void anIdentityMappingChangesNothing()
	{
		LootSyncPayload.LootRecord rec = new LootSyncPayload.LootRecord(7, "Vorkath", 50,
			Arrays.asList(item(11286, 1), item(536, 100)));

		LootSyncPayload.LootRecord got = LootMonitor.canonicalizeRecords(
			Collections.singletonList(rec), id -> id).get(0);

		assertEquals(7, got.getNpcId());
		assertEquals(2, got.getItems().size());
		assertEquals(11286, got.getItems().get(0).getItemId());
		assertEquals(536, got.getItems().get(1).getItemId());
		assertEquals(100, got.getItems().get(1).getQuantity());
	}
}
