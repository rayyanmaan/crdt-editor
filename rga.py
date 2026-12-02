"""RGA (Replicated Growable Array): shared text that several replicas can edit
at once and still end up identical. Roh et al. (2011).

This file is the data structure only. Sending ops between replicas, and
making sure each one arrives after what it depends on, is in causal.py.

The ideas, in short:
- Every character gets a permanent ID, (lamport, replica). Positions like
  "character 5" shift when someone else types; IDs never do.
- An insert says "put this character right after the character with ID x",
  not "at position 5".
- A deleted character stays in the list as an invisible tombstone, so a
  later insert that says "after it" still has somewhere to go.
- Inserts at the same spot are ordered by ID, biggest first. Every replica
  compares IDs the same way, so every replica picks the same order.

Why every replica ends up with the same order
---------------------------------------------
Picture the document as a tree: each character is a child of the character
it was inserted after, and siblings are ordered biggest ID first. The list
is that tree read top-down, each node followed by all its descendants.

Inserting a new node N after P keeps the list in that order. Right after P
come P's children, biggest first, each followed by its descendants. Every
child bigger than N, and everything typed after it, has an ID bigger than N
(a descendant is always created later, so its Lamport number is bigger). So
"skip every bigger ID" passes over exactly those blocks, and the first
smaller ID is exactly where N belongs. The tree itself doesn't depend on the
order ops arrive in (each op names its parent, and IDs compare the same way
everywhere), so the same ops give the same list on every replica. Deletes
only set a flag on a node that never moves.

This needs: the character an op refers to is already here (causal.py takes
care of that), an insert's Lamport number is bigger than the one it follows,
IDs are unique and never change, and tombstones are kept.

Example: two replicas have "ac". A inserts x after "a" with ID (3, "A") and
B inserts y after "a" with ID (3, "B"). (3, "B") is bigger, so y goes first:
both end up with "ayxc", whichever op arrives first.

Ops are plain dicts so they can be sent as JSON later:
    {"kind": "insert", "id": [3, "A#1001"], "after": [2, "A#1001"], "char": "x"}
    {"kind": "insert", "id": [1, "A#1001"], "after": null, "char": "h"}   # at the start
    {"kind": "delete", "target": [3, "A#1001"]}
"""


from itertools import islice

from blocks import BLOCK_SIZE, BlockList


class MissingDependency(Exception):
    """An op refers to a character this replica doesn't have yet.

    Applying it now would mean guessing where it goes. The caller should hold
    it back until the character arrives (causal delivery).
    """


class Node:
    __slots__ = ("id", "after", "char", "deleted", "block")

    def __init__(self, id, after, char):
        self.id = id
        self.after = after  # kept so a conflicting duplicate can be spotted
        self.char = char
        self.deleted = False
        self.block = None  # which block of the document it's in (blocks.py)


ROOT = (0, "")  # the invisible start of the document; real IDs have lamport >= 1


