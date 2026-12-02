"""Settings: defaults, the INI files, and what the settings page shows and saves."""
import json
import os
import re
import time
import urllib.parse

from .core import state_dir_of, CLIENT_ID, json_reply, CMD, ROOT, Fatal, HttpError, ItemError, lp, parse_version, read_json, write_json
from .net import Net, user_agent


DEFAULTS = {
    "target_engine_version": "5.8",
    "platform": "Windows",
    "output_dir": "",
    "when_only_newer": "skip",          # skip | oldest
    "formats": ["*"],                   # format codes to download; "*" = every format
    "skip_formats": ["uefn"],
    "formats_cache_days": 7,            # how long a listing's file list is trusted
    "max_items_per_run": 0,             # stop a sync after this many items; 0 = no limit
    "extra_listings": [],               # Fab listing URLs/ids the library listing misses
    "network": {
        "max_in_flight": 16,           # downloads running at the same time, over all items
        "max_packs_at_once": 2,         # items worked on at the same time
        "max_requests_per_second": 0,  # all requests together; 0 = no limit
        "max_bytes_per_second": 0,      # download speed cap; 0 = no limit
        "api_min_interval_seconds": 0.5,  # gap between calls to fab.com itself
        "page_size": 100,
        "retries": 6,
        "backoff_base_seconds": 2.0,
        "backoff_max_seconds": 120.0,
        "max_consecutive_refusals": 3,  # stop the run after this many 403/429 in a row
        "timeout_seconds": 60,
        "user_agent": "jamfabsync",     # jamfabsync | launcher | any other text, sent as it is
    },
    "endpoints": {
        "fab": "https://www.fab.com",
        "account": "https://account-public-service-prod03.ol.epicgames.com",
        "login": "https://www.epicgames.com/id/login?redirectUrl="
                 + urllib.parse.quote("https://www.epicgames.com/id/api/redirect?clientId="
                                      + CLIENT_ID + "&responseType=code", safe=""),
    },
}


# Every setting: (section, name, kind, label, help, advanced). kind is str, path, version, int, float, list
# or "choice:a,b". Settings in [general] are the top-level ones in the config dict.
SETTINGS = [
    ("general", "output_dir", "path", "Download folder",
     "Where everything goes. One folder per item, holding fab.json, UE_<version>/ for the Unreal Engine pack "
     "and a folder per other format.", False),
    ("general", "target_engine_version", "version", "Unreal Engine version",
     "The engine version you want, e.g. 5.8. A pack that does not have it comes in the newest version older "
     "than it.", False),
    ("general", "when_only_newer", "choice:skip,oldest", "Packs only made for newer engines",
     "skip: leave them and report them. oldest: take the oldest version they have.", True),
    ("general", "formats", "list", "Formats to download",
     "* means every format an item offers (Unreal Engine, FBX, glTF, OBJ, USD, Unity, ...). "
     "Or list Fab's format codes, separated by commas, e.g. unreal-engine, fbx.", False),
    ("general", "skip_formats", "list", "Formats to leave out",
     "Never download these, even when every format is wanted. Format codes separated by commas, e.g. uefn.",
     False),
    ("general", "max_items_per_run", "int", "Items per run",
     "Stop each sync after this many items; 0 means no limit.", False),
    ("general", "formats_cache_days", "float", "Days to trust looked-up details",
     "How long a store page, file list or pack size is reused before it is looked up again.", False),
    ("general", "extra_listings", "list", "Extra listings",
     "Fab listing URLs or ids to include even if your library listing leaves them out (comma separated).", False),
    ("general", "platform", "str", "Platform", "Platform of the Unreal Engine packs.", True),
    ("network", "max_in_flight", "int", "Downloads at the same time",
     "Over all items together. 16 matches the Fab plugin.", False),
    ("network", "max_packs_at_once", "int", "Items at the same time",
     "Items worked on at once; they share the downloads above.", False),
    ("network", "max_bytes_per_second", "int", "Speed cap (bytes per second)", "0 means no cap.", False),
    ("network", "max_requests_per_second", "float", "Requests per second", "All requests together; 0 = no limit.",
     True),
    ("network", "api_min_interval_seconds", "float", "Seconds between calls to fab.com",
     "Gap between calls to Fab itself (library, store pages, manifests).", True),
    ("network", "retries", "int", "Retries", "Per request, for timeouts and server errors.", True),
    ("network", "backoff_base_seconds", "float", "First retry wait (seconds)", "Doubles on each retry.", True),
    ("network", "backoff_max_seconds", "float", "Longest retry wait (seconds)", "", True),
    ("network", "max_consecutive_refusals", "int", "Refusals before stopping",
     "Stop the whole run after this many refused requests (HTTP 403/429) in a row.", True),
    ("network", "timeout_seconds", "float", "Timeout (seconds)", "How long to wait on a silent connection.", True),
    ("network", "page_size", "int", "Library items per request", "How many library items to ask Fab for in each request when reading your library.", True),
    ("network", "user_agent", "str", "Identify as",
     "How requests identify themselves (the User-Agent). jamfabsync: as JamFabSync. launcher: as the Epic Games "
     "Launcher, in case Epic or Fab ever refuse JamFabSync. Anything else is sent as it is.", True),
    ("endpoints", "fab", "str", "Fab address", "", True),
    ("endpoints", "account", "str", "Epic account service address", "", True),
    ("endpoints", "login", "str", "Epic sign-in page", "", True),
]


