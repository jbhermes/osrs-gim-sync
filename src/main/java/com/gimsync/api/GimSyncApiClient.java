package com.gimsync.api;

import com.gimsync.GimSyncConfig;
import com.gimsync.model.BankSyncPayload;
import com.gimsync.model.CollectionLogSyncPayload;
import com.gimsync.model.CombatAchievementsSyncPayload;
import com.gimsync.model.KillCountsSyncPayload;
import com.gimsync.model.KingdomSyncPayload;
import com.gimsync.model.LocationSyncPayload;
import com.gimsync.model.LootDropPayload;
import com.gimsync.model.LootSyncPayload;
import com.gimsync.model.PlayerSkillsSyncPayload;
import com.gimsync.model.QuestsSyncPayload;
import com.gimsync.model.SlayerSyncPayload;
import com.gimsync.model.TimerSyncItem;
import com.gimsync.model.TimersSyncPayload;
import com.google.gson.Gson;
import com.google.gson.JsonElement;
import com.google.gson.JsonParser;
import java.io.IOException;
import java.time.Instant;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.Consumer;
import javax.inject.Inject;
import javax.inject.Singleton;
import lombok.extern.slf4j.Slf4j;
import okhttp3.Call;
import okhttp3.Callback;
import okhttp3.Credentials;
import okhttp3.HttpUrl;
import okhttp3.MediaType;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.RequestBody;
import okhttp3.Response;
import okhttp3.ResponseBody;

/**
 * Posts sync payloads to a self-hosted GIM Sync server (the {@code server/}
 * directory in this repo, run with {@code docker compose up}).
 *
 * <p>Each source (bank, timers, slayer, kingdom, ...) is POSTed as JSON to
 * {@code <apiBaseUrl>/sync/<source>}, authenticated with the optional
 * {@code X-Api-Key} header. The server keeps the latest body per source and
 * player, so a dashboard can render the current group state without the plugin
 * tracking message ids the way the old Discord webhook transport did.
 *
 * <p>Failures are retried a few times with backoff: a self-hosted server is
 * often behind a tunnel or a laptop that is briefly asleep, so a dropped
 * request should not lose the update.
 */
@Slf4j
@Singleton
public class GimSyncApiClient
{
	private static final long CONNECT_TIMEOUT_MS = 10_000;
	private static final long REQUEST_TIMEOUT_MS = 30_000;
	private static final MediaType JSON_MEDIA_TYPE = MediaType.get("application/json; charset=utf-8");
	private static final int MAX_ATTEMPTS = 3;
	private static final long[] RETRY_DELAY_SECONDS = {2, 10};

	private final GimSyncConfig config;
	private final Gson gson;
	private final OkHttpClient httpClient;

	/** Last body uploaded per source+player, so an unchanged payload is never re-posted. */
	private final Map<String, String> lastSentBySource = new ConcurrentHashMap<>();

	/**
	 * RuneLite's shared scheduler, used only to space out retries. A thread of our own
	 * would outlive the plugin: nothing shuts it down when the plugin is turned off or
	 * updated from the Plugin Hub.
	 */
	private final ScheduledExecutorService retryExecutor;

	/**
	 * The client's own OkHttpClient is injected rather than built here: the
	 * Plugin Hub allows no other HTTP client, and RuneLite already tunes one
	 * (timeouts, pool, user agent). {@code newBuilder()} derives a private copy
	 * so our timeouts do not alter the client-wide instance.
	 */
	@Inject
	public GimSyncApiClient(GimSyncConfig config, Gson gson, OkHttpClient okHttpClient,
		ScheduledExecutorService retryExecutor)
	{
		this.config = config;
		this.gson = gson;
		this.retryExecutor = retryExecutor;
		this.httpClient = okHttpClient.newBuilder()
			.connectTimeout(CONNECT_TIMEOUT_MS, TimeUnit.MILLISECONDS)
			.readTimeout(REQUEST_TIMEOUT_MS, TimeUnit.MILLISECONDS)
			.callTimeout(REQUEST_TIMEOUT_MS, TimeUnit.MILLISECONDS)
			.build();
	}

