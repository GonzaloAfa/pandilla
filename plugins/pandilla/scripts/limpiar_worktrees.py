#!/usr/bin/env python3
"""Limpia los worktrees que ya cumplieron: su PR está mergeado o cerrado (o, en repos sin PR, su rama ya está en la
base), no tienen cambios ni commits que solo existan ahí, nadie está corriendo adentro y nadie los tocó hace rato.
También borra los que no tienen cambios ni commits propios (todo su contenido ya está en el remoto o en la base) y
llevan --dias-sin-uso días sin tocarse (3 por defecto), aunque no tengan PR.

Solo borra la carpeta del worktree (`git worktree remove`, sin --force): la rama y sus commits quedan en el repo.
Lo que no cumple todo queda en el informe con su motivo, para que lo decida una persona.

Al worktree que no se puede borrar le vacía igual las cachés de compilación (carpetas marcadas con CACHEDIR.TAG,
como el target/ de Cargo) cuando su PR ya se cerró o su rama ya está en la base, o cuando lleva --dias-sin-uso sin
tocarse, siempre que nadie esté corriendo adentro: se regeneran solas y son lo que más pesa. Aunque su PR siga
abierto, también las vacía si ni el worktree ni sus cachés se tocaron en las últimas --horas-cache (6 por defecto). Si después de eso quedan
menos de --min-libre-gb libres, vacía las de los worktrees menos usados hasta recuperarlos y avisa.

  limpiar_worktrees.py [--repo RUTA ...] [--base main] [--horas 1] [--horas-cache 6] [--min-libre-gb 60] [--aplicar] [--json]

Sin --repo revisa cada repo de ~/Documents/GitHub que tenga worktrees. Sin --aplicar no borra nada.
"""
import argparse, glob, json, os, shutil, subprocess, time

MERGED_STATES = ("MERGED", "CLOSED")


def run(args, cwd=None):
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def worktrees(repo):
    out = run(["git", "-C", repo, "worktree", "list", "--porcelain"]) or ""
    items, current = [], None
    for line in out.splitlines():
        if line.startswith("worktree "):
            current = {"path": line[9:], "branch": None, "head": None}
            items.append(current)
        elif line.startswith("HEAD ") and current:
            current["head"] = line[5:]
        elif line.startswith("branch ") and current:
            current["branch"] = line[7:].replace("refs/heads/", "")
    return items[1:]


def pull_requests(repo):
    out = run(["gh", "pr", "list", "--state", "all", "--limit", "500",
               "--json", "number,state,headRefName,headRefOid"], cwd=repo)
    if out is None:
        return None
    by_branch = {}
    for pr in json.loads(out):
        by_branch.setdefault(pr["headRefName"], []).append(pr)
    return by_branch


def busy_paths():
    out = run(["lsof", "-a", "-d", "cwd", "-Fn"]) or ""
    return {line[1:] for line in out.splitlines() if line.startswith("n")}


def last_touch(path):
    candidates = [path, os.path.join(path, ".git")]
    gitdir = run(["git", "-C", path, "rev-parse", "--absolute-git-dir"])
    if gitdir:
        candidates += [os.path.join(gitdir, "index"), os.path.join(gitdir, "HEAD"), os.path.join(gitdir, "logs", "HEAD")]
    times = [os.path.getmtime(c) for c in candidates if os.path.exists(c)]
    return max(times) if times else 0


def size_gb(path):
    out = run(["du", "-sk", path])
    return round(int(out.split()[0]) / 1024 / 1024, 1) if out else None


def build_caches(path):
    """Carpetas de caché de compilación del worktree: las que traen CACHEDIR.TAG (Cargo lo escribe en cada target/)."""
    found = []
    for root, dirs, files in os.walk(path):
        if "CACHEDIR.TAG" in files:
            found.append(root)
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules")]
    return found


def cache_touch(caches):
    """Último build en esas cachés: Cargo escribe en target/<perfil>/deps y .fingerprint en cada compilación."""
    times = []
    for cache in caches:
        times.append(os.path.getmtime(cache))
        for entry in os.scandir(cache):
            if not entry.is_dir():
                continue
            times.append(entry.stat().st_mtime)
            for sub in ("deps", ".fingerprint", "build", "incremental"):
                sub_path = os.path.join(entry.path, sub)
                if os.path.isdir(sub_path):
                    times.append(os.path.getmtime(sub_path))
    return max(times) if times else 0


def free_gb():
    return shutil.disk_usage(os.path.expanduser("~")).free / 1024 ** 3


