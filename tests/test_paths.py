import unittest

from tiles.paths import (EMPTY_TREE, Change, FilePage, MockChanges, Unavailable,
                         classify, matches, valid_pattern)


class Files(MockChanges):
    def __init__(self, pages=(), trees=None):
        super().__init__()
        self.pages = pages
        self.trees = trees or {}
        self.calls = []

    def files(self, sha, page):
        if page > len(self.pages):
            raise Unavailable
        return self.pages[page-1]

    def tree(self, oid, recursive):
        self.calls.append((oid, recursive))
        if (oid, recursive) not in self.trees:
            raise Unavailable
        return self.trees[oid, recursive]


def decide(source, parents=1, before="a", after="b", patterns=("Docs/Plans/**",)):
    return classify(dict(sha="1"*40, parent_count=parents, first_tree=before, tree_sha=after),
                    patterns, source)


class ClassificationTests(unittest.TestCase):
    def test_exact_tree_identity_including_root_and_merge(self):
        source = Files()
        self.assertEqual(decide(source, 0, None, EMPTY_TREE), ("empty", "empty_root"))
        self.assertEqual(decide(source, 0, None, "nonempty", ()), ("include", "changed"))
        self.assertEqual(decide(source, 1, "a", "a"), ("empty", "same_tree"))
        self.assertEqual(decide(source, 2, "a", "a"), ("include", "merge_same_tree"))
        self.assertEqual(decide(source, 1, None), ("pending", "missing_parent"))
        self.assertEqual(decide(source, patterns=()), ("include", "changed"))
        self.assertEqual((source.file_pages, source.tree_reads), (0, 0))

    def test_path_pattern_boundaries(self):
        for name, pattern, ok in [
            ("Docs/Plans/v1/a.md", "Docs/Plans/**", True),
            ("Docs/Plans/v1/a.md", "Docs/Plans/*.md", False),
            ("Docs/a.md", "Docs/**/?.md", True),
            ("docs/Plans/a.md", "Docs/Plans/**", False),
            ("Docs/Plans2/a.md", "Docs/Plans/**", False),
            ("Assets/.hidden/file", "**/file", True),
        ]:
            self.assertEqual(matches(name, pattern), ok)
        for bad in ["", "../a", "/a", "a//b", "ab**", "C:/x", "A/./B", "a/"]:
            self.assertFalse(valid_pattern(bad))

    def test_only_exclude_when_every_path_including_previous_is_excluded(self):
        doc = "Docs/Plans/a.md"
        code = "Assets/Main.cs"
        for changes, result in [
            ([Change(doc)], "excluded"),
            ([Change(doc), Change(code)], "include"),
            ([Change(doc, code)], "include"),
            ([Change(code, doc)], "include"),
            ([Change(doc, "Docs/Plans/b.md")], "excluded"),
            ([Change("Assets/Binary.png")], "include"),
        ]:
            self.assertEqual(decide(Files([FilePage(tuple(changes))]))[0], result)
        source = Files([FilePage((Change(doc),), more=True), FilePage((Change(code),), complete=False)])
        self.assertEqual(decide(source, parents=2), ("include", "outside"))
        self.assertEqual((source.file_pages, source.tree_reads), (2, 0))

    def test_truncated_or_missing_files_without_tree_proof_are_pending(self):
        for pages in [[], [FilePage(())], [FilePage((Change("Docs/Plans/a"),), complete=False)],
                      [FilePage((Change("Docs/Plans/b"),), more=True)]]:
            self.assertEqual(decide(Files(pages)), ("pending", "incomplete_files"))

    def test_file_limit_uses_changed_subtrees_and_mode_only_changes(self):
        pages = [FilePage((Change("Docs/Plans/notes"),)*100, more=i!=29) for i in range(30)]
        shared = {"unchanged": ("040000", "same")}
        trees = {
            ("a", True): ({}, True), ("b", True): ({}, True),
            ("a", False): (dict(shared, Docs=("040000", "left")), False),
            ("b", False): (dict(shared, Docs=("040000", "right")), False),
            ("left", True): ({"Plans/tool":("100644","same-blob")}, False),
            ("right", True): ({"Plans/tool":("100755","same-blob")}, False),
        }
        source = Files(pages, trees)
        self.assertEqual(decide(source), ("excluded", "tree_paths"))
        self.assertEqual((source.file_pages, source.tree_reads), (30, 6))
        self.assertNotIn(("same", True), source.calls)
        trees["right",True] = ({"Other/tool":("100644","same-blob")}, False)
        self.assertEqual(decide(Files(pages, trees)), ("include","tree_outside"))
        trees["a",False] = ({}, True)
        self.assertEqual(decide(Files(pages, trees))[0], "pending")
