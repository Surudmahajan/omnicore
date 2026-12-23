"""
Shared pytest bootstrap: set isolated test environment variables before any
application module (config, database, main) is imported.
"""
import os
from pathlib import Path
import sys

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ["ENVIRONMENT"] = "development"
os.environ["JWT_SECRET"] = "test-secret-key-minimum-32-characters-long-12345"
os.environ["DATABASE_URL"] = f"sqlite:///{(BACKEND_DIR / 'tests' / 'test_omnicore.db').as_posix()}"
os.environ["DATABASE_PATH"] = (BACKEND_DIR / "tests" / "test_omnicore.db").as_posix()
os.environ["DATASET_STORAGE_PATH"] = (BACKEND_DIR / "tests" / "test_cache").as_posix()
os.environ["DISABLE_SCHEDULER"] = "true"
os.environ["HF_TOKEN"] = ""
os.environ["S3_BUCKET"] = ""
os.environ["OPENROUTER_API_KEY"] = ""
os.environ["RATE_LIMIT_ENABLED"] = "true"
