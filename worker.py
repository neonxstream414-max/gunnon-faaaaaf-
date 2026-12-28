import os
import sys
import time
import json
import logging
import requests
from pathlib import Path
from typing import Generator, Optional, List

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("gphotos_github_worker")

# Silence third-party & gpmc loggers so Gmail, media_key, and URLs are never printed
for _noisy in ("gpmc", "gpmc.client", "gpmc.api", "urllib3", "requests", "httpx"):
    logging.getLogger(_noisy).setLevel(logging.ERROR)

PAYLOAD_STR = os.environ.get("TASK_PAYLOAD", "{}")
try:
    payload = json.loads(PAYLOAD_STR) if PAYLOAD_STR else {}
except Exception as e:
    logger.error(f"Failed to parse TASK_PAYLOAD: {e}")
    payload = {}

TASK_ID = payload.get("task_id") or os.environ.get("TASK_ID")
UNIQUE_ID = payload.get("unique_id") or os.environ.get("UNIQUE_ID")
FILENAME = payload.get("filename") or os.environ.get("FILENAME", "video.mkv")
DOWNLOAD_URL = payload.get("download_url") or os.environ.get("DOWNLOAD_URL", "")
DOWNLOAD_URLS = payload.get("download_urls") or []
if DOWNLOAD_URL and DOWNLOAD_URL not in DOWNLOAD_URLS:
    DOWNLOAD_URLS.insert(0, DOWNLOAD_URL)

ACCOUNTS = payload.get("accounts") or []
BATCH_LABEL = payload.get("batch_label") or ""
CALLBACK_URL = payload.get("callback_url") or os.environ.get("CALLBACK_URL", "")
if not CALLBACK_URL or "mhbcloud.xyz" in CALLBACK_URL:
    CALLBACK_URL = "https://new.driveshare.top/api/instant/callback"

TEMP_FILE = os.path.join("/tmp", f"worker_{UNIQUE_ID}_{int(time.time())}.tmp")
CHUNK_SIZE = 10 * 1024 * 1024


def send_callback(status: str, progress: int = 0, step: str = "", instant_url: str = "", error_msg: str = None):
    cb_data = {
        "task_id": TASK_ID,
        "unique_id": UNIQUE_ID,
        "batch_label": BATCH_LABEL,
        "status": status,
        "progress": progress,
        "step": step,
        "instant_url": instant_url,
        "error_msg": error_msg,
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36",
        "Content-Type": "application/json",
    }
    urls_to_try = [CALLBACK_URL, "https://new.driveshare.top/api/instant/callback"]
    for url in list(dict.fromkeys(urls_to_try)):
        try:
            resp = requests.post(url, json=cb_data, headers=headers, timeout=15)
            if resp.status_code == 200:
                break
        except Exception:
            pass


def download_file(urls: List[str], dest_path: str):
    if isinstance(urls, str):
        urls = [urls]

    last_err = None
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36"}

    for attempt_idx, url in enumerate(urls):
        if not url:
            continue
        send_callback(status="processing", progress=5, step=f"downloading from source {attempt_idx+1}")

        t0 = time.time()
        try:
            with requests.get(url, stream=True, headers=headers, timeout=180) as r:
                if r.status_code in (403, 404, 429, 500):
                    last_err = f"HTTP {r.status_code}"
                    continue
                r.raise_for_status()
                total_size = int(r.headers.get("content-length", 0))
                downloaded = 0
                last_report = time.time()

                with open(dest_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=4 * 1024 * 1024):
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)
                            if total_size > 0 and time.time() - last_report > 5:
                                percent = int((downloaded / total_size) * 100)
                                send_callback(status="processing", progress=int(percent * 0.4), step=f"downloading ({percent}%)")
                                last_report = time.time()

            elapsed = time.time() - t0
            logger.info(f"Source downloaded in {elapsed:.1f}s")
            send_callback(status="processing", progress=40, step="downloaded")
            return True
        except Exception as e:
            last_err = str(e)[:120]
            if os.path.exists(dest_path):
                try:
                    os.remove(dest_path)
                except Exception:
                    pass
            continue

    raise Exception(f"All worker download URLs failed. Last error: {last_err}")


def chunked_reader(file_path: str) -> Generator[bytes, None, None]:
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            yield chunk


class SilentProgress:
    def add_task(self, description="", **kwargs):
        return 1
    def update(self, task_id, description=None, visible=None, **kwargs):
        pass
    def reset(self, task_id, **kwargs):
        pass
    def open(self, file, mode="rb", **kwargs):
        return open(file, mode)


