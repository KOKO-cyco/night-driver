"""Publish immutable local build evidence. Replace pointers only after successful checks."""

import os
import shutil
import tempfile
import time
from pathlib import Path

import night_company as company
import night_work as work


def publish(root, tree, channel, source=None):
    versions = root / "versions"
    versions.mkdir(exist_ok=True)
    target = versions / (tree + "-" + channel)
    if not target.exists():
        if source is None:
            with tempfile.TemporaryDirectory(dir=versions) as tmp:
                work.materialize(root, tree, Path(tmp) / "files")
                os.rename(Path(tmp) / "files", target)
        else:
            os.rename(source, target)
    link = root / ("." + channel + ".next")
    link.unlink(missing_ok=True)
    link.symlink_to(target.relative_to(root))
    os.replace(link, root / channel)
    for old in versions.glob("*-" + channel):
        if old != target:
            shutil.rmtree(old)


def integrate(team, tree, jobs):
    root = team.root
    start = time.time()
    checks = []
    with tempfile.TemporaryDirectory(dir=root) as temp:
        cwd = Path(temp) / "build"
        work.materialize(root, tree, cwd)
        scripts = list(team.s["checks"])
        if team.options["preview_command"]:
            scripts.append(team.options["preview_command"])
        for i, command in enumerate(scripts):
            prefix = root / f"{team.batch}-ci-{tree[:10]}-{i}"
            rc = team.check(cwd, command, prefix, "ci")
            checks.append(dict(command=command, rc=rc, output=team.output(prefix)[-1800:]))
            if rc:
                break
        ok = all(c["rc"] == 0 for c in checks)
        images = []
        if ok:
            for path in cwd.rglob("*"):
                if path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp") or path.is_symlink():
                    continue
                if path.is_file() and path.stat().st_size <= 8 * 1024 * 1024:
                    images.append(str(path.relative_to(cwd)))
                if len(images) >= 150:
                    break
            publish(root, tree, "preview", cwd)
        play = team.options.get("preview_html", "")
        if ok and play:
            try:
                company.file_bytes(root / "preview", play, 16 * 1024 * 1024)
            except (OSError, ValueError):
                play = ""
        record = dict(
            play=play if ok else "",
            at=time.time(),
            tree=tree,
            jobs=jobs,
            ok=ok,
            seconds=round(time.time() - start, 2),
            checks=checks,
            images=images,
        )
        work.append(root / "builds.jsonl", record)
        return record


def combined(root, tree, points):
    for point, files in points:
        try:
            patch = work.delta(root, point["base"], point["tree"], files)
            tree = work.merge(root, tree, patch)
        except RuntimeError:
            continue
    return tree
