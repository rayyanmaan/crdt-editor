"""Last-writer-wins text: the naive baseline that loses edits on purpose.

The whole document is one value, plus a stamp saying which write it was.
When two replicas disagree, the one with the bigger stamp wins and the other
version is simply thrown away. It's what you get if you treat a document
like a single setting ("the latest save wins"), and it's here to show what
the CRDTs buy: in the same partition scenario, both sides' edits survive in
RGA and FugueMax, but only one side's survives here.

It does converge (every replica ends up with the same text), which is
exactly the point: converging isn't the same as keeping what people wrote.

The stamp is (counter, replica-incarnation), compared as a pair: counter
first, then the name to break ties. It's a logical counter, not the clock:
every write takes the biggest counter this replica has seen, plus one. So a
write always beats everything its writer had seen, and two writes made at
the same time, without seeing each other, are ordered by name.

It's sent every second in its own "lww" message (not inside the counter/set
sync, so a big set can't stop the text from getting through), and saved in
state.json with the counter and set.
"""

from rga import MAX_LAMPORT, valid_replica_name

START = (0, "")  # the empty document nobody has written yet


class LWWText:
    def __init__(self, text="", stamp=START):
        self.text = text
        self.stamp = stamp

    def write(self, text, writer):
        """A new version of the whole text, by `writer` (a replica-incarnation)."""
        if self.stamp[0] >= MAX_LAMPORT:
            raise ValueError("out of stamps")
        return LWWText(text, (self.stamp[0] + 1, writer))

    def merge(self, other):
        """The winner of two versions: the bigger stamp. The same stamp with
        different text means two different writes claimed one stamp, which
        can't happen with unique writer names: refuse it."""
        if other.stamp == self.stamp:
            if other.text != self.text:
                raise ValueError(f"two different texts with the same stamp {list(self.stamp)}")
            return self
        return other if other.stamp > self.stamp else self

    def to_dict(self):
        return {"text": self.text, "stamp": list(self.stamp)}

    @classmethod
    def from_dict(cls, data):
        """Build one from a peer's message or the disk, rejecting anything a
        replica could never have produced."""
        if not isinstance(data, dict) or set(data) != {"text", "stamp"}:
            raise ValueError("LWW text must have exactly text and stamp")
        text, stamp = data["text"], data["stamp"]
        if not isinstance(text, str) or any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
            raise ValueError("LWW text must be a string of whole characters")
        if not (isinstance(stamp, list) and len(stamp) == 2
                and isinstance(stamp[0], int) and not isinstance(stamp[0], bool)
                and 0 <= stamp[0] <= MAX_LAMPORT and isinstance(stamp[1], str)):
            raise ValueError("LWW stamp must be [counter, writer]")
        if stamp[0] == 0:
            if stamp[1] != "" or text != "":
                raise ValueError("only the empty start can have counter 0")
        elif not valid_replica_name(stamp[1]):
            raise ValueError("LWW stamp needs a writer")
        return cls(text, (stamp[0], stamp[1]))
