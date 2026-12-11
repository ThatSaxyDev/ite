"""Managed Git worktrees and scoped file operations for delegated changes."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from ite.config.config import Config
from ite.tools.base import Tool, ToolInvocation, ToolResult

WriteOperation = Literal["create", "update", "delete"]
MAX_FILE_BYTES = 512 * 1024
MAX_PATCH_BYTES = 4 * 1024 * 1024


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    # Inherited Git overrides can redirect operations away from the given checkout.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_LITERAL_PATHSPECS="1")
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", f"core.hooksPath={os.devnull}",
         "-c", "core.fsmonitor=false", *args],
        input=data, capture_output=True, timeout=45, env=env, check=False,
    )
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or "Git operation failed.")
    return result.stdout


def repository(cwd: Path, requested: str | None) -> Path:
    cwd = cwd.resolve()
    root = (cwd / (requested or ".")).resolve()
    if not root.is_relative_to(cwd) or not root.is_dir():
        raise ValueError("Choose a repository inside the workspace.")
    if not (root / ".git").exists():
        raise ValueError("Choose an explicit Git repository root.")
    actual = Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel").strip())).resolve()
    if not actual.is_relative_to(cwd) or (requested is not None and actual != root):
        raise ValueError("Use the repository root relative to the workspace.")
    return actual


def relative_path(value: str) -> Path:
    path = Path(value)
    if (not value or path.is_absolute() or ".." in path.parts or
            any(part.casefold() in {".git", ".ite"} or part.rstrip(" .") != part
                or ":" in part or "\\" in part for part in path.parts) or
            any(ord(char) < 32 for char in value)):
        raise ValueError("Use a repository-relative path outside Git and iTE metadata.")
    return path


def checked_path(root: Path, relative: Path) -> Path:
    target = root
    for part in relative.parts:
        target /= part
        if target.is_symlink():
            raise ValueError(f"Symbolic links are outside delegated file access: {relative}")
    return target


def contains(scope: str, path: str) -> bool:
    # Conservative on case-insensitive workspaces.
    return Path(path).is_relative_to(Path(scope))


def overlaps(first: list[str], second: list[str]) -> bool:
    return any(contains(a.casefold(), b.casefold()) or contains(b.casefold(), a.casefold())
               for a in first for b in second)


@dataclass
class AssignmentWorkspace:
    repository: Path
    root: Path
    base: str
    scopes: list[str]
    operations: list[WriteOperation]
    baseline: str
    touched: set[str] = field(default_factory=set)
    verdict: str | None = None
    review_notes: str = ""
    review_patch: bytes | None = None
    patch_pages: set[int] = field(default_factory=set)
    review_revision: str | None = None
    read_scopes: list[str] = field(default_factory=lambda: ["."])
    managed: bool = True

    @classmethod
    def open(
        cls, repo: Path, storage: Path, scopes: list[str], operations: list[WriteOperation],
        *, base: str | None = None, baseline: str | None = None,
        patch: bytes | None = None, include_local: bool = False,
    ) -> AssignmentWorkspace:
        storage.mkdir(parents=True, exist_ok=True, mode=0o700)
        container = Path(tempfile.mkdtemp(prefix="assignment-", dir=storage))
        root = container / "checkout"
        commit = base or git(repo, "rev-parse", "HEAD").decode().strip()
        workspace = cls(repo, root, commit, scopes, operations, commit)
        try:
            git(repo, "worktree", "add", "--detach", "--quiet", str(root), commit)
            if include_local:
                # Use the effective working copy for tracked files and explicitly
                # scoped untracked files. The original index is never staged.
                paths = git(repo, "ls-files", "-z", "--cached", "--others",
                            "--exclude-standard", "--", *scopes)
                changed = set(filter(None, map(os.fsdecode, paths.split(b"\0"))))
                changed = {name for name in changed if not any(
                    part.casefold() in {".git", ".ite"} for part in Path(name).parts
                )}
                for name in sorted(changed):
                    relative = relative_path(name)
                    origin = checked_path(repo, relative)
                    destination = checked_path(root, relative)
                    if origin.is_file():
                        if origin.stat().st_size > MAX_FILE_BYTES:
                            raise ValueError(f"Baseline file exceeds the size limit: {name}")
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        destination.write_bytes(origin.read_bytes())
                        destination.chmod(origin.stat().st_mode & 0o777)
                    elif not origin.exists():
                        destination.unlink(missing_ok=True)
                    else:
                        raise ValueError(f"Unsupported baseline entry: {name}")
                if changed:
                    git(root, "add", "-A", "-f", "--", *sorted(changed))
                    workspace.baseline = git(root, "write-tree").decode().strip()
            if baseline and baseline != commit:
                git(root, "read-tree", "--reset", "-u", baseline)
                workspace.baseline = baseline
            if patch:
                git(root, "apply", "--binary", "-", data=patch)
                workspace.review_patch = patch
            return workspace
        except (OSError, ValueError, subprocess.SubprocessError):
            if root.exists():
                workspace.close()
            else:
                container.rmdir()
            raise

    def close(self) -> None:
        if not self.managed:
            return
        git(self.repository, "worktree", "remove", "--force", str(self.root))
        self.root.parent.rmdir()

    def proposal(self) -> tuple[bytes, list[str]]:
        if not self.touched:
            return b"", []
        existing = [name for name in sorted(self.touched) if (self.root / name).is_file()]
        removed = sorted(self.touched - set(existing))
        if existing:
            git(self.root, "add", "-f", "--", *existing)
        for name in removed:
            git(self.root, "update-index", "--force-remove", "--", name)
        paths = git(self.root, "diff", "--cached", "--name-only", "--no-renames",
                    "-z", self.baseline, "--")
        patch = git(self.root, "diff", "--cached", "--binary", "--no-ext-diff",
                    "--no-textconv", "--no-color", "--no-renames", self.baseline, "--")
        if len(patch) > MAX_PATCH_BYTES:
            raise ValueError("Delegated patch exceeds 4 MiB. Split the assignment.")
        return patch, [os.fsdecode(name) for name in paths.split(b"\0") if name]


PATCH_PAGE_BYTES = 16_000


def resolve_review_commit(repo: Path, reference: str) -> str:
    if reference != "HEAD" and not re.fullmatch(r"[0-9a-fA-F]{7,64}", reference):
        raise ValueError("Provide HEAD or a commit ID for review.")
    return git(repo, "rev-parse", "--verify", f"{reference}^{{commit}}").decode().strip()


def commit_diff(repo: Path, commit: str) -> bytes:
    parent_info = git(repo, "rev-list", "--parents", "-n", "1", commit).decode().split()
    options = ("--binary", "--no-ext-diff", "--no-textconv", "--no-color")
    if len(parent_info) > 1:
        patch = git(repo, "diff", *options, parent_info[1], commit, "--")
    else:
        patch = git(repo, "show", "--format=", "--root", *options, commit, "--")
    if len(patch) > MAX_PATCH_BYTES:
        raise ValueError("The exact commit diff exceeds the review size limit.")
    return patch


def checkout_identity(repo: Path) -> str:
    try:
        return git(repo, "symbolic-ref", "HEAD").decode().strip()
    except ValueError:
        return git(repo, "rev-parse", "HEAD").decode().strip()


def revision(patch: bytes) -> str:
    return hashlib.sha256(patch).hexdigest()


class FileRequest(BaseModel):
    action: Literal["list", "read", "create", "update", "delete", "rename", "patch", "review"]
    path: str = "."
    destination: str | None = None
    content: str | None = None
    verdict: Literal["approved", "changes_requested", "insufficient_evidence"] | None = None
    offset: int = Field(0, ge=0)
    offsets: list[int] = Field(default_factory=list, max_length=4)


class AssignmentFiles(Tool):
    name = "assignment_files"
    description = ("List or read assigned files. For implementation, create/update entire "
                   "UTF-8 files, delete files, or rename them. Reviewers submit a review "
                   "using action=review, verdict, and content with evidence. Use action=patch with an offset or up to four offsets to inspect the exact diff.")
    schema = FileRequest

    def __init__(
        self, config: Config, workspace: AssignmentWorkspace, *, reviewer: bool,
        can_write: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(config)
        self.workspace = workspace
        self.reviewer = reviewer
        self.can_write = can_write

    def is_mutating(self, params: dict) -> bool:
        return params.get("action") in {"create", "update", "delete", "rename"}

    def _write_path(self, name: str, operation: WriteOperation) -> Path:
        if self.can_write and not self.can_write():
            raise ValueError("The owning session currently blocks delegated writes.")
        rel = relative_path(name)
        if operation not in self.workspace.operations or not any(
            contains(scope, rel.as_posix()) for scope in self.workspace.scopes
        ):
            raise ValueError(f"{operation.title()} is outside the assignment grant: {name}")
        return checked_path(self.workspace.root, rel)

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        request = FileRequest(**invocation.params)
        try:
            return self._execute(request)
        except (OSError, ValueError) as error:
            return ToolResult.error_result(str(error))

    @staticmethod
    def _patch_page(patch: bytes, offset: int) -> str:
        total = len(patch)
        end = min(offset + PATCH_PAGE_BYTES, total)
        # Assign split UTF-8 characters to the page where they start.
        start_byte, end_byte = offset, end
        while start_byte < total and patch[start_byte] & 0xC0 == 0x80:
            start_byte += 1
        while end_byte < total and patch[end_byte] & 0xC0 == 0x80:
            end_byte += 1
        excerpt = patch[start_byte:end_byte].decode(errors="replace")
        next_page = f"Next offset: {end}" if end < total else "End of diff"
        return f"Patch bytes {offset}–{end} of {total}. {next_page}.\n{excerpt}"

    def _execute(self, request: FileRequest) -> ToolResult:
        work = self.workspace
        action = request.action
        if action == "patch":
            if not self.reviewer or work.review_patch is None:
                raise ValueError("This assignment has no review patch.")
            total = len(work.review_patch)
            offsets = sorted(set(request.offsets or [request.offset]))
            if any(offset < 0 or offset % PATCH_PAGE_BYTES or (offset != 0 and offset >= total)
                   for offset in offsets):
                raise ValueError("Use offsets listed by the exact diff.")
            pages = [self._patch_page(work.review_patch, offset) for offset in offsets]
            work.patch_pages.update(offsets)
            missing = [offset for offset in range(0, max(1, total), PATCH_PAGE_BYTES)
                       if offset not in work.patch_pages]
            progress = (
                "Still needed, next offsets: " + ", ".join(map(str, missing[:4]))
                if missing else "Full diff delivered."
            )
            return ToolResult.success_result(progress + "\n\n" + "\n\n".join(pages))
        if action == "review":
            if not self.reviewer or not request.verdict or not (request.content or "").strip():
                raise ValueError("Only the assigned reviewer can record a verdict with evidence.")
            work.verdict = request.verdict
            work.review_notes = (request.content or "")[:8192]
            return ToolResult.success_result("Review recorded.")
        relative = relative_path(request.path)
        path = checked_path(work.root, relative)
        if action in {"read", "list"}:
            allowed = any(contains(scope, relative.as_posix()) or
                          (action == "list" and contains(relative.as_posix(), scope))
                          for scope in work.read_scopes)
            if not allowed:
                raise ValueError("Path is outside the assignment read scope.")
        if action == "list":
            names = sorted(item.name for item in path.iterdir()
                           if item.name.casefold() not in {".git", ".ite"} and not item.is_symlink()
                           and any(contains(scope, (relative / item.name).as_posix())
                                   or contains((relative / item.name).as_posix(), scope)
                                   for scope in work.read_scopes))
            return ToolResult.success_result("\n".join(names[:500]))
        if action == "read":
            if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
                raise ValueError("Select a regular file no larger than 512 KiB.")
            return ToolResult.success_result(path.read_text(encoding="utf-8"))
        if action == "rename":
            source = self._write_path(request.path, "delete")
            target = self._write_path(request.destination or "", "create")
            if not source.is_file() or target.exists():
                raise ValueError("Rename requires an existing file and a new destination.")
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
            work.touched.update((relative.as_posix(), target.relative_to(work.root).as_posix()))
        else:
            path = self._write_path(request.path, action)
            if action == "create" and path.exists():
                raise ValueError("Create requires a new path.")
            if action != "create" and not path.is_file():
                raise ValueError(f"{action.title()} requires an existing regular file.")
            if action == "delete":
                path.unlink()
            else:
                if request.content is None or len(request.content.encode()) > MAX_FILE_BYTES:
                    raise ValueError("Provide UTF-8 content no larger than 512 KiB.")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(request.content.encode())
            work.touched.add(relative.as_posix())
        return ToolResult.success_result(f"{action.title()} completed in the assignment worktree.")


def apply_patch_transaction(
    repo: Path, storage: Path, digest: str, patch: bytes, paths: list[str],
    *, baseline: str,
) -> None:
    """Apply an already reviewed patch without staging, with a recovery journal."""
    import base64
    import json

    from ite.utils.atomic_file import atomic_write

    def state(path: Path) -> dict | None:
        if not path.exists():
            return None
        if not path.is_file():
            raise ValueError(f"Conflict at {path.relative_to(repo)}: expected a regular file.")
        return {"bytes": base64.b64encode(path.read_bytes()).decode(),
                "mode": path.stat().st_mode & 0o777}

    def put(path: Path, entry: dict | None) -> None:
        if entry is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".ite-proposal-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(base64.b64decode(entry["bytes"]))
            os.chmod(temp, entry["mode"])
            os.replace(temp, path)
        finally:
            Path(temp).unlink(missing_ok=True)

    targets = {name: checked_path(repo, relative_path(name)) for name in paths}
    journal = apply_journal(repo, storage, digest)
    if journal.exists():
        transaction = json.loads(journal.read_text())
        if transaction["phase"] == "applied":
            return
        for name, target in targets.items():
            previous = transaction["before"][name]
            current = state(target)
            if current == previous:
                continue
            if current != transaction["after"][name]:
                raise ValueError(f"An interrupted apply overlaps a newer change at {name}.")
            put(target, previous)
        journal.unlink()

    verify_base(repo, baseline, paths)
    before = {name: state(target) for name, target in targets.items()}
    # Preflight the effective patch against a copy of the destination files.
    with tempfile.TemporaryDirectory(prefix="ite-apply-") as tmpdir:
        scratch = Path(tmpdir)
        for name, entry in before.items():
            put(scratch / name, entry)
        git(scratch, "apply", "--binary", "--check", "-", data=patch)
        git(scratch, "apply", "--binary", "-", data=patch)
        after = {name: state(scratch / name) for name in paths}
    if any(state(target) != before[name] for name, target in targets.items()):
        raise ValueError("The checkout changed during preflight. Preview the proposal again.")
    transaction = {"phase": "writing", "before": before, "after": after}
    atomic_write(journal, json.dumps(transaction))
    try:
        for name, target in targets.items():
            if state(target) != before[name] or checked_path(repo, relative_path(name)) != target:
                raise ValueError(f"The checkout changed during apply at {name}.")
            put(target, after[name])
    except (OSError, ValueError):
        for name, target in targets.items():
            if state(target) == after[name] and state(target) != before[name]:
                put(target, before[name])
        raise
    transaction["phase"] = "applied"
    atomic_write(journal, json.dumps(transaction))


def verify_base(repo: Path, baseline: str, paths: list[str]) -> None:
    """Require paths to match the exact reviewed base before writing."""
    entries = git(repo, "ls-tree", "-z", baseline, "--", *paths)
    expected = {}
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        fields, raw_name = entry.split(b"\t", 1)
        mode, kind, object_id = fields.split()
        if kind != b"blob" or mode not in {b"100644", b"100755"}:
            raise ValueError(f"Unsupported baseline entry: {os.fsdecode(raw_name)}")
        expected[os.fsdecode(raw_name)] = (mode, object_id)
    for name in paths:
        target = checked_path(repo, relative_path(name))
        if name not in expected:
            if target.exists():
                raise ValueError(f"Create collision at {name}. Refresh the proposal before applying.")
            continue
        mode, object_id = expected[name]
        if (not target.is_file() or bool(target.stat().st_mode & 0o100) != (mode == b"100755")
                or git(repo, "hash-object", "--no-filters", "--", name).strip() != object_id):
            raise ValueError(f"Target differs from the reviewed base at {name}. Refresh the proposal.")


def refresh_workspace(
    *,
    repo: Path,
    storage: Path,
    base: str,
    baseline: str,
    patch: bytes,
    paths: list[str],
) -> AssignmentWorkspace:
    """Build a new effective proposal with a three-way merge against local files."""
    previous = AssignmentWorkspace.open(repo, storage, [], [], base=base, baseline=baseline, patch=patch)
    try:
        prepared = AssignmentWorkspace.open(repo, storage, paths, [], include_local=True)
        try:
            for name in paths:
                relative = relative_path(name)
                destination = checked_path(prepared.root, relative)
                proposed = checked_path(previous.root, relative)
                base_entries = git(repo, "ls-tree", "-z", baseline, "--", name)
                _, separator, _ = base_entries.partition(b"\t")
                original = git(repo, "show", f"{baseline}:{name}") if separator else None
                original_mode = b"100755" if base_entries.startswith(b"100755 ") else b"100644"
                current = destination.read_bytes() if destination.is_file() else None
                desired = proposed.read_bytes() if proposed.is_file() else None
                proposed_mode = proposed.stat().st_mode & 0o777 if desired is not None else 0
                current_mode = destination.stat().st_mode & 0o777 if current is not None else 0
                same_mode = current is None or bool(current_mode & 0o100) == (original_mode == b"100755")
                if current == original and same_mode:
                    merged = desired
                    mode = proposed_mode
                elif original is None or current is None or desired is None:
                    raise ValueError(f"Create or delete conflict at {name}.")
                elif not same_mode or bool(proposed_mode & 0o100) != (original_mode == b"100755"):
                    raise ValueError(f"Mode conflict at {name}.")
                elif any(b"\0" in content for content in (original, current, desired)):
                    raise ValueError(f"Binary conflict at {name}.")
                else:
                    with tempfile.TemporaryDirectory(prefix="ite-merge-") as scratch:
                        original_path = Path(scratch) / "base"
                        original_path.write_bytes(original)
                        try:
                            merged = git(repo, "merge-file", "-p", str(destination),
                                         str(original_path), str(proposed))
                        except ValueError as error:
                            raise ValueError(f"Text conflict at {name}.") from error
                    mode = current_mode
                if merged is None:
                    destination.unlink(missing_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(merged)
                    destination.chmod(mode)
                prepared.touched.add(name)
            return prepared
        except (OSError, ValueError, subprocess.SubprocessError):
            prepared.close()
            raise
    finally:
        previous.close()


def apply_journal(repo: Path, storage: Path, digest: str) -> Path:
    target_id = hashlib.sha256(str(repo).encode()).hexdigest()
    return storage / f"{target_id}-{digest}.apply.json"


def applied_file_diffs(repo: Path, storage: Path, digest: str):
    """Expose applied text changes through the normal change-review history."""
    import base64
    import json

    from ite.tools.base import FileDiff

    journal = json.loads(apply_journal(repo, storage, digest).read_text())
    diffs = []
    for name, before in journal["before"].items():
        after = journal["after"][name]
        try:
            old = base64.b64decode(before["bytes"]).decode() if before else ""
            new = base64.b64decode(after["bytes"]).decode() if after else ""
        except UnicodeDecodeError:
            continue
        diffs.append(FileDiff(
            path=repo / name, old_content=old, new_content=new,
            is_new_file=before is None, is_deletion=after is None,
        ))
    return diffs


def scoped_instructions(
    workspace: AssignmentWorkspace, *, existing: str, max_bytes: int,
) -> str:
    """Load repository instructions relevant to the worker's granted paths."""
    folders = {Path(".")}
    for scope in (*workspace.scopes, *workspace.read_scopes):
        relative = relative_path(scope)
        target = checked_path(workspace.root, relative)
        if target.is_dir():
            folders.add(relative)
        folders.update(relative.parents)
    blocks = [existing] if existing else []
    remaining = max_bytes - len(existing.encode())
    for folder in sorted(folders, key=lambda path: (len(path.parts), path.as_posix())):
        for filename in ("AGENTS.override.md", "AGENTS.md"):
            relative = folder / filename
            candidate = checked_path(workspace.root, relative)
            if not candidate.is_file():
                continue
            if candidate.stat().st_size > max_bytes:
                raise ValueError(f"Repository instructions exceed the context budget: {relative}")
            instructions = candidate.read_text(encoding="utf-8").strip()
            if instructions and instructions not in existing:
                block = f"Repository instructions for {folder} ({relative}):\n{instructions}"
                remaining -= len(block.encode()) + 2
                if remaining < 0:
                    raise ValueError(f"Required assignment instructions do not fit: {relative}")
                blocks.append(block)
            break
    return "\n\n".join(blocks)
