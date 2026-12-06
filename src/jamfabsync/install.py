"""Installing a downloaded Unreal Engine pack into an Unreal Engine project.

Assets go into the project's Content folder at the same place they have in the pack (Unreal finds assets by
path, so they cannot be moved). Plugins go into the project's Plugins folder. Before anything is copied,
check_install() works out exactly what would happen and what could go wrong; install() then does it.
"""
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import time

from .core import Fatal, PART, PROGRESS, free_space, log, lp, mb, parse_version, read_json, \
    state_dir_of, vstr, write_json

JUNK = {".ds_store", "thumbs.db", "desktop.ini"}           # never copied
MAP_DATA = {"__externalactors__", "__externalobjects__"}    # World Partition map data, shared by all maps
SHARED = {"startercontent", "megascans", "msplugin", "characters", "input", "levelprototyping"}


# --------------------------------------------------------------------------
# projects

def find_project(path):
    """The .uproject file for a path: the file itself, or the project folder or any folder inside it."""
    path = os.path.abspath((path or "").strip().strip('"'))
    if path.lower().endswith(".uproject") and os.path.isfile(path):
        return path
    here = path if os.path.isdir(path) else os.path.dirname(path)
    for _ in range(12):
        found = sorted(glob.glob(os.path.join(glob.escape(here), "*.uproject")))
        if found:
            return found[0]
        up = os.path.dirname(here)
        if up == here:
            break
        here = up
    raise Fatal("No Unreal Engine project (.uproject file) in %s or the folders above it." % path)


