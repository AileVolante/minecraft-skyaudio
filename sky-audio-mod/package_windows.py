"""Build a clean-install Windows ZIP from a built Fabric jar."""
import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

root = Path(__file__).resolve().parent.parent
parser = argparse.ArgumentParser()
parser.add_argument("jar", type=Path)
args = parser.parse_args()
with ZipFile(args.jar) as jar:
    metadata = json.loads(jar.read("fabric.mod.json"))
    if metadata["id"] != "skyaudio":
        parser.error("Expected the Sky Audio mod")
    version = metadata["version"]

target = args.jar.parent / f"sky-audio-windows-{version}.zip"
with ZipFile(target, "w", ZIP_DEFLATED) as bundle:
    bundle.write(args.jar, f"mods/sky-audio-mod-{version}.jar")
    for module in ("atmos_bridge", "atmos_renderer", "atmos_reverb", "mc_sound_provider", "speaker_meter", "channel_monitor"):
        bundle.write(root / "sky-audio-native" / f"{module}.py", f"sky-audio-native/{module}.py")
    bundle.writestr("config/skyaudio.properties",
                    "emitAtmosEvents=true\nautoStartBridge=true\nbridgePython=py\n"
                    "muteOriginal=true\nemitterDebugLog=false\n")
    bundle.write(root / "sky-audio-mod" / "安装说明.txt", "安装说明.txt")
print(target.resolve())