SETTINGS_FILE = "jamfabsync.ini"


def user_settings_path():
    """The settings file the config page writes: %USERPROFILE%\\.jamfabsync\\jamfabsync.ini."""
    base = os.environ.get("JAMFABSYNC_USER_DIR") or os.path.join(os.path.expanduser("~"), ".jamfabsync")
    return os.path.join(base, SETTINGS_FILE)


def settings_paths(explicit=None):
    """Settings files in the order they are applied; later ones win."""
    if explicit:
        return [explicit]
    return [os.path.join(ROOT, SETTINGS_FILE), user_settings_path()]


def cfg_get(cfg, section, name):
    return cfg[name] if section == "general" else cfg[section][name]


def cfg_set(cfg, section, name, value):
    if section == "general":
        cfg[name] = value
    else:
        cfg[section][name] = value


def parse_value(kind, raw, where):
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1]                  # tolerate quoted values
    try:
        if kind == "int":
            return int(float(raw))
        if kind == "float":
            return float(raw)
    except ValueError:
        raise Fatal("%s should be a number, not %r." % (where, raw))
    if kind == "list":
        raw = raw.strip("[]")
        return [x.strip().strip("\"'") for x in re.split(r"[,\n]", raw) if x.strip().strip("\"'")]
    if kind.startswith("choice:") and raw not in kind[7:].split(","):
        raise Fatal("%s must be one of: %s." % (where, kind[7:].replace(",", ", ")))
    return raw


def read_settings_file(path):
    """{(section, name): raw text} from one INI file. Settings before any [section] count as [general]."""
    import configparser
    with open(path, encoding="utf-8-sig") as f:
        text = f.read()
    first = next((ln.strip() for ln in text.splitlines() if ln.strip() and ln.strip()[0] not in "#;"), "")
    if not first.startswith("["):
        text = "[general]\n" + text
    cp = configparser.ConfigParser(interpolation=None)          # notes only on lines of their own:
    #                                                             values may contain # or ;
    cp.optionxform = str
    try:
        cp.read_string(text, source=path)
    except configparser.Error as e:
        raise Fatal("Could not read %s: %s" % (path, e))
    known = {(sec, name) for sec, name, *_ in SETTINGS}
    out = {}
    for sec in cp.sections():
        for name, raw in cp.items(sec):
            if (sec, name) not in known:
                raise Fatal("Unknown setting %s in [%s] of %s." % (name, sec, path))
            out[(sec, name)] = raw
    return out


def load_settings(explicit=None, paths=None):
    """(config, {(section, name): where it came from}, files that exist). Not checked for completeness.
    paths: read only these files (default: the usual ones, or just the explicit one)."""
    cfg = json.loads(json.dumps(DEFAULTS))
    origin = {}
    found = []
    kinds = {(sec, name): kind for sec, name, kind, *_ in SETTINGS}
    for path in settings_paths(explicit) if paths is None else paths:
        if not os.path.exists(path):
            if explicit:
                raise Fatal("No settings file at %s." % path)
            continue
        found.append(path)
        for key, raw in read_settings_file(path).items():
            cfg_set(cfg, key[0], key[1], parse_value(kinds[key], raw, "%s in %s" % (key[1], path)))
            origin[key] = path
    return cfg, origin, found