def purge_caches(row, apply):
    """Vacía las cachés de compilación del worktree; deja en la fila cuántos GB ocupaban."""
    caches = build_caches(row["path"])
    gb = sum(size_gb(c) or 0 for c in caches)
    row["caches_gb"] = round(gb, 1)
    if apply:
        for cache in caches:
            shutil.rmtree(cache, ignore_errors=True)
    return gb


def is_ancestor(repo, commit, of):
    return subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", commit, of],
                          capture_output=True).returncode == 0


def unique_commits(repo, path, head, base):
    """Commits del worktree que no están en ningún remoto ni en la base (None si no se puede saber)."""
    if not head:
        return None
    args = ["git", "-C", path, "rev-list", "--count", head, "--not", "--remotes"]
    if base and run(["git", "-C", repo, "rev-parse", "--verify", base]):
        args.append(base)
    out = run(args)
    return int(out) if out is not None else None


def review(repo, base, max_idle_hours, busy, stale_days=3.0, cache_idle_hours=6.0):
    prs = pull_requests(repo)
    rows = []
    for wt in worktrees(repo):
        path, branch, head = wt["path"], wt["branch"], wt["head"]
        row = {"repo": os.path.basename(repo), "path": path, "branch": branch or "(sin rama)", "pr": None, "verdict": "revisar"}
        if not os.path.isdir(path):
            row.update(verdict="huérfano", reason="la carpeta ya no existe (git worktree prune lo limpia)")
            rows.append(row)
            continue
        dirty = run(["git", "-C", path, "status", "--porcelain"]) or ""
        idle_h = (time.time() - last_touch(path)) / 3600
        row["idle_h"] = round(idle_h, 1)
        candidates = (prs or {}).get(branch or "", [])
        closed = [p for p in candidates if p["state"] in MERGED_STATES]
        open_prs = [p for p in candidates if p["state"] == "OPEN"]
        if candidates:
            row["pr"] = ", ".join(f"#{p['number']} {p['state'].lower()}" for p in candidates)
        merged_locally = bool(base and head and run(["git", "-C", repo, "rev-parse", "--verify", base])
                              and is_ancestor(repo, head, base))
        covered = any(head and (head == p["headRefOid"] or is_ancestor(repo, head, p["headRefOid"])) for p in closed)
        unique = unique_commits(repo, path, head, base)
        stale = (not open_prs and not dirty and unique == 0 and idle_h >= stale_days * 24
                 and not any(p == path or p.startswith(path + os.sep) for p in busy))
        is_busy = any(p == path or p.startswith(path + os.sep) for p in busy)
        row["busy"] = is_busy
        # The worktree root and its git files miss edits deep in the tree, so an open PR also needs its caches idle.
        cache_idle_h = (time.time() - max(last_touch(path), cache_touch(build_caches(path)))) / 3600
        row["purge_caches"] = not is_busy and (
            (idle_h >= max_idle_hours and (bool(closed) or merged_locally or idle_h >= stale_days * 24))
            or cache_idle_h >= cache_idle_hours)
        reasons = []
        if stale and not closed and not merged_locally:
            row.update(verdict="borrar", reason=f"sin cambios ni commits propios, {idle_h / 24:.0f} días sin uso")
            rows.append(row)
            continue
        if open_prs:
            reasons.append("PR abierto")
        elif not closed and not merged_locally:
            reasons.append("sin PR cerrado ni rama en la base" if prs is not None else "sin PR (no se pudo consultar GitHub) y rama fuera de la base")
        if dirty:
            reasons.append(f"cambios sin guardar ({len(dirty.splitlines())} archivos)")
        if closed and not covered and not merged_locally:
            reasons.append("tiene commits que no están en el PR")
        if is_busy:
            reasons.append("hay procesos corriendo adentro")
        if idle_h < max_idle_hours:
            reasons.append(f"se tocó hace {idle_h:.1f} h")
        if reasons:
            row["reason"] = "; ".join(reasons)
        else:
            row["verdict"] = "borrar"
            row["reason"] = ("PR " + ", ".join(f"#{p['number']}" for p in closed) + " cerrado") if closed else f"rama ya en {base}"
        rows.append(row)
    return rows


