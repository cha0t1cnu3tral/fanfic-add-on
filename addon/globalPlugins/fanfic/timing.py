import re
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


def weight(value):
    # Express long words and punctuation pauses in equivalent spoken words.
    return .8 * len(value.split()) + .04 * len(value) + .35 * len(re.findall(r"[.,!?;:]", value))


class Estimate:
    def __init__(self, profiles, profile):
        self.profiles = profiles
        self.profile = profile
        self.unit = 60 / profile.wpm
        previous = profiles.get(profile.key)
        if previous:
            self.unit = previous["unit"]

    def seconds(self, value):
        return weight(value) * self.unit

    def learn(self, value, elapsed):
        size = weight(value)
        if size < 8 or elapsed < .5:
            return False
        measured = elapsed / size
        if not .02 <= measured <= 2:
            return False
        previous = self.profiles.get(self.profile.key, {})
        count = previous.get("weight", 0)
        if count >= 100 and not .4 <= measured / self.unit <= 2.5:
            return False
        # Limit the influence of a single paragraph and adapt to later changes.
        sample = min(100, size)
        alpha = sample / (20 + count + sample)
        self.unit += alpha * (measured - self.unit)
        self.profiles[self.profile.key] = {"weight": min(600, count + sample), "unit": self.unit}
        return True