	public void sendBankSync(BankSyncPayload payload)
	{
		Map<String, Integer> stacksPerSource = new LinkedHashMap<>();
		payload.getItems().forEach((source, items) -> stacksPerSource.put(source, items.size()));

		StringBuilder summary = new StringBuilder("Bank — ")
			.append(payload.getTotalItemCount())
			.append(" stack(s) across ")
			.append(stacksPerSource.size())
			.append(" source(s)");
		stacksPerSource.forEach((source, count) ->
			summary.append("\n• ").append(source).append(": ").append(count));

		upload("bank", summary.toString(), payload.toJson(gson),
			payload.getPlayerUsername(), null);
	}

	public void sendTimersSync(List<TimerSyncItem> timers, String player)
	{
		upload("timers", "Farming timers — " + timers.size() + " active patch(es)",
			TimersSyncPayload.toJson(timers), player, null);
	}

	public void sendSlayerSync(SlayerSyncPayload payload, Runnable onSuccess)
	{
		SlayerSyncPayload.State state = payload.getState();
		StringBuilder summary = new StringBuilder("Slayer — ")
			.append(state == null || state.getTaskName() == null ? "no task" : state.getTaskName());
		if (state != null)
		{
			summary.append(" (").append(state.getAmountRemaining()).append(" left)");
		}
		if (payload.getEvents() != null && !payload.getEvents().isEmpty())
		{
			summary.append(" • ").append(payload.getEvents().size()).append(" event(s)");
		}

		upload("slayer", summary.toString(), payload.toJson(gson),
			payload.getPlayerUsername(), onSuccess);
	}

	public void sendKingdomSync(KingdomSyncPayload payload)
	{
		upload("kingdom",
			"Kingdom — approval " + payload.getApprovalPoints() + "/127, coffer "
				+ payload.getCoffer() + " gp",
			payload.toJson(gson), payload.getPlayerUsername(), null);
	}

	/**
	 * Uploads levels and XP for every skill, which is what the dashboard's
	 * skill-tab panel renders.
	 */
	public void sendSkillsSync(PlayerSkillsSyncPayload payload, Runnable onSuccess)
	{
		upload("skills",
			"Skills — total " + payload.getTotalLevel() + ", combat " + payload.getCombatLevel(),
			payload.toJson(gson), payload.getPlayer(), onSuccess);
	}

	/**
	 * Uploads a position for the group map. Carries the player so each member
	 * keeps their own record ("<source>::<player>") rather than sharing one.
	 */
	public void sendLocationSync(LocationSyncPayload payload)
	{
		upload("location",
			"Location — " + payload.getX() + "," + payload.getY()
				+ " plane " + payload.getPlane(),
			payload.toJson(gson), payload.getPlayerUsername(), null);
	}

	/**
	 * Collection log: the item ids a member has unlocked.
	 */
	public void sendCollectionLogSync(CollectionLogSyncPayload payload)
	{
		upload("collectionlog",
			"Collection log — " + payload.getItemCount() + " item(s)",
			payload.toJson(gson), payload.getPlayerUsername(), null);
	}

	/** Combat achievement tasks completed, as the client reports them. */
	public void sendCombatAchievementsSync(CombatAchievementsSyncPayload payload)
	{
		final int completed = payload.getCombatAchievements() == null
			? 0 : payload.getCombatAchievements().size();
		upload("combatachievements",
			"Combat achievements — " + completed + " completed",
			payload.toJson(gson), payload.getPlayerUsername(), null);
	}

	/** Quest states; the dashboard counts the completed ones. */
	public void sendQuestsSync(QuestsSyncPayload payload)
	{
		int completed = 0;
		if (payload.getQuests() != null)
		{
			for (Integer state : payload.getQuests().values())
			{
				if (state != null && state > 0)
				{
					completed++;
				}
			}
		}
		upload("quests", "Quests — " + completed + " completed",
			payload.toJson(gson), payload.getPlayerUsername(), null);
	}

	/** Boss kill counts. */
	public void sendKillCountsSync(KillCountsSyncPayload payload)
	{
		final int bosses = payload.getKillCounts() == null ? 0 : payload.getKillCounts().size();
		upload("killcounts", "Kill counts — " + bosses + " boss(es) tracked",
			payload.toJson(gson), payload.getPlayerUsername(), null);
	}

	/** Cumulative loot records from RuneLite's loot tracker. */
	public void sendLootSync(LootSyncPayload payload)
	{
		final int records = payload.getLootRecords() == null ? 0 : payload.getLootRecords().size();
		upload("loot", "Loot — " + records + " record(s)",
			payload.toJson(gson), payload.getPlayerUsername(), null);
	}

