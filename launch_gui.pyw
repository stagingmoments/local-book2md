import os
import site
import sys
from pathlib import Path

if getattr(sys, "frozen", False):
    APP_ROOT = Path(sys.executable).resolve().parent
else:
    APP_ROOT = Path(__file__).resolve().parent
VENV_DIR = APP_ROOT / ".venv"
VENV_SITE = VENV_DIR / "Lib" / "site-packages"
VENV_SCRIPTS = VENV_DIR / "Scripts"

if VENV_SITE.exists() and str(VENV_SITE) not in sys.path:
    site.addsitedir(str(VENV_SITE))

os.environ.setdefault("VIRTUAL_ENV", str(VENV_DIR))
if VENV_SCRIPTS.exists():
    cur_path = os.environ.get("PATH", "")
    scripts_str = str(VENV_SCRIPTS)
    if scripts_str.lower() not in cur_path.lower():
        os.environ["PATH"] = f"{scripts_str};{cur_path}" if cur_path else scripts_str

src_dir = str(APP_ROOT / "src")
if src_dir not in sys.path:
    sys.path.insert(0, src_dir)

from pdf_to_md.config import enforce_non_c_env  # noqa: E402

enforce_non_c_env()

from pdf_to_md.gui import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
