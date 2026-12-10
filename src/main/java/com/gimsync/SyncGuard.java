package com.gimsync;

import net.runelite.api.Client;
import net.runelite.api.GameState;
import net.runelite.api.Player;

/**
 * Shared pre-sync validation checks used by all monitors.
 */
public final class SyncGuard {

	private SyncGuard() {
	}

	/** True when a self-hosted server URL is configured. */
	public static boolean hasServer(GimSyncConfig config) {
		String url = config.apiBaseUrl();
		return url != null && !url.isBlank();
	}

	/**
	 * Returns true when a ConfigChanged event represents a complete server URL
	 * being entered: the GIM Sync config group and the api_base_url item, with a
	 * value that looks like an http(s) endpoint.
	 */
	public static boolean isCompleteServerEntry(String group, String key, String newValue) {
		if (!GimSyncConfig.CONFIG_GROUP.equals(group) || !GimSyncConfig.API_BASE_URL.equals(key)) {
			return false;
		}
		String value = newValue == null ? null : newValue.trim();
		return value != null && (value.startsWith("http://") || value.startsWith("https://"));
	}

	/**
	 * True when the game-state transition is a real logout (to the login
	 * screen). Region loads, world hops and connection drops pass through
	 * LOADING / HOPPING / CONNECTION_LOST with the player still known, so they
	 * are not logouts and must not trigger final syncs or session resets.
	 */
	public static boolean isLogout(GameState previous, GameState next) {
		boolean nextIsLogin = next == GameState.LOGIN_SCREEN || next == GameState.LOGIN_SCREEN_AUTHENTICATOR;
		boolean previousWasLogin = previous == GameState.LOGIN_SCREEN || previous == GameState.LOGIN_SCREEN_AUTHENTICATOR;
		return nextIsLogin && !previousWasLogin;
	}

	public static String getPlayerUsername(Client client) {
		Player localPlayer = client.getLocalPlayer();
		if (localPlayer == null) {
			return null;
		}
		String name = localPlayer.getName();
		if (name == null || name.isBlank()) {
			return null;
		}
		return name;
	}
}
