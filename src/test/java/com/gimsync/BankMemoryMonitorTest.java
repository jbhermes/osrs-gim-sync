package com.gimsync;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Before;
import org.junit.Test;

/**
 * Tests for BankMemoryMonitor config toggle behavior.
 */
public class BankMemoryMonitorTest {
	private TestGimSyncConfig config;

	@Before
	public void setUp() {
		config = new TestGimSyncConfig();
	}

	@Test
	public void testConfigSyncBankMemoryDefaultIsTrue() {
		assertEquals(true, config.syncStorages());
	}

	@Test
	public void testConfigSyncBankMemoryCanBeDisabled() {
		config.setSyncStorages(false);
		assertEquals(false, config.syncStorages());
	}

	@Test
	public void testConfigSyncBankMemoryCanBeReEnabled() {
		config.setSyncStorages(false);
		assertFalse(config.syncStorages());

		config.setSyncStorages(true);
		assertTrue(config.syncStorages());
	}
}
