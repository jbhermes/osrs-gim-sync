package com.gimsync;

import java.awt.AlphaComposite;
import java.awt.Color;
import java.awt.Font;
import java.awt.FontMetrics;
import java.awt.Graphics2D;
import java.awt.RenderingHints;
import java.awt.geom.Area;
import java.awt.geom.Ellipse2D;
import java.awt.image.BufferedImage;
import java.util.regex.Pattern;
import net.runelite.api.Point;
import net.runelite.client.ui.FontManager;

/**
 * Draws a group member's world map marker to match the server's web map
 * ({@code /map}, the {@code .dot} styles in {@code server/app.py}): a 12px dot in
 * the member's own colour with a 2px black ring and a soft glow, their name to
 * the right in yellow with a hard black outline, and hitpoints and prayer bars
 * under the name. A member who has stopped sending is drawn grey, without the
 * glow or the bars, as the web map does.
 *
 * <p>The web dot pulses; this one is a still image, since the world map only
 * redraws what it is given.
 */
final class GroupMapMarker
{
	static final Color DEFAULT_COLOR = Color.decode("#5fd18a");
	static final Color STALE_COLOR = Color.decode("#8b8f98");
	private static final Color LABEL = new Color(0xFF, 0xFF, 0x00);
	private static final Color STALE_LABEL = Color.decode("#d8d8d8");
	private static final Color HP_FILL = Color.decode("#3fd13f");
	private static final Color HP_EMPTY = Color.decode("#b81c1c");
	private static final Color PRAYER_FILL = Color.decode("#3fa7ff");
	private static final Pattern HEX = Pattern.compile("#[0-9a-fA-F]{6}");

	/** Dot radius, ring width and glow reach, in pixels (CSS: 12px, 2px, 8px blur). */
	private static final int DOT_R = 6;
	private static final int RING = 2;
	private static final int GLOW = 4;
	/** Room around the dot's centre for the glow. */
	private static final int PAD = DOT_R + RING + GLOW;
	/** Label and bars start this far right of the dot's centre (CSS: left:13px). */
	private static final int TEXT_DX = 13;
	/** Label box top, relative to the dot's centre (CSS: top:-9px). */
	private static final int LABEL_DY = -9;
	/** Bars: top relative to the centre, width, height of each, gap between. */
	private static final int BARS_DY = 8;
	private static final int BAR_W = 46;
	private static final int BAR_H = 4;
	private static final int BAR_GAP = 2;

	private GroupMapMarker()
	{
	}

	/** An image plus the pixel inside it that sits on the member's tile. */
	static final class Rendered
	{
		final BufferedImage image;
		final Point anchor;

		Rendered(BufferedImage image, Point anchor)
		{
			this.image = image;
			this.anchor = anchor;
		}
	}

	/** The member's colour, or the server's default green for a missing or malformed one. */
	static Color parseColor(String hex)
	{
		return hex != null && HEX.matcher(hex).matches() ? Color.decode(hex) : DEFAULT_COLOR;
	}

	/**
	 * @param hp and the other vitals may be null; the bars are drawn only for a live
	 *           member with a known maximum, as on the web map
	 */
	static Rendered render(String name, String colorHex, boolean live,
		Integer hp, Integer maxHp, Integer prayer, Integer maxPrayer)
	{
		return render(FontManager.getRunescapeBoldFont(), name, colorHex, live,
			hp, maxHp, prayer, maxPrayer);
	}