	/**
	 * Individual drops as they happen. These are what feed the luck calculation:
	 * each carries the NPC and the kill count at the time of the drop, so the
	 * server can compare what was received against what the drop rate predicts.
	 */
	public void sendLootDrops(List<LootDropPayload> drops)
	{
		if (drops == null || drops.isEmpty())
		{
			return;
		}
		final LootDropPayload first = drops.get(0);
		final String npc = first.getNpcName() == null ? "unknown" : first.getNpcName();
		upload("lootdrops", "Loot drops — " + drops.size() + " from " + npc,
			gson.toJson(drops), first.getPlayerUsername(), null);
	}

	/** The last failed group-map read's status, so a bad key is logged once, not every poll. */
	private volatile String lastMembersFailure;

	/** The server URL last refused as plain HTTP to a public host, so it is logged once. */
	private volatile String lastPlaintextRefused;

	/**
	 * Reads {@code GET <url>/api/members}, the group's positions as the web map
	 * shows them, and hands the JSON body to {@code onBody} on OkHttp's thread.
	 *
	 * <p>A member's password only works for reads together with their name, so it
	 * goes as HTTP Basic ({@code player:password}). It is sent as {@code X-Api-Key}
	 * as well, which is how the server recognises the admin's key if that is what is set.
	 * Failures are not retried: the next poll is a few seconds away.
	 */
	public void fetchGroupMembers(String player, Consumer<String> onBody)
	{
		String baseUrl = config.apiBaseUrl();
		if (baseUrl == null || baseUrl.isBlank())
		{
			return;
		}
		final String url = stripTrailingSlash(baseUrl.trim()) + "/api/members";
		if (plaintextToRemote(url))
		{
			noteMembersFailure("not reading the group map from " + url + ": plain HTTP to a host "
				+ "outside your network, so your password would cross the internet in the clear. "
				+ "Use https:// or a private address.");
			return;
		}
		Request.Builder builder;
		try
		{
			builder = new Request.Builder().url(url).get();
		}
		catch (IllegalArgumentException e)
		{
			noteMembersFailure("invalid server URL '" + url + "': " + e.getMessage());
			return;
		}
		String apiKey = config.apiKey();
		if (apiKey != null && !apiKey.isBlank())
		{
			builder.header("X-Api-Key", apiKey.trim());
			if (player != null && !player.isBlank())
			{
				builder.header("Authorization",
					Credentials.basic(player.replace('\u00A0', ' ').trim(), apiKey.trim()));
			}
		}

		httpClient.newCall(builder.build()).enqueue(new Callback()
		{
			@Override
			public void onFailure(Call call, IOException e)
			{
				noteMembersFailure(e.toString());
			}

			@Override
			public void onResponse(Call call, Response response)
			{
				try (ResponseBody responseBody = response.body())
				{
					String text = responseBody == null ? "" : responseBody.string();
					if (response.code() >= 200 && response.code() < 300)
					{
						lastMembersFailure = null;
						onBody.accept(text);
						return;
					}
					noteMembersFailure("HTTP " + response.code()
						+ (response.code() == 401 ? " (check the password and your OSRS name's account)" : ""));
				}
				catch (IOException e)
				{
					noteMembersFailure("reading the response failed: " + e);
				}
			}
		});
	}

	private void noteMembersFailure(String reason)
	{
		if (!reason.equals(lastMembersFailure))
		{
			lastMembersFailure = reason;
			log.warn("GIM Sync: could not read the group map: {}", reason);
		}
	}

	/**
	 * Forgets what was last uploaded so the next submit sends even unchanged
	 * contents. Used by an explicit re-sync.
	 */
	public void clearDedupeCache()
	{
		lastSentBySource.clear();
	}

	/** Forgets the dedupe state. Kept for parity with the old transport. */
	public void reset()
	{
		lastSentBySource.clear();
	}

