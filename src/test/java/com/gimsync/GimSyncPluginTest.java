package com.gimsync;

import net.runelite.client.RuneLite;
import net.runelite.client.externalplugins.ExternalPluginManager;

/**
 * Development launcher: runs RuneLite with GIM Sync loaded, so you can test
 * against your own server without publishing. Not part of the plugin jar.
 */
public class GimSyncPluginTest
{
	public static void main(String[] args) throws Exception
	{
		ExternalPluginManager.loadBuiltin(GimSyncPlugin.class);
		RuneLite.main(args);
	}
}
