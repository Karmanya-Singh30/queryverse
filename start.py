"""One command to run QUERYVERSE locally: python start.py
Sets up .venv, installs deps, builds the UI once, then serves UI + API on http://127.0.0.1:8000 (localhost only)."""
import os, subprocess, sys, threading, time, venv, webbrowser

ROOT = os.path.dirname(os.path.abspath(__file__))
VENV = os.path.join(ROOT, ".venv")
PY = os.path.join(VENV, "Scripts" if os.name == "nt" else "bin", "python")
FE = os.path.join(ROOT, "frontend")
PORT = os.environ.get("QV_PORT", "8000")

def run(*cmd, cwd=ROOT):
    subprocess.run(cmd, cwd=cwd, check=True, shell=(os.name == "nt" and cmd[0] == "npm"))

if not os.path.exists(PY):
    print("Creating .venv ..."); venv.create(VENV, with_pip=True)
if subprocess.run([PY, "-c", "import fastapi, uvicorn, sqlglot, multipart"], capture_output=True).returncode:
    print("Installing Python packages ..."); run(PY, "-m", "pip", "install", "-q", "-r", "backend/requirements.txt")
if not os.path.isfile(os.path.join(FE, "dist", "index.html")):
    print("Building the UI (first run only; needs Node 22+) ...")
    try:
        run("npm", "ci", cwd=FE); run("npm", "run", "build", cwd=FE)
    except (OSError, subprocess.CalledProcessError):
        sys.exit("UI build failed. Install Node 22+ (https://nodejs.org) and run again.")
sample = os.path.join(ROOT, "samples", "shop.db")
if not os.path.exists(sample):
    run(PY, "samples/make_samples.py", "samples")
print(f"\nQUERYVERSE: http://127.0.0.1:{PORT}   (sample database to import: {sample})\nCtrl+C to stop.\n")
threading.Thread(target=lambda: (time.sleep(2), webbrowser.open(f"http://127.0.0.1:{PORT}")), daemon=True).start()
run(PY, "-m", "uvicorn", "queryverse.app:app", "--host", "127.0.0.1", "--port", PORT, cwd=os.path.join(ROOT, "backend"))
