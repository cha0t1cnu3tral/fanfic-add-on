import re
from collections import Counter
from hashlib import blake2s
from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    driver: str
    voice: str
    rate: int
    boost: bool
    offset: int
    pitch: int

    @property
    def key(self):
        return repr((self.driver, self.voice, self.rate, self.boost, self.offset, self.pitch))

    @property
    def wpm(self):
        rate = min(100, max(0, self.rate + self.offset))
        if self.driver == "espeak":
            return (80 + 3.69 * rate) * (3 if self.boost else 1)
        if self.driver in ("oneCore", "sapi5") and self.boost:
            return 180 * (.5 + .055 * rate)
        return 180 * (.5 + .01 * rate)


def capture(synth, settings):
    def read(name, default):
        try:
            return getattr(synth, name)
        except Exception:
            return default

    rate = read("rate", 50)
    if not isinstance(rate, (float, int)):
        rate = 50
    return Profile(str(read("name", "unknown")), str(read("voice", "")),
                   int(rate), bool(read("rateBoost", False)), settings["rate"], settings["pitch"])



TOKENS = re.compile(r"\w+(?:['\u2019]\w+)*|\.{3,}|[!?]+|[^\w\s]")
MAX_WORDS = 2000


def features(value):
    counts = Counter()
    size = 0.
    for token, n in Counter(TOKENS.findall(value.casefold())).items():
        if token[0].isalnum() or token[0] == "_":
            size += n * (.8 + .04 * len(token))
            if len(token) <= 64:
                # Keep word identities local without recording the original text.
                key = blake2s(token.encode("utf8"), digest_size=8).hexdigest()
                counts[key] += n
        else:
            size += n * (.35 if token[0] in ".!?,;:\u2026\u2014" else .04)
            counts["p" + token[:3]] += n
    return size, counts


class Estimate:
    def __init__(self, profiles, profile):
        self.profiles = profiles
        self.profile = profile
        self.state = profiles.get(profile.key, {})
        self.unit = self.state.get("unit", 60 / profile.wpm)
        self.adjustments = self.state.get("adjustments", {})

    def predict(self, sample):
        size, counts = sample
        correction = sum(self.adjustments.get(k, 0) * n for k, n in counts.items())
        return max(.2 * size, size + correction) * self.unit

    def seconds(self, value):
        return self.predict(features(value))

    def learn(self, value, elapsed):
        sample = features(value)
        size, counts = sample
        if size < 5 or elapsed < .5 or not .02 <= elapsed / size <= 2:
            return False
        count = self.state.get("weight", 0)
        expected = self.predict(sample)
        if count >= 100 and not .4 <= elapsed / expected <= 2.5:
            return False
        # First learn the overall pace. Fit the residual to recurring tokens
        # using normalized online regression, giving punctuation more weight.
        error = (elapsed - expected) / self.unit
        amount = min(100, size)
        self.unit *= 1 + (amount / (20 + count + amount)) * error / size
        if count >= 50:
            frequencies = self.state.setdefault("frequency", {})
            slots = self.state.setdefault("slots", {})
            factors = {}
            for key, n in counts.items():
                punctuation = key.startswith("p")
                if not punctuation and key not in frequencies:
                    slot = str(int(key, 16) % MAX_WORDS)
                    old = slots.get(slot)
                    if old:
                        frequencies[old] -= n
                        if frequencies[old] > 0:
                            continue
                        del frequencies[old]
                        self.adjustments.pop(old, None)
                        factors.pop(old, None)
                    slots[slot] = key
                hits = frequencies[key] = min(1000, frequencies.get(key, 0) + n)
                if punctuation or hits >= 4:
                    factors[key] = n * (3 if punctuation else 1)
            norm = 8 + sum(counts[k] * v for k, v in factors.items())
            for key, factor in factors.items():
                change = .15 * error * factor / norm
                adjustment = self.adjustments.get(key, 0) + change
                self.adjustments[key] = min(2, max(-.6, adjustment))
        self.state.update(unit=self.unit, weight=min(600, count + amount), adjustments=self.adjustments)
        self.profiles[self.profile.key] = self.state
        return True
