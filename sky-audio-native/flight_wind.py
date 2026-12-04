"""Stereo flight wind. Local assets are interleaved 48 kHz float32 PCM."""
from array import array
import math
import subprocess
from mc_sound_provider import FFMPEG
from speaker_meter import SPK_VEC

BEDS = dict(zip("FL FR C SL SR BL BR TFL TFR TBL TBR".split(),
                "L R C Lss Rss Lrs Rrs Ltf Rtf Ltr Rtr".split()))
from pathlib import Path


DIRECTION_SHARE = 0.33
START_SPEED = 1.5  # blocks per second


def wind_shares(direction):
    # Positive continuous weights avoid a channel cut or azimuth flip at either pole.
    length = math.hypot(*direction)
    x, y, z = (v / length for v in direction)
    weights = {name: math.exp(4 * (x*sx + y*sy + z*sz - 1))
               for name, (sx, sy, sz) in SPK_VEC.items()}
    total = sum(weights.values())
    return {name: weight / total for name, weight in weights.items()}


class FlightWind:
    def __init__(self, folder):
        self.tracks = []
        self.cursor = 0
        for name in ("wind.mp3", "whistling-wind.mp3"):
            path = Path(folder) / name
            if not path.exists():
                self.tracks.clear()
                break
            pcm = array("f")
            try:
                raw = subprocess.check_output([FFMPEG, "-v", "error", "-i", str(path),
                    "-ar", "48000", "-ac", "2", "-f", "f32le", "-"], timeout=30)
                pcm.frombytes(raw)
            except (TypeError, OSError, subprocess.SubprocessError) as error:
                print("[FlightWind] decode failed:", path, error, flush=True)
                self.tracks.clear()
                break
            if len(pcm) < 96000 or len(pcm) % 2:
                self.tracks.clear()
                break
            # Blend the last half-second into the beginning and wrap after the overlap.
            fade = 24000
            for i in range(fade):
                t = i / fade
                for c in (0, 1):
                    j = 2*i+c
                    pcm[j] = pcm[len(pcm)-2*fade+j]*(1-t) + pcm[j]*t
            del pcm[-2*fade:]
            rms = math.sqrt(sum(x*x for x in pcm)/len(pcm))
            self.tracks.append((pcm, 0.085/max(rms, 0.001)))

    def render(self, frames, speed, direction=None):
        if not self.tracks:
            return None
        level = min(1.0, max(0.0, (speed - START_SPEED) / (32.0 - START_SPEED)))
        if level == 0:
            return None
        gains = (math.sqrt(level), 0.178 * min(1.0, max(0.0, (speed-25.6)/6.4))**2)
        out = [array("f", [0])*frames for _ in range(2)]
        for (pcm, scale), gain in zip(self.tracks, gains):
            if gain == 0:
                continue
            offset = self.cursor % (len(pcm)//2)
            for i in range(frames):
                j = 2*((offset+i) % (len(pcm)//2))
                out[0][i] += pcm[j]*scale*gain
                out[1][i] += pcm[j+1]*scale*gain
        self.cursor += frames
        if direction is None or math.hypot(*direction) < 1e-8:
            return dict(zip(("L", "R"), out))
        shares = wind_shares(direction)
        result = {}
        for name, bed in BEDS.items():
            share = shares[name] * DIRECTION_SHARE
            if bed in ("L", "R"):
                share += (1 - DIRECTION_SHARE) / 2
            if share:
                scale = math.sqrt(2 * share)
                if bed == "C":
                    samples = ((a+b)*0.5 for a,b in zip(*out))
                else:
                    samples = out[int(bed.startswith("R"))]
                result[bed] = array("f", (sample*scale for sample in samples))
        return result