def check_config(cfg):
    """Problems that stop a run, in words; empty when the settings are usable."""
    problems = []
    if not cfg["output_dir"]:
        problems.append("Set the download folder (output_dir).")
    if parse_version(cfg["target_engine_version"]) is None:
        problems.append("The Unreal Engine version should look like 5.8.")
    if cfg["when_only_newer"] not in ("skip", "oldest"):
        problems.append("when_only_newer must be skip or oldest.")
    if not cfg["formats"]:
        problems.append("Pick at least one format to download.")
    return problems


def load_config(explicit=None):
    cfg, _, found = load_settings(explicit)
    problems = check_config(cfg)
    if problems:
        where = found[-1] if found else user_settings_path()
        raise Fatal("%s\nEdit the settings with:  %s config   (they are kept in %s)"
                    % (" ".join(problems), CMD, where))
    cfg["network"]["max_in_flight"] = max(1, int(cfg["network"]["max_in_flight"]))
    cfg["network"]["max_packs_at_once"] = max(1, int(cfg["network"]["max_packs_at_once"]))
    return cfg


def ini_value(kind, value):
    if kind == "list":
        return ", ".join(value)
    if kind == "float" and float(value) == int(value):
        return str(int(value)) if abs(value) >= 1 or value == 0 else str(value)
    return str(value)


def settings_text(values, header=""):
    """INI text for {(section, name): value}, with each setting explained."""
    import textwrap
    out = [header] if header else []
    for section in ("general", "network", "endpoints"):
        rows = [r for r in SETTINGS if r[0] == section and (section, r[1]) in values]
        if not rows:
            continue
        out.append("[%s]" % section)
        for sec, name, kind, label, help_, _ in rows:
            out.append("")
            for line in textwrap.wrap("%s. %s" % (label, help_) if help_ else label, 100):
                out.append("# " + line)
            out.append("%s = %s" % (name, ini_value(kind, values[(sec, name)])))
        out.append("")
    return "\n".join(out) + "\n"


def defaults_text():
    """Every setting with its default and what it means, as an INI file (config --defaults)."""
    return settings_text({(sec, name): cfg_get(DEFAULTS, sec, name) for sec, name, *_ in SETTINGS},
                         "# JamFabSync settings: every setting with its default value.\n"
                         "# The easy way to change them is the settings page:  %s config\n"
                         "# which saves only what you change to %s.\n"
                         "# A file like this one named %s next to jamfabsync.py also works; the settings page's\n"
                         "# file wins over it. Lines starting with # are notes; values may contain # and ;.\n"
                         % (CMD, user_settings_path(), SETTINGS_FILE))


def save_user_settings(values):
    """Write {(section, name): value} to the per-user settings file; returns its path."""
    path = user_settings_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    text = settings_text(values, "# JamFabSync settings, written by its settings page. Lines starting with # "
                                 "are notes.\n# Settings here win over a jamfabsync.ini next to the tool.\n")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    return path


def settings_page_data(explicit=None, embedded=False):
    cfg, origin, found = load_settings(explicit)
    base, _, _ = load_settings_below_user(explicit)
    user = user_settings_path()
    rows = []
    for sec, name, kind, label, help_, advanced in SETTINGS:
        where = origin.get((sec, name))
        rows.append({"key": "%s.%s" % (sec, name), "kind": kind, "label": label, "help": help_,
                     "advanced": advanced, "value": ini_value(kind, cfg_get(cfg, sec, name)),
                     "default": ini_value(kind, cfg_get(base, sec, name)),
                     "origin": "default" if not where else ("your settings" if where == user
                                                            else os.path.basename(where) + " next to the tool"
                                                            if os.path.dirname(where) == ROOT else where)})
    return {"settings": rows, "file": explicit or user, "problems": check_config(cfg), "embedded": embedded,
            "formatTypes": format_types(cfg),
            "agents": {"jamfabsync": user_agent("jamfabsync"), "launcher": user_agent("launcher")}}


# Used when Fab's list of formats cannot be read: the common ones.
KNOWN_FORMATS = [("unreal-engine", "Unreal Engine", "Game Engine Formats"), ("unity", "Unity", "Game Engine Formats"),
                 ("uefn", "UEFN Reference", "Game Engine Formats"), ("uefn-source", "UEFN Source", "Game Engine Formats"),
                 ("fbx", "FBX", "3D Exchange Formats"), ("glb", "GLB", "3D Exchange Formats"),
                 ("gltf", "GLTF", "3D Exchange Formats"), ("obj", "OBJ", "3D Exchange Formats"),
                 ("usd", "USD", "3D Exchange Formats"), ("blender", "Blender", "3D DCC Formats"),
                 ("maya", "Maya", "3D DCC Formats"), ("3ds-max", "3ds Max", "3D DCC Formats"),
                 ("cinema-4d", "Cinema 4D", "3D DCC Formats"), ("additional-files", "Additional files", "Other Formats")]


