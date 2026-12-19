"""Capture and stitch scroll frames at their measured positions."""
from contextlib import suppress
from dataclasses import dataclass


@dataclass(frozen=True)
class ShotResult:
    height: int
    shots: int
    truncated: bool
    reason: str


def capture_full(driver, path, *, max_height, max_shots, sticky_top):
    if max_height < 1:
        raise ValueError("--max-height must be at least 1")
    if max_shots < 1:
        raise ValueError("--max-shots must be at least 1")
    if sticky_top < 0:
        raise ValueError("--sticky-top must be nonnegative")
    original = driver.position()
    frames = []
    reason = "end"
    try:
        position = driver.settle(0)
        while True:
            if sticky_top >= position.viewport:
                raise ValueError("--sticky-top must be less than the scroll viewport height")
            image = driver.capture()
            position = driver.position()
            viewport = position.viewport
            y = round(position.top)
            cut = sticky_top if frames else 0
            bottom = min(viewport, image.height)
            cut = min(cut, bottom)
            frames.append((y + cut, image.crop((0, cut, image.width, bottom))))
            total_height = y + viewport
            if position.height > 0:
                total_height = min(total_height, position.height)
            at_bottom = position.top + viewport >= position.height - 1
            if total_height > max_height or (total_height == max_height and not at_bottom):
                reason = "max_height"
                break
            if len(frames) == max_shots and not at_bottom:
                reason = "max_shots"
                break

            step = max(1, viewport - sticky_top - 4)
            next_position = driver.settle(position.top + step)
            if next_position.top <= position.top:
                break
            if total_height >= max_height and (next_position.height == 0
                                               or next_position.height > max_height):
                reason = "max_height"
                break
            if round(next_position.top) + sticky_top >= max_height:
                reason = "max_height"
                break
            if len(frames) == max_shots:
                reason = "max_shots"
                break
            position = next_position
    finally:
        with suppress(Exception):
            driver.position(original.top)

    from PIL import Image

    height = min(total_height, max_height)
    with Image.new("RGB", (frames[0][1].width, height)) as canvas:
        for y, frame in frames:
            canvas.paste(frame, (0, y))
        canvas.save(path, format="PNG")
    return ShotResult(height, len(frames), reason != "end", reason)
