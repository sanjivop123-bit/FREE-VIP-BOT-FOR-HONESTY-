#!/data/data/com.termux/files/usr/bin/bash
# One-time Termux setup for the Quotex library.   Run:  bash termux_setup.sh
cd "$(dirname "$0")"
echo "== 1/4  Termux packages =="
pkg update -y
pkg install -y git python-numpy
python -c "import pandas" 2>/dev/null || pkg install -y python-pandas || { pkg install -y tur-repo && pkg install -y python-pandas; }
python -c "import pydantic" 2>/dev/null || pkg install -y python-pydantic
echo "== 2/4  let the virtual environment see these packages =="
if [ -n "$VIRTUAL_ENV" ] && [ -f "$VIRTUAL_ENV/pyvenv.cfg" ]; then
  sed -i 's/include-system-site-packages = false/include-system-site-packages = true/' "$VIRTUAL_ENV/pyvenv.cfg"
fi
echo "== 3/4  python packages =="
pip install "websockets>=12,<14" loguru cloudscraper beautifulsoup4 requests "setuptools<81"
pip install --no-deps git+https://github.com/A11ksa/API-Quotex.git
echo "== 4/4  check =="
python - <<'PY'
import sys
sys.path.append("termux_stubs")
for m in ("numpy", "pandas", "pydantic", "websockets", "loguru", "cloudscraper", "bs4"):
    try:
        __import__(m); print("OK  ", m)
    except Exception as e:
        print("FAIL", m, repr(e))
try:
    import api_quotex; print("OK   api_quotex  ->  Quotex library is READY")
except Exception as e:
    print("FAIL api_quotex", repr(e))
PY
