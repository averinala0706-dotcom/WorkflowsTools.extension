# -*- coding: utf-8 -*-
"""
Сборка вертикального 9:16 видеоролика из экспортированных кадров Revit.
Запуск: python video_builder.py <path_to_manifest.json>
"""
import json
import os
import subprocess
import sys
from PIL import Image, ImageChops, ImageDraw, ImageFont


def find_font(bold=False):
    fonts_dir = r"C:\Windows\Fonts"
    candidates = (
        ["segoeuib.ttf", "arialbd.ttf", "calibrib.ttf"]
        if bold
        else ["segoeui.ttf", "arial.ttf", "calibri.ttf"]
    )
    for name in candidates:
        p = os.path.join(fonts_dir, name)
        if os.path.exists(p):
            return p
    return None


def get_non_white_bbox(img_path, threshold=248):
    """Возвращает bbox не-белой области изображения."""
    with Image.open(img_path).convert("RGB") as im:
        bg = Image.new("RGB", im.size, (255, 255, 255))
        diff = ImageChops.difference(im, bg).convert("L")
        mask = diff.point(lambda p: 255 if p > (255 - threshold) else 0)
        return mask.getbbox()


def union_bbox(bboxes, img_size):
    valid = [b for b in bboxes if b is not None]
    if not valid:
        return (0, 0, img_size[0], img_size[1])
    x0 = min(b[0] for b in valid)
    y0 = min(b[1] for b in valid)
    x1 = max(b[2] for b in valid)
    y1 = max(b[3] for b in valid)
    pad_x = int((x1 - x0) * 0.04)
    pad_y = int((y1 - y0) * 0.04)
    return (
        max(0, x0 - pad_x),
        max(0, y0 - pad_y),
        min(img_size[0], x1 + pad_x),
        min(img_size[1], y1 + pad_y),
    )


def draw_rounded_rect(draw, xy, radius, fill):
    draw.rounded_rectangle(xy, radius=radius, fill=fill)


def wrap_text_lines(draw, text, font, max_width):
    """Разбивает текст на строки с учётом явных переносов и ширины."""
    lines = []
    for raw_line in text.replace("\r\n", "\n").split("\n"):
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        words = raw_line.split(" ")
        cur = ""
        for w in words:
            test = (cur + " " + w).strip() if cur else w
            bbox = draw.textbbox((0, 0), test, font=font)
            if bbox[2] - bbox[0] <= max_width or not cur:
                cur = test
            else:
                lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
    return lines or [""]


