import os

APP_NAME = os.getenv("APP_NAME", "ISP Billing")
APP_ENV = os.getenv("APP_ENV", "production")
APP_SECRET = os.getenv("APP_SECRET", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() == "true"
