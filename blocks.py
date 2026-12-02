"""The document's nodes in order, split into blocks, so finding a position
doesn't mean walking the whole document.

RGA and Fugue both keep every node (tombstones included) in one long list,
in document order. Before this, "the 5,000th visible character" meant
building a list of all visible characters, and "where is this node" meant
searching the whole list. On a 32k-character document that was most of the
time spent typing.

Here the same order is cut into blocks of at most 2 * size nodes:

    [ROOT h e l] [l o _ w] [o r l d]      <- blocks, in order
       visible: 3   visible: 4  visible: 4  <- each block knows how many of
                                               its nodes aren't tombstones

- The k-th visible character: skip whole blocks using their visible counts,
  then look inside one block. About n/size + size steps instead of n.
- Where a node is: every node remembers its block (node.block), so it's the
  block's place in the block list, then the node's place in the block.
- Inserting: into one block. A block that grows past 2 * size is cut in
  half, so blocks stay small.
- Deleting: nodes are never removed (tombstones stay), so a delete only
  lowers its block's visible count. Blocks never shrink, so they never need
  merging.

This changes how fast positions are found, not what the order is: the
order of nodes is exactly the one list's order, just stored in pieces.
tests/test_blocks.py checks that against the old one-list versions, with
tiny blocks so the cutting happens all the time.

What it doesn't fix:
- With a fixed block size, these lookups are still linear in the end, just
  with a much smaller constant: a lookup is about n / size steps over the
  blocks (most of them in C: `list.index`, slices, `sum`) plus up to
  2 * size inside one block.
- RGA still walks past every node with a bigger ID when inserting. Usually
  that's a few nodes, but an insert that arrives late and has a small ID
  can walk past everything typed after its spot since.
- Fugue still walks down to a subtree's leftmost or rightmost node, and
  inserts into a list of siblings. Both are usually short, but a long chain
  or many inserts at one spot make them long.

Nodes must have `deleted` and a `block` slot. The root is stored as
deleted, so it's never counted as a visible character.
"""

# Blocks hold between `size` and 2 * size nodes once they've been cut.
# Around the square root of the document size is the sweet spot; 256 suits
# documents from a few thousand to a few hundred thousand characters.
BLOCK_SIZE = 256


class Block:
    __slots__ = ("items", "visible")

    def __init__(self, items):
        self.items = items
        self.visible = sum(1 for n in items if not n.deleted)


class BlockList:
    def __init__(self, first, size=BLOCK_SIZE):
        if size < 1:
            raise ValueError("block size must be at least 1")
        self.size = size
        self.blocks = [Block([first])]
        first.block = self.blocks[0]
        self.count = 1  # nodes, tombstones and root included

    def __len__(self):
        return self.count

    def __iter__(self):
        for block in self.blocks:
            yield from block.items

    def visible_count(self):
        return sum(b.visible for b in self.blocks)

    # ---- finding ------------------------------------------------------------

    def where(self, node):
        """(which block, where in it): compares the same way as positions in
        one long list, so `where(x) < where(y)` means x comes before y."""
        block = node.block
        return self.blocks.index(block), block.items.index(node)

    def visible_at(self, k):
        """The k-th visible node (counting from 0)."""
        for block in self.blocks:
            if k < block.visible:
                for node in block.items:
                    if not node.deleted:
                        if k == 0:
                            return node
                        k -= 1
            k -= block.visible
        raise IndexError("visible position out of range")

    def following(self, node):
        """Every node after `node`, in order, tombstones included. (Copies
        the rest of the node's block and the list of later blocks, both in
        C, so asking just for the next node is cheap but not free.)"""
        b, i = self.where(node)
        items = self.blocks[b].items
        yield from items[i + 1:]
        for block in self.blocks[b + 1:]:
            yield from block.items

    def next_after(self, node):
        """The node right after `node`, or None at the end."""
        return next(self.following(node), None)

    # ---- changing -----------------------------------------------------------

    def insert_after(self, existing, node):
        self._insert(existing, 1, node)

    def insert_before(self, existing, node):
        self._insert(existing, 0, node)

    def _insert(self, existing, offset, node):
        block = existing.block
        block.items.insert(block.items.index(existing) + offset, node)
        node.block = block
        if not node.deleted:
            block.visible += 1
        self.count += 1
        if len(block.items) > 2 * self.size:
            self._cut(block)

    def _cut(self, block):
        """Cut a block that got too big into two halves."""
        half = len(block.items) // 2
        second = Block(block.items[half:])
        block.items = block.items[:half]
        block.visible -= second.visible
        for node in second.items:
            node.block = second
        self.blocks.insert(self.blocks.index(block) + 1, second)

    def deleted(self, node):
        """Call once, when `node` first becomes a tombstone."""
        node.block.visible -= 1
