"""Local change metadata only. No file contents or diffs are persisted."""
from dataclasses import dataclass
from fnmatch import fnmatchcase

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
FILE_LIMIT = 3000


def valid_pattern(pattern):
    parts = pattern.split("/")
    return (0 < len(pattern) <= 160 and len(parts) <= 32 and not any(ord(c) < 32 for c in pattern)
            and not any(c in pattern for c in "\\:[]")
            and all(p not in ("", ".", "..") and ("**" not in p or p == "**") for p in parts))


def matches(path, pattern):
    """Case sensitive, slash-delimited glob. ** matches zero or more components."""
    parts = path.split("/")
    positions = {0}
    for part in pattern.split("/"):
        if not positions:
            return False
        if part == "**":
            positions = set(range(min(positions), len(parts)+1))
        else:
            positions = {i+1 for i in positions if i < len(parts) and fnmatchcase(parts[i], part)}
    return len(parts) in positions


@dataclass(frozen=True)
class Change:
    path: str
    previous: str | None = None


@dataclass(frozen=True)
class FilePage:
    files: tuple[Change, ...]
    more: bool = False
    complete: bool = True


class Unavailable(Exception):
    """Synthetic upstream cannot substantiate the entire file list."""


class MockChanges:
    """The local equivalent of paged commit files and optional Git tree responses."""

    def __init__(self, repository=None):
        self.examples = repository.examples if repository else {}
        self.file_pages = self.tree_reads = 0
        self.trees = {}
        for sha, case in self.examples.items():
            if case != "docs":
                continue
            # The demo's docs-only change has a truncated list. Both sides share
            # the same Assets tree. Only the changed Docs branch needs inspection.
            parent = repository.objects[sha]["parents"][0]["sha"]
            for revision in (parent, sha):
                oid = repository.objects[revision]["commit"]["tree"]["sha"]
                subtree = "docs-"+oid
                self.trees[oid, True] = ({}, True)
                self.trees[oid, False] = ({"Docs": ("040000", subtree),
                                            "Assets": ("040000", "unchanged")}, False)
                self.trees[subtree, True] = ({"Plans/Iteration.md": ("100644", "blob-"+oid)}, False)

    def files(self, sha, page):
        case = self.examples.get(sha)
        if case is None:
            case = {0: "docs", 1: "mixed", 2: "rename"}.get(int(sha, 16) % 10)
        docs = Change("Docs/Plans/Iteration.md")
        code = Change("Assets/Scripts/Player.cs")
        changes = {"docs": (docs,), "mixed": (docs, code),
                   "rename": (Change(docs.path, code.path),),
                   "binary": (Change("Assets/Textures/Sky.png"),)}
        return FilePage(changes.get(case, (code,)), complete=self.examples.get(sha) != "docs")

    def tree(self, oid, recursive):
        """Return the synthetic entries and whether the requested tree was truncated."""
        try:
            return self.trees[oid, recursive]
        except KeyError:
            raise Unavailable from None


def _tree_changes(source, before, after):
    def read(oid, recursive):
        if not oid or oid == EMPTY_TREE:
            return {}, False
        source.tree_reads += 1
        return source.tree(oid, recursive)

    stack = [("", before, after)]
    while stack:
        prefix, left, right = stack.pop()
        if left == right:
            continue
        if prefix.count("/") > 128:
            raise Unavailable
        old, a = read(left, True)
        new, b = read(right, True)
        split = a or b
        if split:
            old, a = read(left, False)
            new, b = read(right, False)
            if a or b:
                raise Unavailable
        for name in old.keys() | new.keys():
            if old.get(name) == new.get(name):
                continue
            mode1, id1 = old.get(name, (None, None))
            mode2, id2 = new.get(name, (None, None))
            folder1, folder2 = mode1 == "040000", mode2 == "040000"
            if split and (folder1 or folder2):
                stack.append((prefix+name+"/", id1 if folder1 else None, id2 if folder2 else None))
            if (mode1 and not folder1) or (mode2 and not folder2):
                yield prefix+name


def classify(row, patterns, source):
    parents, before, after = row["parent_count"], row["first_tree"], row["tree_sha"]
    if parents and not before:
        return "pending", "missing_parent"
    if not parents and after == EMPTY_TREE:
        return "empty", "empty_root"
    if parents == 1 and before == after:
        return "empty", "same_tree"
    if parents >= 2 and before == after:
        return "include", "merge_same_tree"
    if not patterns:
        return "include", "changed"

    def excluded(path):
        return any(matches(path, pattern) for pattern in patterns)

    seen, page = 0, 1
    try:
        while seen < FILE_LIMIT:
            source.file_pages += 1
            result = source.files(row["sha"], page)
            if not result.files:
                break
            for change in result.files:
                if not excluded(change.path) or (change.previous and not excluded(change.previous)):
                    return "include", "outside"
            seen += len(result.files)
            if not result.complete or seen >= FILE_LIMIT:
                break
            if not result.more:
                return "excluded", "all_paths"
            page += 1
    except Unavailable:
        pass

    # The comparison base for a merge is always its first parent.
    try:
        found = False
        for path in _tree_changes(source, before, after):
            found = True
            if not excluded(path):
                return "include", "tree_outside"
        if found:
            return "excluded", "tree_paths"
    except Unavailable:
        pass
    return "pending", "incomplete_files"
