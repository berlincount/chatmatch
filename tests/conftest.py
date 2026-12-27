import os
import sys
import tempfile

# Ensure the repo root is on sys.path so `import app` works.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# Create the temporary directory *before* setting DATABASE_URI so the file
# exists by the time create_app() connects. Use an absolute POSIX-style path
# so SQLite does not interpret the drive-letter as a relative path.
_TMP = tempfile.mkdtemp(prefix="chatmatch-test-")
os.environ["DATABASE_URI"] = "sqlite:///" + os.path.join(_TMP, "test.sqlite3").replace("\\", "/")
os.environ["SESSION_DIR"] = os.path.join(_TMP, "sessions").replace("\\", "/")
os.environ.pop("DEBUG", None)  # app.debug must be False so matches get persisted
os.environ.pop("TESTING", None)
os.environ["SECRET_KEY"] = "test-secret-key"
os.environ["CHATMATCH_RECALC_SECRET"] = "test-recalc-secret"
os.environ["CHATMATCH_ADMIN_PASSWORD"] = "test-admin-password"
os.environ["PYTHONUTF8"] = "1"
