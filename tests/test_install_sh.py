import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_linked_worktree_cannot_replace_installed_launcher(tmp_path):
    repo = tmp_path / "permanent checkout"
    repo.mkdir()
    for script in ("install.sh", "claude-browse", "codex-browse"):
        shutil.copy2(ROOT / script, repo / script)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        [
            "git", "-C", str(repo), "-c", "user.name=Installer Test",
            "-c", "user.email=installer@example.test",
            "-c", "core.hooksPath=/dev/null", "commit", "-qm", "Installer fixture",
        ],
        check=True,
    )
    worktree = tmp_path / "disposable worktree"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(worktree)],
        check=True,
    )

    home = tmp_path / "home"
    launcher = home / ".local/bin/codex-browse"
    launcher.parent.mkdir(parents=True)
    installed = repo / "codex-browse"
    launcher.symlink_to(installed)
    result = subprocess.run(
        ["bash", str(worktree / "install.sh")],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(home)},
        capture_output=True,
        text=True,
    )

    assert launcher.readlink() == installed
    assert not (launcher.parent / "claude-browse").exists()
    assert result.returncode == 1
    assert "linked Git worktree" in result.stderr
    assert "permanent clone or an extracted release" in result.stderr
