"""
Unit tests for gateway/merkle.py. Run from the repository folder:

    python test/test_merkle.py

They check the properties the report relies on: a proof leads from every leaf to the root,
any change breaks the proof, and leaves and inner nodes cannot be confused.
"""
import os
import sys
import hashlib
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "gateway"))
import merkle


def leaves_for(count):
    return [merkle.hash_leaf(f"message {i}".encode()) for i in range(count)]


class MerkleTests(unittest.TestCase):

    def test_every_leaf_has_a_valid_proof(self):
        for count in [1, 2, 3, 4, 5, 7, 8, 58, 66, 230]:
            leaves = leaves_for(count)
            levels = merkle.build_tree(leaves)
            root = merkle.get_root(levels)
            for i in range(count):
                proof = merkle.get_proof(levels, i)
                self.assertTrue(merkle.verify_proof(leaves[i], proof, root), f"count {count}, leaf {i}")

    def test_single_message_root_is_its_leaf_and_proof_is_empty(self):
        leaves = leaves_for(1)
        levels = merkle.build_tree(leaves)
        self.assertEqual(merkle.get_root(levels), leaves[0])
        self.assertEqual(merkle.get_proof(levels, 0), [])

    def test_changed_message_breaks_the_proof(self):
        leaves = leaves_for(10)
        levels = merkle.build_tree(leaves)
        root = merkle.get_root(levels)
        proof = merkle.get_proof(levels, 3)
        fake_leaf = merkle.hash_leaf(b"changed message")
        self.assertFalse(merkle.verify_proof(fake_leaf, proof, root))

    def test_changed_proof_breaks_the_check(self):
        leaves = leaves_for(10)
        levels = merkle.build_tree(leaves)
        root = merkle.get_root(levels)
        proof = merkle.get_proof(levels, 3)
        proof[0][1] = "00" * 32
        self.assertFalse(merkle.verify_proof(leaves[3], proof, root))

    def test_any_change_of_a_message_changes_the_root(self):
        roots = set()
        for changed in range(8):
            leaves = leaves_for(8)
            leaves[changed] = merkle.hash_leaf(b"other")
            roots.add(merkle.get_root(merkle.build_tree(leaves)))
        roots.add(merkle.get_root(merkle.build_tree(leaves_for(8))))
        self.assertEqual(len(roots), 9)

    def test_leaf_and_inner_node_use_different_prefixes(self):
        left = hashlib.sha256(b"a").digest()
        right = hashlib.sha256(b"b").digest()
        as_inner = merkle.hash_pair(left, right)
        as_leaf = merkle.hash_leaf(left + right)       # same bytes, presented as a message
        self.assertNotEqual(as_inner, as_leaf)

    def test_proof_size_is_at_most_log2_of_the_batch(self):
        for count, expected_max in [(58, 6), (66, 7), (230, 8)]:
            levels = merkle.build_tree(leaves_for(count))
            biggest = max(len(merkle.get_proof(levels, i)) for i in range(count))
            self.assertEqual(biggest, expected_max)

    def test_record_bytes_do_not_depend_on_key_order(self):
        a = {"device_id": "x", "seq": 1, "payload": "p", "ts_device": 1.5, "sig": "ab"}
        b = {"sig": "ab", "ts_device": 1.5, "payload": "p", "seq": 1, "device_id": "x"}
        self.assertEqual(merkle.record_bytes(a), merkle.record_bytes(b))


if __name__ == "__main__":
    unittest.main()