FORMAT_GROUPS = ["Game Engine Formats", "3D Exchange Formats", "3D DCC Formats", "Material Formats",
                 "2D DCC Formats", "Video Formats", "Text Formats", "Other Formats"]


_format_lookup = {"failed": 0.0}


def format_types(cfg):
    """The formats Fab knows ({code, name, group, items}), for the settings page: Fab's public list (kept a
    week), plus any other format seen in your library. items: how many of your items offer it, if known."""
    cache = os.path.join(os.path.dirname(user_settings_path()), "format-types.json")
    try:
        fresh = time.time() - os.path.getmtime(cache) < float(cfg["formats_cache_days"]) * 86400
    except OSError:
        fresh = False
    found = read_json(cache, None)
    if not fresh and time.time() - _format_lookup["failed"] > 600:
        # one quick try: the settings page must open promptly even when Fab cannot be reached
        quick = dict(cfg, network=dict(cfg["network"], timeout_seconds=10))
        try:
            _, _, data = Net(quick).request("GET", "%s/i/taxonomy/asset-format-types" % cfg["endpoints"]["fab"],
                                            {"Accept": "application/json"}, kind="api", retries=0)
            got = json.loads(data).get("results")
            if got:
                write_json(cache, got)
                found = got
        except (Fatal, HttpError, ItemError, ValueError, OSError, AttributeError):
            _format_lookup["failed"] = time.time()      # do not try again for ten minutes
    types = {}
    for r in found or [{"code": c, "name": n, "groupName": g} for c, n, g in KNOWN_FORMATS]:
        if r.get("code"):
            types[r["code"]] = {"code": r["code"], "name": r.get("name") or r["code"],
                                "group": r.get("groupName") or "Other Formats", "items": 0}
    if cfg.get("output_dir"):          # what the items in your library offer, as last looked up
        folder = os.path.join(state_dir_of(cfg), "formats")
        for name in os.listdir(lp(folder)) if os.path.isdir(lp(folder)) else []:
            for fmt in (read_json(os.path.join(folder, name), {}) or {}).get("formats") or []:
                t = fmt.get("assetFormatType") or {} if isinstance(fmt, dict) else {}
                if t.get("code"):
                    e = types.setdefault(t["code"], {"code": t["code"], "name": t.get("name") or t["code"],
                                                     "group": "Other Formats", "items": 0})
                    e["items"] += 1
    order = {g: i for i, g in enumerate(FORMAT_GROUPS)}
    return sorted(types.values(), key=lambda t: (order.get(t["group"], len(order)), t["name"].lower()))


def load_settings_below_user(explicit=None):
    """The settings without the file the settings page writes: what a value falls back to when it is not set."""
    return load_settings(paths=[] if explicit else [os.path.join(ROOT, SETTINGS_FILE)])


def save_settings_from_page(body, explicit=None):
    """Check and save the values sent by the settings page. Only values that differ from what they would
    otherwise be are written, so a jamfabsync.ini next to the tool still applies to everything else."""
    sent = body.get("values") or {}
    cfg, origin, _ = load_settings(explicit)
    base, _, _ = load_settings_below_user(explicit)
    errors, values = {}, {}
    for sec, name, kind, label, *_ in SETTINGS:
        key = "%s.%s" % (sec, name)
        if key not in sent:
            if (sec, name) in origin and origin[(sec, name)] == (explicit or user_settings_path()):
                values[(sec, name)] = cfg_get(cfg, sec, name)
            continue
        try:
            v = parse_value(kind, str(sent[key]), label)
        except Fatal as e:
            errors[key] = str(e)
            continue
        if kind == "version" and v and parse_version(v) is None:
            errors[key] = "Should look like 5.8."
            continue
        if v != cfg_get(base, sec, name) or explicit:
            values[(sec, name)] = v
    if errors:
        return json_reply({"errors": errors}, 400)
    if explicit:
        with open(explicit, "w", encoding="utf-8") as f:
            f.write(settings_text(values))
        path = explicit
    else:
        path = save_user_settings(values)
    cfg, _, _ = load_settings(explicit)
    return json_reply({"saved": path, "problems": check_config(cfg)})
