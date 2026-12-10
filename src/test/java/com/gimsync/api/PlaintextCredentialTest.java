package com.gimsync.api;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import com.gimsync.FakeScheduledExecutorService;
import com.gimsync.TestGimSyncConfig;
import com.gimsync.model.LocationSyncPayload;
import com.google.gson.Gson;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import okhttp3.MediaType;
import okhttp3.OkHttpClient;
import okhttp3.Protocol;
import okhttp3.Response;
import okhttp3.ResponseBody;
import org.junit.Test;

/**
 * The credential policy: nothing secret is attached to a plain-HTTP request aimed at a
 * host outside your network. Loopback, RFC1918 and the Tailscale ranges are fine, since
 * that traffic never leaves a network you control; any other {@code http://} is refused.
 */
public class PlaintextCredentialTest
{
	@Test
	public void privateAndLoopbackAddressesAreAllowed()
	{
		assertFalse(GimSyncApiClient.plaintextToRemote("http://localhost:8090"));
		assertFalse(GimSyncApiClient.plaintextToRemote("http://127.0.0.1:8090"));
		assertFalse(GimSyncApiClient.plaintextToRemote("http://192.168.0.10:8090"));
		assertFalse(GimSyncApiClient.plaintextToRemote("http://10.0.0.5:8090"));
		assertFalse(GimSyncApiClient.plaintextToRemote("http://172.16.4.4"));
		assertFalse(GimSyncApiClient.plaintextToRemote("http://172.31.255.1"));
		assertFalse(GimSyncApiClient.plaintextToRemote("http://100.100.1.2:8090"));
		assertFalse(GimSyncApiClient.plaintextToRemote("http://mac.local:8090"));
		assertFalse(GimSyncApiClient.plaintextToRemote("http://nas.lan:8090"));
		assertFalse(GimSyncApiClient.plaintextToRemote("http://pc.tailnet.ts.net"));
		assertFalse(GimSyncApiClient.plaintextToRemote("http://[fd7a:115c:a1e0::1]:8090"));
	}

	@Test
	public void plainHttpToAPublicHostIsAPlaintextRisk()
	{
		assertTrue(GimSyncApiClient.plaintextToRemote("http://gim.example.org"));
		assertTrue(GimSyncApiClient.plaintextToRemote("http://gim.example.org/api/members"));
		assertTrue(GimSyncApiClient.plaintextToRemote("http://gim.example.com:8090"));
		assertTrue(GimSyncApiClient.plaintextToRemote("http://8.8.8.8"));
		assertTrue(GimSyncApiClient.plaintextToRemote("http://172.32.0.1"));
		assertTrue(GimSyncApiClient.plaintextToRemote("http://[2001:db8::1]:8090"));
	}

	@Test
	public void httpsAndUnsetAreNotRisks()
	{
		assertFalse(GimSyncApiClient.plaintextToRemote("https://gim.example.org"));
		assertFalse(GimSyncApiClient.plaintextToRemote("https://gim.example.org/"));
		assertFalse(GimSyncApiClient.plaintextToRemote(null));
		assertFalse(GimSyncApiClient.plaintextToRemote(""));
		assertFalse(GimSyncApiClient.plaintextToRemote("   "));
	}

	/** A client whose every request is answered locally, counting what would have been sent. */
	private static OkHttpClient counting(AtomicInteger sent, CountDownLatch arrived)
	{
		return new OkHttpClient.Builder().addInterceptor(chain ->
		{
			sent.incrementAndGet();
			arrived.countDown();
			return new Response.Builder().request(chain.request()).protocol(Protocol.HTTP_1_1)
				.code(200).message("OK")
				.body(ResponseBody.create(MediaType.get("application/json"), "{}")).build();
		}).build();
	}

	@Test
	public void uploadsToPlainHttpOnAPublicHostAreNotSentAtAll() throws Exception
	{
		TestGimSyncConfig config = new TestGimSyncConfig();
		config.setApiBaseUrl("http://gim.example.org");
		AtomicInteger sent = new AtomicInteger();
		CountDownLatch arrived = new CountDownLatch(1);
		GimSyncApiClient client = new GimSyncApiClient(config, new Gson(), counting(sent, arrived),
			new FakeScheduledExecutorService());

		client.sendLocationSync(new LocationSyncPayload("Alice", 3200, 3200, 0, 302));
		client.fetchGroupMembers("Alice", body -> { });
		assertFalse(arrived.await(500, TimeUnit.MILLISECONDS));
		assertEquals(0, sent.get());

		// Fixed URL: the same upload goes, because the refused one was never recorded as sent.
		config.setApiBaseUrl("https://gim.example.org");
		client.sendLocationSync(new LocationSyncPayload("Alice", 3200, 3200, 0, 302));
		assertTrue(arrived.await(5, TimeUnit.SECONDS));
		assertEquals(1, sent.get());
	}

	@Test
	public void uploadsToAPrivateAddressStillGo() throws Exception
	{
		TestGimSyncConfig config = new TestGimSyncConfig();
		config.setApiBaseUrl("http://192.168.1.20:8090");
		AtomicInteger sent = new AtomicInteger();
		CountDownLatch arrived = new CountDownLatch(1);
		GimSyncApiClient client = new GimSyncApiClient(config, new Gson(), counting(sent, arrived),
			new FakeScheduledExecutorService());
		client.sendLocationSync(new LocationSyncPayload("Alice", 3200, 3200, 0, 302));
		assertTrue(arrived.await(5, TimeUnit.SECONDS));
	}
}
