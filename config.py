import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

SECRET_KEY = os.getenv("SECRET_KEY", "change-me-in-production")
PORT = int(os.getenv("PORT", "8080"))
APP_BASE_URL = os.getenv("APP_BASE_URL", f"http://localhost:{PORT}").rstrip("/")

# Microsoft Entra ID (Azure AD)
MS_CLIENT_ID = os.getenv("MS_CLIENT_ID", "")
MS_CLIENT_SECRET = os.getenv("MS_CLIENT_SECRET", "")
MS_TENANT_ID = os.getenv("MS_TENANT_ID", "")
MS_AUTHORITY = f"https://login.microsoftonline.com/{MS_TENANT_ID}"
MS_REDIRECT_PATH = "/auth/callback"
# Files.ReadWrite lets us upload to the signed-in user's OneDrive.
MS_SCOPES = ["User.Read", "Files.ReadWrite"]

MS_CONFIGURED = bool(MS_CLIENT_ID and MS_CLIENT_SECRET and MS_TENANT_ID)

# Access through Entra app roles (shared with the staff portal). Empty = anyone in the org can sign in.
REQUIRED_ROLE = os.getenv("REQUIRED_ROLE", "")
ADMIN_ROLE = os.getenv("ADMIN_ROLE", "Apptools.Admin")
PORTAL_URL = os.getenv("PORTAL_URL", "https://apptools.hopehill.ca")

# Temp directory for download/conversion; EmptyDir on Azure (non-persistent).
WORK_DIR = Path(os.getenv("WORK_DIR", BASE_DIR / "tmp"))
WORK_DIR.mkdir(parents=True, exist_ok=True)

# OneDrive folder path where finished videos are saved (relative to the user's root).
ONEDRIVE_FOLDER = os.getenv("ONEDRIVE_FOLDER", "Hopehill Videos")
