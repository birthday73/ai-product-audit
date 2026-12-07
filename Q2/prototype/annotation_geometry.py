"""Refine approximate text and occlusion boxes against source pixels."""

from itertools import groupby
from math import ceil, floor

from contracts import bbox_ok, iou


def target_scope(text):
    if "单元格" in text or "矩阵" in text:
        return None
    if "完整文本行" in text or "完整行" in text or "框选整行" in text:
        return "line"
    if ("字段名" in text and ("不包含" in text or "不含" in text)) or "的值" in text:
        return "value"
    return None


def runs(flags):
    start = 0
    for selected, group in groupby(flags):
        end = start + sum(1 for _ in group)
        if selected:
            yield start, end
        start = end


def line_gap(image, box):
    """Locate visible background between two aligned parts of a connector."""
    from PIL.Image import Transpose

    width, height = image.size
    left, top, right, bottom = [round(v*d) for v,d in zip(box, (width, height, width, height))]
    crop = image.crop((left, top, right, bottom)).convert("L")
    vertical = crop.height > crop.width
    if vertical:
        crop = crop.transpose(Transpose.TRANSPOSE)
    length, thickness = crop.size
    if length < 24 or thickness < 7 or length < 2*thickness or length*thickness > 500_000:
        return None

    histogram = crop.histogram()
    background = max(range(256), key=histogram.__getitem__)
    if sum(histogram[max(0, background-10):background+11]) < .55*length*thickness:
        return None
    data = crop.tobytes()
    positions = [[y for y in range(thickness) if abs(data[y*length+x]-background) >= 35]
                 for x in range(length)]
    minimum_ink = max(2, round(thickness*.07))
    segments = list(runs([minimum_ink <= len(column) <= thickness*.65 for column in positions]))
    span = max(4, round(length*.1))
    for (start, gap_start), (gap_end, end) in zip(segments, segments[1:]):
        if (gap_start < length*.12 or gap_end > length*.88
                or gap_end-gap_start < max(5, length*.09)
                or min(gap_start-start, end-gap_end) < span):
            continue
        gap = positions[gap_start:gap_end]
        if any(gap):
            continue
        gap_background = sum(abs(data[y*length+x]-background) <= 10
                             for y in range(thickness) for x in range(gap_start, gap_end))
        if gap_background < .95*len(gap)*thickness:
            continue
        before = positions[gap_start-span:gap_start]
        after = positions[gap_end:gap_end+span]
        left_axis = sum(sum(col)/len(col) for col in before)/span
        right_axis = sum(sum(col)/len(col) for col in after)/span
        if abs(left_axis-right_axis) > max(2, thickness*.22):
            continue
        low = max(0, min(min(col) for col in before+after)-2)
        high = min(thickness, max(max(col) for col in before+after)+3)
        if vertical:
            return [(left+low)/width, (top+gap_start)/height, (left+high)/width, (top+gap_end)/height]
        return [(left+gap_start)/width, (top+low)/height, (left+gap_end)/width, (top+high)/height]
    return None


def find_connection_gap(source, input_dir, box):
    if not bbox_ok(box):
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    path = (input_dir/source["relative_path"]).resolve()
    if not path.is_relative_to(input_dir.resolve()):
        return None
    try:
        with Image.open(path) as image:
            return line_gap(image, box)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def pixel_box(image, box, scope, unreadable, value):
    width, height = image.size
    x0, y0, x1, y1 = [v*d for v,d in zip(box, (width, height, width, height))]
    box_width, box_height = x1-x0, y1-y0
    if box_height < 6 or box_width < 8:
        return None
    left = max(0, floor(x0-box_width*.06))
    top = max(0, floor(y0-box_height*.75))
    right = min(width, ceil(x1+box_width*.06))
    bottom = min(height, ceil(y1+box_height*.75))
    if (right-left)*(bottom-top) > 2_000_000:
        return None
    crop = image.crop((left, top, right, bottom)).convert("L")
    counts = crop.histogram()
    background = max(range(256), key=counts.__getitem__)
    if counts[background] < crop.width * crop.height * .30:
        return None
    contrast = crop.point([255 if abs(level-background) >= 32 else 0 for level in range(256)])
    # Exclude vertical page borders and horizontal lines.
    columns = [contrast.crop((x,0,x+1,crop.height)).histogram()[255] for x in range(crop.width)]
    border = {x for x,n in enumerate(columns) if n >= crop.height * .84}
    minimum = max(3, int(crop.width * (.48 if unreadable else .035)))
    data = contrast.tobytes()
    spans = []
    for y in range(crop.height):
        row = data[y*crop.width:(y+1)*crop.width]
        ink = sum(pixel != 0 and x not in border for x,pixel in enumerate(row))
        spans.append(minimum <= ink <= crop.width * .98)
    regions = []
    for a,b in runs(spans):
        h = b-a
        if not box_height*.24 <= h <= box_height*1.45:
            continue
        overlap = min(top+b,y1)-max(top+a,y0)
        if overlap < min(h,box_height)*.28:
            continue
        distance = abs(top+(a+b)/2-(y0+y1)/2)
        regions.append((overlap-distance*.35, a,b))
    if not regions:
        return None
    _, a,b = max(regions)
    occupied = [x not in border and any(data[y*crop.width+x] for y in range(a,b)) for x in range(crop.width)]
    columns = list(runs(occupied))
    if not columns:
        return None
    start, end = columns[0][0], columns[-1][1]
    if scope == "value" and not unreadable and value.isascii() and len(value) >= 3:
        # On a single line the separator lies in the gap between field name and value.
        gaps = [(next_start-prev_end, next_start) for (_,prev_end),(next_start,_) in zip(columns, columns[1:])
                if (b-a)*.35 <= next_start-prev_end and (end-start)*.20 <= next_start-start <= (end-start)*.62]
        if gaps:
            _, start = max(gaps)
    pad_x = max(1, round((b-a)*.08))
    pad_y = 0 if unreadable else max(1, round((b-a)*.18))
    refined = [max(0,left+start-pad_x)/width, max(0,top+a-pad_y)/height,
               min(width,left+end+pad_x)/width, min(height,top+b+pad_y)/height]
    return refined if iou(box, refined) >= .26 else None


def refine_box(row, target, source, input_dir, *, refine_occluded_lines=False):
    scope = target_scope(target["target"])
    unreadable = row["status"] == "unreadable"
    if scope is None or (unreadable and scope == "line" and not refine_occluded_lines):
        return row["bbox"]
    try:
        from PIL import Image
    except ImportError:
        return row["bbox"]
    path = (input_dir / source["relative_path"]).resolve()
    if not path.is_relative_to(input_dir.resolve()):
        return row["bbox"]
    try:
        with Image.open(path) as image:
            return pixel_box(image, row["bbox"], scope, unreadable, row["value"]) or row["bbox"]
    except (OSError, ValueError, Image.DecompressionBombError):
        return row["bbox"]
