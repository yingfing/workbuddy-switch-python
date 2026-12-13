"""把网盘下载下来的调查文件同步到私有 GitHub 仓库。

用法（在任意有 git + gh 或 token 的机器上）：

    # 1. 准备 sync/ 目录：把 file_download 下来的文件按目标结构放好
    # 2. 推送（首次会自动 init + 首提交）
    WB_SYNC_REPO=https://github.com/yingfing/investigations.git \
    WB_SYNC_TOKEN=<fine-grained PAT，contents:read/write> \
    python3 tools/sync_drive_files.py sync/

行为：
* 全量镜像 sync/ 内容到仓库（删除仓库里 sync/ 之外不存在的文件不处理，
  避免误删；仓库根放 MANIFEST.json 记录本次同步的文件清单与时间）
* 幂等：无变化则提交为空、跳过 push
* 凭据只经环境变量，不落盘
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = os.environ.get("WB_SYNC_REPO", "").rstrip("/")
TOKEN = os.environ.get("WB_SYNC_TOKEN", "")
BRANCH = os.environ.get("WB_SYNC_BRANCH", "main")


def run(cmd: list[str], cwd: Path | None = None) -> str:
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:3])}… 失败：{r.stderr[:300]}")
    return r.stdout.strip()


def main(src: Path) -> int:
    if not REPO:
        print("缺 WB_SYNC_REPO 环境变量"); return 1
    if not TOKEN:
        print("缺 WB_SYNC_TOKEN 环境变量（fine-grained PAT，授权目标仓库 contents 读写）"); return 1
    work = Path("/tmp/drive-sync-repo")
    if work.exists():
        run(["rm", "-rf", str(work)])
    authed = REPO.replace("https://", f"https://x-access-token:{TOKEN}@")
    if run(["git", "ls-remote", authed, BRANCH]) == "" and \
            run(["git", "ls-remote", authed]) == "":
        _init_repo(work, authed)                    # 空仓库
    else:
        run(["git", "clone", "--depth", "1", "-b", BRANCH, authed, str(work)])

    # 镜像文件
    manifest = {"synced_at": int(time.time() * 1000), "files": {}}
    for f in sorted(src.rglob("*")):
        if f.is_file() and ".git" not in f.parts:
            dest = work / f.relative_to(src)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(f.read_bytes())
            manifest["files"][str(f.relative_to(src))] = f.stat().st_size
    (work / "MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")

    run(["git", "config", "user.name", "drive-sync-bot"], cwd=work)
    run(["git", "config", "user.email", "drive-sync-bot@users.noreply.github.com"], cwd=work)
    run(["git", "add", "-A"], cwd=work)
    diff = run(["git", "diff", "--cached", "--stat"], cwd=work)
    if not diff:
        print("无变化，跳过推送"); return 0
    run(["git", "commit", "-m",
         f"sync: 网盘调查文件同步 {time.strftime('%Y-%m-%d %H:%M')}\n\n{diff}"],
        cwd=work)
    run(["git", "push", "origin", BRANCH], cwd=work)
    print(f"已推送 {len(manifest['files'])} 个文件：\n{diff}")
    return 0


def _init_repo(work: Path, authed: str) -> None:
    """空仓库初始化。"""
    work.mkdir(parents=True)
    run(["git", "init", "-b", "main"], cwd=work)
    run(["git", "remote", "add", "origin", authed], cwd=work)


if __name__ == "__main__":
    src = Path(sys.argv[1] if len(sys.argv) > 1 else "sync/")
    raise SystemExit(main(src if src.exists() else src))
