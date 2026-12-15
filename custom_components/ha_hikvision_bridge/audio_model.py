"""Local YAMNet inference for the recorder-wide Audio Sentinel.

Weights and class indices from https://github.com/tensorflow/models/tree/master/research/audioset/yamnet.
The fixed offset table only applies to the exact SHA-256 checked Google release.
No TensorFlow runtime, unpickling, or third-party model code is required.
"""

from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import tempfile
from urllib.request import urlopen

URL = "https://storage.googleapis.com/audioset/yamnet.h5"
SHA256 = "13c3308955bbfaef262f175ac9c40e47b134573a93984f009220dd7cc12a1744"
SIZE = 15_296_092
WINDOW = 15600
HOP = 7680

# Indices in Google's yamnet_class_map.csv. Use exact classes so that
# similarly named sounds and unrelated loud transients stay distinct.
SOUNDS = {
    "birdsong": (106, 107, 108, 109, 110, 111, 112, 113, 114, 115),
    "dog_bark": (69, 70, 71, 73),
    "dog_howl": (72,),
    "cat_meow": (78,),
    "rooster": (94, 95),
    "insect": (121,),
    "speech": (0,),
    "shout": (6, 10),
    "scream": (11,),
    "baby_cry": (20,),
    "footsteps": (48,),
    "music": (132,),
    "rain": (283, 284, 285),
    "thunder": (280, 281),
    "wind": (277, 279),
    "doorbell": (349, 350),
    "door_slam": (352,),
    "knock": (353,),
    "glass_break": (437,),
    "impact": (454, 455, 460, 463, 464),
    "gunshot": (421,),
    "fireworks": (426, 427),
    "siren": (317, 318, 319, 390, 391),
    "smoke_alarm": (393,),
    "fire_alarm": (394,),
    "vehicle": (294, 300, 301, 308, 310, 315, 320),
    "car_alarm": (304,),
    "horn": (302, 312),
    "engine": (337, 345, 346, 347),
    "power_tool": (414, 415, 418, 419),
}
DEFAULT_SOUNDS = tuple(SOUNDS)
# Extra labels use the same inference pass and are opt-in for existing installations.
SOUNDS.update({
    "laughter": (13, 14, 17),
    "crying": (19,),
    "singing": (24, 29),
    "whistling": (35,),
    "snoring": (38,),
    "cough": (42,),
    "sneeze": (44,),
    "clapping": (58, 62),
    "growling": (74,),
    "purring": (77,),
    "horse": (82,),
    "cricket": (122,),
    "frog": (127,),
    "bicycle_bell": (198,),
    "waves": (288, 289),
    "skidding": (306,),
    "train": (323, 324),
    "helicopter": (333,),
    "airplane": (334,),
    "lawn_mower": (340,),
    "chainsaw": (341,),
    "sliding_door": (351,),
    "dishes": (358,),
    "water_tap": (364,),
    "vacuum_cleaner": (371,),
    "keys_jangling": (373,),
    "typing": (378,),
    "alarm_clock": (389,),
    "buzzer": (392,),
    "hammer": (413,),
})

# Byte offsets for kernel, batch normalization beta, mean and variance.
# Generated once from contiguous float32 datasets using h5py Dataset.id.get_offset()
# in layer order (conv, then depthwise/pointwise pairs). Reject any other file.
_OFFSETS = (
    (14928, 16080, 16208, 16336),
    (27512, 16464, 16592, 16720),
    (39088, 28664, 28920, 29176),
    (57848, 64792, 65048, 65304),
    (71728, 65560, 66072, 109680),
    (117208, 110192, 110704, 111216),
    (131344, 201520, 202032, 202544),
    (209496, 203056, 219016, 219528),
    (225680, 220040, 361664, 362688),
    (369696, 383552, 384576, 387648),
    (392544, 388672, 659600, 660624),
    (667304, 681160, 682184, 685256),
    (690152, 1219080, 1223176, 1225224),
    (1231160, 1254232, 1258328, 1260376),
    (1265272, 2318488, 2322584, 2324632),
    (2330568, 2353640, 2357736, 2359784),
    (2364680, 3417896, 3421992, 3424040),
    (3429984, 3453064, 3457160, 3459208),
    (3464104, 4517328, 4521424, 4523472),
    (4529416, 4552496, 4556592, 4558640),
    (4563536, 5616760, 5620856, 5622904),
    (5628848, 5651928, 5656024, 5658072),
    (5662968, 6716192, 6720288, 6722336),
    (6728280, 6751360, 6755456, 6757504),
    (6762400, 8864200, 8870344, 8874440),
    (8882760, 8924272, 8930416, 8934512),
    (8941456, 13140408, 13146552, 13150648),
)


