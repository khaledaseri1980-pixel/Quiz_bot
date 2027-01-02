"""Clean PNG chart for channel statistics (Khaled 2027-01-01).

Redesigned from scratch after the old dependency-free chart proved
unreadable on a phone: tiny pixel digits, a zero over every empty
day, no titles. Now drawn with Pillow and the embedded Noto Sans
Arabic subset (same as quote images, so it renders identically on
Render): dark card, big Arabic/English titles, KPI cards, labelled
axes, value labels only where a bar exists, sparse axis labels.
Only real numbers are drawn; empty days stay empty.
"""
from __future__ import annotations

import io

BG = (15, 23, 42)          # slate-900
CARD = (30, 41, 59)        # slate-800
GRID = (51, 65, 85)        # slate-700
FG = (248, 250, 252)       # slate-50
MUTED = (148, 163, 184)    # slate-400
BLUE = (59, 130, 246)
BLUE_DIM = (37, 99, 235)
TEAL = (45, 212, 191)
TEAL_DIM = (13, 148, 136)

WIDTH = 1080
MARGIN = 56


def _display(text):
    """Shape Arabic and reorder for left-to-right drawing."""
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
        return get_display(arabic_reshaper.reshape(str(text)))
    except Exception:
        return str(text)


def _font(size, lang="ar"):
    from PIL import ImageFont

    if str(lang).lower().startswith("en"):
        import latin_font
        data = latin_font.font_bytes()
    else:
        import quote_font
        data = quote_font.font_bytes()
    return ImageFont.truetype(
        io.BytesIO(data), size,
        layout_engine=ImageFont.Layout.BASIC)