class RGA:
    def __init__(self, replica, block_size=BLOCK_SIZE):
        self.replica = replica  # "<replica>#<incarnation>", unique per run
        # Lamport clock: at least every lamport of an insert applied here, so
        # our next insert (clock + 1) gets a bigger number than all of them.
        self.clock = 0
        root = Node(ROOT, None, "")
        root.deleted = True  # never shown, so never counted as visible
        # Document order, tombstones included, stored in blocks so that a
        # position can be found without walking everything (blocks.py).
        self.nodes = BlockList(root, block_size)
        self.by_id = {ROOT: root}
        # How many characters are visible, kept as nodes are added and
        # deleted, so asking for the length doesn't walk the whole list.
        self.length = 0

    # ---- reading ---------------------------------------------------------

    def text(self):
        return "".join(n.char for n in self.nodes if not n.deleted)

    def visible(self):
        return [n for n in self.nodes if not n.deleted]

    def all_nodes(self):
        """Every node in order, tombstones included, without the root."""
        return islice(self.nodes, 1, None)

    def __len__(self):
        return self.length

    # ---- local edits (this replica's own typing) --------------------------

    def insert_local(self, index, char):
        """Insert `char` so it ends up at visible position `index`.

        Returns the op, to be sent to the other replicas.
        """
        if not 0 <= index <= self.length:
            raise IndexError(f"insert position {index} out of range")
        after = self.nodes.visible_at(index - 1).id if index > 0 else ROOT
        op = {"kind": "insert", "id": [self.clock + 1, self.replica], "after": encode_id(after), "char": char}
        validate_op(op)  # before touching the clock, so a rejected insert changes nothing
        self.clock += 1
        self.apply(op)
        return op

    def delete_local(self, index):
        """Delete the character at visible position `index`. Returns the op."""
        if not 0 <= index < self.length:
            raise IndexError(f"delete position {index} out of range")
        op = {"kind": "delete", "target": encode_id(self.nodes.visible_at(index).id)}
        self.apply(op)
        return op

    # ---- applying any op, ours or another replica's -------------------------

    def can_apply(self, op):
        """True if the op can be applied now: what it refers to is here, or
        it's an insert we already have (applying it again is a no-op, or an
        error if it conflicts, either way not something to wait for)."""
        validate_op(op)
        if op["kind"] == "insert" and decode_id(op["id"]) in self.by_id:
            return True
        needed = op["after"] if op["kind"] == "insert" else op["target"]
        return decode_id(needed) in self.by_id

    def apply(self, op):
        """Apply an op. Applying the same op twice changes nothing."""
        validate_op(op)
        if op["kind"] == "insert":
            self._insert(decode_id(op["id"]), decode_id(op["after"]), op["char"])
        else:
            self._delete(decode_id(op["target"]))

    def _insert(self, id, after, char):
        if id in self.by_id:
            existing = self.by_id[id]
            if (existing.after, existing.char) != (after, char):
                # Two different inserts with one id: replicas that got them in
                # different orders would keep different ones and never agree.
                # IDs must be unique and an op never changes, so this is a bug
                # or a misbehaving peer. Refuse it loudly.
                raise ValueError(f"conflicting duplicate of insert {id}")
            return  # seen it already
        if after not in self.by_id:
            raise MissingDependency(f"insert {id} goes after {after}, which isn't here yet")

        # Keep the clock ahead of every ID we've seen, so our next insert gets
        # a bigger lamport number than anything we know about.
        self.clock = max(self.clock, id[0])

        # Start just after `after`, skip every node with a bigger ID, and stop
        # at the first one with a smaller ID. The skipped nodes are inserts at
        # this same spot that win the tie-break, plus everything typed after
        # them (which has even bigger IDs). The module docstring explains why
        # this gives the same order whatever order the ops arrive in.
        prev = self.by_id[after]
        for following in self.nodes.following(prev):
            if following.id < id:
                break
            prev = following

        node = Node(id, after, char)
        self.nodes.insert_after(prev, node)
        self.by_id[id] = node
        self.length += 1

    def _delete(self, target):
        # (validate_op already refuses a delete of the root.)
        if target not in self.by_id:
            raise MissingDependency(f"delete of {target}, which isn't here yet")
        node = self.by_id[target]
        if not node.deleted:  # deleting it again (a duplicate) changes nothing
            node.deleted = True  # a tombstone: it keeps its place
            self.nodes.deleted(node)
            self.length -= 1

    def guess(self, op):
        """With the causal buffer off (the experiment): apply now if we can,
        otherwise guess. An insert whose character is missing goes at the
        start; a delete whose character is missing is lost."""
        if self.can_apply(op):
            self.apply(op)
        elif op["kind"] == "insert":
            self.apply({**op, "after": encode_id(ROOT)})

    # ---- what causal.py uses besides insert/delete/apply ---------------------

    @staticmethod
    def validate(op):
        validate_op(op)

    @staticmethod
    def op_origin(op):
        """Which replica made an insert (deletes don't say)."""
        return op["id"][1] if op["kind"] == "insert" else None

    def room_for(self, count):
        """Whether `count` more local inserts fit before IDs run out."""
        return self.clock + count <= MAX_LAMPORT

    def tombstones(self):
        return len(self.nodes) - 1 - self.length  # every node but the root that isn't visible

    # ---- for tests and the dashboard -----------------------------------------

    def state(self):
        """Every node in order, tombstones included. Equal on two replicas
        means they hold exactly the same document, not just the same text."""
        return [(list(n.id), n.char, n.deleted) for n in self.all_nodes()]

    def structural_state(self):
        """state() plus what each character was typed after: everything
        that has to match between replicas."""
        return [(list(n.id), encode_id(n.after), n.char, n.deleted) for n in self.all_nodes()]


# ---- IDs on the wire --------------------------------------------------------

def encode_id(id):
    return None if id == ROOT else [id[0], id[1]]


def decode_id(value):
    return ROOT if value is None else (value[0], value[1])


MAX_LAMPORT = 2**53 - 1  # the largest whole number JavaScript (the dashboard) handles exactly
MAX_NAME = 64  # replica names like "A#1792578628064" are far shorter


def valid_replica_name(value):
    return isinstance(value, str) and 0 < len(value) <= MAX_NAME


def is_id(value):
    return (
        isinstance(value, list) and len(value) == 2
        and isinstance(value[0], int) and not isinstance(value[0], bool)
        and 1 <= value[0] <= MAX_LAMPORT
        and valid_replica_name(value[1])
    )


def validate_op(op):
    """Reject anything that isn't a well-formed op, before it touches the list."""
    if not isinstance(op, dict):
        raise ValueError("op must be an object")
    allowed = {"insert": {"kind", "id", "after", "char"}, "delete": {"kind", "target"}}
    if op.get("kind") in allowed and not set(op) <= allowed[op["kind"]]:
        raise ValueError(f"unexpected fields in {op['kind']} op")
    if op.get("kind") == "insert":
        if not is_id(op.get("id")):
            raise ValueError("insert needs an id [lamport >= 1, replica]")
        if "after" not in op:
            raise ValueError("insert needs 'after' (null for the start)")
        if op["after"] is not None and not is_id(op["after"]):
            raise ValueError("insert's 'after' must be an id or null")
        if not isinstance(op.get("char"), str) or len(op["char"]) != 1:
            raise ValueError("insert's 'char' must be a single character")
        if 0xD800 <= ord(op["char"]) <= 0xDFFF:
            # Half of a UTF-16 pair: not a character, and can't be encoded as
            # UTF-8. The unit of text here is one Unicode code point, so "é"
            # typed as e + accent is two inserts.
            raise ValueError("insert's 'char' can't be a lone surrogate")
        if op.get("after") is not None and op["after"][0] >= op["id"][0]:
            # Rule 2: an insert's lamport is bigger than the one it follows,
            # because its author had seen that character. The ordering
            # argument in the module docstring depends on this, so reject ops
            # that break it.
            raise ValueError("an insert's lamport must be bigger than the one it goes after")
    elif op.get("kind") == "delete":
        if not is_id(op.get("target")):
            raise ValueError("delete needs a target id")
    else:
        raise ValueError(f"unknown op kind {op.get('kind')!r}")
