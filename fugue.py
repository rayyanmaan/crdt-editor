"""Fugue and FugueMax: shared text that doesn't interleave concurrent typing.
Weidner & Kleppmann, "The Art of the Fugue" (2025), Algorithm 1 and Definition 6.

The same job as rga.py, and the same op-based approach (permanent IDs,
tombstones, causal.py in between), but a different way of deciding where a
character goes, so that two people typing at the same spot end up with
their text in two separate blocks instead of mixed together (see
tests/test_interleaving.py for how RGA mixes them).

The ideas, in short:
- The document is a tree. Every character is a *left* or *right* child of
  its parent. The text is the tree read in order: a node's left subtrees,
  then the node, then its right subtrees. Deleted characters stay as
  tombstones, as in RGA.
- To type at a position: a = the visible character before the cursor (or
  the start), b = the node right after a in the full list, tombstones
  included (or the end). If a has no right children yet, the new character
  becomes a's right child. Otherwise it becomes b's left child. (Then b is
  the first node of a's right subtree, so it has no left children yet, and
  the new one lands right before it.)
- The new character's *right origin* is b: what was just after it when it
  was typed. It's sent in the op, never worked out by whoever receives it.
- Siblings (inserts at the same place at the same time) are sorted:
  left children by ID, smallest first; right children by ID too in Fugue,
  but in FugueMax by where their right origin is in the document, latest
  first, then by ID. That second rule is what keeps text typed *backwards*
  from interleaving as well (the paper's "maximal non-interleaving").

Why every replica ends up with the same text, even though causal.py only
guarantees "what an op refers to is here" and not full causal order: the
tree's shape is written in the ops. The only other input is how right
siblings sort, which compares the positions of their right origins. Those
always have smaller Lamport numbers than the siblings (the author had seen
them), and the order of two nodes depends only on their paths to the root,
so by induction on Lamport number "is X before Y" gives the same answer on
every replica that has both, and never changes. NOTES.md has the argument
in full.

Ops:
    {"kind": "insert", "id": [5, "B#1"], "parent": [3, "A#1"], "side": "R",
     "right_origin": [4, "A#1"], "char": "x"}
    "parent": null is the start of the document; "right_origin": null is the end.
    {"kind": "delete", "target": [5, "B#1"]}
"""

from itertools import islice

from blocks import BLOCK_SIZE, BlockList
from rga import MAX_LAMPORT, MissingDependency, decode_id, encode_id, is_id

ROOT = (0, "")  # the start of the document: the root of the tree
END = None  # "nothing after it": a right origin at the end of the document


class Node:
    __slots__ = ("id", "parent", "side", "right_origin", "char", "deleted", "left", "right", "block")

    def __init__(self, id, parent, side, right_origin, char):
        self.id = id
        self.parent = parent
        self.side = side
        self.right_origin = right_origin
        self.char = char
        self.deleted = False
        self.left = []  # left children, in order
        self.right = []  # right children, in order
        self.block = None  # which block of the document it's in (blocks.py)