	static Rendered render(Font font, String name, String colorHex, boolean live,
		Integer hp, Integer maxHp, Integer prayer, Integer maxPrayer)
	{
		final String label = name == null ? "" : name;
		final boolean bars = live && hp != null && maxHp != null && maxHp > 0;

		// Measure the label on a throwaway graphics so the image can be sized to fit.
		BufferedImage probe = new BufferedImage(1, 1, BufferedImage.TYPE_INT_ARGB);
		Graphics2D pg = probe.createGraphics();
		pg.setFont(font);
		FontMetrics fm = pg.getFontMetrics();
		pg.dispose();
		final int textW = fm.stringWidth(label);

		final int cx = PAD;
		final int cy = PAD;
		final int labelTop = cy + LABEL_DY;
		final int labelBottom = labelTop + fm.getAscent() + fm.getDescent() + 1;
		final int barsBottom = bars ? cy + BARS_DY + BAR_H * 2 + BAR_GAP + 1 : 0;
		final int width = cx + TEXT_DX + Math.max(textW + 2, bars ? BAR_W + 1 : 0) + 1;
		final int height = Math.max(cy + PAD, Math.max(labelBottom, barsBottom) + 1);

		BufferedImage img = new BufferedImage(width, height, BufferedImage.TYPE_INT_ARGB);
		Graphics2D g = img.createGraphics();
		g.setRenderingHint(RenderingHints.KEY_ANTIALIASING, RenderingHints.VALUE_ANTIALIAS_ON);

		final Color fill = live ? parseColor(colorHex) : STALE_COLOR;
		if (live)
		{
			// box-shadow: 0 0 8px <colour> - a soft halo, faked with fading rings.
			for (int r = DOT_R + RING + GLOW; r > DOT_R + RING; r--)
			{
				int step = DOT_R + RING + GLOW + 1 - r;
				g.setColor(new Color(fill.getRed(), fill.getGreen(), fill.getBlue(), 28 * step));
				g.fillOval(cx - r, cy - r, r * 2, r * 2);
			}
		}
		else
		{
			g.setComposite(AlphaComposite.getInstance(AlphaComposite.SRC_OVER, 0.8f));
		}
		// The ring is a hollow band rather than a black disc under the dot: CSS's
		// opacity fades dot and ring as one, so a faded dot must not show black through.
		Ellipse2D inner = new Ellipse2D.Double(cx - DOT_R, cy - DOT_R, DOT_R * 2, DOT_R * 2);
		Area ring = new Area(new Ellipse2D.Double(cx - DOT_R - RING, cy - DOT_R - RING,
			(DOT_R + RING) * 2, (DOT_R + RING) * 2));
		ring.subtract(new Area(inner));
		g.setColor(Color.BLACK);
		g.fill(ring);
		g.setColor(fill);
		g.fill(inner);
		g.setComposite(AlphaComposite.SrcOver);

		// The game's own font, which is not antialiased.
		g.setRenderingHint(RenderingHints.KEY_TEXT_ANTIALIASING, RenderingHints.VALUE_TEXT_ANTIALIAS_OFF);
		g.setFont(font);
		final int tx = cx + TEXT_DX;
		final int baseline = labelTop + fm.getAscent();
		g.setColor(Color.BLACK);
		for (int dx = -1; dx <= 1; dx++)
		{
			for (int dy = -1; dy <= 1; dy++)
			{
				if (dx != 0 || dy != 0)
				{
					g.drawString(label, tx + dx, baseline + dy);
				}
			}
		}
		g.setColor(live ? LABEL : STALE_LABEL);
		g.drawString(label, tx, baseline);

		if (bars)
		{
			int top = cy + BARS_DY;
			drawBar(g, tx, top, HP_EMPTY, HP_FILL, hp, maxHp);
			drawBar(g, tx, top + BAR_H + BAR_GAP, Color.BLACK, PRAYER_FILL,
				prayer == null ? 0 : prayer, maxPrayer == null ? 0 : maxPrayer);
		}
		g.dispose();
		return new Rendered(img, new Point(cx, cy));
	}

	private static void drawBar(Graphics2D g, int x, int y, Color empty, Color full, int value, int max)
	{
		g.setColor(Color.BLACK);
		g.fillRect(x - 1, y - 1, BAR_W + 2, BAR_H + 2);
		g.setColor(empty);
		g.fillRect(x, y, BAR_W, BAR_H);
		int w = max > 0 ? (int) Math.round(BAR_W * Math.max(0, Math.min(1.0, value / (double) max))) : 0;
		g.setColor(full);
		g.fillRect(x, y, w, BAR_H);
	}
}
