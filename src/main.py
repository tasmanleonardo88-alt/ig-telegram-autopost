import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

ROOT_DIR = Path(__file__).resolve().parent.parent
QUEUE_DIR = ROOT_DIR / "queue"
STATE_FILE = ROOT_DIR / "state.json"
GRAPH_API_VERSION = "v21.0"
GRAPH_BASE_URL = f"https://graph.facebook.com/{GRAPH_API_VERSION}"

FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]


def load_state() -> Dict[str, Any]:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"last_update_id": 0}


def save_state(state: Dict[str, Any]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def send_telegram_message(bot_token: str, chat_id: int, text: str) -> None:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    try:
        requests.post(url, json={"chat_id": chat_id, "text": text}, timeout=15)
    except requests.RequestException as exc:
        print(f"Warning: failed to send Telegram reply: {exc}", file=sys.stderr)


def download_telegram_file(bot_token: str, file_id: str, dest_path: Path) -> None:
    resp = requests.get(
        f"https://api.telegram.org/bot{bot_token}/getFile",
        params={"file_id": file_id},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram getFile failed: {data}")

    file_path = data["result"]["file_path"]
    file_url = f"https://api.telegram.org/file/bot{bot_token}/{file_path}"
    with requests.get(file_url, stream=True, timeout=60) as r:
        r.raise_for_status()
        with dest_path.open("wb") as f:
            for chunk in r.iter_content(chunk_size=8192):
                if chunk:
                    f.write(chunk)


def get_contact_text(caption: str) -> str:
    if "#ori" in caption.lower():
        return ""
    name = os.environ.get("CONTACT_NAME", "").strip()
    phone = os.environ.get("CONTACT_PHONE", "").strip()
    parts = [p for p in [name, phone] if p]
    return "  •  ".join(parts)


def find_font(size: int) -> ImageFont.ImageFont:
    for font_path in FONT_CANDIDATES:
        if Path(font_path).exists():
            try:
                return ImageFont.truetype(font_path, size)
            except OSError:
                pass
    return ImageFont.load_default()


def pick_strip_colors(img: Image.Image, y0: int) -> tuple:
    strip = img.crop((0, y0, img.width, img.height)).resize((64, 16))
    pixels = list(strip.getdata())
    rs = sorted(p[0] for p in pixels)
    gs = sorted(p[1] for p in pixels)
    bs = sorted(p[2] for p in pixels)
    mid = len(pixels) // 2
    bg_rgb = (rs[mid], gs[mid], bs[mid])
    luminance = 0.299 * bg_rgb[0] + 0.587 * bg_rgb[1] + 0.114 * bg_rgb[2]
    fg_rgb = (20, 20, 20, 255) if luminance > 165 else (255, 255, 255, 255)
    return bg_rgb + (255,), fg_rgb


def process_image(image_path: Path, is_story: bool, contact_text: str) -> None:
    if not is_story and not contact_text:
        return

    with Image.open(image_path) as raw_img:
        img = ImageOps.exif_transpose(raw_img).convert("RGB")

    # 1. Timpa bagian bawah gambar asli (menutupi nomor kantor di brosur)
    if contact_text:
        rgba = img.convert("RGBA")
        draw = ImageDraw.Draw(rgba)

        bar_h = max(56, int(rgba.height * 0.085))
        y0 = rgba.height - bar_h
        bg_rgba, fg_rgba = pick_strip_colors(img, y0)
        draw.rectangle([(0, y0), (rgba.width, rgba.height)], fill=bg_rgba)

        font_size = max(22, int(bar_h * 0.48))
        font = find_font(font_size)
        bbox = draw.textbbox((0, 0), contact_text, font=font)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]
        text_x = max(16, (rgba.width - text_w) // 2)
        text_y = y0 + (bar_h - text_h) // 2 - bbox[1]
        draw.text((text_x, text_y), contact_text, fill=fg_rgba, font=font)

        img = rgba.convert("RGB")

    # 2. Jika #story, jadikan kanvas 9:16 (1080x1920) dengan latar blur agar tidak ter-zoom
    if is_story:
        target_w, target_h = 1080, 1920
        bg = ImageOps.fit(img, (target_w, target_h), method=Image.Resampling.LANCZOS)
        bg = bg.filter(ImageFilter.GaussianBlur(radius=30))
        bg = ImageEnhance.Brightness(bg).enhance(0.55)

        fg = img.copy()
        fg.thumbnail((target_w, target_h), Image.Resampling.LANCZOS)
        offset_x = (target_w - fg.width) // 2
        offset_y = (target_h - fg.height) // 2
        bg.paste(fg, (offset_x, offset_y))
        img = bg

    img.save(image_path, format="JPEG", quality=92)


def escape_ffmpeg_text(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


def process_video(video_path: Path, is_story: bool, contact_text: str) -> None:
    if not is_story and not contact_text:
        return

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        print("Warning: ffmpeg not found, skipping video processing.", file=sys.stderr)
        return

    tmp_out = video_path.with_suffix(".processed.mp4")
    filters: List[str] = []
    current_label = "[0:v]"

    # 1. Timpa bagian bawah video asli sebelum di-resize ke 9:16
    if contact_text:
        safe_text = escape_ffmpeg_text(contact_text)
        font_opt = ""
        for fp in FONT_CANDIDATES:
            if Path(fp).exists():
                font_opt = f":fontfile={fp}"
                break
        filters.append(
            f"{current_label}drawbox=y=ih*0.915:color=black@1.0:width=iw:height=ih*0.085:t=fill,"
            f"drawtext=text='{safe_text}'{font_opt}:fontcolor=white:fontsize=h*0.04:x=(w-text_w)/2:y=h*0.957-(text_h/2)[vtagged]"
        )
        current_label = "[vtagged]"

    # 2. Jika #story, ubah ke 9:16 (1080x1920) dengan latar blur
    if is_story:
        filters.append(
            f"{current_label}split=2[vbg_src][vfg_src];"
            "[vbg_src]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:5[bg];"
            "[vfg_src]scale=1080:1920:force_original_aspect_ratio=decrease[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2[vout]"
        )
        map_label = "[vout]"
    else:
        map_label = current_label

    filter_complex = ";".join(filters)
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        str(video_path),
        "-filter_complex",
        filter_complex,
        "-map",
        map_label,
        "-map",
        "0:a?",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-profile:v",
        "main",
        "-level",
        "4.0",
        "-preset",
        "fast",
        "-crf",
        "23",
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        str(tmp_out),
    ]

    try:
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        tmp_out.replace(video_path)
    except subprocess.CalledProcessError as exc:
        tmp_out.unlink(missing_ok=True)
        print(f"Warning: ffmpeg processing failed, using original video: {exc.stderr.decode(errors='ignore')[-300:]}", file=sys.stderr)


def list_queue_items() -> List[Path]:
    if not QUEUE_DIR.exists():
        return []
    return sorted(QUEUE_DIR.glob("*.json"))


def cmd_collect() -> None:
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set.")

    allowed_user_raw = os.environ.get("TELEGRAM_ALLOWED_USER_ID", "").strip()
    allowed_user_id = int(allowed_user_raw) if allowed_user_raw else None

    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    offset = state.get("last_update_id", 0) + 1 if state.get("last_update_id") else None

    params: Dict[str, Any] = {"timeout": 10}
    if offset is not None:
        params["offset"] = offset

    resp = requests.get(
        f"https://api.telegram.org/bot{bot_token}/getUpdates",
        params=params,
        timeout=30,
    )
    resp.raise_for_status()
    payload = resp.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram getUpdates failed: {payload}")

    updates = payload.get("result", [])
    if not updates:
        print("No new Telegram messages.")
        return

    saved_count = 0
    max_update_id = state.get("last_update_id", 0)

    for update in updates:
        update_id = update["update_id"]
        if update_id > max_update_id:
            max_update_id = update_id

        msg = update.get("message") or update.get("channel_post")
        if not msg:
            continue

        chat_id = msg.get("chat", {}).get("id")
        from_id = msg.get("from", {}).get("id", chat_id)

        if allowed_user_id is not None and from_id != allowed_user_id:
            print(f"Skipping unauthorized user_id={from_id} on update_id={update_id}")
            continue

        caption = (msg.get("caption") or "").strip()
        media_type: Optional[str] = None
        file_id: Optional[str] = None
        ext = ""

        file_size = 0
        if msg.get("photo"):
            photo_obj = msg["photo"][-1]
            file_id = photo_obj["file_id"]
            file_size = photo_obj.get("file_size", 0)
            media_type = "IMAGE"
            ext = ".jpg"
        elif msg.get("video"):
            video_obj = msg["video"]
            file_id = video_obj["file_id"]
            file_size = video_obj.get("file_size", 0)
            media_type = "REELS"
            ext = ".mp4"
        else:
            if chat_id:
                id_hint = f"\nTelegram User ID kamu: `{from_id}`" if allowed_user_id is None else ""
                send_telegram_message(
                    bot_token,
                    chat_id,
                    "Kirimkan **foto** atau **video** (bisa sekalian tulis caption + #posting / #reels / #story) untuk dimasukkan ke antrean upload Instagram."
                    + id_hint,
                )
            continue

        if file_size and file_size > 20 * 1024 * 1024:
            mb = file_size / (1024 * 1024)
            print(f"Skipping oversized file ({mb:.1f} MB) on update_id={update_id}")
            if chat_id:
                send_telegram_message(
                    bot_token,
                    chat_id,
                    f"File terlalu besar ({mb:.1f} MB). Batas maksimal Bot Telegram adalah 20 MB. Kompres dulu di bawah 20 MB lalu kirim ulang ya!",
                )
            continue

        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        base_name = f"{ts}_{update_id}"
        media_filename = f"{base_name}{ext}"
        media_path = QUEUE_DIR / media_filename
        meta_path = QUEUE_DIR / f"{base_name}.json"

        try:
            download_telegram_file(bot_token, file_id, media_path)
        except requests.HTTPError as exc:
            media_path.unlink(missing_ok=True)
            print(f"Skipping failed Telegram download on update_id={update_id}: {exc}")
            if chat_id:
                send_telegram_message(
                    bot_token,
                    chat_id,
                    "Gagal mengunduh file dari Telegram (kemungkinan ukuran file melebihi batas 20 MB Bot Telegram). Coba kompres di bawah 20 MB lalu kirim ulang ya!",
                )
            continue

        is_story = "#story" in caption.lower()
        contact_text = get_contact_text(caption)
        if media_type == "IMAGE":
            process_image(media_path, is_story=is_story, contact_text=contact_text)
        else:
            process_video(media_path, is_story=is_story, contact_text=contact_text)

        meta = {
            "update_id": update_id,
            "chat_id": chat_id,
            "from_id": from_id,
            "media_type": media_type,
            "filename": media_filename,
            "caption": caption,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        saved_count += 1

        if chat_id:
            queue_len = len(list_queue_items())
            id_note = ""
            if allowed_user_id is None:
                id_note = f"\n\nTip keamanan: simpan TELEGRAM_ALLOWED_USER_ID={from_id} di GitHub Secrets."
            send_telegram_message(
                bot_token,
                chat_id,
                f"Konten ({media_type}) masuk antrean! Total antrean sekarang: {queue_len}.{id_note}",
            )

    state["last_update_id"] = max_update_id
    save_state(state)
    print(f"Processed {len(updates)} updates, saved {saved_count} media item(s).")


def wait_for_ig_container(ig_access_token: str, container_id: str, timeout_sec: int = 180) -> None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        resp = requests.get(
            f"{GRAPH_BASE_URL}/{container_id}",
            params={"fields": "status_code,status", "access_token": ig_access_token},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        status_code = data.get("status_code")
        print(f"IG container {container_id} status: {status_code}")
        if status_code == "FINISHED":
            return
        if status_code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram container failed: {data}")
        time.sleep(5)
    raise TimeoutError(f"Timed out waiting for Instagram container {container_id}")


def publish_to_instagram(
    ig_user_id: str,
    ig_access_token: str,
    media_url: str,
    media_type: str,
    caption: str,
) -> str:
    create_url = f"{GRAPH_BASE_URL}/{ig_user_id}/media"
    lower_caption = caption.lower()
    is_story = "#story" in lower_caption
    is_posting = "#posting" in lower_caption
    is_reels = "#reels" in lower_caption
    clean_caption = re.sub(r"(?i)#(posting|reels|story|ori)\b", "", caption).strip()

    payload: Dict[str, Any] = {
        "access_token": ig_access_token,
    }

    if is_story:
        payload["media_type"] = "STORIES"
        if media_type == "REELS":
            payload["video_url"] = media_url
        else:
            payload["image_url"] = media_url
    elif media_type == "REELS":
        payload["media_type"] = "REELS"
        payload["video_url"] = media_url
        payload["share_to_feed"] = "true" if (is_posting and not is_reels) else "false"
        payload["caption"] = clean_caption
    else:
        payload["image_url"] = media_url
        payload["caption"] = clean_caption

    resp = requests.post(create_url, data=payload, timeout=60)
    if not resp.ok:
        raise RuntimeError(f"IG media container creation failed ({resp.status_code}): {resp.text}")
    container_id = resp.json()["id"]

    wait_for_ig_container(ig_access_token, container_id)
    time.sleep(5)

    publish_url = f"{GRAPH_BASE_URL}/{ig_user_id}/media_publish"
    last_error = ""
    for attempt in range(1, 4):
        pub_resp = requests.post(
            publish_url,
            data={"creation_id": container_id, "access_token": ig_access_token},
            timeout=60,
        )
        if pub_resp.ok:
            return pub_resp.json()["id"]
        last_error = f"IG media_publish failed ({pub_resp.status_code}): {pub_resp.text}"
        if "2207032" in pub_resp.text and attempt < 3:
            print(f"Transient 2207032 on media_publish (attempt {attempt}/3), retrying in 10s...")
            time.sleep(10)
            continue
        break
    raise RuntimeError(last_error)


def cmd_publish(publish_all: bool = False) -> None:
    items = list_queue_items()
    if not items:
        print("Queue is empty. Nothing to publish today.")
        return

    ig_user_id = os.environ.get("IG_USER_ID", "").strip()
    ig_access_token = os.environ.get("IG_ACCESS_TOKEN", "").strip()
    if not ig_user_id or not ig_access_token:
        raise RuntimeError("IG_USER_ID and IG_ACCESS_TOKEN must be set.")

    base_url = os.environ.get("MEDIA_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
        branch = os.environ.get("GITHUB_REF_NAME", "main").strip() or "main"
        if not repo:
            raise RuntimeError("Either MEDIA_BASE_URL or GITHUB_REPOSITORY must be set.")
        base_url = f"https://raw.githubusercontent.com/{repo}/{branch}/queue"

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    targets = items if publish_all else [items[0]]

    for idx, meta_path in enumerate(targets):
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        media_path = QUEUE_DIR / meta["filename"]
        if not media_path.exists():
            raise FileNotFoundError(f"Queued media file missing: {media_path}")

        media_url = f"{base_url}/{meta['filename']}"
        print(f"Publishing [{idx + 1}/{len(targets)}] {meta['filename']} ({meta['media_type']}) from {media_url}")
        chat_id = meta.get("chat_id")

        try:
            post_id = publish_to_instagram(
                ig_user_id=ig_user_id,
                ig_access_token=ig_access_token,
                media_url=media_url,
                media_type=meta["media_type"],
                caption=meta.get("caption", ""),
            )
        except Exception as exc:
             err_msg = str(exc)
             is_auth_error = '"code":190' in err_msg or "Error validating access token" in err_msg or "Session has expired" in err_msg
             if is_auth_error:
                 if bot_token and chat_id:
                     send_telegram_message(bot_token, chat_id, f"Token Instagram kadaluarsa/tidak valid, silakan perbarui IG_ACCESS_TOKEN:\n{err_msg}")
                 raise
             media_path.unlink(missing_ok=True)
             meta_path.unlink(missing_ok=True)
             print(f"Skipping failed item {meta['filename']}: {err_msg}", file=sys.stderr)
             if bot_token and chat_id:
                 send_telegram_message(
                     bot_token,
                     chat_id,
                     f"Gagal upload {meta['filename']} ke Instagram (otomatis dilewati agar antrean berikutnya tetap jalan):\n{err_msg}",
                 )
             continue

        media_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        print(f"Successfully published to Instagram! Post ID: {post_id}")

        if bot_token and chat_id:
            remaining = len(list_queue_items())
            send_telegram_message(
                bot_token,
                chat_id,
                f"Berhasil di-upload ke Instagram! (Post ID: {post_id})\nSisa antrean: {remaining}.",
            )

        if idx < len(targets) - 1:
            time.sleep(10)


def main() -> None:
    parser = argparse.ArgumentParser(description="Telegram -> Instagram Autopost")
    parser.add_argument("command", choices=["collect", "publish"], help="Action to run")
    parser.add_argument("--all", action="store_true", help="Publish all queued items in one run")
    args = parser.parse_args()

    if args.command == "collect":
        cmd_collect()
    elif args.command == "publish":
        cmd_publish(publish_all=args.all)


if __name__ == "__main__":
    main()