def _check(data):
    if len(data) != SIZE or hashlib.sha256(data).hexdigest() != SHA256:
        raise ValueError("Invalid YAMNet weights")
    return data


def load_model(directory):
    """Executor only. Download once and atomically cache verified weights."""
    path = Path(directory) / "yamnet-v1.h5"
    if path.is_file():
        with path.open("rb") as handle:
            cached = handle.read(SIZE + 1)
        try:
            _check(cached)
        except ValueError:
            # Leave the old file in place until the replacement passes the
            # pinned size and digest checks and can be swapped atomically.
            pass
        else:
            return Yamnet(cached)
    with urlopen(URL, timeout=25) as response:
        data = _check(response.read(SIZE + 1))
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.close()
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)
    return Yamnet(data)


class Yamnet:
    """CPU inference on overlapping 16 kHz mono windows, off the HA loop."""

    def __init__(self, data):
        import numpy as np

        self.np = np
        _check(data)

        def tensor(offset, shape):
            return np.frombuffer(data, dtype="<f4", count=math.prod(shape), offset=offset).reshape(shape)

        self.layers = []
        channels = 1
        for index, (weights, beta, mean, variance) in enumerate(_OFFSETS):
            depthwise = index % 2 == 1
            out = channels if depthwise else (32, 64, 128, 128, 256, 256, 512, 512, 512,
                                                512, 512, 512, 1024, 1024)[index // 2]
            shape = (3, 3, out) if depthwise or index == 0 else (channels, out)
            scale = 1 / np.sqrt(tensor(variance, (out,)) + 1e-4)
            bias = tensor(beta, (out,)) - tensor(mean, (out,)) * scale
            self.layers.append((tensor(weights, shape) * scale, bias))
            channels = out

        self.logits = tensor(13157944, (1024, 521))
        self.bias = tensor(15294008, (521,))
        self.hann = np.hanning(401)[:-1].astype("f")
        frequencies = np.log1p(np.linspace(0, 8000, 257)[:, None] / 700)
        edges = np.linspace(math.log1p(125/700), math.log1p(7500/700), 66)
        self.mel = np.maximum(0, 1 - abs(frequencies - edges[1:-1]) / (edges[1] - edges[0])).astype("f")

    def scores(self, waveform):
        np = self.np
        samples = np.asarray(waveform, dtype="f")
        if samples.shape != (WINDOW,) or not np.isfinite(samples).all():
            raise ValueError("Invalid audio window")
        frames = np.lib.stride_tricks.sliding_window_view(samples, 400)[::160]
        spectrum = np.abs(np.fft.rfft(frames * self.hann, n=512)).astype("f")
        x = np.log(np.einsum("tf,fm->tm", spectrum, self.mel) + 0.001)[:, :, None]
        for index, (kernel, bias) in enumerate(self.layers):
            if kernel.ndim == 3:
                stride = 2 if index in (0, 3, 7, 11, 23) else 1
                pad = (2 - stride, 1)
                padded = np.pad(x, (pad, pad, (0, 0)))
                x = sum(padded[i:i+x.shape[0]:stride, j:j+x.shape[1]:stride] * kernel[i, j]
                        for i in range(3) for j in range(3))
            else:
                # Single-threaded contractions avoid competing with HA's other workers.
                x = np.einsum("ijk,kl->ijl", x, kernel)
            x += bias
            np.maximum(x, 0, out=x)
        logits = np.einsum("i,ij->j", x.mean(axis=(0, 1)), self.logits) + self.bias
        return 1 / (1 + np.exp(-np.clip(logits, -80, 80)))

    def classify(self, pcm16):
        scores = self.scores(self.np.asarray(pcm16, dtype="f") / 32768.0)
        return {label: float(max(scores[i] for i in indices)) for label, indices in SOUNDS.items()}
