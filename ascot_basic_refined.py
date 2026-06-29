"""ASCOT BASIC — High-Quality Batch Background Replacement.

Drive → Drive | Grade → Class → Images
Refined for stability, idempotency, and maintainability.
"""

from __future__ import annotations

import os
import time
import traceback
from dataclasses import dataclass
from io import BytesIO
from typing import Iterable, List, Optional, Sequence, Tuple

from PIL import Image, ImageEnhance, ImageFilter, UnidentifiedImageError
from pydrive2.auth import GoogleAuth
from pydrive2.drive import GoogleDrive
from rembg import new_session, remove
from tqdm import tqdm


# =========================
# Configuration
# =========================
@dataclass(frozen=True)
class Settings:
    source_folder_id: str = "11GGN_3CjiSqlurf8uJCozcOy0bgy2m0f"
    output_root_name: str = "ASCOT BASIC - Processed"
    output_format: str = "PNG"  # "PNG" or "JPEG"
    jpeg_quality: int = 100
    rembg_model: str = "u2net_human_seg"
    bg_color: Tuple[int, int, int, int] = (255, 255, 255, 255)
    max_retries: int = 3
    retry_delay_sec: int = 3
    service_account_config: str = "service_account.json"
    cpu_provider: Tuple[str, ...] = ("CPUExecutionProvider",)


IMAGE_MIME_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/bmp",
    "image/tiff",
}
FOLDER_MIME = "application/vnd.google-apps.folder"


# =========================
# Drive helpers
# =========================
def authenticate_drive(service_account_config: str) -> GoogleDrive:
    if not os.path.exists(service_account_config):
        raise FileNotFoundError(
            f"Service account config not found: {service_account_config}"
        )

    gauth = GoogleAuth()
    gauth.LoadServiceConfigFile(service_account_config)
    drive = GoogleDrive(gauth)
    print("✅ Authenticated with Google Drive")
    return drive


def list_children(drive: GoogleDrive, folder_id: str) -> List:
    query = f"'{folder_id}' in parents and trashed=false"
    return drive.ListFile({"q": query}).GetList()


def find_folder_by_name(
    drive: GoogleDrive, name: str, parent_id: Optional[str] = None
) -> Optional[str]:
    escaped_name = name.replace("'", "\\'")
    clauses = [
        f"title='{escaped_name}'",
        f"mimeType='{FOLDER_MIME}'",
        "trashed=false",
    ]
    if parent_id:
        clauses.append(f"'{parent_id}' in parents")

    result = drive.ListFile({"q": " and ".join(clauses)}).GetList()
    return result[0]["id"] if result else None


def get_or_create_folder(
    drive: GoogleDrive, name: str, parent_id: Optional[str] = None
) -> str:
    existing_id = find_folder_by_name(drive, name, parent_id)
    if existing_id:
        return existing_id

    metadata = {"title": name, "mimeType": FOLDER_MIME}
    if parent_id:
        metadata["parents"] = [{"id": parent_id}]

    folder = drive.CreateFile(metadata)
    folder.Upload()
    return folder["id"]


def file_exists_in_folder(drive: GoogleDrive, file_name: str, parent_id: str) -> bool:
    escaped_name = file_name.replace("'", "\\'")
    query = (
        f"title='{escaped_name}' and '{parent_id}' in parents "
        "and trashed=false"
    )
    return len(drive.ListFile({"q": query, "maxResults": 1}).GetList()) > 0


# =========================
# Processing helpers
# =========================
def load_rembg_session(model_name: str, providers: Sequence[str]):
    print("🧠 Loading AI model...")
    session = new_session(model_name, providers=list(providers))
    print("✅ Model loaded\n")
    return session


def process_image(
    raw_bytes: bytes,
    rembg_session,
    output_format: str,
    jpeg_quality: int,
    bg_color: Tuple[int, int, int, int],
) -> bytes:
    try:
        output = remove(raw_bytes, session=rembg_session)
        img = Image.open(BytesIO(output)).convert("RGBA")

        # Clean edges slightly by tightening alpha mask.
        r, g, b, a = img.split()
        a = a.filter(ImageFilter.MinFilter(3))
        img = Image.merge("RGBA", (r, g, b, a))

        # Composite over white background.
        white_bg = Image.new("RGBA", img.size, bg_color)
        final = Image.alpha_composite(white_bg, img).convert("RGB")

        # Light finishing enhancements.
        final = ImageEnhance.Contrast(final).enhance(1.02)
        final = ImageEnhance.Brightness(final).enhance(1.01)

        buffer = BytesIO()
        if output_format.upper() == "PNG":
            final.save(buffer, format="PNG", optimize=True)
        else:
            final.save(
                buffer,
                format="JPEG",
                quality=jpeg_quality,
                optimize=True,
                progressive=True,
            )

        buffer.seek(0)
        return buffer.read()

    except UnidentifiedImageError as exc:
        raise RuntimeError("Input bytes are not a valid image") from exc
    except Exception as exc:
        raise RuntimeError(f"Processing failed: {exc}") from exc


