package com.gimsync;

/**
 * Mutable in-memory GimSyncConfig for tests.
 *
 * The real config is a RuneLite proxy backed by the user's settings file, so
 * tests get their own double: every toggle starts at the shipped default and
 * can be flipped without touching disk.
 */
public class TestGimSyncConfig implements GimSyncConfig
{
	private String apiBaseUrl = "http://localhost:8080";
	private String apiKey = "test-key";
	private boolean syncEnabled = true;
	private boolean syncStorages = true;
	private boolean syncTimers = true;
	private boolean syncSlayer = true;
	private boolean syncKingdom = true;

	@Override
	public String apiBaseUrl()
	{
		return apiBaseUrl;
	}

	public void setApiBaseUrl(String value)
	{
		this.apiBaseUrl = value;
	}

	@Override
	public String apiKey()
	{
		return apiKey;
	}

	public void setApiKey(String value)
	{
		this.apiKey = value;
	}

	@Override
	public boolean syncEnabled()
	{
		return syncEnabled;
	}

	public void setSyncEnabled(boolean value)
	{
		this.syncEnabled = value;
	}

	@Override
	public boolean syncStorages()
	{
		return syncStorages;
	}

	public void setSyncStorages(boolean value)
	{
		this.syncStorages = value;
	}

	@Override
	public boolean syncTimers()
	{
		return syncTimers;
	}

	public void setSyncTimers(boolean value)
	{
		this.syncTimers = value;
	}

	@Override
	public boolean syncSlayer()
	{
		return syncSlayer;
	}

	public void setSyncSlayer(boolean value)
	{
		this.syncSlayer = value;
	}

	@Override
	public boolean syncKingdom()
	{
		return syncKingdom;
	}

	public void setSyncKingdom(boolean value)
	{
		this.syncKingdom = value;
	}
}
