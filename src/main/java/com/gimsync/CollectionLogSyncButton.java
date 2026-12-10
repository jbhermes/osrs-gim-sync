/*
 * Adapted from WikiSync's SyncButtonManager (https://github.com/weirdgloop/WikiSync).
 *
 * Copyright (c) 2021, andmcadams
 * All rights reserved.
 *
 * Redistribution and use in source and binary forms, with or without
 * modification, are permitted provided that the following conditions are met:
 *
 * 1. Redistributions of source code must retain the above copyright notice, this
 *    list of conditions and the following disclaimer.
 *
 * 2. Redistributions in binary form must reproduce the above copyright notice,
 *    this list of conditions and the following disclaimer in the documentation
 *    and/or other materials provided with the distribution.
 *
 * THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
 * AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
 * IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
 * DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
 * FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
 * DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
 * SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
 * CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
 * OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
 * OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
 */
package com.gimsync;

import javax.inject.Inject;
import javax.inject.Singleton;
import net.runelite.api.Client;
import net.runelite.api.FontID;
import net.runelite.api.SpriteID;
import net.runelite.api.gameval.InterfaceID;
import net.runelite.api.widgets.JavaScriptCallback;
import net.runelite.api.widgets.Widget;
import net.runelite.api.widgets.WidgetPositionMode;
import net.runelite.api.widgets.WidgetTextAlignment;
import net.runelite.api.widgets.WidgetType;

/**
 * The "GIM Sync" button in the collection log's top bar, next to Search. Clicking it is
 * the player asking for the sync; nothing here runs on its own.
 *
 * <p>Drawn like WikiSync's button, with two differences so both plugins can be installed:
 * it sits to the left of any button already on that row instead of at a fixed spot, and
 * it only ever hides its own widgets (WikiSync's cleanup deletes every dynamic child of
 * the log, ours included; the monitor re-adds ours after it on each log setup).
 * Call everything here on the client thread.
 */
@Singleton
class CollectionLogSyncButton
{
	private static final int[] SPRITES_INACTIVE = {
		SpriteID.DIALOG_BACKGROUND,
		SpriteID.WORLD_MAP_BUTTON_METAL_CORNER_TOP_LEFT,
		SpriteID.WORLD_MAP_BUTTON_METAL_CORNER_TOP_RIGHT,
		SpriteID.WORLD_MAP_BUTTON_METAL_CORNER_BOTTOM_LEFT,
		SpriteID.WORLD_MAP_BUTTON_METAL_CORNER_BOTTOM_RIGHT,
		SpriteID.WORLD_MAP_BUTTON_EDGE_LEFT,
		SpriteID.WORLD_MAP_BUTTON_EDGE_TOP,
		SpriteID.WORLD_MAP_BUTTON_EDGE_RIGHT,
		SpriteID.WORLD_MAP_BUTTON_EDGE_BOTTOM,
	};
	private static final int[] SPRITES_ACTIVE = {
		SpriteID.RESIZEABLE_MODE_SIDE_PANEL_BACKGROUND,
		SpriteID.EQUIPMENT_BUTTON_METAL_CORNER_TOP_LEFT_HOVERED,
		SpriteID.EQUIPMENT_BUTTON_METAL_CORNER_TOP_RIGHT_HOVERED,
		SpriteID.EQUIPMENT_BUTTON_METAL_CORNER_BOTTOM_LEFT_HOVERED,
		SpriteID.EQUIPMENT_BUTTON_METAL_CORNER_BOTTOM_RIGHT_HOVERED,
		SpriteID.EQUIPMENT_BUTTON_EDGE_LEFT_HOVERED,
		SpriteID.EQUIPMENT_BUTTON_EDGE_TOP_HOVERED,
		SpriteID.EQUIPMENT_BUTTON_EDGE_RIGHT_HOVERED,
		SpriteID.EQUIPMENT_BUTTON_EDGE_BOTTOM_HOVERED,
	};
	private static final int FONT_COLOUR_INACTIVE = 0xd6d6d6;
	private static final int FONT_COLOUR_ACTIVE = 0xffffff;
	private static final int CLOSE_BUTTON_OFFSET = 28;
	static final int BUTTON_WIDTH = 71;
	static final int BUTTON_GAP = 5;
	private static final int CORNER = 9;

	private final Client client;

	// Our widgets from the last add (9 border sprites, then the text); null when none.
	private Widget[] widgets;
	// The draggable top bar's width before we shrank it, and what we shrank it to, so a
	// second add without a fresh log setup does not shrink it twice.
	private Widget shrunkTopbar;
	private int topbarWidthBefore;
	private int topbarWidthAfter;

	@Inject
	CollectionLogSyncButton(Client client)
	{
		this.client = client;
	}

	/** Distance from the log's right edge for our button, given the buttons already there. */
	static int offsetFromRight(int buttonsAlreadyOnRow)
	{
		return CLOSE_BUTTON_OFFSET + BUTTON_GAP + buttonsAlreadyOnRow * (BUTTON_WIDTH + BUTTON_GAP);
	}