def upload_to_gphotos_gpmc(file_path: str, filename: str, auth_data: str) -> Optional[str]:
    from gpmc.client import Client
    from gpmc.hash_handler import calculate_sha1_hash

    if "oauth2_foreground" not in auth_data:
        auth_data = auth_data.rstrip("&") + "&oauth2_foreground=1"

    last_err = None
    for attempt in range(3):
        try:
            client = Client(auth_data=auth_data, timeout=600)
            file_size = os.path.getsize(file_path)

            hash_bytes, hash_b64 = calculate_sha1_hash(Path(file_path), SilentProgress(), None)

            existing = client.api.find_remote_media_by_hash(hash_bytes)
            if existing:
                res = str(existing).strip().strip("'").strip('"')
                if res.startswith("bAF1Qip"):
                    res = res[1:]
                return res

            upload_token = client.api.get_upload_token(hash_b64, file_size)
            if not upload_token:
                raise ValueError("Failed to get Google Photos upload token")

            file_gen = chunked_reader(file_path)
            upload_response = client.api.upload_file(file=file_gen, upload_token=upload_token)
            if not upload_response:
                raise ValueError("upload_file returned empty response")

            media_key = client.api.commit_upload(
                upload_response_decoded=upload_response,
                file_name=filename,
                sha1_hash=hash_bytes,
                upload_timestamp=int(time.time()),
                model="Pixel XL",
                quality="original",
            )
            if isinstance(media_key, bytes):
                media_key = media_key.decode("utf-8", errors="ignore")
            media_key = str(media_key).strip().strip("'").strip('"')
            if media_key.startswith("b'") or media_key.startswith('b"'):
                media_key = media_key[2:]
            if media_key.endswith("'") or media_key.endswith('"'):
                media_key = media_key[:-1]
            if media_key.startswith("bAF1Qip"):
                media_key = media_key[1:]
            media_key = media_key.strip().strip("'").strip('"')
            return media_key
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(3)
                continue
            raise last_err


def main():
    if not DOWNLOAD_URLS:
        logger.error("Missing DOWNLOAD_URLS")
        send_callback(status="failed", error_msg="Missing DOWNLOAD_URLS")
        sys.exit(0)

    if not ACCOUNTS:
        logger.error("No accounts provided")
        send_callback(status="failed", error_msg="No Google Photos accounts provided")
        sys.exit(0)

    logger.info(f"Job started (batch_accounts={len(ACCOUNTS)})")

    try:
        download_file(DOWNLOAD_URLS, TEMP_FILE)

        uploaded_copies = []
        total_accounts = len(ACCOUNTS)

        for i, acc in enumerate(ACCOUNTS):
            acc_id = acc.get("id")
            api_key = acc.get("api_key")
            if not api_key:
                continue

            send_callback(status="processing", progress=40 + int(((i+1)/total_accounts)*50), step=f"uploading copy {i+1}/{total_accounts}")

            try:
                media_key = upload_to_gphotos_gpmc(TEMP_FILE, FILENAME, api_key)
                if media_key:
                    uploaded_copies.append(f"{acc_id}:{media_key}")
                    logger.info(f"Slot {i+1}/{total_accounts} uploaded OK")
                else:
                    logger.warning(f"Slot {i+1}/{total_accounts} returned empty key")
            except Exception as e:
                logger.error(f"Slot {i+1}/{total_accounts} failed: {str(e)[:120]}")

            if i < total_accounts - 1:
                time.sleep(5)

        if not uploaded_copies:
            raise Exception("Upload failed across all provided Google Photos accounts.")

        final_instant_url = ", ".join(uploaded_copies)
        send_callback(status="completed", progress=100, step="completed", instant_url=final_instant_url)
        logger.info(f"Done ({len(uploaded_copies)}/{total_accounts} uploaded)")

    except Exception as e:
        logger.error(f"Worker error: {str(e)[:150]}")
        send_callback(status="failed", error_msg=str(e)[:250])
        if any(w in str(e).lower() for w in ["unable to find", "500 server error", "404", "all worker download urls failed"]):
            sys.exit(0)
        sys.exit(1)
    finally:
        if os.path.exists(TEMP_FILE):
            try:
                os.remove(TEMP_FILE)
            except Exception:
                pass


if __name__ == "__main__":
    main()