def discover():
    repos = []
    for git_dir in glob.glob(os.path.expanduser("~/Documents/GitHub/*/.git")):
        repo = os.path.dirname(git_dir)
        if os.path.isdir(git_dir) and len(worktrees(repo)) > 0:
            repos.append(repo)
    return sorted(repos)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", action="append")
    parser.add_argument("--base", help="rama base para repos sin PR (por defecto: la del remoto, o main)")
    parser.add_argument("--horas", type=float, default=1.0, help="horas sin tocar antes de poder borrar")
    parser.add_argument("--dias-sin-uso", type=float, default=3.0,
                        help="días sin tocar para borrar un worktree sin cambios ni commits propios, aunque no tenga PR")
    parser.add_argument("--horas-cache", type=float, default=6.0,
                        help="horas sin tocar el worktree ni compilar en él para vaciar sus cachés aunque su PR siga abierto")
    parser.add_argument("--min-libre-gb", type=float, default=60.0,
                        help="si quedan menos GB libres, vacía las cachés de compilación de los worktrees menos usados")
    parser.add_argument("--aplicar", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if args.aplicar and not args.json:
        print(time.strftime("== %Y-%m-%d %H:%M ==="))
    busy = busy_paths()
    rows = []
    for repo in args.repo or discover():
        base = args.base
        if not base:
            remote_head = run(["git", "-C", repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
            base = remote_head.split("/", 1)[1] if remote_head else "main"
        rows += review(repo, base, args.horas, busy, args.dias_sin_uso, args.horas_cache)

    freed = 0.0
    for row in rows:
        if row["verdict"] != "borrar":
            continue
        row["gb"] = size_gb(row["path"])
        if not args.aplicar:
            continue
        repo = next(r for r in (args.repo or discover()) if os.path.basename(r) == row["repo"])
        result = subprocess.run(["git", "-C", repo, "worktree", "remove", row["path"]], capture_output=True, text=True)
        if result.returncode == 0:
            row["verdict"] = "borrado"
            freed += row["gb"] or 0
        else:
            row["verdict"] = "revisar"
            row["reason"] = "git worktree remove falló: " + result.stderr.strip().splitlines()[-1]
    if args.aplicar:
        for repo in args.repo or discover():
            run(["git", "-C", repo, "worktree", "prune"])

    purged = 0.0
    for row in rows:
        if row["verdict"] == "revisar" and row.get("purge_caches"):
            purged += purge_caches(row, args.aplicar)

    low_disk = None
    if free_gb() < args.min_libre_gb:
        low_disk = round(free_gb(), 1)
        idle_first = sorted((r for r in rows if r["verdict"] == "revisar" and not r.get("busy")
                             and "caches_gb" not in r and r.get("idle_h", 0) >= args.horas),
                            key=lambda r: -r["idle_h"])
        for row in idle_first:
            if args.aplicar and free_gb() >= args.min_libre_gb:
                break
            purged += purge_caches(row, args.aplicar)
            row["low_disk"] = True
        if args.aplicar:
            run(["osascript", "-e", f'display notification "Quedaban {low_disk:.0f} GB libres; ahora hay '
                 f'{free_gb():.0f} GB. Revisa ~/.claude/pandilla/limpieza.log" with title "pandilla: disco bajo"'])

    if args.json:
        print(json.dumps({"rows": rows, "freed_gb": round(freed, 1), "caches_gb": round(purged, 1),
                          "low_disk_gb": low_disk, "free_gb": round(free_gb(), 1)}, ensure_ascii=False, indent=2))
        return
    order = {"borrado": 0, "borrar": 1, "huérfano": 2, "revisar": 3}
    for row in sorted(rows, key=lambda r: (order[r["verdict"]], r["repo"], r["branch"])):
        size = f" · {row['gb']} GB" if row.get("gb") else ""
        caches = ""
        if row.get("caches_gb"):
            verb_c = "vaciadas" if args.aplicar else "se pueden vaciar"
            caches = f" [cachés {verb_c}: {row['caches_gb']} GB{' por disco bajo' if row.get('low_disk') else ''}]"
        print(f"[{row['verdict']}] {row['repo']} · {row['branch']}{size} — {row.get('reason', '')}{caches}")
    count = sum(1 for r in rows if r["verdict"] in ("borrar", "borrado"))
    total = sum(r.get("gb") or 0 for r in rows if r["verdict"] in ("borrar", "borrado"))
    verb = "Borrados" if args.aplicar else "Se pueden borrar"
    print(f"\n{verb}: {count} worktrees, {total:.1f} GB. Por revisar: {sum(1 for r in rows if r['verdict'] == 'revisar')}.")
    verb_c = "Cachés de compilación vaciadas" if args.aplicar else "Cachés de compilación que se pueden vaciar"
    print(f"{verb_c}: {purged:.1f} GB. Libre en disco: {free_gb():.0f} GB"
          + (f" (había {low_disk:.0f} GB, bajo el mínimo de {args.min_libre_gb:.0f})." if low_disk is not None else "."))


if __name__ == "__main__":
    main()
