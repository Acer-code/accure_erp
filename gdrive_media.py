import os
import re
import io
import base64

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

SCOPES = ["https://www.googleapis.com/auth/drive.file"]

_DATA_URI_RE = re.compile(r"^data:(?P<mime>[^;]+);base64,(?P<data>.+)$", re.DOTALL)


def _get_drive_service():
    client_id = os.getenv("GDRIVE_CLIENT_ID")
    client_secret = os.getenv("GDRIVE_CLIENT_SECRET")
    refresh_token = os.getenv("GDRIVE_REFRESH_TOKEN")

    if not all([client_id, client_secret, refresh_token]):
        raise Exception("Google Drive credentials are not configured (GDRIVE_CLIENT_ID / GDRIVE_CLIENT_SECRET / GDRIVE_REFRESH_TOKEN missing)")

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        client_id=client_id,
        client_secret=client_secret,
        token_uri="https://oauth2.googleapis.com/token",
        scopes=SCOPES,
    )
    return build("drive", "v3", credentials=creds)


def _extension_for_mime(mime: str) -> str:
    mapping = {
        "image/png": "png",
        "image/jpeg": "jpg",
        "image/jpg": "jpg",
        "image/webp": "webp",
        "video/mp4": "mp4",
        "video/quicktime": "mov",
        "video/webm": "webm",
    }
    return mapping.get(mime, mime.split("/")[-1] if "/" in mime else "bin")


def upload_base64_to_drive(data_uri: str, filename: str) -> str:

    match = _DATA_URI_RE.match(data_uri or "")
    if not match:
        raise Exception("provided string is not a valid base64 data URI")

    mime = match.group("mime")
    raw_b64 = match.group("data")
    file_bytes = base64.b64decode(raw_b64)

    ext = _extension_for_mime(mime)
    full_filename = f"{filename}.{ext}"

    folder_id = os.getenv("GDRIVE_FOLDER_ID")
    file_metadata = {"name": full_filename}
    if folder_id:
        file_metadata["parents"] = [folder_id]

    media = MediaIoBaseUpload(io.BytesIO(file_bytes), mimetype=mime, resumable=False)

    service = _get_drive_service()
    uploaded = service.files().create(
        body=file_metadata,
        media_body=media,
        fields="id, webViewLink"
    ).execute()

    file_id = uploaded["id"]

    try:
        service.permissions().create(
            fileId=file_id,
            body={"type": "anyone", "role": "reader"},
        ).execute()
    except Exception:
        pass

    return uploaded.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view"