class Fugue:
    def __init__(self, replica, maximal=True, block_size=BLOCK_SIZE):
        self.replica = replica  # "<replica>#<incarnation>", unique per run
        self.maximal = maximal  # True: FugueMax. False: plain Fugue.
        self.clock = 0  # Lamport clock, as in RGA
        root = Node(ROOT, None, None, END, "")
        root.deleted = True  # never shown, so never counted as visible
        # The whole tree in order, tombstones included, stored in blocks so
        # that a position can be found without walking everything (blocks.py).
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

    # ---- local edits -----------------------------------------------------

    def insert_local(self, index, char):
        """Insert `char` so it ends up at visible position `index`. Returns the op."""
        if not 0 <= index <= self.length:
            raise IndexError(f"insert position {index} out of range")
        a = self.nodes.visible_at(index - 1) if index > 0 else self.by_id[ROOT]
        b = self.nodes.next_after(a)
        if not a.right:
            parent, side = a, "R"
        else:
            parent, side = b, "L"
        op = {
            "kind": "insert", "id": [self.clock + 1, self.replica],
            "parent": encode_id(parent.id), "side": side,
            "right_origin": None if b is None else encode_id(b.id), "char": char,
        }
        validate_op(op)  # before touching the clock, so a rejected insert changes nothing
        self.clock += 1
        self.apply(op)
        return op

    def delete_local(self, index):
        if not 0 <= index < self.length:
            raise IndexError(f"delete position {index} out of range")
        op = {"kind": "delete", "target": encode_id(self.nodes.visible_at(index).id)}
        self.apply(op)
        return op

    # ---- applying any op ---------------------------------------------------

    def can_apply(self, op):
        """True if what the op refers to is here (parent and right origin
        for an insert, the target for a delete), or it's an insert we
        already have."""
        validate_op(op)
        if op["kind"] == "delete":
            return decode_id(op["target"]) in self.by_id
        if decode_id(op["id"]) in self.by_id:
            return True
        return all(ref in self.by_id for ref in references(op))

    def apply(self, op):
        """Apply an op. Applying the same op twice changes nothing."""
        validate_op(op)
        if op["kind"] == "delete":
            target = decode_id(op["target"])
            if target not in self.by_id:
                raise MissingDependency(f"delete of {target}, which isn't here yet")
            node = self.by_id[target]
            if not node.deleted:  # deleting it again (a duplicate) changes nothing
                node.deleted = True
                self.nodes.deleted(node)
                self.length -= 1
            return

        id = decode_id(op["id"])
        parent = decode_id(op["parent"])
        right_origin = END if op["right_origin"] is None else decode_id(op["right_origin"])
        if id in self.by_id:
            existing = self.by_id[id]
            if (existing.parent, existing.side, existing.right_origin, existing.char) != (
                parent, op["side"], right_origin, op["char"]
            ):
                raise ValueError(f"conflicting duplicate of insert {id}")
            return  # seen it already
        for ref in references(op):
            if ref not in self.by_id:
                raise MissingDependency(f"insert {id} refers to {ref}, which isn't here yet")
        if op["side"] == "R" and right_origin is not END:
            # A right child is typed when its parent has no right children,
            # so what was just after it then comes after the parent. Any
            # other right origin can't come from real typing.
            if self.nodes.where(self.by_id[right_origin]) < self.nodes.where(self.by_id[parent]):
                raise ValueError(f"insert {id}: its right origin is before its parent")

        self.clock = max(self.clock, id[0])
        node = Node(id, parent, op["side"], right_origin, op["char"])
        p = self.by_id[parent]
        siblings = p.left if node.side == "L" else p.right
        # The siblings are already in order, so find where the new one goes
        # with a binary search instead of sorting them all again. (Usually
        # there are none: then it's simply the first.)
        key = self._sort_key(node.side)
        mine = key(node)
        k, hi = 0, len(siblings)
        while k < hi:
            mid = (k + hi) // 2
            if key(siblings[mid]) < mine:
                k = mid + 1
            else:
                hi = mid
        siblings.insert(k, node)
        # The new node is a leaf, so it goes into the list as one item:
        if node.side == "L":
            # just before the next left sibling's subtree, or just before p
            nxt = leftmost(siblings[k + 1]) if k + 1 < len(siblings) else p
            self.nodes.insert_before(nxt, node)
        else:
            # just after the previous right sibling's subtree, or just after p
            prev = rightmost(siblings[k - 1]) if k > 0 else p
            self.nodes.insert_after(prev, node)
        self.by_id[id] = node
        self.length += 1

    def _sort_key(self, side):
        if side == "L" or not self.maximal:
            return lambda n: n.id
        # FugueMax right siblings: latest right origin first, then by ID.
        # A right origin's position can change as text is added elsewhere,
        # but never relative to another node, so comparing positions now
        # gives the same order as comparing them at any other time. That's
        # also why siblings sorted once stay sorted.
        def key(n):
            if n.right_origin is END:
                return ((0,), n.id)  # the end is after everything, so first
            block, i = self.nodes.where(self.by_id[n.right_origin])
            return ((1, -block, -i), n.id)  # later in the document: earlier here

        return key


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

    # ---- for tests and the dashboard ---------------------------------------

    def state(self):
        """Every node in order, tombstones included (same shape as RGA's)."""
        return [(list(n.id), n.char, n.deleted) for n in self.all_nodes()]

    def structural_state(self):
        """Everything that has to match between replicas: order, tree
        shape, right origins, characters and tombstones."""
        return [
            (list(n.id), encode_id(n.parent), n.side,
             None if n.right_origin is END else encode_id(n.right_origin), n.char, n.deleted)
            for n in self.all_nodes()
        ]


def leftmost(node):
    """The first node of a subtree in the traversal."""
    while node.left:
        node = node.left[0]
    return node


def rightmost(node):
    """The last node of a subtree in the traversal."""
    while node.right:
        node = node.right[-1]
    return node


def references(op):
    """The nodes an insert needs before it can go in."""
    refs = [decode_id(op["parent"])]
    if op["right_origin"] is not None:
        refs.append(decode_id(op["right_origin"]))
    return refs


def validate_op(op):
    """Reject anything that isn't a well-formed Fugue op."""
    if not isinstance(op, dict):
        raise ValueError("op must be an object")
    allowed = {
        "insert": {"kind", "id", "parent", "side", "right_origin", "char"},
        "delete": {"kind", "target"},
    }
    kind = op.get("kind")
    if not isinstance(kind, str) or kind not in allowed:
        raise ValueError(f"unknown op kind {kind!r}")
    if set(op) != allowed[kind]:
        raise ValueError(f"a {kind} op needs exactly {sorted(allowed[kind])}")
    if kind == "delete":
        if not is_id(op["target"]):
            raise ValueError("delete needs a target id")
        return
    if not is_id(op["id"]):
        raise ValueError("insert needs an id [lamport >= 1, replica]")
    for field in ("parent", "right_origin"):
        if op[field] is not None and not is_id(op[field]):
            raise ValueError(f"insert's {field!r} must be an id or null")
        # The author had seen what it refers to, so its own number is bigger.
        if op[field] is not None and op[field][0] >= op["id"][0]:
            raise ValueError(f"an insert's lamport must be bigger than its {field}'s")
    if op["side"] not in ("L", "R"):
        raise ValueError("insert's 'side' must be 'L' or 'R'")
    if op["side"] == "L":
        # Nothing goes before the start, and a left child is typed just
        # before its parent, so its right origin is the parent.
        if op["parent"] is None:
            raise ValueError("nothing can be a left child of the start")
        if op["right_origin"] != op["parent"]:
            raise ValueError("a left child's right origin must be its parent")
    elif op["right_origin"] is not None and op["right_origin"] == op["parent"]:
        raise ValueError("a right child's right origin can't be its parent")
    if not isinstance(op["char"], str) or len(op["char"]) != 1:
        raise ValueError("insert's 'char' must be a single character")
    if 0xD800 <= ord(op["char"]) <= 0xDFFF:
        raise ValueError("insert's 'char' can't be a lone surrogate")
