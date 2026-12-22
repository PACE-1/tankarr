from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import ImageDraw

from contrib import vision_balloon as vision

BLUE = np.array([40, 48, 110], dtype=np.uint8)


def oval(x=20, y=20, width=160, height=280):
    mask = np.zeros((height, width), dtype=np.uint8)
    cv2.ellipse(
        mask,
        (width // 2, height // 2),
        (width // 2 - 2, height // 2 - 2),
        0,
        0,
        360,
        1,
        -1,
    )
    return (x, y, x + width, y + height), mask, BLUE.copy()


def test_fragments_of_one_balloon_become_one_layout_area():
    bounds, whole, color = oval()
    left, right = whole.copy(), whole.copy()
    left[:, 78:] = 0
    right[:, :84] = 0
    merged = vision.merge_balloon_fragments(
        [(bounds, left, color), (bounds, right, color)], [bounds]
    )
    assert len(merged) == 1
    assert merged[0][1][140, 80] == 1
    assert merged[0][1].sum() >= whole.sum() * 0.98


def test_neighbouring_same_color_balloons_stay_separate():
    first, second = oval(), oval(x=190)
    result = vision.merge_balloon_fragments([first, second], [first[0], second[0]])
    assert len(result) == 2
    assert [shape[0] for shape in result] == [first[0], second[0]]


def test_printed_column_opening_in_oval_does_not_split_english_layout():
    bounds, whole, color = oval()
    broken = whole.copy()
    broken[:150, 95:120] = 0
    result = vision.merge_balloon_fragments([(bounds, broken, color)], [bounds])
    assert result[0][1][80, 110] == 1
    assert result[0][1].sum() >= whole.sum() * 0.98


def test_text_color_fragment_does_not_replace_balloon_background():
    shape = oval()
    fragment = (
        (60, 80, 90, 160),
        np.ones((80, 30), np.uint8),
        np.array([250, 230, 30], np.uint8),
    )
    result = vision.merge_balloon_fragments([shape, fragment], [shape[0]])
    assert len(result) == 1
    assert np.array_equal(result[0][2], BLUE)
    assert result[0][0] == shape[0]


def test_intact_outline_wins_over_a_duplicate_with_artwork_extension():
    bounds, mask, color = oval()
    extended = np.zeros((310, 160), dtype=np.uint8)
    extended[30:] = mask
    cv2.fillConvexPoly(extended, np.array([[55, 65], [80, 0], [105, 65]]), 1)
    duplicate = ((20, -10, 180, 300), extended, color)
    result = vision.merge_balloon_fragments(
        [(bounds, mask, color), duplicate], [bounds]
    )
    assert len(result) == 1
    assert result[0][0] == bounds
    assert np.array_equal(result[0][1], mask)


def test_narrow_oval_fragment_does_not_leave_the_last_text_column():
    bounds, complete, color = oval(width=180)
    complete[125:145, 172:] = 0
    narrow = oval(width=150)
    result = vision.merge_balloon_fragments(
        [(bounds, complete, color), narrow], [bounds]
    )
    assert len(result) == 1
    assert result[0][0] == bounds
    # The rightmost text column lies inside the full balloon, outside the
    # deceptively regular narrower fragment.
    assert result[0][1][160, 165] == 1
    assert result[0][1][0, 0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [[40, 48, 110], [220, 0, 30], [190, 170, 220]])
@pytest.mark.parametrize("empty_guidance", [False, True])
async def test_render_groups_all_columns_and_keeps_unassigned_regions(
    monkeypatch, background, empty_guidance
):
    source = np.full((900, 700, 3), 160, np.uint8)
    bounds, mask, color = oval(x=30, width=220, height=350)
    color = np.array(background, dtype=np.uint8)
    x, y, right, bottom = bounds
    source[y:bottom, x:right][mask != 0] = color
    # The original lettering divides the background into several color regions.
    for tx in (85, 125, 165):
        for ty in range(80, 300, 22):
            source[ty : ty + 10, tx : tx + 10] = [250, 230, 30]
    left = SimpleNamespace(
        xyxy=[80, 75, 140, 310],
        center=[110, 192],
        translation="Second paragraph stays in the same balloon.",
    )
    right_region = SimpleNamespace(
        xyxy=[150, 75, 180, 310],
        center=[165, 192],
        translation="First paragraph must not disappear.",
    )
    outside = SimpleNamespace(
        xyxy=[280, 150, 305, 250], center=[292, 200], translation="Caption"
    )
    regions = [left, right_region, outside]
    ctx = SimpleNamespace(
        img_rgb=source.copy(),
        img_inpainted=source.copy(),
        text_regions=regions,
        vision_boxes={} if empty_guidance else {bounds: ""},
    )
    # Simulate native removal spilling from the balloon into adjacent artwork.
    ctx.img_inpainted[20:40, 260:275] = 255
    # Native caption removal must still reach the fallback renderer.
    ctx.img_inpainted[160:170, 285:295] = 255
    original_inpainted = ctx.img_inpainted
    fallback_regions = []

    async def fallback(_config, current):
        fallback_regions.extend(current.text_regions)
        assert np.array_equal(
            current.img_inpainted[20:40, 260:275], source[20:40, 260:275]
        )
        assert np.all(current.img_inpainted[160:170, 285:295] == 255)
        return source.copy()

    printed = []
    draw_text = ImageDraw.ImageDraw.text

    def record(self, xy, text, *args, **kwargs):
        printed.append(text)
        return draw_text(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record)
    result = await vision.render_guided(fallback, None, ctx)
    assert fallback_regions == [outside]
    assert ctx.text_regions is regions or ctx.text_regions == regions
    assert ctx.img_inpainted is original_inpainted
    assert "First paragraph must not disappear." in " ".join(printed)
    assert "Second paragraph stays in the same balloon." in " ".join(printed)
    assert not np.any(np.all(result == [250, 230, 30], axis=2))
    allowed = np.zeros(source.shape[:2], dtype=bool)
    allowed[y:bottom, x:right] = mask != 0
    assert np.array_equal(result[~allowed], source[~allowed])
    assert np.any(result[allowed] != source[allowed])


def test_empty_candidates_have_no_guided_layout():
    assert vision.merge_balloon_fragments([], [(0, 0, 10, 10)]) == []


@pytest.mark.asyncio
async def test_broad_guidance_keeps_two_detached_captions_separate():
    source = np.full((380, 420, 3), [39, 72, 93], dtype=np.uint8)
    source[55:225, 35:140] = [249, 250, 251]
    source[55:225, 275:380] = [249, 250, 251]
    regions = [
        SimpleNamespace(
            xyxy=[55, 75, 115, 205], center=[85, 140], translation="Left caption."
        ),
        SimpleNamespace(
            xyxy=[295, 75, 355, 205], center=[325, 140], translation="Right caption."
        ),
    ]
    for left, top, right, bottom in (region.xyxy for region in regions):
        source[top:bottom:12, left:right:6] = [15, 15, 15]
    context = SimpleNamespace(
        img_rgb=source,
        img_inpainted=source.copy(),
        vision_boxes={(28, 48, 387, 232): ""},
        text_regions=regions,
    )

    async def fallback(_config, _context):
        pytest.fail("Both captions have independent lettering areas")

    result = await vision.render_guided(fallback, None, context)

    assert np.array_equal(result[:, 140:275], source[:, 140:275])
    assert not np.array_equal(result[55:225, 35:140], source[55:225, 35:140])
    assert not np.array_equal(result[55:225, 275:380], source[55:225, 275:380])


def test_panel_geometry_is_replaced_by_separate_ocr_guidance():
    regions = [
        SimpleNamespace(xyxy=[30, 30, 60, 160]),
        SimpleNamespace(xyxy=[200, 50, 240, 180]),
    ]
    boxes = vision.supported_balloon_boxes([(0, 0, 700, 800)], regions, 700, 800)
    assert len(boxes) == 2
    assert vision.intersection(boxes[0], boxes[1]) == 0
    for region, box in zip(regions, boxes):
        assert vision.intersection(region.xyxy, box) == vision.intersection(
            region.xyxy, region.xyxy
        )


def test_irregular_balloon_letters_stay_inside_mask():
    from PIL import Image

    mask = np.zeros((260, 180), dtype=np.uint8)
    cv2.fillPoly(
        mask,
        [np.array([[5, 5], [160, 25], [140, 100], [175, 230], [10, 250], [40, 150]])],
        1,
    )
    text = "A longer dialogue must remain entirely inside this irregular speech balloon without losing words."
    fitted = vision.fit_mask(text, mask)
    assert fitted is not None
    font, rows = fitted
    assert " ".join(row[2] for row in rows) == text
    canvas = Image.new("L", (180, 260))
    draw = ImageDraw.Draw(canvas)
    for cx, top, line in rows:
        draw.text((cx, top), line, anchor="mt", font=font, fill=255)
    pixels = np.asarray(canvas)
    assert not np.any(pixels[mask == 0])


def test_irregular_outline_does_not_fill_its_artwork_notch():
    mask = np.ones((200, 150), dtype=np.uint8)
    mask[60:140, :45] = 0
    bounds = (10, 20, 160, 220)
    result = vision.merge_balloon_fragments([(bounds, mask, BLUE)], [bounds])
    assert result[0][1][100, 20] == 0


def test_unfittable_word_keeps_native_rendering_available():
    assert (
        vision.fit_mask("Unbreakablewordthatcannotfit", np.ones((30, 30), np.uint8))
        is None
    )


def test_tight_complete_contour_wins_over_colour_bleed():
    bounds = (10, 10, 160, 210)
    mask = np.ones((200, 150), dtype=np.uint8)
    mask[60:140, :30] = 0
    wider = np.ones((220, 180), dtype=np.uint8)
    regions = [SimpleNamespace(xyxy=[60, 40, 120, 170])]
    result = vision.merge_balloon_fragments(
        [(bounds, mask, BLUE), ((0, 0, 180, 220), wider, BLUE)],
        [(20, 20, 150, 200)],
        regions,
    )
    assert result[0][0] == bounds
    assert result[0][1][100, 10] == 0


def test_long_word_in_narrow_balloon_can_wrap_without_losing_letters():
    mask = np.ones((240, 75), np.uint8)
    text = "You fundamentally cannot overcome that evil power within you!"
    fitted = vision.fit_mask(text, mask)
    assert fitted is not None
    _font, rows = fitted
    assert "".join(row[2] for row in rows).replace("-", "").replace(
        " ", ""
    ) == text.replace(" ", "")


def test_em_dash_is_a_safe_line_break_in_narrow_balloon():
    fitted = vision.fit_mask(
        "Do not deceive yourself—he really is already dead.",
        np.ones((160, 85), np.uint8),
    )
    assert fitted is not None
    assert (
        "".join(row[2] for row in fitted[1]).replace(" ", "")
        == "Donotdeceiveyourself—hereallyisalreadydead."
    )


@pytest.mark.parametrize("ending", ["!!", "?!", "...", ".”"])
def test_punctuated_long_word_fits_narrow_caption_without_losing_ink(ending):
    from PIL import Image

    mask = np.zeros((140, 88), np.uint8)
    cv2.ellipse(mask, (44, 70), (39, 65), 0, 0, 360, 1, -1)
    text = "As brain matter splattered everywhere" + ending
    fitted = vision.fit_mask(text, mask)
    assert fitted is not None
    font, rows = fitted
    assert "".join(row[2] for row in rows).replace("-", "").replace(
        " ", ""
    ) == text.replace(" ", "")
    canvas = Image.new("L", (88, 140))
    draw = ImageDraw.Draw(canvas)
    for cx, top, line in rows:
        draw.text((cx, top), line, anchor="mt", font=font, fill=255)
    assert not np.any(np.asarray(canvas)[mask == 0])


def test_bright_vertical_caption_preserves_art_and_uses_bounded_lettering():
    import asyncio

    source = np.full((400, 300, 3), [140, 160, 170], dtype=np.uint8)
    for row in range(70, 270):
        source[row, 90:145] = [227, 48 + (row % 50), 46]
    for top in (90, 140, 190, 235):
        source[top : top + 12, 101:135] = [248, 214, 37]
    region = SimpleNamespace(
        xyxy=[95, 78, 140, 262], center=[117.5, 170], translation="Dr. Lee"
    )
    ctx = SimpleNamespace(
        img_rgb=source,
        img_inpainted=np.zeros_like(source),
        vision_boxes={(85, 65, 150, 275): ""},
        text_regions=[region],
    )

    async def fallback(_config, _ctx):
        pytest.fail("The caption should be rendered within its own outline")

    result = asyncio.run(vision.render_guided(fallback, None, ctx))
    outside = np.ones(source.shape[:2], dtype=bool)
    outside[70:270, 90:145] = False
    assert np.array_equal(result[outside], source[outside])
    for top in (90, 140, 190, 235):
        assert not np.any(
            np.all(result[top : top + 12, 101:135] == [248, 214, 37], axis=2)
        )
    assert np.any(np.all(result[70:270, 90:145] == [21, 21, 21], axis=2))
    assert ctx.text_regions == [region]


def test_loose_caption_guidance_does_not_choose_adjacent_artwork_color():
    caption = (
        (90, 70, 145, 270),
        np.ones((200, 55), np.uint8),
        np.array([227, 74, 46], np.uint8),
    )
    artwork = (
        (70, 210, 215, 390),
        np.ones((180, 145), np.uint8),
        np.array([185, 213, 244], np.uint8),
    )
    region = SimpleNamespace(xyxy=[95, 78, 140, 262])
    shapes = vision.merge_balloon_fragments(
        [caption, artwork], [(65, 60, 160, 395)], [region]
    )
    assert len(shapes) == 1
    assert shapes[0][0] == caption[0]
    assert np.array_equal(shapes[0][2], caption[2])


@pytest.mark.asyncio
async def test_sky_ring_around_balloon_does_not_replace_its_ink_color(monkeypatch):
    # This assertion measures the reconstructed background. Different system
    # fonts can place an antialiased glyph over the sampled pixel on macOS.
    # Lettering itself is covered separately; isolate the palette regression.
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", lambda *args, **kwargs: None)
    source = np.full((700, 500, 3), [140, 160, 170], dtype=np.uint8)
    ring_bounds, ring, _ = oval(x=55, y=40, width=190, height=310)
    x, y, right, bottom = ring_bounds
    source[y:bottom, x:right][ring != 0] = [185, 213, 244]
    bounds, mask, color = oval(x=65, y=50, width=170, height=290)
    x, y, right, bottom = bounds
    source[y:bottom, x:right][mask != 0] = color
    region = SimpleNamespace(
        xyxy=[100, 110, 200, 270],
        center=[150, 190],
        translation="The original balloon color survives.",
    )
    ctx = SimpleNamespace(
        img_rgb=source,
        img_inpainted=np.zeros_like(source),
        vision_boxes={ring_bounds: ""},
        text_regions=[region],
    )

    async def fallback(_config, _ctx):
        pytest.fail("The balloon should use guided lettering")

    result = await vision.render_guided(fallback, None, ctx)
    assert np.array_equal(result[90, 150], BLUE)
    assert np.array_equal(result[45, 150], source[45, 150])


@pytest.mark.parametrize(
    "text", ["こんにちは、元気？", "你好吗", "สวัสดี", "안녕 친구", "OK ー"]
)
def test_text_the_font_cannot_draw_is_left_to_the_engine(text):
    """DejaVu Sans draws an empty box for each of these characters."""
    assert vision.fit_mask(text, np.ones((200, 200), np.uint8)) is None
    assert vision.fit_strip(text, 300, 40) is None


@pytest.mark.parametrize("text", ["Où est-il? — Là…", "Đi đâu thế?", "Где он?"])
def test_text_the_font_can_draw_is_still_lettered(text):
    assert vision.fit_mask(text, np.ones((200, 200), np.uint8)) is not None
    assert vision.fit_strip(text, 300, 40) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("right_to_left", "expected"),
    [
        (False, "One two. Three four. Five six."),
        (True, "Three four. Five six. One two."),
    ],
)
async def test_regions_of_a_balloon_follow_the_direction_of_the_source(
    monkeypatch, right_to_left, expected
):
    source = np.full((900, 700, 3), 60, np.uint8)
    bounds, mask, color = oval(x=30, width=300, height=260)
    x, y, right, bottom = bounds
    source[y:bottom, x:right][mask != 0] = color

    def region(left, top, text):
        box = [x + left, y + top, x + left + 100, y + top + 50]
        source[box[1] + 10 : box[1] + 20, box[0] : box[2] : 8] = 0
        return SimpleNamespace(
            xyxy=box, center=[x + left + 50, y + top + 25], translation=text
        )

    ctx = SimpleNamespace(
        img_rgb=source,
        img_inpainted=source.copy(),
        # Side by side, the right one two pixels higher; then one line below.
        text_regions=[
            region(160, 58, "Three four."),
            region(50, 60, "One two."),
            region(60, 140, "Five six."),
        ],
        vision_boxes={bounds: ""},
    )
    printed = []
    draw_text = ImageDraw.ImageDraw.text

    def record(self, xy, text, *args, **kwargs):
        printed.append(text)
        return draw_text(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record)

    async def fallback(_config, _ctx):
        pytest.fail("the balloon holds every region")

    await vision.render_guided(fallback, None, ctx, right_to_left=right_to_left)
    assert " ".join(printed) == expected