def project_info(uproject):
    """{path, folder, name, engine (e.g. "5.6", or None when it cannot be told)}."""
    try:
        with open(uproject, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    assoc = str(data.get("EngineAssociation") or "")
    v = parse_version(assoc) if re.fullmatch(r"\d+\.\d+", assoc) else None
    return {"path": uproject, "folder": os.path.dirname(uproject),
            "name": os.path.splitext(os.path.basename(uproject))[0],
            "engine": vstr(v) if v else None, "engineNote": None if v else
            ("a source-built or custom engine" if assoc else "no engine version recorded")}


def recent_projects(limit=20):
    """Projects Unreal Engine remembers opening, newest first (from its EditorSettings.ini files)."""
    root = os.path.join(os.environ.get("LOCALAPPDATA") or "", "UnrealEngine")
    seen = {}
    for ini in glob.glob(os.path.join(glob.escape(root), "*", "Saved", "Config", "*", "EditorSettings.ini")):
        try:
            with open(ini, encoding="utf-8-sig", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        for m in re.finditer(r'RecentlyOpenedProjectFiles=\(ProjectName="([^"]+)",LastOpenTime=([\d.\-]+)\)', text):
            path = os.path.normpath(m.group(1))
            key = path.lower()
            if os.path.isfile(path) and m.group(2) > seen.get(key, ("", ""))[1]:
                seen[key] = (path, m.group(2))
    out = []
    for path, when in sorted(seen.values(), key=lambda x: x[1], reverse=True)[:limit]:
        info = project_info(path)
        out.append({"path": path, "name": info["name"], "engine": info["engine"],
                    "opened": when[:10].replace(".", "-")})
    return out


def editors_running(uproject):
    """Unreal Editor processes that have this project open (Windows only; empty when that cannot be told)."""
    if os.name != "nt":
        return []
    cmd = ("Get-CimInstance Win32_Process -Filter \"Name like 'UnrealEditor%' or Name like 'UE4Editor%'\" | "
           "ForEach-Object { $_.ProcessId.ToString() + '|' + $_.CommandLine }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True,
                             text=True, timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    want = os.path.normcase(os.path.abspath(uproject))
    found = []
    for line in out.splitlines():
        pid, _, cmdline = line.partition("|")
        paths = re.findall(r'"([^"]+\.uproject)"|(\S+\.uproject)', cmdline, re.I)
        if any(os.path.normcase(os.path.abspath(a or b)) == want for a, b in paths):
            found.append(int(pid) if pid.strip().isdigit() else pid)
    return found


# --------------------------------------------------------------------------
# what a pack holds

def pack_record(cfg, asset_id):
    state = read_json(os.path.join(state_dir_of(cfg), "state.json"), {"assets": {}})
    rec = state.get("assets", {}).get(asset_id)
    if not rec:
        raise Fatal("This item has no Unreal Engine download yet.")
    folder = os.path.join(cfg["output_dir"], rec["dir"])
    if not os.path.isdir(lp(folder)):
        raise Fatal("The downloaded pack is missing from %s." % folder)
    if os.path.isdir(lp(os.path.join(state_dir_of(cfg), "staging", asset_id))):
        raise Fatal("This pack's download was not finished. Finish it first (Retry on the Home tab).")
    return rec, folder


def walk_files(top):
    """Files under top, as relative paths with forward slashes; junk files left out."""
    out = []
    for dirpath, dirs, names in os.walk(lp(top)):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(dirpath, d))]
        for n in names:
            if n.lower() in JUNK or n.endswith(PART):
                continue
            full = os.path.join(dirpath, n)
            out.append(os.path.relpath(full, lp(top)).replace("\\", "/"))
    return sorted(out)


def find_plugin(pack):
    """(folder holding the .uplugin file, plugin name) inside a pack, if it is a plugin; else None."""
    for dirpath, dirs, names in os.walk(lp(pack)):
        uplugin = next((n for n in names if n.lower().endswith(".uplugin")), None)
        if uplugin:
            return dirpath, os.path.splitext(uplugin)[0]
        if dirpath.count(os.sep) - lp(pack).count(os.sep) >= 5:
            dirs[:] = []
    return None


def same_file(a, b):
    """True when two files hold the same bytes (size, then content)."""
    try:
        sa, sb = os.stat(lp(a)), os.stat(lp(b))
    except OSError:
        return False
    if sa.st_size != sb.st_size:
        return False
    if int(sa.st_mtime) == int(sb.st_mtime):        # copied by an earlier install: same time, same size
        return True

    return sha1_of(a) == sha1_of(b)


def sha1_of(path):
    h = hashlib.sha1()
    with open(lp(path), "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def file_facts(path, sha1=None):
    """What the install record keeps of a file it wrote: {sha1, size, mtime}."""
    st = os.stat(lp(path))
    return {"sha1": sha1 or sha1_of(path), "size": st.st_size, "mtime": int(st.st_mtime)}


def changed_since(path, facts):
    """True when a file differs from what the install record says was written there. Size and time first;
    the content is only read when those differ (opening and saving in the editor can touch the time alone)."""
    try:
        st = os.stat(lp(path))
    except OSError:
        return False                    # gone: nothing to overwrite
    if st.st_size == facts.get("size") and int(st.st_mtime) == facts.get("mtime"):
        return False
    return sha1_of(path) != facts["sha1"]


def locked(path):
    """True when another program holds the file so it cannot be replaced (e.g. an open editor)."""
    try:
        with open(lp(path), "r+b"):
            return False
    except PermissionError:
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# check, then install

def installs_path(cfg):
    return os.path.join(state_dir_of(cfg), "installs.json")


def install_key(uproject, asset_id):
    return "%s|%s" % (os.path.normcase(os.path.abspath(uproject)), asset_id)


def check_install(cfg, asset_id, project_path, item=None):
    """Everything an install would do, and everything that could go wrong, without changing anything.
    Returns {project, pack, kind, source, dest, add, update, same, remove, keep, warnings, errors, ...}."""
    uproject = find_project(project_path)
    proj = project_info(uproject)
    rec, folder = pack_record(cfg, asset_id)
    item = item or {}
    title = item.get("title") or rec.get("title") or asset_id
    report = {"id": asset_id, "title": title, "project": proj, "packEngine": rec.get("engineVersion"),
              "packBuild": rec.get("buildVersion"), "warnings": [], "errors": [], "notes": []}
    warn, error, note = report["warnings"].append, report["errors"].append, report["notes"].append

    if item.get("distributionMethod") == "COMPLETE_PROJECT":
        error("This is a complete project, not a pack to add to one: open its .uproject from the item's folder.")
        return report
    plugin = find_plugin(folder)
    if plugin:
        source, name = plugin
        report.update(kind="plugin", source=source, dest=os.path.join(proj["folder"], "Plugins", name),
                      where="Plugins/" + name)
        sources = walk_files(source)
    else:
        content = os.path.join(folder, "Content")
        if not os.path.isdir(lp(content)):
            error("The download has no Content folder, so there is nothing to put into a project.")
            return report
        report.update(kind="assets", source=content, dest=os.path.join(proj["folder"], "Content"), where="Content")
        # how well the pack keeps to itself: one folder in Content, nothing else beside Content
        extra = sorted(n for n in os.listdir(lp(folder)) if n != "Content" and n.lower() not in JUNK)
        if extra:
            warn("Besides Content, the pack holds %s. Only Content is installed; the rest is left out%s."
                 % (", ".join(extra[:8]) + (", ..." if len(extra) > 8 else ""),
                    " (its Config may hold settings such as input mappings that the pack expects)"
                    if "Config" in extra else ""))
        tops = sorted(n for n in os.listdir(lp(content)) if n.lower() not in JUNK)
        files_at_top = [n for n in tops if os.path.isfile(lp(os.path.join(content, n)))]
        folders = [n for n in tops if n not in files_at_top]
        own = [n for n in folders if n.lower() not in MAP_DATA]
        if files_at_top or len(own) > 1:
            warn("The pack does not keep to one folder in Content: it adds %s. A pack like this can overwrite or "
                 "mix with files of other packs or of the project." % ", ".join(
                     ["Content/" + n for n in own] + ["Content/" + n + " (a file)" for n in files_at_top]))
        if any(n.lower() in MAP_DATA for n in folders):
            note("It includes World Partition map data (Content/__ExternalActors__ or __ExternalObjects__); that "
                 "goes into the project's folders of the same name, which all its maps share.")
        shared = [n for n in own if n.lower() in SHARED]
        if shared:
            warn("It puts files in %s, a folder other packs often use too; files there that other packs or the "
                 "project already have will be replaced." % ", ".join("Content/" + n for n in shared))
        report["folders"] = ["Content/" + n for n in folders]
        sources = walk_files(content)

    # engine versions
    have, want = parse_version(proj["engine"] or ""), parse_version(rec.get("engineVersion") or "")
    if have and want and want > have:
        warn("The pack was downloaded for Unreal Engine %s, newer than this project's %s. Assets saved in a newer "
             "engine cannot be opened by an older one." % (rec["engineVersion"], proj["engine"]))
    elif have and want and want < have:
        note("The pack is for Unreal Engine %s; this project uses %s. That works: assets are upgraded when saved."
             % (rec["engineVersion"], proj["engine"]))
    elif not have:
        note("Could not tell which engine the project uses (%s)." % proj["engineNote"])
    if plugin and have and want and have != want:
        warn("Plugins contain code built for one engine version: this one is for %s, the project uses %s, so it "
             "will probably not load." % (rec["engineVersion"], proj["engine"]))

    # file by file
    dest = report["dest"]
    add, update, same = [], [], []
    for rel in sources:
        target = os.path.join(dest, rel)
        if not os.path.exists(lp(target)):
            add.append(rel)
        elif same_file(os.path.join(report["source"], rel), target):
            same.append(rel)
        else:
            update.append(rel)
    before = (read_json(installs_path(cfg), {}) or {}).get(install_key(uproject, asset_id)) or {}
    earlier = before.get("files") or {}
    new = set(sources)
    remove = sorted(r for r in earlier if r not in new and os.path.exists(lp(os.path.join(dest, r))))
    # files changed in the project since the earlier install wrote them (e.g. edited and saved in the editor)
    modified = sorted(r for r in update + remove if r in earlier and changed_since(os.path.join(dest, r), earlier[r]))
    report.update(add=add, update=update, same=same, remove=remove, modified=modified,
                  installedBefore=before.get("when"), installedVersion=before.get("engineVersion"))
    if before:
        note("Installed into this project before (%s, Unreal Engine %s)." % (before.get("when"),
                                                                             before.get("engineVersion")))
        if older_build(before, rec):
            note("The download is a newer build of the pack than the one installed then: this updates it.")
    if update or remove:
        newer = len([r for r in update if r in earlier and r not in modified])
        others = len([r for r in update if r not in earlier])
        parts = []
        if newer:
            parts.append("%d files from the earlier install would be replaced with this version" % newer)
        if others:
            parts.append("%d files already in the project that this pack did not put there would be replaced"
                         % others)
        if remove:
            parts.append("%d files the earlier install put there and this version no longer has would be removed"
                         % len([r for r in remove if r not in modified]))
        if parts:
            warn("; ".join(parts) + ".")
    if modified:
        warn("%d files were changed in the project after they were installed (for example %s); installing "
             "%s them, and those changes would be lost." % (len(modified), modified[0],
                                                           "replaces or removes" if remove else "replaces"))

    # what would stop it
    running = editors_running(uproject)
    if running:
        error("Unreal Editor has this project open. Close it before installing.")
    busy = [r for r in update + remove if locked(os.path.join(dest, r))]
    if busy:
        error("%d files in the project are in use by another program and cannot be replaced, e.g. %s."
              % (len(busy), busy[0]))
    need = sum(os.path.getsize(lp(os.path.join(report["source"], r))) for r in add + update)
    free = free_space(proj["folder"])
    report.update(bytes=need, free=free)
    if free is not None and need > free:
        error("Not enough free space: %s needed, %s free." % (mb(need), mb(free)))
    if not add and not update and not remove:
        note("Everything is already in place: nothing to do.")
    return report


def install(cfg, asset_id, project_path, expect, item=None):
    """Do the install checked earlier. expect: the counts the person agreed to; if things changed since, stop."""
    rep = check_install(cfg, asset_id, project_path, item)
    if rep["errors"]:
        raise Fatal(" ".join(rep["errors"]))
    now = {k: len(rep[k]) for k in ("add", "update", "remove")}
    if any(now[k] != expect.get(k) for k in now):
        raise Fatal("The project changed since it was checked (%s now). Check again before installing."
                    % ", ".join("%d to %s" % (now[k], k) for k in now))
    src, dest = rep["source"], rep["dest"]
    todo = rep["add"] + rep["update"]
    log("Installing %s into %s (%s): %d new, %d replaced, %d removed, %d already there."
        % (rep["title"], rep["project"]["name"], rep["where"], len(rep["add"]), len(rep["update"]),
           len(rep["remove"]), len(rep["same"])))
    PROGRESS.phase("Installing into " + rep["project"]["name"], total=len(todo) + len(rep["remove"]), unit="files")
    done = 0
    written = {}
    for rel in todo:
        target = os.path.join(dest, rel)
        os.makedirs(lp(os.path.dirname(target)), exist_ok=True)
        tmp = target + PART
        h = hashlib.sha1()
        with open(lp(os.path.join(src, rel)), "rb") as fin, open(lp(tmp), "wb") as fout:
            for block in iter(lambda: fin.read(1 << 20), b""):
                h.update(block)
                fout.write(block)
        shutil.copystat(lp(os.path.join(src, rel)), lp(tmp))
        os.replace(lp(tmp), lp(target))
        written[rel] = file_facts(target, h.hexdigest())
        done += 1
        PROGRESS.step(done)
    earlier = ((read_json(installs_path(cfg), {}) or {}).get(install_key(rep["project"]["path"], asset_id))
               or {}).get("files") or {}
    for rel in rep["same"]:                         # already in place: keep what was known, or work it out
        facts = earlier.get(rel)
        target = os.path.join(dest, rel)
        written[rel] = facts if facts and not changed_since(target, facts) else file_facts(target)
    for rel in rep["remove"]:
        try:
            os.remove(lp(os.path.join(dest, rel)))
        except OSError as e:
            log("  could not remove %s: %s" % (rel, e))
        done += 1
        PROGRESS.step(done)
    path = installs_path(cfg)
    installs = read_json(path, {}) or {}
    installs[install_key(rep["project"]["path"], asset_id)] = {
        "project": rep["project"]["path"], "title": rep["title"], "engineVersion": rep["packEngine"],
        "buildVersion": rep.get("packBuild"), "where": rep["where"], "when": time.strftime("%Y-%m-%d %H:%M:%S"),
        "files": {rel: written[rel] for rel in sorted(written)}}      # {path: {sha1, size, mtime}}
    write_json(path, installs)
    log("Installed. If the project is open in Unreal Editor, it picks up the new files; otherwise open the project.")
    return 0


def installed_folder(record):
    """Where an install put things in the project: the pack's one folder in Content (or the plugin's folder);
    Content itself when the pack spread over several folders."""
    base = os.path.join(os.path.dirname(record["project"]), *record.get("where", "Content").split("/"))
    tops = {rel.split("/")[0] for rel in record.get("files") or {} if "/" in rel}
    if record.get("where", "Content") == "Content" and len(tops) == 1:
        inner = os.path.join(base, tops.pop())
        if os.path.isdir(lp(inner)):
            return inner
    return base


def older_build(install_record, download_record):
    """True when the download on disk is a different (newer) build than the one an install copied."""
    a, b = (install_record or {}).get("buildVersion"), (download_record or {}).get("buildVersion")
    return bool(a and b and a != b) or bool(
        (install_record or {}).get("engineVersion") and (download_record or {}).get("engineVersion")
        and install_record["engineVersion"] != download_record["engineVersion"])


def read_installs(cfg):
    """Every install, as installed_in reads it: read it once for many items (it can be on a slow drive)."""
    return read_json(installs_path(cfg), {}) or {}


def installed_in(cfg, asset_id, download_record=None, installs=None):
    """Projects this item was installed into: [{project, when, engineVersion, folder, older}]. older: the
    download on disk is newer than what was installed (pass the item's download record to know).
    installs: what read_installs gave, when asking about many items."""
    return [{"project": v.get("project"), "when": v.get("when"), "engineVersion": v.get("engineVersion"),
             "folder": installed_folder(v), "older": older_build(v, download_record)}
            for k, v in (read_installs(cfg) if installs is None else installs).items() if k.endswith("|" + asset_id)]
