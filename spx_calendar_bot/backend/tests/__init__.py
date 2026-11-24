"""Test package. Tests never touch the real paper-account database: unless DATABASE_URL is
already set, every test run uses a fresh throw-away SQLite file in the system temp folder."""
import os
import tempfile

os.environ.setdefault("SPXBOT_NO_USER_SETTINGS", "1")      # tests ignore settings saved from the app

if not os.getenv("DATABASE_URL"):
    _tmp = tempfile.mkdtemp(prefix="spxbot_test_db_")
    os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(_tmp, "test.db").replace("\\", "/")
