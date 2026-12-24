"""Create git branch + commit + GitHub PR for newly ingested data files."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote

from .registry import DATA_DIR, PROJECT_ROOT, get_source
from .scanner import ScanResult
from .security import detect_default_branch, is_under_data_dir, sanitize_pr_filename

DATA_PR_BRANCH_PREFIX = "chore/data-"
_OPEN_PR_LIST_LIMIT = 100


@dataclass
class PRResult:
    success: bool
    branch: str = ""
    pr_url: str = ""
    message: str = ""
    dry_run: bool = False
    committed_files: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "success": self.success,
            "branch": self.branch,
            "pr_url": self.pr_url,
            "message": self.message,
            "dry_run": self.dry_run,
            "committed_files": self.committed_files,
        }


def propose_branch_name(
    source_ids: Sequence[str],
    when: Optional[date] = None,
    run_id: Optional[str] = None,
) -> str:
    d = (when or date.today()).isoformat()
    if not source_ids:
        src = "all"
    elif len(source_ids) == 1:
        src = source_ids[0]
    else:
        src = "multi"
    # sanitize for git branch safety
    src = re.sub(r"[^a-zA-Z0-9._-]", "-", src)
    rid = run_id or os.environ.get("GITHUB_RUN_ID") or os.environ.get("CI_RUN_ID") or ""
    rid = re.sub(r"[^a-zA-Z0-9._-]", "", str(rid))[:12]
    if rid:
        return f"chore/data-{src}-{d}-{rid}"
    return f"chore/data-{src}-{d}"


def _run(
    cmd: List[str],
    *,
    cwd: Optional[Path] = None,
    check: bool = False,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(cwd or PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=check,
    )


def _gh_available() -> bool:
    r = _run(["gh", "--version"])
    return r.returncode == 0


def _git_available() -> bool:
    r = _run(["git", "--version"])
    return r.returncode == 0


def _warn(message: str) -> None:
    print(f"WARNING: {message}", file=sys.stderr)


def _github_token() -> str:
    return (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()


def _repo_slug() -> Optional[str]:
    env = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    if env and "/" in env:
        return env
    if _gh_available():
        r = _run(["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"])
        slug = (r.stdout or "").strip()
        if r.returncode == 0 and "/" in slug:
            return slug
    remote = _run(["git", "remote", "get-url", "origin"])
    url = (remote.stdout or "").strip()
    m = re.search(r"github\.com[:/](?P<slug>[^/]+/[^/.]+)(?:\.git)?$", url)
    if m:
        return m.group("slug")
    return None


def _is_data_pr_head(head_ref: str) -> bool:
    return (head_ref or "").startswith(DATA_PR_BRANCH_PREFIX)


def _added_paths_from_pr_files(files: object) -> List[str]:
    """Return paths added by a PR. Missing changeType is treated as added."""
    out: List[str] = []
    if not isinstance(files, list):
        return out
    for item in files:
        if isinstance(item, str):
            path = item.strip()
            change = "ADDED"
        elif isinstance(item, dict):
            path = str(item.get("path") or "").strip()
            change = str(item.get("changeType") or item.get("status") or "ADDED").upper()
        else:
            continue
        if not path:
            continue
        # GitHub REST uses "added"; gh pr list --json files uses "ADDED".
        if change in ("ADDED", "ADD"):
            out.append(path)
    return out


def _github_api_get(url: str) -> Optional[object]:
    """GET a GitHub REST URL. Returns parsed JSON, or None on failure."""
    try:
        import requests
    except ImportError:  # pragma: no cover
        return None
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "spillover-engine-data-scan",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = _github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = requests.get(url, headers=headers, timeout=30)
    except Exception:  # noqa: BLE001
        return None
    if resp.status_code >= 400:
        return None
    try:
        return resp.json()
    except ValueError:
        return None


def _list_open_data_prs_via_gh() -> Optional[List[dict]]:
    r = _run(
        [
            "gh",
            "pr",
            "list",
            "--state",
            "open",
            "--limit",
            str(_OPEN_PR_LIST_LIMIT),
            "--json",
            "number,headRefName,files",
        ]
    )
    if r.returncode != 0:
        return None
    try:
        payload = json.loads(r.stdout or "[]")
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, list):
        return None
    out: List[dict] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        head = str(item.get("headRefName") or "")
        if not _is_data_pr_head(head):
            continue
        try:
            number = int(item.get("number"))
        except (TypeError, ValueError):
            continue
        files = item.get("files")
        paths = _added_paths_from_pr_files(files)
        # gh may omit files on large payloads; fall back to pr view.
        if files is None:
            viewed = _run(["gh", "pr", "view", str(number), "--json", "files"])
            if viewed.returncode != 0:
                return None
            try:
                viewed_payload = json.loads(viewed.stdout or "{}")
            except json.JSONDecodeError:
                return None
            paths = _added_paths_from_pr_files(
                viewed_payload.get("files") if isinstance(viewed_payload, dict) else None
            )
        out.append({"number": number, "headRefName": head, "files": paths})
    return out


def _list_open_data_prs_via_api() -> Optional[List[dict]]:
    slug = _repo_slug()
    if not slug:
        return None
    pulls: List[dict] = []
    page = 1
    while page <= 10:
        url = (
            f"https://api.github.com/repos/{slug}/pulls"
            f"?state=open&per_page=100&page={page}"
        )
        payload = _github_api_get(url)
        if payload is None:
            return None
        if not isinstance(payload, list):
            return None
        pulls.extend([p for p in payload if isinstance(p, dict)])
        if len(payload) < 100:
            break
        page += 1

    out: List[dict] = []
    for pr in pulls:
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        head_ref = str((head or {}).get("ref") or "")
        if not _is_data_pr_head(head_ref):
            continue
        try:
            number = int(pr.get("number"))
        except (TypeError, ValueError):
            continue
        files_payload = _github_api_get(
            f"https://api.github.com/repos/{slug}/pulls/{number}/files?per_page=100"
        )
        if files_payload is None:
            return None
        out.append(
            {
                "number": number,
                "headRefName": head_ref,
                "files": _added_paths_from_pr_files(files_payload),
            }
        )
    return out


def list_open_data_prs() -> Optional[List[dict]]:
    """Open PRs whose head branch matches chore/data-*.

    Returns None when gh and the GitHub API are both unavailable so callers
    can fail open and proceed as before.
    """
    if _gh_available():
        listed = _list_open_data_prs_via_gh()
        if listed is not None:
            return listed
        _warn("gh pr list for open data PRs failed; trying GitHub API")
    listed = _list_open_data_prs_via_api()
    if listed is not None:
        return listed
    return None


def local_blob_sha(rel_path: str) -> Optional[str]:
    """Git blob SHA of a working-tree file (same digest GitHub stores)."""
    path = Path(rel_path)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    if not path.is_file():
        return None
    r = _run(["git", "hash-object", "--", str(path)])
    sha = (r.stdout or "").strip()
    if r.returncode != 0 or not sha:
        return None
    return sha


def pr_head_blob_sha(head_ref: str, rel_path: str, *, repo: Optional[str] = None) -> Optional[str]:
    """Blob SHA of rel_path at the open PR head, via gh or the GitHub API."""
    slug = repo or _repo_slug()
    if not slug or not head_ref or not rel_path:
        return None
    encoded_path = quote(rel_path, safe="/")
    if _gh_available():
        r = _run(
            [
                "gh",
                "api",
                "--method",
                "GET",
                f"repos/{slug}/contents/{encoded_path}",
                "-f",
                f"ref={head_ref}",
                "--jq",
                ".sha",
            ]
        )
        sha = (r.stdout or "").strip()
        if r.returncode == 0 and sha and sha != "null":
            return sha
    payload = _github_api_get(
        f"https://api.github.com/repos/{slug}/contents/{encoded_path}"
        f"?ref={quote(head_ref, safe='')}"
    )
    if isinstance(payload, dict):
        sha = str(payload.get("sha") or "").strip()
        if sha:
            return sha
    return None


@dataclass
class OpenPRFilterResult:
    keep: List[str] = field(default_factory=list)
    skipped: List[Tuple[str, int]] = field(default_factory=list)
    superseded: List[Tuple[str, int]] = field(default_factory=list)
    lookup_ok: bool = True

    @property
    def skipped_pr_numbers(self) -> List[int]:
        return sorted({n for _, n in self.skipped})


def filter_files_against_open_data_prs(files: Sequence[str]) -> OpenPRFilterResult:
    """Drop candidates already added with identical content on an open data PR.

    Fail-open: if the open-PR lookup or a blob SHA comparison cannot be
    completed, keep the candidate and proceed as before.
    """
    result = OpenPRFilterResult(keep=[], lookup_ok=True)
    candidates = [f for f in files if f]
    if not candidates:
        return result

    open_prs = list_open_data_prs()
    if open_prs is None:
        _warn(
            "could not query open chore/data-* PRs (gh/API unavailable); "
            "proceeding without duplicate-PR check"
        )
        result.keep = list(candidates)
        result.lookup_ok = False
        return result

    by_path: Dict[str, List[Tuple[int, str]]] = {}
    for pr in open_prs:
        number = int(pr["number"])
        head = str(pr.get("headRefName") or "")
        for path in pr.get("files") or []:
            by_path.setdefault(str(path), []).append((number, head))

    repo = _repo_slug()
    for path in candidates:
        matches = by_path.get(path) or []
        if not matches:
            result.keep.append(path)
            continue

        local_sha = local_blob_sha(path)
        identical_pr: Optional[int] = None
        differing: List[int] = []
        compare_failed = False
        for number, head in matches:
            remote_sha = pr_head_blob_sha(head, path, repo=repo)
            if not local_sha or not remote_sha:
                compare_failed = True
                continue
            if local_sha == remote_sha:
                identical_pr = number
                break
            differing.append(number)

        if identical_pr is not None:
            result.skipped.append((path, identical_pr))
            continue

        # Content differs, or SHA comparison failed: keep the file (fail-open
        # on compare failure). Note superseded PRs only when content differs.
        result.keep.append(path)
        if compare_failed and not differing:
            _warn(
                f"could not compare blob SHA for {path} against open data PR(s); "
                "keeping candidate"
            )
        for number in differing:
            result.superseded.append((path, number))
    return result


def already_proposed_message(pr_numbers: Iterable[int]) -> str:
    nums = sorted({int(n) for n in pr_numbers})
    if not nums:
        return "already proposed in an open data PR"
    if len(nums) == 1:
        return f"already proposed in #{nums[0]}"
    joined = ", ".join(f"#{n}" for n in nums)
    return f"already proposed in {joined}"


def filter_paths_for_pr(files: Sequence[str]) -> List[str]:
    """Only allow paths under data/ to be staged (security)."""
    out: List[str] = []
    for f in files:
        if not f:
            continue
        p = Path(f)
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        try:
            if is_under_data_dir(p):
                try:
                    rel = p.resolve().relative_to(PROJECT_ROOT.resolve())
                    out.append(str(rel))
                except ValueError:
                    out.append(f)
        except Exception:  # noqa: BLE001
            continue
    return out


def build_pr_body(
    scan_results: Sequence[ScanResult],
    fetched_files: Sequence[str],
    *,
    source_ids: Sequence[str],
    superseded: Optional[Sequence[Tuple[str, int]]] = None,
    skipped_duplicates: Optional[Sequence[Tuple[str, int]]] = None,
) -> str:
    lines = [
        "## Automated data ingestion",
        "",
        "This PR was opened by the Spillover Engine data-scan pipeline "
        "(`src/ingestion/` + `.github/workflows/data-scan.yml`).",
        "",
        "### Sources scanned",
    ]
    for sid in source_ids:
        try:
            src = get_source(sid)
            safe_desc = re.sub(r"[`*\[\]<>|]", "", src.description)[:200]
            safe_engine = re.sub(r"[`*\[\]<>|]", "", src.engine_notes)[:200]
            lines.append(f"- **{sid}** ({src.agency}): {safe_desc}")
            lines.append(f"  - Engine: {safe_engine}")
        except KeyError:
            lines.append(f"- **{sid}**")

    lines.extend(["", "### New / updated files"])
    if fetched_files:
        for f in fetched_files:
            lines.append(f"- `{sanitize_pr_filename(f)}`")
    else:
        lines.append("_No binary data files downloaded (may be bulletin metadata only)._")

    lines.extend(["", "### Scan highlights"])
    for sr in scan_results:
        lines.append(
            f"- `{sr.source_id}`: {len(sr.new_candidates)} new, "
            f"{len(sr.existing_candidates)} already present"
        )
        for c in sr.new_candidates[:8]:
            lines.append(f"  - {sanitize_pr_filename(c.filename)}")

    if skipped_duplicates:
        lines.extend(["", "### Already proposed in open data PRs"])
        for path, number in skipped_duplicates:
            lines.append(
                f"- `{sanitize_pr_filename(path)}` identical content already proposed in #{number}"
            )

    if superseded:
        lines.extend(["", "### Supersedes open data PRs"])
        by_path: Dict[str, List[int]] = {}
        for path, number in superseded:
            by_path.setdefault(path, []).append(int(number))
        for path, numbers in by_path.items():
            uniq = ", ".join(f"#{n}" for n in sorted(set(numbers)))
            lines.append(
                f"- `{sanitize_pr_filename(path)}` content differs from open PR {uniq}; "
                f"this PR supersedes {uniq}"
            )

    lines.extend(
        [
            "",
            "### Post-merge checklist",
            "- [ ] Confirm parsers accept the new files (`python -m src.scripts.scan_and_pr --validate`)",
            "- [ ] Run `python3 -m pytest tests/ -v`",
            "- [ ] If supply/demand inputs changed, update changelog in `docs/POLICY_VERIFICATION.md`",
            "- [ ] For Visa Bulletin: ensure `data/visa_bulletin/*_history.csv` rows added if needed",
            "",
            "### Drop-in behavior",
            "Parsers auto-discover newest files via `src/data_discovery.py` — no code changes required "
            "for normal DOS/USCIS Excel drops.",
        ]
    )
    return "\n".join(lines)


def create_data_pr(
    *,
    files: Sequence[str],
    source_ids: Sequence[str],
    scan_results: Optional[Sequence[ScanResult]] = None,
    branch_name: Optional[str] = None,
    commit_message: Optional[str] = None,
    dry_run: bool = False,
    base_branch: Optional[str] = None,
    restore_branch: bool = True,
) -> PRResult:
    """Stage files, commit on a chore/data-* branch, and open a PR via gh.

    In GitHub Actions, GITHUB_TOKEN / GH_TOKEN must have contents:write + pull-requests:write.
    Restores prior branch/HEAD in finally when restore_branch=True (default).
    """
    scan_results = scan_results or []
    files = filter_paths_for_pr([f for f in files if f])
    branch = branch_name or propose_branch_name(source_ids)
    branch = re.sub(r"[^a-zA-Z0-9._/-]", "-", branch)

    if base_branch is None or base_branch in ("", "auto"):
        base_branch = detect_default_branch(PROJECT_ROOT)

    title_src = source_ids[0] if len(source_ids) == 1 else "data sources"
    title = commit_message or f"chore(data): add latest {title_src} files"
    if not title.startswith("chore"):
        title = f"chore(data): {title}"

    # Before creating a branch: drop files already proposed on an open
    # chore/data-* PR with identical blob SHA. Fail-open if lookup fails.
    pr_filter = filter_files_against_open_data_prs(files)
    files = list(pr_filter.keep)
    if not files and pr_filter.skipped:
        msg = already_proposed_message(pr_filter.skipped_pr_numbers)
        return PRResult(
            success=True,
            branch=branch,
            message=msg,
            dry_run=dry_run,
            committed_files=[],
        )

    if dry_run:
        body = build_pr_body(
            scan_results,
            files,
            source_ids=source_ids,
            superseded=pr_filter.superseded,
            skipped_duplicates=pr_filter.skipped,
        )
        return PRResult(
            success=True,
            branch=branch,
            message=(
                f"dry-run: would create branch {branch}, commit {len(files)} file(s), "
                f"PR title: {title}, base: {base_branch}"
            ),
            dry_run=True,
            committed_files=list(files),
        )

    if not _git_available():
        return PRResult(success=False, message="git not available")

    # Capture prior HEAD for restore
    cur = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    current_branch = (cur.stdout or "").strip()
    sha_r = _run(["git", "rev-parse", "HEAD"])
    prior_sha = (sha_r.stdout or "").strip()
    was_detached = current_branch in ("HEAD", "")
    op_succeeded = False

    def _clear_index_if_dirty() -> None:
        """Unstage everything so a failed PR attempt does not leave a dirty index."""
        _run(["git", "reset", "HEAD"])

    try:
        br = _run(["git", "checkout", "-B", branch])
        if br.returncode != 0:
            return PRResult(
                success=False,
                branch=branch,
                message=f"git checkout failed: {br.stderr or br.stdout}",
            )

        if files:
            add = _run(["git", "add", "--"] + list(files))
            if add.returncode != 0:
                _clear_index_if_dirty()
                return PRResult(
                    success=False,
                    branch=branch,
                    message=f"git add failed: {add.stderr or add.stdout}",
                )

        staged = _run(["git", "diff", "--cached", "--name-only"])
        staged_files = [ln for ln in (staged.stdout or "").splitlines() if ln.strip()]
        # Double-check staged paths under data/
        staged_files = filter_paths_for_pr(staged_files)
        if not staged_files:
            _clear_index_if_dirty()
            return PRResult(
                success=False,
                branch=branch,
                message="nothing staged to commit (no new files or already committed)",
                committed_files=[],
            )

        body = build_pr_body(
            scan_results,
            staged_files,
            source_ids=source_ids,
            superseded=pr_filter.superseded,
            skipped_duplicates=pr_filter.skipped,
        )
        commit = _run(["git", "commit", "-m", title, "-m", body[:2000]])
        if commit.returncode != 0:
            _clear_index_if_dirty()
            return PRResult(
                success=False,
                branch=branch,
                message=f"git commit failed: {commit.stderr or commit.stdout}",
            )

        push = _run(["git", "push", "-u", "origin", branch])
        if push.returncode != 0:
            return PRResult(
                success=False,
                branch=branch,
                message=f"git push failed: {push.stderr or push.stdout}",
                committed_files=staged_files,
            )

        if not _gh_available():
            op_succeeded = True
            return PRResult(
                success=True,
                branch=branch,
                message="committed+pushed but gh CLI not available — open PR manually",
                committed_files=staged_files,
            )

        pr = _run(
            [
                "gh",
                "pr",
                "create",
                "--base",
                base_branch,
                "--head",
                branch,
                "--title",
                title,
                "--body",
                body,
            ]
        )
        if pr.returncode != 0:
            return PRResult(
                success=False,
                branch=branch,
                message=f"gh pr create failed: {pr.stderr or pr.stdout}",
                committed_files=staged_files,
            )

        pr_url = (pr.stdout or "").strip().splitlines()[-1] if pr.stdout else ""
        op_succeeded = True
        return PRResult(
            success=True,
            branch=branch,
            pr_url=pr_url,
            message="PR created",
            committed_files=staged_files,
        )
    finally:
        if restore_branch:
            # On failure before commit, ensure index is clean before leaving the branch
            if not op_succeeded:
                _clear_index_if_dirty()
            if was_detached and prior_sha:
                _run(["git", "checkout", prior_sha])
            elif current_branch and current_branch != branch:
                _run(["git", "checkout", current_branch])


def paths_from_fetch_results(fetch_results) -> List[str]:
    """Collect relative paths under data/ suitable for git add."""
    out: List[str] = []
    for fr in fetch_results:
        if not fr.success or fr.skipped or fr.dry_run:
            continue
        if fr.path is None:
            continue
        p = Path(fr.path)
        if not is_under_data_dir(p):
            continue
        try:
            rel = p.resolve().relative_to(PROJECT_ROOT.resolve())
            out.append(str(rel))
        except ValueError:
            continue
    return out