	/** Adds (or re-adds) the button to an open collection log. Does nothing if it is closed. */
	void add(Runnable onClick)
	{
		remove();
		Widget parent = client.getWidget(InterfaceID.Collection.UNIVERSE);
		Widget search = client.getWidget(InterfaceID.Collection.SEARCH_TOGGLE);
		Widget container = client.getWidget(InterfaceID.Collection.INFINITY);
		Widget[] containerChildren = container == null ? null : container.getChildren();
		if (parent == null || search == null || containerChildren == null
			|| containerChildren.length == 0 || containerChildren[0] == null)
		{
			return;
		}
		Widget topbar = containerChildren[0];

		final int w = BUTTON_WIDTH;
		final int h = search.getOriginalHeight();
		final int x = offsetFromRight(otherButtonsOnRow(parent, search.getOriginalY()));
		final int y = search.getOriginalY();
		final int yMode = search.getYPositionMode();

		Widget[] sprites = new Widget[9];
		sprites[0] = sprite(parent, 0, x, y, w, h).setYPositionMode(yMode);
		sprites[1] = sprite(parent, 1, x + w - CORNER, y, CORNER, CORNER);
		sprites[2] = sprite(parent, 2, x, y, CORNER, CORNER);
		sprites[3] = sprite(parent, 3, x + w - CORNER, y + h - CORNER, CORNER, CORNER);
		sprites[4] = sprite(parent, 4, x, y + h - CORNER, CORNER, CORNER);
		sprites[5] = sprite(parent, 5, x + w - 9, y + CORNER, 9, 4);   // left edge
		sprites[7] = sprite(parent, 7, x, y + CORNER, 9, 4);           // right edge
		sprites[6] = sprite(parent, 6, x + CORNER, y, 53, 9);          // top edge
		sprites[8] = sprite(parent, 8, x + CORNER, y + h - 9, 53, 9);  // bottom edge
		for (Widget s : sprites)
		{
			s.revalidate();
		}

		Widget text = parent.createChild(-1, WidgetType.TEXT)
			.setText("GIM Sync")
			.setTextColor(FONT_COLOUR_INACTIVE)
			.setFontId(FontID.PLAIN_11)
			.setTextShadowed(true)
			.setXPositionMode(WidgetPositionMode.ABSOLUTE_RIGHT)
			.setXTextAlignment(WidgetTextAlignment.CENTER)
			.setYTextAlignment(WidgetTextAlignment.CENTER)
			.setPos(x, y)
			.setSize(w, h)
			.setYPositionMode(yMode);
		text.revalidate();
		text.setHasListener(true);
		text.setOnMouseOverListener((JavaScriptCallback) ev -> paint(sprites, text, true));
		text.setOnMouseLeaveListener((JavaScriptCallback) ev -> paint(sprites, text, false));
		text.setAction(0, "Sync your collection log with GIM Sync");
		text.setOnOpListener((JavaScriptCallback) ev -> onClick.run());

		widgets = new Widget[10];
		System.arraycopy(sprites, 0, widgets, 0, 9);
		widgets[9] = text;

		// Shrink the draggable top bar so it does not cover the button. Each button on the
		// row takes BUTTON_WIDTH + BUTTON_GAP of it.
		int before = topbar.getOriginalWidth();
		if (topbar == shrunkTopbar && before == topbarWidthAfter)
		{
			before = topbarWidthBefore;   // still shrunk from our last add: start from before that
		}
		shrunkTopbar = topbar;
		topbarWidthBefore = before;
		topbarWidthAfter = before - (w + BUTTON_GAP);
		topbar.setOriginalWidth(topbarWidthAfter);
		topbar.revalidate();
		parent.revalidate();
	}

	/** Hides our widgets, if any. Never deletes the parent's other children. */
	void remove()
	{
		if (widgets == null)
		{
			return;
		}
		for (Widget wgt : widgets)
		{
			if (wgt != null)
			{
				wgt.setHidden(true);
			}
		}
		widgets = null;
	}

	private Widget sprite(Widget parent, int index, int x, int y, int width, int height)
	{
		return parent.createChild(-1, WidgetType.GRAPHIC)
			.setSpriteId(SPRITES_INACTIVE[index])
			.setXPositionMode(WidgetPositionMode.ABSOLUTE_RIGHT)
			.setSize(width, height)
			.setPos(x, y);
	}

	private static void paint(Widget[] sprites, Widget text, boolean active)
	{
		int[] ids = active ? SPRITES_ACTIVE : SPRITES_INACTIVE;
		for (int i = 0; i < sprites.length; i++)
		{
			sprites[i].setSpriteId(ids[i]);
		}
		text.setTextColor(active ? FONT_COLOUR_ACTIVE : FONT_COLOUR_INACTIVE);
	}

	/** Other plugins' buttons on the Search row: visible right-anchored text widgets at its height. */
	private static int otherButtonsOnRow(Widget parent, int y)
	{
		Widget[] children = parent.getDynamicChildren();
		if (children == null)
		{
			return 0;
		}
		int count = 0;
		for (Widget child : children)
		{
			if (child != null && !child.isHidden()
				&& child.getType() == WidgetType.TEXT
				&& child.getXPositionMode() == WidgetPositionMode.ABSOLUTE_RIGHT
				&& child.getOriginalY() == y)
			{
				count++;
			}
		}
		return count;
	}
}
