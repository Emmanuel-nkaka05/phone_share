"""One-time setup: creates the Android project and wires in the app, icons and permissions.

Run from this folder:  python setup.py
Needs the Flutter SDK on PATH.
"""
import shutil
import subprocess
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
app = here / "app"


def run(cmd, cwd):
    print(">", cmd)
    subprocess.run(cmd, cwd=cwd, shell=True, check=True)


if shutil.which("flutter") is None:
    sys.exit("flutter not found on PATH. Install the Flutter SDK first.")

if not app.exists():
    run("flutter create --platforms=android --project-name lan_hub --org com.lanhub app", here)

shutil.copy(here / "pubspec.yaml", app / "pubspec.yaml")
(app / "lib").mkdir(exist_ok=True)
shutil.copy(here / "lib" / "main.dart", app / "lib" / "main.dart")
shutil.copytree(here / "assets", app / "assets", dirs_exist_ok=True)
shutil.rmtree(app / "test", ignore_errors=True)

manifest = app / "android" / "app" / "src" / "main" / "AndroidManifest.xml"
text = manifest.read_text(encoding="utf-8")
perms = [
    "android.permission.INTERNET",
    "android.permission.ACCESS_NETWORK_STATE",
    "android.permission.ACCESS_WIFI_STATE",
    "android.permission.CHANGE_WIFI_MULTICAST_STATE",
]
add = "".join(f'    <uses-permission android:name="{p}"/>\n' for p in perms if p not in text)
if add:
    text = text.replace("<application", add + "    <application", 1)
    manifest.write_text(text, encoding="utf-8")

run("flutter pub get", app)
print("\nDone. cd app  then  flutter run")