def upload_image(
    drive: GoogleDrive,
    source_file_name: str,
    parent_id: str,
    data: bytes,
    output_format: str,
) -> str:
    base = source_file_name.rsplit(".", 1)[0]
    ext = "png" if output_format.upper() == "PNG" else "jpg"
    output_name = f"{base}.{ext}"

    file_obj = drive.CreateFile(
        {
            "title": output_name,
            "parents": [{"id": parent_id}],
            "mimeType": "image/png" if ext == "png" else "image/jpeg",
        }
    )
    file_obj.content = BytesIO(data)
    file_obj.Upload()
    return output_name


# =========================
# Pipeline
# =========================
def iter_subfolders(files: Iterable) -> List:
    return [f for f in files if f.get("mimeType") == FOLDER_MIME]


def iter_images(files: Iterable) -> List:
    return [f for f in files if f.get("mimeType") in IMAGE_MIME_TYPES]


def process_class(
    drive: GoogleDrive,
    class_folder,
    parent_output_id: str,
    rembg_session,
    settings: Settings,
) -> Tuple[int, int, int]:
    class_name = class_folder["title"]
    out_id = get_or_create_folder(drive, class_name, parent_output_id)

    files = list_children(drive, class_folder["id"])
    images = iter_images(files)

    print(f"\n📂 {class_name} ({len(images)} images)")

    success, failed, skipped = 0, 0, 0

    for file_obj in tqdm(images, desc=class_name):
        source_name = file_obj["title"]
        out_ext = "png" if settings.output_format.upper() == "PNG" else "jpg"
        out_name = f"{source_name.rsplit('.', 1)[0]}.{out_ext}"

        if file_exists_in_folder(drive, out_name, out_id):
            skipped += 1
            continue

        for attempt in range(1, settings.max_retries + 1):
            try:
                raw = file_obj.GetContentBinary()
                processed = process_image(
                    raw,
                    rembg_session=rembg_session,
                    output_format=settings.output_format,
                    jpeg_quality=settings.jpeg_quality,
                    bg_color=settings.bg_color,
                )
                upload_image(drive, source_name, out_id, processed, settings.output_format)
                success += 1
                break
            except Exception:
                if attempt < settings.max_retries:
                    time.sleep(settings.retry_delay_sec)
                else:
                    failed += 1
                    print(f"\n❌ Failed: {source_name}")
                    traceback.print_exc()

    print(f"✅ {class_name}: {success} done, {failed} failed, {skipped} skipped")
    return success, failed, skipped


def process_grade(
    drive: GoogleDrive,
    grade_folder,
    root_output_id: str,
    rembg_session,
    settings: Settings,
) -> Tuple[int, int, int]:
    grade_name = grade_folder["title"]
    grade_out_id = get_or_create_folder(drive, grade_name, root_output_id)

    class_folders = iter_subfolders(list_children(drive, grade_folder["id"]))

    print(f"\n🎓 Processing {grade_name} ({len(class_folders)} classes)")

    total_ok = total_fail = total_skip = 0
    for class_folder in class_folders:
        ok, fail, skip = process_class(
            drive=drive,
            class_folder=class_folder,
            parent_output_id=grade_out_id,
            rembg_session=rembg_session,
            settings=settings,
        )
        total_ok += ok
        total_fail += fail
        total_skip += skip

    return total_ok, total_fail, total_skip


def main() -> None:
    settings = Settings()

    print("🚀 Starting processing...\n")
    drive = authenticate_drive(settings.service_account_config)
    rembg_session = load_rembg_session(settings.rembg_model, settings.cpu_provider)

    root_output_id = get_or_create_folder(drive, settings.output_root_name)
    grades = iter_subfolders(list_children(drive, settings.source_folder_id))

    total_ok = total_fail = total_skip = 0
    for grade in grades:
        ok, fail, skip = process_grade(
            drive=drive,
            grade_folder=grade,
            root_output_id=root_output_id,
            rembg_session=rembg_session,
            settings=settings,
        )
        total_ok += ok
        total_fail += fail
        total_skip += skip

    print("\n" + "=" * 50)
    print("🎉 COMPLETE")
    print(f"✅ Success: {total_ok}")
    print(f"❌ Failed : {total_fail}")
    print(f"⏭️ Skipped: {total_skip}")
    print("=" * 50)


if __name__ == "__main__":
    main()