	private void upload(String source, String summary, String json, String player, Runnable onSuccess)
	{
		String baseUrl = config.apiBaseUrl();
		if (baseUrl == null || baseUrl.isBlank())
		{
			log.debug("GIM Sync: no server URL configured, skipping {} upload", source);
			return;
		}
		if (refusePlaintext(baseUrl.trim()))
		{
			return;
		}

		String fingerprint = summary + '\u0000' + json;
		String key = source + '\u0000' + (player == null ? "" : player);
		if (fingerprint.equals(lastSentBySource.get(key)))
		{
			log.debug("GIM Sync: {} unchanged since the last upload, skipping", source);
			if (onSuccess != null)
			{
				onSuccess.run();
			}
			return;
		}

		String url = stripTrailingSlash(baseUrl.trim()) + "/sync/" + source;
		String body = buildBody(source, summary, json, player);

		// Reserve the fingerprint before sending. Two rapid triggers (say the bank
		// interface opening twice) would otherwise both pass the check above and
		// double-post, because the map is only written once a response arrives.
		lastSentBySource.put(key, fingerprint);

		dispatch(url, source, key, fingerprint, body, onSuccess, new AtomicInteger());
	}

	/**
	 * Sends one upload, retrying a failed attempt with backoff. A 2xx response
	 * marks the payload as sent; a non-retryable 4xx is logged and dropped so a
	 * misconfigured key does not hammer the server.
	 */
	private void dispatch(String url, String source, String key, String fingerprint, String body,
		Runnable onSuccess, AtomicInteger attempt)
	{
		Request request;
		try
		{
			request = buildRequest(url, body);
		}
		catch (IllegalArgumentException e)
		{
			// Same rule as every other failure path: release the reservation, or
			// this payload is remembered as "already sent" and never retried - so
			// fixing the URL afterwards would not resend it. A scheme-less URL
			// reserved the fingerprint and bailed here, which silently ate the
			// skills and timers uploads for the rest of the session.
			lastSentBySource.remove(key, fingerprint);
			log.warn("GIM Sync: invalid server URL '{}': {}", url, e.getMessage());
			return;
		}

		httpClient.newCall(request).enqueue(new Callback()
		{
			@Override
			public void onFailure(Call call, IOException e)
			{
				retry(url, source, key, fingerprint, body, onSuccess, attempt, e.toString());
			}

			@Override
			public void onResponse(Call call, Response response)
			{
				// The body must be read and closed or the connection is never
				// returned to the pool; body() is nullable in OkHttp 3.x.
				try (ResponseBody responseBody = response.body())
				{
					String text = responseBody == null ? "" : responseBody.string();
					int code = response.code();
					if (code >= 200 && code < 300)
					{
						lastSentBySource.put(key, fingerprint);
						if (onSuccess != null)
						{
							onSuccess.run();
						}
						return;
					}

					if (code >= 500)
					{
						retry(url, source, key, fingerprint, body, onSuccess, attempt,
							"HTTP " + code + " " + text);
						return;
					}

					// A rejected upload should not block a later attempt at the same
					// contents (the user has probably just fixed the URL or key).
					lastSentBySource.remove(key, fingerprint);
					log.warn("GIM Sync: {} upload rejected ({}): {}", source, code, text);
				}
				catch (IOException e)
				{
					retry(url, source, key, fingerprint, body, onSuccess, attempt,
						"reading the response failed: " + e);
				}
			}
		});
	}

	private void retry(String url, String source, String key, String fingerprint, String body,
		Runnable onSuccess, AtomicInteger attempt, String reason)
	{
		int made = attempt.incrementAndGet();
		if (made >= MAX_ATTEMPTS)
		{
			// Release the reservation so the next trigger retries this content.
			lastSentBySource.remove(key, fingerprint);
			log.warn("GIM Sync: {} upload failed after {} attempts, giving up: {}",
				source, made, reason);
			return;
		}

		long delay = RETRY_DELAY_SECONDS[Math.min(made - 1, RETRY_DELAY_SECONDS.length - 1)];
		log.debug("GIM Sync: {} upload failed ({}), retrying in {}s", source, reason, delay);
		retryExecutor.schedule(() ->
			dispatch(url, source, key, fingerprint, body, onSuccess, attempt), delay, TimeUnit.SECONDS);
	}

	private Request buildRequest(String url, String body)
	{
		Request.Builder builder = new Request.Builder()
			.url(url)
			.header("Content-Type", "application/json")
			.post(RequestBody.create(JSON_MEDIA_TYPE, body));

		// upload() has already refused plain HTTP to a public host, so this is never one.
		String apiKey = config.apiKey();
		if (apiKey != null && !apiKey.isBlank())
		{
			builder.header("X-Api-Key", apiKey.trim());
		}

		return builder.build();
	}