def compose_frame(src_path, dst_path, crop_box, frame_meta, manifest, zoom=1.0):
    cfg = manifest["video"]
    W, H = int(cfg["width"]), int(cfg["height"])
    is_landscape = W > H
    is_compact_h = H <= 1350
    bg_color = tuple(cfg.get("bg_color", [255, 255, 255]))
    text_color = tuple(cfg.get("text_color", [24, 24, 27]))
    muted_color = tuple(cfg.get("muted_color", [113, 113, 122]))

    canvas = Image.new("RGB", (W, H), bg_color)
    draw = ImageDraw.Draw(canvas)

    font_title_path = find_font(bold=True)
    font_reg_path = find_font(bold=False)
    sub_size = 24 if is_landscape else 30
    badge_font_size = 32 if is_landscape else 40
    step_font_size = 22 if is_landscape else 26
    font_sub = ImageFont.truetype(font_reg_path, sub_size) if font_reg_path else ImageFont.load_default()
    font_badge = ImageFont.truetype(font_title_path, badge_font_size) if font_title_path else ImageFont.load_default()
    font_step = ImageFont.truetype(font_reg_path, step_font_size) if font_reg_path else ImageFont.load_default()

    # 1. Верхний блок: заголовок (с авто-переносом) и подзаголовок
    title = manifest.get("title", "ДИЗАЙН-ПРОЕКТ ИНТЕРЬЕРА")
    subtitle = manifest.get("subtitle", "Пошаговая сборка")

    if is_landscape:
        title_size = 36 if len(title) <= 45 else 30
        max_title_w = W - 240
        y_cursor = 52
    else:
        title_size = 44 if len(title) <= 28 else 36
        max_title_w = W - 120
        y_cursor = 72 if is_compact_h else 95

    font_title = ImageFont.truetype(font_title_path, title_size) if font_title_path else ImageFont.load_default()
    title_lines = wrap_text_lines(draw, title, font_title, max_title_w)

    line_step = title_size + 8
    for ln in title_lines:
        draw.text((W // 2, y_cursor), ln, fill=text_color, font=font_title, anchor="mm")
        y_cursor += line_step

    y_cursor += 6
    if subtitle:
        draw.text((W // 2, y_cursor), subtitle, fill=muted_color, font=font_sub, anchor="mm")
        y_cursor += (32 if is_landscape else 42)
    else:
        y_cursor += 12

    # Прогресс-бар этапов под заголовком
    total_stages = max(1, int(manifest.get("total_stages", 9)))
    stage_idx = int(frame_meta.get("stage_index", 1))
    badge_color = tuple(frame_meta.get("badge_color", [37, 99, 235]))

    bar_margin = 420 if is_landscape else 90
    gap = 10
    bar_w = W - 2 * bar_margin
    seg_w = (bar_w - gap * (total_stages - 1)) / float(total_stages)
    bar_h = 7 if is_landscape else 8
    for i in range(total_stages):
        sx0 = int(bar_margin + i * (seg_w + gap))
        sx1 = int(sx0 + seg_w)
        if i + 1 < stage_idx:
            col = (161, 161, 170)
        elif i + 1 == stage_idx:
            col = badge_color
        else:
            col = (228, 228, 231)
        draw.rounded_rectangle([sx0, y_cursor, sx1, y_cursor + bar_h], radius=4, fill=col)

    # 2. Центральная область для 3D-модели (с поддержкой плавного зума)
    top_bound = y_cursor + (20 if is_landscape else 34)
    bottom_reserve = 145 if is_landscape else (210 if is_compact_h else 290)
    bottom_bound = H - bottom_reserve
    avail_w = W - (120 if is_landscape else 70)
    avail_h = max(100, bottom_bound - top_bound)

    with Image.open(src_path).convert("RGB") as im:
        cropped = im.crop(crop_box)
        cw, ch = cropped.size
        base_scale = min(avail_w / float(cw), avail_h / float(ch))
        scale = base_scale * float(zoom)
        nw, nh = max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))
        resized = cropped.resize((nw, nh), Image.Resampling.LANCZOS)

        # Обрезаем выступающие при зуме края строго по рабочей зоне модели
        region = Image.new("RGB", (avail_w, avail_h), bg_color)
        paste_x = (avail_w - nw) // 2
        paste_y = (avail_h - nh) // 2
        region.paste(resized, (paste_x, paste_y))
        canvas.paste(region, ((W - avail_w) // 2, top_bound))

    # 3. Нижняя плашка текущего этапа
    label = frame_meta.get("label", "")
    bbox = draw.textbbox((0, 0), label, font=font_badge)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    pad_x = 42 if is_landscape else 52
    pad_y = 18 if is_landscape else 26
    pill_w = max(340 if is_landscape else 420, tw + pad_x * 2)
    pill_h = th + pad_y * 2
    pill_x0 = (W - pill_w) // 2
    pill_y0 = H - (125 if is_landscape else (175 if is_compact_h else 240))
    pill_x1 = pill_x0 + pill_w
    pill_y1 = pill_y0 + pill_h

    # Мягкая тень под плашкой
    draw_rounded_rect(draw, [pill_x0, pill_y0 + 6, pill_x1, pill_y1 + 6], radius=pill_h // 2, fill=(235, 235, 240))
    draw_rounded_rect(draw, [pill_x0, pill_y0, pill_x1, pill_y1], radius=pill_h // 2, fill=badge_color)
    draw.text((W // 2, (pill_y0 + pill_y1) // 2 - 2), label, fill=(255, 255, 255), font=font_badge, anchor="mm")

    # Подпись-счётчик снизу
    step_text = "Этап {} из {}".format(stage_idx, total_stages)
    draw.text((W // 2, pill_y1 + (24 if is_landscape else 36)), step_text, fill=muted_color, font=font_step, anchor="mm")

    canvas.save(dst_path, "PNG")


def build_video(manifest_path, preview_only=False):
    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    frames = manifest["frames"]
    if not frames:
        raise RuntimeError("В manifest.json нет кадров для сборки.")

    work_dir = os.path.dirname(manifest_path)
    composed_dir = os.path.join(work_dir, "composed")
    if not os.path.exists(composed_dir):
        os.makedirs(composed_dir)

    # Единый bbox по всем кадрам
    with Image.open(frames[0]["path"]) as first_im:
        img_size = first_im.size
    bboxes = [get_non_white_bbox(fr["path"]) for fr in frames]
    crop_box = union_bbox(bboxes, img_size)

    composed_paths = []
    for idx, fr in enumerate(frames):
        dst = os.path.join(composed_dir, "comp_{:03d}.png".format(idx + 1))
        compose_frame(fr["path"], dst, crop_box, fr, manifest)
        composed_paths.append((dst, float(fr["duration"])))

    if preview_only:
        return composed_dir

    fps = int(manifest["video"].get("fps", 30))
    trans = float(manifest["video"].get("transition_sec", 0.35))
    final_zoom = float(manifest["video"].get("final_zoom", 1.18))

    # Подготовка финального зума (если включён)
    last_is_zoom = (not preview_only) and (final_zoom > 1.001) and (len(frames) >= 1)
    zoom_pattern = None
    if last_is_zoom:
        zoom_dir = os.path.join(work_dir, "final_zoom")
        if not os.path.exists(zoom_dir):
            os.makedirs(zoom_dir)
        last_fr = frames[-1]
        last_dur = float(last_fr["duration"])
        total_sec = last_dur + (trans if len(frames) > 1 else 0.0)
        n_zoom_frames = max(2, int(round(total_sec * fps)))
        lead_frames = int(round(trans * fps)) if len(frames) > 1 else 0
        hold_end = int(round(0.25 * fps))
        anim_frames = max(1, n_zoom_frames - lead_frames - hold_end)

        for zi in range(n_zoom_frames):
            if zi < lead_frames:
                t = 0.0
            elif zi >= lead_frames + anim_frames:
                t = 1.0
            else:
                p = (zi - lead_frames) / float(anim_frames)
                # Плавное ease-in-out
                t = p * p * (3.0 - 2.0 * p)
            z_val = 1.0 + (final_zoom - 1.0) * t
            z_path = os.path.join(zoom_dir, "fz_{:04d}.png".format(zi + 1))
            compose_frame(last_fr["path"], z_path, crop_box, last_fr, manifest, zoom=z_val)
        zoom_pattern = os.path.join(zoom_dir, "fz_%04d.png")

    # Сборка через ffmpeg с плавным fade-переходом (xfade)
    out_mp4 = manifest["output_mp4"]

    if len(composed_paths) == 1:
        if last_is_zoom:
            cmd = [
                "ffmpeg", "-y",
                "-framerate", str(fps), "-i", zoom_pattern,
                "-vf", "fps={},format=yuv420p".format(fps),
                "-c:v", "libx264", "-crf", "18", "-movflags", "+faststart",
                out_mp4,
            ]
        else:
            cmd = [
                "ffmpeg", "-y",
                "-loop", "1", "-t", str(composed_paths[0][1]), "-i", composed_paths[0][0],
                "-vf", "fps={},format=yuv420p".format(fps),
                "-c:v", "libx264", "-crf", "18", "-movflags", "+faststart",
                out_mp4,
            ]
    else:
        cmd = ["ffmpeg", "-y"]
        last_idx = len(composed_paths) - 1
        for i, (path, dur) in enumerate(composed_paths):
            if i == last_idx and last_is_zoom:
                cmd.extend(["-framerate", str(fps), "-i", zoom_pattern])
            else:
                clip_dur = dur + trans
                cmd.extend(["-framerate", str(fps), "-loop", "1", "-t", "{:.3f}".format(clip_dur), "-i", path])

        filter_parts = []
        offset = 0.0
        prev_label = "[0:v]"
        for i in range(1, len(composed_paths)):
            offset += composed_paths[i - 1][1]
            out_label = "[v{}]".format(i) if i < len(composed_paths) - 1 else "[vout]"
            filter_parts.append(
                "{}[{}:v]xfade=transition=fade:duration={:.3f}:offset={:.3f}{}".format(
                    prev_label, i, trans, offset, out_label
                )
            )
            prev_label = out_label

        filter_complex = ";".join(filter_parts) + ";[vout]fps={},format=yuv420p[final]".format(fps)
        cmd.extend([
            "-filter_complex", filter_complex,
            "-map", "[final]",
            "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            out_mp4,
        ])

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creation_flags,
    )
    if proc.returncode != 0:
        raise RuntimeError("Ошибка ffmpeg:\n" + proc.stderr)

    return out_mp4


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python video_builder.py <manifest.json> [--preview-only]")
        sys.exit(1)
    is_preview = "--preview-only" in sys.argv[2:]
    result = build_video(sys.argv[1], preview_only=is_preview)
    print("READY:", result)