class _Chart:
    def __init__(self, height, lang):
        from PIL import Image, ImageDraw
        self.lang = "en" if str(lang).lower().startswith("en") else "ar"
        self.image = Image.new("RGB", (WIDTH, height), BG)
        self.draw = ImageDraw.Draw(self.image)

    def text(self, x, y, s, size, color=FG, align="start"):
        """Draw shaped text. align: start = reading-start edge at x
        (right for Arabic, left for English), center, or end."""
        font = _font(size, self.lang)
        shown = _display(s)
        width = self.draw.textlength(shown, font=font)
        if align == "center":
            x = x - width / 2
        elif align == "end" or (align == "start" and self.lang == "ar"):
            x = x - width
        self.draw.text((x, y), shown, font=font, fill=color)
        return width

    def start_x(self):
        return WIDTH - MARGIN if self.lang == "ar" else MARGIN

    def section_title(self, y, title, subtitle=""):
        self.text(self.start_x(), y, title, 44)
        if subtitle:
            self.text(self.start_x(), y + 58, subtitle, 30, MUTED)
            return y + 116
        return y + 72

    def kpi_cards(self, y, cards):
        """cards: [(label, value)] drawn as equal cards in a row."""
        gap = 24
        card_w = (WIDTH - 2 * MARGIN - gap * (len(cards) - 1)) \
            // len(cards)
        height = 168
        # First card at the reading-start side.
        order = cards if self.lang == "en" else list(reversed(cards))
        for i, (label, value) in enumerate(order):
            x = MARGIN + i * (card_w + gap)
            self.draw.rounded_rectangle(
                [x, y, x + card_w, y + height], radius=28, fill=CARD)
            self.text(x + card_w / 2, y + 26, value, 64,
                      align="center")
            self.text(x + card_w / 2, y + 108, label, 30, MUTED,
                      align="center")
        return y + height

    def bars(self, y, values, labels, color, color_dim,
             label_every=1, height=300):
        """Bar chart with gridlines. Value labels only on real bars;
        axis labels every `label_every` slots. Returns bottom y."""
        plot_x0, plot_x1 = MARGIN + 64, WIDTH - MARGIN
        plot_w = plot_x1 - plot_x0
        baseline = y + height
        peak = max(values) if values else 0
        top = max(peak, 1)
        # Gridlines: baseline plus two guides with tick values.
        for frac in (0.5, 1.0):
            gy = baseline - int(height * frac)
            self.draw.line([plot_x0, gy, plot_x1, gy], fill=GRID,
                           width=2)
            tick = int(round(top * frac))
            if tick:
                self.text(plot_x0 - 16, gy - 18, str(tick), 28,
                          MUTED, align="end" if self.lang == "en"
                          else "start")
        self.draw.line([plot_x0, baseline, plot_x1, baseline],
                       fill=MUTED, width=3)
        if not values:
            return baseline + 64
        slot = plot_w / len(values)
        bar_w = max(10, int(slot * 0.58))
        # Reading direction: oldest first at the start side.
        order = list(range(len(values))) if self.lang == "en" \
            else list(reversed(range(len(values))))
        for pos, i in enumerate(order):
            value = values[i]
            cx = plot_x0 + slot * pos + slot / 2
            if value:
                bar_h = max(14, int((height - 56) * value / top))
                fill = color if value == peak else color_dim
                # Pillow rejects a radius wider than half the bar
                # (24 hour bars are narrow); keep it inside.
                self.draw.rounded_rectangle(
                    [cx - bar_w / 2, baseline - bar_h,
                     cx + bar_w / 2, baseline],
                    radius=max(0, min(12, (bar_w - 2) // 2)),
                    fill=fill)
                # Square off the rounded bottom corners.
                self.draw.rectangle(
                    [cx - bar_w / 2, baseline - 12,
                     cx + bar_w / 2, baseline], fill=fill)
                self.text(cx, baseline - bar_h - 48, str(value), 34,
                          align="center")
            if labels and i < len(labels) and \
                    (len(values) - 1 - i) % label_every == 0:
                self.text(cx, baseline + 14, str(labels[i])[:12], 28,
                          MUTED, align="center")
        return baseline + 64

    def line(self, y, values, color, height=280):
        """Subscriber growth line with first/last value labels."""
        plot_x0, plot_x1 = MARGIN + 84, WIDTH - MARGIN - 44
        plot_w = plot_x1 - plot_x0
        baseline = y + height
        low, high = min(values), max(values)
        span = max(high - low, 1)
        pad = span * 0.25
        lo, hi = low - pad, high + pad
        for frac in (0.5, 1.0):
            gy = baseline - int(height * frac)
            self.draw.line([plot_x0, gy, plot_x1, gy], fill=GRID,
                           width=2)
        self.draw.line([plot_x0, baseline, plot_x1, baseline],
                       fill=MUTED, width=3)
        order = list(range(len(values))) if self.lang == "en" \
            else list(reversed(range(len(values))))
        points = []
        for pos, i in enumerate(order):
            x = plot_x0 + (plot_w * pos / max(len(values) - 1, 1))
            yy = baseline - int(height * (values[i] - lo) / (hi - lo))
            points.append((x, yy, values[i]))
        if len(points) > 1:
            self.draw.line([(p[0], p[1]) for p in points],
                           fill=color, width=6, joint="curve")
        for x, yy, _v in points:
            self.draw.ellipse([x - 9, yy - 9, x + 9, yy + 9],
                              fill=color)
        first, last = points[0], points[-1]
        self.text(first[0], first[1] - 56, str(first[2]), 34,
                  align="center")
        self.text(last[0], last[1] - 56, str(last[2]), 40,
                  align="center")
        return baseline + 40

    def png(self) -> bytes:
        out = io.BytesIO()
        self.image.save(out, format="PNG")
        return out.getvalue()


def channel_chart(posts_per_day, day_labels, posts_per_hour,
                  subscribers_history=None, lang="ar",
                  title=None) -> bytes:
    """posts_per_day: last 14 days counts; day_labels: short labels;
    posts_per_hour: 24 counts; subscribers_history: daily counts."""
    ar = not str(lang).lower().startswith("en")

    def safe(v):
        if isinstance(v, bool):
            return 0
        try:
            f = float(v)
        except (TypeError, ValueError, OverflowError):
            return 0
        if f != f or f in (float("inf"), float("-inf")):
            return 0
        return min(10 ** 12, max(0, int(f)))

    def seq(v):
        return list(v) if isinstance(v, (list, tuple)) else []

    history = [safe(v) for v in seq(subscribers_history)][:60]
    days = [safe(v) for v in seq(posts_per_day)][:31]
    raw_hours = seq(posts_per_hour)
    hours = [safe(raw_hours[h]) if h < len(raw_hours) else 0
             for h in range(24)]
    labels = [str(v)[:12] for v in seq(day_labels)][:len(days)]
    labels += [""] * (len(days) - len(labels))
    if not isinstance(title, str) or not title.strip():
        title = None
    else:
        title = title.strip()[:60]

    height = 204 + 168 + 40                     # header + KPI cards
    if len(history) >= 2:
        height += 116 + 280 + 40                # growth section
    height += 116 + 300 + 64 + 40               # posts per day
    height += 116 + 300 + 64 + 48               # posts per hour
    chart = _Chart(height, lang)

    chart.text(chart.start_x(), 48,
               title or ("إحصائيات القناة" if ar
                         else "Channel statistics"), 54)
    chart.text(chart.start_x(), 134,
               "آخر أسبوعين" if ar else "Last 14 days", 32, MUTED)

    cards = []
    if history:
        cards.append(("المشتركون" if ar else "Subscribers",
                      str(history[-1])))
    cards.append(("منشورات 14 يوم" if ar else "Posts, 14 days",
                  str(sum(days))))
    if any(hours):
        best = max(range(24), key=lambda h: hours[h])
        if ar:
            label = ("12 ليل" if best == 0 else
                     f"{best} صباح" if best < 12 else
                     "12 ظهر" if best == 12 else
                     f"{best - 12} مساء")
        else:
            label = f"{best % 12 or 12} {'AM' if best < 12 else 'PM'}"
        cards.append(("أنشط ساعة" if ar else "Busiest hour", label))
    y = chart.kpi_cards(204, cards) + 44

    if len(history) >= 2:
        delta = history[-1] - history[0]
        if ar:
            sub = (f"زيادة {delta} مشترك" if delta >= 0
                   else f"نقص {abs(delta)} مشترك")
        else:
            sub = f"Change: {delta:+d} subscribers"
        y = chart.section_title(
            y, "نمو المشتركين" if ar else "Subscriber growth", sub)
        y = chart.line(y, history, TEAL) + 40

    y = chart.section_title(
        y, "المنشورات كل يوم" if ar else "Posts per day",
        "الرقم فوق العمود هو عدد منشورات ذلك اليوم" if ar
        else "The number above a bar is that day's post count")
    y = chart.bars(y, days, labels, BLUE, BLUE_DIM,
                   label_every=2) + 40

    y = chart.section_title(
        y, "النشر حسب ساعة اليوم" if ar else "Posts by hour",
        "الساعة بتوقيتك" if ar else "Hour in your timezone")
    chart.bars(y, hours, [str(h) for h in range(24)], TEAL,
               TEAL_DIM, label_every=3)
    return chart.png()