	/** Wraps a source's raw payload in the envelope the server stores. */
	private String buildBody(String source, String summary, String json, String player)
	{
		Map<String, Object> envelope = new LinkedHashMap<>();
		envelope.put("source", source);
		envelope.put("player", player == null || player.isBlank() ? null : player);
		envelope.put("summary", summary);
		envelope.put("timestamp", Instant.now().toString());
		envelope.put("payload", parseOrRaw(json));
		return gson.toJson(envelope);
	}

	/** Keeps the payload as real JSON when it parses; otherwise sends it as text. */
	@SuppressWarnings("deprecation")
	private static JsonElement parseOrRaw(String json)
	{
		try
		{
			// Gson 2.8.x ships with RuneLite, which predates JsonParser.parseString.
			return new JsonParser().parse(json);
		}
		catch (RuntimeException e)
		{
			return new com.google.gson.JsonPrimitive(json);
		}
	}

	/**
	 * Uploads to plain HTTP on a public host are not sent at all: the key would cross the
	 * internet in the clear, and so would the payload (bank, location, ...), and without
	 * the key the server would only reject it. Nothing is recorded as sent, so once the URL
	 * is fixed the next sync (and the settings-change re-send) delivers everything.
	 * Logged once per URL rather than per upload: location alone uploads every few seconds.
	 */
	private boolean refusePlaintext(String baseUrl)
	{
		if (!plaintextToRemote(baseUrl))
		{
			lastPlaintextRefused = null;
			return false;
		}
		if (!baseUrl.equals(lastPlaintextRefused))
		{
			lastPlaintextRefused = baseUrl;
			log.warn("GIM Sync: not uploading to {}: plain HTTP to a host outside your network, "
				+ "so your password and data would cross the internet in the clear. Use https:// "
				+ "or a private address.", baseUrl);
		}
		return true;
	}

	/**
	 * True when this URL is plain HTTP to a host that is not on a private network, so
	 * anything attached to the request — the member's password as HTTP Basic, the group
	 * key as {@code X-Api-Key} — would cross the internet in the clear.
	 *
	 * <p>The server speaks plain HTTP only, so a remote host has to be reached through
	 * something that terminates TLS. Loopback, RFC1918, the Tailscale CGNAT range and
	 * MagicDNS names are not a risk: that traffic never leaves a network you control.
	 *
	 * <p>An unparseable URL is not reported here; the request itself reports it.
	 */
	static boolean plaintextToRemote(String url)
	{
		if (url == null || url.isBlank())
		{
			return false;
		}
		HttpUrl parsed = HttpUrl.parse(url.trim());
		if (parsed == null || !"http".equals(parsed.scheme()))
		{
			return false;
		}
		return !isPrivateHost(parsed.host());
	}

	private static boolean isPrivateHost(String host)
	{
		String h = host.toLowerCase(Locale.ROOT);
		if (h.startsWith("[") && h.endsWith("]"))
		{
			h = h.substring(1, h.length() - 1);
		}
		if (h.equals("localhost") || h.endsWith(".localhost") || h.endsWith(".local")
			|| h.endsWith(".lan") || h.endsWith(".home") || h.endsWith(".internal")
			|| h.endsWith(".ts.net"))
		{
			return true;
		}
		if (h.indexOf(':') >= 0)
		{
			// IPv6: loopback, plus unique-local (Tailscale's range is inside fd00::/8).
			return h.equals("::1") || h.startsWith("fd") || h.startsWith("fc");
		}
		String[] parts = h.split("\\.");
		if (parts.length != 4)
		{
			return false;   // an ordinary hostname, so it is out on the internet
		}
		int[] octet = new int[4];
		for (int i = 0; i < 4; i++)
		{
			try
			{
				octet[i] = Integer.parseInt(parts[i]);
			}
			catch (NumberFormatException e)
			{
				return false;
			}
			if (octet[i] < 0 || octet[i] > 255)
			{
				return false;
			}
		}
		return octet[0] == 127
			|| octet[0] == 10
			|| (octet[0] == 192 && octet[1] == 168)
			|| (octet[0] == 172 && octet[1] >= 16 && octet[1] <= 31)
			|| (octet[0] == 100 && octet[1] >= 64 && octet[1] <= 127);   // Tailscale CGNAT
	}

	private static String stripTrailingSlash(String url)
	{
		int end = url.length();
		while (end > 0 && url.charAt(end - 1) == '/')
		{
			end--;
		}
		return url.substring(0, end);
	}
}
